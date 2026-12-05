"""
deter_real.py — Conector de Dados Reais DETER/PRODES
GAIA · Projeto TheTRIBE

Busca dados reais do INPE via:
  1. TerraBrasilis WFS (DETER — alertas em tempo quase-real)
  2. TerraBrasilis WFS (PRODES — desmatamento anual confirmado)
  3. Cache local em SQLite para não depender de rede em cada run

Sem autenticação, sem API key — dados públicos do governo brasileiro.
"""

import os
import sys
import hashlib
import json
import sqlite3
import math
import urllib.request
import urllib.parse
from datetime import datetime, timedelta
from typing import List, Dict, Optional

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from config.settings import logger

# ── Endpoints públicos INPE ───────────────────────────────────────────
DETER_WFS    = "https://terrabrasilis.dpi.inpe.br/geoserver/deter-amz/ows"
PRODES_WFS   = "https://terrabrasilis.dpi.inpe.br/geoserver/prodes-amazon-nb/ows"
CACHE_PATH   = os.getenv("DETER_CACHE", "/tmp/gaia_deter_cache.db")
TIMEOUT      = int(os.getenv("DETER_TIMEOUT", "45"))

# Terras Indígenas para cruzamento
TERRAS_INDIGENAS = [
    {"nome":"Yanomami",          "bbox":(-65.5, 0.5,  -61.0, 4.5)},
    {"nome":"Kayapó",            "bbox":(-55.0,-8.5,  -51.5,-4.0)},
    {"nome":"Arariboia",         "bbox":(-46.5,-4.8,  -44.5,-3.5)},
    {"nome":"Uru-Eu-Wau-Wau",   "bbox":(-64.0,-11.5, -61.5,-8.5)},
    {"nome":"Ituna/Itatá",       "bbox":(-53.5,-3.5,  -52.0,-2.0)},
    {"nome":"Trincheira Bacajá", "bbox":(-53.0,-5.0,  -50.5,-2.5)},
    {"nome":"Alto Rio Guamá",    "bbox":(-47.5,-2.5,  -46.0,-1.5)},
]

UCS = [
    {"nome":"APA Triunfo do Xingu",  "bbox":(-53.5,-6.5,-51.0,-4.5)},
    {"nome":"Floresta Est. do Paru", "bbox":(-56.0,-2.0,-53.0, 1.5)},
    {"nome":"APA Tapajós",           "bbox":(-57.5,-5.5,-54.5,-2.5)},
    {"nome":"RESEX Médio Juruá",     "bbox":(-67.0,-5.5,-65.0,-4.0)},
]


# ── Cache SQLite ──────────────────────────────────────────────────────

