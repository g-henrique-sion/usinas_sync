from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path


logger = logging.getLogger("usinas_sync")


@dataclass
class SyncState:
    last_clickup_watermark_ms: int = 0
    last_full_completed_at: float = 0.0
    known_task_ids: list[str] = field(default_factory=list)
    task_uc_by_id: dict[str, str] = field(default_factory=dict)
    historical_row_keys: list[str] = field(default_factory=list)
    value_divided_task_profiles: list[dict[str, object]] = field(
        default_factory=list
    )


class SyncStateStore:
    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir
        self._path = data_dir / "sync_state.json"

    def load(self) -> SyncState:
        if not self._path.exists():
            return SyncState()
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
            return SyncState(
                last_clickup_watermark_ms=int(
                    payload.get("last_clickup_watermark_ms") or 0
                ),
                last_full_completed_at=float(
                    payload.get("last_full_completed_at") or 0.0
                ),
                known_task_ids=[
                    str(value)
                    for value in payload.get("known_task_ids") or []
                    if str(value).strip()
                ],
                task_uc_by_id={
                    str(key): str(value)
                    for key, value in (payload.get("task_uc_by_id") or {}).items()
                },
                historical_row_keys=[
                    str(value)
                    for value in payload.get("historical_row_keys") or []
                    if str(value).strip()
                ],
                value_divided_task_profiles=[
                    dict(value)
                    for value in payload.get("value_divided_task_profiles") or []
                    if isinstance(value, dict)
                ],
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            logger.exception("Estado persistido invalido; o full inicial ira reconstruir o estado.")
            return SyncState()

    def save(self, state: SyncState) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_name(
            f"{self._path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
        )
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(asdict(state), stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._path)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
