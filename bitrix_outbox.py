"""Local copies of messages sent by the console or scheduled jobs."""

from contextlib import closing
from datetime import datetime
import logging
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit


DATABASE_NAME = "bitrix_outbox.sqlite3"
logger = logging.getLogger(__name__)


class Outbox:
    def __init__(self, folder: Path, webhook_url: str, bot_id: int):
        self.path = folder / DATABASE_NAME
        self.portal = urlsplit(webhook_url).netloc.lower()
        self.bot_id = bot_id

    def record(self, dialog_id: str, message_id: int | None, text: str) -> None:
        if message_id is None:
            return
        date = datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute(
                    """CREATE TABLE IF NOT EXISTS outgoing (
                        portal TEXT NOT NULL, bot_id INTEGER NOT NULL, dialog_id TEXT NOT NULL,
                        message_id INTEGER NOT NULL, date TEXT NOT NULL, text TEXT NOT NULL,
                        PRIMARY KEY (portal, bot_id, dialog_id, message_id)
                    )"""
                )
                db.execute(
                    "INSERT OR IGNORE INTO outgoing VALUES (?, ?, ?, ?, ?, ?)",
                    (self.portal, self.bot_id, dialog_id, message_id, date, text),
                )
        except (OSError, sqlite3.Error):
            # Bitrix24 already accepted the message. A local logging failure must not retry it.
            logger.warning("Не удалось сохранить копию отправленного сообщения %s", message_id)

    def recent(self, dialog_id: str) -> list[tuple[int, str, str]]:
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(
                """SELECT message_id, date, text FROM outgoing
                   WHERE portal = ? AND bot_id = ? AND dialog_id = ?
                   ORDER BY message_id DESC LIMIT 50""",
                (self.portal, self.bot_id, dialog_id),
            ).fetchall()
