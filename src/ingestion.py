"""src/ingestion.py — Pipeline de ingestão DETER/PRODES + sandbox"""
import asyncio, hashlib, json, os, sys
from datetime import datetime, timedelta
from typing import List, Dict, Optional
import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path: sys.path.insert(0, _p)

from config.settings import config, logger, IS_GCP
from database import db

try:
    import aiohttp
    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False

PRODES_KM2 = {
    2000:18226,2001:18165,2002:21651,2003:25396,2004:27772,2005:19014,
    2006:14286,2007:11651,2008:12911,2009:7464, 2010:7000, 2011:6418,
    2012:4571, 2013:5891, 2014:5012, 2015:6207, 2016:7893, 2017:6947,
    2018:7536, 2019:10129,2020:10851,2021:13235,2022:11568,2023:11568,
}

TERRAS_INDIGENAS = [
    {"nome":"Yanomami",        "bbox":(-65.5,0.5,  -61.0,4.5),  "homologada":True},
    {"nome":"Kayapó",          "bbox":(-55.0,-8.5, -51.5,-4.0), "homologada":True},
    {"nome":"Arariboia",       "bbox":(-46.5,-4.8, -44.5,-3.5), "homologada":True},
    {"nome":"Uru-Eu-Wau-Wau",  "bbox":(-64.0,-11.5,-61.5,-8.5), "homologada":True},
    {"nome":"Ituna/Itatá",     "bbox":(-53.5,-3.5, -52.0,-2.0), "homologada":False},
    {"nome":"Trincheira Bacajá","bbox":(-53.0,-5.0,-50.5,-2.5), "homologada":True},
]
UCS = [
    {"nome":"APA Triunfo do Xingu",  "bbox":(-53.5,-6.5,-51.0,-4.5)},
    {"nome":"Floresta Est. do Paru", "bbox":(-56.0,-2.0,-53.0, 1.5)},
    {"nome":"APA Tapajós",           "bbox":(-57.5,-5.5,-54.5,-2.5)},
    {"nome":"RESEX Médio Juruá",     "bbox":(-67.0,-5.5,-65.0,-4.0)},
]
PRESSURE_AXES = [
    {"lon":(-56.0,-54.5),"lat":(-8.0,-3.0), "w":0.30,"tipo":"agro_ilegal",   "estado":"PA"},
    {"lon":(-52.5,-50.5),"lat":(-7.5,-4.5), "w":0.25,"tipo":"grilagem_agro", "estado":"PA"},
    {"lon":(-64.5,-62.0),"lat":(-8.5,-5.5), "w":0.20,"tipo":"garimpo_madeira","estado":"AM/RO"},
    {"lon":(-47.0,-44.5),"lat":(-5.5,-3.0), "w":0.15,"tipo":"soja_ilegal",   "estado":"MA"},
    {"lon":(-57.0,-54.0),"lat":(-11.5,-9.0),"w":0.10,"tipo":"agro_ilegal",   "estado":"MT"},
]

def _check_ti(lon, lat):
    for ti in TERRAS_INDIGENAS:
        b = ti["bbox"]
        if b[0]<=lon<=b[2] and b[1]<=lat<=b[3]: return ti["nome"]
    return None

def _check_uc(lon, lat):
    for uc in UCS:
        b = uc["bbox"]
        if b[0]<=lon<=b[2] and b[1]<=lat<=b[3]: return uc["nome"]
    return None

def _risk(area_ha, ti, uc, tipo, month, rng):
    s = float(rng.uniform(0.1, 0.25))
    if ti:
        ti_obj = next((t for t in TERRAS_INDIGENAS if t["nome"]==ti), None)
        s += 0.40 if ti_obj and ti_obj["homologada"] else 0.25
    if uc: s += 0.30
    if area_ha > 500: s += 0.20
    elif area_ha > 100: s += 0.10
    if month in (6,7,8,9,10): s += 0.10
    if tipo in ("grilagem_agro","agro_ilegal"): s += 0.15
    return float(min(s, 1.0))

def _nivel(score):
    if score >= 0.75: return "CRÍTICO"
    if score >= 0.55: return "ALTO"
    if score >= 0.35: return "MÉDIO"
    return "BAIXO"

