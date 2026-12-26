"""Persistência do motor político no DatabaseManager do projeto.

As chaves são identificadores naturais ou tuplas de identificadores das fontes.
O JSON guarda os atributos heterogêneos. As colunas relacionais permitem joins
e auditoria em ambos os bancos sem depender de extensões específicas.
"""

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from itertools import batched

from sqlalchemy import inspect, text

from config.settings import DBConfig
from src.database import DatabaseManager

POLITICO_DB = os.getenv("POLITICO_DB", "/tmp/gaia_politico.db")
COLUMNS = {
    "embargos": "cnpj situacao data_evento uf municipio area_ha tipo_documento",
    "prodes_anual": "ano data_evento uf area_ha",
    "alertas_deter": "data_evento uf municipio area_ha",
    "imoveis": "codigo uf area_ha",
    "cruzamentos": "evento_id imovel_id metodo sobreposicao",
    "titularidades": "imovel_id cnpj data_aquisicao",
    "proprietarios_pj": "cnpj razao_social situacao data_abertura",
    "socios_pj": "cnpj chave_socio",
    "doacoes_pj_candidato": "cnpj candidato_id ano recibo data_doacao valor_centavos",
    "doacoes_pf_socio": "cnpj candidato_id ano recibo data_doacao valor_centavos chave_socio confianca",
    "parlamentares": "nome sq_candidato ano cargo uf",
    "mandatos": "candidato_id casa parlamentar_id partido situacao data_fim",
    "comissoes_membro": "candidato_id casa parlamentar_id",
    "proposicoes_ambientais": "casa proposicao_id",
    "votos": "casa parlamentar_id proposicao_id data_evento",
    "vinculos": (
        "evento_id imovel_id cnpj titularidade_id doacao_id candidato_id vinculo_tipo "
        "confianca data_evento data_aquisicao data_titular data_doacao"
    ),
    "indicadores_politicos": "candidato_id",
}
TYPES = {
    "ano": "INTEGER",
    "valor_centavos": "BIGINT",
    "area_ha": "DOUBLE PRECISION",
    "sobreposicao": "DOUBLE PRECISION",
}
PROVENANCE = """fonte TEXT NOT NULL, fonte_url TEXT NOT NULL, data_consulta TEXT NOT NULL,
                 hash_registro TEXT NOT NULL, atualizado_em TEXT NOT NULL"""
META = ("fonte", "fonte_url", "data_consulta", "atualizado_em")


def now():
    return datetime.now(timezone.utc).isoformat()


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()


def political_manager(db_path=None):
    return DatabaseManager(DBConfig(sqlite_path=db_path or os.getenv("POLITICO_DB", POLITICO_DB)))


def init_db(db_path=None, *, manager=None):
    from src.receita_nacional import migrate as migrate_receita

    db = manager or political_manager(db_path)
    with db.transaction() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(765012635)"))
        else:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        migrate_receita(conn)
        inspector = inspect(conn)
        if inspector.has_table("parlamentares") and "hash_registro" not in {
            c["name"] for c in inspector.get_columns("parlamentares")
        }:
            # Nunca promover registros antigos do sandbox.
            conn.execute(text("ALTER TABLE parlamentares RENAME TO parlamentares_legado"))
        for table, columns in COLUMNS.items():
            extra = ", ".join(f"{col} {TYPES.get(col, 'TEXT')}" for col in columns.split())
            conn.execute(
                text(f"""CREATE TABLE IF NOT EXISTS {table} (
                id TEXT PRIMARY KEY, origem TEXT NOT NULL, ativo INTEGER NOT NULL,
                dados_json TEXT NOT NULL, {PROVENANCE}, {extra})""")
            )
            for key in ["origem", *columns.split()]:
                if key in {
                    "origem",
                    "imovel_id",
                    "evento_id",
                    "cnpj",
                    "candidato_id",
                    "data_evento",
                    "parlamentar_id",
                    "sq_candidato",
                    "chave_socio",
                    "proposicao_id",
                }:
                    conn.execute(
                        text(f"CREATE INDEX IF NOT EXISTS ix_{table}_{key} ON {table} ({key},ativo)")
                    )
        for sql in (
            f"""CREATE TABLE IF NOT EXISTS historico_alteracoes (
                tabela TEXT, registro_id TEXT, campo TEXT, valor_anterior TEXT, valor_novo TEXT,
                data TEXT, {PROVENANCE})""",
            "CREATE INDEX IF NOT EXISTS ix_hist_pol ON historico_alteracoes(tabela,registro_id,data)",
            f"""CREATE TABLE IF NOT EXISTS fontes_sincronizacao (
                job_id TEXT, inicio TEXT, fim TEXT, status TEXT, versao TEXT, erro TEXT,
                lidos INTEGER, inseridos INTEGER, atualizados INTEGER, ignorados INTEGER,
                alerta INTEGER, {PROVENANCE}, PRIMARY KEY(job_id,fonte))""",
            "CREATE INDEX IF NOT EXISTS ix_sync_pol ON fontes_sincronizacao(fonte,inicio)",
            """CREATE TABLE IF NOT EXISTS politico_locks (
                fonte TEXT PRIMARY KEY, job_id TEXT NOT NULL, expira TEXT NOT NULL)""",
        ):
            conn.execute(text(sql))
    return db


