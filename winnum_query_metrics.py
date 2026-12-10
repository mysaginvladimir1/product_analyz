"""On-demand metrics derived from equipment states and A212 registrations."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import timedelta
import math
import os

from winnum_plan import OPERATOR_HISTORY_INTENTS, SHIFT_BASIS
from winnum_weekly_digest import (
    BRIGADE_LEADERS, PRODUCTIVE_STATES, DigestCalculator, OperatorSegment, WeekPeriod, brigades_by_shift,
    completed_setup_minutes, operator_segments, operator_state_overlaps, overlap_minutes,
    shift_window, validated_states,
)

OPERATOR_LOOKBACK = timedelta(hours=2)


def estimated_calls(plan, windows):
    if plan.intent not in OPERATOR_HISTORY_INTENTS:
        return 1
    duration = windows[-1].end - windows[0].start + OPERATOR_LOOKBACK
    return 1 + math.ceil(duration / timedelta(days=3))


def active_windows(plan):
    return [WeekPeriod(w.start, min(w.end, plan.now)) for w in plan.windows if w.start < plan.now]


def _load_product(product, client, fetch, start, end, history):
    intervals = validated_states(fetch(
        client.states, product, start.date() - timedelta(days=1), end.date()
    ))
    segments = []
    if history:
        signal = os.getenv('WINNUM_SETUP_OPERATOR_SIGNAL', 'A212')
        rows = DigestCalculator.read_operator_history(
            product, start - OPERATOR_LOOKBACK, end,
            lambda machine, left, right: fetch(client.signals, machine, signal, left, right),
        )
        segments = operator_segments(rows, WeekPeriod(start, end))
    return product['name'], intervals, segments


def _read_products(products, client, fetch, start, end, history):
    if not history or len(products) == 1:
        for product in products:
            yield _load_product(product, client, fetch, start, end, history)
        return
    pool = ThreadPoolExecutor(max_workers=min(6, len(products)))
    try:
        jobs = [pool.submit(copy_context().run, _load_product, product, client, fetch, start, end, history)
                for product in products]
        for job in jobs:
            yield job.result()
    finally:
        pool.shutdown(cancel_futures=True)


def _window_groups(plan, windows):
    if plan.aggregation == 'detailed':
        return [(f'{window.start:%d.%m.%Y %H:%M}', [window]) for window in windows]
    merged = []
    for window in windows:
        if merged and merged[-1].end == window.start:
            merged[-1] = WeekPeriod(merged[-1].start, window.end)
        else:
            merged.append(window)
    return [(None, merged)]


def _totals(plan, windows, data, rows, select_operators):
    groups = _window_groups(plan, windows)
    totals = defaultdict(lambda: [0.0, 0.0])
    registered = Counter()
    anonymous = Counter()
    for _, intervals, segments in data:
        if plan.intent == 'brigade_kim':
            votes = brigades_by_shift(segments)
            for period_label, periods in groups:
                for period in periods:
                    cursor = period.start
                    while cursor < period.end:
                        shift_start, shift_end = shift_window(cursor)
                        end = min(shift_end, period.end)
                        number = votes.get(shift_start)
                        if number and (not plan.brigades or number in plan.brigades):
                            for interval in intervals:
                                minutes = overlap_minutes(interval.start, interval.end, cursor, end)
                                if minutes:
                                    total = totals[period_label, number]
                                    total[0] += minutes
                                    if interval.state in PRODUCTIVE_STATES:
                                        total[1] += minutes
                        cursor = end
            continue
        for period_label, periods in groups:
            for period in periods:
                clipped = [
                    OperatorSegment(max(s.start, period.start), min(s.end, period.end), s.operator)
                    for s in segments if s.end > period.start and s.start < period.end
                ]
                if plan.intent == 'operator_productivity':
                    for segment in clipped:
                        operator = segment.operator
                        if operator.authorized and (not plan.brigades or operator.brigade in plan.brigades):
                            registered[period_label, operator.display_name] += (
                                segment.end - segment.start
                            ).total_seconds() / 60
                for operator, state, minutes in operator_state_overlaps(clipped, intervals):
                    if plan.brigades and operator.brigade not in plan.brigades:
                        continue
                    productive = state in PRODUCTIVE_STATES
                    if plan.intent == 'anonymous_work':
                        if not operator.authorized and productive:
                            anonymous[period_label, operator.brigade] += minutes
                    elif operator.authorized:
                        total = totals[period_label, operator.display_name]
                        total[0] += minutes
                        if productive:
                            total[1] += minutes
    if plan.intent == 'anonymous_work':
        for (label, number), minutes in anonymous.items():
            row = {'Бригада': number, 'Продуктивные минуты без авторизации': round(minutes, 2)}
            rows.append(row | ({'Начало окна': label} if label else {}))
        rows.sort(key=lambda row: -row['Продуктивные минуты без авторизации'])
        return
    operator_report = plan.intent == 'operator_productivity'
    identities = registered if operator_report else totals
    for label, identity in identities:
        covered, productive = totals[label, identity]
        if operator_report:
            row = {'Оператор': identity, 'Продуктивность, %': round(100 * productive / covered, 2) if covered else None,
                   'Простой, %': round(100 * (covered - productive) / covered, 2) if covered else None,
                   'Простой, мин': round(covered - productive, 2) if covered else None,
                   'Минуты регистрации': round(registered[label, identity], 2)}
        else:
            row = {'Бригада': identity, 'Бригадир': BRIGADE_LEADERS[identity],
                   'КИМ, %': round(100 * productive / covered, 2)}
        row.update({'Продуктивные минуты': round(productive, 2) if covered else None,
                    'Минуты с данными': round(covered, 2)})
        rows.append(row | ({'Начало окна': label} if label else {}))
    if operator_report:
        rows[:] = select_operators(rows, plan.operators)
    sort_key = {
        'productivity': 'Продуктивность, %', 'downtime': 'Простой, %',
        'productive_minutes': 'Продуктивные минуты', 'downtime_minutes': 'Простой, мин',
        'registered_minutes': 'Минуты регистрации',
    }.get(plan.order, 'Продуктивность, %' if operator_report else 'КИМ, %')
    identity_key = 'Оператор' if operator_report else 'Бригада'
    rows.sort(key=lambda row: (row[sort_key] is None, -(row[sort_key] or 0),
                               -(row['Продуктивные минуты'] or 0), row[identity_key]))


def _setup_minutes(intervals, windows, plan):
    state = os.getenv('WINNUM_SETUP_STATE', 'Наладка')
    return [value for window in windows for value in completed_setup_minutes(
        intervals, state, window, observed_until=plan.now,
    )]


def _setups(plan, windows, previous, data, result):
    current_values, previous_values = [], []
    rows = result['rows']
    for machine, intervals, _ in data:
        if plan.intent == 'setup_compare':
            current_values.extend(_setup_minutes(intervals, windows, plan))
            previous_values.extend(_setup_minutes(intervals, previous, plan))
            continue
        groups = _window_groups(plan, windows)
        for label, periods in groups:
            values = _setup_minutes(intervals, periods, plan)
            if values:
                row = {'Станок': machine, 'Завершённых наладок': len(values),
                       'Средняя наладка, мин': round(sum(values) / len(values), 2),
                       'Самая длинная наладка, мин': round(max(values), 2),
                       'Общая длительность, мин': round(sum(values), 2)}
                rows.append(row | ({'Начало окна': label} if label else {}))
    if plan.intent == 'setup_compare':
        current = round(sum(current_values) / len(current_values), 2) if current_values else None
        before = round(sum(previous_values) / len(previous_values), 2) if previous_values else None
        rows.append({'Завершённых наладок сейчас': len(current_values),
                     'Завершённых наладок ранее': len(previous_values),
                     'Средняя сейчас, мин': current,
                     'Средняя ранее, мин': before,
                     'Изменение, %': round((current / before - 1) * 100, 2) if current is not None and before else None})
    else:
        key = {'longest': 'Самая длинная наладка, мин', 'average': 'Средняя наладка, мин',
               'count': 'Завершённых наладок'}.get(plan.order, 'Самая длинная наладка, мин')
        rows.sort(key=lambda row: (-row[key], row['Станок']))


def populate_history_metrics(plan, products, client, fetch, windows, result, select_operators):
    result['period_basis'] = 'Календарные даты, с полуночи до полуночи' if plan.calendar else SHIFT_BASIS
    result['windows'] = [{'Начало': str(w.start), 'Конец': str(w.end)} for w in windows]
    if any(w.start < plan.now < w.end for w in plan.windows):
        result['warnings'].append('Текущее окно показано до времени запроса.')
    previous = []
    if plan.intent == 'setup_compare':
        delta = timedelta(days=(plan.end - plan.start).days + 1)
        previous = [WeekPeriod(w.start - delta, w.end - delta) for w in windows]
        result['previous_period'] = {'start': str(plan.start - delta), 'end': str(plan.end - delta)}
    data = _read_products(products, client, fetch, (previous or windows)[0].start, windows[-1].end,
                          plan.intent in OPERATOR_HISTORY_INTENTS)
    rows = result['rows']
    if plan.intent in OPERATOR_HISTORY_INTENTS:
        _totals(plan, windows, data, rows, select_operators)
        if plan.intent == 'operator_productivity':
            result['meaning'] = 'Доли рассчитаны по времени, где одновременно известны регистрация и состояние станка. Минуты суммируются по станкам.'
        elif plan.intent == 'brigade_kim':
            result['meaning'] = 'Бригада определяется по наибольшему времени авторизации на станке за смену. КИМ рассчитан по времени с данными.'
        result['productive_states'] = sorted(PRODUCTIVE_STATES)
    elif plan.intent in ('setup', 'setup_compare'):
        _setups(plan, windows, previous, data, result)
        result['meaning'] = 'Наладка относится к окну, в котором она завершилась.'
    else:
        totals = Counter()
        for _, intervals, _ in data:
            for interval in intervals:
                if interval.state not in PRODUCTIVE_STATES:
                    for window in windows:
                        minutes = overlap_minutes(interval.start, interval.end, window.start, window.end)
                        if minutes:
                            totals[interval.state] += minutes
        rows.extend({'Вид простоя': name, 'Минуты': round(minutes, 2)}
                    for name, minutes in totals.most_common())
    if plan.limit:
        del rows[plan.limit:]


def format_history_result(result):
    def date_label(day):
        return '.'.join(reversed(day.split('-')))

    def period_label(period):
        start, end = date_label(period['start']), date_label(period['end'])
        return start if start == end else f'{start}–{end}'

    def number(value):
        return f'{value:,.2f}'.rstrip('0').rstrip('.').replace(',', ' ').replace('.', ',')

    titles = {
        'operator_productivity': 'Продуктивность и простои операторов',
        'brigade_kim': 'КИМ бригад',
        'anonymous_work': 'Продуктивное время без авторизации',
        'setup': 'Завершённые наладки',
        'setup_compare': 'Сравнение среднего времени наладки',
        'downtime_top': 'Простои по видам',
    }
    lines = [f"{titles[result['intent']]} за {period_label(result['period'])}",
             result['period_basis']]
    if 'previous_period' in result:
        lines.append(f"Предыдущий период — {period_label(result['previous_period'])}")
    rows = result['rows']
    if not rows:
        lines.append('По указанным условиям данных для расчёта нет.')
    for row in rows[:20]:
        name = row.get('Оператор') or row.get('Станок') or row.get('Вид простоя')
        if 'Бригада' in row:
            name = f"Бригада №{row['Бригада']}" if row['Бригада'] else 'Бригада неизвестна'
            if 'Бригадир' in row:
                name += f" ({row['Бригадир']})"
        if row.get('Начало окна'):
            name = f"{name}, {row['Начало окна']}"
        fields = []
        for key, value in row.items():
            if key in {'Оператор', 'Станок', 'Вид простоя', 'Бригада', 'Бригадир', 'Начало окна'}:
                continue
            label, _, unit = key.partition(', ')
            if 'минуты' in label.casefold():
                unit = 'мин'
            suffix = '%' if unit == '%' else ' мин.' if unit == 'мин' else ''
            value = number(value) + suffix if value is not None else 'нет данных'
            fields.append(f'{label.lower()} {value}')
        lines.append(f'• {name} — ' + ', '.join(fields) if name else '• ' + ', '.join(fields).capitalize())
    if len(rows) > 20:
        lines.append(f'Показано 20 из {len(rows)} строк. Уточните станок, оператора или период.')
    if result.get('meaning') and rows:
        lines.append(result['meaning'])
    return '\n'.join(lines)
