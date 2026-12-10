import csv
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4
from zoneinfo import ZoneInfo

from winnum_setup_monitor import (
    AlertStore,
    MonitorConfig,
    SetupHistoryLog,
    SetupMonitor,
    current_setup_start,
    load_timing_config,
    operator_display_name,
    setup_episodes,
)


PRODUCTS = [
    {"id": "machine-1", "name": "Станок 1", "ProductUUID": "uuid-1"},
    {"id": "machine-2", "name": "Станок 2", "ProductUUID": "uuid-2"},
]


def setup_state(start, end, tag="Наладка"):
    return {"START": start, "END": end, "TAG": tag}


class TemporaryFilesMixin:
    def temp_path(self, suffix):
        path = Path.cwd() / f".test_setup_monitor_{uuid4().hex}{suffix}"
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def database_path(self):
        path = self.temp_path(".sqlite3")
        self.addCleanup(Path(str(path) + "-wal").unlink, missing_ok=True)
        self.addCleanup(Path(str(path) + "-shm").unlink, missing_ok=True)
        return path


class SetupEpisodeTests(unittest.TestCase):
    def test_operator_signal_is_reduced_to_person_name(self):
        self.assertEqual(
            operator_display_name(
                "3. Федоровский Владислав Романович (083-62306)"
            ),
            "3.Федоровский Владислав Романович",
        )
        self.assertEqual(
            operator_display_name("1.Кружков Сергей Николаевич"),
            "1.Кружков Сергей Николаевич",
        )

    def test_continuous_setup_is_joined_across_midnight(self):
        now = datetime(2026, 11, 24, 1, 40)
        rows = [
            setup_state("23.11.2026 23:00:00", "24.11.2026 00:00:00"),
            setup_state("24.11.2026 00:00:00", "24.11.2026 01:40:00"),
        ]
        self.assertEqual(
            current_setup_start(rows, now, "Наладка", timedelta(minutes=10)),
            datetime(2026, 11, 23, 23),
        )

    def test_completed_87_minute_setup_is_found_after_work_started(self):
        now = datetime(2026, 11, 24, 11, 30)
        rows = [
            setup_state("24.11.2026 10:00:00", "24.11.2026 11:27:00"),
            setup_state(
                "24.11.2026 11:27:00", "24.11.2026 11:30:00", "Работа"
            ),
        ]

        episodes = setup_episodes(rows, now, "Наладка", timedelta(minutes=10))

        self.assertEqual(len(episodes), 1)
        self.assertFalse(episodes[0].is_current)
        self.assertEqual(episodes[0].end, datetime(2026, 11, 24, 11, 27))
        self.assertEqual(episodes[0].duration_at(now), timedelta(minutes=87))

    def test_stale_or_other_state_is_not_current_setup(self):
        now = datetime(2026, 11, 24, 12)
        stale = [setup_state("24.11.2026 09:00:00", "24.11.2026 11:40:00")]
        other = [
            setup_state(
                "24.11.2026 09:00:00", "24.11.2026 12:00:00", "Работа"
            )
        ]
        self.assertIsNone(
            current_setup_start(stale, now, "Наладка", timedelta(minutes=10))
        )
        self.assertIsNone(
            current_setup_start(other, now, "Наладка", timedelta(minutes=10))
        )


class TimingConfigTests(TemporaryFilesMixin, unittest.TestCase):
    def test_config_is_created_with_locked_values_and_can_be_edited(self):
        path = self.temp_path(".ini")

        self.assertEqual(load_timing_config(path), (55, 30))
        self.assertIn("threshold_minutes = 55", path.read_text(encoding="utf-8"))
        self.assertIn("cooldown_minutes = 30", path.read_text(encoding="utf-8"))

        path.write_text(
            "[monitor]\nthreshold_minutes = 70\ncooldown_minutes = 40\n",
            encoding="utf-8",
        )
        self.assertEqual(load_timing_config(path), (70, 40))


