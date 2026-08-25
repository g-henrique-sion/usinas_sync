from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .value_parsers import parse_month


UC_PRIMARY_FIELD_ID = "cd8687a7-0393-45b9-8292-f9b878b31512"
UC_FALLBACK_FIELD_ID = "abb7e1e9-3c99-4044-b20c-5eb19575a6d5"
DISTRIBUTOR_FIELD_ID = "84bd83df-2e9f-485f-ae77-0d5c4e02ddf9"
CONTRACT_START_FIELD_ID = "a8773cc9-ce35-4326-b0b6-7fe1f58e680c"
CONTRACT_END_FIELD_ID = "ab283e3c-4197-42c1-b7ca-91d8cef670a1"
REGULATORY_FRAMEWORK_FIELD_ID = "9aa9608b-c37b-42d7-9aae-0d98d3d8b164"


@dataclass(frozen=True)
class ClickUpColumnMapping:
    target_column: str
    field_id: str
    value_type: str = "raw"


@dataclass(frozen=True)
class TariffPeriodChangeMapping:
    target_column: str
    left_column: str
    right_column: str = ""


@dataclass(frozen=True)
class CalculatedColumnMapping:
    target_column: str
    left_column: str
    right_column: str
    operation: str
    fixed_divisor: float = 1
    multiplier: float = 1
    factor_column: str | None = None
    right_multiplier: float = 1


CLICKUP_COLUMN_MAPPINGS = (
    ClickUpColumnMapping(
        target_column="L",
        field_id="55bac4f4-8e86-4e3d-a222-c2a50baa4a74",
        value_type="number",
    ),
    ClickUpColumnMapping(
        target_column="Q",
        field_id="fdc53b63-ca12-40dd-8adb-bb9c97d8a67b",
        value_type="number",
    ),
    ClickUpColumnMapping(
        target_column="S",
        field_id="160146f2-7986-4a27-bc18-66e1c6fc3355",
        value_type="number",
    ),
    ClickUpColumnMapping(
        target_column="T",
        field_id=REGULATORY_FRAMEWORK_FIELD_ID,
        value_type="dropdown",
    ),
)
TARIFF_COLUMN_MAPPINGS = (
    ClickUpColumnMapping(
        target_column="H",
        field_id="8f7d0c31-2f89-4cf6-aa19-0e8d7e8a126d",
        value_type="number",
    ),
    ClickUpColumnMapping(
        target_column="I",
        field_id="331a490e-eb03-4071-a6b8-d8233aee0999",
        value_type="number",
    ),
)
TARIFF_PERIOD_CHANGE_MAPPINGS = (
    TariffPeriodChangeMapping(
        target_column="K",
        left_column="J",
    ),
)
CALCULATED_COLUMN_MAPPINGS = (
    CalculatedColumnMapping(
        target_column="J",
        left_column="H",
        right_column="I",
        operation="subtract",
    ),
    CalculatedColumnMapping(
        target_column="M",
        left_column="G",
        right_column="Q",
        operation="ratio",
        fixed_divisor=730,
        multiplier=100,
    ),
    CalculatedColumnMapping(
        target_column="R",
        left_column="L",
        right_column="S",
        operation="multiply",
    ),
    CalculatedColumnMapping(
        target_column="N",
        left_column="M",
        right_column="S",
        operation="subtract_then_multiply",
        factor_column="R",
        right_multiplier=100,
    ),
)
CLICKUP_TARGET_COLUMNS = tuple(
    dict.fromkeys(
        mapping.target_column
        for mapping in (
            *CLICKUP_COLUMN_MAPPINGS,
            *TARIFF_COLUMN_MAPPINGS,
            *TARIFF_PERIOD_CHANGE_MAPPINGS,
        )
    )
)
EXTERNAL_SOURCE_TARGET_COLUMNS = ("G", "O")
CALCULATED_TARGET_COLUMNS = tuple(
    dict.fromkeys(
        (
            *(mapping.target_column for mapping in CALCULATED_COLUMN_MAPPINGS),
            "P",
        )
    )
)
MANAGED_TARGET_COLUMNS = tuple(
    dict.fromkeys(
        (
            *CLICKUP_TARGET_COLUMNS,
            *EXTERNAL_SOURCE_TARGET_COLUMNS,
            *CALCULATED_TARGET_COLUMNS,
        )
    )
)

