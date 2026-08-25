from __future__ import annotations

import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials

from .config import Settings
from .transformers import (
    CLICKUP_TARGET_COLUMNS,
    EXTERNAL_SOURCE_TARGET_COLUMNS,
    MANAGED_TARGET_COLUMNS,
    UsinaRow,
    adapt_column_for_dsad,
    apply_calculated_columns,
    calculate_gross_value,
    extract_clickup_sheet_values,
    extract_contract_period,
    extract_distributor,
    extract_regulatory_framework,
    extract_uc_values,
    normalize_key,
    normalize_usina_name,
)
from .value_parsers import normalize_uc, parse_month
from .value_divided import (
    VALUE_DIVIDED_EXPECTED_HEADERS,
    VALUE_DIVIDED_SHEET_TITLE,
    ValueDividedRow,
    ValueDividedSourceRow,
)


logger = logging.getLogger(__name__)

SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"
EXPECTED_HEADERS = ("UC", "UC Aneel", "Nome da Usina", "Mês Referência")
VALOR_BRUTO_EXPECTED_HEADERS = (
    "Data do Pagamento",
    "UC",
    "UC Aneel",
    "Nome da Usina",
    "Mes Referencia",
    "Distribuidora",
    "Creditos Efetivamente Compensados (kWh)",
    "B3 Convencional Tarifa",
    "FIO B",
    "Tarifa B3 GDII",
    "% de reajuste",
    "Parcela Fixa",
    "Fca %",
    "Parcela Variavel",
    "Custo da Fatura da Distribuidora",
    "Valor Bruto",
    "Potencia [ kWp ]",
    "Constante Performance",
    "Subtracao FCA %",
    "Enquadramento Regulatorio",
)
VALOR_BRUTO_PREVIOUS_HEADERS_WITH_A3A = (
    *VALOR_BRUTO_EXPECTED_HEADERS[:8],
    "A3a VERDE TARIFA",
    *VALOR_BRUTO_EXPECTED_HEADERS[8:],
)
HISTORY_DATA_START_ROW = 2
HISTORY_NAME_COLUMN = "G"
HISTORY_UC_COLUMN = "I"
HISTORY_MONTH_COLUMN = "J"
HISTORY_EXCEPTIONS_SHEET_TITLE = "D/S/A/D"
HISTORY_ADDITIONAL_MARKERS = (
    "adicional",
    "additional",
    "complementar",
    "complemento",
)
HISTORY_BALANCE_MARKERS = (
    "saldo",
    "residual",
    "remanescente",
)
HISTORY_DUPLICATE_MARKERS = (
    "pagamento duplicado",
    "pgto duplicado",
    "duplicata",
    "duplicado",
    "duplicada",
    "repetido",
    "repetida",
)
HISTORY_TERMINATION_MARKERS = (
    "distrato",
    "rescisao",
    "rescindido",
)
HISTORY_IGNORED_ROW_MARKERS = (
    *HISTORY_ADDITIONAL_MARKERS,
    *HISTORY_BALANCE_MARKERS,
    *HISTORY_DUPLICATE_MARKERS,
)
HISTORY_EXCEPTIONS_EXPECTED_HEADERS = (
    "Data do Pagamento",
    "UC",
    "UC Aneel",
    "Nome da Usina",
    "Mes Referencia",
    "Distribuidora",
    "Tipo",
    "Creditos Efetivamente Compensados (kWh)",
    "B3 Convencional Tarifa",
    "FIO B",
    "Tarifa B3 GDII",
    "% de reajuste",
    "Parcela Fixa",
    "Fca %",
    "Parcela Variavel",
    "Custo da Fatura da Distribuidora",
    "Valor Bruto",
    "Potencia [ kWp ]",
    "Constante Performance",
    "Subtracao FCA %",
    "Enquadramento Regulatorio",
)
HISTORY_EXCEPTIONS_PREVIOUS_HEADERS_WITH_A3A = (
    *HISTORY_EXCEPTIONS_EXPECTED_HEADERS[:9],
    "A3a VERDE TARIFA",
    *HISTORY_EXCEPTIONS_EXPECTED_HEADERS[9:],
)
HISTORY_EXCEPTIONS_LEGACY_HEADERS = (
    "Data do Pagamento",
    "UC",
    "UC Aneel",
    "Nome da Usina",
    "Mes Referencia",
    "Distribuidora",
    "Tipo",
    "Creditos Efetivamente Compensados (kWh)",
    "Tarifa da distribuidora",
    "FIO B",
    "Tarifa B3 GDII",
    "% de reajuste",
    "Parcela Fixa",
    "Fca %",
    "Parcela Variavel",
    "Custo da Fatura da Distribuidora",
    "Valor Bruto",
    "Potencia [ kWp ]",
    "Constante Performance",
    "Subtracao FCA %",
)

VALUE_DIVIDED_DATA_START_ROW = 2

SHEET_NUMBER_FORMATS = (
    ("K", "K", {"type": "PERCENT", "pattern": "0.00%"}),
    ("L", "L", {"type": "CURRENCY", "pattern": "[$R$ -416]#,##0.00"}),
    ("M", "M", {"type": "NUMBER", "pattern": "0.00\"%\""}),
    ("N", "P", {"type": "CURRENCY", "pattern": "[$R$ -416]#,##0.00"}),
    ("R", "R", {"type": "CURRENCY", "pattern": "[$R$ -416]#,##0.00"}),
)


@dataclass(frozen=True)
class HistoryValueMapping:
    source_column: str
    target_column: str
    label: str


HISTORY_VALUE_MAPPINGS = (
    HistoryValueMapping(
        source_column="B",
        target_column="A",
        label="Data do Pagamento",
    ),
    HistoryValueMapping(
        source_column="L",
        target_column="G",
        label="Creditos Efetivamente Compensados",
    ),
    HistoryValueMapping(
        source_column="O",
        target_column="O",
        label="Custo da Fatura da Distribuidora",
    ),
    HistoryValueMapping(
        source_column="P",
        target_column="P",
        label="Valor Bruto",
    ),
)

HISTORY_EXCEPTION_VALUE_MAPPINGS = (
    HistoryValueMapping(
        source_column="B",
        target_column="A",
        label="Data do Pagamento",
    ),
    HistoryValueMapping(
        source_column="L",
        target_column="H",
        label="Creditos Efetivamente Compensados",
    ),
    HistoryValueMapping(
        source_column="M",
        target_column="I",
        label="Tarifa da distribuidora historica",
    ),
    HistoryValueMapping(
        source_column="O",
        target_column="P",
        label="Custo da Fatura da Distribuidora",
    ),
    HistoryValueMapping(
        source_column="P",
        target_column="Q",
        label="Valor Bruto",
    ),
)


@dataclass(frozen=True)
class ExistingValorBrutoRow:
    sheet_row: int
    uc: str
    uc_aneel: str
    mes_referencia: date | None
    distribuidora: str


@dataclass(frozen=True)
class HistoryExceptionRow:
    source_row: int
    uc: str
    uc_aneel: str
    nome_usina: str
    mes_referencia: date | None
    mes_referencia_raw: object
    distribuidora: str
    contract_start: date | None
    regulatory_framework: str
    tipo: str
    values: dict[str, object]


@dataclass(frozen=True)
class HistoricalDataset:
    rows: list[UsinaRow]
    values_by_key: dict[tuple[str, str], dict[str, object]]
    exception_rows: list[HistoryExceptionRow]
    source_gross_total: Decimal
    canonical_gross_total: Decimal
    exception_gross_total: Decimal
    source_rows: int
    ignored_special_rows: int
    invalid_rows: int
    duplicate_keys: int
    conflicting_values: int
    name_fallback_matches: int
    tasks_not_found: int


@dataclass
class _GrossValueMethodStats:
    fca_start_month: date
    historical_ari_preserved: int = 0
    historical_ari_missing: int = 0
    fca_v1_calculated: int = 0
    fca_v1_missing_inputs: int = 0
    fca_v1_rows_with_ari_value: int = 0

    def apply(
        self,
        values: dict[str, object],
        historical_values: dict[str, object] | None,
        *,
        reference_month: date,
    ) -> None:
        historical_gross = (historical_values or {}).get("P", "")

        if reference_month < self.fca_start_month:
            if historical_gross not in (None, ""):
                values["P"] = historical_gross
                self.historical_ari_preserved += 1
            else:
                values["P"] = ""
                self.historical_ari_missing += 1
            return

        if historical_gross not in (None, ""):
            self.fca_v1_rows_with_ari_value += 1
        calculated = calculate_gross_value(values)
        if calculated is None:
            values["P"] = ""
            self.fca_v1_missing_inputs += 1
            return

        values["P"] = calculated
        self.fca_v1_calculated += 1

    def log(self, *, context: str) -> None:
        logger.info(
            "%s Metodologia Valor Bruto: HISTORICO ate=%s, FCA_V1 desde=%s, "
            "historicos_preservados=%d, historicos_sem_P=%d, "
            "fca_v1_calculados=%d, fca_v1_sem_insumos=%d, "
            "fca_v1_com_P_ari_ignorado=%d.",
            context,
            (self.fca_start_month - timedelta(days=1)).strftime("%m/%Y"),
            self.fca_start_month.strftime("%m/%Y"),
            self.historical_ari_preserved,
            self.historical_ari_missing,
            self.fca_v1_calculated,
            self.fca_v1_missing_inputs,
            self.fca_v1_rows_with_ari_value,
        )


