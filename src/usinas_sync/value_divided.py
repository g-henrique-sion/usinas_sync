from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from .transformers import (
    extract_clickup_field_value,
    extract_contract_period,
    extract_uc_values,
    normalize_key,
    normalize_usina_name,
)
from .value_parsers import normalize_uc


VALUE_DIVIDED_SHEET_TITLE = "Valor Dividido"
VALUE_DIVIDED_EXPECTED_HEADERS = (
    "UC Aneel",
    "Usina",
    "CPF/CNPJ Recebedor",
    "Mes Referencia",
    "Bruto",
    "Porcentagem",
    "IR",
    "Liquido",
    "Banco",
    "Codigo do Banco",
    "Agencia",
    "Numero da Conta",
    "PIX",
)

HOLDER_DOCUMENT_FIELD_ID = "6bcbff0f-3228-44e1-b7d7-14efa915fc31"
PARTNER_DOCUMENT_FIELD_IDS = (
    "eb05997a-ca5b-45f3-8991-c51fe2b8c12b",
    "83aa034c-f806-42f6-b321-e7e8a7c49839",
    "61040dab-4966-4225-82f4-062181c3c1ac",
    "65a554be-9adb-4af8-a96f-494ad0d2dab3",
)
RECEIVER_PERCENTAGE_FIELD_IDS = (
    "0bbc1878-e22a-418c-a27f-68215114188d",
    "7e56f491-cb7f-4a22-a4b3-b790ae349a1e",
    "f14ef236-352c-4724-bcf8-29f42b2de371",
    "31a8c9ad-c6a1-4bed-b71e-31b94e96b819",
)
RECEIVER_BANK_FIELD_IDS = (
    "41a9c3b3-fdb3-4506-b643-023e671029c0",
    "6afd32ed-12af-4e05-afb4-7cf7e8e5bda8",
    "a6ca889e-6105-4f11-a629-da8933906f0e",
    "8237305b-5166-492d-8f2c-6296f67e31b4",
)
RECEIVER_BANK_CODE_FIELD_IDS = (
    "8991c700-42d3-4c34-b6d1-371fbbed6b86",
    "100cd4ca-fee0-4ddf-8f6b-e32c4f078b26",
    "c148e188-fe39-4224-8a31-9460652d0c01",
    "80559ff6-9bfc-4f50-b5b4-99ffcb80bb8a",
)
RECEIVER_AGENCY_FIELD_IDS = (
    "0743b7b1-8616-4503-885c-67a9f5ba2f70",
    "a973950a-47b3-4dcb-a1ca-c49e0c94fc4f",
    "d6093e91-2dc1-4392-af1b-e19d8171ccf4",
    "82f5a45a-dabd-4f3f-98a1-332804698dfb",
)
RECEIVER_ACCOUNT_FIELD_IDS = (
    "99aa810d-87e3-4227-b3e6-d87832f6fe82",
    "14ee198d-4b7c-487e-997d-9ae05e2535b7",
    "e3e13ea5-e4cb-4f03-8a50-7921b10cca53",
    "2f7dd92b-f01c-435a-b494-5d074f3f6cb0",
)
RECEIVER_PIX_FIELD_IDS = (
    "89d87ae1-6a86-4878-bb2b-7fab1b4b6d8f",
    "78a5cc57-1f18-4fac-94d9-da93ad40398b",
    "7254d751-a81a-4554-97b1-c03bfe67f2d4",
    "a199a14f-7be4-4df9-acf8-96313fe59f20",
)


@dataclass(frozen=True)
class ReceiverProfile:
    position: int
    document: str
    percentage_raw: object
    bank: str
    bank_code: str
    agency: str
    account_number: str
    pix: str


