import unittest
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from winnum_weekly_digest import (
    DigestCalculator,
    DigestConfig,
    DigestStore,
    PRODUCTIVE_STATES,
    brigade_shift_snapshots,
    completed_weeks,
    format_digest,
    infer_shift_brigades,
    operator_info,
    operator_segments,
    shift_window,
    validated_states,
    inactive_excess,
    weekly_segments,
)


def state(start, end, tag):
    return {"START": start, "END": end, "TAG": tag}


class FakeClient:
    def products(self):
        return [{"id": "one", "name": "3.3.03_Станок 1", "ProductUUID": "uuid-1"}]

    def states(self, product, start, end):
        return [
            state("24.11.2026 10:00:00", "24.11.2026 11:00:00", "Наладка"),
            state(
                "01.12.2026 08:00:00",
                "01.12.2026 11:00:00",
                "Программа выполняется",
            ),
            state("01.12.2026 11:00:00", "01.12.2026 12:30:00", "Наладка"),
            state(
                "01.12.2026 12:30:00",
                "01.12.2026 20:00:00",
                "Программа выполняется",
            ),
            state(
                "02.12.2026 08:00:00",
                "02.12.2026 10:00:00",
                "Программа выполняется",
            ),
        ]

    def signals(self, product, signal, start, end):
        return [
            {"event_time": "01.12.2026 07:59:00", "value": "Оператор не авторизован"},
            {"event_time": "01.12.2026 08:00:00", "value": "1. Иванов Иван"},
            {"event_time": "01.12.2026 20:30:00", "value": "Оператор не авторизован"},
            {"event_time": "02.12.2026 08:00:00", "value": "1.Иванов Иван"},
            {
                "event_time": "02.12.2026 09:00:00",
                "value": "Оператор не авторизован",
            },
            {
                "event_time": "02.12.2026 10:00:00",
                "value": "1.Иванов Иван",
            },
            {"event_time": "02.12.2026 19:01:00", "value": "1.Иванов Иван"},
        ]


