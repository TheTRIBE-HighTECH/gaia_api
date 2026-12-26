"""Persistência do EnvMon em SQLite e PostgreSQL."""
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Lock

from sqlalchemy import bindparam, create_engine, event, inspect, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import StaticPool

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from config.settings import DBConfig, logger

SCHEMA = """
CREATE TABLE IF NOT EXISTS data_provenance (
    id         {primary_key},
    source     TEXT NOT NULL,
    endpoint   TEXT,
    data_hash  TEXT NOT NULL,
    metadata   TEXT,
    created_at TEXT DEFAULT (CAST(CURRENT_TIMESTAMP AS TEXT)),
    verified   INTEGER DEFAULT 0,
    is_sandbox BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS deforestation_alerts (
    id               TEXT PRIMARY KEY,
    alert_date       TEXT NOT NULL,
    lon              DOUBLE PRECISION NOT NULL,
    lat              DOUBLE PRECISION NOT NULL,
    area_ha          DOUBLE PRECISION NOT NULL,
    tipo_pressao     TEXT,
    estado           TEXT,
    municipio        TEXT,
    overlap_ti       TEXT,
    overlap_uc       TEXT,
    risk_score       DOUBLE PRECISION DEFAULT 0,
    nivel_risco      TEXT,
    biome            TEXT DEFAULT 'Amazônia',
    provenance_id    INTEGER REFERENCES data_provenance(id),
    hash_integridade TEXT,
    fonte            TEXT,
    created_at       TEXT DEFAULT (CAST(CURRENT_TIMESTAMP AS TEXT)),
    is_sandbox       BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS idx_alerts_date ON deforestation_alerts(alert_date);
CREATE INDEX IF NOT EXISTS idx_alerts_risk ON deforestation_alerts(risk_score DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_ti ON deforestation_alerts(overlap_ti);
CREATE TABLE IF NOT EXISTS ingestion_status (
    source TEXT PRIMARY KEY,
    attempted_at TEXT NOT NULL,
    status TEXT NOT NULL,
    last_success_at TEXT,
    max_completed_days_back INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fractal_metrics (
    id          {primary_key},
    series_name TEXT NOT NULL,
    computed_at TEXT DEFAULT (CAST(CURRENT_TIMESTAMP AS TEXT)),
    hurst_rs    DOUBLE PRECISION, hurst_dfa DOUBLE PRECISION,
    hurst_final DOUBLE PRECISION, regime TEXT, strategy TEXT,
    r2_model DOUBLE PRECISION, r2_baseline DOUBLE PRECISION, skill_score DOUBLE PRECISION,
    n_samples INTEGER, horizon INTEGER
);
CREATE TABLE IF NOT EXISTS field_autos (
    id           TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    sha256       TEXT NOT NULL,
    received_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS field_photos (
    id           TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    sha256       TEXT NOT NULL,
    content      {binary_type} NOT NULL,
    content_type TEXT NOT NULL,
    received_at  TEXT NOT NULL
);
"""
SANDBOX_SOURCE_MARKERS = ("sandbox", "synthet", "sintét", "fallback", "simulad")
ALERT_COLUMNS = """id, alert_date, lon, lat, area_ha, tipo_pressao, estado, municipio,
                   overlap_ti, overlap_uc, risk_score, nivel_risco, biome, provenance_id,
                   hash_integridade, fonte, is_sandbox"""
INSERT_ALERTS = text(f"""
    INSERT INTO deforestation_alerts ({ALERT_COLUMNS})
    VALUES (:id, :alert_date, :lon, :lat, :area_ha, :tipo_pressao, :estado, :municipio,
            :overlap_ti, :overlap_uc, :risk_score, :nivel_risco, :biome, :provenance_id,
            :hash_integridade, :fonte, :is_sandbox)
    ON CONFLICT (id) DO NOTHING
""")
INSERT_PROVENANCE = text("""
    INSERT INTO data_provenance (source, endpoint, data_hash, metadata, is_sandbox)
    VALUES (:source, :endpoint, :data_hash, :metadata, :is_sandbox)
    RETURNING id
""")
FIELD_COLUMNS = {
    "field_autos": ("id", "payload_json", "sha256", "received_at"),
    "field_photos": ("id", "payload_json", "sha256", "content", "content_type", "received_at"),
}


