from __future__ import annotations

import io
import json
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable

import requests
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials
from openpyxl import load_workbook

from .config import Settings
from .transformers import UsinaRow, current_reference_month, normalize_key
from .value_parsers import normalize_uc, parse_month


logger = logging.getLogger(__name__)
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
OUTPUT_NAME_PATTERN = re.compile(r"^output\s+(\d{2})_(\d{4})\.xlsx$", re.I)


@dataclass(frozen=True)
class EnergyRequest:
    uc: str
    month: date
    distributor: str
    uc_aneel: str = ""

    @property
    def key(self) -> tuple[str, date]:
        return normalize_uc(self.uc), self.month


@dataclass(frozen=True)
class ResolvedExternalValues:
    energy: dict[tuple[str, date], float]
    distributor_cost: dict[tuple[str, date], float]


@dataclass(frozen=True)
class PowerRevInvoiceValues:
    energy: dict[tuple[str, date], float]
    total: dict[tuple[str, date], float]


def _source_uc(value: object) -> str:
    normalized = normalize_uc(value)
    if normalized.isdigit():
        return normalized.lstrip("0") or "0"
    return normalized


def _unique_source_ucs(*values: str) -> tuple[str, ...]:
    source_ucs: list[str] = []
    seen: set[str] = set()
    for value in values:
        source_uc = _source_uc(value)
        if not source_uc or source_uc in seen:
            continue
        source_ucs.append(source_uc)
        seen.add(source_uc)
    return tuple(source_ucs)


def _request_source_ucs(request: EnergyRequest) -> tuple[str, ...]:
    if normalize_key(request.distributor) == "copel":
        return _unique_source_ucs(request.uc_aneel, request.uc)
    return _unique_source_ucs(request.uc, request.uc_aneel)


def _powerrev_source_ucs(request: EnergyRequest) -> tuple[str, ...]:
    return _unique_source_ucs(request.uc, request.uc_aneel)


