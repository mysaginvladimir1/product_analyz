"""One-shot Winnum setup monitor intended for Windows Task Scheduler."""

from __future__ import annotations

import argparse
import configparser
import csv
import logging
import os
import re
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from dotenv import load_dotenv

from bitrix_delivery import normalize_dialog_id
from bitrix_outbox import Outbox
from winnum_client import WinnumClient, WinnumConfig, WinnumError


logger = logging.getLogger("winnum_setup_monitor")
EMBEDDED_ENV_NAME = "WinnumSetupMonitor.embedded.env"
TIMING_CONFIG_NAME = "WinnumSetupMonitor.ini"
FIRST_MESSAGE_MINUTES = 60
REPEAT_MESSAGE_MINUTES = 85
COMPLETED_SETUP_LOOKBACK = timedelta(minutes=10)
UNKNOWN_OPERATOR = "не определён"
NO_OPERATOR_VALUES = {
    "",
    "0",
    "none",
    "null",
    "no operator",
    "нет оператора",
    "не авторизован",
    "не зарегистрирован",
}


class MonitorError(RuntimeError):
    """A safe-to-display monitor error without credentials."""


def runtime_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def load_environment(base_dir: Path) -> None:
    # Explicit OS variables have the highest priority. An optional external
    # .env can override the embedded defaults without rebuilding the EXE.
    external = base_dir / ".env"
    if external.is_file():
        load_dotenv(external, override=False)
    if getattr(sys, "frozen", False):
        bundle_dir = Path(getattr(sys, "_MEIPASS", base_dir))
        embedded = bundle_dir / EMBEDDED_ENV_NAME
        if embedded.is_file():
            load_dotenv(embedded, override=False)


def clean_text(value: object, maximum: int = 200) -> str:
    return str(value or "").replace("\r", " ").replace("\n", " ").strip()[:maximum]


def operator_display_name(value: object) -> str:
    name = clean_text(value)
    if name.casefold() in NO_OPERATOR_VALUES:
        return UNKNOWN_OPERATOR
    name = re.sub(r"^([1-4])\.\s*", r"\1.", name)
    name = re.sub(r"\s*\([0-9-]+\)\s*$", "", name)
    return name or UNKNOWN_OPERATOR


def parse_timestamp(value: object) -> datetime:
    for fmt in (
        "%d.%m.%Y %H:%M:%S.%f",
        "%d.%m.%Y %H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
    ):
        try:
            return datetime.strptime(str(value), fmt)
        except (TypeError, ValueError):
            pass
    raise WinnumError("Winnum вернул неизвестный формат времени состояния.")


@dataclass(frozen=True)
class StateInterval:
    start: datetime
    end: datetime
    state: str


@dataclass(frozen=True)
class SetupEpisode:
    start: datetime
    end: datetime | None

    @property
    def is_current(self) -> bool:
        return self.end is None

    def duration_at(self, now: datetime) -> timedelta:
        return (now if self.is_current else self.end) - self.start


def state_intervals(rows: list[dict]) -> list[StateInterval]:
    intervals: list[StateInterval] = []
    seen: set[tuple[datetime, datetime, str]] = set()
    for row in rows:
        try:
            interval = StateInterval(
                parse_timestamp(row["START"]),
                parse_timestamp(row["END"]),
                clean_text(row["TAG"]),
            )
        except KeyError:
            raise WinnumError("В интервале состояния Winnum отсутствуют обязательные поля.") from None
        if not interval.state or interval.end < interval.start:
            raise WinnumError("Winnum вернул некорректный интервал состояния.")
        key = (interval.start, interval.end, interval.state.casefold())
        if key not in seen:
            seen.add(key)
            intervals.append(interval)
    return sorted(intervals, key=lambda item: (item.start, item.end))