@dataclass(frozen=True)
class ValueDividedTaskProfile:
    task_id: str
    uc_aneel: str
    usina_name: str
    normalized_name: str
    contract_start: date | None
    contract_end: date | None
    receivers: tuple[ReceiverProfile, ...]

    def to_state(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "uc_aneel": self.uc_aneel,
            "usina_name": self.usina_name,
            "normalized_name": self.normalized_name,
            "contract_start": (
                self.contract_start.isoformat() if self.contract_start else ""
            ),
            "contract_end": self.contract_end.isoformat() if self.contract_end else "",
            "receivers": [
                {
                    "position": receiver.position,
                    "document": receiver.document,
                    "percentage_raw": receiver.percentage_raw,
                    "bank": receiver.bank,
                    "bank_code": receiver.bank_code,
                    "agency": receiver.agency,
                    "account_number": receiver.account_number,
                    "pix": receiver.pix,
                }
                for receiver in self.receivers
            ],
        }

    @classmethod
    def from_state(cls, payload: dict[str, object]) -> ValueDividedTaskProfile | None:
        task_id = str(payload.get("task_id") or "").strip()
        if not task_id:
            return None

        receivers: list[ReceiverProfile] = []
        for raw_receiver in payload.get("receivers") or []:
            if not isinstance(raw_receiver, dict):
                continue
            try:
                position = int(raw_receiver.get("position") or 0)
            except (TypeError, ValueError):
                continue
            if position not in {1, 2, 3, 4}:
                continue
            receivers.append(
                ReceiverProfile(
                    position=position,
                    document=str(raw_receiver.get("document") or "").strip(),
                    percentage_raw=raw_receiver.get("percentage_raw", ""),
                    bank=str(raw_receiver.get("bank") or "").strip(),
                    bank_code=str(raw_receiver.get("bank_code") or "").strip(),
                    agency=str(raw_receiver.get("agency") or "").strip(),
                    account_number=str(
                        raw_receiver.get("account_number") or ""
                    ).strip(),
                    pix=str(raw_receiver.get("pix") or "").strip(),
                )
            )

        usina_name = str(payload.get("usina_name") or "").strip()
        normalized_name = str(payload.get("normalized_name") or "").strip()
        return cls(
            task_id=task_id,
            uc_aneel=str(payload.get("uc_aneel") or "").strip(),
            usina_name=usina_name,
            normalized_name=normalized_name or normalize_key(usina_name),
            contract_start=_state_date(payload.get("contract_start")),
            contract_end=_state_date(payload.get("contract_end")),
            receivers=tuple(sorted(receivers, key=lambda receiver: receiver.position)),
        )


@dataclass(frozen=True)
class ValueDividedSourceRow:
    source_sheet: str
    source_row: int
    uc_aneel: object
    usina: object
    reference_month: date | None
    reference_month_value: object
    gross_value: object


@dataclass(frozen=True)
class ValueDividedRow:
    source_sheet: str
    source_row: int
    task_id: str
    receiver_position: int
    uc_aneel: object
    usina: object
    receiver_document: str
    reference_month_value: object
    gross_value: object
    percentage: object
    income_tax: object
    net_value: object
    bank: str
    bank_code: str
    agency: str
    account_number: str
    pix: str

    def sheet_values(self) -> list[object]:
        return [
            self.uc_aneel,
            self.usina,
            self.receiver_document,
            self.reference_month_value,
            self.gross_value,
            self.percentage,
            self.income_tax,
            self.net_value,
            self.bank,
            self.bank_code,
            self.agency,
            self.account_number,
            self.pix,
        ]


@dataclass(frozen=True)
class ValueDividedBuildResult:
    rows: list[ValueDividedRow]
    source_rows: int
    matched_source_rows: int
    unmatched_source_rows: int
    source_rows_without_receivers: int
    receivers_without_percentage: int
    receivers_with_invalid_percentage: int


