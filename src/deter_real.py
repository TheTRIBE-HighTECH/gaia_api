"""
deter_real.py — Conector de Dados Reais DETER/PRODES
GAIA · Projeto TheTRIBE

Busca dados reais do INPE via:
  1. TerraBrasilis WFS (DETER — alertas em tempo quase-real)
  2. TerraBrasilis WFS (PRODES — desmatamento anual confirmado)
  3. Cache local em SQLite para não depender de rede em cada run

Sem autenticação, sem API key — dados públicos do governo brasileiro.
"""

import argparse
import os
import sys
import json
import sqlite3
import urllib.request
import urllib.parse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from typing import List, Dict, Optional
from uuid import UUID

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from config.settings import config, logger

if __package__:
    from .ingestion import (
        DETER_SOURCE, OVERLAP_METHOD, PRODES_SOURCE, IngestionUnavailable,
        deter_url, feature_collection, parse_geojson_features, wfs_result_truncated,
    )
else:
    from ingestion import (
        DETER_SOURCE, OVERLAP_METHOD, PRODES_SOURCE, IngestionUnavailable,
        deter_url, feature_collection, parse_geojson_features, wfs_result_truncated,
    )

CACHE_PATH = os.getenv("DETER_CACHE", "/tmp/gaia_deter_cache.db")
TIMEOUT = int(os.getenv("DETER_TIMEOUT", "45"))
DETER_FEATURE_LIMIT = 5000
PRODES_PAGE_SIZE = 5000


class _WFSResultTruncated(IngestionUnavailable):
    """O WFS retornou somente parte dos registros da consulta."""


# ── Cache SQLite ──────────────────────────────────────────────────────

def _init_cache():
    # A tabela antiga também registrava consultas limitadas como completas.
    with closing(sqlite3.connect(CACHE_PATH)) as conn, conn:
        conn.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS deter_cache (
                id TEXT PRIMARY KEY,
                alert_date TEXT,
                lat REAL, lon REAL,
                area_ha REAL,
                tipo_pressao TEXT,
                estado TEXT,
                overlap_ti TEXT,
                overlap_uc TEXT,
                risk_score REAL,
                nivel_risco TEXT,
                fonte TEXT,
                hash_integridade TEXT,
                cached_at TEXT,
                metodo_overlap TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_date ON deter_cache(alert_date);
            CREATE INDEX IF NOT EXISTS idx_deter_cache_source
                ON deter_cache(fonte, cached_at, alert_date);
            CREATE TABLE IF NOT EXISTS deter_cache_complete_queries (
                source TEXT PRIMARY KEY,
                cutoff TEXT NOT NULL,
                queried_at TEXT NOT NULL
            );
        """)
        columns = {column[1] for column in conn.execute("PRAGMA table_info(deter_cache)")}
        if "metodo_overlap" not in columns:
            conn.execute("ALTER TABLE deter_cache ADD COLUMN metodo_overlap TEXT")


def _load_from_cache(source: str, cutoff: str, *, cache_key=None) -> Optional[List[Dict]]:
    today = datetime.now(timezone.utc).date().isoformat()
    with closing(sqlite3.connect(CACHE_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT alert.* FROM deter_cache_complete_queries AS query
            LEFT JOIN deter_cache AS alert
              ON alert.cached_at = query.queried_at AND alert.fonte = ?
              AND CASE WHEN length(alert.alert_date) = 4
                       THEN alert.alert_date >= substr(?, 1, 4)
                       ELSE alert.alert_date >= ? END
            WHERE query.source = ? AND query.cutoff <= ? AND substr(query.queried_at, 1, 10) = ?
            ORDER BY alert.alert_date, alert.id
        """, (source, cutoff, cutoff, cache_key or source, cutoff, today)).fetchall()
    if not rows:
        return None

    alerts = []
    for row in rows:
        if row["id"] is None:
            continue
        alert = dict(row)
        alert["id"] = alert["id"].removeprefix(f"{source}:")
        alert["metodo_overlap"] = alert["metodo_overlap"] or OVERLAP_METHOD
        alerts.append(alert)
    return alerts