@lru_cache(maxsize=4)
def _cached(path):
    return init_db(path)


def database():
    return _cached(os.getenv("POLITICO_DB", POLITICO_DB))


def rows(db, table, where="1=1", **params):
    # Fragmentos SQL exclusivamente internos. Nenhuma entrada HTTP como SQL.
    # Não manter geometria de toda a Amazônia em memória nem conexão aberta durante HTTP.
    cursor = ""
    while True:
        page = db.execute(
            f"SELECT id,dados_json,data_consulta,atualizado_em FROM {table} "
            f"WHERE ativo=1 AND id>:cursor AND ({where}) ORDER BY id LIMIT 250",
            {**params, "cursor": cursor},
        )
        for row in page:
            yield {
                **json.loads(row["dados_json"]),
                "data_consulta": row["data_consulta"],
                "atualizado_em": row["atualizado_em"],
            }
        if len(page) < 250:
            break
        cursor = page[-1]["id"]


@dataclass
class Batch:
    source: str
    version: str = ""
    # Escopo completo, ou apenas a janela substituída. Nunca expirar o resto por ausência.
    replace: dict = field(default_factory=dict)
    read: int = 0
    inserted: int = 0
    updated: int = 0
    ignored: int = 0
    national_version: int | None = None
    national_inserted: int = 0

    def snapshot(self, *tables, since=None):
        for table in tables:
            self.replace[table] = since


def record(table, key, source, url, **values):
    if not key or not url.startswith("https://") or table not in COLUMNS:
        raise ValueError("Registro sem identificação ou fonte")
    return table, dict(id=str(key), ativo=values.pop("ativo", 1), fonte=source, fonte_url=url, **values)


def _save(conn, batch, table, items, stamp):
    cols = COLUMNS[table].split()
    names = ["id", "origem", "ativo", "dados_json", *META, "hash_registro", *cols]
    writes, changes = [], []
    params = {f"k{i}": item["id"] for i, item in enumerate(items)}
    keys = ",".join(":" + key for key in params)
    old = {
        r.id: r
        for r in conn.execute(
            text(f"SELECT id, dados_json, hash_registro FROM {table} WHERE id IN ({keys})"), params
        )
    }
    for item in items:
        item = dict(item)
        consulted = item.pop("data_consulta", stamp)
        item.pop("atualizado_em", None)
        key = item["id"]
        previous = old.get(key)
        hashed = digest(item)
        if previous and previous.hash_registro == hashed:
            batch.ignored += 1
            continue
        meta = dict(
            fonte=item["fonte"],
            fonte_url=item["fonte_url"],
            data_consulta=consulted,
            hash_registro=hashed,
            atualizado_em=stamp,
        )
        if previous:
            batch.updated += 1
            before = json.loads(previous.dados_json)
            for col in before.keys() | item.keys():
                if before.get(col) != item.get(col):
                    changes.append(
                        dict(
                            tabela=table,
                            registro_id=key,
                            campo=col,
                            data=stamp,
                            valor_anterior=dump(before.get(col)),
                            valor_novo=dump(item.get(col)),
                            **meta,
                        )
                    )
        else:
            batch.inserted += 1
        writes.append(
            dict(
                id=key,
                origem=batch.source,
                ativo=item["ativo"],
                dados_json=dump(item),
                **meta,
                **{col: item.get(col) for col in cols},
            )
        )
    if changes:
        conn.execute(
            text("""INSERT INTO historico_alteracoes
            (tabela,registro_id,campo,valor_anterior,valor_novo,data,fonte,fonte_url,data_consulta,hash_registro,atualizado_em)
            VALUES (:tabela,:registro_id,:campo,:valor_anterior,:valor_novo,:data,:fonte,:fonte_url,
                    :data_consulta,:hash_registro,:atualizado_em)"""),
            changes,
        )
    if writes:
        updates = ",".join(f"{col}=excluded.{col}" for col in names[1:])
        conn.execute(
            text(f"""INSERT INTO {table} ({",".join(names)}) VALUES (:{",:".join(names)})
            ON CONFLICT(id) DO UPDATE SET {updates}
            WHERE {table}.hash_registro <> excluded.hash_registro"""),
            writes,
        )


def persist(conn, batch, stream, stamp):
    """Uma transação por fonte. A ausência só tem significado em recortes completos."""
    seen = {table: set() for table in batch.replace}
    for chunk in batched(stream, 250):
        grouped = {}
        for table, item in chunk:
            ids = seen.setdefault(table, set())
            if item["id"] in ids:
                raise ValueError(f"Chave repetida na fonte de {table}")
            ids.add(item["id"])
            grouped.setdefault(table, []).append(item)
        for table, items in grouped.items():
            _save(conn, batch, table, items, stamp)
    for table, since in batch.replace.items():
        window = "AND data_evento >= :since" if since else ""
        result = conn.execute(
            text(f"SELECT id,dados_json FROM {table} WHERE ativo=1 AND origem=:source {window}"),
            dict(source=batch.source, since=since),
        )
        for part in result.partitions(250):
            missing = [dict(json.loads(r.dados_json), ativo=0) for r in part if r.id not in seen[table]]
            if missing:
                _save(conn, batch, table, missing, stamp)
