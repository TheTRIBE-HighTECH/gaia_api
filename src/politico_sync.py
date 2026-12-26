"""Execuções retomáveis, publicação atômica e agendamento do motor político."""

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from uuid import uuid4
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from config.settings import POLITICO_CRON, POLITICO_FALHAS, POLITICO_TTL, logger
from src import politico_cadeia as chain
from src import politico_eleitoral as electoral
from src import politico_geo as geo
from src import politico_legislativo as legislative
from src import receita_nacional as national
from src.politico_db import Batch, digest, dump, now, persist

SOURCES = {
    "embargos": (geo.embargos, geo.IBAMA),
    "deter": (geo.deter, geo.INPE),
    "prodes": (geo.prodes, geo.INPE),
    "imoveis": (geo.imoveis, geo.CAR),
    "cnpj": (electoral.cnpj, electoral.RECEITA),
    "tse_doacoes": (electoral.tse_doacoes, electoral.BASE),
    "camara": (legislative.camara, legislative.CAMARA),
    "senado": (legislative.senado, legislative.SENADO),
    "votacoes": (legislative.votacoes, legislative.CAMARA),
    "vinculos": (chain.materialize, "/api/politico/analisar"),
}
INITIAL = [s for s in SOURCES if s not in {"prodes", "vinculos"}]
ZONE = ZoneInfo("America/Sao_Paulo")
LEASE_SECONDS = 180
SCHEDULER_SETUP_POLITICO = (
    'set -eu\n: "${GAIA_ADMIN_TOKEN:?}" "${GAIA_URL:?}" "${GCP_REGION:?}"\n'
    + "\n".join(
        f'gcloud scheduler jobs create http gaia-politico-{src} --location="$GCP_REGION" '
        f'--schedule="{cron}" --time-zone="America/Sao_Paulo" '
        f'--uri="$GAIA_URL/api/politico/sincronizar?fonte={src}" --http-method=POST '
        '--headers="Authorization=Bearer ${GAIA_ADMIN_TOKEN}"'
        for src, cron in POLITICO_CRON.items()
    )
)


class Busy(RuntimeError):
    pass


def trigger(src):
    minute, hour, day, month, weekday = POLITICO_CRON[src].split()
    # Cloud Scheduler numera domingo como 0. APScheduler usa segunda como 0.
    if weekday.isdigit():
        weekday = str((int(weekday) - 1) % 7)
    return CronTrigger.from_crontab(" ".join([minute, hour, day, month, weekday]), timezone=ZONE)


def status(db):
    now_dt = datetime.now(timezone.utc)
    result = {}
    for name in SOURCES:
        if name == "prodes" and not os.getenv("POLITICO_PRODES_ANO"):
            continue
        records = db.execute(
            """SELECT * FROM fontes_sincronizacao WHERE fonte=:s
                                  ORDER BY inicio DESC LIMIT 1""",
            {"s": name},
        )
        latest = records[0] if records else {}
        success = db.execute(
            """SELECT max(fim) AS fim FROM fontes_sincronizacao
                                 WHERE fonte=:s AND status='ok'""",
            {"s": name},
        )[0]["fim"]
        stale = (
            latest.get("status") in ("erro", "interrompido")
            or not success
            or (
                name in POLITICO_TTL
                and now_dt - datetime.fromisoformat(success) > timedelta(hours=POLITICO_TTL[name])
            )
        )
        scheduled = "deter" if name in ("imoveis", "prodes") else name
        upcoming = trigger(scheduled).get_next_fire_time(None, now_dt) if scheduled in POLITICO_CRON else None
        result[name] = {
            **latest,
            "status": latest.get("status", "pendente"),
            "ultimo_sucesso": success,
            "desatualizado": stale,
            "registros": latest.get("lidos", 0),
            "proxima_execucao": upcoming.isoformat() if upcoming else None,
        }
    finished = [s for s in INITIAL if result[s]["ultimo_sucesso"]]
    failed = [s for s in result if result[s]["status"] == "erro"]
    ready = bool(result["vinculos"]["ultimo_sucesso"]) and len(finished) == len(INITIAL)
    return {
        "fontes": result,
        "receita_nacional": national.summary(db),
        "pronto": ready,
        "progresso": {"concluidas": len(finished), "total": len(INITIAL)},
        "status": "ok"
        if ready
        else "erro"
        if failed
        else "populando"
        if any(r["status"] != "pendente" for r in result.values())
        else "vazio",
        "erro": "Falha em " + ", ".join(failed) if failed else None,
        "publicado_em": result["vinculos"]["ultimo_sucesso"],
        "desatualizado": any(r["desatualizado"] for r in result.values()),
    }