def _init_cache():
    conn = sqlite3.connect(CACHE_PATH)
    conn.execute("""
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
            cached_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_date ON deter_cache(alert_date)")
    conn.commit()
    conn.close()


def _cache_count() -> int:
    try:
        conn = sqlite3.connect(CACHE_PATH)
        n = conn.execute("SELECT COUNT(*) FROM deter_cache").fetchone()[0]
        conn.close()
        return n
    except Exception:
        return 0


def _load_from_cache(days_back: int = 730) -> List[Dict]:
    try:
        cutoff = (datetime.now() - timedelta(days=days_back)).strftime("%Y-%m-%d")
        conn = sqlite3.connect(CACHE_PATH)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM deter_cache WHERE alert_date >= ? ORDER BY alert_date",
            (cutoff,)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.warning(f"Cache read error: {e}")
        return []


def _save_to_cache(alertas: List[Dict]):
    try:
        conn = sqlite3.connect(CACHE_PATH)
        conn.executemany("""
            INSERT OR IGNORE INTO deter_cache
            (id, alert_date, lat, lon, area_ha, tipo_pressao, estado,
             overlap_ti, overlap_uc, risk_score, nivel_risco, fonte,
             hash_integridade, cached_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, [(
            a["id"], a["alert_date"],
            a["lat"], a["lon"], a["area_ha"],
            a.get("tipo_pressao",""), a.get("estado",""),
            a.get("overlap_ti"), a.get("overlap_uc"),
            a.get("risk_score", 0), a.get("nivel_risco",""),
            a.get("fonte",""), a.get("hash_integridade",""),
            datetime.now().isoformat()
        ) for a in alertas])
        conn.commit()
        conn.close()
        logger.info(f"Cache: {len(alertas)} alertas salvos em {CACHE_PATH}")
    except Exception as e:
        logger.warning(f"Cache write error: {e}")


# ── Helpers ───────────────────────────────────────────────────────────

def _check_ti(lon: float, lat: float) -> Optional[str]:
    for ti in TERRAS_INDIGENAS:
        b = ti["bbox"]
        if b[0] <= lon <= b[2] and b[1] <= lat <= b[3]:
            return ti["nome"]
    return None


def _check_uc(lon: float, lat: float) -> Optional[str]:
    for uc in UCS:
        b = uc["bbox"]
        if b[0] <= lon <= b[2] and b[1] <= lat <= b[3]:
            return uc["nome"]
    return None


def _nivel(score: float) -> str:
    if score >= 0.75: return "CRÍTICO"
    if score >= 0.55: return "ALTO"
    if score >= 0.35: return "MÉDIO"
    return "BAIXO"


def _risk_score(area_ha: float, ti: Optional[str], uc: Optional[str]) -> float:
    s = min(area_ha / 10000, 0.30)
    if ti: s += 0.45
    if uc: s += 0.25
    return float(min(s, 1.0))


def _parse_geojson_features(features: list, fonte: str) -> List[Dict]:
    """Converte features GeoJSON do DETER/PRODES em formato EnvMon"""
    alertas = []
    for feat in features:
        try:
            props = feat.get("properties", {})
            geom  = feat.get("geometry", {})

            # Centroide do polígono
            coords = geom.get("coordinates", [])
            gtype  = geom.get("type", "")

            if gtype == "MultiPolygon" and coords:
                flat = [pt for ring in coords[0] for pt in ring[0]]
            elif gtype == "Polygon" and coords:
                flat = coords[0]
            elif gtype == "Point" and coords:
                flat = [coords]
            else:
                continue

            if not flat:
                continue

            lons_pts = [p[0] for p in flat if len(p) >= 2]
            lats_pts = [p[1] for p in flat if len(p) >= 2]
            if not lons_pts:
                continue

            lon = float(sum(lons_pts) / len(lons_pts))
            lat = float(sum(lats_pts) / len(lats_pts))

            # Área
            area = float(
                props.get("area_ha",
                props.get("areakm2",
                props.get("area_km2",
                props.get("areakm", 0)))) or 0
            )
            # PRODES reporta em km², converter
            if "km" in str(props.get("source_info","")).lower() or area < 1:
                area *= 100

            # Data
            date_raw = str(
                props.get("view_date",
                props.get("date",
                props.get("year", "")))
            )[:10]
            if not date_raw or date_raw == "":
                continue

            # Tipo
            tipo = str(props.get("classname",
                       props.get("class_name",
                       props.get("tipo", "deforestation"))))

            estado = str(props.get("state",
                         props.get("uf",
                         props.get("estado", ""))))

            ti = _check_ti(lon, lat)
            uc = _check_uc(lon, lat)
            rs = _risk_score(area, ti, uc)

            rec = f"{lon:.4f}|{lat:.4f}|{date_raw}|{area:.1f}"
            h   = hashlib.sha256(rec.encode()).hexdigest()[:16]

            alerta_id = str(props.get("gid",
                            props.get("fid",
                            props.get("id", f"{fonte}-{len(alertas):06d}"))))

            alertas.append({
                "id":              alerta_id,
                "alert_date":      date_raw,
                "lat":             round(lat, 5),
                "lon":             round(lon, 5),
                "area_ha":         round(area, 2),
                "tipo_pressao":    tipo,
                "estado":          estado,
                "municipio":       str(props.get("municipality",
                                        props.get("municipio", ""))),
                "overlap_ti":      ti,
                "overlap_uc":      uc,
                "risk_score":      round(rs, 3),
                "nivel_risco":     _nivel(rs),
                "biome":           "Amazônia",
                "fonte":           fonte,
                "hash_integridade": h,
            })
        except Exception as e:
            logger.debug(f"Feature parse error: {e}")
            continue

    return alertas


# ── Busca WFS ─────────────────────────────────────────────────────────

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
    }
    url = base_url + "?" + urllib.parse.urlencode(params)
    logger.info(f"WFS: {typename} ({cql_filter[:60]}...)")

    try:
        req  = urllib.request.Request(
            url,
            headers={"User-Agent": "GAIA-EnvMon/2.0 (IBAMA monitoring; TheTRIBE)"}
        )
        resp = urllib.request.urlopen(req, timeout=TIMEOUT)
        raw  = resp.read().decode("utf-8")
        data = json.loads(raw)
        feats = data.get("features", [])
        logger.info(f"  WFS retornou {len(feats)} features")
        return feats
    except Exception as e:
        logger.error(f"  WFS error: {e}")
        return []


# ══════════════════════════════════════════════════════════════════════
# INTERFACE PÚBLICA
# ══════════════════════════════════════════════════════════════════════