class PeriodTests(unittest.TestCase):
    def test_shift_snapshots_count_distinct_users_and_keep_night_start_date(self):
        period, _ = completed_weeks(datetime(2026, 12, 7, 9))
        day = datetime(2026, 12, 1, 8)
        night = datetime(2026, 12, 1, 20)

        def history(user_at_day, user_at_night):
            return operator_segments([
                {"event_time": "01.12.2026 18:00:00", "value": "Оператор не авторизован"},
                {"event_time": "01.12.2026 19:00:00", "value": user_at_day},
                {"event_time": "02.12.2026 07:00:00", "value": user_at_night},
                {"event_time": "02.12.2026 07:01:00", "value": "", "_terminal": "1"},
            ], period, infer_anonymous_brigade=False)

        repeated = history("1.Иванов Иван", "1.Иванов Иван")
        first = history("4.Смирнов Сергей", "3.Смирнов Сергей")
        second = history("4.Волков Андрей", "3.Волков Андрей")
        self.assertNotIn(day, brigade_shift_snapshots([repeated, first], period))
        assignments = brigade_shift_snapshots([repeated, repeated, repeated, first, second], period)
        self.assertEqual(assignments[day].label, "01.12.2026_День – Смена 4 – Бондаренко Л.С.")
        self.assertEqual(assignments[night].label, "01.12.2026_Ночь – Смена 3 – Голунов Б.А.")
        self.assertEqual(assignments[night].snapshot, datetime(2026, 12, 2, 7))

    def test_stale_login_needs_agreement_from_other_machines(self):
        period, _ = completed_weeks(datetime(2026, 12, 7, 9))
        night = datetime(2026, 12, 1, 20)

        def history(*changes):
            return operator_segments([
                {"event_time": f"01.12.2026 {moment}", "value": value}
                for moment, value in changes
            ], period, infer_anonymous_brigade=False)

        stale = history(("19:30:00", "1.Иванов Иван"), ("20:10:00", "1. Иванов Иван"))
        first = history(("19:45:00", "1.Петров Пётр"), ("20:02:00", "2.Сидоров Сидор"))
        second = history(("19:50:00", "1.Смирнов Сергей"), ("20:05:00", "2.Попов Павел"))
        dissent = history(("19:45:00", "1.Кузнецов Игорь"), ("20:01:00", "3.Волков Василий"))

        self.assertNotIn(night, infer_shift_brigades([stale, first])[0])
        self.assertNotIn(night, infer_shift_brigades([stale, first, dissent])[0])
        result = infer_shift_brigades([stale, first, second, dissent])
        self.assertEqual([assignment[night] for assignment in result], [2, 2, 2, 3])

    def test_anonymous_segment_uses_shift_assignment_across_boundary(self):
        period, _ = completed_weeks(datetime(2026, 12, 7, 9))
        segments = operator_segments([
            {"event_time": "01.12.2026 19:40:00", "value": "1.Оператор не авторизован"},
            {"event_time": "01.12.2026 21:00:00", "value": "", "_terminal": "1"},
        ], period, infer_anonymous_brigade=False)
        night = datetime(2026, 12, 1, 20)
        attributed = list(weekly_segments(segments, period, {night: 2}))
        self.assertEqual([(segment.end, segment.operator.brigade) for segment in attributed], [
            (night, None), (datetime(2026, 12, 1, 21), 2),
        ])

    def test_inactive_excess_applies_once_per_continuous_state(self):
        period, _ = completed_weeks(datetime(2026, 12, 7, 9))
        intervals = validated_states([
            state("30.11.2026 07:55:00", "30.11.2026 08:02:00", "Станок включен"),
            state("30.11.2026 08:02:00", "30.11.2026 08:04:00", "Станок включен"),
            state("30.11.2026 08:04:00", "30.11.2026 08:07:00", "Режим jog"),
            state("30.11.2026 08:07:00", "30.11.2026 08:12:00", "Режим MPG Sim"),
            state("30.11.2026 08:12:00", "30.11.2026 08:30:00", "Наладка"),
        ])
        self.assertEqual(list(inactive_excess(intervals, period)), [
            (datetime(2026, 11, 30, 8), datetime(2026, 11, 30, 8, 4)),
            (datetime(2026, 11, 30, 8, 10), datetime(2026, 11, 30, 8, 12)),
        ])

    def test_only_two_machine_states_are_productive(self):
        self.assertEqual(
            PRODUCTIVE_STATES,
            {"Станок под нагрузкой", "Программа выполняется"},
        )

    def test_completed_week_uses_08_00_production_boundary(self):
        zone = ZoneInfo("Europe/Moscow")
        current, previous = completed_weeks(datetime(2026, 12, 7, 9, tzinfo=zone))
        self.assertEqual(current.start, datetime(2026, 11, 30, 8))
        self.assertEqual(current.end, datetime(2026, 12, 7, 8))
        self.assertEqual(current.label, "30.11.2026–06.12.2026")
        self.assertEqual(previous.label, "23.11.2026–29.11.2026")

        before_boundary, _ = completed_weeks(
            datetime(2026, 12, 7, 7, tzinfo=zone)
        )
        self.assertEqual(before_boundary.label, "23.11.2026–29.11.2026")

    def test_night_shift_belongs_to_its_start_date(self):
        self.assertEqual(
            shift_window(datetime(2026, 12, 6, 21)),
            (datetime(2026, 12, 6, 20), datetime(2026, 12, 7, 8)),
        )
        self.assertEqual(
            shift_window(datetime(2026, 12, 7, 7)),
            (datetime(2026, 12, 6, 20), datetime(2026, 12, 7, 8)),
        )

    def test_operator_number_and_unauthorized_value_are_parsed(self):
        operator = operator_info("3. Кружков Сергей Николаевич (083-62306)")
        self.assertEqual(operator.display_name, "3.Кружков Сергей Николаевич")
        self.assertEqual(operator.brigade, 3)
        self.assertTrue(operator.authorized)
        anonymous = operator_info("4.Оператор не авторизован")
        self.assertEqual(anonymous.brigade, 4)
        self.assertFalse(anonymous.authorized)

    def test_operator_registration_is_not_cut_at_shift_boundary(self):
        period, _ = completed_weeks(datetime(2026, 12, 1, 12))
        rows = [
            {
                "event_time": "28.11.2026 07:57:42",
                "value": "2. Мальцев Максим Леонидович",
            },
            {
                "event_time": "29.11.2026 07:25:36",
                "value": "Оператор не авторизован",
            },
        ]
        segments = operator_segments(rows, period)
        self.assertEqual(segments[0].start, datetime(2026, 11, 28, 7, 57, 42))
        self.assertEqual(segments[0].end, datetime(2026, 11, 29, 7, 25, 36))
        self.assertGreater(
            (segments[0].end - segments[0].start).total_seconds() / 60,
            1400,
        )


