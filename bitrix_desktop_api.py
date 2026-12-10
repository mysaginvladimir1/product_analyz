"""Bitrix24 operations used by the local bot console."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

from bitrix_bot import BitrixBotService, IntegrationError
from bitrix_delivery import normalize_dialog_id
from bitrix_outbox import Outbox


@dataclass(frozen=True)
class Dialog:
    id: str
    name: str

    @property
    def is_group(self) -> bool:
        return self.id.startswith("chat")


@dataclass(frozen=True)
class Message:
    id: int
    author: str
    date: str
    text: str

    @classmethod
    def from_bitrix(cls, row: dict, author: str) -> "Message":
        return cls(
            int(row["id"]), author, row.get("date") or "",
            row.get("text") or "Сообщение без текста / вложение",
        )


@dataclass
class Inbox:
    dialogs: list[Dialog]
    messages: dict[str, dict[int, Message]]
    truncated: bool


def object_result(result: object) -> dict:
    if not isinstance(result, dict):
        raise IntegrationError("Битрикс24 вернул неожиданный ответ.")
    return result


class DesktopBitrix:
    def __init__(self, service: BitrixBotService, base_dir: Path | None = None):
        self.service = service
        self.client = service.bitrix
        self.base_dir = base_dir
        self.bot_info = None

    @property
    def bot_id(self) -> int:
        # Use the same override as the scheduled digest, if configured.
        configured_id = self.service.settings.bot_id
        if configured_id is not None and configured_id <= 0:
            raise IntegrationError("BITRIX24_BOT_ID должен быть положительным.")
        if configured_id is not None:
            return configured_id
        try:
            return self.service.bot_id()
        except IntegrationError:
            raise IntegrationError("ID бота не задан. Нажмите «Настроить бота».") from None

    def setup(self) -> int:
        if self.service.settings.bot_id is not None:
            self.client.update_bot(self.bot_id)
        else:
            self.service.setup()
        self.bot_info = None
        return self.bot_id

    def as_bot(self, method: str, **params) -> dict:
        result = self.client.call(
            f"imbot.v2.{method}",
            {"botId": self.bot_id, "botToken": self.service.settings.bot_token, **params},
        )
        return object_result(result)

    def recent(self) -> list[Dialog]:
        result = object_result(self.client.call("im.recent.list", {}))
        dialogs = []
        for row in result["items"]:
            if row.get("type") in {"user", "chat"}:
                dialog_id = normalize_dialog_id(str(row["id"]))
                dialogs.append(Dialog(dialog_id, row.get("title") or dialog_id))
        return dialogs

    def search(self, query: str, group: bool) -> list[Dialog]:
        method = "im.search.chat.list" if group else "im.search.user.list"
        result = self.client.call(method, {"FIND": query, "LIMIT": 50})
        if not isinstance(result, (dict, list)):
            raise IntegrationError("Битрикс24 вернул неожиданный результат поиска.")
        rows = result.values() if isinstance(result, dict) else result
        prefix = "chat" if group else ""
        return [
            Dialog(normalize_dialog_id(f"{prefix}{row['id']}"), row["name"])
            for row in rows
            if group or (not row.get("bot") and row.get("active", True))
        ]

    def inbox(self) -> Inbox:
        # Offset 0 observes the queue without acknowledging another consumer's events.
        result = self.as_bot("Event.get", offset=0, limit=1000)
        dialogs = {}
        messages = {}
        for event in result["events"]:
            event_type = event["type"]
            if event_type not in {
                "ONIMBOTV2MESSAGEADD", "ONIMBOTV2MESSAGEUPDATE", "ONIMBOTV2MESSAGEDELETE",
            }:
                continue
            data = event["data"]
            chat = data["chat"]
            dialog_id = normalize_dialog_id(str(chat["dialogId"]))
            user = data.get("user") or {}
            name = chat.get("name") or user.get("name") or dialog_id
            dialogs[dialog_id] = Dialog(dialog_id, name)
            dialog_messages = messages.setdefault(dialog_id, {})
            if event_type == "ONIMBOTV2MESSAGEDELETE":
                dialog_messages.pop(int(data["messageId"]), None)
                continue
            message = Message.from_bitrix(data["message"], user.get("name") or "Неизвестный автор")
            dialog_messages[message.id] = message
        return Inbox(list(reversed(dialogs.values())), messages, bool(result.get("hasMore")))

    def outbox(self, folder: Path) -> Outbox:
        return Outbox(folder, self.service.settings.webhook_url, self.bot_id)

    def history(
        self, dialog_id: str, digest_dir: Path | None = None,
    ) -> tuple[str, list[Message]]:
        name = self.service.settings.bot_name
        messages = {}
        local_error = False
        for folder in dict.fromkeys((self.base_dir, digest_dir)):
            if folder is not None:
                try:
                    for message_id, date, text in self.outbox(folder).recent(dialog_id):
                        messages[message_id] = Message(message_id, name, date, text)
                except (OSError, sqlite3.Error):
                    local_error = True
        try:
            caption, remote = self.bot_history(dialog_id)
        except IntegrationError:
            if not messages:
                raise
            caption, remote = "Битрикс24 недоступен или не разрешил чтение.", []
        if messages:
            caption += " Также показаны локальные копии отправленных сообщений."
        if local_error:
            caption += " Не удалось прочитать один из локальных журналов."
        messages.update((message.id, message) for message in remote)
        return caption, list(messages.values())

    def bot_history(self, dialog_id: str) -> tuple[str, list[Message]]:
        if self.bot_info is None:
            self.bot_info = self.client.get_bot(self.bot_id)
        bot = self.bot_info.get("bot", self.bot_info)
        if bot.get("type") not in {"supervisor", "personal"}:
            outgoing = self.webhook_history(dialog_id)
            source_hint = " Исходящие также получены из доступной владельцу вебхука истории." if outgoing else ""
            if bot.get("eventMode") == "webhook":
                return "Бот настроен на вебхук: очередь входящих недоступна." + source_hint, outgoing
            try:
                inbox = self.inbox()
            except IntegrationError:
                if not outgoing:
                    raise
                return "Входящие бота недоступны." + source_hint, outgoing
            caption = ("Входящие за 24 часа: личные сообщения и обращения в группах. "
                       "Обычному боту полная история недоступна.")
            if inbox.truncated:
                caption += " Показаны доступные события из первой порции очереди."
            return caption + source_hint, [*inbox.messages.get(dialog_id, {}).values(), *outgoing]

        chat = self.as_bot("Chat.get", dialogId=dialog_id)["chat"]
        caption = "Последние сообщения из истории, доступной боту."
        message_id = chat.get("lastMessageId")
        if not message_id:
            return caption, []
        result = self.as_bot("Chat.Message.getContext", messageId=message_id, range=50)
        authors = {user["id"]: user["name"] for user in result["users"]}
        return caption, [
            Message.from_bitrix(row, authors.get(row["authorId"], f"ID {row['authorId']}"))
            for row in result["messages"]
        ]

    def webhook_history(self, dialog_id: str) -> list[Message]:
        # For a private dialog, the webhook identity can read only its own chat with the bot.
        if not dialog_id.startswith("chat"):
            path = urlsplit(self.service.settings.webhook_url).path.strip("/").split("/")
            if len(path) < 3 or path[-3] != "rest" or path[-2] != dialog_id:
                return []
            dialog_id = str(self.bot_id)
        try:
            result = object_result(self.client.call(
                "im.dialog.messages.get", {"DIALOG_ID": dialog_id, "LIMIT": 50},
            ))
        except IntegrationError:
            return []
        bot_id = str(self.bot_id)
        return [
            Message.from_bitrix(row, self.service.settings.bot_name)
            for row in result.get("messages") or [] if str(row.get("author_id")) == bot_id
        ]

    def connect(self, dialog: Dialog, hide_history: bool) -> None:
        if not dialog.is_group:
            raise ValueError("В личный диалог бота добавлять не нужно.")
        self.client.connect_to_chat(self.bot_id, int(dialog.id[4:]), hide_history)

    def send(self, dialog_id: str, text: str) -> Message:
        dialog_id = normalize_dialog_id(dialog_id)
        message_id = self.client.send_message(self.bot_id, dialog_id, text)
        if self.base_dir is not None:
            self.outbox(self.base_dir).record(dialog_id, message_id, text)
        return Message(
            message_id or 0, self.service.settings.bot_name,
            datetime.now().astimezone().isoformat(), text,
        )
