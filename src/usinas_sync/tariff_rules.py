from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date
from typing import TypeVar

from .transformers import (
    TARIFF_COLUMN_MAPPINGS,
    TARIFF_PERIOD_CHANGE_MAPPINGS,
    UsinaRow,
    adapt_column_for_dsad,
    extract_clickup_values,
    extract_distributor,
    normalize_key,
)
from .value_parsers import parse_date, parse_month


logger = logging.getLogger(__name__)

_REGULATORY_FRAMEWORK_KEY = "enquadramento_regulatorio"


@dataclass(frozen=True)
class TariffRule:
    task_id: str
    distributor: str
    distributor_key: str
    start_date: date
    start_month: date
    end_month: date | None
    updated_at_ms: int
    values: dict[str, object]


def _updated_at_ms(task: dict) -> int:
    try:
        return int(task.get("date_updated") or 0)
    except (TypeError, ValueError):
        return 0


def build_tariff_rules(
    tasks: list[dict],
    *,
    timezone_name: str,
) -> list[TariffRule]:
    rules: list[TariffRule] = []
    invalid = 0
    for task in tasks:
        distributor = extract_distributor(task)
        start_raw = task.get("start_date")
        end_raw = task.get("due_date")
        start_date = parse_date(start_raw, timezone_name=timezone_name)
        start_month = parse_month(start_raw, timezone_name=timezone_name)
        end_month = parse_month(end_raw, timezone_name=timezone_name)
        if (
            not distributor
            or start_month is None
            or (end_raw not in (None, "") and end_month is None)
            or (end_month is not None and end_month < start_month)
        ):
            invalid += 1
            continue

        rules.append(
            TariffRule(
                task_id=str(task.get("id") or "").strip(),
                distributor=distributor,
                distributor_key=normalize_key(distributor),
                start_date=start_date or start_month,
                start_month=start_month,
                end_month=end_month,
                updated_at_ms=_updated_at_ms(task),
                values=extract_clickup_values(task, TARIFF_COLUMN_MAPPINGS),
            )
        )

    rules_by_distributor: dict[str, list[TariffRule]] = {}
    for rule in rules:
        rules_by_distributor.setdefault(rule.distributor_key, []).append(rule)
    for distributor_rules in rules_by_distributor.values():
        ordered = sorted(
            distributor_rules,
            key=lambda rule: (
                rule.start_month,
                rule.end_month or date.max,
                rule.task_id,
            ),
        )
        for index, current in enumerate(ordered):
            current_end = current.end_month or date.max
            for candidate in ordered[index + 1 :]:
                if candidate.start_month > current_end:
                    break
                logger.warning(
                    "Tarifas: periodos sobrepostos para %s entre as tasks %s e %s; "
                    "sera priorizada a regra com inicio mais recente.",
                    current.distributor,
                    current.task_id,
                    candidate.task_id,
                )

    logger.info(
        "Tarifas ClickUp: tasks=%d, regras_validas=%d, invalidas=%d.",
        len(tasks),
        len(rules),
        invalid,
    )
    return rules


def resolve_tariff_values(
    distributor: object,
    reference_month: date,
    rules: list[TariffRule],
    *,
    comparison_values: dict[str, object] | None = None,
) -> dict[str, object]:
    selected = _select_tariff_rule(distributor, reference_month, rules)
    if selected is None:
        return {}
    comparison_values = comparison_values or {}
    resolved_values = _resolve_rule_values(selected, comparison_values)

    previous = _previous_tariff_rule(selected, rules)
    _apply_period_change_values(
        resolved_values,
        selected,
        previous,
        comparison_values,
    )
    return resolved_values


def _previous_tariff_rule(
    selected: TariffRule,
    rules: list[TariffRule],
) -> TariffRule | None:
    previous_candidates = [
        rule
        for rule in rules
        if rule.distributor_key == selected.distributor_key
        and rule.start_month < selected.start_month
    ]
    return (
        max(
            previous_candidates,
            key=lambda rule: (
                rule.start_month,
                rule.updated_at_ms,
                rule.end_month or date.max,
                rule.task_id,
            ),
        )
        if previous_candidates
        else None
    )


def _apply_period_change_values(
    resolved_values: dict[str, object],
    selected: TariffRule,
    previous: TariffRule | None,
    comparison_values: dict[str, object],
) -> None:
    previous_values = (
        _resolve_rule_values(previous, comparison_values)
        if previous is not None
        else {}
    )
    for mapping in TARIFF_PERIOD_CHANGE_MAPPINGS:
        current_net = _tariff_net_from_values(
            resolved_values,
            comparison_values,
            mapping=mapping,
        )
        previous_net = _tariff_net_from_values(
            previous_values,
            comparison_values,
            mapping=mapping,
        )
        if current_net is None or previous_net is None:
            resolved_values[mapping.target_column] = ""
            continue
        if previous_net == 0:
            resolved_values[mapping.target_column] = ""
            continue

        change = round(current_net / previous_net - 1, 10)
        resolved_values[mapping.target_column] = (
            int(change) if change.is_integer() else change
        )


