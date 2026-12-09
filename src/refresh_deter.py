"""Atualiza uma janela de alertas observados DETER e encerra com status do job."""

import argparse
import json
import logging

from sqlalchemy.exc import SQLAlchemyError

from .ingestion import IngestionUnavailable, ingest


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days-back", type=int, default=7, help="Janela móvel em dias (1 a 90).")
    args = parser.parse_args(argv)
    if not 1 <= args.days_back <= 90:
        parser.error("--days-back deve estar entre 1 e 90")

    logger = logging.getLogger("envmon")
    try:
        alerts = ingest(days_back=args.days_back, sandbox=False, persist=True)
    except IngestionUnavailable as exc:
        logger.error("Atualização DETER interrompida: %s", exc)
        return 1
    except SQLAlchemyError as exc:
        logger.error("Persistência DETER falhou (%s).", type(exc).__name__)
        return 1

    print(json.dumps({"status": "completed", "source": "DETER-AMZ/INPE",
                      "days_back": args.days_back, "received": len(alerts)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