class FieldConflict(ValueError):
    """O identificador já tem conteúdo diferente ou vincula uma foto divergente."""


def _sandbox_source(source) -> bool:
    return any(marker in (source or "").lower() for marker in SANDBOX_SOURCE_MARKERS)


def _cutoff(days: int) -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()


def _enable_sqlite_foreign_keys(connection, _):
    connection.execute("PRAGMA foreign_keys = ON")


class DatabaseManager:
    def __init__(self, settings: DBConfig | None = None):
        settings = settings or DBConfig()
        self._use_pg = settings.use_postgres
        if self._use_pg:
            url = make_url(settings.postgres_url)
            if url.get_backend_name() != "postgresql":
                raise ValueError("DATABASE_URL deve apontar para PostgreSQL")
            self._engine = create_engine(
                url, pool_size=5, max_overflow=10, pool_timeout=30,
                pool_recycle=1800, pool_pre_ping=True,
                connect_args={"connect_timeout": 10},
            )
        else:
            options = {"poolclass": StaticPool} if settings.sqlite_path in ("", ":memory:") else {}
            self._engine = create_engine(
                URL.create("sqlite+pysqlite", database=settings.sqlite_path),
                connect_args={"timeout": 15, "check_same_thread": False},
                **options,
            )
            event.listen(self._engine, "connect", _enable_sqlite_foreign_keys)
        self._schema_ready = False
        self._schema_lock = Lock()

    def _ensure_schema(self):
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            self._initialize_schema()
            self._schema_ready = True

    def _initialize_schema(self):
        with self._engine.begin() as conn:
            if self._use_pg:
                # Serialize a migração entre processos iniciados ao mesmo tempo.
                conn.execute(text("SELECT pg_advisory_xact_lock(765012634)"))
            else:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            self._archive_legacy_field_tables(conn)
            schema = SCHEMA.format(
                primary_key=(
                    "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
                    if self._use_pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
                ),
                binary_type="BYTEA" if self._use_pg else "BLOB",
            )
            for stmt in schema.strip().rstrip(";").split(";"):
                conn.execute(text(stmt))
            self._migrate_alert_sources(conn)
            status_columns = {column["name"] for column in inspect(conn).get_columns("ingestion_status")}
            if "max_completed_days_back" not in status_columns:
                conn.execute(text("""
                    ALTER TABLE ingestion_status ADD COLUMN max_completed_days_back INTEGER NOT NULL DEFAULT 0
                """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_alerts_source_date
                ON deforestation_alerts (is_sandbox, alert_date)
            """))

    @staticmethod
    def _archive_legacy_field_tables(conn):
        for table, required_columns in FIELD_COLUMNS.items():
            inspector = inspect(conn)
            if not inspector.has_table(table):
                continue
            columns = {column["name"] for column in inspector.get_columns(table)}
            if set(required_columns).issubset(columns):
                continue
            archive = f"{table}_legacy"
            suffix = 2
            while inspector.has_table(archive):
                archive = f"{table}_legacy_{suffix}"
                suffix += 1
            conn.execute(text(f"ALTER TABLE {table} RENAME TO {archive}"))
            logger.info("DB: tabela histórica %s preservada em %s", table, archive)

    @staticmethod
    def _migrate_alert_sources(conn):
        for table, source_column in (
            ("data_provenance", "source"),
            ("deforestation_alerts", "fonte"),
        ):
            columns = {column["name"] for column in inspect(conn).get_columns(table)}
            if "is_sandbox" in columns:
                continue
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN is_sandbox BOOLEAN NOT NULL DEFAULT FALSE"))
            markers = {f"source_{index}": f"%{marker}%" for index, marker in enumerate(SANDBOX_SOURCE_MARKERS)}
            filters = [f"LOWER({source_column}) LIKE :{marker}" for marker in markers]
            if table == "deforestation_alerts":
                # A fusão antiga misturava observações com simulações em alguns resultados.
                markers["legacy_fusion"] = "gaia fusion/%"
                filters.append("LOWER(fonte) LIKE :legacy_fusion")
                filters.append("""
                    provenance_id IN (SELECT id FROM data_provenance WHERE is_sandbox = TRUE)
                """)
            conn.execute(text(f"UPDATE {table} SET is_sandbox = TRUE WHERE {' OR '.join(filters)}"), markers)

    def existing_connection(self):
        """Conexão para inspecionar o banco existente sem disparar migrações de escrita."""
        return self._engine.connect()

    @contextmanager
    def transaction(self):
        self._ensure_schema()
        with self._engine.begin() as conn:
            yield conn

    get_connection = transaction

    def ping(self) -> bool:
        with self.transaction() as conn:
            return conn.execute(text("SELECT 1")).scalar_one() == 1

    def execute(self, sql, params=None):
        with self.transaction() as conn:
            if isinstance(params, (tuple, list)):
                result = conn.exec_driver_sql(sql, params)
            else:
                result = conn.execute(text(sql), params)
            return [dict(row) for row in result.mappings()] if result.returns_rows else []

    def executemany(self, sql, data):
        if not data:
            return 0
        with self.transaction() as conn:
            if isinstance(data[0], tuple):
                return conn.exec_driver_sql(sql, data).rowcount
            return conn.execute(text(sql), data).rowcount

    @staticmethod
    def _alert_records(alerts, *, sandbox=None):
        records = []
        for alert in alerts:
            hash_input = f"{alert.get('lon')}|{alert.get('lat')}|{alert.get('alert_date')}|{alert.get('area_ha')}"
            digest = alert.get("hash_integridade") or hashlib.sha256(hash_input.encode()).hexdigest()[:16]
            source = alert.get("fonte")
            source_is_sandbox = _sandbox_source(source)
            if sandbox is False and source_is_sandbox:
                raise ValueError("Lote real contém alertas simulados")
            records.append({
                "id": alert.get("id", f"ALT-{datetime.now().year}-{len(records):06d}"),
                "alert_date": alert.get("alert_date"),
                "lon": float(alert.get("lon", 0)),
                "lat": float(alert.get("lat", 0)),
                "area_ha": float(alert.get("area_ha", 0)),
                "tipo_pressao": alert.get("tipo_pressao"),
                "estado": alert.get("estado"),
                "municipio": alert.get("municipio"),
                "overlap_ti": alert.get("overlap_ti"),
                "overlap_uc": alert.get("overlap_uc"),
                "risk_score": float(alert.get("risk_score", 0)),
                "nivel_risco": alert.get("nivel_risco"),
                "biome": alert.get("biome", "Amazônia"),
                "hash_integridade": digest,
                "fonte": source,
                "is_sandbox": source_is_sandbox if sandbox is None else sandbox,
            })
        return records

    @staticmethod
    def _persist_alert_records(conn, records, provenance_id):
        for record in records:
            record["provenance_id"] = provenance_id
        total = 0
        for index in range(0, len(records), 500):
            total += conn.execute(INSERT_ALERTS, records[index:index + 500]).rowcount
        return total

    @staticmethod
    def _create_provenance(conn, source, endpoint, data_hash, metadata, *, sandbox):
        return conn.execute(INSERT_PROVENANCE, {
            "source": source,
            "endpoint": endpoint,
            "data_hash": data_hash,
            "metadata": json.dumps(metadata, ensure_ascii=False, default=str),
            "is_sandbox": sandbox,
        }).scalar_one()

    def bulk_insert_alerts(self, alerts, provenance_id: int | None = None) -> int:
        records = self._alert_records(alerts)
        if not records:
            return 0
        with self.transaction() as conn:
            return self._persist_alert_records(conn, records, provenance_id if provenance_id and provenance_id > 0 else None)

    def insert_provenance(self, source, endpoint, data_hash, metadata) -> int:
        with self.transaction() as conn:
            return self._create_provenance(
                conn, source, endpoint, data_hash, metadata, sandbox=_sandbox_source(source)
            )

    def save_ingestion(self, alerts, source, endpoint, data_hash, metadata, *, sandbox=False) -> int:
        if _sandbox_source(source) and not sandbox:
            raise ValueError("A proveniência simulada deve ser gravada em modo sandbox")
        records = self._alert_records(alerts, sandbox=sandbox)
        if not records:
            return 0
        with self.transaction() as conn:
            provenance_id = self._create_provenance(
                conn, source, endpoint, data_hash, metadata, sandbox=sandbox
            )
            inserted = self._persist_alert_records(conn, records, provenance_id)
            if not inserted:
                conn.execute(text("DELETE FROM data_provenance WHERE id = :id"), {"id": provenance_id})
        logger.info("DB: %d alertas inseridos (sandbox=%s)", inserted, sandbox)
        return inserted

    def get_alerts_summary(self, days=30, *, sandbox=False) -> dict:
        return self.execute(
            """SELECT COUNT(*) AS total, COALESCE(SUM(area_ha), 0) AS area_ha,
                      COALESCE(AVG(risk_score), 0) AS avg_risk,
                      COUNT(CASE WHEN nivel_risco = 'CRÍTICO' THEN 1 END) AS criticos,
                      COUNT(overlap_ti) AS em_ti, COUNT(overlap_uc) AS em_uc
               FROM deforestation_alerts WHERE is_sandbox = :sandbox AND alert_date >= :cutoff""",
            {"cutoff": _cutoff(days), "sandbox": sandbox},
        )[0]

    def get_completed_ingestion_days(self, source) -> int:
        rows = self.execute(
            "SELECT max_completed_days_back FROM ingestion_status WHERE source = :source",
            {"source": source},
        )
        return rows[0]["max_completed_days_back"] if rows else 0

    def record_ingestion_status(self, source, started_at, status, last_success_at=None, *, days_back=0):
        self.execute(
            """INSERT INTO ingestion_status
                   (source, attempted_at, status, last_success_at, max_completed_days_back)
               VALUES (:source, :started_at, :status, :last_success_at, :completed_days)
               ON CONFLICT (source) DO UPDATE SET
                   attempted_at = CASE WHEN excluded.attempted_at >= ingestion_status.attempted_at
                       THEN excluded.attempted_at ELSE ingestion_status.attempted_at END,
                   status = CASE WHEN excluded.attempted_at >= ingestion_status.attempted_at
                       THEN excluded.status ELSE ingestion_status.status END,
                   last_success_at = CASE WHEN excluded.last_success_at IS NOT NULL AND
                       (ingestion_status.last_success_at IS NULL OR
                        excluded.last_success_at > ingestion_status.last_success_at)
                       THEN excluded.last_success_at ELSE ingestion_status.last_success_at END,
                   max_completed_days_back = CASE
                       WHEN excluded.max_completed_days_back > ingestion_status.max_completed_days_back
                       THEN excluded.max_completed_days_back ELSE ingestion_status.max_completed_days_back END""",
            dict(source=source, started_at=started_at, status=status, last_success_at=last_success_at,
                 completed_days=days_back if status == "completed" else 0),
        )

    def get_dashboard_alerts(self, source, start, end, limit=200):
        with self.transaction() as conn:
            alerts = conn.execute(text("""
                SELECT id, alert_date, municipio, estado, tipo_pressao, area_ha,
                       lat, lon, nivel_risco, COUNT(*) OVER () AS total
                FROM deforestation_alerts
                WHERE is_sandbox = FALSE AND fonte = :source AND alert_date BETWEEN :start AND :end
                ORDER BY alert_date DESC, id
                LIMIT :limit
            """), dict(source=source, start=start, end=end, limit=limit)).mappings().all()
            update = conn.execute(text("""
                SELECT attempted_at, status, last_success_at FROM ingestion_status WHERE source = :source
            """), {"source": source}).mappings().one_or_none()
        return {
            "total": alerts[0]["total"] if alerts else 0,
            "alerts": [{k: v for k, v in alert.items() if k != "total"} for alert in alerts],
            "update": dict(update) if update is not None else None,
        }

    def get_top_alerts(self, n=20, nivel="CRÍTICO", *, sandbox=False) -> list[dict]:
        return self.execute(
            """SELECT id, alert_date, lon, lat, area_ha, tipo_pressao, estado,
                      overlap_ti, overlap_uc, risk_score, hash_integridade, fonte
               FROM deforestation_alerts WHERE is_sandbox = :sandbox AND nivel_risco = :nivel
               ORDER BY area_ha DESC, id LIMIT :n""",
            {"n": n, "nivel": nivel, "sandbox": sandbox},
        )

    def get_alerts_for_report(self, days: int | None = None, *, sandbox=False, limit: int | None = None) -> list[dict]:
        query = """SELECT a.id, a.alert_date, a.lon, a.lat, a.area_ha, a.tipo_pressao, a.estado,
                          a.municipio, a.overlap_ti, a.overlap_uc, a.risk_score, a.nivel_risco,
                          a.biome, a.hash_integridade, a.fonte, p.metadata AS provenance_metadata
                   FROM deforestation_alerts a LEFT JOIN data_provenance p ON a.provenance_id = p.id
                   WHERE a.is_sandbox = :sandbox"""
        params = {"sandbox": sandbox}
        if days is not None:
            query += " AND a.alert_date >= :cutoff"
            params["cutoff"] = _cutoff(days)
        query += " ORDER BY a.alert_date DESC, a.id"
        if limit is not None:
            query += " LIMIT :limit"
            params["limit"] = limit
        rows = self.execute(query, params)
        for row in rows:
            encoded_metadata = row.pop("provenance_metadata")
            if not encoded_metadata:
                continue
            try:
                metadata = json.loads(encoded_metadata)
            except json.JSONDecodeError:
                continue
            if isinstance(metadata, dict) and metadata.get("metodo_overlap"):
                row["metodo_overlap"] = metadata["metodo_overlap"]
        return rows

    def save_fractal_metrics(self, m: dict):
        regime = m.get("regime") or {}
        self.execute(
            """INSERT INTO fractal_metrics
               (series_name, hurst_rs, hurst_dfa, hurst_final, regime, strategy,
                r2_model, r2_baseline, skill_score, n_samples, horizon)
               VALUES (:series_name, :hurst_rs, :hurst_dfa, :hurst_final, :regime, :strategy,
                       :r2_model, :r2_baseline, :skill_score, :n_samples, :horizon)""",
            {
                "series_name": m.get("series_name", "?"),
                "hurst_rs": m.get("H_rs"), "hurst_dfa": m.get("H_dfa"), "hurst_final": m.get("H_mean"),
                "regime": regime.get("regime"), "strategy": regime.get("strategy"),
                "r2_model": m.get("r2_model"), "r2_baseline": m.get("r2_baseline"),
                "skill_score": m.get("skill_score"), "n_samples": m.get("n_samples"), "horizon": m.get("horizon"),
            },
        )

    @staticmethod
    def _save_field_record(conn, table, values) -> bool:
        columns = ", ".join(FIELD_COLUMNS[table])
        parameters = ", ".join(f":{column}" for column in FIELD_COLUMNS[table])
        inserted = conn.execute(text(
            f"INSERT INTO {table} ({columns}) VALUES ({parameters}) ON CONFLICT (id) DO NOTHING RETURNING id"
        ), {**values, "received_at": datetime.now(timezone.utc).isoformat()}).scalar_one_or_none()
        if inserted is not None:
            return True
        existing = dict(conn.execute(text(
            f"SELECT {columns} FROM {table} WHERE id = :id"
        ), {"id": values["id"]}).mappings().one())
        if "content" in existing:
            existing["content"] = bytes(existing["content"])
        if any(existing[key] != value for key, value in values.items()):
            raise FieldConflict("Identificador já registrado com conteúdo diferente")
        return False

    def save_field_auto(self, id, payload_json, sha256, *, photos=None, alert_id=None) -> bool:
        with self.transaction() as conn:
            if photos:
                stmt = text("""
                    SELECT id, sha256, payload_json FROM field_photos
                    WHERE id IN :ids AND content IS NOT NULL
                """).bindparams(bindparam("ids", expanding=True))
                rows = conn.execute(stmt, {"ids": list(photos)}).mappings().all()
                if len(rows) != len(photos) or any(
                    row["sha256"] != photos[row["id"]] or json.loads(row["payload_json"]).get("alert_id") != alert_id
                    for row in rows
                ):
                    raise FieldConflict("Fotos vinculadas ausentes ou divergentes")
            return self._save_field_record(conn, "field_autos", {
                "id": id, "payload_json": payload_json, "sha256": sha256,
            })

    def save_field_photo(self, id, payload_json, sha256, content, content_type) -> bool:
        with self.transaction() as conn:
            return self._save_field_record(conn, "field_photos", {
                "id": id, "payload_json": payload_json, "sha256": sha256,
                "content": content, "content_type": content_type,
            })

    def get_field_auto(self, id) -> dict | None:
        rows = self.execute("SELECT * FROM field_autos WHERE id = :id", {"id": id})
        return rows[0] if rows else None

    def get_field_photo(self, id) -> dict | None:
        rows = self.execute("SELECT * FROM field_photos WHERE id = :id", {"id": id})
        if not rows:
            return None
        row = rows[0]
        row["content"] = bytes(row["content"])
        return row


db = DatabaseManager()
