"""Build and send a deterministic weekly Winnum digest to Bitrix24."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bitrix_delivery import weekly_digest_destination
from winnum_client import WinnumClient, WinnumConfig, WinnumError
from winnum_plan import DAY_SHIFT_START, INACTIVE_STATES, NIGHT_SHIFT_START
from winnum_setup_monitor import (
    BitrixMessenger,
    MonitorError,
    StateInterval,
    clean_text,
    load_environment,
    parse_timestamp,
    runtime_dir,
    state_intervals,
)


logger = logging.getLogger("winnum_weekly_digest")
PRODUCTIVE_STATES = frozenset({"Станок под нагрузкой", "Программа выполняется"})
OPERATOR_RANK_DOWNTIME = frozenset({
    "работа на другом оборудовании",
    "наладка",
    "станок включен",
    "остановка подачи",
    "режим jog",
    "замер инструмента",
    "режим mda",
    "аварийная остановка",
    "режим mpg sim",
    "mpg sim",
    "отсутствует оператор",
})
INACTIVE_GRACE = timedelta(minutes=3)
BRIGADE_LEADERS = {
    1: "Ермолов М.И.",
    2: "Сыров И.Г.",
    3: "Голунов Б.А.",
    4: "Бондаренко Л.С.",
}
UNAUTHORIZED_MARKERS = (
    "не авторизован",
    "нет оператора",
    "не зарегистрирован",
    "no operator",
)


@dataclass(frozen=True)
class WeekPeriod:
    start: datetime
    end: datetime

    @property
    def start_date(self) -> date:
        return self.start.date()

    @property
    def end_date(self) -> date:
        return (self.end - timedelta(days=1)).date()

    @property
    def key(self) -> str:
        return self.start_date.isoformat()

    @property
    def label(self) -> str:
        return f"{self.start_date:%d.%m.%Y}–{self.end_date:%d.%m.%Y}"


@dataclass(frozen=True)
class OperatorInfo:
    display_name: str
    brigade: int | None
    authorized: bool


@dataclass(frozen=True)
class OperatorSegment:
    start: datetime
    end: datetime
    operator: OperatorInfo


@dataclass(frozen=True)
class ShiftBrigade:
    start: datetime
    snapshot: datetime
    number: int

    @property
    def leader(self) -> str:
        return BRIGADE_LEADERS[self.number]

    @property
    def label(self) -> str:
        kind = "День" if self.start.hour == DAY_SHIFT_START else "Ночь"
        return f"{self.start:%d.%m.%Y}_{kind} – Смена {self.number} – {self.leader}"


@dataclass(frozen=True)
class DigestConfig:
    base_dir: Path
    chat_id: int | None
    setup_state: str
    operator_signal: str
    database_path: Path
    timezone: ZoneInfo
    dialog_id: str | None = None

    @classmethod
    def from_env(cls, base_dir: Path) -> "DigestConfig":
        try:
            dialog_id = weekly_digest_destination(base_dir)
        except (OSError, ValueError) as exc:
            raise MonitorError(f"Не удалось прочитать получателя дайджеста: {exc}") from None
        chat_id = int(dialog_id[4:]) if dialog_id.startswith("chat") else None

        database_path = Path(
            os.environ.get("WINNUM_DIGEST_DB_PATH", "winnum_weekly_digest.sqlite3")
        )
        if not database_path.is_absolute():
            database_path = base_dir / database_path
        timezone_name = os.environ.get("WINNUM_TIMEZONE", "Europe/Moscow").strip()
        try:
            timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            raise MonitorError(f"Неизвестный WINNUM_TIMEZONE: {timezone_name}") from None
        return cls(
            base_dir=base_dir,
            chat_id=chat_id,
            setup_state=os.environ.get("WINNUM_SETUP_STATE", "Наладка").strip(),
            operator_signal=os.environ.get(
                "WINNUM_SETUP_OPERATOR_SIGNAL", "A212"
            ).strip(),
            database_path=database_path,
            timezone=timezone,
            dialog_id=dialog_id,
        )


def completed_weeks(now: datetime) -> tuple[WeekPeriod, WeekPeriod]:
    local = now.replace(tzinfo=None)
    this_monday = datetime.combine(
        local.date() - timedelta(days=local.weekday()), time(DAY_SHIFT_START)
    )
    if local < this_monday:
        this_monday -= timedelta(days=7)
    current = WeekPeriod(this_monday - timedelta(days=7), this_monday)
    previous = WeekPeriod(this_monday - timedelta(days=14), this_monday - timedelta(days=7))
    return current, previous


def operator_info(value: object) -> OperatorInfo:
    raw = clean_text(value)
    brigade = None
    match = re.match(r"^([1-4])\.\s*(.*)$", raw)
    if match:
        brigade = int(match.group(1))
        raw = match.group(2).strip()
    raw = re.sub(r"\s*\([0-9-]+\)\s*$", "", raw).strip()
    folded = raw.casefold()
    unauthorized = (
        not raw
        or folded in {"0", "none", "null"}
        or any(marker in folded for marker in UNAUTHORIZED_MARKERS)
    )
    if unauthorized:
        return OperatorInfo("Неавторизованный сотрудник", brigade, False)
    display = f"{brigade}.{raw}" if brigade is not None else raw
    return OperatorInfo(display, brigade, True)


def shift_window(moment: datetime) -> tuple[datetime, datetime]:
    if moment.time() < time(DAY_SHIFT_START):
        start = datetime.combine(moment.date() - timedelta(days=1), time(NIGHT_SHIFT_START))
    elif moment.time() < time(NIGHT_SHIFT_START):
        start = datetime.combine(moment.date(), time(DAY_SHIFT_START))
    else:
        start = datetime.combine(moment.date(), time(NIGHT_SHIFT_START))
    return start, start + timedelta(hours=12)


def operator_segments(
    rows: list[dict], period: WeekPeriod, *, infer_anonymous_brigade: bool = True
) -> list[OperatorSegment]:
    events: dict[datetime, OperatorInfo | None] = {}
    for row in rows:
        try:
            moment = parse_timestamp(row["event_time"])
            events[moment] = None if row.get("_terminal") else operator_info(row["value"])
        except KeyError:
            raise WinnumError("В истории A212 отсутствуют время или значение.") from None
    ordered = sorted(events.items())
    segments: list[OperatorSegment] = []
    last_authorized: tuple[int, datetime] | None = None
    for index, (moment, info) in enumerate(ordered):
        if info is None:
            last_authorized = None
            continue
        inferred_brigade = False
        if info.authorized and info.brigade is not None:
            last_authorized = (info.brigade, moment)
        elif (infer_anonymous_brigade and not info.authorized and info.brigade is None
              and last_authorized is not None):
            brigade, authorized_at = last_authorized
            if shift_window(moment)[0] == shift_window(authorized_at)[0]:
                info = OperatorInfo(info.display_name, brigade, False)
                inferred_brigade = True

        next_moment = ordered[index + 1][0] if index + 1 < len(ordered) else period.end
        left = max(moment, period.start)
        right = min(next_moment, period.end)
        if inferred_brigade:
            right = min(right, shift_window(moment)[1])
        if right > left:
            segments.append(OperatorSegment(left, right, info))
    return segments


def validated_states(rows: list[dict]) -> list[StateInterval]:
    intervals = state_intervals(rows)
    for previous, current in zip(intervals, intervals[1:]):
        if previous.end > current.start:
            raise WinnumError(
                "Winnum вернул пересекающиеся состояния; расчёт остановлен."
            )
    return intervals


def setup_runs(
    intervals: list[StateInterval], setup_state: str,
    *, observed_until: datetime | None = None,
) -> list[tuple[datetime, datetime]]:
    wanted = setup_state.casefold()
    runs: list[tuple[datetime, datetime]] = []
    start: datetime | None = None
    end: datetime | None = None
    tolerance = timedelta(seconds=1)
    for interval in intervals:
        if interval.state.casefold() != wanted:
            if start is not None and end is not None:
                runs.append((start, end))
                start = end = None
            continue
        if start is None:
            start, end = interval.start, interval.end
        elif end is not None and interval.start <= end + tolerance:
            end = max(end, interval.end)
        else:
            runs.append((start, end))
            start, end = interval.start, interval.end
    if start is not None and end is not None:
        # A report over the current shift can end with an open setup rounded to seconds.
        if observed_until is None or end < observed_until - timedelta(seconds=1):
            runs.append((start, end))
    return runs


def completed_setup_minutes(
    intervals: list[StateInterval], setup_state: str, period: WeekPeriod,
    *, observed_until: datetime | None = None,
) -> list[float]:
    return [
        (end - start).total_seconds() / 60
        for start, end in setup_runs(intervals, setup_state, observed_until=observed_until)
        if period.start < end <= period.end
    ]


def overlap_minutes(left: datetime, right: datetime, start: datetime, end: datetime) -> float:
    return max(0.0, (min(right, end) - max(left, start)).total_seconds() / 60)


def inactive_excess(intervals: list[StateInterval], period: WeekPeriod):
    """Yield in-period time above the grace period for each continuous inactive state."""
    inactive = {state.casefold() for state in INACTIVE_STATES}
    run: StateInterval | None = None
    for interval in intervals:
        if interval.end <= interval.start:
            continue
        state = interval.state.casefold()
        if run and run.state == state and run.end == interval.start:
            run = StateInterval(run.start, interval.end, state)
            continue
        if run:
            left = max(run.start + INACTIVE_GRACE, period.start)
            right = min(run.end, period.end)
            if right > left:
                yield left, right
        run = StateInterval(interval.start, interval.end, state) if state in inactive else None
    if run:
        left = max(run.start + INACTIVE_GRACE, period.start)
        right = min(run.end, period.end)
        if right > left:
            yield left, right


def brigades_by_shift(segments: list[OperatorSegment]) -> dict[datetime, int]:
    votes: dict[datetime, Counter[int]] = defaultdict(Counter)
    for segment in segments:
        if segment.operator.authorized and segment.operator.brigade is not None:
            cursor = segment.start
            while cursor < segment.end:
                shift_start, shift_end = shift_window(cursor)
                boundary = min(segment.end, shift_end)
                votes[shift_start][segment.operator.brigade] += (boundary - cursor).total_seconds()
                cursor = boundary
    return {start: counts.most_common(1)[0][0] for start, counts in votes.items()}


def fresh_brigades(segments: list[OperatorSegment]) -> dict[datetime, set[int]]:
    """Only observed changes of login provide evidence for the shift in which they occur."""
    candidates: dict[datetime, set[int]] = defaultdict(set)
    previous = None
    for segment in segments:
        operator = segment.operator
        if (previous is not None and previous.end == segment.start
                and operator != previous.operator and operator.authorized and operator.brigade is not None):
            candidates[shift_window(segment.start)[0]].add(operator.brigade)
        previous = segment
    return candidates


def infer_shift_brigades(histories: list[list[OperatorSegment]]) -> list[dict[datetime, int]]:
    """Use unambiguous local changes and a majority of independent machine votes as fallback."""
    candidates_by_machine = [fresh_brigades(segments) for segments in histories]
    votes: dict[datetime, Counter[int]] = defaultdict(Counter)
    local_assignments = []
    for candidates in candidates_by_machine:
        local = {shift: next(iter(numbers)) for shift, numbers in candidates.items() if len(numbers) == 1}
        local_assignments.append(local)
        for shift, number in local.items():
            votes[shift][number] += 1

    consensus = {}
    for shift, counts in votes.items():
        number, support = counts.most_common(1)[0]
        if support >= 2 and support * 2 > sum(counts.values()):
            consensus[shift] = number
    return [consensus | local for local in local_assignments]


def brigade_shift_snapshots(
    histories: list[list[OperatorSegment]], period: WeekPeriod
) -> dict[datetime, ShiftBrigade]:
    """Find the strict majority of distinct authorized users at 19:00 and 07:00."""
    assignments = {}
    start, _ = shift_window(period.start)
    while start < period.end:
        snapshot = start + timedelta(hours=11)
        if period.start <= snapshot < period.end:
            by_user: dict[str, set[int | None]] = defaultdict(set)
            for history in histories:
                for segment in history:
                    if segment.start > snapshot:
                        break
                    operator = segment.operator
                    if segment.start <= snapshot < segment.end and operator.authorized:
                        name = operator.display_name
                        if operator.brigade is not None:
                            name = name.split(".", 1)[1]
                        by_user[name.casefold().replace("ё", "е")].add(operator.brigade)
                        break
            votes = Counter(
                next(iter(numbers)) for numbers in by_user.values()
                if len(numbers) == 1 and None not in numbers
            )
            if votes:
                number, support = votes.most_common(1)[0]
                if support * 2 > len(by_user):
                    assignments[start] = ShiftBrigade(start, snapshot, number)
        start += timedelta(hours=12)
    return assignments


def weekly_segments(
    segments: list[OperatorSegment], period: WeekPeriod, shift_brigades: dict[datetime, int]
) -> Iterator[OperatorSegment]:
    for segment in segments:
        left, right = max(segment.start, period.start), min(segment.end, period.end)
        if right <= left:
            continue
        if segment.operator.authorized:
            yield OperatorSegment(left, right, segment.operator)
            continue
        while left < right:
            shift_start, shift_end = shift_window(left)
            boundary = min(right, shift_end)
            operator = OperatorInfo(segment.operator.display_name, shift_brigades.get(shift_start), False)
            yield OperatorSegment(left, boundary, operator)
            left = boundary


def operator_state_overlaps(segments: list[OperatorSegment], intervals: list[StateInterval]):
    state_index = 0
    for segment in segments:
        while state_index < len(intervals) and intervals[state_index].end <= segment.start:
            state_index += 1
        index = state_index
        while index < len(intervals) and intervals[index].start < segment.end:
            interval = intervals[index]
            minutes = overlap_minutes(segment.start, segment.end, interval.start, interval.end)
            if minutes > 0:
                yield segment.operator, interval.state, minutes
            index += 1


class DigestCalculator:
    def __init__(self, client: WinnumClient, config: DigestConfig):
        self.client = client
        self.config = config

    def operator_history(self, product: dict, start: datetime, end: datetime) -> list[dict]:
        return self.read_operator_history(
            product, start, end,
            lambda machine, left, right: self.client.signals(
                machine, self.config.operator_signal, left, right
            ),
        )

    @staticmethod
    def read_operator_history(
        product: dict, start: datetime, end: datetime, fetch_signal: Callable
    ) -> list[dict]:
        """Fetch chatty A212 history in bounded chunks and keep only changes."""
        cursor = start
        compressed: list[dict] = []
        last_info: OperatorInfo | None = None
        last_seen: datetime | None = None
        last_sample: dict | None = None
        while cursor < end:
            # A212 is sampled very frequently. Three days stay safely below the
            # transport limit observed in production while avoiding 8 calls per machine.
            boundary = min(cursor + timedelta(days=3), end)
            rows = fetch_signal(product, cursor, boundary)
            for row in rows:
                try:
                    value = clean_text(row["value"])
                    moment = parse_timestamp(row["event_time"])
                except KeyError:
                    raise WinnumError(
                        "В истории A212 отсутствуют время или значение."
                    ) from None
                if last_seen is not None and moment < last_seen:
                    continue
                info = operator_info(value)
                if info != last_info:
                    if last_sample is not None:
                        compressed.append(last_sample)
                    compressed.append(row)
                    last_info = info
                last_sample = row
                last_seen = moment
            cursor = boundary
        if last_seen is not None:
            if last_sample is not None:
                compressed.append(last_sample)
            terminal = min(last_seen + timedelta(minutes=1), end)
            if terminal > last_seen:
                compressed.append(
                    {
                        "event_time": terminal.strftime("%Y-%m-%d %H:%M:%S.%f"),
                        "value": "",
                        "_terminal": "1",
                    }
                )
        return compressed

    def calculate(self, now: datetime) -> dict:
        current, previous = completed_weeks(now)
        products = self.client.products()
        if not products:
            raise WinnumError("Winnum не вернул доступное оборудование приложения.")

        operator_totals: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        operator_rank_downtime: Counter[str] = Counter()
        operator_machines: dict[str, set[str]] = defaultdict(set)
        operator_downtime_machines: dict[str, set[str]] = defaultdict(set)
        brigade_totals: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0])
        unregistered_by_brigade: Counter[int | None] = Counter()
        anonymous_productive: Counter[int] = Counter()
        unknown_anonymous_productive = 0.0
        downtime: Counter[str] = Counter()
        current_setups: list[float] = []
        previous_setups: list[float] = []

        state_from = previous.start_date - timedelta(days=1)
        state_till = current.end_date + timedelta(days=1)
        signal_from = current.start - timedelta(days=1)
        machine_states = []
        histories = []
        for product in products:
            intervals = validated_states(
                self.client.states(product, state_from, state_till)
            )
            signal_rows = self.operator_history(product, signal_from, current.end)
            histories.append(operator_segments(
                signal_rows, WeekPeriod(signal_from, current.end), infer_anonymous_brigade=False
            ))
            machine_states.append(intervals)

        assignments = infer_shift_brigades(histories)
        snapshot_assignments = brigade_shift_snapshots(histories, current)
        anonymous_brigades = {start: assignment.number for start, assignment in snapshot_assignments.items()}
        for product, intervals, history, brigade_by_shift in zip(products, machine_states, histories, assignments):
            segments = list(weekly_segments(history, current, anonymous_brigades))
            machine_number = re.match(r"\s*(\d+(?:\.\d+)+)", product["name"])
            current_setups.extend(
                completed_setup_minutes(intervals, self.config.setup_state, current)
            )
            previous_setups.extend(
                completed_setup_minutes(intervals, self.config.setup_state, previous)
            )

            for left, right in inactive_excess(intervals, current):
                cursor = left
                while cursor < right:
                    shift_start, shift_end = shift_window(cursor)
                    boundary = min(right, shift_end)
                    unregistered_by_brigade[brigade_by_shift.get(shift_start)] += (
                        boundary - cursor
                    ).total_seconds() / 60
                    cursor = boundary

            current_states = [
                interval
                for interval in intervals
                if interval.end > current.start and interval.start < current.end
            ]
            for interval in current_states:
                left = max(interval.start, current.start)
                right = min(interval.end, current.end)
                minutes = (right - left).total_seconds() / 60
                productive = interval.state in PRODUCTIVE_STATES
                if not productive:
                    downtime[clean_text(interval.state)] += minutes

                cursor = left
                while cursor < right:
                    shift_start, shift_end = shift_window(cursor)
                    boundary = min(right, shift_end)
                    brigade = brigade_by_shift.get(shift_start)
                    if brigade is not None:
                        portion = (boundary - cursor).total_seconds() / 60
                        brigade_totals[brigade][0] += portion
                        if productive:
                            brigade_totals[brigade][1] += portion
                    cursor = boundary

            for operator, state, minutes in operator_state_overlaps(segments, current_states):
                productive = state in PRODUCTIVE_STATES
                if operator.authorized:
                    total = operator_totals[operator.display_name]
                    total[0] += minutes
                    operator_machines[operator.display_name].add(product["id"])
                    if productive:
                        total[1] += minutes
                    else:
                        if state.casefold().replace("ё", "е") in OPERATOR_RANK_DOWNTIME:
                            operator_rank_downtime[operator.display_name] += minutes
                        if machine_number:
                            operator_downtime_machines[operator.display_name].add(machine_number.group(1))
                elif productive:
                    if operator.brigade is None:
                        unknown_anonymous_productive += minutes
                    else:
                        anonymous_productive[operator.brigade] += minutes

        operators = []
        for name, (covered, productive) in operator_totals.items():
            if covered <= 0:
                continue
            rank_minutes = productive + operator_rank_downtime[name]
            operators.append(
                {
                    "name": name,
                    "covered": covered,
                    "productive": productive,
                    "productivity": productive / rank_minutes * 100 if rank_minutes else None,
                    "downtime": (covered - productive) / covered * 100,
                    "machine_count": len(operator_machines[name]),
                    "downtime_machines": sorted(
                        operator_downtime_machines[name],
                        key=lambda number: (tuple(map(int, number.split("."))), number),
                    ),
                }
            )
        brigades = []
        for number, (covered, productive) in brigade_totals.items():
            if covered > 0:
                brigades.append(
                    {
                        "number": number,
                        "leader": BRIGADE_LEADERS[number],
                        "covered": covered,
                        "productive": productive,
                        "kim": productive / covered * 100,
                    }
                )

        unregistered_downtime = []
        for number, leader in BRIGADE_LEADERS.items():
            covered, _ = brigade_totals.get(number, (0.0, 0.0))
            excess = unregistered_by_brigade[number]
            unregistered_downtime.append(
                {"number": number, "leader": leader, "minutes": excess,
                 "share": 100 * excess / covered if covered > 0 else None}
            )
        unregistered_downtime.sort(
            key=lambda row: (row["share"] is None, -(row["share"] or 0), row["number"])
        )

        return {
            "current": current,
            "previous": previous,
            "unregistered_downtime": unregistered_downtime,
            "unassigned_downtime": unregistered_by_brigade[None],
            "unassigned_anonymous": unknown_anonymous_productive,
            "anonymous_shift_assignments": snapshot_assignments,
            "top_operators": sorted(
                (operator for operator in operators if operator["productivity"] is not None),
                key=lambda item: (-item["productivity"], -item["productive"], item["name"]),
            )[:3],
            "bottom_operators": sorted(
                operators,
                key=lambda item: (-item["downtime"], -item["covered"], item["name"]),
            )[:3],
            "best_brigade": min(
                brigades,
                key=lambda item: (-item["kim"], -item["productive"], item["number"]),
                default=None,
            ),
            "downtime": downtime.most_common(3),
            "current_setup_average": (
                sum(current_setups) / len(current_setups) if current_setups else None
            ),
            "previous_setup_average": (
                sum(previous_setups) / len(previous_setups) if previous_setups else None
            ),
            "anonymous": [
                {
                    "number": number,
                    "leader": BRIGADE_LEADERS[number],
                    "minutes": minutes,
                }
                for number, minutes in anonymous_productive.most_common()
                if minutes > 30
            ][:3],
            "products": len(products),
        }


def percent(value: float) -> str:
    return f"{value:.1f}".replace(".", ",") + "%"


def minutes(value: float) -> str:
    rounded = round(value)
    return f"{rounded:,}".replace(",", " ") + " мин."


def average_minutes(value: float) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".").replace(",", " ").replace(".", ",") + " мин."


def append_ranked(lines: list[str], rows: list[dict], value_key: str, label: str) -> None:
    if not rows:
        lines.append("\tНет данных.")
        return
    for row in rows:
        line = f"\t{row['name']} – {percent(row[value_key])} {label}"
        if value_key == "downtime" and row["downtime_machines"]:
            line += " – " + ", ".join(row["downtime_machines"])
        lines.append(f"{line} (станков обслужено: {row['machine_count']})")


def format_digest(data: dict) -> str:
    current: WeekPeriod = data["current"]
    previous: WeekPeriod = data["previous"]
    lines = [
        f"**Дайджест за последнюю неделю ({current.label})**",
        "1) Доля незарегистрированного простоя по бригадам:",
    ]
    for row in data["unregistered_downtime"]:
        value = "нет данных" if row["share"] is None else percent(row["share"])
        lines.append(f"\tБригада №{row['number']} ({row['leader']}) – {value}")
    if data["unassigned_downtime"] > 0:
        lines.append(f"\tБез привязки к бригаде – {average_minutes(data['unassigned_downtime'])}")

    lines.append("2) Лучшими операторами были:")
    append_ranked(lines, data["top_operators"], "productivity", "продуктивности")

    brigade = data["best_brigade"]
    if brigade is None:
        lines.append("3) Лучшая бригада – нет достаточных данных.")
    else:
        lines.append(
            f"3) Лучшая бригада – №{brigade['number']}, бригадир "
            f"{brigade['leader'].rstrip('.')}. Общий КИМ – {percent(brigade['kim'])}."
        )

    lines.append("4) Дольше всего были зафиксированы простои вида:")
    if data["downtime"]:
        for name, duration in data["downtime"]:
            lines.append(f"\t{name} – {minutes(duration)}")
    else:
        lines.append("\tНет данных.")

    current_average = data["current_setup_average"]
    previous_average = data["previous_setup_average"]
    prefix = (
        f"5) По сравнению с предыдущей неделей ({previous.label}) среднее время наладки"
    )
    if current_average is None or previous_average is None:
        lines.append(prefix + " сравнить невозможно: недостаточно завершённых наладок.")
    elif previous_average == 0:
        lines.append(prefix + " сравнить в процентах невозможно: ранее среднее было 0 мин.")
    elif round(previous_average, 2) == 0:
        lines.append(prefix + " сравнить в процентах невозможно: ранее среднее было меньше 0,01 мин.")
    else:
        previous_average = round(previous_average, 2)
        current_average = round(current_average, 2)
        change = (current_average - previous_average) / previous_average * 100
        if current_average == previous_average:
            lines.append(
                prefix
                + f" не изменилось и составило {average_minutes(current_average)}"
            )
        else:
            direction = "увеличилось" if change > 0 else "уменьшилось"
            lines.append(
                prefix
                + (f" {direction} менее чем на 0,1%" if abs(change) < 0.05
                   else f" {direction} на {percent(abs(change))}")
                + f": с {average_minutes(previous_average)} до {average_minutes(current_average)}"
            )

    lines.append("6) Наивысший простой оборудования:")
    append_ranked(lines, data["bottom_operators"], "downtime", "простоя")

    if data["anonymous"] or data["unassigned_anonymous"] > 30:
        lines.append("7) В этих бригадах больше всего ценят анонимность:" if data["anonymous"]
                     else "7) Продуктивная работа без авторизации:")
        for row in data["anonymous"]:
            lines.append(
                f"\tБригада №{row['number']} ({row['leader']}) – "
                f"{minutes(row['minutes'])} неавторизованной работы"
            )
        if data["unassigned_anonymous"] > 30:
            lines.append(f"\tБез привязки к бригаде – {minutes(data['unassigned_anonymous'])}")
    return "\n".join(lines)


class DigestStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS weekly_digests (
                    week_start TEXT PRIMARY KEY,
                    sent_at TEXT NOT NULL,
                    message_id INTEGER,
                    message TEXT NOT NULL
                )
                """
            )
            connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def send_once(
        self,
        week_start: str,
        sent_at: datetime,
        message: str,
        sender: Callable[[], int | None],
        force: bool = False,
    ) -> bool:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            exists = connection.execute(
                "SELECT 1 FROM weekly_digests WHERE week_start = ?", (week_start,)
            ).fetchone()
            if exists and not force:
                connection.rollback()
                return False
            message_id = sender()
            connection.execute(
                """
                INSERT INTO weekly_digests(week_start, sent_at, message_id, message)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(week_start) DO UPDATE SET
                    sent_at = excluded.sent_at,
                    message_id = excluded.message_id,
                    message = excluded.message
                """,
                (
                    week_start,
                    sent_at.isoformat(timespec="seconds"),
                    message_id,
                    message,
                ),
            )
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


