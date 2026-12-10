import asyncio
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from chat_api import install_chat_api
from logging_setup import AccessLogMiddleware, configure_logging, request_id, status_description


class LoggingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"LOG_DIR": self.temp.name, "LOG_MAX_BYTES": "2000", "LOG_BACKUP_COUNT": "2", "LOG_LEVEL": "INFO"})
        self.env.start()
        self.root_level = logging.getLogger().level
        configure_logging()
        app = FastAPI()

        @app.get('/ok')
        async def ok():
            await asyncio.to_thread(logging.getLogger('test_app').info, 'processing')
            return {'ok': True}

        @app.get('/redirect')
        async def redirect(): return RedirectResponse('/ok', status_code=302)

        @app.get('/status/{code}')
        async def status(code: int): raise HTTPException(code, 'test')

        @app.get('/failure')
        async def failure(): raise RuntimeError('test failure')

        self.client = TestClient(AccessLogMiddleware(app), raise_server_exceptions=False)

    def tearDown(self):
        self.client.close()
        for logger in (logging.getLogger(), logging.getLogger('http_access')):
            for h in list(logger.handlers):
                if getattr(h, 'analyst_owned', False) or logger.name == 'http_access':
                    logger.removeHandler(h)
                    h.close()
        logging.getLogger().setLevel(self.root_level)
        self.env.stop()
        self.temp.cleanup()

    def events(self):
        return [json.loads(line) for line in (self.directory / 'access.log').read_text(encoding='utf-8').splitlines()]

    def test_status_codes_and_descriptions(self):
        for path, expected in [('/ok', 200), ('/redirect', 302), ('/status/401', 401), ('/status/429', 429), ('/missing', 404), ('/failure', 500)]:
            response = self.client.get(path, follow_redirects=False)
            event = self.events()[-1]
            self.assertEqual(response.status_code, expected)
            self.assertEqual(event['status'], expected)
            self.assertEqual(event['status_description'], status_description(expected))
            self.assertEqual(event['request_id'], response.headers['x-request-id'])
            self.assertTrue(event['response_complete'])

    def test_privacy_and_thread_correlation(self):
        response = self.client.get('/ok?token=secret-query', headers={'Authorization': 'Bearer secret-header', 'X-Request-ID': 'untrusted-id'})
        access = (self.directory / 'access.log').read_text(encoding='utf-8')
        self.assertNotIn('secret-query', access)
        self.assertNotIn('secret-header', access)
        self.assertNotIn('untrusted-id', access)
        app_log = (self.directory / 'analyst.log').read_text(encoding='utf-8')
        self.assertIn(response.headers['x-request-id'], app_log)
        self.assertNotIn('secret-query', app_log)
        self.assertEqual(request_id.get(), '-')

    def test_rotation_and_unique_ids(self):
        ids = {self.client.get('/ok').headers['x-request-id'] for _ in range(20)}
        self.assertEqual(len(ids), 20)
        self.assertTrue((self.directory / 'access.log.1').exists())
        self.assertFalse((self.directory / 'access.log.3').exists())

    def test_chat_logs_question_and_public_response(self):
        app = FastAPI()
        answer = 'Строка ответа\nВторая строка'
        install_chat_api(app, lambda *_: (answer, None))
        body = {"userGitLabID": 12, "messages": [
            {"messageUUID": str(uuid4()), "author": "user", "message": "private-history"},
            {"messageUUID": str(uuid4()), "author": "user", "message": "Вопрос\nУточнение"},
        ]}
        with patch.dict(os.environ, {"ANALYST_API_TOKEN": "secret-bearer"}), \
                TestClient(AccessLogMiddleware(app)) as client:
            response = client.post('/api/chat', json=body, headers={"Authorization": "Bearer secret-bearer"})
            answer = 'ОШИБКА: private-upstream-error'
            failed = client.post('/api/chat', json=body, headers={"Authorization": "Bearer secret-bearer"})
            rejected = client.post('/api/chat', json=body)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(rejected.status_code, 401)
        app_log = (self.directory / 'analyst.log').read_text(encoding='utf-8')
        lines = app_log.splitlines()
        received, sent = [line for line in lines if response.headers['x-request-id'] in line]
        self.assertEqual(json.loads(received.split('chat_request ', 1)[1]), {
            "userGitLabID": 12,
            "messageUUID": body['messages'][-1]['messageUUID'],
            "message": body['messages'][-1]['message'],
            "history_count": 1,
        })
        self.assertEqual(json.loads(sent.split('chat_response status=200 ', 1)[1]), response.json())
        failure, = [line for line in lines if failed.headers['x-request-id'] in line and 'chat_response' in line]
        self.assertEqual(json.loads(failure.split('chat_response status=502 ', 1)[1]), failed.json())
        self.assertNotIn(rejected.headers['x-request-id'], app_log)
        self.assertNotIn('secret-bearer', app_log)
        self.assertNotIn('private-history', app_log)
        self.assertNotIn('private-upstream-error', app_log)

    def test_unknown_status(self):
        self.assertEqual(status_description(599), 'Нестандартный HTTP-код')
        self.assertEqual(status_description(206), 'Partial Content')


if __name__ == '__main__': unittest.main()