def expires():
    return (datetime.now(timezone.utc) + timedelta(seconds=LEASE_SECONDS)).isoformat()


def reserve(db, source):
    if source not in (*POLITICO_CRON, "tudo"):
        raise ValueError("Fonte inválida")
    job = uuid4().hex
    # As fontes compartilham uma publicação e dependências. Serializar os escritores
    # também evita que um recálculo mais antigo sobrescreva outro mais recente.
    with db.transaction() as conn:
        acquired = conn.execute(
            text("""INSERT INTO politico_locks (fonte,job_id,expira)
            VALUES ('publicacao',:job,:end) ON CONFLICT(fonte) DO UPDATE
            SET job_id=excluded.job_id,expira=excluded.expira WHERE politico_locks.expira<:now"""),
            {"job": job, "end": expires(), "now": now()},
        )
        if not acquired.rowcount:
            raise Busy("Já existe uma atualização política em andamento")
        conn.execute(
            text("""UPDATE fontes_sincronizacao SET status='interrompido',fim=:now,
            atualizado_em=:now WHERE status='executando'"""),
            {"now": now()},
        )
    return job


def renew(conn, job):
    result = conn.execute(
        text("UPDATE politico_locks SET expira=:e WHERE job_id=:job"), {"job": job, "e": expires()}
    )
    if result.rowcount != 1:
        raise Busy("Execução substituída após expiração do lock")


def heartbeat(db, job, stop):
    while not stop.wait(LEASE_SECONDS / 3):
        try:
            with db.transaction() as conn:
                renew(conn, job)
        except OperationalError as exc:
            # O escritor do SQLite renova a reserva no início e no fim de cada arquivo.
            if "database is locked" in str(exc.orig):
                continue
            logger.error("Falha no banco ao renovar a reserva política %s", job)
            return
        except Exception:
            logger.error("Não foi possível renovar a reserva política %s", job)
            return


def log_batch(conn, job, batch, started, state, error=None):
    source = batch.source
    failures = 0
    if error:
        for row in conn.execute(
            text("""SELECT status FROM fontes_sincronizacao WHERE fonte=:s
                AND job_id<>:job ORDER BY inicio DESC LIMIT :n"""),
            {"s": source, "job": job, "n": POLITICO_FALHAS},
        ):
            if row.status != "erro":
                break
            failures += 1
    alert = int(error is not None and failures + 1 >= POLITICO_FALHAS)
    stamp = now()
    args = dict(
        s=source,
        url=SOURCES[source][1],
        job=job,
        start=started,
        end=None if state == "executando" else stamp,
        stamp=stamp,
        state=state,
        version=batch.version or source,
        err=error,
        n=batch.read,
        alert=alert,
        ins=batch.national_inserted + (batch.inserted if not error else 0),
        upd=batch.updated if not error else 0,
        ign=batch.ignored if not error else 0,
    )
    conn.execute(
        text("""INSERT INTO fontes_sincronizacao
       (fonte,fonte_url,job_id,inicio,fim,status,versao,erro,lidos,inseridos,atualizados,ignorados,
        alerta,data_consulta,hash_registro,atualizado_em)
       VALUES (:s,:url,:job,:start,:end,:state,:version,:err,:n,:ins,:upd,:ign,:alert,:stamp,:hash,:stamp)
       ON CONFLICT(job_id,fonte) DO UPDATE SET fim=excluded.fim,status=excluded.status,
        versao=excluded.versao,erro=excluded.erro,lidos=excluded.lidos,inseridos=excluded.inseridos,
        atualizados=excluded.atualizados,ignorados=excluded.ignorados,alerta=excluded.alerta,
        atualizado_em=excluded.atualizado_em,hash_registro=excluded.hash_registro"""),
        {**args, "hash": digest(args)},
    )
    if alert:
        logger.error("Alerta político: %s falhou %d vezes consecutivas", source, failures + 1)