def build_task_profiles(
    tasks: list[dict],
    *,
    timezone_name: str,
) -> list[ValueDividedTaskProfile]:
    profiles: list[ValueDividedTaskProfile] = []
    seen_task_ids: set[str] = set()
    for task in tasks:
        task_id = str(task.get("id") or "").strip()
        if not task_id or task_id in seen_task_ids:
            continue
        seen_task_ids.add(task_id)

        uc_aneel, uc = extract_uc_values(task)
        task_name = str(task.get("name") or "").strip()
        usina_name = normalize_usina_name(task_name, (uc_aneel, uc)) or task_name
        contract_start, contract_end, invalid_end = extract_contract_period(
            task,
            timezone_name=timezone_name,
        )
        if invalid_end:
            contract_end = None

        holder_document = _field_text(task, HOLDER_DOCUMENT_FIELD_ID)
        receivers: list[ReceiverProfile] = []
        for position, field_ids in enumerate(
            zip(
                PARTNER_DOCUMENT_FIELD_IDS,
                RECEIVER_PERCENTAGE_FIELD_IDS,
                RECEIVER_BANK_FIELD_IDS,
                RECEIVER_BANK_CODE_FIELD_IDS,
                RECEIVER_AGENCY_FIELD_IDS,
                RECEIVER_ACCOUNT_FIELD_IDS,
                RECEIVER_PIX_FIELD_IDS,
            ),
            start=1,
        ):
            (
                document_field_id,
                percentage_field_id,
                bank_field_id,
                bank_code_field_id,
                agency_field_id,
                account_field_id,
                pix_field_id,
            ) = field_ids
            document = _field_text(task, document_field_id)
            if position == 1 and not document:
                document = holder_document
            if not document:
                continue
            receivers.append(
                ReceiverProfile(
                    position=position,
                    document=document,
                    percentage_raw=extract_clickup_field_value(
                        task,
                        percentage_field_id,
                    ),
                    bank=_field_text(task, bank_field_id),
                    bank_code=_field_text(task, bank_code_field_id),
                    agency=_field_text(task, agency_field_id),
                    account_number=_field_text(task, account_field_id),
                    pix=_field_text(task, pix_field_id),
                )
            )

        profiles.append(
            ValueDividedTaskProfile(
                task_id=task_id,
                uc_aneel=uc_aneel,
                usina_name=usina_name,
                normalized_name=normalize_key(usina_name),
                contract_start=contract_start,
                contract_end=contract_end,
                receivers=tuple(receivers),
            )
        )
    return profiles


def merge_task_profiles(
    existing_payloads: list[dict[str, object]],
    updated_tasks: list[dict],
    *,
    timezone_name: str,
) -> list[ValueDividedTaskProfile]:
    profiles_by_id: dict[str, ValueDividedTaskProfile] = {}
    for payload in existing_payloads:
        if not isinstance(payload, dict):
            continue
        profile = ValueDividedTaskProfile.from_state(payload)
        if profile is not None:
            profiles_by_id[profile.task_id] = profile
    for profile in build_task_profiles(updated_tasks, timezone_name=timezone_name):
        profiles_by_id[profile.task_id] = profile
    return sorted(profiles_by_id.values(), key=lambda profile: profile.task_id)


def build_value_divided_rows(
    source_rows: list[ValueDividedSourceRow],
    profiles: list[ValueDividedTaskProfile],
) -> ValueDividedBuildResult:
    profiles_by_uc: dict[str, list[ValueDividedTaskProfile]] = {}
    profiles_by_name: dict[str, list[ValueDividedTaskProfile]] = {}
    for profile in profiles:
        normalized_uc = normalize_uc(profile.uc_aneel)
        if normalized_uc:
            profiles_by_uc.setdefault(normalized_uc, []).append(profile)
        if profile.normalized_name:
            profiles_by_name.setdefault(profile.normalized_name, []).append(profile)

    rows: list[ValueDividedRow] = []
    matched_source_rows = 0
    unmatched_source_rows = 0
    source_rows_without_receivers = 0
    receivers_without_percentage = 0
    receivers_with_invalid_percentage = 0
    for source in source_rows:
        profile = _select_profile(source, profiles_by_uc, profiles_by_name)
        if profile is None:
            unmatched_source_rows += 1
            continue
        matched_source_rows += 1
        if not profile.receivers:
            source_rows_without_receivers += 1
            continue

        for receiver in profile.receivers:
            percentage, percentage_status = _percentage_value(
                receiver.percentage_raw
            )
            if percentage_status == "missing":
                receivers_without_percentage += 1
            elif percentage_status == "invalid":
                receivers_with_invalid_percentage += 1
            net_value = _net_value(source.gross_value, percentage)
            rows.append(
                ValueDividedRow(
                    source_sheet=source.source_sheet,
                    source_row=source.source_row,
                    task_id=profile.task_id,
                    receiver_position=receiver.position,
                    uc_aneel=source.uc_aneel,
                    usina=source.usina,
                    receiver_document=receiver.document,
                    reference_month_value=source.reference_month_value,
                    gross_value=source.gross_value,
                    percentage="" if percentage is None else _sheet_number(percentage),
                    income_tax="",
                    net_value=net_value,
                    bank=receiver.bank,
                    bank_code=receiver.bank_code,
                    agency=receiver.agency,
                    account_number=receiver.account_number,
                    pix=receiver.pix,
                )
            )

    return ValueDividedBuildResult(
        rows=rows,
        source_rows=len(source_rows),
        matched_source_rows=matched_source_rows,
        unmatched_source_rows=unmatched_source_rows,
        source_rows_without_receivers=source_rows_without_receivers,
        receivers_without_percentage=receivers_without_percentage,
        receivers_with_invalid_percentage=receivers_with_invalid_percentage,
    )


