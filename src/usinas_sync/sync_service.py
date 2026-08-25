from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date
from typing import Callable

from .clickup_client import ClickUpClient
from .config import Settings
from .energy_sources import EnergyRequest, EnergyValueResolver
from .runtime_safety import SyncState
from .sheets_manager import GoogleSheetsManager, HistoricalDataset
from .tariff_rules import (
    apply_tariff_rules,
    apply_tariff_rules_to_dsad,
    build_tariff_rules,
)
from .transformers import (
    UsinaRow,
    build_usina_rows,
    current_reference_month,
    next_reference_month,
    normalize_key,
)
from .value_parsers import normalize_uc
from .value_divided import (
    ValueDividedBuildResult,
    build_task_profiles,
    build_value_divided_rows,
    merge_task_profiles,
    profiles_to_state,
)


logger = logging.getLogger("usinas_sync")


def _fetch_usina_tasks(
    clickup: ClickUpClient,
    settings: Settings,
    *,
    date_updated_gt: int | None = None,
) -> list[dict]:
    tasks: list[dict] = []
    seen_task_ids: set[str] = set()
    list_ids = tuple(
        dict.fromkeys(
            (settings.clickup_list_id, *settings.clickup_additional_list_ids)
        )
    )
    for list_id in list_ids:
        list_tasks = clickup.fetch_tasks(
            include_closed=True,
            date_updated_gt=date_updated_gt,
            list_id=list_id,
        )
        logger.info(
            "ClickUp: lista %s retornou %d tasks%s.",
            list_id,
            len(list_tasks),
            " alteradas" if date_updated_gt is not None else "",
        )
        for task in list_tasks:
            task_id = str(task.get("id") or "").strip()
            if task_id and task_id in seen_task_ids:
                continue
            if task_id:
                seen_task_ids.add(task_id)
            tasks.append(task)
    return tasks


def _row_key(row: UsinaRow) -> tuple[str, object]:
    return normalize_uc(row.uc), row.mes_referencia


def _history_state_key(uc: str, month) -> str:
    return f"{normalize_uc(uc)}|{month.strftime('%Y%m')}"


def _task_updated_after(task: dict, watermark_ms: int) -> bool:
    try:
        return int(task.get("date_updated") or 0) > watermark_ms
    except (TypeError, ValueError):
        return False


