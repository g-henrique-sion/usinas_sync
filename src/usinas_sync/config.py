from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Variavel obrigatoria nao configurada: {name}")
    return value


def _required_month(name: str) -> date:
    raw_value = _required(name)
    try:
        parsed = datetime.strptime(raw_value, "%m/%Y")
    except ValueError as exc:
        raise RuntimeError(
            f"{name} deve estar no formato MM/AAAA: {raw_value!r}"
        ) from exc
    return date(parsed.year, parsed.month, 1)


@dataclass(frozen=True)
class Settings:
    clickup_token: str
    clickup_base_url: str
    clickup_list_id: str
    clickup_additional_list_ids: tuple[str, ...]
    clickup_tariff_list_id: str
    google_service_account_info: dict | None
    google_spreadsheet_id: str
    google_sheet_title: str
    history_spreadsheet_id: str
    history_sheet_title: str
    gross_value_fca_start_month: date
    drive_source_folder_id: str
    powerrev_base_url: str
    powerrev_auth_url: str
    powerrev_account_id: str
    powerrev_api_key: str
    powerrev_timeout_s: int
    powerrev_detail_workers: int
    powerrev_request_delay_s: float
    powerrev_list_batch_size: int
    powerrev_list_cache_ttl_s: int
    powerrev_closed_month_cache_ttl_s: int
    powerrev_forbidden_retry_s: int
    timezone: str
    log_level: str
    data_dir: Path
    delta_sync_interval_s: int
    full_sync_daily_time: str
    full_sync_retry_base_s: int
    full_sync_retry_max_s: int


def load_settings(*, require_google: bool = True) -> Settings:
    service_account_info: dict | None = None
    spreadsheet_id = os.getenv("GOOGLE_SPREADSHEET_ID", "").strip()

    if require_google:
        raw_credentials = _required("GOOGLE_SERVICE_ACCOUNT_JSON")
        try:
            service_account_info = json.loads(raw_credentials)
        except json.JSONDecodeError as exc:
            raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON nao contem JSON valido.") from exc
        if not spreadsheet_id:
            raise RuntimeError("Variavel obrigatoria nao configurada: GOOGLE_SPREADSHEET_ID")

    primary_list_id = _required("CLICKUP_LIST_USINAS")
    additional_list_ids = tuple(
        list_id
        for list_id in (
            item.strip()
            for item in os.getenv(
                "CLICKUP_LIST_USINAS_ADICIONAIS",
                "",
            ).split(",")
        )
        if list_id and list_id != primary_list_id
    )

    return Settings(
        clickup_token=_required("CLICKUP_API_TOKEN"),
        clickup_base_url=os.getenv(
            "CLICKUP_BASE_URL",
            "https://api.clickup.com/api/v2",
        ).strip().rstrip("/"),
        clickup_list_id=primary_list_id,
        clickup_additional_list_ids=additional_list_ids,
        clickup_tariff_list_id=_required("CLICKUP_LIST_TARIFAS"),
        google_service_account_info=service_account_info,
        google_spreadsheet_id=spreadsheet_id,
        google_sheet_title=os.getenv("GOOGLE_SHEET_TITLE", "Valor Bruto").strip()
        or "Valor Bruto",
        history_spreadsheet_id=_required("HISTORY_SPREADSHEET_ID"),
        history_sheet_title=_required("HISTORY_SHEET_TITLE"),
        gross_value_fca_start_month=_required_month(
            "GROSS_VALUE_FCA_START_MONTH"
        ),
        drive_source_folder_id=os.getenv("DRIVE_SOURCE_FOLDER_ID", "").strip(),
        powerrev_base_url=os.getenv("POWERREV_BASE_URL", "").strip(),
        powerrev_auth_url=os.getenv("POWERREV_AUTH_URL", "").strip(),
        powerrev_account_id=os.getenv("POWERREV_ACCOUNT_ID", "").strip(),
        powerrev_api_key=os.getenv("POWERREV_API_KEY", "").strip(),
        powerrev_timeout_s=max(10, int(os.getenv("POWERREV_TIMEOUT", "30"))),
        powerrev_detail_workers=max(
            1,
            min(4, int(os.getenv("POWERREV_DETAIL_WORKERS", "2"))),
        ),
        powerrev_request_delay_s=max(
            0.0,
            float(os.getenv("POWERREV_REQUEST_DELAY", "1.0")),
        ),
        powerrev_list_batch_size=max(
            1,
            min(50, int(os.getenv("POWERREV_LIST_BATCH_SIZE", "20"))),
        ),
        powerrev_list_cache_ttl_s=max(
            60,
            int(os.getenv("POWERREV_LIST_CACHE_TTL_S", "1800")),
        ),
        powerrev_closed_month_cache_ttl_s=max(
            300,
            int(os.getenv("POWERREV_CLOSED_MONTH_CACHE_TTL_S", "86400")),
        ),
        powerrev_forbidden_retry_s=max(
            5,
            int(os.getenv("POWERREV_FORBIDDEN_RETRY_S", "15")),
        ),
        timezone=os.getenv("TIMEZONE", "America/Sao_Paulo").strip()
        or "America/Sao_Paulo",
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        data_dir=Path(os.getenv("DATA_DIR", str(PROJECT_ROOT / ".runtime"))).expanduser(),
        delta_sync_interval_s=max(60, int(os.getenv("DELTA_SYNC_INTERVAL_S", "600"))),
        full_sync_daily_time=os.getenv("FULL_SYNC_DAILY_TIME", "00:10").strip()
        or "00:10",
        full_sync_retry_base_s=max(5, int(os.getenv("FULL_SYNC_RETRY_BASE_S", "60"))),
        full_sync_retry_max_s=max(30, int(os.getenv("FULL_SYNC_RETRY_MAX_S", "900"))),
    )
