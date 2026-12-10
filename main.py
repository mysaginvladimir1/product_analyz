"""Run one Winnum analytics question from the command line."""

import argparse

from llm import AIAnalyst
from winnum_service import WinnumService, process_winnum_query


def main(argv=None):
    parser = argparse.ArgumentParser(description="Производственный аналитик Winnum")
    parser.add_argument("--query", required=True, help="Вопрос на естественном языке с указанием периода")
    args = parser.parse_args(argv)

    answer, _ = process_winnum_query(WinnumService(), args.query, AIAnalyst())
    print(answer)
    return 1 if answer.startswith("ОШИБКА:") else 0


if __name__ == "__main__":
    raise SystemExit(main())