def _months_before(month: date, count: int) -> date:
    index = month.year * 12 + month.month - 1 - count
    return date(index // 12, index % 12 + 1, 1)


def _merge_historical_and_contract_rows(
    historical: HistoricalDataset,
    contract_rows: list[UsinaRow],
) -> tuple[list[UsinaRow], int]:
    merged = {_row_key(row): row for row in historical.rows}
    duplicate_contract_keys = 0
    for row in contract_rows:
        key = _row_key(row)
        if key in merged:
            duplicate_contract_keys += 1
            continue
        merged[key] = row

    rows = list(merged.values())
    rows.sort(
        key=lambda row: (
            normalize_key(row.nome_usina),
            normalize_uc(row.uc),
            row.mes_referencia,
            row.task_id,
        )
    )
    return rows, duplicate_contract_keys


@dataclass(frozen=True)
class SyncSummary:
    tasks_received: int
    rows_eligible: int
    tasks_without_uc: int
    tasks_without_contract_start: int
    tasks_with_invalid_contract_period: int
    tasks_outside_contract_window: int
    rows_written: int
    task_uc_by_id: dict[str, str]
    historical_row_keys: list[str]
    value_divided_rows: int
    value_divided_task_profiles: list[dict[str, object]]


@dataclass(frozen=True)
class DeltaSummary:
    clickup_tasks_changed: int
    clickup_rows_updated: int
    clickup_rows_removed: int
    clickup_new_tasks_deferred: int
    tariff_tasks_changed: int
    next_watermark_ms: int
    task_uc_updates: dict[str, str]
    value_divided_rows_changed: int
    value_divided_task_profiles: list[dict[str, object]]


def _log_value_divided_build(result: ValueDividedBuildResult) -> None:
    logger.info(
        "Valor Dividido: fontes=%d, associadas=%d, sem_card_unico=%d, "
        "sem_recebedores=%d, linhas_geradas=%d, percentuais_vazios=%d, "
        "percentuais_invalidos=%d.",
        result.source_rows,
        result.matched_source_rows,
        result.unmatched_source_rows,
        result.source_rows_without_receivers,
        len(result.rows),
        result.receivers_without_percentage,
        result.receivers_with_invalid_percentage,
    )


def run_full_sync(
    settings: Settings,
    *,
    dry_run: bool = False,
    heartbeat: Callable[[], None] | None = None,
) -> SyncSummary:
    started_at = time.time()
    logger.info("=== FULL SYNC inicio ===")

    def pulse() -> None:
        if heartbeat is not None:
            heartbeat()

    clickup = ClickUpClient(settings)
    sheets: GoogleSheetsManager | None = None
    try:
        tasks = _fetch_usina_tasks(clickup, settings)
        tariff_tasks = clickup.fetch_tasks(
            include_closed=True,
            list_id=settings.clickup_tariff_list_id,
        )
        tariff_rules = build_tariff_rules(
            tariff_tasks,
            timezone_name=settings.timezone,
        )
        pulse()

        sheets = GoogleSheetsManager(settings)
        sheets.validate_value_divided_layout()
        historical = sheets.read_historical_dataset(tasks)
        pulse()

        reference_month = current_reference_month(settings.timezone)
        upper_month = next_reference_month(reference_month)
        result = build_usina_rows(
            tasks,
            upper_month=upper_month,
            timezone_name=settings.timezone,
        )
        rows, duplicate_contract_keys = _merge_historical_and_contract_rows(
            historical,
            result.rows,
        )
        historical_energy_keys = {
            _row_key(row)
            for row in historical.rows
        }
        rows = EnergyValueResolver(settings).enrich_rows(
            rows,
            start_month=settings.gross_value_fca_start_month,
            skip_keys=historical_energy_keys,
        )
        rows = apply_tariff_rules(rows, tariff_rules)
        historical_exception_rows = apply_tariff_rules_to_dsad(
            historical.exception_rows,
            tariff_rules,
        )
        value_divided_profiles = build_task_profiles(
            tasks,
            timezone_name=settings.timezone,
        )

        if rows:
            first_month = min(row.mes_referencia for row in rows)
            last_month = max(row.mes_referencia for row in rows)
            logger.info(
                "ClickUp: %d cards recebidos; %d linhas finais para %s a %s.",
                result.tasks_received,
                len(rows),
                first_month.strftime("%m/%Y"),
                last_month.strftime("%m/%Y"),
            )
        else:
            logger.info(
                "ClickUp: %d cards recebidos; nenhuma linha final gerada.",
                result.tasks_received,
            )
        logger.info(
            "Uniao de linhas: historicas=%d, vigencia_bruta=%d, total=%d, "
            "chaves_de_vigencia_duplicadas_ou_ja_historicas=%d.",
            len(historical.rows),
            len(result.rows),
            len(rows),
            duplicate_contract_keys,
        )
        logger.info(
            "Vigencia: sem_inicio=%d, periodo_invalido=%d, fora_da_janela=%d, "
            "limite_superior=%s.",
            result.tasks_without_contract_start,
            result.tasks_with_invalid_contract_period,
            result.tasks_outside_contract_window,
            upper_month.strftime("%m/%Y"),
        )

        if dry_run:
            for row in rows[:10]:
                logger.info(
                    "DRY RUN: UC=%s | UC Aneel=%s | Usina=%s | Mes=%s | "
                    "Distribuidora=%s",
                    row.uc,
                    row.uc_aneel,
                    row.nome_usina,
                    row.mes_referencia.strftime("%m/%Y"),
                    row.distribuidora,
                )
            rows_written = 0
            value_divided_rows = 0
        else:
            rows_written = sheets.replace_valor_bruto(
                rows,
                historical_values_by_key=historical.values_by_key,
                historical_exception_rows=historical_exception_rows,
            )
            pulse()
            value_divided_result = build_value_divided_rows(
                sheets.read_value_divided_source_rows(),
                value_divided_profiles,
            )
            _log_value_divided_build(value_divided_result)
            value_divided_rows = sheets.replace_value_divided(
                value_divided_result.rows
            )
            pulse()

        summary = SyncSummary(
            tasks_received=result.tasks_received,
            rows_eligible=len(rows),
            tasks_without_uc=result.tasks_without_uc,
            tasks_without_contract_start=result.tasks_without_contract_start,
            tasks_with_invalid_contract_period=(
                result.tasks_with_invalid_contract_period
            ),
            tasks_outside_contract_window=result.tasks_outside_contract_window,
            rows_written=rows_written,
            task_uc_by_id={
                row.task_id: row.uc
                for row in rows
                if row.task_id
            },
            historical_row_keys=sorted(
                _history_state_key(row.uc, row.mes_referencia)
                for row in historical.rows
            ),
            value_divided_rows=value_divided_rows,
            value_divided_task_profiles=profiles_to_state(
                value_divided_profiles
            ),
        )
        logger.info(
            "=== FULL SYNC concluido em %.1fs - Valor Bruto=%d linhas; "
            "D/S/A/D=%d linhas; Valor Dividido=%d linhas ===",
            time.time() - started_at,
            rows_written,
            len(historical_exception_rows),
            value_divided_rows,
        )
        return summary
    finally:
        clickup.close()
        if sheets is not None:
            sheets.close()


def delta_sync(settings: Settings, state: SyncState) -> DeltaSummary:
    started_at = time.time()
    delta_started_ms = int(started_at * 1000)
    logger.info("=== DELTA SYNC inicio ===")

    clickup = ClickUpClient(settings)
    sheets = GoogleSheetsManager(settings)
    try:
        updated_tasks = _fetch_usina_tasks(
            clickup,
            settings,
            date_updated_gt=state.last_clickup_watermark_ms,
        )
        tariff_tasks = clickup.fetch_tasks(
            include_closed=True,
            list_id=settings.clickup_tariff_list_id,
        )
        tariff_tasks_changed = sum(
            _task_updated_after(task, state.last_clickup_watermark_ms)
            for task in tariff_tasks
        )
        if tariff_tasks_changed:
            logger.info(
                "Delta ClickUp: %d tarifas alteradas; FULL SYNC necessario para "
                "recalcular Valor Bruto, D/S/A/D e Valor Dividido.",
                tariff_tasks_changed,
            )
            return DeltaSummary(
                clickup_tasks_changed=len(updated_tasks),
                clickup_rows_updated=0,
                clickup_rows_removed=0,
                clickup_new_tasks_deferred=0,
                tariff_tasks_changed=tariff_tasks_changed,
                next_watermark_ms=delta_started_ms,
                task_uc_updates={},
                value_divided_rows_changed=0,
                value_divided_task_profiles=list(
                    state.value_divided_task_profiles
                ),
            )
        tariff_rules = build_tariff_rules(
            tariff_tasks,
            timezone_name=settings.timezone,
        )
        sheets.validate_value_divided_layout()
        reference_month = current_reference_month(settings.timezone)
        upper_month = next_reference_month(reference_month)
        existing_rows = sheets.read_valor_bruto_rows()
        existing_by_key = {
            (normalize_uc(row.uc), row.mes_referencia): row
            for row in existing_rows
            if row.mes_referencia is not None
        }
        existing_by_uc: dict[str, list] = {}
        for row in existing_rows:
            existing_by_uc.setdefault(normalize_uc(row.uc), []).append(row)

        known_task_ids = set(state.known_task_ids)
        known_updates = [
            task
            for task in updated_tasks
            if str(task.get("id") or "").strip() in known_task_ids
        ]
        new_tasks = [
            task
            for task in updated_tasks
            if str(task.get("id") or "").strip() not in known_task_ids
        ]
        changed_result = build_usina_rows(
            known_updates,
            upper_month=upper_month,
            timezone_name=settings.timezone,
        )
        changed_rows_by_task: dict[str, list] = {}
        changed_rows = apply_tariff_rules(changed_result.rows, tariff_rules)
        for row in changed_rows:
            changed_rows_by_task.setdefault(row.task_id, []).append(row)

        clickup_updates = {}
        clickup_rows_to_remove: set[int] = set()
        historical_row_keys = set(state.historical_row_keys)
        task_uc_updates: dict[str, str] = {}
        unresolved = 0
        ineligible = 0
        for task in known_updates:
            task_id = str(task.get("id") or "").strip()
            generated_rows = changed_rows_by_task.get(task_id, [])
            if not generated_rows:
                ineligible += 1
                old_uc = normalize_uc(state.task_uc_by_id.get(task_id, ""))
                if old_uc:
                    clickup_rows_to_remove.update(
                        row.sheet_row
                        for row in existing_by_uc.get(old_uc, [])
                        if row.mes_referencia is not None
                        and _history_state_key(row.uc, row.mes_referencia)
                        not in historical_row_keys
                    )
                continue
            old_uc = state.task_uc_by_id.get(task_id, generated_rows[0].uc)
            task_complete = True
            for row in generated_rows:
                existing = existing_by_key.get(
                    (normalize_uc(old_uc), row.mes_referencia)
                )
                if existing is None:
                    unresolved += 1
                    task_complete = False
                    continue
                clickup_updates[existing.sheet_row] = row
            if task_complete:
                task_uc_updates[task_id] = generated_rows[0].uc

        energy_start_month = max(
            settings.gross_value_fca_start_month,
            _months_before(reference_month, 4),
        )
        energy_targets: dict[int, EnergyRequest] = {}
        for existing in existing_rows:
            if (
                existing.sheet_row in clickup_rows_to_remove
                and existing.sheet_row not in clickup_updates
            ):
                continue
            changed = clickup_updates.get(existing.sheet_row)
            uc = changed.uc if changed is not None else existing.uc
            month = (
                changed.mes_referencia
                if changed is not None
                else existing.mes_referencia
            )
            distributor = (
                changed.distribuidora
                if changed is not None
                else existing.distribuidora
            )
            if month is None or not energy_start_month <= month <= reference_month:
                continue
            if _history_state_key(uc, month) in historical_row_keys:
                continue
            energy_targets[existing.sheet_row] = EnergyRequest(
                uc,
                month,
                distributor,
                uc_aneel=changed.uc_aneel if changed is not None else existing.uc_aneel,
            )
        external_values = EnergyValueResolver(settings).resolve_values(
            energy_targets.values()
        )

        if state.value_divided_task_profiles:
            value_divided_profiles = merge_task_profiles(
                state.value_divided_task_profiles,
                updated_tasks,
                timezone_name=settings.timezone,
            )
        else:
            logger.warning(
                "Valor Dividido: perfis ausentes no estado anterior; "
                "cadastro completo do ClickUp sera carregado uma vez."
            )
            all_profile_tasks = _fetch_usina_tasks(clickup, settings)
            value_divided_profiles = build_task_profiles(
                all_profile_tasks,
                timezone_name=settings.timezone,
            )

        sheets.update_valor_bruto_rows(clickup_updates)
        conflicting_rows = clickup_rows_to_remove.intersection(clickup_updates)
        if conflicting_rows:
            logger.warning(
                "Delta ClickUp: %d linhas elegiveis tambem foram marcadas para "
                "remocao; remocao cancelada nessas linhas.",
                len(conflicting_rows),
            )
            clickup_rows_to_remove.difference_update(conflicting_rows)
        rows_cleared = sheets.clear_valor_bruto_rows(clickup_rows_to_remove)
        external_rows_updated = sheets.update_external_values(
            {
                sheet_row: (
                    request.uc,
                    request.month,
                    external_values.energy.get(request.key, ""),
                    external_values.distributor_cost.get(request.key, ""),
                )
                for sheet_row, request in energy_targets.items()
            }
        )
        value_divided_result = build_value_divided_rows(
            sheets.read_value_divided_source_rows(),
            value_divided_profiles,
        )
        _log_value_divided_build(value_divided_result)
        value_divided_rows_changed = sheets.reconcile_value_divided(
            value_divided_result.rows
        )

        logger.info(
            "Delta ClickUp: tasks alteradas=%d, conhecidas=%d, novas=%d, "
            "linhas A:T atualizadas=%d, linhas esvaziadas=%d, "
            "linhas de fontes externas atualizadas=%d, sem linha=%d, "
            "inelegiveis=%d, linhas Valor Dividido alteradas=%d.",
            len(updated_tasks),
            len(known_updates),
            len(new_tasks),
            len(clickup_updates),
            rows_cleared,
            external_rows_updated,
            unresolved,
            ineligible,
            value_divided_rows_changed,
        )
        logger.info(
            "=== DELTA SYNC concluido em %.1fs ===",
            time.time() - started_at,
        )
        return DeltaSummary(
            clickup_tasks_changed=len(updated_tasks),
            clickup_rows_updated=len(clickup_updates),
            clickup_rows_removed=rows_cleared,
            clickup_new_tasks_deferred=len(new_tasks),
            tariff_tasks_changed=0,
            next_watermark_ms=delta_started_ms,
            task_uc_updates=task_uc_updates,
            value_divided_rows_changed=value_divided_rows_changed,
            value_divided_task_profiles=profiles_to_state(
                value_divided_profiles
            ),
        )
    finally:
        clickup.close()
        sheets.close()


full_sync = run_full_sync