class AlertStoreTests(TemporaryFilesMixin, unittest.TestCase):
    def setUp(self):
        self.path = self.database_path()
        self.store = AlertStore(self.path)
        self.start = datetime(2026, 11, 24, 10, tzinfo=timezone.utc)
        self.threshold = timedelta(minutes=55)
        self.cooldown = timedelta(minutes=30)
        self.sent_labels = []

    def send(self, label):
        self.sent_labels.append(label)
        return len(self.sent_labels)

    def alert(self, duration_minutes, *, current=True, product="one"):
        now = self.start + timedelta(minutes=duration_minutes)
        end = None if current else now
        return self.store.send_episode_alert_if_due(
            product,
            "Станок 1",
            self.start,
            end,
            timedelta(minutes=duration_minutes),
            now,
            self.threshold,
            self.cooldown,
            self.send,
        )

    def test_55_then_85_then_every_30_minutes(self):
        self.assertEqual(self.alert(55), 60)
        self.assertIsNone(self.alert(84))
        self.assertEqual(self.alert(85), 85)
        self.assertIsNone(self.alert(114))
        self.assertEqual(self.alert(115), 85)
        self.assertEqual(self.sent_labels, [60, 85, 85])

    def test_completed_87_minutes_gets_second_message_after_check_at_84(self):
        self.assertEqual(self.alert(84), 60)
        self.assertEqual(self.alert(87, current=False), 85)
        self.assertEqual(self.sent_labels, [60, 85])

    def test_machine_state_is_separate_and_persistent(self):
        self.assertEqual(self.alert(55, product="one"), 60)
        self.assertEqual(self.alert(55, product="two"), 60)
        reopened = AlertStore(self.path)
        self.assertEqual(
            reopened.pending_alert(
                "one",
                self.start,
                timedelta(minutes=85),
                True,
                self.start + timedelta(minutes=85),
                self.threshold,
                self.cooldown,
            ),
            85,
        )

    def test_old_alert_state_is_migrated_without_duplicate_message(self):
        path = self.database_path()
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                """
                CREATE TABLE setup_alerts (
                    product_id TEXT PRIMARY KEY,
                    product_name TEXT NOT NULL,
                    episode_started_at TEXT NOT NULL,
                    last_sent_at TEXT NOT NULL,
                    message_id INTEGER
                )
                """
            )
            connection.execute(
                "INSERT INTO setup_alerts VALUES (?, ?, ?, ?, ?)",
                (
                    "legacy",
                    "Станок",
                    self.start.isoformat(timespec="seconds"),
                    (self.start + timedelta(minutes=90)).isoformat(timespec="seconds"),
                    101,
                ),
            )
            connection.commit()
        finally:
            connection.close()

        migrated = AlertStore(path)

        self.assertIsNone(
            migrated.pending_alert(
                "legacy",
                self.start,
                timedelta(minutes=100),
                True,
                self.start + timedelta(minutes=100),
                self.threshold,
                self.cooldown,
            )
        )


class HistoryLogTests(TemporaryFilesMixin, unittest.TestCase):
    def test_csv_contains_check_time_duration_and_final_state(self):
        path = self.temp_path(".csv")
        history = SetupHistoryLog(path)
        zone = ZoneInfo("Europe/Moscow")
        start = datetime(2026, 11, 24, 10, tzinfo=zone)
        checked = datetime(2026, 11, 24, 11, 24, tzinfo=zone)
        history.append(
            checked, "one", "Станок 1", start, None, timedelta(minutes=84)
        )
        history.append(
            checked + timedelta(minutes=6),
            "one",
            "Станок 1",
            start,
            start + timedelta(minutes=87),
            timedelta(minutes=87),
        )

        with path.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.DictReader(source))
        self.assertEqual(
            [row["duration_minutes"] for row in rows], ["84.00", "87.00"]
        )
        self.assertEqual(
            [row["status"] for row in rows], ["active", "completed"]
        )
        self.assertEqual(
            rows[1]["setup_ended_at"], "2026-11-24T11:27:00+03:00"
        )


