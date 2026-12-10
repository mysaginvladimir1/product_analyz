"""Validate model output before any network request; build bounded shift windows."""
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HISTORY_INTENTS = frozenset({
    'operator_productivity', 'brigade_kim', 'anonymous_work', 'setup', 'setup_compare', 'downtime_top',
})
OPERATOR_SUMMARIES = frozenset({'operator_machines', 'operator_days'})
OPERATOR_HISTORY_INTENTS = frozenset({'operator_productivity', 'brigade_kim', 'anonymous_work'})
DAY_SHIFT_START = 8
NIGHT_SHIFT_START = 20
SHIFT_BASIS = 'День 08:00–20:00, ночь 20:00–08:00 по дате начала'
INACTIVE_STATES = ('Станок включен', 'Режим jog', 'Режим MPG Sim')


class Clarification(Exception):
    pass


def local_now():
    try:
        return datetime.now(ZoneInfo(os.getenv('WINNUM_TIMEZONE', 'Europe/Moscow'))).replace(tzinfo=None)
    except ZoneInfoNotFoundError:
        raise Clarification('Не найдена часовая зона WINNUM_TIMEZONE. Установите зависимости проекта (tzdata).') from None


@dataclass(frozen=True)
class Window:
    day: date
    kind: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Plan:
    intent: str
    start: date
    end: date
    machines: tuple
    operators: tuple
    windows: tuple
    aggregation: str
    now: datetime
    brigades: tuple = ()
    limit: int | None = None
    order: str | None = None
    calendar: bool = False


def _names(params, key):
    values = params.get(key, [])
    if not isinstance(values, list) or len(values) > 100 or any(
            not isinstance(s, str) or not s.strip() or len(s) > 200 for s in values):
        raise Clarification('Уточните список станков и операторов.')
    return tuple(dict.fromkeys(s.strip() for s in values))