def _select_tariff_rule(
    distributor: object,
    reference_month: date,
    rules: list[TariffRule],
) -> TariffRule | None:
    distributor_key = normalize_key(distributor)
    month = date(reference_month.year, reference_month.month, 1)
    candidates = [
        rule
        for rule in rules
        if rule.distributor_key == distributor_key
        and rule.start_month <= month
        and (rule.end_month is None or month <= rule.end_month)
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda rule: (
            rule.start_month,
            rule.updated_at_ms,
            rule.end_month or date.max,
            rule.task_id,
        ),
    )


def _resolve_rule_values(
    rule: TariffRule,
    _comparison_values: dict[str, object],
) -> dict[str, object]:
    return dict(rule.values)


def _tariff_net_from_values(
    values: dict[str, object],
    comparison_values: dict[str, object],
    *,
    mapping,
) -> float | None:
    if mapping.left_column == "J":
        regulatory_framework = _normalize_regulatory_framework(
            comparison_values.get(_REGULATORY_FRAMEWORK_KEY)
        )
        b3_tariff = _numeric_value(values.get("H"))
        wire_b = _numeric_value(values.get("I"))
        if (
            regulatory_framework is None
            or b3_tariff is None
        ):
            return None
        if regulatory_framework == "gdi":
            return b3_tariff
        if wire_b is None:
            return None
        return b3_tariff - wire_b

    left_value = _numeric_value(values.get(mapping.left_column))
    right_value = (
        _numeric_value(values.get(mapping.right_column))
        if mapping.right_column
        else 0.0
    )
    if left_value is None or right_value is None:
        return None
    return left_value - right_value


def _normalize_regulatory_framework(value: object) -> str | None:
    compact = normalize_key(value).replace(" ", "")
    if compact in {"gdi", "gd1"}:
        return "gdi"
    if compact in {"gdii", "gd2"}:
        return "gdii"
    return None


def _fixed_adjustment_factor(
    distributor: object,
    contract_start: date | None,
    reference_month: date,
    rules: list[TariffRule],
    comparison_values: dict[str, object],
) -> float | None:
    if contract_start is None:
        return None
    initial_rule = _select_tariff_rule(distributor, contract_start, rules)
    current_rule = _select_tariff_rule(distributor, reference_month, rules)
    if initial_rule is None or current_rule is None:
        return None
    if current_rule.start_month <= initial_rule.start_month:
        return 1.0

    distributor_rules = [
        rule
        for rule in rules
        if rule.distributor_key == current_rule.distributor_key
        and initial_rule.start_month < rule.start_month <= current_rule.start_month
    ]
    change_months = sorted({rule.start_month for rule in distributor_rules})
    active_rules: list[TariffRule] = []
    seen_task_ids: set[str] = set()
    for change_month in change_months:
        active_rule = _select_tariff_rule(distributor, change_month, rules)
        if (
            active_rule is None
            or active_rule.task_id == initial_rule.task_id
            or active_rule.task_id in seen_task_ids
        ):
            continue
        seen_task_ids.add(active_rule.task_id)
        active_rules.append(active_rule)

    if current_rule.task_id not in seen_task_ids:
        active_rules.append(current_rule)

    factor = 1.0
    percentage_mapping = (
        TARIFF_PERIOD_CHANGE_MAPPINGS[0]
        if TARIFF_PERIOD_CHANGE_MAPPINGS
        else None
    )
    if percentage_mapping is None:
        return None

    for active_rule in sorted(
        active_rules,
        key=lambda rule: (
            rule.start_month,
            rule.updated_at_ms,
            rule.end_month or date.max,
            rule.task_id,
        ),
    ):
        period_values = _resolve_rule_values(active_rule, comparison_values)
        _apply_period_change_values(
            period_values,
            active_rule,
            _previous_tariff_rule(active_rule, rules),
            comparison_values,
        )
        percentage = _numeric_value(
            period_values.get(percentage_mapping.target_column)
        )
        if percentage is None:
            return None
        factor *= 1 + percentage

    return factor


def _apply_period_adjustment(
    values: dict[str, object],
    *,
    target_column: str,
    factor: float | None,
) -> None:
    base_value = _numeric_value(values.get(target_column))
    if base_value is None or factor is None:
        return
    adjusted = round(base_value * factor, 10)
    values[target_column] = (
        int(adjusted) if adjusted.is_integer() else adjusted
    )


def _numeric_value(value: object) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(" ", "").replace("%", "")
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def _comparison_token(values: dict[str, object]) -> tuple[tuple[str, str], ...]:
    tokens: list[tuple[str, str]] = []
    regulatory_framework = _normalize_regulatory_framework(
        values.get(_REGULATORY_FRAMEWORK_KEY)
    )
    tokens.append(
        (
            _REGULATORY_FRAMEWORK_KEY,
            regulatory_framework
            or f"invalido:{normalize_key(values.get(_REGULATORY_FRAMEWORK_KEY))}",
        )
    )
    return tuple(tokens)