def run_source(db, job, source, last, *, nationwide=False, refresh=True, month=None):
    start = now()
    batch = Batch(source)
    logger.info("Político %s · iniciando %s", job, source)
    with db.transaction() as conn:
        renew(conn, job)
        log_batch(conn, job, batch, start, "executando")
    try:
        # O índice nacional confirma uma transação por arquivo antes da publicação.
        with tempfile.TemporaryFile(mode="w+t", encoding="utf8", dir=electoral.cache()) as spool:
            if source == "cnpj" and nationwide:
                stream = national.load(
                    db, batch, last, lambda connection: renew(connection, job), refresh=refresh, month=month
                )
            else:
                stream = SOURCES[source][0](db, batch, last)
            for entry in stream:
                spool.write(dump(entry) + "\n")
            spool.seek(0)
            with db.transaction() as conn:
                renew(conn, job)
                persist(conn, batch, map(json.loads, spool), now())
                national.publish(conn, batch.national_version)
                log_batch(conn, job, batch, start, "ok")
                renew(conn, job)
        logger.info("Político %s · %s concluída · %s", job, source, batch)
        return batch
    except Exception as exc:
        # Nunca gravar URLs com parâmetros, dados da linha, cabeçalhos ou DSN no erro.
        reason = type(exc).__name__
        if isinstance(exc, electoral.ReceitaError):
            reason += " · " + str(exc)
        elif isinstance(exc, KeyError) and str(exc.args[0]).isidentifier():
            reason += " · coluna ausente " + str(exc.args[0])[:60]
        elif getattr(exc, "response", None) is not None:
            reason += f" · HTTP {exc.response.status_code}"
        elif type(exc) is ValueError:
            reason += " · formato ou consistência inválidos"
        elif isinstance(exc, OSError):
            reason += " · falha de leitura ou rede"
        with db.transaction() as conn:
            renew(conn, job)
            log_batch(conn, job, batch, start, "erro", reason)
        logger.warning("Político %s · %s falhou (%s)", job, source, reason)
        return None


def run(db, source="tudo", job=None, *, nationwide=False, month=None):
    job = job or reserve(db, source)
    stop = Event()
    worker = Thread(target=heartbeat, args=(db, job, stop), daemon=True)
    worker.start()
    try:
        before = status(db)
        sources = before["fontes"]
        index = before["receita_nacional"]
        nationwide = nationwide or os.getenv("POLITICO_RECEITA_NACIONAL") == "1" or bool(index["ativa"])
        pending = {source}
        if source == "tudo":
            pending = {s for s in INITIAL if before["pronto"] or sources[s]["status"] != "ok"}
            if nationwide and not index["ativa"]:
                pending.add("cnpj")
        elif source in ("embargos", "deter"):
            pending.add("imoveis")
        complete = {s for s in INITIAL if sources[s]["ultimo_sucesso"]}
        if "deter" in pending and "prodes" in sources:
            pending.add("prodes")
        changed = False
        for name in SOURCES:
            if name not in pending:
                continue
            item = run_source(
                db,
                job,
                name,
                sources[name]["ultimo_sucesso"],
                nationwide=nationwide,
                refresh=source in ("cnpj", "tudo"),
                month=month,
            )
            if item is None:
                continue
            if name == "prodes":
                continue
            complete.add(name)
            if name == "imoveis" and not sources[name]["ultimo_sucesso"] and item.inserted:
                pending.update({"cnpj", "tse_doacoes"})
            if not (item.inserted or item.updated):
                continue
            changed = True
            if name in {"embargos", "deter"}:
                pending.add("imoveis")
            if name in {"embargos", "imoveis"} and electoral.companies(db) - {
                row["cnpj"] for row in db.execute("SELECT cnpj FROM proprietarios_pj WHERE ativo=1")
            }:
                pending.add("cnpj")
            if name in {"imoveis", "cnpj"}:
                pending.add("tse_doacoes")
            if name == "tse_doacoes":
                pending.update({"camara", "senado", "votacoes"})
            if name in {"camara", "senado"}:
                pending.add("votacoes")
        if len(complete) == len(INITIAL) and (
            changed
            or sources["vinculos"]["status"] != "ok"
            or any(
                sources[s]["ultimo_sucesso"] and sources[s]["ultimo_sucesso"] > (before["publicado_em"] or "")
                for s in INITIAL
            )
        ):
            run_source(db, job, "vinculos", sources["vinculos"]["ultimo_sucesso"])
        return status(db)
    finally:
        stop.set()
        worker.join()
        db.execute("DELETE FROM politico_locks WHERE job_id=:job", {"job": job})


def scheduler(db):
    from apscheduler.schedulers.background import BackgroundScheduler

    service = BackgroundScheduler(timezone=ZONE)
    for name in POLITICO_CRON:
        service.add_job(run, trigger(name), args=[db, name], id=name, coalesce=True, max_instances=1)
    service.start()
    return service