def _date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def build_plan(params, now=None):
    if not isinstance(params, dict):
        raise Clarification('Не удалось разобрать запрос. Укажите показатель, период и станок или оператора.')
    if params.get('clarification'):
        raise Clarification(str(params['clarification'])[:500])
    intent = params.get('intent', params.get('metrics_type', 'kim'))
    allowed = {'kim', 'downtime', 'hourly', 'compare_shifts'} | OPERATOR_SUMMARIES | HISTORY_INTENTS
    if not isinstance(intent, str) or intent not in allowed:
        raise Clarification('Сейчас доступны КИМ, загрузка, простои, сравнение смен, дни и станки работы оператора. Уточните нужный показатель.')
    now = now or local_now()
    try:
        known_fields = {'intent', 'metrics_type', 'start_date', 'end_date', 'shift_list',
                        'shift_type', 'machines', 'operators', 'aggregation', 'clarification',
                        'brigades', 'limit', 'order', 'period_basis'}
        if set(params) - known_fields:
            raise Clarification('Не удалось применить все ограничения вопроса. Укажите период по датам и, при необходимости, дневные или ночные смены.')
        shifts = params.get('shift_list') or []
        if not isinstance(shifts, list) or len(shifts) > 732:
            raise ValueError()
        selected = []
        for shift in shifts:
            day, kind = shift.rsplit('_', 1)
            if kind not in ('День', 'Ночь'):
                raise ValueError()
            selected.append((_date(day), kind))
        if selected:
            start, end = min(d for d, _ in selected), max(d for d, _ in selected)
        else:
            if not params.get('start_date') or not params.get('end_date'):
                raise Clarification('За какой период выполнить анализ? Укажите начальную и конечную дату.')
            start, end = _date(params['start_date']), _date(params['end_date'])
        max_days = int(os.getenv('WINNUM_MAX_DAYS', '31'))
        if not 1 <= max_days <= 366:
            raise ValueError()
        if end < start or (end - start).days + 1 > max_days:
            raise Clarification(f'Укажите период от 1 до {max_days} дней. Вся история автоматически не загружается.')
        if start > now.date():
            raise Clarification('Указанный период ещё не наступил.')
        if end > now.date():
            raise Clarification('Конец периода находится в будущем. Укажите дату не позднее сегодняшней.')
        kind = params.get('shift_type')
        if kind not in (None, 'День', 'Ночь'):
            raise ValueError()
        if not selected:
            for offset in range((end - start).days + 1):
                day = start + timedelta(days=offset)
                for typ in ('День', 'Ночь'):
                    if kind is None or kind == typ:
                        selected.append((day, typ))
        basis = params.get('period_basis')
        if basis not in (None, 'calendar', 'production') or (
                basis == 'calendar' and (shifts or kind or intent not in HISTORY_INTENTS)):
            raise Clarification('Уточните, нужен результат за календарные даты или по производственным сменам.')
        calendar = basis == 'calendar' or (
            basis is None and intent == 'operator_productivity' and not (shifts or kind)
        )
        windows = []
        if calendar:
            for offset in range((end - start).days + 1):
                day = start + timedelta(days=offset)
                midnight = datetime.combine(day, time.min)
                windows.append(Window(day, 'Календарный день', midnight, midnight + timedelta(days=1)))
        else:
            for day, typ in sorted(set(selected)):
                shift_start = datetime.combine(day, time(DAY_SHIFT_START if typ == 'День' else NIGHT_SHIFT_START))
                windows.append(Window(day, typ, shift_start, shift_start + timedelta(hours=12)))
        windows = tuple(sorted(windows, key=lambda window: window.start))
        if intent in OPERATOR_SUMMARIES and (shifts or kind or basis == 'production'):
            raise Clarification('Сводка регистраций операторов доступна по календарным дням. Укажите период без ограничения на смену.')
        if intent == 'compare_shifts' and {w.kind for w in windows} != {'День', 'Ночь'}:
            raise Clarification('Для сравнения нужны дневные и ночные смены. Укажите период без ограничения на один тип смен.')
        if intent not in OPERATOR_SUMMARIES and not any(w.start < now for w in windows):
            raise Clarification('Выбранная смена ещё не началась.')
        aggregation = params.get('aggregation', 'period')
        if aggregation not in ('period', 'detailed'):
            raise ValueError()
        operators = _names(params, 'operators')
        if operators and intent not in OPERATOR_SUMMARIES | {'operator_productivity'}:
            raise Clarification('Для расчёта по оператору запросите его продуктивность, дни или станки регистрации.')
        brigades = params.get('brigades', [])
        if (not isinstance(brigades, list) or any(type(number) is not int or number not in range(1, 5) for number in brigades)
                or (brigades and intent not in OPERATOR_HISTORY_INTENTS)):
            raise Clarification('Для фильтра по бригаде укажите её номер от 1 до 4 и показатель по оператору или бригаде.')
        limit, order = params.get('limit'), params.get('order')
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 100 or intent not in HISTORY_INTENTS):
            raise Clarification('Для рейтинга укажите количество позиций от 1 до 100.')
        orders = {
            'operator_productivity': {'productivity', 'downtime', 'productive_minutes', 'downtime_minutes', 'registered_minutes'},
            'setup': {'longest', 'average', 'count'},
        }
        if order is not None and (not isinstance(order, str) or order not in orders.get(intent, set())):
            raise Clarification('Уточните, по какому показателю отсортировать результат.')
        if intent == 'setup_compare' and shifts:
            raise Clarification('Для сравнения наладок укажите диапазон дат и, если нужно, один тип смены.')
        if intent in {'setup_compare', 'downtime_top'} and aggregation == 'detailed':
            raise Clarification('Для этого показателя доступна сводка за период. Укажите одну смену или диапазон дат.')
        return Plan(intent, start, end, _names(params, 'machines'), operators, windows, aggregation, now,
                    tuple(dict.fromkeys(brigades)), limit, order, calendar)
    except (ValueError, TypeError, AttributeError):
        raise Clarification('Не удалось определить период и смены. Укажите даты в формате ГГГГ-ММ-ДД и тип смены.') from None
