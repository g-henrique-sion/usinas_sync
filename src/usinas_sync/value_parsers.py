from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


_PORTUGUESE_MONTHS = {
    "jan": 1,
    "fev": 2,
    "mar": 3,
    "abr": 4,
    "mai": 5,
    "jun": 6,
    "jul": 7,
    "ago": 8,
    "set": 9,
    "out": 10,
    "nov": 11,
    "dez": 12,
}


def normalize_uc(value: object) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))

    text = str(value).strip()
    if not text:
        return ""
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    digits = re.sub(r"\D", "", text)
    return digits or text.casefold()


def _month_from_timestamp(
    value: float,
    timezone_name: str | None,
) -> date | None:
    seconds = value / 1000 if abs(value) >= 100_000_000_000 else value
    try:
        timezone = ZoneInfo(timezone_name) if timezone_name else None
        parsed = datetime.fromtimestamp(seconds, timezone)
        return date(parsed.year, parsed.month, 1)
    except (OSError, OverflowError, ValueError):
        return None


def _date_from_timestamp(
    value: float,
    timezone_name: str | None,
) -> date | None:
    seconds = value / 1000 if abs(value) >= 100_000_000_000 else value
    try:
        timezone = ZoneInfo(timezone_name) if timezone_name else None
        parsed = datetime.fromtimestamp(seconds, timezone)
        return date(parsed.year, parsed.month, parsed.day)
    except (OSError, OverflowError, ValueError):
        return None


def parse_month(
    value: object,
    *,
    timezone_name: str | None = None,
) -> date | None:
    if isinstance(value, datetime):
        return date(value.year, value.month, 1)
    if isinstance(value, date):
        return date(value.year, value.month, 1)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        numeric_text = str(int(value)) if float(value).is_integer() else ""
        if len(numeric_text) == 6:
            year, month = int(numeric_text[:4]), int(numeric_text[4:])
            if 1 <= month <= 12:
                return date(year, month, 1)
        if abs(float(value)) >= 1_000_000_000:
            return _month_from_timestamp(float(value), timezone_name)
        try:
            parsed = datetime(1899, 12, 30) + timedelta(days=float(value))
            return date(parsed.year, parsed.month, 1)
        except (TypeError, ValueError, OverflowError):
            return None

    text = str(value or "").strip().casefold()
    if not text:
        return None
    if re.fullmatch(r"-?\d+(?:\.0+)?", text):
        numeric_value = float(text)
        if abs(numeric_value) >= 1_000_000_000:
            return _month_from_timestamp(numeric_value, timezone_name)
    digits = re.sub(r"\D", "", text)
    if len(digits) == 6:
        if 1900 <= int(digits[:4]) <= 2200:
            year, month = int(digits[:4]), int(digits[4:])
        else:
            month, year = int(digits[:2]), int(digits[2:])
        if 1 <= month <= 12:
            return date(year, month, 1)
    if len(digits) == 8:
        if 1900 <= int(digits[:4]) <= 2200:
            year, month = int(digits[:4]), int(digits[4:6])
        else:
            month, year = int(digits[2:4]), int(digits[4:])
        if 1 <= month <= 12:
            return date(year, month, 1)

    match = re.search(r"\b([^\W\d_]+)\.?\s*/?\s*(\d{4})\b", text)
    if match:
        month_name = unicodedata.normalize("NFKD", match.group(1))
        month_name = "".join(
            char for char in month_name if not unicodedata.combining(char)
        )
        month = _PORTUGUESE_MONTHS.get(month_name[:3])
        if month:
            return date(int(match.group(2)), month, 1)
    return None


def parse_date(
    value: object,
    *,
    timezone_name: str | None = None,
) -> date | None:
    if isinstance(value, datetime):
        return date(value.year, value.month, value.day)
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        numeric_text = str(int(value)) if float(value).is_integer() else ""
        if len(numeric_text) == 8:
            if 1900 <= int(numeric_text[:4]) <= 2200:
                year, month, day = (
                    int(numeric_text[:4]),
                    int(numeric_text[4:6]),
                    int(numeric_text[6:]),
                )
            else:
                day, month, year = (
                    int(numeric_text[:2]),
                    int(numeric_text[2:4]),
                    int(numeric_text[4:]),
                )
            try:
                return date(year, month, day)
            except ValueError:
                return None
        if abs(float(value)) >= 1_000_000_000:
            return _date_from_timestamp(float(value), timezone_name)
        try:
            parsed = datetime(1899, 12, 30) + timedelta(days=float(value))
            return date(parsed.year, parsed.month, parsed.day)
        except (TypeError, ValueError, OverflowError):
            return None

    text = str(value or "").strip()
    if not text:
        return None

    # ClickUp devolve datas como timestamps Unix em milissegundos, inclusive
    # como string. Alguns desses valores (por exemplo, ``1704092400000``)
    # podem ser aceitos parcialmente por ``datetime.fromisoformat`` e virar
    # uma data absurda como 24/09/1704. Trate primeiro os formatos puramente
    # numericos para preservar o dia real definido na tarefa.
    if re.fullmatch(r"-?\d+(?:\.0+)?", text):
        numeric_value = float(text)
        if abs(numeric_value) >= 1_000_000_000:
            return _date_from_timestamp(numeric_value, timezone_name)

    normalized = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
        return date(parsed.year, parsed.month, parsed.day)
    except ValueError:
        pass

    digits = re.sub(r"\D", "", text)
    if len(digits) == 8:
        if 1900 <= int(digits[:4]) <= 2200:
            year, month, day = int(digits[:4]), int(digits[4:6]), int(digits[6:])
        else:
            day, month, year = int(digits[:2]), int(digits[2:4]), int(digits[4:])
        try:
            return date(year, month, day)
        except ValueError:
            return None

    month = parse_month(value, timezone_name=timezone_name)
    return month
