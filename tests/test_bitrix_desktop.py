from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from bitrix_bot import IntegrationError
from bitrix_delivery import save_weekly_digest_destination
from bitrix_desktop_api import DesktopBitrix, Dialog
from winnum_setup_monitor import BitrixMessenger
from winnum_weekly_digest import DigestConfig


class DesktopBotTests(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.service.settings.bot_id = 12
        self.service.settings.bot_token = "mock-token"
        self.service.settings.bot_name = "Аналитик"
        self.service.settings.webhook_url = "https://example.invalid/rest/1/mock"
        self.api = DesktopBitrix(self.service)
        self.client = self.service.bitrix

    def test_user_search_uses_keyed_result_and_private_dialog_id(self):
        self.client.call.return_value = {
            "77": {"id": 77, "name": "Инна", "active": True},
            "78": {"id": 78, "name": "Другой бот", "bot": True},
        }
        dialog, = self.api.search("Инна", group=False)
        self.assertEqual(dialog, Dialog("77", "Инна"))
        self.client.send_message.return_value = 1234
        self.assertEqual(self.api.send(dialog.id, "Тест").id, 1234)
        self.client.send_message.assert_called_once_with(12, "77", "Тест")

    def test_add_only_to_group_with_history_choice(self):
        self.api.connect(Dialog("chat77", "Группа"), hide_history=False)
        self.client.connect_to_chat.assert_called_once_with(12, 77, False)
        with self.assertRaises(ValueError):
            self.api.connect(Dialog("77", "Инна"), hide_history=True)

    def test_standard_bot_reads_inbox_without_consuming_events(self):
        self.client.get_bot.return_value = {"bot": {"type": "bot", "eventMode": "fetch"}}
        event = {
            "type": "ONIMBOTV2MESSAGEADD",
            "data": {
                "chat": {"dialogId": "77", "name": ""},
                "user": {"name": "Инна"},
                "message": {"id": 123, "date": "2026-12-08T12:34:00+03:00", "text": "Вопрос"},
            },
        }
        self.client.call.return_value = {"events": [event], "nextOffset": 42}
        caption, messages = self.api.history("77")
        self.assertIn("24 часа", caption)
        self.assertEqual([(message.author, message.text) for message in messages], [("Инна", "Вопрос")])
        self.client.call.assert_called_once_with(
            "imbot.v2.Event.get", {"botId": 12, "botToken": "mock-token", "offset": 0, "limit": 1000},
        )

    def test_supervisor_history_uses_the_bots_last_message_as_anchor(self):
        self.client.get_bot.return_value = {"bot": {"type": "supervisor"}}
        self.client.call.side_effect = [
            {"chat": {"lastMessageId": 42}},
            {"messages": [{"id": 42, "authorId": 77, "text": "Заметка"}],
             "users": [{"id": 77, "name": "Инна"}]},
        ]
        _, messages = self.api.history("chat23")
        self.assertEqual(messages[0].author, "Инна")
        self.client.call.assert_called_with("imbot.v2.Chat.Message.getContext", {
            "botId": 12, "botToken": "mock-token", "messageId": 42, "range": 50,
        })

    def test_standard_bot_recovers_its_group_messages_from_webhook_history(self):
        self.client.get_bot.return_value = {"bot": {"type": "bot", "eventMode": "fetch"}}
        self.client.call.side_effect = [
            {"messages": [
                {"id": 42, "author_id": 12, "text": "Отправленный дайджест"},
                {"id": 43, "author_id": 1, "text": "Сообщение другого автора"},
            ]},
            {"events": []},
        ]
        _, messages = self.api.history("chat23")
        self.assertEqual([message.id for message in messages], [42])
        self.client.call.assert_any_call(
            "im.dialog.messages.get", {"DIALOG_ID": "chat23", "LIMIT": 50},
        )

    def test_webhook_owner_can_see_bot_messages_in_their_own_private_chat_only(self):
        self.client.call.return_value = {"messages": [{"id": 42, "author_id": 12, "text": "Ответ"}]}
        self.assertEqual([message.id for message in self.api.webhook_history("1")], [42])
        self.assertEqual(self.api.webhook_history("77"), [])
        self.client.call.assert_called_once_with(
            "im.dialog.messages.get", {"DIALOG_ID": "12", "LIMIT": 50},
        )

    def test_console_outgoing_survives_restart_without_remote_history(self):
        self.client.send_message.return_value = 42
        self.client.get_bot.side_effect = IntegrationError("Offline")
        with TemporaryDirectory() as folder:
            path = Path(folder)
            DesktopBitrix(self.service, path).send("77", "Ответ")
            reopened = DesktopBitrix(self.service, path)
            _, messages = reopened.history("77")
            self.assertEqual([(message.id, message.text) for message in messages], [(42, "Ответ")])
            with self.assertRaises(IntegrationError):
                reopened.history("78")

    def test_saved_digest_destination_reaches_bitrix_and_preserves_legacy_group(self):
        env = {
            "WINNUM_DIGEST_CHAT_ID": "555",
            "BITRIX24_WEBHOOK_URL": "https://example.invalid/rest/1/mock",
            "BITRIX24_BOT_TOKEN": "mock-token",
            "BITRIX24_BOT_ID": "12",
        }
        with TemporaryDirectory() as folder, patch.dict("os.environ", env, clear=True):
            path = Path(folder)
            legacy = DigestConfig.from_env(path)
            self.assertEqual((legacy.chat_id, legacy.dialog_id), (555, "chat555"))

            save_weekly_digest_destination(path, " 0077 ")
            configured = DigestConfig.from_env(path)
            self.assertEqual((configured.chat_id, configured.dialog_id), (None, "77"))
            session = Mock()
            session.post.return_value.json.return_value = {"result": {"id": 123}}
            messenger = BitrixMessenger(path, configured.chat_id, session, dialog_id=configured.dialog_id)
            self.assertEqual(messenger.send("Дайджест"), 123)
            self.assertEqual(session.post.call_args.kwargs["json"]["dialogId"], "77")
            self.client.get_bot.return_value = {"bot": {"type": "bot", "eventMode": "fetch"}}
            self.client.call.return_value = {"events": []}
            _, messages = self.api.history("77", digest_dir=path)
            self.assertEqual([(item.id, item.text) for item in messages], [(123, "Дайджест")])

            save_weekly_digest_destination(path, "chat888")
            self.assertEqual(DigestConfig.from_env(path).dialog_id, "chat888")