def setup_episodes(
    rows: list[dict],
    now: datetime,
    setup_state: str,
    freshness: timedelta,
) -> list[SetupEpisode]:
    """Return completed and current continuous setup episodes."""
    intervals = state_intervals(rows)
    if not intervals:
        return []

    wanted = setup_state.casefold()
    tolerance = timedelta(seconds=1)
    runs: list[tuple[datetime, datetime]] = []
    run_start: datetime | None = None
    run_end: datetime | None = None
    for interval in intervals:
        if interval.state.casefold() != wanted:
            if run_start is not None and run_end is not None:
                runs.append((run_start, run_end))
                run_start = run_end = None
            continue
        if run_start is None:
            run_start, run_end = interval.start, interval.end
        elif run_end is not None and interval.start <= run_end + tolerance:
            run_end = max(run_end, interval.end)
        else:
            runs.append((run_start, run_end))
            run_start, run_end = interval.start, interval.end
    if run_start is not None and run_end is not None:
        runs.append((run_start, run_end))

    containing = [item for item in intervals if item.start <= now <= item.end]
    if containing:
        current = max(containing, key=lambda item: item.start)
    else:
        current = max(intervals, key=lambda item: (item.end, item.start))
        if current.start > now or now - current.end > freshness:
            current = None

    current_run: tuple[datetime, datetime] | None = None
    if current is not None and current.state.casefold() == wanted:
        current_run = next(
            (
                run
                for run in runs
                if run[0] <= current.start and run[1] >= current.end
            ),
            None,
        )

    return [
        SetupEpisode(start, None if (start, end) == current_run else end)
        for start, end in runs
    ]


def current_setup_start(
    rows: list[dict],
    now: datetime,
    setup_state: str,
    freshness: timedelta,
) -> datetime | None:
    """Return the start of the current continuous setup interval, if data is fresh."""
    current = next(
        (
            episode
            for episode in setup_episodes(rows, now, setup_state, freshness)
            if episode.is_current
        ),
        None,
    )
    return current.start if current is not None else None


def parse_positive_number(name: str, raw_value: object) -> float:
    try:
        value = float(str(raw_value).strip())
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        raise MonitorError(f"{name} должен быть положительным числом.")
    return value


def positive_number(name: str, default: str) -> float:
    return parse_positive_number(name, os.environ.get(name, default))


def timing_config_contents(threshold: float, cooldown: float) -> str:
    return (
        "[monitor]\n"
        "# Время первой проверки наладки, в минутах. Первое сообщение говорит о 60 мин.\n"
        f"threshold_minutes = {threshold:g}\n"
        "# Интервал до второй и последующих проверок, в минутах.\n"
        f"cooldown_minutes = {cooldown:g}\n"
    )


def load_timing_config(path: Path) -> tuple[float, float]:
    if not path.exists():
        contents = timing_config_contents(55, 30)
        try:
            path.write_text(contents, encoding="utf-8")
        except OSError:
            raise MonitorError(f"Не удалось создать файл настроек {path.name}.") from None
        logger.info("Создан файл настроек %s", path)

    parser = configparser.ConfigParser(interpolation=None)
    try:
        with path.open("r", encoding="utf-8") as config_file:
            parser.read_file(config_file)
    except (OSError, configparser.Error) as exc:
        raise MonitorError(f"Не удалось прочитать {path.name}: {exc}") from None
    if not parser.has_section("monitor"):
        raise MonitorError(f"В {path.name} отсутствует секция [monitor].")

    missing = [
        key
        for key in ("threshold_minutes", "cooldown_minutes")
        if not parser.has_option("monitor", key)
    ]
    if missing:
        raise MonitorError(f"В {path.name} отсутствуют параметры: {', '.join(missing)}.")
    threshold = parse_positive_number(
        "threshold_minutes", parser.get("monitor", "threshold_minutes")
    )
    cooldown = parse_positive_number(
        "cooldown_minutes", parser.get("monitor", "cooldown_minutes")
    )
    return threshold, cooldown