@dataclass(frozen=True)
class UsinaRow:
    task_id: str
    uc: str
    uc_aneel: str
    nome_usina: str
    mes_referencia: date
    distribuidora: str
    contract_start: date | None = None
    regulatory_framework: str = ""
    clickup_values: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class BuildResult:
    rows: list[UsinaRow]
    tasks_received: int
    tasks_without_uc: int
    tasks_without_contract_start: int
    tasks_with_invalid_contract_period: int
    tasks_outside_contract_window: int


def normalize_key(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold().replace("_", " ").replace("-", " ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _custom_field(task: dict, field_id: str) -> dict | None:
    for field in task.get("custom_fields") or []:
        if isinstance(field, dict) and str(field.get("id") or "") == field_id:
            return field
    return None


def _raw_field_text(field: dict | None) -> str:
    if not field:
        return ""
    value = field.get("value")
    if value is None:
        return ""
    if isinstance(value, dict):
        for key in ("name", "value", "label", "id"):
            if value.get(key) not in (None, ""):
                return str(value[key]).strip()
        return ""
    return str(value).strip()


def _resolve_dropdown(field: dict | None) -> str:
    if not field:
        return ""
    raw = _raw_field_text(field)
    if not raw:
        return ""

    options = (field.get("type_config") or {}).get("options") or []
    if not isinstance(options, list):
        return raw

    for option in options:
        if not isinstance(option, dict):
            continue
        if str(option.get("id") or "") == raw:
            return str(option.get("name") or "").strip()
        orderindex = option.get("orderindex")
        if orderindex is not None and str(orderindex) == raw:
            return str(option.get("name") or "").strip()

    return raw


def _number_value(value: object) -> int | float | str:
    text = str(value or "").strip()
    if not text:
        return ""
    normalized = text.replace(" ", "").replace("%", "")
    if "," in normalized and "." in normalized:
        normalized = normalized.replace(".", "").replace(",", ".")
    elif "," in normalized:
        normalized = normalized.replace(",", ".")
    try:
        parsed = float(normalized)
    except ValueError:
        return text
    return int(parsed) if parsed.is_integer() else parsed


def extract_clickup_values(
    task: dict,
    mappings: tuple[ClickUpColumnMapping, ...],
) -> dict[str, object]:
    values: dict[str, object] = {}
    for mapping in mappings:
        values[mapping.target_column] = extract_clickup_field_value(
            task,
            mapping.field_id,
            value_type=mapping.value_type,
        )
    return values


def extract_clickup_field_value(
    task: dict,
    field_id: str,
    *,
    value_type: str = "raw",
) -> object:
    field_value = _raw_field_text(_custom_field(task, field_id))
    if value_type == "number":
        return _number_value(field_value)
    if value_type == "dropdown":
        return _resolve_dropdown(_custom_field(task, field_id))
    return field_value


def extract_clickup_sheet_values(task: dict) -> dict[str, object]:
    return extract_clickup_values(task, CLICKUP_COLUMN_MAPPINGS)


def extract_regulatory_framework(task: dict) -> str:
    return _resolve_dropdown(_custom_field(task, REGULATORY_FRAMEWORK_FIELD_ID))


def adapt_column_for_dsad(column: str) -> str:
    value = 0
    for char in column.strip().upper():
        if not "A" <= char <= "Z":
            raise ValueError(f"Coluna invalida: {column!r}")
        value = value * 26 + ord(char) - 64

    if value >= 7:
        value += 1

    letters = ""
    while value:
        value, remainder = divmod(value - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def apply_calculated_columns(
    values: dict[str, object],
    *,
    dsad: bool = False,
) -> None:
    def target(column: str) -> str:
        return adapt_column_for_dsad(column) if dsad else column

    for mapping in CALCULATED_COLUMN_MAPPINGS:
        left_value = _calculation_number(values.get(target(mapping.left_column)))
        right_value = _calculation_number(values.get(target(mapping.right_column)))
        result: float | None = None
        if left_value is not None and right_value is not None:
            if mapping.operation == "subtract":
                result = left_value - right_value
            elif mapping.operation == "multiply":
                result = left_value * right_value
            elif mapping.operation == "ratio":
                denominator = mapping.fixed_divisor * right_value
                if denominator != 0:
                    result = left_value / denominator * mapping.multiplier
            elif mapping.operation == "subtract_then_multiply":
                factor_value = _calculation_number(
                    values.get(target(mapping.factor_column or ""))
                )
                if factor_value is not None:
                    result = (
                        left_value
                        - right_value * mapping.right_multiplier
                    ) * factor_value * mapping.multiplier
            else:
                raise RuntimeError(
                    f"Operacao de coluna calculada invalida: {mapping.operation}"
                )

        if result is None:
            values[target(mapping.target_column)] = ""
            continue
        rounded = round(result, 10)
        values[target(mapping.target_column)] = (
            int(rounded) if rounded.is_integer() else rounded
        )


def calculate_gross_value(values: dict[str, object]) -> int | float | None:
    fixed_installment = _calculation_number(values.get("L"))
    variable_installment = _calculation_number(values.get("N"))
    distributor_cost = _calculation_number(values.get("O"))
    if (
        fixed_installment is None
        or variable_installment is None
        or distributor_cost is None
    ):
        return None

    rounded = round(
        fixed_installment + variable_installment - distributor_cost,
        10,
    )
    return int(rounded) if rounded.is_integer() else rounded


def _calculation_number(value: object) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    normalized = str(value).strip().replace(" ", "").replace("%", "")
    if "," in normalized and "." in normalized:
        normalized = normalized.replace(".", "").replace(",", ".")
    elif "," in normalized:
        normalized = normalized.replace(",", ".")
    try:
        return float(normalized)
    except ValueError:
        return None


def extract_uc_values(task: dict) -> tuple[str, str]:
    primary = _raw_field_text(_custom_field(task, UC_PRIMARY_FIELD_ID))
    fallback = _raw_field_text(_custom_field(task, UC_FALLBACK_FIELD_ID))
    return primary, fallback


def extract_uc(task: dict) -> str:
    _uc_aneel, uc = extract_uc_values(task)
    return uc


def extract_distributor(task: dict) -> str:
    value = _resolve_dropdown(_custom_field(task, DISTRIBUTOR_FIELD_ID))
    return " ".join(value.split())


def extract_contract_period(
    task: dict,
    *,
    timezone_name: str,
) -> tuple[date | None, date | None, bool]:
    start_raw = _raw_field_text(_custom_field(task, CONTRACT_START_FIELD_ID))
    end_raw = _raw_field_text(_custom_field(task, CONTRACT_END_FIELD_ID))
    start = parse_month(start_raw, timezone_name=timezone_name)
    end = parse_month(end_raw, timezone_name=timezone_name)
    invalid_end = bool(end_raw) and end is None
    return start, end, invalid_end


def normalize_usina_name(task_name: object, uc_values: tuple[str, str]) -> str:
    name = unicodedata.normalize("NFC", str(task_name or ""))
    name = re.sub(r"\s+", " ", name).strip()

    unique_ucs = sorted(
        {value.strip() for value in uc_values if value and value.strip()},
        key=len,
        reverse=True,
    )
    for uc in unique_ucs:
        escaped = re.escape(uc)
        name = re.sub(
            rf"(?i)(?:\bUC\b\s*[:#\-–—]?\s*)?{escaped}(?!\d)",
            " ",
            name,
        )

        compact_uc = re.sub(r"\D", "", uc)
        if compact_uc and compact_uc != uc:
            name = re.sub(
                rf"(?i)(?:\bUC\b\s*[:#\-–—]?\s*)?{re.escape(compact_uc)}(?!\d)",
                " ",
                name,
            )

    name = re.sub(r"(?i)(?:^|\s)[\[(]?\s*UC\s*[\])]?\s*$", " ", name)
    name = re.sub(r"\s+", " ", name)
    return name.strip(" \t\r\n-–—|:;/()[]")


def current_reference_month(
    timezone_name: str,
    *,
    now: datetime | None = None,
) -> date:
    current = now or datetime.now(ZoneInfo(timezone_name))
    if current.tzinfo is None:
        current = current.replace(tzinfo=ZoneInfo(timezone_name))
    else:
        current = current.astimezone(ZoneInfo(timezone_name))
    return date(current.year, current.month, 1)


def next_reference_month(month: date) -> date:
    if month.month == 12:
        return date(month.year + 1, 1, 1)
    return date(month.year, month.month + 1, 1)


def contract_reference_months(
    start: date,
    end: date | None,
    *,
    upper_month: date,
) -> list[date]:
    effective_end = min(end, upper_month) if end is not None else upper_month
    if start > effective_end:
        return []

    months: list[date] = []
    current = date(start.year, start.month, 1)
    while current <= effective_end:
        months.append(current)
        current = next_reference_month(current)
    return months


def build_usina_rows(
    tasks: list[dict],
    *,
    upper_month: date,
    timezone_name: str,
) -> BuildResult:
    rows: list[UsinaRow] = []
    without_uc = 0
    without_contract_start = 0
    invalid_contract_period = 0
    outside_contract_window = 0
    seen_task_ids: set[str] = set()

    for task in tasks:
        task_id = str(task.get("id") or "").strip()
        if task_id and task_id in seen_task_ids:
            continue
        if task_id:
            seen_task_ids.add(task_id)

        uc_values = extract_uc_values(task)
        uc = uc_values[1]
        uc_aneel = uc_values[0]
        if not uc:
            without_uc += 1
            continue

        contract_start, contract_end, invalid_end = extract_contract_period(
            task,
            timezone_name=timezone_name,
        )
        if contract_start is None:
            without_contract_start += 1
            continue
        if invalid_end or (
            contract_end is not None and contract_end < contract_start
        ):
            invalid_contract_period += 1
            continue

        meses_referencia = contract_reference_months(
            contract_start,
            contract_end,
            upper_month=upper_month,
        )
        if not meses_referencia:
            outside_contract_window += 1
            continue

        task_name = str(task.get("name") or "").strip()
        nome_usina = normalize_usina_name(task_name, uc_values) or task_name
        distribuidora = extract_distributor(task)
        clickup_values = extract_clickup_sheet_values(task)
        regulatory_framework = extract_regulatory_framework(task)
        for mes_referencia in meses_referencia:
            rows.append(
                UsinaRow(
                    task_id=task_id,
                    uc=uc,
                    uc_aneel=uc_aneel,
                    nome_usina=nome_usina,
                    mes_referencia=mes_referencia,
                    distribuidora=distribuidora,
                    contract_start=contract_start,
                    regulatory_framework=regulatory_framework,
                    clickup_values=clickup_values,
                )
            )

    rows.sort(
        key=lambda row: (
            normalize_key(row.nome_usina),
            row.uc,
            row.mes_referencia,
            row.task_id,
        )
    )
    return BuildResult(
        rows=rows,
        tasks_received=len(tasks),
        tasks_without_uc=without_uc,
        tasks_without_contract_start=without_contract_start,
        tasks_with_invalid_contract_period=invalid_contract_period,
        tasks_outside_contract_window=outside_contract_window,
    )