def apply_tariff_rules(
    rows: list[UsinaRow],
    rules: list[TariffRule],
) -> list[UsinaRow]:
    cache: dict[
        tuple[str, tuple[tuple[str, str], ...]],
        dict[str, object],
    ] = {}
    fixed_factor_cache: dict[
        tuple[
            str,
            date | None,
            str,
            tuple[tuple[str, str], ...],
        ],
        float | None,
    ] = {}
    enriched: list[UsinaRow] = []
    matched = 0
    for row in rows:
        comparison_values = {
            **row.clickup_values,
            _REGULATORY_FRAMEWORK_KEY: row.regulatory_framework,
        }
        selected = _select_tariff_rule(
            row.distribuidora,
            row.mes_referencia,
            rules,
        )
        tariff_values: dict[str, object] = {}
        fixed_factor: float | None = None
        if selected is not None:
            comparison_token = _comparison_token(comparison_values)
            key = (
                selected.task_id,
                comparison_token,
            )
            if key not in cache:
                cache[key] = resolve_tariff_values(
                    row.distribuidora,
                    row.mes_referencia,
                    rules,
                    comparison_values=comparison_values,
                )
            tariff_values = dict(cache[key])
            fixed_factor_key = (
                normalize_key(row.distribuidora),
                row.contract_start,
                selected.task_id,
                comparison_token,
            )
            if fixed_factor_key not in fixed_factor_cache:
                fixed_factor_cache[fixed_factor_key] = (
                    _fixed_adjustment_factor(
                        row.distribuidora,
                        row.contract_start,
                        row.mes_referencia,
                        rules,
                        comparison_values,
                    )
                )
            fixed_factor = fixed_factor_cache[fixed_factor_key]
        if tariff_values:
            matched += 1
        resolved_values = {**row.clickup_values, **tariff_values}
        for target_column in ("L", "R"):
            _apply_period_adjustment(
                resolved_values,
                target_column=target_column,
                factor=fixed_factor,
            )
        enriched.append(replace(
            row,
            clickup_values=resolved_values,
        ))

    logger.info(
        "Tarifas ClickUp: %d/%d linhas de Valor Bruto associadas.",
        matched,
        len(rows),
    )
    return enriched


ExceptionRow = TypeVar("ExceptionRow")


def apply_tariff_rules_to_dsad(
    rows: list[ExceptionRow],
    rules: list[TariffRule],
) -> list[ExceptionRow]:
    cache: dict[
        tuple[str, tuple[tuple[str, str], ...]],
        dict[str, object],
    ] = {}
    fixed_factor_cache: dict[
        tuple[
            str,
            date | None,
            str,
            tuple[tuple[str, str], ...],
        ],
        float | None,
    ] = {}
    enriched: list[ExceptionRow] = []
    matched = 0
    for row in rows:
        reference_month = getattr(row, "mes_referencia")
        distributor = getattr(row, "distribuidora")
        values = dict(getattr(row, "values"))
        comparison_values: dict[str, object] = {}
        comparison_values[_REGULATORY_FRAMEWORK_KEY] = getattr(
            row,
            "regulatory_framework",
            "",
        )
        tariff_values: dict[str, object] = {}
        fixed_factor: float | None = None
        if reference_month is not None:
            selected = _select_tariff_rule(
                distributor,
                reference_month,
                rules,
            )
            if selected is not None:
                comparison_token = _comparison_token(comparison_values)
                key = (
                    selected.task_id,
                    comparison_token,
                )
                if key not in cache:
                    cache[key] = resolve_tariff_values(
                        distributor,
                        reference_month,
                        rules,
                        comparison_values=comparison_values,
                    )
                tariff_values = dict(cache[key])
                contract_start = getattr(row, "contract_start", None)
                fixed_factor_key = (
                    normalize_key(distributor),
                    contract_start,
                    selected.task_id,
                    comparison_token,
                )
                if fixed_factor_key not in fixed_factor_cache:
                    fixed_factor_cache[fixed_factor_key] = (
                        _fixed_adjustment_factor(
                            distributor,
                            contract_start,
                            reference_month,
                            rules,
                            comparison_values,
                        )
                    )
                fixed_factor = fixed_factor_cache[fixed_factor_key]
        if tariff_values:
            matched += 1

        for column, value in tariff_values.items():
            values[adapt_column_for_dsad(column)] = value
        for target_column in ("L", "R"):
            _apply_period_adjustment(
                values,
                target_column=adapt_column_for_dsad(target_column),
                factor=fixed_factor,
            )
        enriched.append(replace(row, values=values))

    logger.info(
        "Tarifas ClickUp: %d/%d linhas de D/S/A/D associadas.",
        matched,
        len(rows),
    )
    return enriched