def configure_logging(base_dir: Path, verbose: bool = False) -> None:
    path = base_dir / "logs" / "winnum_weekly_digest.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(
        path, maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        handlers=[file_handler, console],
        force=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Формирует недельный производственный дайджест Winnum."
    )
    parser.add_argument("--dry-run", action="store_true", help="не отправлять сообщение")
    parser.add_argument("--force", action="store_true", help="повторно отправить неделю")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    base_dir = runtime_dir()
    load_environment(base_dir)
    configure_logging(base_dir, args.verbose)
    try:
        config = DigestConfig.from_env(base_dir)
        now = datetime.now(config.timezone)
        client = WinnumClient(WinnumConfig.from_env())
        data = DigestCalculator(client, config).calculate(now)
        message = format_digest(data)
        if args.dry_run:
            print(message)
            logger.info("Дайджест рассчитан без отправки")
            return 0

        messenger = BitrixMessenger(base_dir, config.chat_id, dialog_id=config.dialog_id)
        sent = DigestStore(config.database_path).send_once(
            data["current"].key,
            now,
            message,
            lambda: messenger.send(message),
            force=args.force,
        )
        if sent:
            logger.info("Недельный дайджест отправлен в диалог %s", messenger.dialog_id)
        else:
            logger.info("Дайджест за неделю %s уже был отправлен", data["current"].key)
        return 0
    except (MonitorError, WinnumError) as exc:
        logger.error("Дайджест не сформирован: %s", exc)
        return 1
    except Exception:
        logger.exception("Непредвиденная ошибка недельного дайджеста")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