def load_deter_real(days_back: int = 730,
                    use_cache: bool = True,
                    force_refresh: bool = False) -> List[Dict]:
    """
    Carrega dados reais do DETER (TerraBrasilis WFS).
    days_back: quantos dias para trás buscar (default 2 anos)
    use_cache: usar cache local SQLite
    force_refresh: ignorar cache e buscar do INPE

    Para o engine de predição, recomenda-se days_back=730 (2 anos)
    para ter série histórica suficiente para calibrar o Hurst espacial.
    """
    _init_cache()

    # Tentar cache primeiro
    if use_cache and not force_refresh:
        cached = _load_from_cache(days_back)
        if len(cached) >= 100:
            logger.info(f"DETER cache: {len(cached)} alertas (últimos {days_back} dias)")
            return cached
        logger.info("Cache insuficiente — buscando do INPE...")

    cutoff = (datetime.now() - timedelta(days=days_back)).strftime("%Y-%m-%d")
    alertas: List[Dict] = []

    # ── DETER (alertas em tempo quase-real) ───────────────────────────
    feats_deter = _fetch_wfs(
        DETER_WFS,
        "deter-amz:deter_public",
        f"view_date >= '{cutoff}'",
        max_features=15000,
    )
    if feats_deter:
        parsed = _parse_geojson_features(feats_deter, "DETER-AMZ/INPE")
        alertas.extend(parsed)
        logger.info(f"DETER: {len(parsed)} alertas parseados")

    # ── PRODES (desmatamento anual confirmado) ────────────────────────
    ano_corte = int(cutoff[:4])
    feats_prodes = _fetch_wfs(
        PRODES_WFS,
        "prodes-amazon-nb:yearly_deforestation_biome",
        f"year >= {ano_corte}",
        max_features=10000,
    )
    if feats_prodes:
        parsed_p = _parse_geojson_features(feats_prodes, "PRODES/INPE")
        alertas.extend(parsed_p)
        logger.info(f"PRODES: {len(parsed_p)} registros parseados")

    # Deduplicar por ID
    seen = set()
    alertas_dedup = []
    for a in alertas:
        if a["id"] not in seen:
            seen.add(a["id"])
            alertas_dedup.append(a)

    logger.info(f"Total real: {len(alertas_dedup)} alertas únicos")

    # Salvar no cache
    if alertas_dedup:
        _save_to_cache(alertas_dedup)

    # Se não conseguiu nada, avisar claramente
    if not alertas_dedup:
        logger.warning(
            "DETER/PRODES inacessíveis — WFS do TerraBrasilis não respondeu.\n"
            "Possíveis causas:\n"
            "  1. Rede do Cloud Run não tem saída para terrabrasilis.dpi.inpe.br\n"
            "  2. INPE WFS temporariamente fora do ar (verificar status)\n"
            "  3. CQL_FILTER rejeitado pela versão do GeoServer\n"
            "Solução imediata: habilitar saída VPC no Cloud Run ou usar cache."
        )

    return alertas_dedup


def load_deter_for_forecast(n_months: int = 24) -> List[Dict]:
    """
    Wrapper específico para o engine de predição.
    Busca N meses de dados históricos do DETER.
    """
    days = n_months * 30
    logger.info(f"Carregando {n_months} meses de dados reais do DETER...")
    alertas = load_deter_real(days_back=days, use_cache=True)

    if not alertas:
        logger.warning("Sem dados reais — engine não pode rodar sem série histórica")
        return []

    # Filtrar só alertas com data válida (necessário para análise temporal)
    validos = [a for a in alertas if a.get("alert_date") and len(a["alert_date"]) == 10]
    logger.info(f"  {len(validos)} alertas com data válida para análise")
    return validos


def status_cache() -> Dict:
    """Retorna status do cache local"""
    _init_cache()
    try:
        conn = sqlite3.connect(CACHE_PATH)
        n    = conn.execute("SELECT COUNT(*) FROM deter_cache").fetchone()[0]
        dmin = conn.execute("SELECT MIN(alert_date) FROM deter_cache").fetchone()[0]
        dmax = conn.execute("SELECT MAX(alert_date) FROM deter_cache").fetchone()[0]
        ti   = conn.execute(
            "SELECT COUNT(*) FROM deter_cache WHERE overlap_ti IS NOT NULL"
        ).fetchone()[0]
        conn.close()
        return {
            "total_alertas": n,
            "periodo":       f"{dmin} → {dmax}",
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
        from fastapi import HTTPException, BackgroundTasks

        @app.get("/api/deter/status")
        def deter_status():
            """Status do cache DETER local e conectividade com INPE"""
            return status_cache()

        @app.post("/api/deter/refresh")
        async def deter_refresh(background_tasks: BackgroundTasks,
                                days_back: int = 730):
            """
            Atualiza cache DETER buscando dados reais do INPE.
            Roda em background — pode levar 30-60s.
            """
            def _run():
                alertas = load_deter_real(
                    days_back=days_back,
                    use_cache=False,
                    force_refresh=True
                )
                logger.info(f"DETER refresh: {len(alertas)} alertas atualizados")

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