def _save_to_cache(alerts: List[Dict], source: str, cutoff: str, *, cache_key=None):
    queried_at = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(CACHE_PATH)) as conn, conn:
        conn.executemany("""
            INSERT OR REPLACE INTO deter_cache
            (id, alert_date, lat, lon, area_ha, tipo_pressao, estado,
             overlap_ti, overlap_uc, risk_score, nivel_risco, fonte,
             hash_integridade, cached_at, metodo_overlap)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, [(
            f"{source}:{a['id']}", a["alert_date"],
            a["lat"], a["lon"], a["area_ha"],
            a["tipo_pressao"], a["estado"],
            a["overlap_ti"], a["overlap_uc"], a["risk_score"], a["nivel_risco"],
            a["fonte"], a["hash_integridade"], queried_at, a.get("metodo_overlap", OVERLAP_METHOD),
        ) for a in alerts])
        conn.execute("""
            INSERT OR REPLACE INTO deter_cache_complete_queries (source, cutoff, queried_at)
            VALUES (?, ?, ?)
        """, (cache_key or source, cutoff, queried_at))


# ── Busca WFS ─────────────────────────────────────────────────────────

def _read_wfs(base_url, layer, params):
    url = base_url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "GAIA-EnvMon/3.0"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
            return json.load(response)
    except (OSError, ValueError) as exc:
        raise IngestionUnavailable(f"Não foi possível consultar {layer} no TerraBrasilis.") from exc


def _fetch_wfs(base_url: str, typename: str, cql_filter: str,
               max_features: int = 10000) -> List[Dict]:
    """Busca WFS via urllib (sem requests) — zero dependência extra"""
    params = {
        "service":      "WFS",
        "version":      "1.0.0",
        "request":      "GetFeature",
        "typeName":     typename,
        "outputFormat": "application/json",
        "maxFeatures":  str(max_features),
        "CQL_FILTER":   cql_filter,
        "srsName":      "EPSG:4326",
    }
    logger.info(f"WFS: {typename} ({cql_filter[:60]}...)")
    data = _read_wfs(base_url, typename, params)
    features = feature_collection(data)
    if wfs_result_truncated(data, len(features), max_features):
        raise _WFSResultTruncated(f"Consulta WFS incompleta para {typename}.")
    return features


def _fetch_deter_range(start: date, end: date) -> List[Dict]:
    """Retorna todos os alertas disponíveis para [start, end) ou sinaliza falha."""
    if start >= end:
        return []
    filter_query = f"view_date >= '{start}' AND view_date < '{end}'"
    try:
        features = _fetch_wfs(
            deter_url(), config.api.deter_layer, filter_query, max_features=DETER_FEATURE_LIMIT,
        )
    except _WFSResultTruncated as exc:
        days = (end - start).days
        if days == 1:
            raise IngestionUnavailable(f"Consulta DETER incompleta para {start}.") from exc
        middle = start + timedelta(days=days // 2)
        return _fetch_deter_range(start, middle) + _fetch_deter_range(middle, end)
    return parse_geojson_features(features, DETER_SOURCE)


def _fetch_prodes_year(year: int) -> List[Dict]:
    url = f"{config.api.inpe_base_url}/geoserver/prodes-amazon-nb/ows"
    layer = config.api.prodes_layer
    params = {
        "service": "WFS",
        "version": "2.0.0",
        "request": "GetFeature",
        "typeNames": layer,
        "outputFormat": "application/json",
        "count": PRODES_PAGE_SIZE,
        "startIndex": 0,
        "srsName": "EPSG:4326",
        "propertyName": "geom,uuid,year,area_km,state,class_name",
    }
    alerts = []
    cursor = UUID(int=0)
    received = 0
    total = None
    while total is None or received < total:
        # startIndex faz o GeoServer usar a ordem da chave primária UUID.
        comparison = ">=" if total is None else ">"
        query = f"year = {year} AND uuid {comparison} '{cursor}'"
        for attempt in range(3):
            try:
                data = _read_wfs(url, layer, {**params, "CQL_FILTER": query})
                break
            except IngestionUnavailable as exc:
                if attempt == 2 or not isinstance(exc.__cause__, OSError):
                    raise
                params["count"] = max(1, params["count"] // 2)
                logger.warning("PRODES %d: repetindo consulta após %d registros (página de %d)",
                               year, received, params["count"])
        features = feature_collection(data)
        try:
            matched = int(data["numberMatched"])
            returned = int(data["numberReturned"])
            properties = [feature["properties"] for feature in features]
            ids = [UUID(props["uuid"]) for props in properties]
            ordered = (
                not ids
                or (ids[0] >= cursor if total is None else ids[0] > cursor)
            ) and all(first < second for first, second in zip(ids, ids[1:]))
            correct_year = all(int(props["year"]) == year for props in properties)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise IngestionUnavailable(f"Resposta PRODES inválida para {year} após {received} registros.") from exc
        if total is None:
            total = matched
        if (
            matched != total - received or returned != len(features)
            or not 0 <= returned <= min(matched, params["count"])
            or (matched > 0 and returned == 0)
            or not correct_year or not ordered
        ):
            raise IngestionUnavailable(f"Consulta PRODES incompleta para {year} após {received} registros.")
        records = parse_geojson_features(features, PRODES_SOURCE)
        if len(records) != returned:
            raise IngestionUnavailable(f"O PRODES forneceu polígonos inválidos para {year}.")
        alerts.extend(records)
        received += returned
        if ids:
            cursor = ids[-1]
        logger.info("PRODES %d: %d de %d registros recebidos", year, received, total)
    logger.info("PRODES %d: %d polígonos carregados", year, received)
    return alerts


def _load_source(source, cutoff, use_cache, force_refresh=False):
    if source == PRODES_SOURCE:
        return load_prodes_history(
            int(cutoff[:4]), datetime.now(timezone.utc).year,
            use_cache=use_cache and not force_refresh,
        )
    if use_cache and not force_refresh:
        cached = _load_from_cache(source, cutoff)
        if cached is not None:
            logger.info("Cache %s: %d alertas", source, len(cached))
            return cached

    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    alerts = _fetch_deter_range(date.fromisoformat(cutoff), tomorrow)

    _save_to_cache(alerts, source, cutoff)
    logger.info("%s: %d registros carregados", source, len(alerts))
    return alerts


# ══════════════════════════════════════════════════════════════════════
# INTERFACE PÚBLICA
# ══════════════════════════════════════════════════════════════════════

def load_prodes_history(start_year: int, end_year: int, *, use_cache: bool = True) -> List[Dict]:
    """Carrega os anos PRODES completos do intervalo inclusivo."""
    if not 2008 <= start_year <= end_year <= datetime.now(timezone.utc).year:
        raise ValueError("Informe um intervalo crescente entre 2008 e o ano atual.")
    _init_cache()
    records = []
    for year in range(start_year, end_year + 1):
        cache_key = f"{PRODES_SOURCE}:{year}"
        cutoff = f"{year}-01-01"
        alerts = _load_from_cache(PRODES_SOURCE, cutoff, cache_key=cache_key) if use_cache else None
        if alerts is None:
            alerts = _fetch_prodes_year(year)
            _save_to_cache(alerts, PRODES_SOURCE, cutoff, cache_key=cache_key)
        records.extend(alerts)
    return records


def load_deter_real(
    days_back: int = 730,
    use_cache: bool = True,
    force_refresh: bool = False,
) -> List[Dict]:
    """Carrega alertas DETER e, quando disponível, o histórico anual do PRODES."""
    _init_cache()
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=days_back)).isoformat()
    deter = _load_source(DETER_SOURCE, cutoff, use_cache, force_refresh)
    try:
        prodes = _load_source(PRODES_SOURCE, cutoff, use_cache, force_refresh)
    except IngestionUnavailable:
        if not deter:
            raise
        logger.warning("PRODES indisponível. Retornando os registros do DETER.")
        return deter
    return deter + prodes


def load_deter_for_forecast(n_months: int = 24) -> List[Dict]:
    """Busca o histórico datado do DETER para a previsão."""
    _init_cache()
    days = n_months * 30
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()
    return _load_source(DETER_SOURCE, cutoff, use_cache=True)


def status_cache() -> Dict:
    """Retorna status do cache local"""
    _init_cache()
    try:
        with closing(sqlite3.connect(CACHE_PATH)) as conn:
            n, dmin, dmax, ti = conn.execute("""
                SELECT COUNT(*), MIN(alert_date), MAX(alert_date),
                       COUNT(overlap_ti)
                FROM deter_cache AS alert
                JOIN deter_cache_complete_queries AS query
                  ON alert.fonte = query.source AND alert.cached_at = query.queried_at
                WHERE alert.fonte = ?
            """, (DETER_SOURCE,)).fetchone()
        return {
            "total_alertas": n,
            "periodo":       f"{dmin} → {dmax}" if n else None,
            "em_ti":         ti,
            "cache_path":    CACHE_PATH,
            "status":        "ok" if n >= 100 else "insuficiente",
        }
    except Exception as e:
        return {"status": "erro", "mensagem": str(e)}


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    try:
        from fastapi import BackgroundTasks, Query

        @app.get("/api/deter/status")
        def deter_status():
            """Status do cache DETER local e conectividade com INPE"""
            return status_cache()

        @app.post("/api/deter/refresh")
        async def deter_refresh(background_tasks: BackgroundTasks,
                                days_back: int = Query(730, ge=1, le=3650)):
            """
            Atualiza cache DETER buscando dados reais do INPE.
            Roda em background — pode levar 30-60s.
            """
            def _run():
                try:
                    alertas = load_deter_real(
                        days_back=days_back, use_cache=False, force_refresh=True,
                    )
                except IngestionUnavailable as exc:
                    logger.warning("Atualização do DETER indisponível: %s", exc)
                    return
                logger.info("DETER refresh: %d alertas atualizados", len(alertas))

            background_tasks.add_task(_run)
            return {
                "status":    "running",
                "days_back": days_back,
                "nota":      "Verificar /api/deter/status em 60s",
            }

        logger.info("DETERReal: endpoints em /api/deter/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# MAIN — Teste de conectividade
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Consulta o histórico de desmatamento do INPE.")
    parser.add_argument("--prodes", metavar=("ANO_INICIAL", "ANO_FINAL"), type=int, nargs=2)
    args = parser.parse_args()
    if args.prodes:
        try:
            records = load_prodes_history(*args.prodes)
        except (IngestionUnavailable, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
        print(json.dumps({"fonte": PRODES_SOURCE, "anos": args.prodes, "poligonos": len(records)}))
        raise SystemExit(0)

    os.environ.setdefault("ENV", "local")
    os.environ.setdefault("SQLITE_PATH", ":memory:")

    print("="*60)
    print("GAIA · Conector DETER Real")
    print("="*60)

    print("\n[1] Status do cache:")
    s = status_cache()
    for k, v in s.items():
        print(f"  {k}: {v}")

    print("\n[2] Buscando dados reais do INPE (últimos 180 dias)...")
    alertas = load_deter_real(days_back=180, force_refresh=True)

    if alertas:
        print(f"\n✅ {len(alertas)} alertas reais carregados")
        print(f"  Período: {min(a['alert_date'] for a in alertas)} → "
              f"{max(a['alert_date'] for a in alertas)}")
        print(f"  Em TI: {sum(1 for a in alertas if a['overlap_ti'])}")
        print(f"  Críticos: {sum(1 for a in alertas if a['nivel_risco']=='CRÍTICO')}")
        print(f"\nPrimeiros 3 alertas:")
        for a in alertas[:3]:
            ti = f" TI:{a['overlap_ti']}" if a['overlap_ti'] else ""
            print(f"  {a['alert_date']} ({a['lat']:.3f},{a['lon']:.3f}) "
                  f"{a['area_ha']:.0f}ha {a['estado']}{ti}")
    else:
        print("\n⚠ Sem dados reais — verificar conectividade com terrabrasilis.dpi.inpe.br")
        print("  No Cloud Run: garantir que a VPC permite saída para *.inpe.br")
        print("  Localmente: verificar proxy/firewall")