class DigestCalculationTests(unittest.TestCase):
    def test_top_rank_uses_selected_states_and_sums_machine_minutes(self):
        class RankingClient(FakeClient):
            def products(self):
                return super().products() + [{"id": "two", "name": "3.3.16_Станок 2"}]

            def states(self, product, start, end):
                if product["id"] == "two":
                    return [
                        state("01.12.2026 08:00:00", "01.12.2026 08:20:00", "Станок под нагрузкой"),
                        state("01.12.2026 08:20:00", "01.12.2026 08:40:00", "Режим MPG Sim"),
                        state("01.12.2026 08:40:00", "01.12.2026 09:00:00", "MPG Sim"),
                        state("01.12.2026 09:00:00", "01.12.2026 09:10:00", "Отсутствует оператор"),
                        state("01.12.2026 09:10:00", "01.12.2026 09:20:00", "Нет плана"),
                    ]
                rows = [state("01.12.2026 08:00:00", "01.12.2026 09:00:00", "Программа выполняется")]
                cursor = datetime(2026, 12, 1, 9)
                for tag in (
                    "Работа на другом оборудовании", "Наладка", "Станок включён",
                    "Остановка подачи", "Режим jog", "Замер инструмента",
                    "Режим MDA", "Аварийная остановка",
                ):
                    boundary = cursor + timedelta(minutes=10)
                    rows.append(state(cursor.isoformat(sep=" "), boundary.isoformat(sep=" "), tag))
                    cursor = boundary
                return rows

        config = DigestConfig(Path.cwd(), 764827, "Наладка", "A212", Path("unused.sqlite3"),
                              ZoneInfo("Europe/Moscow"))
        data = DigestCalculator(RankingClient(), config).calculate(datetime(2026, 12, 7, 9))
        self.assertAlmostEqual(data["top_operators"][0]["productivity"], 80 / 210 * 100)
        self.assertEqual(data["top_operators"][0]["machine_count"], 2)
        self.assertAlmostEqual(data["bottom_operators"][0]["downtime"], 140 / 220 * 100)

    def test_operator_machine_count_includes_machines_without_downtime(self):
        class TwoMachineClient(FakeClient):
            def products(self):
                return super().products() + [{"id": "two", "name": "3.3.16_Станок 2"}]

            def states(self, product, start, end):
                if product["id"] == "two":
                    return [state("01.12.2026 08:00:00", "01.12.2026 10:00:00", "Станок под нагрузкой")]
                return super().states(product, start, end)

        config = DigestConfig(Path.cwd(), 764827, "Наладка", "A212", Path("unused.sqlite3"),
                              ZoneInfo("Europe/Moscow"))
        data = DigestCalculator(TwoMachineClient(), config).calculate(datetime(2026, 12, 7, 9))
        self.assertEqual(data["top_operators"][0]["machine_count"], 2)
        row = data["bottom_operators"][0]
        self.assertEqual(row["machine_count"], 2)
        self.assertEqual(row["downtime_machines"], ["3.3.03"])

    def test_unregistered_downtime_ranks_brigades_and_splits_at_shift_boundary(self):
        class ShiftClient(FakeClient):
            def states(self, product, start, end):
                return [
                    state("01.12.2026 19:55:00", "01.12.2026 20:07:00", "Режим jog"),
                    state("01.12.2026 20:07:00", "01.12.2026 20:35:00", "Программа выполняется"),
                ]

            def signals(self, product, signal, start, end):
                return [
                    {"event_time": "01.12.2026 19:54:00", "value": "Оператор не авторизован"},
                    {"event_time": "01.12.2026 19:55:00", "value": "1. Иванов Иван"},
                    {"event_time": "01.12.2026 20:00:00", "value": "2. Петров Пётр"},
                    {"event_time": "01.12.2026 20:07:00", "value": "2. Петров Пётр"},
                ]

        config = DigestConfig(Path.cwd(), 764827, "Наладка", "A212", Path("unused.sqlite3"),
                              ZoneInfo("Europe/Moscow"))
        data = DigestCalculator(ShiftClient(), config).calculate(datetime(2026, 12, 7, 9))
        self.assertEqual(
            [(row["number"], row["minutes"], row["share"]) for row in data["unregistered_downtime"]],
            [(1, 2, 40), (2, 7, 20), (3, 0, None), (4, 0, None)],
        )
        self.assertIn("Бригада №2 (Сыров И.Г.) – 20,0%", format_digest(data))

    def test_digest_calculates_all_seven_sections(self):
        zone = ZoneInfo("Europe/Moscow")
        config = DigestConfig(
            base_dir=Path.cwd(),
            chat_id=764827,
            setup_state="Наладка",
            operator_signal="A212",
            database_path=Path("unused.sqlite3"),
            timezone=zone,
        )
        data = DigestCalculator(FakeClient(), config).calculate(
            datetime(2026, 12, 7, 9, tzinfo=zone)
        )
        message = format_digest(data)

        self.assertIn("30.11.2026–06.12.2026", message)
        self.assertIn("1.Иванов Иван – 88,5% продуктивности (станков обслужено: 1)", message)
        self.assertIn("бригада – №1, бригадир Ермолов М.И.", message)
        self.assertNotIn("Ермолов М.И..", message)
        self.assertIn("Общий КИМ – 89,3%", message)
        self.assertIn("Наладка – 90 мин.", message)
        self.assertIn("увеличилось на 50,0%: с 60 мин. до 90 мин.", message)
        self.assertIn("1.Иванов Иван – 11,5% простоя – 3.3.03 (станков обслужено: 1)", message)
        self.assertIn("1) Доля незарегистрированного простоя по бригадам:", message)
        self.assertIn("2) Лучшими операторами были:", message)
        self.assertIn("6) Наивысший простой оборудования:", message)
        self.assertIn("7) В этих бригадах больше всего ценят анонимность:", message)
        self.assertIn("Бригада №1 (Ермолов М.И.) – 60 мин.", message)

        data["previous_setup_average"] = 17.431
        data["current_setup_average"] = 172.974
        self.assertIn("увеличилось на 892,4%: с 17,43 мин. до 172,97 мин.", format_digest(data))


class DigestStoreTests(unittest.TestCase):
    def test_same_week_is_sent_only_once(self):
        path = Path.cwd() / f".test_weekly_digest_{uuid4().hex}.sqlite3"
        self.addCleanup(path.unlink, missing_ok=True)
        store = DigestStore(path)
        sent = []

        def sender():
            sent.append(True)
            return len(sent)

        now = datetime(2026, 12, 7, 9)
        self.assertTrue(store.send_once("2026-11-30", now, "text", sender))
        self.assertFalse(store.send_once("2026-11-30", now, "text", sender))
        self.assertTrue(
            store.send_once("2026-11-30", now, "text", sender, force=True)
        )
        self.assertEqual(len(sent), 2)


if __name__ == "__main__":
    unittest.main()
