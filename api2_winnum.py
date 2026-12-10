"""Export individual setup episodes across all available Winnum machines."""

import argparse
import csv
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path

from dotenv import load_dotenv

from winnum_client import WinnumClient, WinnumConfig, WinnumError
from winnum_plan import DAY_SHIFT_START
from winnum_weekly_digest import setup_runs, validated_states


def export_setups(client, start, end, setup_state):
    products = client.products()
    if not products:
        raise WinnumError("Winnum не вернул доступное оборудование.")

    def read_product(product):
        rows = client.states(product, start.date() - timedelta(days=1), end.date())
        return [
            (finished, started, product["name"], (finished - started).total_seconds() / 60)
            for started, finished in setup_runs(validated_states(rows), setup_state)
            if start < finished <= end
        ]

    with ThreadPoolExecutor(max_workers=4) as pool:
        episodes = [episode for group in pool.map(read_product, products) for episode in group]
    return len(products), sorted(episodes)


def main():
    parser = argparse.ArgumentParser(description="Выгрузка всех завершённых наладок из Winnum.")
    parser.add_argument("--from", dest="first", type=date.fromisoformat, default=date(2026, 11, 16))
    parser.add_argument("--till", dest="last", type=date.fromisoformat, default=date(2026, 11, 29))
    parser.add_argument("--calendar", action="store_true", help="Использовать границы в 00:00 вместо 08:00.")
    parser.add_argument("--output", type=Path, help="Путь к новому CSV-файлу.")
    args = parser.parse_args()
    if args.first > args.last:
        parser.error("Начальная дата должна быть не позже конечной.")

    basis = "calendar" if args.calendar else "shifts"
    path = args.output or Path("logs") / f"winnum_setups_{args.first}_{args.last}_{basis}.csv"
    if path.exists():
        parser.error(f"Файл уже существует. Укажите новый путь через --output: {path}")
    boundary = time(0 if args.calendar else DAY_SHIFT_START)
    start = datetime.combine(args.first, boundary)
    end = datetime.combine(args.last + timedelta(days=1), boundary)
    load_dotenv(Path(__file__).resolve().with_name(".env"))
    try:
        machines, episodes = export_setups(WinnumClient(WinnumConfig.from_env()), start, end,
                                           os.environ.get("WINNUM_SETUP_STATE", "Наладка").strip())
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", newline="", encoding="utf-8-sig") as report:
            writer = csv.writer(report, delimiter=";")
            writer.writerow(("Станок", "Начало наладки", "Конец наладки", "Длительность, мин"))
            for finished, started, machine, minutes in episodes:
                writer.writerow((machine, started.isoformat(sep=" "), finished.isoformat(sep=" "),
                                 f"{minutes:.6f}".replace(".", ",")))
    except (WinnumError, OSError) as exc:
        parser.exit(1, f"Ошибка: {exc}\n")

    print(f"{start:%d.%m.%Y %H:%M} – {end:%d.%m.%Y %H:%M}. Станков: {machines}. Наладок: {len(episodes)}.")
    for offset in range(0, (args.last - args.first).days + 1, 7):
        left, right = start + timedelta(days=offset), min(start + timedelta(days=offset + 7), end)
        durations = [minutes for finished, _, _, minutes in episodes if left < finished <= right]
        if durations:
            print(f"{left:%d.%m}–{right - timedelta(days=1):%d.%m}: {len(durations)} наладок, "
                  f"среднее {sum(durations) / len(durations):.4f} мин.")
    print(path.resolve())


if __name__ == "__main__":
    main()