@dataclass(frozen=True)
class MonitorConfig:
    base_dir: Path
    chat_id: int
    setup_state: str
    threshold: timedelta
    cooldown: timedelta
    freshness: timedelta
    operator_signal: str
    database_path: Path
    history_path: Path
    timezone: ZoneInfo

    @classmethod
    def from_env(cls, base_dir: Path) -> "MonitorConfig":
        threshold_minutes, cooldown_minutes = load_timing_config(
            base_dir / TIMING_CONFIG_NAME
        )
        try:
            chat_id = int(os.environ.get("WINNUM_SETUP_CHAT_ID", "2059"))
        except ValueError:
            chat_id = 0
        if chat_id <= 0:
            raise MonitorError("WINNUM_SETUP_CHAT_ID должен быть положительным целым числом.")

        setup_state = os.environ.get("WINNUM_SETUP_STATE", "Наладка").strip()
        operator_signal = os.environ.get("WINNUM_SETUP_OPERATOR_SIGNAL", "A212").strip()
        if not setup_state:
            raise MonitorError("WINNUM_SETUP_STATE не должен быть пустым.")
        if not operator_signal:
            raise MonitorError("WINNUM_SETUP_OPERATOR_SIGNAL не должен быть пустым.")

        database_path = Path(
            os.environ.get("WINNUM_SETUP_DB_PATH", "winnum_setup_alerts.sqlite3")
        )
        if not database_path.is_absolute():
            database_path = base_dir / database_path

        history_path = Path(
            os.environ.get("WINNUM_SETUP_HISTORY_PATH", "logs/winnum_setup_history.csv")
        )
        if not history_path.is_absolute():
            history_path = base_dir / history_path

        timezone_name = os.environ.get("WINNUM_TIMEZONE", "Europe/Moscow").strip()
        try:
            timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            raise MonitorError(f"Неизвестный WINNUM_TIMEZONE: {timezone_name}") from None

        return cls(
            base_dir=base_dir,
            chat_id=chat_id,
            setup_state=setup_state,
            threshold=timedelta(minutes=threshold_minutes),
            cooldown=timedelta(minutes=cooldown_minutes),
            freshness=timedelta(
                minutes=positive_number("WINNUM_SETUP_FRESHNESS_MINUTES", "10")
            ),
            operator_signal=operator_signal,
            database_path=database_path,
            history_path=history_path,
            timezone=timezone,
        )


class AlertStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS setup_alerts (
                    product_id TEXT PRIMARY KEY,
                    product_name TEXT NOT NULL,
                    episode_started_at TEXT NOT NULL,
                    last_sent_at TEXT NOT NULL,
                    message_id INTEGER
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS setup_episode_alerts (
                    product_id TEXT NOT NULL,
                    episode_started_at TEXT NOT NULL,
                    product_name TEXT NOT NULL,
                    first_sent_at TEXT,
                    repeat_sent_at TEXT,
                    last_sent_at TEXT,
                    message_id INTEGER,
                    completed_at TEXT,
                    history_logged_at TEXT,
                    PRIMARY KEY(product_id, episode_started_at)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS product_checks (
                    product_id TEXT PRIMARY KEY,
                    checked_at TEXT NOT NULL
                )
                """
            )
            # Old releases kept only one row per machine. An alert that was
            # already sent after 90 minutes satisfies both new milestones.
            connection.execute(
                """
                INSERT OR IGNORE INTO setup_episode_alerts(
                    product_id, episode_started_at, product_name,
                    first_sent_at, repeat_sent_at, last_sent_at, message_id
                )
                SELECT product_id, episode_started_at, product_name,
                       last_sent_at, last_sent_at, last_sent_at, message_id
                FROM setup_alerts
                """
            )
            connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @staticmethod
    def _stored_time(value: str) -> datetime:
        try:
            return datetime.fromisoformat(value)
        except (TypeError, ValueError):
            raise MonitorError("В базе уведомлений сохранено некорректное время.") from None

    @staticmethod
    def _episode_key(episode_started_at: datetime) -> str:
        return episode_started_at.isoformat(timespec="seconds")

    def last_check(self, product_id: str) -> datetime | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT checked_at FROM product_checks WHERE product_id = ?", (product_id,)
            ).fetchone()
        return None if row is None else self._stored_time(row[0])

    def set_last_check(self, product_id: str, checked_at: datetime) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO product_checks(product_id, checked_at) VALUES (?, ?)
                ON CONFLICT(product_id) DO UPDATE SET checked_at = excluded.checked_at
                """,
                (product_id, checked_at.isoformat(timespec="seconds")),
            )
            connection.commit()

    @classmethod
    def _alert_decision(
        cls,
        row: tuple[str | None, str | None, str | None] | None,
        duration: timedelta,
        is_current: bool,
        now: datetime,
        threshold: timedelta,
        cooldown: timedelta,
    ) -> int | None:
        first_sent = cls._stored_time(row[0]) if row and row[0] else None
        repeat_sent = cls._stored_time(row[1]) if row and row[1] else None
        last_sent = cls._stored_time(row[2]) if row and row[2] else None
        repeat_threshold = threshold + cooldown

        if duration < threshold:
            return None
        if first_sent is None:
            if not is_current and duration >= repeat_threshold:
                return REPEAT_MESSAGE_MINUTES
            return FIRST_MESSAGE_MINUTES
        if repeat_sent is None and duration >= repeat_threshold:
            return REPEAT_MESSAGE_MINUTES
        if is_current and repeat_sent is not None and last_sent is not None:
            if now >= last_sent + cooldown:
                return REPEAT_MESSAGE_MINUTES
        return None

    def _episode_alert_row(
        self, connection: sqlite3.Connection, product_id: str, episode_started_at: datetime
    ) -> tuple[str | None, str | None, str | None] | None:
        return connection.execute(
            """
            SELECT first_sent_at, repeat_sent_at, last_sent_at
            FROM setup_episode_alerts
            WHERE product_id = ? AND episode_started_at = ?
            """,
            (product_id, self._episode_key(episode_started_at)),
        ).fetchone()

    def pending_alert(
        self,
        product_id: str,
        episode_started_at: datetime,
        duration: timedelta,
        is_current: bool,
        now: datetime,
        threshold: timedelta,
        cooldown: timedelta,
    ) -> int | None:
        with closing(self._connect()) as connection:
            row = self._episode_alert_row(connection, product_id, episode_started_at)
        return self._alert_decision(
            row, duration, is_current, now, threshold, cooldown
        )

    def send_episode_alert_if_due(
        self,
        product_id: str,
        product_name: str,
        episode_started_at: datetime,
        episode_ended_at: datetime | None,
        duration: timedelta,
        now: datetime,
        threshold: timedelta,
        cooldown: timedelta,
        sender: Callable[[int], int | None],
    ) -> int | None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._episode_alert_row(connection, product_id, episode_started_at)
            decision = self._alert_decision(
                row,
                duration,
                episode_ended_at is None,
                now,
                threshold,
                cooldown,
            )
            if decision is None:
                connection.rollback()
                return None

            message_id = sender(decision)
            sent_at = now.isoformat(timespec="seconds")
            first_sent_at = row[0] if row else None
            repeat_sent_at = row[1] if row else None
            if decision == FIRST_MESSAGE_MINUTES:
                first_sent_at = sent_at
            else:
                first_sent_at = first_sent_at or sent_at
                repeat_sent_at = repeat_sent_at or sent_at
            connection.execute(
                """
                INSERT INTO setup_episode_alerts(
                    product_id, episode_started_at, product_name,
                    first_sent_at, repeat_sent_at, last_sent_at, message_id, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id, episode_started_at) DO UPDATE SET
                    product_name = excluded.product_name,
                    first_sent_at = excluded.first_sent_at,
                    repeat_sent_at = excluded.repeat_sent_at,
                    last_sent_at = excluded.last_sent_at,
                    message_id = excluded.message_id,
                    completed_at = COALESCE(
                        setup_episode_alerts.completed_at, excluded.completed_at
                    )
                """,
                (
                    product_id,
                    self._episode_key(episode_started_at),
                    product_name,
                    first_sent_at,
                    repeat_sent_at,
                    sent_at,
                    message_id,
                    episode_ended_at.isoformat(timespec="seconds")
                    if episode_ended_at is not None
                    else None,
                ),
            )
            connection.commit()
            return decision
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def completed_history_logged(
        self, product_id: str, episode_started_at: datetime
    ) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT history_logged_at FROM setup_episode_alerts
                WHERE product_id = ? AND episode_started_at = ?
                """,
                (product_id, self._episode_key(episode_started_at)),
            ).fetchone()
        return row is not None and row[0] is not None

    def mark_completed_history_logged(
        self,
        product_id: str,
        product_name: str,
        episode_started_at: datetime,
        episode_ended_at: datetime,
        checked_at: datetime,
    ) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO setup_episode_alerts(
                    product_id, episode_started_at, product_name,
                    completed_at, history_logged_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(product_id, episode_started_at) DO UPDATE SET
                    product_name = excluded.product_name,
                    completed_at = excluded.completed_at,
                    history_logged_at = excluded.history_logged_at
                """,
                (
                    product_id,
                    self._episode_key(episode_started_at),
                    product_name,
                    episode_ended_at.isoformat(timespec="seconds"),
                    checked_at.isoformat(timespec="seconds"),
                ),
            )
            connection.commit()


