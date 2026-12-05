"""src/database.py — Abstração SQLite / Cloud SQL PostgreSQL"""
import os, sys, sqlite3, hashlib, json
from datetime import datetime
from contextlib import contextmanager
from typing import List, Dict, Optional

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path: sys.path.insert(0, _p)

try:
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import QueuePool
    HAS_SA = True
except ImportError:
    HAS_SA = False

from config.settings import config, logger, IS_GCP

SCHEMA = """
CREATE TABLE IF NOT EXISTS data_provenance (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT NOT NULL,
    endpoint   TEXT,
    data_hash  TEXT NOT NULL,
    metadata   TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    verified   INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS deforestation_alerts (
    id               TEXT PRIMARY KEY,
    alert_date       TEXT NOT NULL,
    lon              REAL NOT NULL,
    lat              REAL NOT NULL,
    area_ha          REAL NOT NULL,
    tipo_pressao     TEXT,
    estado           TEXT,
    municipio        TEXT,
    overlap_ti       TEXT,
    overlap_uc       TEXT,
    risk_score       REAL DEFAULT 0,
    nivel_risco      TEXT,
    biome            TEXT DEFAULT 'Amazônia',
    provenance_id    INTEGER REFERENCES data_provenance(id),
    hash_integridade TEXT,
    fonte            TEXT,
    created_at       TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_alerts_date  ON deforestation_alerts(alert_date);
CREATE INDEX IF NOT EXISTS idx_alerts_risk  ON deforestation_alerts(risk_score DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_ti    ON deforestation_alerts(overlap_ti);
CREATE TABLE IF NOT EXISTS fractal_metrics (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    series_name TEXT NOT NULL,
    computed_at TEXT DEFAULT (datetime('now')),
    hurst_rs    REAL, hurst_dfa REAL, hurst_final REAL,
    regime TEXT, strategy TEXT,
    r2_model REAL, r2_baseline REAL, skill_score REAL,
    n_samples INTEGER, horizon INTEGER
);
"""

class DatabaseManager:
    def __init__(self):
        self._use_pg = config.db.use_postgres and HAS_SA
        if self._use_pg:
            self._engine = create_engine(
                config.db.postgres_url,
                poolclass=QueuePool, pool_size=5, max_overflow=10,
                pool_timeout=30, pool_recycle=1800,
                connect_args={"connect_timeout": 10},
            )
            with self._engine.begin() as conn:
                schema_pg = SCHEMA.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY").replace("datetime('now')", "NOW()")
                for stmt in schema_pg.split(";"):
                    s = stmt.strip()
                    if s: conn.execute(text(s))
            logger.info(f"DB: PostgreSQL @ {config.db.db_host}")
        else:
            self._path = config.db.sqlite_path
            conn = sqlite3.connect(self._path)
            conn.executescript(SCHEMA)
            conn.commit(); conn.close()
            logger.info(f"DB: SQLite @ {self._path}")

    @contextmanager
    def get_connection(self):
        if self._use_pg:
            with self._engine.connect() as conn:
                yield conn; conn.commit()
        else:
            conn = sqlite3.connect(self._path, timeout=15)
            conn.row_factory = sqlite3.Row
            try:
                yield conn; conn.commit()
            except:
                conn.rollback(); raise
            finally:
                conn.close()

    def execute(self, sql, params=()):
        with self.get_connection() as conn:
            if self._use_pg:
                r = conn.execute(text(sql), params)
                return [dict(row) for row in r.mappings().all()] if r.returns_rows else []
            else:
                cur = conn.execute(sql, params)
                if cur.description:
                    cols = [d[0] for d in cur.description]
                    return [dict(zip(cols, row)) for row in cur.fetchall()]
                return []

    def executemany(self, sql, data):
        if not data: return 0
        with self.get_connection() as conn:
            if self._use_pg:
                conn.execute(text(sql), data); return len(data)
            else:
                cur = conn.executemany(sql, data); return cur.rowcount

    def bulk_insert_alerts(self, alerts: List[Dict], provenance_id: int = -1) -> int:
        tuples = []
        for a in alerts:
            rec = f"{a.get('lon')}|{a.get('lat')}|{a.get('alert_date')}|{a.get('area_ha')}"
            h = a.get("hash_integridade") or hashlib.sha256(rec.encode()).hexdigest()[:16]
            tuples.append((
                a.get("id", f"ALT-{datetime.now().year}-{len(tuples):06d}"),
                a.get("alert_date"), float(a.get("lon", 0)), float(a.get("lat", 0)),
                float(a.get("area_ha", 0)), a.get("tipo_pressao"), a.get("estado"),
                a.get("municipio"), a.get("overlap_ti"), a.get("overlap_uc"),
                float(a.get("risk_score", 0)), a.get("nivel_risco"),
                a.get("biome", "Amazônia"), provenance_id, h, a.get("fonte"),
            ))
        sql = """INSERT OR IGNORE INTO deforestation_alerts
            (id,alert_date,lon,lat,area_ha,tipo_pressao,estado,municipio,
             overlap_ti,overlap_uc,risk_score,nivel_risco,biome,provenance_id,
             hash_integridade,fonte)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
        total = 0
        for i in range(0, len(tuples), 500):
            total += self.executemany(sql, tuples[i:i+500])
        logger.info(f"DB: {total} alertas inseridos")
        return total

    def insert_provenance(self, source, endpoint, data_hash, metadata) -> int:
        rows = self.execute(
            "INSERT INTO data_provenance (source,endpoint,data_hash,metadata) VALUES (?,?,?,?) ",
            (source, endpoint, data_hash, json.dumps(metadata, default=str))
        )
        # SQLite não retorna RETURNING, busca o último
        rows2 = self.execute("SELECT last_insert_rowid() AS id")
        return rows2[0]["id"] if rows2 else -1

    def get_alerts_summary(self, days=30) -> Dict:
        rows = self.execute(
            """SELECT COUNT(*) AS total, SUM(area_ha) AS area_ha,
               AVG(risk_score) AS avg_risk,
               SUM(CASE WHEN nivel_risco='CRÍTICO' THEN 1 ELSE 0 END) AS criticos,
               SUM(CASE WHEN overlap_ti IS NOT NULL THEN 1 ELSE 0 END) AS em_ti,
               SUM(CASE WHEN overlap_uc IS NOT NULL THEN 1 ELSE 0 END) AS em_uc
               FROM deforestation_alerts
               WHERE alert_date >= date('now', ? || ' days')""",
            (f"-{days}",)
        )
        return rows[0] if rows else {}

    def get_top_alerts(self, n=20, nivel="CRÍTICO") -> List[Dict]:
        return self.execute(
            """SELECT id,alert_date,lon,lat,area_ha,tipo_pressao,estado,
               overlap_ti,overlap_uc,risk_score,hash_integridade,fonte
               FROM deforestation_alerts WHERE nivel_risco=?
               ORDER BY area_ha DESC LIMIT ?""",
            (nivel, n)
        )

    def save_fractal_metrics(self, m: Dict):
        self.execute(
            """INSERT INTO fractal_metrics
               (series_name,hurst_rs,hurst_dfa,hurst_final,regime,strategy,
                r2_model,r2_baseline,skill_score,n_samples,horizon)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (m.get("series_name","?"), m.get("H_rs"), m.get("H_dfa"), m.get("H_mean"),
             m.get("regime",{}).get("regime"), m.get("regime",{}).get("strategy"),
             m.get("r2_model"), m.get("r2_baseline"), m.get("skill_score"),
             m.get("n_samples"), m.get("horizon"))
        )

db = DatabaseManager()
