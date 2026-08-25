from __future__ import annotations

import argparse
import logging
from pathlib import Path
import sys

if __name__ == "__main__" and __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "usinas_sync"

from .config import load_settings
from .sync_service import run_full_sync
from .sync_supervisor import SyncSupervisor


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sincroniza as usinas do ClickUp com a aba Valor Bruto.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--once",
        action="store_true",
        help="Executa um full sync protegido e encerra.",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Consulta e calcula sem escrever no Google Sheets.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    settings = load_settings(require_google=True)
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    try:
        if args.dry_run:
            summary = run_full_sync(settings, dry_run=True)
            logging.getLogger("usinas_sync").info(
                "DRY RUN concluido: recebidos=%d, elegiveis=%d, sem_uc=%d, "
                "sem_inicio=%d, periodo_invalido=%d, fora_da_janela=%d.",
                summary.tasks_received,
                summary.rows_eligible,
                summary.tasks_without_uc,
                summary.tasks_without_contract_start,
                summary.tasks_with_invalid_contract_period,
                summary.tasks_outside_contract_window,
            )
            return 0

        supervisor = SyncSupervisor(settings)
        supervisor.install_signal_handlers()
        return supervisor.run(once=args.once)
    except KeyboardInterrupt:
        logging.getLogger("usinas_sync").info(
            "Processo encerrado por Ctrl+C.",
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