def profiles_to_state(
    profiles: list[ValueDividedTaskProfile],
) -> list[dict[str, object]]:
    return [profile.to_state() for profile in profiles]


def _select_profile(
    source: ValueDividedSourceRow,
    profiles_by_uc: dict[str, list[ValueDividedTaskProfile]],
    profiles_by_name: dict[str, list[ValueDividedTaskProfile]],
) -> ValueDividedTaskProfile | None:
    normalized_name = normalize_key(source.usina)
    candidates = list(profiles_by_uc.get(normalize_uc(source.uc_aneel), []))
    selected = _select_unique_candidate(
        candidates,
        reference_month=source.reference_month,
        normalized_name=normalized_name,
    )
    if selected is not None:
        return selected

    return _select_unique_candidate(
        list(profiles_by_name.get(normalized_name, [])),
        reference_month=source.reference_month,
        normalized_name=normalized_name,
    )


def _select_unique_candidate(
    candidates: list[ValueDividedTaskProfile],
    *,
    reference_month: date | None,
    normalized_name: str,
) -> ValueDividedTaskProfile | None:
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    if normalized_name:
        named = [
            candidate
            for candidate in candidates
            if candidate.normalized_name == normalized_name
        ]
        if named:
            candidates = named
    if len(candidates) == 1:
        return candidates[0]

    if reference_month is not None:
        in_contract = [
            candidate
            for candidate in candidates
            if candidate.contract_start is not None
            and candidate.contract_start <= reference_month
            and (
                candidate.contract_end is None
                or reference_month <= candidate.contract_end
            )
        ]
        if in_contract:
            latest_start = max(
                candidate.contract_start
                for candidate in in_contract
                if candidate.contract_start is not None
            )
            candidates = [
                candidate
                for candidate in in_contract
                if candidate.contract_start == latest_start
            ]
    return candidates[0] if len(candidates) == 1 else None


def _field_text(task: dict, field_id: str) -> str:
    value = extract_clickup_field_value(task, field_id)
    return " ".join(str(value or "").split())


def _percentage_value(value: object) -> tuple[Decimal | None, str]:
    if value in (None, "") or isinstance(value, bool):
        return None, "missing"
    raw = str(value).strip()
    if not raw:
        return None, "missing"
    has_percent_symbol = "%" in raw
    parsed = _decimal_number(raw)
    if parsed is None or parsed < 0:
        return None, "invalid"
    if has_percent_symbol or parsed > 1:
        parsed /= Decimal("100")
    return parsed, "valid"


def _net_value(gross_value: object, percentage: Decimal | None) -> object:
    gross = _decimal_number(gross_value)
    if gross is None or percentage is None:
        return ""
    return _sheet_number(gross * percentage)


def _decimal_number(value: object) -> Decimal | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    text = str(value).strip().replace("R$", "").replace("%", "").replace(" ", "")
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


def _sheet_number(value: Decimal) -> int | float:
    rounded = round(float(value), 10)
    return int(rounded) if rounded.is_integer() else rounded


def _state_date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None