class SetupHistoryLog:
    HEADER = (
        "checked_at",
        "equipment_id",
        "equipment_name",
        "setup_started_at",
        "setup_ended_at",
        "duration_minutes",
        "status",
    )

    def __init__(self, path: Path):
        self.path = path

    def append(
        self,
        checked_at: datetime,
        product_id: str,
        product_name: str,
        episode_started_at: datetime,
        episode_ended_at: datetime | None,
        duration: timedelta,
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new_file = not self.path.exists() or self.path.stat().st_size == 0
        encoding = "utf-8-sig" if new_file else "utf-8"
        mode = "w" if new_file else "a"
        try:
            with self.path.open(mode, encoding=encoding, newline="") as target:
                writer = csv.writer(target)
                if new_file:
                    writer.writerow(self.HEADER)
                writer.writerow(
                    (
                        checked_at.isoformat(timespec="seconds"),
                        product_id,
                        product_name,
                        episode_started_at.isoformat(timespec="seconds"),
                        episode_ended_at.isoformat(timespec="seconds")
                        if episode_ended_at is not None
                        else "",
                        f"{duration.total_seconds() / 60:.2f}",
                        "completed" if episode_ended_at is not None else "active",
                    )
                )
        except OSError as exc:
            raise MonitorError(f"Не удалось записать журнал наладок: {exc}") from None


class BitrixMessenger:
    def __init__(
        self,
        base_dir: Path,
        chat_id: int | None,
        session: requests.Session | None = None,
        *,
        dialog_id: str | None = None,
    ):
        self.webhook_url = os.environ.get("BITRIX24_WEBHOOK_URL", "").strip().rstrip("/")
        self.bot_token = os.environ.get("BITRIX24_BOT_TOKEN", "").strip()
        self.bot_id = self._resolve_bot_id(base_dir)
        self.chat_id = chat_id
        self.dialog_id = normalize_dialog_id(dialog_id if dialog_id is not None else f"chat{chat_id}")
        self.timeout = positive_number("BITRIX24_REQUEST_TIMEOUT", "60")
        self.session = session or requests.Session()

        parsed = urlparse(self.webhook_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise MonitorError("BITRIX24_WEBHOOK_URL должен быть полным HTTPS URL вебхука.")
        if not self.bot_token:
            raise MonitorError("BITRIX24_BOT_TOKEN не настроен.")
        self.outbox = Outbox(base_dir, self.webhook_url, self.bot_id)

    @staticmethod
    def _resolve_bot_id(base_dir: Path) -> int:
        value = os.environ.get("BITRIX24_BOT_ID", "").strip()
        if value:
            try:
                bot_id = int(value)
            except ValueError:
                bot_id = 0
            if bot_id > 0:
                return bot_id
            raise MonitorError("BITRIX24_BOT_ID должен быть положительным целым числом.")

        database_path = Path(
            os.environ.get("BITRIX24_DB_PATH", "bitrix_bot.sqlite3")
        )
        if not database_path.is_absolute():
            database_path = base_dir / database_path
        try:
            connection = sqlite3.connect(f"file:{database_path.as_posix()}?mode=ro", uri=True)
            try:
                row = connection.execute(
                    "SELECT value FROM bot_settings WHERE key = 'bot_id'"
                ).fetchone()
            finally:
                connection.close()
            bot_id = int(row[0]) if row else 0
        except (OSError, sqlite3.Error, TypeError, ValueError):
            bot_id = 0
        if bot_id <= 0:
            raise MonitorError(
                "Не найден ID бота. Задайте BITRIX24_BOT_ID или положите его SQLite рядом с программой."
            )
        return bot_id

    def send(self, message: str) -> int | None:
        url = f"{self.webhook_url}/imbot.v2.Chat.Message.send.json"
        payload = {
            "botId": self.bot_id,
            "botToken": self.bot_token,
            "dialogId": self.dialog_id,
            "fields": {"message": message, "urlPreview": False},
        }
        try:
            response = self.session.post(
                url,
                json=payload,
                headers={"Accept": "application/json"},
                timeout=self.timeout,
            )
            response.raise_for_status()
            data = response.json()
        except requests.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            suffix = f" (HTTP {status})" if status else ""
            raise MonitorError(f"Не удалось отправить сообщение в Битрикс24{suffix}.") from None
        except ValueError:
            raise MonitorError("Битрикс24 вернул некорректный JSON.") from None
        if not isinstance(data, dict) or data.get("error"):
            code = clean_text(data.get("error"), 100) if isinstance(data, dict) else "invalid_response"
            raise MonitorError(f"Битрикс24 отклонил отправку сообщения: {code}.")
        result = data.get("result")
        if not isinstance(result, dict):
            raise MonitorError("Битрикс24 не вернул данные отправленного сообщения.")
        raw_id = result.get("id")
        message_id = int(raw_id) if raw_id is not None else None
        self.outbox.record(self.dialog_id, message_id, message)
        return message_id


class SetupMonitor:
    def __init__(
        self,
        config: MonitorConfig,
        client: WinnumClient,
        store: AlertStore,
        messenger: BitrixMessenger | None,
        history: SetupHistoryLog,
    ):
        self.config = config
        self.client = client
        self.store = store
        self.messenger = messenger
        self.history = history

    def operator_name(self, product: dict) -> str:
        try:
            row = self.client.latest_signal(product, self.config.operator_signal)
        except WinnumError as exc:
            logger.warning("Не удалось получить оператора для %r: %s", product["name"], exc)
            return UNKNOWN_OPERATOR
        value = row.get("value") if isinstance(row, dict) else ""
        return operator_display_name(value)

    def alert_message(self, product_name: str, operator: str, label: int) -> str:
        return (
            f"Зафиксирована наладка больше {label} мин\n"
            f"Оборудование: {product_name}, оператор {operator}"
        )

    def run(self, now: datetime | None = None, dry_run: bool = False) -> dict[str, int]:
        if now is None:
            now = datetime.now(self.config.timezone)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=self.config.timezone)
        else:
            now = now.astimezone(self.config.timezone)
        local_now = now.replace(tzinfo=None)
        end_date: date = local_now.date()

        products = self.client.products()
        if not products:
            raise WinnumError("Winnum не вернул доступное оборудование приложения.")

        summary = {
            "checked": 0,
            "active": 0,
            "completed": 0,
            "logged": 0,
            "sent": 0,
            "suppressed": 0,
            "errors": 0,
        }
        for product in products:
            summary["checked"] += 1
            product_id = product["id"]
            product_name = clean_text(product["name"])
            try:
                start_date: date = (local_now - timedelta(days=1)).date()
                rows = self.client.states(product, start_date, end_date)
                episodes = setup_episodes(
                    rows, local_now, self.config.setup_state, self.config.freshness
                )
                candidates = [
                    episode
                    for episode in episodes
                    if episode.is_current
                    or (
                        episode.end is not None
                        and local_now - COMPLETED_SETUP_LOOKBACK
                        <= episode.end
                        <= local_now
                    )
                ]

                for episode in candidates:
                    duration = episode.duration_at(local_now)
                    if duration < self.config.threshold:
                        continue
                    episode_started_at = episode.start.replace(tzinfo=self.config.timezone)
                    episode_ended_at = (
                        episode.end.replace(tzinfo=self.config.timezone)
                        if episode.end is not None
                        else None
                    )
                    if episode.is_current:
                        summary["active"] += 1
                        if not dry_run:
                            self.history.append(
                                now,
                                product_id,
                                product_name,
                                episode_started_at,
                                None,
                                duration,
                            )
                            summary["logged"] += 1
                    else:
                        summary["completed"] += 1
                        if not dry_run and not self.store.completed_history_logged(
                            product_id, episode_started_at
                        ):
                            self.history.append(
                                now,
                                product_id,
                                product_name,
                                episode_started_at,
                                episode_ended_at,
                                duration,
                            )
                            self.store.mark_completed_history_logged(
                                product_id,
                                product_name,
                                episode_started_at,
                                episode_ended_at,
                                now,
                            )
                            summary["logged"] += 1

                    if dry_run:
                        label = self.store.pending_alert(
                            product_id,
                            episode_started_at,
                            duration,
                            episode.is_current,
                            now,
                            self.config.threshold,
                            self.config.cooldown,
                        )
                        if label is not None:
                            message = self.alert_message(
                                product_name, self.operator_name(product), label
                            )
                            logger.info(
                                "[DRY RUN] Было бы отправлено: %s",
                                message.replace("\n", " | "),
                            )
                        else:
                            summary["suppressed"] += 1
                        continue

                    if self.messenger is None:
                        raise MonitorError("Не настроен клиент Битрикс24.")

                    operator: str | None = None

                    def send(label: int) -> int | None:
                        nonlocal operator
                        operator = operator or self.operator_name(product)
                        return self.messenger.send(
                            self.alert_message(product_name, operator, label)
                        )

                    sent_label = self.store.send_episode_alert_if_due(
                        product_id,
                        product_name,
                        episode_started_at,
                        episode_ended_at,
                        duration,
                        now,
                        self.config.threshold,
                        self.config.cooldown,
                        send,
                    )
                    if sent_label is not None:
                        summary["sent"] += 1
                        logger.info(
                            "Отправлено уведомление %d минут для оборудования %r",
                            sent_label,
                            product_name,
                        )
                    else:
                        summary["suppressed"] += 1

                if not dry_run:
                    self.store.set_last_check(product_id, now)
            except (MonitorError, WinnumError, KeyError) as exc:
                summary["errors"] += 1
                logger.error("Ошибка проверки оборудования %r: %s", product_name, exc)

        return summary


def configure_logging(base_dir: Path, verbose: bool = False) -> None:
    log_path = Path(
        os.environ.get("WINNUM_SETUP_LOG_PATH", "logs/winnum_setup_monitor.log")
    )
    if not log_path.is_absolute():
        log_path = base_dir / log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(
        log_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        handlers=[file_handler, console_handler],
        force=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Проверяет длительные наладки Winnum и уведомляет чат Битрикс24."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="проверить Winnum без отправки и без записи времени уведомления",
    )
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    base_dir = runtime_dir()
    load_environment(base_dir)
    configure_logging(base_dir, args.verbose)
    try:
        config = MonitorConfig.from_env(base_dir)
        client = WinnumClient(WinnumConfig.from_env())
        store = AlertStore(config.database_path)
        history = SetupHistoryLog(config.history_path)
        messenger = None if args.dry_run else BitrixMessenger(base_dir, config.chat_id)
        summary = SetupMonitor(config, client, store, messenger, history).run(dry_run=args.dry_run)
        logger.info(
            "Проверка завершена: checked=%d active=%d completed=%d logged=%d sent=%d suppressed=%d errors=%d",
            summary["checked"],
            summary["active"],
            summary["completed"],
            summary["logged"],
            summary["sent"],
            summary["suppressed"],
            summary["errors"],
        )
        return 1 if summary["errors"] else 0
    except (MonitorError, WinnumError) as exc:
        logger.error("Проверка не выполнена: %s", exc)
        return 1
    except Exception:
        logger.exception("Непредвиденная ошибка проверки")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
