import unittest
from pathlib import Path
from unittest.mock import Mock

from bitrix_bot import Bitrix24Client, BitrixBotService, BotSettings, IntegrationError


def bot_settings() -> BotSettings:
    return BotSettings(
        webhook_url="https://example.bitrix24.ru/rest/1/webhook",
        bot_token="bot-token",
        bot_id=None,
        bot_code="production_analyst",
        bot_name="Новое имя",
        analyst_url="http://127.0.0.1:8000/api/analyze2",
        analyst_token="analyst-token",
        database_path=Path("bitrix-test.sqlite3"),
        request_timeout=60,
        poll_interval=5,
        running_timeout=300,
        max_attempts=3,
        retry_delay=60,
        message_prefix="",
    )


class Bitrix24ClientTests(unittest.TestCase):
    def test_update_bot_sends_configured_name(self):
        client = Bitrix24Client(bot_settings())
        client.call = Mock(return_value={"bot": {"id": 42}, "users": []})

        result = client.update_bot(42)

        self.assertEqual(result["bot"]["id"], 42)
        client.call.assert_called_once_with(
            "imbot.v2.Bot.update",
            {
                "botId": 42,
                "botToken": "bot-token",
                "fields": {"properties": {"name": "Новое имя"}},
            },
        )

    def test_update_bot_rejects_invalid_response(self):
        client = Bitrix24Client(bot_settings())
        client.call = Mock(return_value=True)

        with self.assertRaisesRegex(IntegrationError, "updated bot"):
            client.update_bot(42)


class BitrixBotServiceTests(unittest.TestCase):
    def test_setup_registers_then_updates_existing_bot(self):
        bitrix = Mock()
        bitrix.register_bot.return_value = {
            "bot": {"id": "42", "code": "production_analyst"},
            "users": [],
        }
        updated = {"bot": {"id": 42}, "users": [{"id": 42, "name": "Новое имя"}]}
        bitrix.update_bot.return_value = updated
        store = Mock()
        service = BitrixBotService(
            bot_settings(), store=store, bitrix=bitrix, analyst=Mock()
        )

        result = service.setup()

        self.assertIs(result, updated)
        bitrix.update_bot.assert_called_once_with(42)
        store.set_setting.assert_called_once_with("bot_id", "42")


if __name__ == "__main__":
    unittest.main()
