"""Dialog identifiers and the local weekly digest destination override."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile


DIGEST_DESTINATION_FILE = "WinnumWeeklyDigest.destination"


def normalize_dialog_id(value: str) -> str:
    value = value.strip()
    prefix = "chat" if value.startswith("chat") else ""
    number = value[len(prefix):]
    if number.isascii() and number.isdecimal() and int(number) > 0:
        return f"{prefix}{int(number)}"
    raise ValueError("Укажите ID сотрудника (123) или чата (chat123).")


def weekly_digest_destination(base_dir: Path) -> str:
    path = base_dir / DIGEST_DESTINATION_FILE
    try:
        override = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raw_chat_id = os.environ.get("WINNUM_DIGEST_CHAT_ID", os.environ.get("WINNUM_SETUP_CHAT_ID", "2059"))
        try:
            chat_id = int(raw_chat_id)
            if chat_id <= 0:
                raise ValueError
        except ValueError:
            raise ValueError("WINNUM_DIGEST_CHAT_ID должен быть положительным числом.") from None
        override = f"chat{chat_id}"
    return normalize_dialog_id(override)


def save_weekly_digest_destination(base_dir: Path, dialog_id: str) -> None:
    dialog_id = normalize_dialog_id(dialog_id)
    path = base_dir / DIGEST_DESTINATION_FILE
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=base_dir, delete=False) as file:
        temporary_path = Path(file.name)
        try:
            file.write(f"{dialog_id}\n")
            file.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)
