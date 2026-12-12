"""Atualiza uma janela de alertas observados DETER e encerra com status do job."""

import argparse
import json
import logging
import time

from sqlalchemy.exc import SQLAlchemyError

from . import ingestion
from .ingestion import DETER_SOURCE, IngestionUnavailable, ingest


def refresh(days_back: int, initial_days_back: int | None = None) -> int:
    logger = logging.getLogger("envmon")
    try:
        if initial_days_back is not None and ingestion.db.get_completed_ingestion_days(DETER_SOURCE) < initial_days_back:
            days_back = initial_days_back
        alerts = ingest(days_back=days_back, sandbox=False, persist=True)
    except IngestionUnavailable as exc:
        logger.error("Atualização DETER interrompida: %s", exc)
        return 1
    except SQLAlchemyError as exc:
        logger.error("Persistência DETER falhou (%s).", type(exc).__name__)
        return 1

    print(json.dumps({"status": "completed", "source": DETER_SOURCE,
                      "days_back": days_back, "received": len(alerts)}), flush=True)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days-back", type=int, default=7, help="Janela móvel em dias (1 a 90).")
    parser.add_argument("--initial-days-back", type=int,
                        help="Janela inicial, até que o banco registre uma consulta bem-sucedida desse tamanho.")
    parser.add_argument("--interval-minutes", type=int,
                        help="Repete a atualização neste intervalo. Sem esta opção, executa uma vez.")
    args = parser.parse_args(argv)
    if not 1 <= args.days_back <= 90:
        parser.error("--days-back deve estar entre 1 e 90")
    if args.initial_days_back is not None and not args.days_back <= args.initial_days_back <= 90:
        parser.error("--initial-days-back deve estar entre --days-back e 90")
    if args.interval_minutes is not None and args.interval_minutes < 1:
        parser.error("--interval-minutes deve ser positivo")

    while True:
        result = refresh(args.days_back, args.initial_days_back)
        if args.interval_minutes is None:
            return result
        interval = min(args.interval_minutes, 15) if result else args.interval_minutes
        time.sleep(60 * interval)


if __name__ == "__main__":
    raise SystemExit(main())