class SetupMonitorTests(TemporaryFilesMixin, unittest.TestCase):
    def setUp(self):
        self.zone = ZoneInfo("Europe/Moscow")
        self.database = self.database_path()
        self.history_path = self.temp_path(".csv")
        self.store = AlertStore(self.database)
        self.config = MonitorConfig(
            base_dir=Path.cwd(),
            chat_id=764827,
            setup_state="Наладка",
            threshold=timedelta(minutes=55),
            cooldown=timedelta(minutes=30),
            freshness=timedelta(minutes=10),
            operator_signal="A212",
            database_path=self.database,
            history_path=self.history_path,
            timezone=self.zone,
        )

    def monitor(self, client, messenger):
        return SetupMonitor(
            self.config,
            client,
            self.store,
            messenger,
            SetupHistoryLog(self.history_path),
        )

    def history_rows(self):
        if not self.history_path.exists():
            return []
        with self.history_path.open(encoding="utf-8-sig", newline="") as source:
            return list(csv.DictReader(source))

    def test_each_machine_gets_separate_first_message_and_log_row(self):
        now = datetime(2026, 11, 24, 12, tzinfo=self.zone)
        client = Mock()
        client.products.return_value = PRODUCTS
        client.states.return_value = [
            setup_state("24.11.2026 11:05:00", "24.11.2026 12:00:00")
        ]
        client.latest_signal.side_effect = [
            {"value": "1. Иванов"},
            {"value": "2.Петров"},
        ]
        messenger = Mock()
        messenger.send.side_effect = [101, 102]

        result = self.monitor(client, messenger).run(now)

        self.assertEqual(result["sent"], 2)
        self.assertEqual(result["logged"], 2)
        messages = [call.args[0] for call in messenger.send.call_args_list]
        self.assertTrue(
            messages[0].startswith("Зафиксирована наладка больше 60 мин\n")
        )
        self.assertIn("Оборудование: Станок 1, оператор 1.Иванов", messages[0])
        self.assertIn("Оборудование: Станок 2, оператор 2.Петров", messages[1])
        self.assertEqual(len(self.history_rows()), 2)

    def test_setup_shorter_than_55_minutes_is_not_logged(self):
        now = datetime(2026, 11, 24, 12, tzinfo=self.zone)
        client = Mock()
        client.products.return_value = [PRODUCTS[0]]
        client.states.return_value = [
            setup_state("24.11.2026 11:06:00", "24.11.2026 12:00:00")
        ]
        messenger = Mock()

        result = self.monitor(client, messenger).run(now)

        self.assertEqual(result["sent"], 0)
        self.assertEqual(result["logged"], 0)
        self.assertEqual(self.history_rows(), [])
        messenger.send.assert_not_called()

    def test_completed_setups_older_than_10_minutes_are_not_replayed(self):
        now = datetime(2026, 11, 24, 12, tzinfo=self.zone)
        self.store.set_last_check("machine-1", now - timedelta(days=1))
        client = Mock()
        client.products.return_value = [PRODUCTS[0]]
        client.states.return_value = [
            setup_state("24.11.2026 08:00:00", "24.11.2026 09:30:00"),
            setup_state(
                "24.11.2026 09:30:00", "24.11.2026 12:00:00", "Работа"
            ),
        ]
        messenger = Mock()

        result = self.monitor(client, messenger).run(now)

        self.assertEqual(result["completed"], 0)
        self.assertEqual(result["sent"], 0)
        self.assertEqual(result["logged"], 0)
        self.assertEqual(self.history_rows(), [])
        messenger.send.assert_not_called()

    def test_completed_87_minute_setup_after_84_minute_check_is_caught(self):
        start = datetime(2026, 11, 24, 10, tzinfo=self.zone)
        previous = datetime(2026, 11, 24, 11, 24, tzinfo=self.zone)
        self.store.set_last_check("machine-1", previous)
        self.store.send_episode_alert_if_due(
            "machine-1",
            "Станок 1",
            start,
            None,
            timedelta(minutes=84),
            previous,
            self.config.threshold,
            self.config.cooldown,
            lambda label: 100,
        )
        client = Mock()
        client.products.return_value = [PRODUCTS[0]]
        client.states.return_value = [
            setup_state("24.11.2026 10:00:00", "24.11.2026 11:27:00"),
            setup_state(
                "24.11.2026 11:27:00", "24.11.2026 11:30:00", "Работа"
            ),
        ]
        client.latest_signal.return_value = {"value": "Иванов"}
        messenger = Mock()
        messenger.send.return_value = 101

        result = self.monitor(client, messenger).run(
            datetime(2026, 11, 24, 11, 30, tzinfo=self.zone)
        )

        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["logged"], 1)
        self.assertIn("больше 85 мин", messenger.send.call_args.args[0])
        rows = self.history_rows()
        self.assertEqual(rows[0]["duration_minutes"], "87.00")
        self.assertEqual(rows[0]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
