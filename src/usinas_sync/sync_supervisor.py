from __future__ import annotations

import logging
import os
import signal
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import Settings
from .runtime_safety import SyncState, SyncStateStore
from .sync_service import DeltaSummary, SyncSummary, delta_sync, full_sync


logger = logging.getLogger("usinas_sync")

_MAX_CONSECUTIVE_ERRORS = 5
_ERROR_BACKOFF_BASE_S = 30
_ERROR_BACKOFF_MAX_S = 300


def parse_daily_time(value: str) -> tuple[int, int]:
    try:
        hour_text, minute_text = value.strip().split(":", 1)
        hour = int(hour_text)
        minute = int(minute_text)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except (AttributeError, TypeError, ValueError):
        pass
    raise ValueError(f"Horario diario invalido: {value!r}. Use HH:MM.")


def next_full_sync_timestamp(
    *,
    now: datetime,
    daily_time: str,
    timezone_name: str,
) -> float:
    timezone = ZoneInfo(timezone_name)
    local_now = now.astimezone(timezone) if now.tzinfo else now.replace(tzinfo=timezone)
    hour, minute = parse_daily_time(daily_time)
    candidate = local_now.replace(
        hour=hour,
        minute=minute,
        second=0,
        microsecond=0,
    )
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return candidate.timestamp()


class SyncSupervisor:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._shutdown = threading.Event()
        self._state_store = SyncStateStore(settings.data_dir)
        self._state = self._state_store.load()

    def request_shutdown(self, signum=None, frame=None) -> None:
        del frame
        if not self._shutdown.is_set():
            logger.info(
                "Shutdown solicitado%s.",
                f" (sinal {signum})" if signum else "",
            )
            self._shutdown.set()
        raise KeyboardInterrupt

    def install_signal_handlers(self) -> None:
        signal.signal(signal.SIGTERM, self.request_shutdown)
        signal.signal(signal.SIGINT, self.request_shutdown)

    def run(self, *, once: bool = False) -> int:
        self._settings.data_dir.mkdir(parents=True, exist_ok=True)
        if once:
            self._run_full_until_success("manual", retry_forever=False)
            return 0
        return self._run_service_loop()

    def _run_service_loop(self) -> int:
        if not self._run_full_until_success("inicial", retry_forever=True):
            return 0

        next_full_ts = next_full_sync_timestamp(
            now=datetime.now(ZoneInfo(self._settings.timezone)),
            daily_time=self._settings.full_sync_daily_time,
            timezone_name=self._settings.timezone,
        )
        logger.info(
            "Agendamento: delta a cada %ds; proximo full em %s.",
            self._settings.delta_sync_interval_s,
            datetime.fromtimestamp(
                next_full_ts,
                ZoneInfo(self._settings.timezone),
            ).strftime("%Y-%m-%d %H:%M:%S %Z"),
        )

        consecutive_errors = 0
        cycle_count = 0
        boot_time = time.time()
        while not self._shutdown.is_set():
            try:
                self._interruptible_sleep(self._settings.delta_sync_interval_s)
                if self._shutdown.is_set():
                    break
                cycle_count += 1
                now = time.time()
                if now >= next_full_ts:
                    if not self._run_full_until_success("diario", retry_forever=True):
                        break
                    next_full_ts = next_full_sync_timestamp(
                        now=datetime.now(ZoneInfo(self._settings.timezone)),
                        daily_time=self._settings.full_sync_daily_time,
                        timezone_name=self._settings.timezone,
                    )
                else:
                    self._run_delta()
                consecutive_errors = 0

                if cycle_count % 10 == 0:
                    logger.info(
                        "Heartbeat - ciclo %d, uptime %.1fh, PID %d, erros consecutivos: %d",
                        cycle_count,
                        (time.time() - boot_time) / 3600,
                        os.getpid(),
                        consecutive_errors,
                    )
            except Exception:
                consecutive_errors += 1
                backoff = min(
                    _ERROR_BACKOFF_BASE_S * (2 ** (consecutive_errors - 1)),
                    _ERROR_BACKOFF_MAX_S,
                )
                logger.exception(
                    "Erro no ciclo %d (erro consecutivo #%d), retry em %ds...",
                    cycle_count,
                    consecutive_errors,
                    backoff,
                )
                if consecutive_errors >= _MAX_CONSECUTIVE_ERRORS:
                    logger.warning(
                        "Atingiu %d erros consecutivos; clientes serao recriados no proximo ciclo.",
                        _MAX_CONSECUTIVE_ERRORS,
                    )
                    consecutive_errors = 0
                self._interruptible_sleep(backoff)

        logger.info(
            "Shutdown graceful - %d ciclos executados, uptime %.1fh",
            cycle_count,
            (time.time() - boot_time) / 3600,
        )
        return 0

    def _run_delta(self) -> None:
        summary = delta_sync(self._settings, self._state)
        if summary.tariff_tasks_changed:
            logger.info(
                "Delta detectou alteracao tarifaria; iniciando FULL SYNC seguro."
            )
            self._run_full_until_success("tarifas", retry_forever=False)
            return
        self._state.last_clickup_watermark_ms = summary.next_watermark_ms
        self._state.task_uc_by_id.update(summary.task_uc_updates)
        self._state.value_divided_task_profiles = list(
            summary.value_divided_task_profiles
        )
        self._state_store.save(self._state)

    def _run_full_until_success(self, reason: str, *, retry_forever: bool) -> bool:
        attempt = 0
        while not self._shutdown.is_set():
            attempt += 1
            full_started_ms = int(time.time() * 1000)
            try:
                summary = full_sync(self._settings)
                self._commit_full_state(full_started_ms, summary)
                return True
            except Exception:
                logger.exception("FULL SYNC %s falhou na tentativa %d.", reason, attempt)
                if not retry_forever:
                    raise
                wait_s = min(
                    self._settings.full_sync_retry_base_s
                    * (2 ** min(attempt - 1, 4)),
                    self._settings.full_sync_retry_max_s,
                )
                logger.warning("FULL SYNC %s sera reiniciado em %ds.", reason, wait_s)
                self._interruptible_sleep(wait_s)
        return False

    def _commit_full_state(self, watermark_ms: int, summary: SyncSummary) -> None:
        self._state = SyncState(
            last_clickup_watermark_ms=watermark_ms,
            last_full_completed_at=time.time(),
            known_task_ids=sorted(summary.task_uc_by_id),
            task_uc_by_id=dict(summary.task_uc_by_id),
            historical_row_keys=list(summary.historical_row_keys),
            value_divided_task_profiles=list(
                summary.value_divided_task_profiles
            ),
        )
        self._state_store.save(self._state)

    def _interruptible_sleep(self, seconds: float) -> None:
        self._shutdown.wait(max(0.0, seconds))