def _number(value: object) -> float | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("R$", "").replace(" ", "")
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def _json_load(path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
        return payload if isinstance(payload, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _json_save(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
    temporary.replace(path)


class CopelOutputSource:
    def __init__(self, settings: Settings) -> None:
        if settings.google_service_account_info is None:
            raise RuntimeError("Credenciais Google ausentes para consultar o output COPEL.")
        if not settings.drive_source_folder_id:
            raise RuntimeError("DRIVE_SOURCE_FOLDER_ID nao configurado.")
        credentials = Credentials.from_service_account_info(
            settings.google_service_account_info,
            scopes=[DRIVE_SCOPE],
        )
        self._session = AuthorizedSession(credentials)
        self._folder_id = settings.drive_source_folder_id
        self._cache_path = settings.data_dir / "copel_output_energy_cache.json"

    def close(self) -> None:
        self._session.close()

    def fetch(
        self,
        requests_by_source_key: dict[tuple[str, date], set[tuple[str, date]]],
    ) -> dict[tuple[str, date], float]:
        if not requests_by_source_key:
            return {}
        file_info = self._latest_output()
        fingerprint = f"{file_info['id']}|{file_info.get('modifiedTime', '')}"
        requested_tokens = {
            f"{uc}|{month:%Y%m}" for uc, month in requests_by_source_key
        }
        cache = _json_load(self._cache_path)
        cached_tokens = set(cache.get("requested", []))
        if cache.get("fingerprint") == fingerprint and requested_tokens <= cached_tokens:
            cached_values = cache.get("values", {})
            resolved = self._expand_values(cached_values, requests_by_source_key)
            logger.info(
                "Energia COPEL: output %s reutilizado do cache; chaves=%d, encontradas=%d.",
                file_info["name"],
                len(requests_by_source_key),
                len(resolved),
            )
            return resolved

        response = self._session.get(
            f"{DRIVE_API}/files/{file_info['id']}",
            params={"alt": "media", "supportsAllDrives": "true"},
            timeout=120,
        )
        response.raise_for_status()
        workbook = load_workbook(
            io.BytesIO(response.content),
            read_only=True,
            data_only=True,
        )
        sums: dict[tuple[str, date], list[float | int]] = {}
        try:
            worksheet = workbook.active
            for row in worksheet.iter_rows(min_row=2, min_col=1, max_col=25, values_only=True):
                month = parse_month(row[9] if len(row) > 9 else None)
                source_key = (_source_uc(row[3] if len(row) > 3 else None), month)
                if month is None or source_key not in requests_by_source_key:
                    continue
                value = _number(row[24] if len(row) > 24 else None)
                if value is None:
                    value = 0.0
                aggregate = sums.setdefault(source_key, [0.0, 0.0, 0])
                aggregate[0] = float(aggregate[0]) + value
                aggregate[1] = value
                aggregate[2] = int(aggregate[2]) + 1
        finally:
            workbook.close()

        compact_values = {
            f"{uc}|{month:%Y%m}": abs(float(total) - float(last))
            for (uc, month), (total, last, count) in sums.items()
            if int(count) > 0
        }
        _json_save(
            self._cache_path,
            {
                "fingerprint": fingerprint,
                "file": file_info["name"],
                "requested": sorted(requested_tokens),
                "values": compact_values,
            },
        )
        resolved = self._expand_values(compact_values, requests_by_source_key)
        logger.info(
            "Energia COPEL: output %s processado; chaves=%d, encontradas=%d.",
            file_info["name"],
            len(requests_by_source_key),
            len(resolved),
        )
        return resolved

    @staticmethod
    def _expand_values(
        values: dict[str, object],
        requests_by_source_key: dict[tuple[str, date], set[tuple[str, date]]],
    ) -> dict[tuple[str, date], float]:
        resolved: dict[tuple[str, date], float] = {}
        for (source_uc, month), destination_keys in requests_by_source_key.items():
            value = _number(values.get(f"{source_uc}|{month:%Y%m}"))
            if value is None:
                continue
            for destination_key in destination_keys:
                resolved[destination_key] = abs(value)
        return resolved

    def _latest_output(self) -> dict:
        response = self._session.get(
            f"{DRIVE_API}/files",
            params={
                "q": f"'{self._folder_id}' in parents and trashed = false",
                "fields": "files(id,name,mimeType,modifiedTime,size)",
                "orderBy": "modifiedTime desc",
                "pageSize": 100,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
            timeout=30,
        )
        response.raise_for_status()
        candidates = [
            item
            for item in response.json().get("files", [])
            if OUTPUT_NAME_PATTERN.match(str(item.get("name") or ""))
        ]
        if not candidates:
            raise RuntimeError("Nenhum arquivo 'output MM_AAAA.xlsx' encontrado no Drive.")
        return max(candidates, key=lambda item: str(item.get("modifiedTime") or ""))


class PowerRevInvoiceSource:
    def __init__(self, settings: Settings) -> None:
        missing = [
            name
            for name, value in (
                ("POWERREV_BASE_URL", settings.powerrev_base_url),
                ("POWERREV_ACCOUNT_ID", settings.powerrev_account_id),
                ("POWERREV_API_KEY", settings.powerrev_api_key),
            )
            if not value
        ]
        if missing:
            raise RuntimeError(
                "Configuracao PowerRev ausente: " + ", ".join(missing)
            )
        self._base_url = settings.powerrev_base_url.rstrip("/")
        self._auth_url = (settings.powerrev_auth_url or self._base_url).rstrip("/")
        self._account_id = settings.powerrev_account_id
        self._api_key = settings.powerrev_api_key
        self._timeout = settings.powerrev_timeout_s
        self._max_workers = settings.powerrev_detail_workers
        self._request_delay_s = settings.powerrev_request_delay_s
        self._list_batch_size = settings.powerrev_list_batch_size
        self._list_cache_ttl_s = settings.powerrev_list_cache_ttl_s
        self._closed_month_cache_ttl_s = (
            settings.powerrev_closed_month_cache_ttl_s
        )
        self._forbidden_retry_s = settings.powerrev_forbidden_retry_s
        self._current_month = current_reference_month(settings.timezone)
        self._cache_path = settings.data_dir / "powerrev_injected_energy_cache.json"
        self._list_cache_path = settings.data_dir / "powerrev_invoice_list_cache.json"
        self._token: str | None = None
        self._token_lock = threading.Lock()
        self._rate_limit_lock = threading.Lock()
        self._blocked_until = 0.0
        self._request_gate_lock = threading.Lock()
        self._next_request_at = 0.0
        self._local = threading.local()
        self._sessions_lock = threading.Lock()
        self._sessions: list[requests.Session] = []
        self._auth_session = requests.Session()

    def close(self) -> None:
        with self._sessions_lock:
            sessions = list(self._sessions)
            self._sessions.clear()
        for session in sessions:
            session.close()
        self._auth_session.close()

    def fetch(
        self,
        requests_by_source_key: dict[tuple[str, date], set[tuple[str, date]]],
        *,
        energy_source_keys: set[tuple[str, date]] | None = None,
    ) -> PowerRevInvoiceValues:
        if not requests_by_source_key:
            return PowerRevInvoiceValues(energy={}, total={})
        requested_energy_keys = (
            set(requests_by_source_key)
            if energy_source_keys is None
            else energy_source_keys
        )
        requested_ucs_by_month: dict[date, set[str]] = {}
        for source_uc, month in requests_by_source_key:
            requested_ucs_by_month.setdefault(month, set()).add(source_uc)

        selected: dict[tuple[str, date], dict] = {}
        listed = 0
        duplicates = 0
        cancelled_ignored = 0
        list_requests = 0
        list_cache_hits = 0
        stale_list_cache_hits = 0
        list_cache = _json_load(self._list_cache_path)
        list_entries = list_cache.get("entries", {})
        if not isinstance(list_entries, dict):
            list_entries = {}
        for month, requested_ucs in sorted(requested_ucs_by_month.items()):
            ucs_to_refresh: list[str] = []
            ttl_s = (
                self._closed_month_cache_ttl_s
                if month < self._current_month
                else self._list_cache_ttl_s
            )
            now = time.time()
            for source_uc in sorted(requested_ucs):
                cache_key = self._list_cache_key(source_uc, month)
                entry = list_entries.get(cache_key)
                if self._list_cache_entry_is_fresh(entry, now=now, ttl_s=ttl_s):
                    list_cache_hits += 1
                    cached_invoice = entry.get("invoice")
                    if isinstance(cached_invoice, dict):
                        selected[(source_uc, month)] = cached_invoice
                    continue
                ucs_to_refresh.append(source_uc)

            for offset in range(0, len(ucs_to_refresh), self._list_batch_size):
                batch = ucs_to_refresh[offset : offset + self._list_batch_size]
                batch_set = set(batch)
                params: list[tuple[str, str]] = [
                    ("nuAnoMes", month.strftime("%Y%m")),
                    *(("nuInstalacao", source_uc) for source_uc in batch),
                ]
                try:
                    payload = self._request_json(
                        "GET",
                        "/invoice",
                        params=params,
                    )
                except (requests.RequestException, RuntimeError):
                    if not self._restore_stale_list_batch(
                        selected,
                        list_entries,
                        month=month,
                        source_ucs=batch,
                    ):
                        raise
                    stale_list_cache_hits += len(batch)
                    logger.warning(
                        "PowerRev: listagem %s indisponivel; %d UCs "
                        "recuperadas do cache persistente anterior.",
                        month.strftime("%m/%Y"),
                        len(batch),
                    )
                    continue

                list_requests += 1
                invoices = self._items(payload)
                listed += len(invoices)
                batch_selected: dict[str, dict] = {}
                for invoice in invoices:
                    source_uc = _source_uc(invoice.get("nuInstalacao"))
                    if source_uc not in batch_set:
                        continue
                    if self._is_cancelled_invoice(invoice):
                        cancelled_ignored += 1
                        continue
                    previous = batch_selected.get(source_uc)
                    if previous is not None:
                        duplicates += 1
                    if (
                        previous is None
                        or self._invoice_rank(invoice)
                        > self._invoice_rank(previous)
                    ):
                        batch_selected[source_uc] = invoice

                fetched_at = time.time()
                for source_uc in batch:
                    invoice = batch_selected.get(source_uc)
                    list_entries[self._list_cache_key(source_uc, month)] = {
                        "fetched_at": fetched_at,
                        "invoice": invoice,
                    }
                    if invoice is not None:
                        selected[(source_uc, month)] = invoice
                # Cada lote bem-sucedido e persistido imediatamente. Se outro
                # lote falhar, a repeticao do full nao refaz o trabalho concluido.
                _json_save(self._list_cache_path, {"entries": list_entries})

        cache = _json_load(self._cache_path)
        entries = cache.get("entries", {})
        if not isinstance(entries, dict):
            entries = {}
        source_values: dict[tuple[str, date], float] = {}
        source_totals: dict[tuple[str, date], float] = {}
        to_download: dict[tuple[str, date], dict] = {}
        cache_hits = 0
        for key, invoice in selected.items():
            total = _number(invoice.get("vlTotal"))
            if total is not None:
                source_totals[key] = total
            needs_energy = key in requested_energy_keys
            needs_total = total is None
            if not needs_energy and not needs_total:
                continue
            invoice_id = str(invoice.get("idFaturaConsumo") or invoice.get("id") or "").strip()
            if not invoice_id:
                continue
            version = str(invoice.get("dtAtualizacao") or invoice.get("dtEmissao") or "")
            cached = entries.get(invoice_id)
            if isinstance(cached, dict) and cached.get("version") == version:
                energy_cached = not needs_energy or "found" in cached
                total_cached = not needs_total or "total_found" in cached
                if needs_energy:
                    cached_value = _number(cached.get("energy"))
                    if cached.get("found") and cached_value is not None:
                        source_values[key] = cached_value
                if needs_total:
                    cached_total = _number(cached.get("total"))
                    if cached.get("total_found") and cached_total is not None:
                        source_totals[key] = cached_total
                if energy_cached and total_cached:
                    cache_hits += 1
                    continue
            to_download[key] = {
                "id": invoice_id,
                "version": version,
                "needs_energy": needs_energy,
            }

        if to_download:
            first_detail_error: Exception | None = None
            with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
                futures = {
                    executor.submit(self._fetch_detail_values, item["id"]): (key, item)
                    for key, item in to_download.items()
                }
                for future in as_completed(futures):
                    key, item = futures[future]
                    try:
                        (
                            energy_found,
                            energy_value,
                            total_found,
                            total_value,
                        ) = future.result()
                    except Exception as exc:  # noqa: BLE001
                        if first_detail_error is None:
                            first_detail_error = exc
                        continue
                    entries[item["id"]] = {
                        "version": item["version"],
                        "found": energy_found,
                        "energy": energy_value if energy_found else None,
                        "total_found": total_found,
                        "total": total_value if total_found else None,
                    }
                    if item["needs_energy"] and energy_found:
                        source_values[key] = energy_value
                    if total_found:
                        source_totals[key] = total_value
            _json_save(self._cache_path, {"entries": entries})
            if first_detail_error is not None:
                # O cache dos detalhes que terminaram corretamente ja foi
                # salvo, portanto um novo full nao os baixa novamente.
                raise first_detail_error

        resolved: dict[tuple[str, date], float] = {}
        for source_key, value in source_values.items():
            for destination_key in requests_by_source_key.get(source_key, set()):
                resolved[destination_key] = value
        resolved_totals: dict[tuple[str, date], float] = {}
        for source_key, value in source_totals.items():
            for destination_key in requests_by_source_key.get(source_key, set()):
                resolved_totals[destination_key] = value
        logger.info(
            "Energia PowerRev: meses=%d, lotes_http=%d, "
            "chaves_cache_listagem=%d, chaves_cache_obsoleto=%d, "
            "invoices_listadas=%d, selecionadas=%d, "
            "canceladas_ignoradas=%d, duplicatas_descartadas=%d, "
            "detalhes_baixados=%d, cache=%d, energias=%d, custos=%d.",
            len(requested_ucs_by_month),
            list_requests,
            list_cache_hits,
            stale_list_cache_hits,
            listed,
            len(selected),
            cancelled_ignored,
            duplicates,
            len(to_download),
            cache_hits,
            len(resolved),
            len(resolved_totals),
        )
        return PowerRevInvoiceValues(
            energy=resolved,
            total=resolved_totals,
        )

    def _fetch_detail_values(
        self,
        invoice_id: str,
    ) -> tuple[bool, float, bool, float]:
        detail = self._request_json("GET", f"/invoice/{invoice_id}")
        total = _number(detail.get("vlTotal"))
        item_values: list[float] = []
        for item in detail.get("itens") or []:
            if not isinstance(item, dict):
                continue
            label = self._normalized_label(item.get("label") or item.get("descricao"))
            if not label.startswith("energia injetada geracao") or not label.endswith("kwh"):
                continue
            value = _number(item.get("value"))
            if value is not None:
                item_values.append(value)
        if item_values:
            return (
                True,
                abs(sum(item_values)),
                total is not None,
                total if total is not None else 0.0,
            )

        extension = detail.get("adicionalFatura") or {}
        if isinstance(extension, dict):
            for fields in (
                ("vl_energia_injetada_geracao", "vl_energia_injetada_geracao_hp"),
                ("vl_energia_injetada", "vl_energia_injetada_hp"),
            ):
                values = [_number(extension.get(field)) for field in fields]
                present = [value for value in values if value is not None]
                if present:
                    return (
                        True,
                        abs(sum(present)),
                        total is not None,
                        total if total is not None else 0.0,
                    )
        return (
            False,
            0.0,
            total is not None,
            total if total is not None else 0.0,
        )

    @staticmethod
    def _normalized_label(value: object) -> str:
        text = unicodedata.normalize("NFKD", str(value or ""))
        text = "".join(char for char in text if not unicodedata.combining(char))
        return " ".join(text.casefold().split())

    @classmethod
    def _is_cancelled_invoice(cls, invoice: dict) -> bool:
        for field in ("status", "dsStatus", "situacao", "dsSituacao"):
            status = cls._normalized_label(invoice.get(field))
            tokens = re.findall(r"[a-z]+", status)
            if any(
                token.startswith("cancelad")
                or token in {"cancelled", "canceled"}
                for token in tokens
            ):
                return True
        return False

    @staticmethod
    def _items(payload: object) -> list[dict]:
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            for field in ("responseList", "content", "data", "items", "results"):
                value = payload.get(field)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        return []

    @staticmethod
    def _list_cache_key(source_uc: str, month: date) -> str:
        return f"{source_uc}|{month:%Y%m}"

    @staticmethod
    def _list_cache_entry_is_fresh(
        entry: object,
        *,
        now: float,
        ttl_s: int,
    ) -> bool:
        if not isinstance(entry, dict) or "invoice" not in entry:
            return False
        fetched_at = _number(entry.get("fetched_at"))
        if fetched_at is None or fetched_at <= 0:
            return False
        return now - fetched_at <= ttl_s

    @classmethod
    def _restore_stale_list_batch(
        cls,
        selected: dict[tuple[str, date], dict],
        entries: dict,
        *,
        month: date,
        source_ucs: Iterable[str],
    ) -> bool:
        restored: dict[tuple[str, date], dict] = {}
        for source_uc in source_ucs:
            entry = entries.get(cls._list_cache_key(source_uc, month))
            # A presenca de "invoice": null tambem e uma resposta conhecida.
            # Sem uma entrada completa para cada UC, usar o lote parcialmente
            # poderia converter uma falha da API em um falso valor ausente.
            if not isinstance(entry, dict) or "invoice" not in entry:
                return False
            invoice = entry.get("invoice")
            if isinstance(invoice, dict):
                restored[(source_uc, month)] = invoice
        selected.update(restored)
        return True

    @staticmethod
    def _invoice_rank(invoice: dict) -> tuple[float, float, int, str]:
        def parsed(value: object) -> float:
            text = str(value or "").strip().replace("Z", "+00:00")
            try:
                parsed_value = datetime.fromisoformat(text)
                if parsed_value.tzinfo is not None:
                    return parsed_value.timestamp()
                return (
                    parsed_value - datetime(1970, 1, 1)
                ).total_seconds()
            except ValueError:
                return float("-inf")

        invoice_id = str(invoice.get("idFaturaConsumo") or invoice.get("id") or "")
        numeric_id = int(invoice_id) if invoice_id.isdigit() else -1
        return (
            parsed(invoice.get("dtAtualizacao")),
            parsed(invoice.get("dtEmissao")),
            numeric_id,
            invoice_id,
        )

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            self._local.session = session
            with self._sessions_lock:
                self._sessions.append(session)
        return session

    def _wait_for_request_slot(self) -> None:
        """Aplica pausa global inclusive entre threads de detalhes."""
        while True:
            self._wait_for_rate_limit()
            with self._request_gate_lock:
                now = time.monotonic()
                wait_s = self._next_request_at - now
                if wait_s <= 0:
                    self._next_request_at = now + self._request_delay_s
                    return
            time.sleep(min(wait_s, 1.0))

    def _wait_for_rate_limit(self) -> None:
        while True:
            with self._rate_limit_lock:
                wait_s = self._blocked_until - time.monotonic()
            if wait_s <= 0:
                return
            time.sleep(min(wait_s, 1.0))

    def _block_requests(self, wait_s: float) -> None:
        with self._rate_limit_lock:
            self._blocked_until = max(
                self._blocked_until,
                time.monotonic() + wait_s,
            )

    @staticmethod
    def _retry_after_seconds(response: requests.Response, default: float) -> float:
        raw_value = str(response.headers.get("Retry-After") or "").strip()
        try:
            parsed = float(raw_value)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(raw_value)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                parsed = (
                    retry_at - datetime.now(timezone.utc)
                ).total_seconds()
            except (TypeError, ValueError, OverflowError):
                parsed = default
        return min(max(parsed, default, 1.0), 120.0)

    def _get_token(self) -> str:
        with self._token_lock:
            if self._token:
                return self._token
            last_error: Exception | None = None
            for attempt in range(1, 5):
                self._wait_for_request_slot()
                try:
                    response = self._auth_session.post(
                        f"{self._auth_url}/sign",
                        json={
                            "accountId": self._account_id,
                            "apiKey": self._api_key,
                        },
                        headers={"Content-Type": "application/json"},
                        timeout=self._timeout,
                    )
                    if response.status_code == 429 or response.status_code >= 500:
                        response.raise_for_status()
                    response.raise_for_status()
                    payload = response.json()
                    token = payload.get("token") or payload.get("accessToken")
                    if not token:
                        raise RuntimeError("PowerRev nao retornou token.")
                    self._token = str(token)
                    return self._token
                except (requests.RequestException, ValueError, RuntimeError) as exc:
                    last_error = exc
                    response = getattr(exc, "response", None)
                    status_code = getattr(response, "status_code", None)
                    if (
                        isinstance(status_code, int)
                        and 400 <= status_code < 500
                        and status_code != 429
                    ):
                        break
                    if attempt == 4:
                        break
                    wait_s = min(2 ** (attempt - 1), 15)
                    self._block_requests(wait_s)
                    logger.warning(
                        "PowerRev: autenticacao falhou; nova tentativa em %.1fs "
                        "(%d/4).",
                        wait_s,
                        attempt,
                    )
            raise RuntimeError("Falha ao autenticar na PowerRev.") from last_error

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict | list[tuple[str, str]] | None = None,
    ) -> dict | list:
        last_error: Exception | None = None
        for attempt in range(1, 6):
            token = self._get_token()
            self._wait_for_request_slot()
            try:
                response = self._session().request(
                    method,
                    f"{self._base_url}{path}",
                    params=params,
                    headers={
                        "Accept": "application/json",
                        "Authorization": f"Bearer {token}",
                    },
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt == 5:
                    break
                wait_s = min(2 ** (attempt - 1), 30)
                self._block_requests(wait_s)
                logger.warning(
                    "PowerRev: falha de conexao em %s; nova tentativa em %.1fs "
                    "(%d/5).",
                    path,
                    wait_s,
                    attempt,
                )
                continue

            if response.status_code == 401:
                last_error = requests.HTTPError(
                    f"PowerRev HTTP 401 em {path}",
                    response=response,
                )
                with self._token_lock:
                    if self._token == token:
                        self._token = None
                if attempt == 5:
                    response.raise_for_status()
                wait_s = min(attempt * 2, 10)
                self._block_requests(wait_s)
                logger.warning(
                    "PowerRev HTTP 401 em %s; token sera renovado apos %.1fs "
                    "(%d/5).",
                    path,
                    wait_s,
                    attempt,
                )
                continue

            if response.status_code == 403:
                # Na PowerRev, 403 tambem e devolvido por protecao/rate limit.
                # Renovar o token imediatamente piorava a rajada: mantemos o
                # token e aguardamos antes de uma nova tentativa.
                last_error = requests.HTTPError(
                    f"PowerRev HTTP 403 em {path}",
                    response=response,
                )
                if attempt >= 3:
                    response.raise_for_status()
                wait_s = self._retry_after_seconds(
                    response,
                    self._forbidden_retry_s * attempt,
                )
                self._block_requests(wait_s)
                logger.warning(
                    "PowerRev HTTP 403 em %s; token mantido e nova tentativa "
                    "em %.1fs (%d/3).",
                    path,
                    wait_s,
                    attempt,
                )
                continue

            if response.status_code == 429 or response.status_code >= 500:
                last_error = requests.HTTPError(
                    f"PowerRev HTTP {response.status_code} em {path}",
                    response=response,
                )
                if attempt == 5:
                    response.raise_for_status()
                default_wait = min(2 ** (attempt - 1), 30)
                wait_s = self._retry_after_seconds(response, default_wait)
                self._block_requests(wait_s)
                logger.warning(
                    "PowerRev HTTP %s em %s; nova tentativa em %.1fs "
                    "(%d/5).",
                    response.status_code,
                    path,
                    wait_s,
                    attempt,
                )
                continue

            response.raise_for_status()
            try:
                payload = response.json()
            except ValueError as exc:
                raise RuntimeError(
                    f"Resposta PowerRev nao e JSON valido em {path}."
                ) from exc
            if isinstance(payload, (dict, list)):
                return payload
            raise RuntimeError(f"Resposta PowerRev invalida em {path}.")
        raise RuntimeError(f"Falha na PowerRev em {path}.") from last_error


class EnergyValueResolver:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def resolve_values(
        self,
        requests: Iterable[EnergyRequest],
    ) -> ResolvedExternalValues:
        request_list = list(requests)
        copel: dict[tuple[str, date], set[tuple[str, date]]] = {}
        primary_powerrev_energy_keys: set[tuple[str, date]] = set()
        primary_powerrev: dict[tuple[str, date], set[tuple[str, date]]] = {}
        energy_source_keys_by_request: dict[
            EnergyRequest,
            tuple[tuple[str, date], ...],
        ] = {}
        cost_source_keys_by_request: dict[
            EnergyRequest,
            tuple[tuple[str, date], ...],
        ] = {}
        for request in request_list:
            energy_source_keys = tuple(
                (source_uc, request.month)
                for source_uc in _request_source_ucs(request)
            )
            cost_source_keys = tuple(
                (source_uc, request.month)
                for source_uc in _powerrev_source_ucs(request)
            )
            energy_source_keys_by_request[request] = energy_source_keys
            cost_source_keys_by_request[request] = cost_source_keys
            if normalize_key(request.distributor) == "copel":
                for source_key in energy_source_keys:
                    copel.setdefault(source_key, set()).add(source_key)
            elif energy_source_keys:
                source_key = energy_source_keys[0]
                primary_powerrev_energy_keys.add(source_key)
                primary_powerrev.setdefault(source_key, set()).add(source_key)
            if cost_source_keys:
                source_key = cost_source_keys[0]
                primary_powerrev.setdefault(source_key, set()).add(source_key)

        source_energy: dict[tuple[str, date], float] = {}
        source_costs: dict[tuple[str, date], float] = {}
        if copel:
            source = CopelOutputSource(self._settings)
            try:
                source_energy.update(source.fetch(copel))
            finally:
                source.close()
        powerrev_source_keys_requested: set[tuple[str, date]] = set(primary_powerrev)
        powerrev_energy_keys_requested = set(primary_powerrev_energy_keys)
        if primary_powerrev:
            source = PowerRevInvoiceSource(self._settings)
            try:
                powerrev_values = source.fetch(
                    primary_powerrev,
                    energy_source_keys=primary_powerrev_energy_keys,
                )
                source_energy.update(powerrev_values.energy)
                source_costs.update(powerrev_values.total)

                fallback_powerrev: dict[
                    tuple[str, date],
                    set[tuple[str, date]],
                ] = {}
                fallback_energy_keys: set[tuple[str, date]] = set()
                for request in request_list:
                    energy_keys = energy_source_keys_by_request.get(request, ())
                    if (
                        normalize_key(request.distributor) != "copel"
                        and not any(key in source_energy for key in energy_keys)
                    ):
                        for source_key in energy_keys[1:]:
                            fallback_powerrev.setdefault(source_key, set()).add(
                                source_key
                            )
                            fallback_energy_keys.add(source_key)

                    cost_keys = cost_source_keys_by_request.get(request, ())
                    if not any(key in source_costs for key in cost_keys):
                        for source_key in cost_keys[1:]:
                            fallback_powerrev.setdefault(source_key, set()).add(
                                source_key
                            )

                if fallback_powerrev:
                    fallback_values = source.fetch(
                        fallback_powerrev,
                        energy_source_keys=fallback_energy_keys,
                    )
                    source_energy.update(fallback_values.energy)
                    source_costs.update(fallback_values.total)
                    powerrev_source_keys_requested.update(fallback_powerrev)
                    powerrev_energy_keys_requested.update(fallback_energy_keys)
            finally:
                source.close()

        resolved_energy: dict[tuple[str, date], float] = {}
        resolved_costs: dict[tuple[str, date], float] = {}
        for request in request_list:
            for source_key in energy_source_keys_by_request.get(request, ()):
                value = source_energy.get(source_key)
                if value is None:
                    continue
                resolved_energy[request.key] = value
                break
            for source_key in cost_source_keys_by_request.get(request, ()):
                value = source_costs.get(source_key)
                if value is None:
                    continue
                resolved_costs[request.key] = value
                break
        logger.info(
            "Fontes externas: solicitadas=%d, energia_COPEL=%d, "
            "chaves_PowerRev=%d, energia_PowerRev=%d, "
            "energias_encontradas=%d, "
            "custos_PowerRev_encontrados=%d.",
            len(request_list),
            len(copel),
            len(powerrev_source_keys_requested),
            len(powerrev_energy_keys_requested),
            len(resolved_energy),
            len(resolved_costs),
        )
        return ResolvedExternalValues(
            energy=resolved_energy,
            distributor_cost=resolved_costs,
        )

    def resolve(
        self,
        requests: Iterable[EnergyRequest],
    ) -> dict[tuple[str, date], float]:
        return self.resolve_values(requests).energy

    def enrich_rows(
        self,
        rows: list[UsinaRow],
        *,
        start_month: date,
        skip_keys: set[tuple[str, date]] | None = None,
    ) -> list[UsinaRow]:
        skipped = skip_keys or set()
        current_month = current_reference_month(self._settings.timezone)
        eligible = [
            EnergyRequest(
                row.uc,
                row.mes_referencia,
                row.distribuidora,
                uc_aneel=row.uc_aneel,
            )
            for row in rows
            if start_month <= row.mes_referencia <= current_month
            and (normalize_uc(row.uc), row.mes_referencia) not in skipped
        ]
        values = self.resolve_values(eligible)
        enriched: list[UsinaRow] = []
        for row in rows:
            if (
                row.mes_referencia < start_month
                or row.mes_referencia > current_month
                or (normalize_uc(row.uc), row.mes_referencia) in skipped
            ):
                enriched.append(row)
                continue
            clickup_values = dict(row.clickup_values)
            key = (normalize_uc(row.uc), row.mes_referencia)
            clickup_values["G"] = values.energy.get(key, "")
            clickup_values["O"] = values.distributor_cost.get(key, "")
            enriched.append(replace(row, clickup_values=clickup_values))
        return enriched