def _normalize_header(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _normalize_history_name(
    value: object,
    uc_values: tuple[str, ...] = (),
) -> str:
    name = normalize_usina_name(value, uc_values)
    name = re.sub(
        r"(?i)\s*(?:[-|:]\s*)?(?:adicional|additional|complementar|"
        r"complemento|saldo|residual|remanescente)(?:\s+\d{4})?\s*$",
        " ",
        name,
    )
    name = re.sub(
        r"(?i)\s*[-|:]?\s*\bUC\b\s*[:#-]?\s*[0-9./-]+\s*$",
        " ",
        name,
    )
    return normalize_key(name)


def _history_exception_type(
    source_name: object,
    raw_month: object,
) -> str | None:
    normalized_name = _normalize_header(source_name)
    normalized_month = _normalize_header(raw_month)
    if any(
        marker in normalized_month
        for marker in HISTORY_TERMINATION_MARKERS
    ):
        return "Distrato"
    if any(
        marker in normalized_name or marker in normalized_month
        for marker in HISTORY_ADDITIONAL_MARKERS
    ):
        return "Adicional"
    if any(
        marker in normalized_name or marker in normalized_month
        for marker in HISTORY_BALANCE_MARKERS
    ):
        return "Saldo"
    if any(
        marker in normalized_name or marker in normalized_month
        for marker in HISTORY_DUPLICATE_MARKERS
    ):
        return "Duplicata"
    return None


def _decimal_value(value: object) -> Decimal | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None

    text = str(value).strip().replace("R$", "").replace(" ", "")
    if not text:
        return None
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    text = re.sub(r"[^0-9.+-]", "", text)
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _gross_balance_identity(uc: object, uc_aneel: object) -> str:
    return normalize_uc(uc_aneel) or normalize_uc(uc)


def _sheet_number(value: Decimal) -> int | float:
    rounded = round(float(value), 10)
    return int(rounded) if rounded.is_integer() else rounded


def _value_divided_cell_token(value: object) -> tuple[str, str]:
    if value in (None, ""):
        return "empty", ""
    if isinstance(value, bool):
        return "bool", str(value)
    if isinstance(value, (int, float, Decimal)):
        try:
            return "number", str(Decimal(str(value)).normalize())
        except InvalidOperation:
            pass
    return "text", str(value).strip()


def _apply_negative_balance(
    raw_gross: object,
    balance: Decimal,
) -> tuple[object, Decimal, bool]:
    gross = _decimal_value(raw_gross)
    if gross is None:
        return raw_gross, balance, False
    if gross < 0:
        return raw_gross, balance + gross, False
    if gross <= 0 or balance >= 0:
        return raw_gross, balance, False

    adjusted = gross + balance
    remaining_balance = adjusted if adjusted < 0 else Decimal("0")
    return _sheet_number(adjusted), remaining_balance, True


def _apply_post_history_negative_balances(
    prepared_rows: list[tuple[UsinaRow, dict[str, object]]],
    *,
    start_month: date,
) -> tuple[int, int, int]:
    groups: dict[
        str,
        list[tuple[date, int, dict[str, object]]],
    ] = {}
    for order, (row, values) in enumerate(prepared_rows):
        if row.mes_referencia < start_month:
            continue
        identity = _gross_balance_identity(row.uc, row.uc_aneel)
        if not identity:
            continue
        groups.setdefault(identity, []).append(
            (row.mes_referencia, order, values)
        )

    negative_rows = 0
    adjusted_positive_rows = 0
    pending_balances = 0
    for group_rows in groups.values():
        balance = Decimal("0")
        for _month, _order, values in sorted(group_rows):
            raw_gross = values.get("P", "")
            gross = _decimal_value(raw_gross)
            if gross is not None and gross < 0:
                negative_rows += 1
            adjusted, balance, was_adjusted = _apply_negative_balance(
                raw_gross,
                balance,
            )
            if was_adjusted:
                values["P"] = adjusted
                adjusted_positive_rows += 1
        if balance < 0:
            pending_balances += 1

    return negative_rows, adjusted_positive_rows, pending_balances


def _a1_sheet_title(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def _column_letter(index_zero_based: int) -> str:
    value = index_zero_based + 1
    letters = ""
    while value:
        value, remainder = divmod(value - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _column_index(column_letter: str) -> int:
    value = 0
    for char in column_letter.strip().upper():
        if not "A" <= char <= "Z":
            raise ValueError(f"Coluna invalida: {column_letter!r}")
        value = value * 26 + ord(char) - 64
    return value - 1


def _managed_target_columns() -> set[str]:
    return {
        *(mapping.target_column for mapping in HISTORY_VALUE_MAPPINGS),
        *MANAGED_TARGET_COLUMNS,
    }


def _extra_managed_target_columns() -> list[str]:
    return sorted(
        (
            column
            for column in _managed_target_columns()
            if _column_index(column) > _column_index("F")
        ),
        key=_column_index,
    )


def _sheet_serial(value: date) -> int:
    return (value - date(1899, 12, 30)).days


class GoogleSheetsManager:
    def __init__(self, settings: Settings) -> None:
        if settings.google_service_account_info is None:
            raise RuntimeError("Credenciais Google nao foram carregadas.")
        credentials = Credentials.from_service_account_info(
            settings.google_service_account_info,
            scopes=[SHEETS_SCOPE],
        )
        self._session = AuthorizedSession(credentials)
        self._spreadsheet_id = settings.google_spreadsheet_id
        self._sheet_title = settings.google_sheet_title
        self._history_spreadsheet_id = settings.history_spreadsheet_id
        self._history_sheet_title = settings.history_sheet_title
        self._gross_value_fca_start_month = settings.gross_value_fca_start_month
        self._timezone = settings.timezone

    def close(self) -> None:
        self._session.close()

    def read_historical_dataset(self, tasks: list[dict]) -> HistoricalDataset:
        source_columns = [
            HISTORY_NAME_COLUMN,
            HISTORY_UC_COLUMN,
            HISTORY_MONTH_COLUMN,
            *(mapping.source_column for mapping in HISTORY_VALUE_MAPPINGS),
            *(
                mapping.source_column
                for mapping in HISTORY_EXCEPTION_VALUE_MAPPINGS
            ),
        ]
        first_col_index = min(_column_index(column) for column in source_columns)
        last_col_index = max(_column_index(column) for column in source_columns)
        first_col = _column_letter(first_col_index)
        last_col = _column_letter(last_col_index)
        source = self._values_get_from_spreadsheet(
            self._history_spreadsheet_id,
            self._history_sheet_title,
            f"{first_col}{HISTORY_DATA_START_ROW}:{last_col}",
        )

        tasks_by_uc: dict[str, list[dict]] = {}
        tasks_by_name: dict[str, list[dict]] = {}
        for task in tasks:
            task_id = str(task.get("id") or "").strip()
            uc_aneel, old_uc = extract_uc_values(task)
            contract_start, contract_end, invalid_contract_end = (
                extract_contract_period(
                    task,
                    timezone_name=self._timezone,
                )
            )
            normalized_name = _normalize_history_name(
                task.get("name"),
                (uc_aneel, old_uc),
            )
            info = {
                "task_id": task_id,
                "uc": old_uc,
                "uc_aneel": uc_aneel,
                "name": normalize_usina_name(
                    task.get("name"),
                    (uc_aneel, old_uc),
                )
                or str(task.get("name") or "").strip(),
                "normalized_name": normalized_name,
                "distributor": extract_distributor(task),
                "regulatory_framework": extract_regulatory_framework(task),
                "clickup_values": extract_clickup_sheet_values(task),
                "contract_start": contract_start,
                "contract_end": contract_end,
                "invalid_contract_end": invalid_contract_end,
            }
            for uc_value in (old_uc, uc_aneel):
                normalized_uc = normalize_uc(uc_value)
                if not normalized_uc:
                    continue
                indexed_tasks = tasks_by_uc.setdefault(normalized_uc, [])
                if not any(
                    candidate["task_id"] == task_id
                    for candidate in indexed_tasks
                ):
                    indexed_tasks.append(info)
            if normalized_name:
                tasks_by_name.setdefault(normalized_name, []).append(info)

        canonical: dict[tuple[str, date], dict] = {}
        normal_rows_by_key: dict[tuple[str, date], list[dict]] = {}
        exception_rows: list[HistoryExceptionRow] = []
        exception_counts: dict[str, int] = {}
        source_gross_total = Decimal("0")
        source_rows = 0
        ignored_special_rows = 0
        invalid_rows = 0
        duplicate_keys = 0
        conflicting_values = 0
        name_fallback_matches = 0
        tasks_not_found = 0
        contract_period_matches = 0
        latest_start_matches = 0
        rows_after_history_cutoff = 0
        rows_without_cutoff_month = 0

        name_offset = _column_index(HISTORY_NAME_COLUMN) - first_col_index
        uc_offset = _column_index(HISTORY_UC_COLUMN) - first_col_index
        month_offset = _column_index(HISTORY_MONTH_COLUMN) - first_col_index
        payment_date_offset = _column_index("B") - first_col_index

        def mapped_values(
            source_row: list,
            mappings: tuple[HistoryValueMapping, ...],
        ) -> dict[str, object]:
            values: dict[str, object] = {}
            for mapping in mappings:
                value_offset = (
                    _column_index(mapping.source_column) - first_col_index
                )
                value = (
                    source_row[value_offset]
                    if len(source_row) > value_offset
                    else ""
                )
                if value not in (None, ""):
                    values[mapping.target_column] = value
            return values

        def add_exception(
            *,
            sheet_row: int,
            source_name: str,
            raw_uc: object,
            raw_month: object,
            task_info: dict | None,
            tipo: str,
            values: dict[str, object],
        ) -> None:
            resolved_values = dict(values)
            if task_info is not None:
                for column, value in task_info["clickup_values"].items():
                    resolved_values[
                        adapt_column_for_dsad(column)
                    ] = value
            exception_rows.append(
                HistoryExceptionRow(
                    source_row=sheet_row,
                    uc=str(
                        task_info["uc"]
                        if task_info is not None
                        else raw_uc or ""
                    ).strip(),
                    uc_aneel=(
                        task_info["uc_aneel"] if task_info is not None else ""
                    ),
                    nome_usina=(
                        task_info["name"] if task_info is not None else source_name
                    ),
                    mes_referencia=parse_month(raw_month),
                    mes_referencia_raw=raw_month,
                    distribuidora=(
                        task_info["distributor"] if task_info is not None else ""
                    ),
                    contract_start=(
                        task_info["contract_start"]
                        if task_info is not None
                        else None
                    ),
                    regulatory_framework=(
                        task_info["regulatory_framework"]
                        if task_info is not None
                        else ""
                    ),
                    tipo=tipo,
                    values=resolved_values,
                )
            )
            exception_counts[tipo] = exception_counts.get(tipo, 0) + 1

        def narrow_candidates_by_contract(
            candidates: list[dict],
            month: date | None,
        ) -> tuple[list[dict], bool, bool]:
            if month is None or len(candidates) <= 1:
                return candidates, False, False

            valid_candidates = [
                candidate
                for candidate in candidates
                if candidate["contract_start"] is not None
                and not candidate["invalid_contract_end"]
                and candidate["contract_start"] <= month
                and (
                    candidate["contract_end"] is None
                    or month <= candidate["contract_end"]
                )
            ]
            if not valid_candidates:
                return [], False, False

            latest_start = max(
                candidate["contract_start"]
                for candidate in valid_candidates
            )
            latest_candidates = [
                candidate
                for candidate in valid_candidates
                if candidate["contract_start"] == latest_start
            ]
            return (
                latest_candidates,
                len(latest_candidates) == 1,
                len(valid_candidates) > len(latest_candidates),
            )

        for offset, source_row in enumerate(source):
            if not any(value not in (None, "") for value in source_row):
                continue
            sheet_row = HISTORY_DATA_START_ROW + offset
            source_name = str(
                source_row[name_offset] if len(source_row) > name_offset else ""
            ).strip()
            raw_uc = source_row[uc_offset] if len(source_row) > uc_offset else ""
            raw_month = (
                source_row[month_offset]
                if len(source_row) > month_offset
                else ""
            )
            month = self._history_month(raw_month)
            raw_payment_date = (
                source_row[payment_date_offset]
                if len(source_row) > payment_date_offset
                else ""
            )
            cutoff_month = month or parse_month(
                raw_payment_date,
                timezone_name=self._timezone,
            )
            if cutoff_month is None:
                rows_without_cutoff_month += 1
                continue
            if cutoff_month >= self._gross_value_fca_start_month:
                rows_after_history_cutoff += 1
                continue

            source_rows += 1
            exception_values = mapped_values(
                source_row,
                HISTORY_EXCEPTION_VALUE_MAPPINGS,
            )
            gross_value = _decimal_value(exception_values.get("Q"))
            if gross_value is not None:
                source_gross_total += gross_value
            special_type = _history_exception_type(source_name, raw_month)

            raw_uc_text = str(raw_uc or "").strip()
            normalized_source_uc = normalize_uc(raw_uc)
            source_uc_is_numeric = bool(
                re.fullmatch(r"\d+", normalized_source_uc)
            )
            source_uc_is_malformed = bool(
                re.search(r"[-–—]\s*$", raw_uc_text)
            )
            normalized_source_name = _normalize_history_name(
                source_name,
                (raw_uc_text,),
            )
            candidates = (
                tasks_by_uc.get(normalized_source_uc, [])
                if source_uc_is_numeric
                else []
            )
            if len(candidates) > 1 and normalized_source_name:
                named_candidates = [
                    candidate
                    for candidate in candidates
                    if candidate["normalized_name"] == normalized_source_name
                ]
                if len(named_candidates) == 1:
                    candidates = named_candidates
                elif named_candidates:
                    candidates = named_candidates
            (
                candidates,
                matched_by_contract,
                selected_latest_start,
            ) = narrow_candidates_by_contract(candidates, month)
            if matched_by_contract:
                contract_period_matches += 1
            if selected_latest_start:
                latest_start_matches += 1
            if len(candidates) > 1:
                candidate_profiles = {
                    (
                        candidate["uc"],
                        candidate["uc_aneel"],
                        candidate["normalized_name"],
                        candidate["distributor"],
                        candidate["contract_start"],
                        candidate["contract_end"],
                        tuple(
                            sorted(
                                (
                                    column,
                                    str(value),
                                )
                                for column, value in candidate[
                                    "clickup_values"
                                ].items()
                            )
                        ),
                    )
                    for candidate in candidates
                }
                if len(candidate_profiles) == 1:
                    candidates = candidates[:1]

            matched_by_name = False
            needs_name_fallback = (
                not source_uc_is_numeric
                or source_uc_is_malformed and len(candidates) != 1
            )
            if needs_name_fallback and normalized_source_name:
                candidates = tasks_by_name.get(normalized_source_name, [])
                (
                    candidates,
                    matched_by_contract,
                    selected_latest_start,
                ) = narrow_candidates_by_contract(candidates, month)
                if matched_by_contract:
                    contract_period_matches += 1
                if selected_latest_start:
                    latest_start_matches += 1
                matched_by_name = len(candidates) == 1

            task_info = candidates[0] if len(candidates) == 1 else None
            if matched_by_name:
                name_fallback_matches += 1

            if special_type is not None:
                ignored_special_rows += 1
                add_exception(
                    sheet_row=sheet_row,
                    source_name=source_name,
                    raw_uc=raw_uc,
                    raw_month=raw_month,
                    task_info=task_info,
                    tipo=special_type,
                    values=exception_values,
                )
                continue

            if month is None:
                invalid_rows += 1
                add_exception(
                    sheet_row=sheet_row,
                    source_name=source_name,
                    raw_uc=raw_uc,
                    raw_month=raw_month,
                    task_info=task_info,
                    tipo="Sem mês de referência",
                    values=exception_values,
                )
                logger.warning(
                    "Historico: linha %d sem mes valido; Usina=%s, UC=%s, mes=%r.",
                    sheet_row,
                    source_name,
                    raw_uc,
                    raw_month,
                )
                continue

            if source_uc_is_malformed and task_info is None:
                invalid_rows += 1
                add_exception(
                    sheet_row=sheet_row,
                    source_name=source_name,
                    raw_uc=raw_uc,
                    raw_month=raw_month,
                    task_info=task_info,
                    tipo="Sem UC válida",
                    values=exception_values,
                )
                logger.warning(
                    "Historico: linha %d com UC malformada sem card unico; "
                    "Usina=%s, UC=%s, mes=%s.",
                    sheet_row,
                    source_name,
                    raw_uc,
                    month.strftime("%m/%Y"),
                )
                continue
            if not source_uc_is_numeric and task_info is None:
                invalid_rows += 1
                add_exception(
                    sheet_row=sheet_row,
                    source_name=source_name,
                    raw_uc=raw_uc,
                    raw_month=raw_month,
                    task_info=task_info,
                    tipo="Sem UC válida",
                    values=exception_values,
                )
                logger.warning(
                    "Historico: linha %d sem UC resolvivel; Usina=%s, mes=%s.",
                    sheet_row,
                    source_name,
                    month.strftime("%m/%Y"),
                )
                continue
            if task_info is None:
                tasks_not_found += 1

            resolved_uc = str(
                task_info["uc"] if task_info is not None else raw_uc
            ).strip()
            normalized_resolved_uc = normalize_uc(resolved_uc)
            if not normalized_resolved_uc:
                invalid_rows += 1
                add_exception(
                    sheet_row=sheet_row,
                    source_name=source_name,
                    raw_uc=raw_uc,
                    raw_month=raw_month,
                    task_info=task_info,
                    tipo="Sem UC válida",
                    values=exception_values,
                )
                continue

            values = mapped_values(source_row, HISTORY_VALUE_MAPPINGS)

            key = (normalized_resolved_uc, month)
            normal_rows_by_key.setdefault(key, []).append(
                {
                    "task_info": task_info,
                    "source_name": source_name,
                    "raw_uc": raw_uc,
                    "raw_month": raw_month,
                    "exception_values": exception_values,
                    "source_row": sheet_row,
                }
            )
            existing = canonical.get(key)
            if existing is None:
                canonical[key] = {
                    "task_info": task_info,
                    "source_name": source_name,
                    "resolved_uc": resolved_uc,
                    "values": values,
                    "value_source_rows": {
                        target_column: sheet_row
                        for target_column in values
                    },
                    "source_row": sheet_row,
                }
                continue

            duplicate_keys += 1
            if existing["task_info"] is None and task_info is not None:
                existing["task_info"] = task_info
                existing["resolved_uc"] = resolved_uc
            for target_column, value in values.items():
                previous = existing["values"].get(target_column)
                if previous not in (None, "") and (
                    self._history_value_token(previous)
                    != self._history_value_token(value)
                ):
                    conflicting_values += 1
                    logger.warning(
                        "Historico: ultimo valor normal mantido para UC=%s, "
                        "mes=%s, coluna=%s; linha %d -> %d.",
                        normalized_resolved_uc,
                        month.strftime("%m/%Y"),
                        target_column,
                        existing["source_row"],
                        sheet_row,
                    )
                existing["values"][target_column] = value
                existing["value_source_rows"][target_column] = sheet_row
            existing["source_row"] = sheet_row

        main_to_exception_columns = {
            "A": "A",
            "G": "H",
            "O": "P",
            "P": "Q",
        }
        for key, source_rows_for_key in normal_rows_by_key.items():
            if len(source_rows_for_key) <= 1:
                continue
            selected_source_rows = canonical[key]["value_source_rows"]
            for duplicate in source_rows_for_key[:-1]:
                duplicate_values = dict(duplicate["exception_values"])
                for main_column, exception_column in (
                    main_to_exception_columns.items()
                ):
                    if (
                        selected_source_rows.get(main_column)
                        == duplicate["source_row"]
                    ):
                        duplicate_values.pop(exception_column, None)
                add_exception(
                    sheet_row=duplicate["source_row"],
                    source_name=duplicate["source_name"],
                    raw_uc=duplicate["raw_uc"],
                    raw_month=duplicate["raw_month"],
                    task_info=duplicate["task_info"],
                    tipo="Duplicata",
                    values=duplicate_values,
                )

        rows: list[UsinaRow] = []
        values_by_key: dict[tuple[str, str], dict[str, object]] = {}
        for (normalized_uc, month), item in canonical.items():
            task_info = item["task_info"]
            rows.append(
                UsinaRow(
                    task_id=(
                        task_info["task_id"] if task_info is not None else ""
                    ),
                    uc=(
                        task_info["uc"]
                        if task_info is not None
                        else item["resolved_uc"]
                    ),
                    uc_aneel=(
                        task_info["uc_aneel"] if task_info is not None else ""
                    ),
                    nome_usina=(
                        task_info["name"]
                        if task_info is not None
                        else item["source_name"]
                    ),
                    mes_referencia=month,
                    distribuidora=(
                        task_info["distributor"]
                        if task_info is not None
                        else ""
                    ),
                    contract_start=(
                        task_info["contract_start"]
                        if task_info is not None
                        else None
                    ),
                    regulatory_framework=(
                        task_info["regulatory_framework"]
                        if task_info is not None
                        else ""
                    ),
                    clickup_values=(
                        task_info["clickup_values"]
                        if task_info is not None
                        else {}
                    ),
                )
            )
            values_by_key[(normalized_uc, str(_sheet_serial(month)))] = dict(
                item["values"]
            )

        rows.sort(
            key=lambda row: (
                normalize_key(row.nome_usina),
                normalize_uc(row.uc),
                row.mes_referencia,
                row.task_id,
            )
        )
        exception_rows.sort(key=lambda row: row.source_row)
        canonical_gross_total = sum(
            (
                _decimal_value(values.get("P")) or Decimal("0")
                for values in values_by_key.values()
            ),
            Decimal("0"),
        )
        exception_gross_total = sum(
            (
                _decimal_value(row.values.get("Q")) or Decimal("0")
                for row in exception_rows
            ),
            Decimal("0"),
        )
        balance_difference = (
            source_gross_total
            - canonical_gross_total
            - exception_gross_total
        )
        if len(rows) + len(exception_rows) != source_rows:
            raise RuntimeError(
                "Particionamento do historico falhou: "
                f"fonte={source_rows}, valor_bruto={len(rows)}, "
                f"dsad={len(exception_rows)}."
            )
        if balance_difference != Decimal("0"):
            raise RuntimeError(
                "Validacao financeira do historico falhou: "
                f"diferenca={balance_difference}."
            )
        logger.info(
            "Historico canonico: linhas_fonte=%d, chaves=%d, "
            "linhas_dsad=%d, especiais=%d, invalidas=%d, "
            "duplicatas_de_chave=%d, conflitos=%d, fallback_nome=%d, "
            "match_vigencia=%d, sobreposicao_inicio_recente=%d, "
            "sem_card_unico=%d, limite_historico=%s, posteriores_ao_limite=%d, "
            "sem_mes_para_corte=%d.",
            source_rows,
            len(rows),
            len(exception_rows),
            ignored_special_rows,
            invalid_rows,
            duplicate_keys,
            conflicting_values,
            name_fallback_matches,
            contract_period_matches,
            latest_start_matches,
            tasks_not_found,
            (self._gross_value_fca_start_month - timedelta(days=1)).strftime(
                "%m/%Y"
            ),
            rows_after_history_cutoff,
            rows_without_cutoff_month,
        )
        logger.info(
            "D/S/A/D: tipos=%s; validacao financeira do historico: "
            "Valor Bruto=%s + D/S/A/D=%s = Origem=%s.",
            ", ".join(
                f"{tipo}={quantidade}"
                for tipo, quantidade in sorted(exception_counts.items())
            ),
            canonical_gross_total,
            exception_gross_total,
            source_gross_total,
        )
        return HistoricalDataset(
            rows=rows,
            values_by_key=values_by_key,
            exception_rows=exception_rows,
            source_gross_total=source_gross_total,
            canonical_gross_total=canonical_gross_total,
            exception_gross_total=exception_gross_total,
            source_rows=source_rows,
            ignored_special_rows=ignored_special_rows,
            invalid_rows=invalid_rows,
            duplicate_keys=duplicate_keys,
            conflicting_values=conflicting_values,
            name_fallback_matches=name_fallback_matches,
            tasks_not_found=tasks_not_found,
        )

    def read_value_divided_source_rows(self) -> list[ValueDividedSourceRow]:
        valor_bruto_start_row, _existing_rows, _column_indexes = (
            self._locate_columns()
        )
        valor_bruto_values = self._values_get(
            f"A{valor_bruto_start_row}:T"
        )
        (
            _dsad_props,
            dsad_start_row,
            _dsad_existing_rows,
        ) = self._locate_history_exceptions_sheet()
        dsad_values = self._values_get_for_sheet(
            HISTORY_EXCEPTIONS_SHEET_TITLE,
            f"A{dsad_start_row}:U",
        )

        rows: list[ValueDividedSourceRow] = []
        rows.extend(
            self._value_divided_sources_from_values(
                valor_bruto_values,
                source_sheet=self._sheet_title,
                data_start_row=valor_bruto_start_row,
                gross_column="P",
            )
        )
        rows.extend(
            self._value_divided_sources_from_values(
                dsad_values,
                source_sheet=HISTORY_EXCEPTIONS_SHEET_TITLE,
                data_start_row=dsad_start_row,
                gross_column="Q",
            )
        )
        logger.info(
            "Valor Dividido: fontes lidas de Valor Bruto=%d e D/S/A/D=%d.",
            sum(row.source_sheet == self._sheet_title for row in rows),
            sum(
                row.source_sheet == HISTORY_EXCEPTIONS_SHEET_TITLE
                for row in rows
            ),
        )
        return rows

    def validate_value_divided_layout(self) -> None:
        self._validate_value_divided_sheet()

    def replace_value_divided(self, rows: list[ValueDividedRow]) -> int:
        _props, data_start_row, existing_data_rows = (
            self._locate_value_divided_sheet()
        )
        desired_values = [row.sheet_values() for row in rows]
        if desired_values:
            end_row = data_start_row + len(desired_values) - 1
            self._batch_update_values(
                [
                    {
                        "range": self._qualified_range_for_sheet(
                            VALUE_DIVIDED_SHEET_TITLE,
                            f"A{data_start_row}:M{end_row}",
                        ),
                        "values": desired_values,
                    }
                ]
            )
        else:
            end_row = data_start_row - 1

        clear_from = end_row + 1
        clear_to = data_start_row + existing_data_rows - 1
        if clear_from <= clear_to:
            self._batch_clear_values(
                [
                    self._qualified_range_for_sheet(
                        VALUE_DIVIDED_SHEET_TITLE,
                        f"A{clear_from}:M{clear_to}",
                    )
                ]
            )
        logger.info(
            "Valor Dividido FULL: linhas_escritas=%d, linhas_antigas_limpas=%d.",
            len(desired_values),
            max(0, clear_to - clear_from + 1),
        )
        return len(desired_values)

    def reconcile_value_divided(self, rows: list[ValueDividedRow]) -> int:
        _props, data_start_row, existing_data_rows = (
            self._locate_value_divided_sheet()
        )
        desired_values = [row.sheet_values() for row in rows]
        existing_values = self._values_get_for_sheet(
            VALUE_DIVIDED_SHEET_TITLE,
            f"A{data_start_row}:M",
        )

        changed_indexes: list[int] = []
        for index, desired_row in enumerate(desired_values):
            existing_row = existing_values[index] if index < len(existing_values) else []
            if not self._value_divided_rows_equal(desired_row, existing_row):
                changed_indexes.append(index)

        ranges: list[dict] = []
        if changed_indexes:
            group_start = changed_indexes[0]
            group_end = group_start
            groups: list[tuple[int, int]] = []
            for index in changed_indexes[1:]:
                if index == group_end + 1:
                    group_end = index
                    continue
                groups.append((group_start, group_end))
                group_start = index
                group_end = index
            groups.append((group_start, group_end))

            for first_index, last_index in groups:
                first_row = data_start_row + first_index
                last_row = data_start_row + last_index
                ranges.append(
                    {
                        "range": self._qualified_range_for_sheet(
                            VALUE_DIVIDED_SHEET_TITLE,
                            f"A{first_row}:M{last_row}",
                        ),
                        "values": desired_values[first_index : last_index + 1],
                    }
                )
        self._batch_update_values(ranges)

        clear_from = data_start_row + len(desired_values)
        clear_to = data_start_row + existing_data_rows - 1
        cleared_rows = 0
        if clear_from <= clear_to:
            self._batch_clear_values(
                [
                    self._qualified_range_for_sheet(
                        VALUE_DIVIDED_SHEET_TITLE,
                        f"A{clear_from}:M{clear_to}",
                    )
                ]
            )
            cleared_rows = clear_to - clear_from + 1

        logger.info(
            "Valor Dividido DELTA: linhas_desejadas=%d, alteradas=%d, "
            "removidas=%d, inalteradas=%d.",
            len(desired_values),
            len(changed_indexes),
            cleared_rows,
            max(0, len(desired_values) - len(changed_indexes)),
        )
        return len(changed_indexes) + cleared_rows

    def _value_divided_sources_from_values(
        self,
        values: list[list],
        *,
        source_sheet: str,
        data_start_row: int,
        gross_column: str,
    ) -> list[ValueDividedSourceRow]:
        uc_aneel_index = _column_index("C")
        usina_index = _column_index("D")
        month_index = _column_index("E")
        gross_index = _column_index(gross_column)
        source_rows: list[ValueDividedSourceRow] = []

        def cell(row: list, index: int) -> object:
            return row[index] if len(row) > index else ""

        for offset, row in enumerate(values):
            if not any(value not in (None, "") for value in row):
                continue
            uc_aneel = cell(row, uc_aneel_index)
            usina = cell(row, usina_index)
            month_value = cell(row, month_index)
            gross_value = cell(row, gross_index)
            if not any(
                value not in (None, "")
                for value in (uc_aneel, usina, month_value, gross_value)
            ):
                continue
            reference_month = self._sheet_month(month_value) or parse_month(
                month_value,
                timezone_name=self._timezone,
            )
            source_rows.append(
                ValueDividedSourceRow(
                    source_sheet=source_sheet,
                    source_row=data_start_row + offset,
                    uc_aneel=uc_aneel,
                    usina=usina,
                    reference_month=reference_month,
                    reference_month_value=month_value,
                    gross_value=gross_value,
                )
            )
        return source_rows

    @staticmethod
    def _value_divided_rows_equal(
        desired_row: list[object],
        existing_row: list[object],
    ) -> bool:
        return all(
            _value_divided_cell_token(desired_row[index])
            == _value_divided_cell_token(
                existing_row[index] if index < len(existing_row) else ""
            )
            for index in range(len(VALUE_DIVIDED_EXPECTED_HEADERS))
        )

    def _locate_value_divided_sheet(self) -> tuple[dict, int, int]:
        props = self._validate_value_divided_sheet()
        all_values = self._values_get_for_sheet(
            VALUE_DIVIDED_SHEET_TITLE,
            "A:M",
        )
        return (
            props,
            VALUE_DIVIDED_DATA_START_ROW,
            max(0, len(all_values) - 1),
        )

    def _validate_value_divided_sheet(self) -> dict:
        props = self._find_sheet_properties(VALUE_DIVIDED_SHEET_TITLE)
        if props is None:
            raise RuntimeError(
                f"Aba '{VALUE_DIVIDED_SHEET_TITLE}' nao encontrada."
            )
        header_rows = self._values_get_for_sheet(
            VALUE_DIVIDED_SHEET_TITLE,
            "A1:M1",
        )
        actual = [
            _normalize_header(value)
            for value in (header_rows[0] if header_rows else [])
        ]
        expected = [
            _normalize_header(value)
            for value in VALUE_DIVIDED_EXPECTED_HEADERS
        ]
        if actual[: len(expected)] != expected:
            raise RuntimeError(
                "Layout inseguro para Valor Dividido: os cabecalhos A:M nao "
                "correspondem a UC Aneel | Usina | CPF/CNPJ Recebedor | "
                "Mes Referencia | Bruto | Porcentagem | IR | Liquido | "
                "Banco | Codigo do Banco | Agencia | Numero da Conta | PIX."
            )
        return props

    def replace_valor_bruto(
        self,
        rows: list[UsinaRow],
        *,
        historical_values_by_key: dict[
            tuple[str, str],
            dict[str, object],
        ],
        historical_exception_rows: list[HistoryExceptionRow] | None = None,
    ) -> int:
        data_start_row, existing_data_rows, column_indexes = self._locate_columns()
        exception_data_start_row = 2
        exception_existing_data_rows = 0
        exception_sheet_props: dict | None = None
        if historical_exception_rows is not None:
            (
                exception_sheet_props,
                exception_data_start_row,
                exception_existing_data_rows,
            ) = self._locate_history_exceptions_sheet()
        expected_positions = (1, 2, 3, 4)
        if column_indexes != expected_positions:
            raise RuntimeError(
                "Layout inseguro para escrita: esperado UC=B, UC Aneel=C, "
                "Nome=D e Mes=E; "
                f"encontrado={column_indexes}."
            )
        row_keys = [
            (normalize_uc(row.uc), str(_sheet_serial(row.mes_referencia)))
            for row in rows
        ]
        if len(row_keys) != len(set(row_keys)):
            raise RuntimeError(
                "Validacao historica falhou: existem chaves UC/mes duplicadas."
            )
        missing_historical_keys = set(historical_values_by_key) - set(row_keys)
        if missing_historical_keys:
            raise RuntimeError(
                "Validacao historica falhou antes da escrita: "
                f"chaves_ausentes={len(missing_historical_keys)}."
            )
        logger.info(
            "Validacao historica pre-escrita: chaves=%d, ausentes=0, "
            "duplicadas=0, diferencas_mapeadas=0.",
            len(historical_values_by_key),
        )
        protected_values = self._capture_mapped_values_by_key(data_start_row)
        history_matches = {
            mapping.target_column: 0 for mapping in HISTORY_VALUE_MAPPINGS
        }
        clickup_matches = {column: 0 for column in CLICKUP_TARGET_COLUMNS}
        external_matches = {
            column: 0 for column in EXTERNAL_SOURCE_TARGET_COLUMNS
        }
        extra_target_columns = _extra_managed_target_columns()
        gross_value_stats = _GrossValueMethodStats(
            fca_start_month=self._gross_value_fca_start_month
        )

        ranges: list[dict] = []
        if rows:
            end_row = data_start_row + len(rows) - 1
            values = []
            extra_values = {column: [] for column in extra_target_columns}
            prepared_rows: list[tuple[UsinaRow, dict[str, object]]] = []
            for row in rows:
                month_serial = _sheet_serial(row.mes_referencia)
                key = (normalize_uc(row.uc), str(month_serial))
                resolved_values = dict(protected_values.get(key, {}))
                for mapping in HISTORY_VALUE_MAPPINGS:
                    resolved_values[mapping.target_column] = ""
                historical_values = historical_values_by_key.get(key, {})
                for mapping in HISTORY_VALUE_MAPPINGS:
                    historical_value = historical_values.get(
                        mapping.target_column,
                        "",
                    )
                    resolved_values[mapping.target_column] = historical_value
                    if historical_value not in (None, ""):
                        history_matches[mapping.target_column] += 1
                for column in CLICKUP_TARGET_COLUMNS:
                    clickup_value = row.clickup_values.get(column, "")
                    resolved_values[column] = clickup_value
                    if clickup_value not in (None, ""):
                        clickup_matches[column] += 1
                for column in EXTERNAL_SOURCE_TARGET_COLUMNS:
                    if column not in row.clickup_values:
                        continue
                    external_value = row.clickup_values[column]
                    resolved_values[column] = external_value
                    if external_value not in (None, ""):
                        external_matches[column] += 1
                apply_calculated_columns(resolved_values)
                gross_value_stats.apply(
                    resolved_values,
                    historical_values,
                    reference_month=row.mes_referencia,
                )
                prepared_rows.append((row, resolved_values))

            (
                negative_rows,
                adjusted_positive_rows,
                pending_balances,
            ) = _apply_post_history_negative_balances(
                prepared_rows,
                start_month=self._gross_value_fca_start_month,
            )
            logger.info(
                "Saldo negativo pos-historico: negativos=%d, "
                "positivos_ajustados=%d, saldos_pendentes=%d.",
                negative_rows,
                adjusted_positive_rows,
                pending_balances,
            )

            for row, resolved_values in prepared_rows:
                month_serial = _sheet_serial(row.mes_referencia)
                values.append(
                    [
                        resolved_values.get("A", ""),
                        row.uc,
                        row.uc_aneel,
                        row.nome_usina,
                        month_serial,
                        row.distribuidora,
                    ]
                )
                for column in extra_target_columns:
                    extra_values[column].append([resolved_values.get(column, "")])
            ranges.extend([
                {
                    "range": self._qualified_range(f"A{data_start_row}:F{end_row}"),
                    "values": values,
                }
            ])
            ranges.extend(
                {
                    "range": self._qualified_range(
                        f"{column}{data_start_row}:{column}{end_row}"
                    ),
                    "values": extra_values[column],
                }
                for column in extra_target_columns
            )
        else:
            end_row = data_start_row - 1

        if historical_exception_rows is not None:
            if historical_exception_rows:
                exception_end_row = (
                    exception_data_start_row
                    + len(historical_exception_rows)
                    - 1
                )
                exception_values: list[list[object]] = []
                for exception in historical_exception_rows:
                    resolved_exception_values = dict(exception.values)
                    apply_calculated_columns(
                        resolved_exception_values,
                        dsad=True,
                    )
                    cells: list[object] = [""] * len(
                        HISTORY_EXCEPTIONS_EXPECTED_HEADERS
                    )
                    for column, value in resolved_exception_values.items():
                        cells[_column_index(column)] = value
                    cells[_column_index("B")] = exception.uc
                    cells[_column_index("C")] = exception.uc_aneel
                    cells[_column_index("D")] = exception.nome_usina
                    cells[_column_index("E")] = (
                        _sheet_serial(exception.mes_referencia)
                        if exception.mes_referencia is not None
                        else exception.mes_referencia_raw or ""
                    )
                    cells[_column_index("F")] = exception.distribuidora
                    cells[_column_index("G")] = exception.tipo
                    exception_values.append(cells)
                ranges.append(
                    {
                        "range": self._qualified_range_for_sheet(
                            HISTORY_EXCEPTIONS_SHEET_TITLE,
                            f"A{exception_data_start_row}:U{exception_end_row}",
                        ),
                        "values": exception_values,
                    }
                )
            else:
                exception_end_row = exception_data_start_row - 1
        else:
            exception_end_row = exception_data_start_row - 1

        self._batch_update_values(ranges)
        if rows:
            sheet_props = self._get_sheet_properties()
            self._apply_managed_number_formats(
                sheet_id=int(sheet_props["sheetId"]),
                data_start_row=data_start_row,
                end_row=end_row,
            )
        if historical_exception_rows and exception_sheet_props is not None:
            self._apply_managed_number_formats(
                sheet_id=int(exception_sheet_props["sheetId"]),
                data_start_row=exception_data_start_row,
                end_row=exception_end_row,
                dsad=True,
            )
        if rows:
            for mapping in HISTORY_VALUE_MAPPINGS:
                logger.info(
                    "Historico: %d valores de %s associados na coluna %s.",
                    history_matches[mapping.target_column],
                    mapping.label,
                    mapping.target_column,
                )
            for column in CLICKUP_TARGET_COLUMNS:
                logger.info(
                    "ClickUp: %d valores associados na coluna %s.",
                    clickup_matches[column],
                    column,
                )
            for column in EXTERNAL_SOURCE_TARGET_COLUMNS:
                logger.info(
                    "Fontes externas: %d valores associados na coluna %s.",
                    external_matches[column],
                    column,
                )
            gross_value_stats.log(context="FULL")
        if historical_exception_rows:
            logger.info(
                "D/S/A/D: %d linhas A:U escritas.",
                len(historical_exception_rows),
            )

        clear_from = end_row + 1
        clear_to = data_start_row + existing_data_rows - 1
        if clear_from <= clear_to:
            self._values_clear(f"A{clear_from}:F{clear_to}")
            for column in extra_target_columns:
                self._values_clear(f"{column}{clear_from}:{column}{clear_to}")

        if historical_exception_rows is not None:
            exception_clear_from = exception_end_row + 1
            exception_clear_to = (
                exception_data_start_row + exception_existing_data_rows - 1
            )
            if exception_clear_from <= exception_clear_to:
                self._values_clear_for_sheet(
                    HISTORY_EXCEPTIONS_SHEET_TITLE,
                    f"A{exception_clear_from}:U{exception_clear_to}",
                )

        return len(rows)

    def read_valor_bruto_rows(self) -> list[ExistingValorBrutoRow]:
        data_start_row, _existing_data_rows, column_indexes = self._locate_columns()
        if column_indexes != (1, 2, 3, 4):
            raise RuntimeError(
                "Layout inseguro para delta: esperado UC=B, UC Aneel=C, "
                "Nome=D e Mes=E."
            )
        values = self._values_get(f"B{data_start_row}:F")
        rows: list[ExistingValorBrutoRow] = []
        for offset, row in enumerate(values):
            uc = str(row[0] if len(row) > 0 else "").strip()
            uc_aneel = str(row[1] if len(row) > 1 else "").strip()
            month = self._sheet_month(row[3] if len(row) > 3 else None)
            if not uc or month is None:
                continue
            distributor = str(row[4] if len(row) > 4 else "").strip()
            rows.append(
                ExistingValorBrutoRow(
                    sheet_row=data_start_row + offset,
                    uc=uc,
                    uc_aneel=uc_aneel,
                    mes_referencia=month,
                    distribuidora=distributor,
                )
            )
        return rows

    def update_valor_bruto_rows(self, updates: dict[int, UsinaRow]) -> int:
        if not updates:
            return 0

        data_start_row, _existing_data_rows, _column_indexes = self._locate_columns()
        existing_values_by_row = self._capture_mapped_values_by_row(data_start_row)
        history_values = self._read_history_values()
        extra_target_columns = _extra_managed_target_columns()
        gross_value_stats = _GrossValueMethodStats(
            fca_start_month=self._gross_value_fca_start_month
        )
        ranges: list[dict] = []
        for sheet_row, row in sorted(updates.items()):
            month_serial = _sheet_serial(row.mes_referencia)
            resolved_values = dict(existing_values_by_row.get(sheet_row, {}))
            if row.mes_referencia < self._gross_value_fca_start_month:
                for mapping in HISTORY_VALUE_MAPPINGS:
                    resolved_values[mapping.target_column] = ""
            else:
                resolved_values["A"] = ""
                resolved_values["O"] = ""
            historical_values = history_values.get(
                (normalize_uc(row.uc), str(month_serial)),
                {},
            )
            for mapping in HISTORY_VALUE_MAPPINGS:
                historical_value = historical_values.get(mapping.target_column, "")
                if row.mes_referencia < self._gross_value_fca_start_month:
                    resolved_values[mapping.target_column] = historical_value
            for column in CLICKUP_TARGET_COLUMNS:
                resolved_values[column] = row.clickup_values.get(column, "")
            for column in EXTERNAL_SOURCE_TARGET_COLUMNS:
                if column in row.clickup_values:
                    resolved_values[column] = row.clickup_values[column]
            apply_calculated_columns(resolved_values)
            gross_value_stats.apply(
                resolved_values,
                historical_values,
                reference_month=row.mes_referencia,
            )
            ranges.append(
                {
                    "range": self._qualified_range(f"A{sheet_row}:F{sheet_row}"),
                    "values": [
                        [
                            resolved_values.get("A", ""),
                            row.uc,
                            row.uc_aneel,
                            row.nome_usina,
                            month_serial,
                            row.distribuidora,
                        ]
                    ],
                }
            )
            ranges.extend(
                {
                    "range": self._qualified_range(
                        f"{column}{sheet_row}:{column}{sheet_row}"
                    ),
                    "values": [[resolved_values.get(column, "")]],
                }
                for column in extra_target_columns
            )
        self._batch_update_values(ranges)
        self._reapply_post_history_negative_balances(
            data_start_row=data_start_row,
            affected_sheet_rows=set(updates),
        )
        gross_value_stats.log(context="DELTA")
        return len(updates)

    def update_external_values(
        self,
        updates: dict[int, tuple[str, date, object, object]],
    ) -> int:
        if not updates:
            return 0
        data_start_row, _existing_data_rows, _column_indexes = self._locate_columns()
        existing_values_by_row = self._capture_mapped_values_by_row(data_start_row)
        gross_value_stats = _GrossValueMethodStats(
            fca_start_month=self._gross_value_fca_start_month
        )
        ranges: list[dict] = []
        changed_sheet_rows: set[int] = set()
        changed = 0
        for sheet_row, (
            uc,
            reference_month,
            energy,
            distributor_cost,
        ) in sorted(updates.items()):
            resolved_values = dict(existing_values_by_row.get(sheet_row, {}))
            energy_unchanged = (
                self._history_value_token(resolved_values.get("G", ""))
                == self._history_value_token(energy)
            )
            cost_unchanged = (
                self._history_value_token(resolved_values.get("O", ""))
                == self._history_value_token(distributor_cost)
            )
            if energy_unchanged and cost_unchanged:
                continue
            resolved_values["G"] = energy
            resolved_values["O"] = distributor_cost
            apply_calculated_columns(resolved_values)
            gross_value_stats.apply(
                resolved_values,
                {},
                reference_month=reference_month,
            )
            for column in ("G", "M", "N", "O", "P", "R"):
                ranges.append(
                    {
                        "range": self._qualified_range(f"{column}{sheet_row}:{column}{sheet_row}"),
                        "values": [[resolved_values.get(column, "")]],
                    }
                )
            changed_sheet_rows.add(sheet_row)
            changed += 1
        self._batch_update_values(ranges)
        if changed:
            self._reapply_post_history_negative_balances(
                data_start_row=data_start_row,
                affected_sheet_rows=changed_sheet_rows,
            )
            gross_value_stats.log(context="DELTA FONTES EXTERNAS")
        return changed

    def _reapply_post_history_negative_balances(
        self,
        *,
        data_start_row: int,
        affected_sheet_rows: set[int],
    ) -> int:
        if not affected_sheet_rows:
            return 0

        first_column_index = _column_index("B")
        sheet_values = self._values_get(f"B{data_start_row}:P")

        def cell(row: list, column: str) -> object:
            offset = _column_index(column) - first_column_index
            return row[offset] if len(row) > offset else ""

        affected_identities: set[str] = set()
        for sheet_row in affected_sheet_rows:
            offset = sheet_row - data_start_row
            if not 0 <= offset < len(sheet_values):
                continue
            row = sheet_values[offset]
            identity = _gross_balance_identity(
                cell(row, "B"),
                cell(row, "C"),
            )
            if identity:
                affected_identities.add(identity)
        if not affected_identities:
            return 0

        groups: dict[
            str,
            list[tuple[date, int, object, object]],
        ] = {}
        for offset, row in enumerate(sheet_values):
            identity = _gross_balance_identity(
                cell(row, "B"),
                cell(row, "C"),
            )
            if identity not in affected_identities:
                continue
            month = self._sheet_month(cell(row, "E"))
            if month is None or month < self._gross_value_fca_start_month:
                continue
            raw_gross = calculate_gross_value(
                {
                    "L": cell(row, "L"),
                    "N": cell(row, "N"),
                    "O": cell(row, "O"),
                }
            )
            groups.setdefault(identity, []).append(
                (
                    month,
                    data_start_row + offset,
                    raw_gross,
                    cell(row, "P"),
                )
            )

        ranges: list[dict] = []
        negative_rows = 0
        adjusted_positive_rows = 0
        pending_balances = 0
        for group_rows in groups.values():
            balance = Decimal("0")
            for _month, sheet_row, raw_gross, current_gross in sorted(group_rows):
                gross = _decimal_value(raw_gross)
                if gross is not None and gross < 0:
                    negative_rows += 1
                desired_gross, balance, was_adjusted = _apply_negative_balance(
                    "" if raw_gross is None else raw_gross,
                    balance,
                )
                if was_adjusted:
                    adjusted_positive_rows += 1
                if self._history_value_token(current_gross) == self._history_value_token(
                    desired_gross
                ):
                    continue
                ranges.append(
                    {
                        "range": self._qualified_range(
                            f"P{sheet_row}:P{sheet_row}"
                        ),
                        "values": [[desired_gross]],
                    }
                )
            if balance < 0:
                pending_balances += 1

        self._batch_update_values(ranges)
        logger.info(
            "Saldo negativo pos-historico no delta: usinas=%d, negativos=%d, "
            "positivos_ajustados=%d, saldos_pendentes=%d, linhas_P_atualizadas=%d.",
            len(groups),
            negative_rows,
            adjusted_positive_rows,
            pending_balances,
            len(ranges),
        )
        return len(ranges)

    def clear_valor_bruto_rows(self, sheet_rows: set[int]) -> int:
        if not sheet_rows:
            return 0

        data_start_row, _existing_data_rows, _column_indexes = self._locate_columns()
        safe_rows = sorted(
            {row for row in sheet_rows if row >= data_start_row},
            reverse=True,
        )
        if not safe_rows:
            return 0

        contiguous_ranges: list[tuple[int, int]] = []
        range_high = safe_rows[0]
        range_low = range_high
        for sheet_row in safe_rows[1:]:
            if sheet_row == range_low - 1:
                range_low = sheet_row
                continue
            contiguous_ranges.append((range_low, range_high))
            range_low = sheet_row
            range_high = sheet_row
        contiguous_ranges.append((range_low, range_high))

        last_managed_column = _column_letter(
            max(
                _column_index("F"),
                *(_column_index(column) for column in _managed_target_columns()),
            )
        )
        ranges = [
            self._qualified_range(
                f"A{first_row}:{last_managed_column}{last_row}"
            )
            for first_row, last_row in contiguous_ranges
        ]
        self._batch_clear_values(ranges)
        return len(safe_rows)

    def _batch_update_values(self, ranges: list[dict]) -> None:
        if not ranges:
            return
        safe_ranges: list[dict] = []
        for item in ranges:
            if set(item) != {"range", "values"}:
                raise RuntimeError(
                    "Protecao de formatacao: escrita aceita somente range e values."
                )
            safe_ranges.append(
                {
                    "range": item["range"],
                    "values": item["values"],
                }
            )
        for offset in range(0, len(safe_ranges), 500):
            self._request_json(
                "POST",
                f"{SHEETS_API}/{self._spreadsheet_id}/values:batchUpdate",
                json_body={
                    "valueInputOption": "RAW",
                    "data": safe_ranges[offset : offset + 500],
                },
            )

    def _batch_clear_values(self, ranges: list[str]) -> None:
        if not ranges:
            return
        if any(not isinstance(a1_range, str) or not a1_range for a1_range in ranges):
            raise RuntimeError(
                "Protecao de formatacao: intervalos de limpeza invalidos."
            )
        self._request_json(
            "POST",
            f"{SHEETS_API}/{self._spreadsheet_id}/values:batchClear",
            json_body={"ranges": list(ranges)},
        )

    def _apply_managed_number_formats(
        self,
        *,
        sheet_id: int,
        data_start_row: int,
        end_row: int,
        dsad: bool = False,
    ) -> None:
        if end_row < data_start_row:
            return

        requests: list[dict] = []
        for start_column, end_column, number_format in SHEET_NUMBER_FORMATS:
            if dsad:
                start_column = adapt_column_for_dsad(start_column)
                end_column = adapt_column_for_dsad(end_column)
            requests.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": data_start_row - 1,
                            "endRowIndex": end_row,
                            "startColumnIndex": _column_index(start_column),
                            "endColumnIndex": _column_index(end_column) + 1,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "numberFormat": dict(number_format),
                            }
                        },
                        "fields": "userEnteredFormat.numberFormat",
                    }
                }
            )

        self._request_json(
            "POST",
            f"{SHEETS_API}/{self._spreadsheet_id}:batchUpdate",
            json_body={"requests": requests},
            allow_formatting_change=True,
        )

    def _qualified_range(self, a1_range: str) -> str:
        return self._qualified_range_for_sheet(self._sheet_title, a1_range)

    @staticmethod
    def _qualified_range_for_sheet(sheet_title: str, a1_range: str) -> str:
        return f"{_a1_sheet_title(sheet_title)}!{a1_range}"

    @staticmethod
    def _sheet_month(value: object) -> date | None:
        if isinstance(value, datetime):
            return date(value.year, value.month, 1)
        if isinstance(value, date):
            return date(value.year, value.month, 1)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            parsed = datetime(1899, 12, 30) + timedelta(days=float(value))
            return date(parsed.year, parsed.month, 1)
        return None

    def _capture_mapped_values_by_key(
        self,
        data_start_row: int,
    ) -> dict[tuple[str, str], dict[str, object]]:
        target_columns = _managed_target_columns()
        first_col_index = min(
            _column_index("B"),
            _column_index("E"),
            *(_column_index(column) for column in target_columns),
        )
        last_col_index = max(
            _column_index("B"),
            _column_index("E"),
            *(_column_index(column) for column in target_columns),
        )
        rows = self._values_get(
            f"{_column_letter(first_col_index)}{data_start_row}:"
            f"{_column_letter(last_col_index)}"
        )
        uc_offset = _column_index("B") - first_col_index
        month_offset = _column_index("E") - first_col_index
        values_by_key: dict[tuple[str, str], dict[str, object]] = {}
        for row in rows:
            uc = normalize_uc(row[uc_offset] if len(row) > uc_offset else "")
            month = row[month_offset] if len(row) > month_offset else ""
            month_token = self._history_value_token(month)
            if not uc or not month_token:
                continue
            target_values: dict[str, object] = {}
            for column in target_columns:
                offset = _column_index(column) - first_col_index
                value = row[offset] if len(row) > offset else ""
                if value not in (None, ""):
                    target_values[column] = value
            if target_values:
                values_by_key[(uc, month_token)] = target_values
        return values_by_key

    def _capture_mapped_values_by_row(
        self,
        data_start_row: int,
    ) -> dict[int, dict[str, object]]:
        target_columns = _managed_target_columns()
        first_col_index = min(_column_index(column) for column in target_columns)
        last_col_index = max(_column_index(column) for column in target_columns)
        rows = self._values_get(
            f"{_column_letter(first_col_index)}{data_start_row}:"
            f"{_column_letter(last_col_index)}"
        )
        values_by_row: dict[int, dict[str, object]] = {}
        for offset, row in enumerate(rows):
            target_values: dict[str, object] = {}
            for column in target_columns:
                column_offset = _column_index(column) - first_col_index
                value = row[column_offset] if len(row) > column_offset else ""
                if value not in (None, ""):
                    target_values[column] = value
            if target_values:
                values_by_row[data_start_row + offset] = target_values
        return values_by_row

    def _read_history_values(
        self,
    ) -> dict[tuple[str, str], dict[str, object]]:
        source_columns = [
            HISTORY_NAME_COLUMN,
            HISTORY_UC_COLUMN,
            HISTORY_MONTH_COLUMN,
            *(mapping.source_column for mapping in HISTORY_VALUE_MAPPINGS),
        ]
        first_col_index = min(_column_index(column) for column in source_columns)
        last_col_index = max(_column_index(column) for column in source_columns)
        first_col = _column_letter(first_col_index)
        last_col = _column_letter(last_col_index)
        rows = self._values_get_from_spreadsheet(
            self._history_spreadsheet_id,
            self._history_sheet_title,
            f"{first_col}{HISTORY_DATA_START_ROW}:{last_col}",
        )

        name_offset = _column_index(HISTORY_NAME_COLUMN) - first_col_index
        uc_offset = _column_index(HISTORY_UC_COLUMN) - first_col_index
        month_offset = _column_index(HISTORY_MONTH_COLUMN) - first_col_index
        values_by_key: dict[tuple[str, str], dict[str, object]] = {}
        source_row_by_value: dict[tuple[tuple[str, str], str], int] = {}
        invalid_keys = 0
        ignored_special_rows = 0
        replaced_values = 0
        source_rows = 0
        rows_after_history_cutoff = 0

        for offset, row in enumerate(rows):
            if not any(value not in (None, "") for value in row):
                continue

            source_rows += 1
            sheet_row = HISTORY_DATA_START_ROW + offset
            name = row[name_offset] if len(row) > name_offset else ""
            month_raw = row[month_offset] if len(row) > month_offset else None
            normalized_markers = _normalize_header(f"{name} {month_raw}")
            if any(marker in normalized_markers for marker in HISTORY_IGNORED_ROW_MARKERS):
                ignored_special_rows += 1
                continue

            uc_raw = row[uc_offset] if len(row) > uc_offset else None
            uc = self._normalize_history_uc(uc_raw)
            month = self._history_month(month_raw)
            if not uc or month is None:
                invalid_keys += 1
                continue
            if month >= self._gross_value_fca_start_month:
                rows_after_history_cutoff += 1
                continue

            key = (uc, str(_sheet_serial(month)))
            target_values = values_by_key.setdefault(key, {})
            for mapping in HISTORY_VALUE_MAPPINGS:
                source_offset = _column_index(mapping.source_column) - first_col_index
                value = row[source_offset] if len(row) > source_offset else ""
                if value in (None, ""):
                    continue

                existing = target_values.get(mapping.target_column)
                if existing not in (None, ""):
                    if self._history_value_token(existing) != self._history_value_token(value):
                        replaced_values += 1
                        first_row = source_row_by_value[
                            (key, mapping.target_column)
                        ]
                        logger.warning(
                            "Historico: mais de um valor normal para UC=%s, "
                            "mes=%s, campo=%s; substituida linha %d pela linha %d.",
                            uc,
                            month.strftime("%m/%Y"),
                            mapping.label,
                            first_row,
                            sheet_row,
                        )
                target_values[mapping.target_column] = value
                source_row_by_value[(key, mapping.target_column)] = sheet_row

        values_by_key = {
            key: values
            for key, values in values_by_key.items()
            if values
        }
        logger.info(
            "Historico: linhas=%d, chaves_com_valor=%d, "
            "linhas_sem_chave_valida=%d, especiais_ignorados=%d, "
            "valores_substituidos_pelo_ultimo=%d, limite_historico=%s, "
            "posteriores_ao_limite=%d.",
            source_rows,
            len(values_by_key),
            invalid_keys,
            ignored_special_rows,
            replaced_values,
            (self._gross_value_fca_start_month - timedelta(days=1)).strftime(
                "%m/%Y"
            ),
            rows_after_history_cutoff,
        )
        return values_by_key

    @staticmethod
    def _normalize_history_uc(value: object) -> str:
        text = str(value or "").strip()
        if re.search(r"[-–—]\s*$", text):
            return ""
        return normalize_uc(value)

    @staticmethod
    def _history_month(value: object) -> date | None:
        if isinstance(value, str):
            normalized = _normalize_header(value)
            if "distrato" in normalized or "saldo" in normalized:
                return None
        return parse_month(value)

    @staticmethod
    def _history_value_token(value: object) -> str:
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value).strip()

    def _get_sheet_properties(self) -> dict:
        props = self._find_sheet_properties(self._sheet_title)
        if props is not None:
            return props
        raise RuntimeError(
            f"Aba '{self._sheet_title}' nao encontrada na planilha configurada."
        )

    def _locate_history_exceptions_sheet(self) -> tuple[dict, int, int]:
        props = self._find_sheet_properties(HISTORY_EXCEPTIONS_SHEET_TITLE)
        if props is None:
            raise RuntimeError(
                f"Aba '{HISTORY_EXCEPTIONS_SHEET_TITLE}' nao encontrada."
            )
        header_rows = self._values_get_for_sheet(
            HISTORY_EXCEPTIONS_SHEET_TITLE,
            "A1:V1",
        )
        actual = [
            _normalize_header(value)
            for value in (header_rows[0] if header_rows else [])
        ]
        expected = [
            _normalize_header(value)
            for value in HISTORY_EXCEPTIONS_EXPECTED_HEADERS
        ]
        previous_with_a3a = [
            _normalize_header(value)
            for value in HISTORY_EXCEPTIONS_PREVIOUS_HEADERS_WITH_A3A
        ]
        if actual[: len(previous_with_a3a)] == previous_with_a3a:
            self._delete_sheet_column(
                sheet_id=int(props["sheetId"]),
                column_index=_column_index("J"),
            )
            logger.info(
                "D/S/A/D: coluna A3a VERDE TARIFA (J) removida; "
                "layout migrado de A:V para A:U."
            )
            header_rows = self._values_get_for_sheet(
                HISTORY_EXCEPTIONS_SHEET_TITLE,
                "A1:U1",
            )
            actual = [
                _normalize_header(value)
                for value in (header_rows[0] if header_rows else [])
            ]
        if actual[: len(expected)] != expected:
            previous = expected[:-1]
            legacy = [
                _normalize_header(value)
                for value in HISTORY_EXCEPTIONS_LEGACY_HEADERS
            ]
            if actual[: len(previous)] == previous and not any(
                actual[len(previous) : len(expected)]
            ):
                self._values_update_for_sheet(
                    HISTORY_EXCEPTIONS_SHEET_TITLE,
                    "A1:U1",
                    [list(HISTORY_EXCEPTIONS_EXPECTED_HEADERS)],
                    value_input_option="RAW",
                )
                logger.info(
                    "D/S/A/D: cabecalho U adicionado ao layout A:U."
                )
            elif actual[: len(legacy)] == legacy and not any(
                actual[len(legacy) : len(expected)]
            ):
                self._values_update_for_sheet(
                    HISTORY_EXCEPTIONS_SHEET_TITLE,
                    "A1:U1",
                    [list(HISTORY_EXCEPTIONS_EXPECTED_HEADERS)],
                    value_input_option="RAW",
                )
                logger.info(
                    "D/S/A/D: cabecalhos atualizados do layout antigo A:T "
                    "para o layout atual A:U."
                )
            else:
                raise RuntimeError(
                    "Layout inseguro para D/S/A/D: os cabecalhos A:U nao "
                    "correspondem ao layout esperado."
                )
        data_start_row = 2
        all_values = self._values_get_for_sheet(
            HISTORY_EXCEPTIONS_SHEET_TITLE,
            "A:U",
        )
        return props, data_start_row, max(0, len(all_values) - 1)

    def _find_sheet_properties(self, title: str) -> dict | None:
        payload = self._request_json(
            "GET",
            f"{SHEETS_API}/{self._spreadsheet_id}",
            params={"fields": "sheets.properties(title,sheetId,gridProperties),properties.title"},
        )
        for sheet in payload.get("sheets") or []:
            props = sheet.get("properties") or {}
            if str(props.get("title") or "") == title:
                return props
        return None

    def _locate_columns(self) -> tuple[int, int, tuple[int, int, int, int]]:
        values = self._values_get("A1:ZZ10")
        expected_full = [
            _normalize_header(value)
            for value in VALOR_BRUTO_EXPECTED_HEADERS
        ]
        previous_with_a3a = [
            _normalize_header(value)
            for value in VALOR_BRUTO_PREVIOUS_HEADERS_WITH_A3A
        ]
        for row in values:
            normalized = [_normalize_header(value) for value in row]
            if (
                normalized[1 : len(previous_with_a3a)]
                != previous_with_a3a[1:]
            ):
                continue
            props = self._get_sheet_properties()
            self._delete_sheet_column(
                sheet_id=int(props["sheetId"]),
                column_index=_column_index("I"),
            )
            logger.info(
                "Valor Bruto: coluna A3a VERDE TARIFA (I) removida; "
                "layout migrado de A:U para A:T."
            )
            values = self._values_get("A1:ZZ10")
            break

        expected = [_normalize_header(value) for value in EXPECTED_HEADERS]
        for row_index, row in enumerate(values, start=1):
            normalized = [_normalize_header(value) for value in row]
            positions: list[int] = []
            for header in expected:
                try:
                    positions.append(normalized.index(header))
                except ValueError:
                    break
            if len(positions) != len(expected):
                continue

            if normalized[1 : len(expected_full)] != expected_full[1:]:
                raise RuntimeError(
                    "Layout inseguro para Valor Bruto: os cabecalhos B:T nao "
                    "correspondem ao layout esperado sem A3a VERDE TARIFA. "
                    "A celula A1 permanece livre para o cabecalho adotado "
                    "pela planilha."
                )

            data_start_row = row_index + 1

            min_col = min(positions)
            max_col = max(positions)
            all_values = self._values_get(
                f"{_column_letter(min_col)}:{_column_letter(max_col)}"
            )
            existing_data_rows = max(0, len(all_values) - data_start_row + 1)
            return data_start_row, existing_data_rows, (
                positions[0],
                positions[1],
                positions[2],
                positions[3],
            )

        first_row = values[0] if values else []
        if not any(str(value or "").strip() for value in first_row[:5]):
            self._values_update("B1:E1", [list(EXPECTED_HEADERS)], value_input_option="RAW")
            all_values = self._values_get("B:E")
            return 2, max(0, len(all_values) - 1), (1, 2, 3, 4)

        raise RuntimeError(
            "Cabecalhos esperados nao encontrados nas primeiras 10 linhas. "
            "Esperado: UC | UC Aneel | Nome da Usina | Mes Referencia."
        )

    def _delete_sheet_column(self, *, sheet_id: int, column_index: int) -> None:
        if sheet_id < 0 or column_index < 0:
            raise RuntimeError("Migracao de layout recebeu coluna invalida.")
        self._request_json(
            "POST",
            f"{SHEETS_API}/{self._spreadsheet_id}:batchUpdate",
            json_body={
                "requests": [
                    {
                        "deleteDimension": {
                            "range": {
                                "sheetId": sheet_id,
                                "dimension": "COLUMNS",
                                "startIndex": column_index,
                                "endIndex": column_index + 1,
                            }
                        }
                    }
                ]
            },
            allow_structural_change=True,
        )

    def _values_get(
        self,
        a1_range: str,
        *,
        value_render_option: str = "UNFORMATTED_VALUE",
    ) -> list[list]:
        return self._values_get_for_sheet(
            self._sheet_title,
            a1_range,
            value_render_option=value_render_option,
        )

    def _values_get_for_sheet(
        self,
        sheet_title: str,
        a1_range: str,
        *,
        value_render_option: str = "UNFORMATTED_VALUE",
    ) -> list[list]:
        return self._values_get_from_spreadsheet(
            self._spreadsheet_id,
            sheet_title,
            a1_range,
            value_render_option=value_render_option,
        )

    def _values_get_from_spreadsheet(
        self,
        spreadsheet_id: str,
        sheet_title: str,
        a1_range: str,
        *,
        value_render_option: str = "UNFORMATTED_VALUE",
    ) -> list[list]:
        encoded_range = quote(f"{_a1_sheet_title(sheet_title)}!{a1_range}", safe="")
        payload = self._request_json(
            "GET",
            f"{SHEETS_API}/{spreadsheet_id}/values/{encoded_range}",
            params={"valueRenderOption": value_render_option},
        )
        values = payload.get("values") or []
        return values if isinstance(values, list) else []

    def _values_update(
        self,
        a1_range: str,
        values: list[list],
        *,
        value_input_option: str,
    ) -> None:
        self._values_update_for_sheet(
            self._sheet_title,
            a1_range,
            values,
            value_input_option=value_input_option,
        )

    def _values_update_for_sheet(
        self,
        sheet_title: str,
        a1_range: str,
        values: list[list],
        *,
        value_input_option: str,
    ) -> None:
        encoded_range = quote(f"{_a1_sheet_title(sheet_title)}!{a1_range}", safe="")
        self._request_json(
            "PUT",
            f"{SHEETS_API}/{self._spreadsheet_id}/values/{encoded_range}",
            params={"valueInputOption": value_input_option},
            json_body={"majorDimension": "ROWS", "values": values},
        )

    def _values_clear(self, a1_range: str) -> None:
        self._values_clear_for_sheet(self._sheet_title, a1_range)

    def _values_clear_for_sheet(
        self,
        sheet_title: str,
        a1_range: str,
    ) -> None:
        encoded_range = quote(
            f"{_a1_sheet_title(sheet_title)}!{a1_range}",
            safe="",
        )
        self._request_json(
            "POST",
            f"{SHEETS_API}/{self._spreadsheet_id}/values/{encoded_range}:clear",
            json_body={},
        )

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        allow_structural_change: bool = False,
        allow_formatting_change: bool = False,
    ) -> dict:
        formatting_endpoint = f"{SHEETS_API}/{self._spreadsheet_id}:batchUpdate"
        if (
            method.upper() != "GET"
            and url == formatting_endpoint
            and not (allow_structural_change or allow_formatting_change)
        ):
            raise RuntimeError(
                "Protecao de formatacao: spreadsheets.batchUpdate esta bloqueado; "
                "o sync pode alterar somente valores."
            )
        for attempt in range(1, 5):
            try:
                response = self._session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=30,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    wait_s = min(2 ** (attempt - 1), 30)
                    logger.warning(
                        "Google Sheets HTTP %s; tentativa %d/4 em %ds.",
                        response.status_code,
                        attempt,
                        wait_s,
                    )
                    time.sleep(wait_s)
                    continue
                response.raise_for_status()
                if not response.content:
                    return {}
                payload = response.json()
                return payload if isinstance(payload, dict) else {}
            except Exception as exc:
                if attempt == 4:
                    raise RuntimeError("Falha na comunicacao com o Google Sheets.") from exc
                wait_s = min(2 ** (attempt - 1), 30)
                logger.warning(
                    "Erro no Google Sheets; tentativa %d/4 em %ds: %s",
                    attempt,
                    wait_s,
                    exc.__class__.__name__,
                )
                time.sleep(wait_s)

        raise RuntimeError("Falha na comunicacao com o Google Sheets.")
