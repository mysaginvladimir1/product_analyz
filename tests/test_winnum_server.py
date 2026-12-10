"""Exercise the real server with offline Winnum fixtures."""
import importlib
import logging
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from llm import AIAnalyst
from tests.test_winnum import FakeClient, params
from winnum_client import WinnumError
from winnum_service import WinnumService


class ResponseFormatTests(unittest.TestCase):
    def test_model_markdown_is_rendered_as_plain_text(self):
        model = AIAnalyst.__new__(AIAnalyst)
        model._call_llm = Mock(return_value='## Результат\n- **Станок 3.4** — `60 мин.`')
        answer = model.generate_winnum_response('На каких станках работал Иванов?',
                                                {'rows': [{'Станок': '3.4'}]})
        self.assertEqual(answer, 'Результат\n• Станок 3.4 — 60 мин.')


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {'LOG_DIR': self.temp.name})
        self.env.start()
        self.model = Mock()
        self.model.parse_winnum_query.return_value = params('operator_machines', operators=['Иванов'])
        self.model.generate_winnum_response.return_value = 'Иванов работал на станке 3.4_АРМА.'
        self.fake = FakeClient()
        # Do not initialize unrelated Bitrix storage or background integrations.
        sys.modules.pop('server', None)
        with patch('llm.AIAnalyst', return_value=self.model), \
             patch('bitrix_bot.install_bitrix_bot_api'):
            self.server = importlib.import_module('server')
        self.server.winnum = WinnumService(self.fake)
        self.client = TestClient(self.server.app)

    def tearDown(self):
        self.client.close()
        sys.modules.pop('server', None)
        for logger in (logging.getLogger(), logging.getLogger('http_access')):
            for handler in list(logger.handlers):
                if getattr(handler, 'analyst_owned', False) or logger.name == 'http_access':
                    logger.removeHandler(handler)
                    handler.close()
        self.env.stop()
        self.temp.cleanup()

    def test_startup_is_lazy_and_request_returns_structured_data(self):
        self.assertEqual(self.client.get('/ping').status_code, 200)
        self.fake.products.assert_not_called()
        response = self.client.post('/api/analyze2', json={'query': 'На каких станках работал Иванов за 1 октября 2026?'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data']['rows'][0]['Минуты регистрации'], 60)
        self.fake.states.assert_not_called()
        self.fake.signals.assert_not_called()

    def test_chat_uses_the_same_winnum_service(self):
        message_id = str(uuid4())
        query = 'На каких станках работал Иванов за 1 октября 2026?'
        with patch.dict(os.environ, {'ANALYST_API_TOKEN': 'test-token'}):
            response = self.client.post('/api/chat', headers={'Authorization': 'Bearer test-token'}, json={
                'userGitLabID': 12,
                'messages': [{'messageUUID': message_id, 'author': 'user', 'message': query}],
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['replyToMessageUUID'], message_id)
        self.model.parse_winnum_query.assert_called_once_with(query, history=[])
        self.fake.operators.assert_called_once()

    def test_missing_period_asks_without_network(self):
        self.model.parse_winnum_query.return_value = {'intent': 'kim'}
        response = self.client.post('/api/analyze2', json={'query': 'КИМ станка?'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('период', response.json()['answer'])
        self.fake.products.assert_not_called()

    def test_site_passes_previous_turns_for_a_follow_up(self):
        history = [{'role': 'user', 'content': 'КИМ станка 3.4 за 1 октября 2026'}]
        response = self.client.post('/api/analyze2', json={'query': 'А ночью?', 'history': history})
        self.assertEqual(response.status_code, 200)
        self.model.parse_winnum_query.assert_called_once_with('А ночью?', history=history)
        invalid = self.client.post('/api/analyze2', json={
            'query': 'А ночью?', 'history': [{'role': 'system', 'content': 'wrong role'}],
        })
        self.assertEqual(invalid.status_code, 422)

    def test_empty_registrations_return_a_short_answer_without_generation(self):
        self.fake.operators.return_value = []
        response = self.client.post('/api/analyze2', json={'query': 'На каких станках работал Иванов?'})
        self.assertEqual(response.status_code, 200)
        answer = response.json()['answer']
        self.assertTrue(answer.startswith('В сводке Winnum за 01.10.2026 нет подходящих регистраций'))
        self.assertEqual(len(answer.splitlines()), 3)
        self.assertEqual(response.json()['data']['row_count'], 0)
        self.model.generate_winnum_response.assert_not_called()

    def test_upstream_failure_has_502_and_safe_message(self):
        self.fake.operators.side_effect = WinnumError('Нет соединения с Winnum.')
        response = self.client.post('/api/analyze2', json={'query': 'Станки оператора за октябрь'})
        self.assertEqual(response.status_code, 502)
        self.assertIn('Winnum', response.json()['detail'])
        self.model.generate_winnum_response.assert_not_called()

    def test_operator_productivity_uses_actual_history_across_midnight(self):
        self.model.parse_winnum_query.return_value = params(
            'operator_productivity', operators=['2. Мальцев Максим Леонидович'],
            start_date='2026-11-29', end_date='2026-11-29')
        self.fake.signals.return_value = [
            {'event_time': '28.11.2026 23:30:00', 'value': '2.Мальцев Максим Леонидович (049-47139)'},
            {'event_time': '29.11.2026 02:00:00', 'value': 'Оператор не авторизован'},
        ]
        self.fake.states.return_value = [
            {'START': '28.11.2026 23:30:00', 'END': '29.11.2026 01:00:00', 'TAG': 'Программа выполняется'},
            {'START': '29.11.2026 01:00:00', 'END': '29.11.2026 02:00:00', 'TAG': 'Режим jog'},
        ]
        response = self.client.post('/api/analyze2', json={
            'query': 'Продуктивность оператора 2. Мальцев Максим Леонидович за 29.11.2026'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('продуктивность 50%, простой 50%', response.json()['answer'])
        row = response.json()['data']['rows'][0]
        self.assertEqual(row['Продуктивные минуты'], 60)
        self.assertEqual(row['Минуты с данными'], 120)
        self.fake.operators.assert_not_called()
        self.model.generate_winnum_response.assert_not_called()

    def test_invalid_plan_prompts_for_clarification(self):
        self.model.parse_winnum_query.return_value = {'error': 'Некорректный план AI', 'kind': 'invalid_plan'}
        response = self.client.post('/api/analyze2', json={'query': 'А кто меньше?'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('Уточните', response.json()['answer'])
        self.fake.products.assert_not_called()

    def test_reload_only_clears_catalog(self):
        self.fake.clear_cache = Mock()
        response = self.client.post('/api/reload')
        self.assertEqual(response.status_code, 200)
        self.fake.clear_cache.assert_called_once()
        self.fake.products.assert_not_called()


if __name__ == '__main__':
    unittest.main()