def generate_sandbox_alerts(n=500, year=2023, seed=42) -> List[Dict]:
    rng = np.random.default_rng(seed)
    ws = [a["w"] for a in PRESSURE_AXES]
    month_w = np.array([0.03,0.03,0.04,0.06,0.09,0.14,0.15,0.14,0.13,0.10,0.05,0.04])
    month_w /= month_w.sum()
    base = datetime(year, 1, 1)
    alerts = []
    for i in range(n):
        ax  = PRESSURE_AXES[rng.choice(len(PRESSURE_AXES), p=ws)]
        lon = float(np.clip(rng.uniform(*ax["lon"]) + rng.normal(0,0.3), -75, -44))
        lat = float(np.clip(rng.uniform(*ax["lat"]) + rng.normal(0,0.2), -18,  5))
        month = int(rng.choice(12, p=month_w)) + 1
        date  = base.replace(month=month, day=int(rng.integers(1,28))).strftime("%Y-%m-%d")
        area  = float(np.clip(rng.lognormal(
            3.0 if ax["tipo"]=="garimpo_madeira" else 5.5, 0.9), 1, 5000))
        ti    = _check_ti(lon, lat)
        uc    = _check_uc(lon, lat)
        risk  = _risk(area, ti, uc, ax["tipo"], month, rng)
        rec   = f"{lon:.6f}|{lat:.6f}|{date}|{area:.2f}"
        h     = hashlib.sha256(rec.encode()).hexdigest()[:16]
        alerts.append({
            "id":f"ALT-{year}-{i+1:05d}","alert_date":date,
            "lon":round(lon,6),"lat":round(lat,6),"area_ha":round(area,2),
            "tipo_pressao":ax["tipo"],"estado":ax["estado"],"municipio":None,
            "overlap_ti":ti,"overlap_uc":uc,"risk_score":round(risk,3),
            "nivel_risco":_nivel(risk),"biome":"Amazônia",
            "hash_integridade":h,"fonte":"sandbox/synthetic",
        })
    logger.info(f"Gerados {n} alertas sintéticos")
    return alerts

async def _fetch_deter(days_back=7) -> List[Dict]:
    cutoff = (datetime.now()-timedelta(days=days_back)).strftime("%Y-%m-%d")
    url    = f"{config.api.inpe_base_url}/geoserver/deter-amz/ows"
    params = {"service":"WFS","version":"1.0.0","request":"GetFeature",
              "typeName":config.api.deter_layer,"outputFormat":"application/json",
              "CQL_FILTER":f"view_date >= '{cutoff}'","maxFeatures":10000}
    async with aiohttp.ClientSession() as sess:
        async with sess.get(url, params=params,
                            timeout=aiohttp.ClientTimeout(total=config.api.request_timeout)) as resp:
            if resp.status != 200: return []
            data = await resp.json(content_type=None)
    alerts = []
    for feat in data.get("features", []):
        props = feat.get("properties", {})
        geom  = feat.get("geometry", {})
        coords = geom.get("coordinates", [])
        if coords and geom.get("type") == "MultiPolygon":
            flat = [c for ring in coords[0] for c in ring[0]]
        elif coords and geom.get("type") == "Polygon":
            flat = coords[0]
        else: flat = []
        lon = float(np.mean([p[0] for p in flat])) if flat else 0.0
        lat = float(np.mean([p[1] for p in flat])) if flat else 0.0
        area  = float(props.get("area_ha", props.get("areakm", 0)) or 0)
        date  = str(props.get("view_date", ""))[:10]
        month = int(date[5:7]) if len(date) >= 7 else 6
        ti    = _check_ti(lon, lat)
        uc    = _check_uc(lon, lat)
        risk  = _risk(area, ti, uc, str(props.get("classname","")), month, np.random.default_rng())
        rec   = f"{lon:.6f}|{lat:.6f}|{date}|{area:.2f}"
        h     = hashlib.sha256(rec.encode()).hexdigest()[:16]
        alerts.append({
            "id":str(props.get("gid", f"DETER-{len(alerts):06d}")),
            "alert_date":date,"lon":round(lon,6),"lat":round(lat,6),
            "area_ha":round(area,2),"tipo_pressao":str(props.get("classname","")),
            "estado":str(props.get("state","")),"municipio":str(props.get("municipality","")),
            "overlap_ti":ti,"overlap_uc":uc,"risk_score":round(risk,3),
            "nivel_risco":_nivel(risk),"biome":"Amazônia",
            "hash_integridade":h,"fonte":"DETER-AMZ/INPE",
        })
    logger.info(f"DETER: {len(alerts)} alertas")
    return alerts

def ingest(days_back=7, sandbox=False, persist=True, n_sandbox=500) -> List[Dict]:
    if sandbox or not HAS_AIOHTTP:
        alerts = generate_sandbox_alerts(n=n_sandbox)
    else:
        try:
            alerts = asyncio.run(_fetch_deter(days_back=days_back))
            if not alerts:
                logger.warning("DETER: 0 alertas — fallback sandbox")
                alerts = generate_sandbox_alerts(n=n_sandbox)
        except Exception as e:
            logger.error(f"DETER falhou: {e} — sandbox")
            alerts = generate_sandbox_alerts(n=n_sandbox)

    if persist and alerts:
        data_hash = hashlib.sha256(
            json.dumps(sorted([a["id"] for a in alerts])).encode()
        ).hexdigest()
        prov_id = db.insert_provenance(
            source="DETER-AMZ" if not sandbox else "sandbox",
            endpoint=config.api.inpe_base_url,
            data_hash=data_hash,
            metadata={"n":len(alerts),"days_back":days_back,"ts":datetime.utcnow().isoformat()}
        )
        db.bulk_insert_alerts(alerts, provenance_id=prov_id)
    return alerts

if __name__ == "__main__":
    alerts = ingest(sandbox=True, persist=True)
    df_info = {"total":len(alerts),
               "criticos":sum(1 for a in alerts if a["nivel_risco"]=="CRÍTICO"),
               "em_ti":sum(1 for a in alerts if a["overlap_ti"]),
               "area_ha":sum(a["area_ha"] for a in alerts)}
    print(f"Ingestão: {df_info}")
