"""src/ingestion.py — Pipeline de ingestão DETER/PRODES + sandbox"""
import asyncio
import hashlib
import json
import math
import os
import sys
from datetime import date, datetime, timedelta, timezone
from typing import List, Dict

import numpy as np
from pyproj import Geod
from shapely import box, make_valid, union_all
from shapely.errors import GEOSException
from shapely.geometry import shape
from shapely.geometry.polygon import orient
from sqlalchemy.exc import SQLAlchemyError

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path: sys.path.insert(0, _p)

from config.settings import config, logger

if __package__:
    from .database import db
else:
    from database import db

try:
    import aiohttp
    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False

DETER_SOURCE = "DETER-AMZ/INPE"
PRODES_SOURCE = "PRODES/INPE"
SANDBOX_SOURCE = "sandbox/synthetic"
OVERLAP_METHOD = "bbox_aproximada"
AREA_GEOD = Geod(ellps="WGS84")
DETER_FEATURE_LIMIT = 10_000
DETER_WINDOW_DAYS = 8


class IngestionUnavailable(RuntimeError):
    """A fonte não pôde confirmar o resultado da consulta."""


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
    {"nome":"Alto Rio Guamá",    "bbox":(-47.5,-2.5, -46.0,-1.5), "homologada":True},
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

def _risk(area_ha, ti, uc, tipo, month, rng=None):
    s = float(rng.uniform(0.1, 0.25)) if rng is not None else 0.175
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

def generate_sandbox_alerts(n=500, year=2023, seed=42, *, date_range=None) -> List[Dict]:
    rng = np.random.default_rng(seed)
    ws = [a["w"] for a in PRESSURE_AXES]
    month_w = np.array([0.03,0.03,0.04,0.06,0.09,0.14,0.15,0.14,0.13,0.10,0.05,0.04])
    month_w /= month_w.sum()
    base = datetime(year, 1, 1)
    id_prefix = f"ALT-{year}"
    if date_range is not None:
        start, end = date_range
        span = (end - start).days
        id_prefix = f"ALT-SIM-{start:%Y%m%d}-{end:%Y%m%d}"
    alerts = []
    for i in range(n):
        ax  = PRESSURE_AXES[rng.choice(len(PRESSURE_AXES), p=ws)]
        lon = float(np.clip(rng.uniform(*ax["lon"]) + rng.normal(0,0.3), -75, -44))
        lat = float(np.clip(rng.uniform(*ax["lat"]) + rng.normal(0,0.2), -18,  5))
        if date_range is None:
            month = int(rng.choice(12, p=month_w)) + 1
            when = base.replace(month=month, day=int(rng.integers(1, 28))).date()
        else:
            when = start + timedelta(days=int(rng.integers(span + 1)))
            month = when.month
        day = when.isoformat()
        area  = float(np.clip(rng.lognormal(
            3.0 if ax["tipo"]=="garimpo_madeira" else 5.5, 0.9), 1, 5000))
        ti    = _check_ti(lon, lat)
        uc    = _check_uc(lon, lat)
        risk  = _risk(area, ti, uc, ax["tipo"], month, rng)
        rec   = f"{lon:.6f}|{lat:.6f}|{day}|{area:.2f}"
        h     = hashlib.sha256(rec.encode()).hexdigest()[:16]
        alerts.append({
            "id":f"{id_prefix}-{i+1:05d}","alert_date":day,
            "lon":round(lon,6),"lat":round(lat,6),"area_ha":round(area,2),
            "tipo_pressao":ax["tipo"],"estado":ax["estado"],"municipio":None,
            "overlap_ti":ti,"overlap_uc":uc,"risk_score":round(risk,3),
            "nivel_risco":_nivel(risk),"biome":"Amazônia",
            "hash_integridade":h,"fonte":SANDBOX_SOURCE,
            "metodo_overlap":OVERLAP_METHOD,
        })
    logger.info(f"Gerados {n} alertas sintéticos")
    return alerts

def alert_dataset_hash(alerts):
    records = sorted(
        json.dumps(alert, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)
        for alert in alerts
    )
    return hashlib.sha256("\n".join(records).encode("utf-8")).hexdigest()


def _value(properties, keys, default=None):
    for key in keys:
        value = properties.get(key)
        if value is not None and value != "":
            return value
    return default


def _area_ha(properties, geometry):
    hectares = _value(properties, ("area_ha", "areaha"))
    if hectares is not None:
        area = float(hectares)
    else:
        square_km = _value(properties, ("areakm", "areakm2", "area_km2", "area_km"))
        if square_km is not None:
            area = float(square_km) * 100
        elif geometry.geom_type == "Point":
            area = 0.0
        else:
            parts = geometry.geoms if geometry.geom_type == "MultiPolygon" else (geometry,)
            area = sum(abs(AREA_GEOD.geometry_area_perimeter(orient(part))[0]) for part in parts) / 10_000
    if not math.isfinite(area) or area < 0:
        raise ValueError("Área inválida")
    return area


def _alert_date(properties, source):
    value = str(_value(properties, ("view_date", "date", "year"), ""))
    if source == PRODES_SOURCE and len(value) == 4:
        return str(date(int(value), 1, 1).year)
    return date.fromisoformat(value[:10]).isoformat()


def _overlap(geometry, areas):
    for area in areas:
        bounds = box(*area["bbox"])
        if geometry.geom_type == "Point":
            if bounds.covers(geometry):
                return area["nome"]
        elif geometry.intersection(bounds).area > 0:
            return area["nome"]
    return None


def parse_geojson_features(features, source):
    alerts = []
    skipped = 0
    for feature in features:
        try:
            properties = feature["properties"]
            geometry = shape(feature["geometry"])
            if (
                geometry.geom_type not in ("Polygon", "MultiPolygon", "Point")
                or geometry.is_empty
            ):
                raise ValueError("Geometria inválida")
            min_lon, min_lat, max_lon, max_lat = geometry.bounds
            if not (-180 <= min_lon <= max_lon <= 180 and -90 <= min_lat <= max_lat <= 90):
                raise ValueError("Geometria fora de WGS84")
            repaired = not geometry.is_valid
            overlap_method = OVERLAP_METHOD
            if repaired:
                original = geometry
                geometry = make_valid(geometry)
                if geometry.geom_type == "GeometryCollection":
                    geometry = union_all([
                        part for part in geometry.geoms if part.geom_type in ("Polygon", "MultiPolygon")
                    ])
                if geometry.geom_type not in ("Polygon", "MultiPolygon") or geometry.is_empty:
                    if source != PRODES_SOURCE or _value(properties, ("area_km",)) is None:
                        raise ValueError("Geometria sem superfície reparável")
                    geometry = original.envelope.centroid
                    overlap_method = "indisponivel_sem_superficie"

            center = geometry.centroid
            area = _area_ha(properties, geometry)
            when = _alert_date(properties, source)
            ti = _overlap(geometry, TERRAS_INDIGENAS) if overlap_method == OVERLAP_METHOD else None
            uc = _overlap(geometry, UCS) if overlap_method == OVERLAP_METHOD else None
            kind = str(_value(properties, ("classname", "class_name", "tipo"), ""))
            month = int(when[5:7]) if len(when) == 10 else None
            risk = _risk(area, ti, uc, kind, month)
            record = {
                "alert_date": when,
                "lon": round(center.x, 6),
                "lat": round(center.y, 6),
                "area_ha": area if source == PRODES_SOURCE else round(area, 2),
                "tipo_pressao": kind,
                "estado": str(_value(properties, ("state", "uf", "estado"), "")),
                "municipio": str(_value(properties, ("municipality", "municipio"), "")),
                "overlap_ti": ti,
                "overlap_uc": uc,
                "risk_score": round(risk, 3),
                "nivel_risco": _nivel(risk),
                "biome": "Amazônia",
                "fonte": source,
                "metodo_overlap": overlap_method,
                "geometria_reparada": repaired,
            }
            id_fields = ("uuid", "gid", "fid", "id") if source == PRODES_SOURCE else ("gid", "fid", "id")
            source_id = _value(properties, id_fields, feature.get("id"))
            geometry_hash = hashlib.sha256(geometry.normalize().wkb).hexdigest()
            record["id"] = str(source_id) if source_id is not None else (
                f"{source}-{geometry_hash[:16]}-{when}"
            )
            record["hash_integridade"] = alert_dataset_hash(
                [{**record, "geometria_sha256": geometry_hash}]
            )
            alerts.append(record)
        except (AttributeError, GEOSException, KeyError, OverflowError, TypeError, ValueError):
            skipped += 1

    if skipped:
        logger.warning("%s: %d feições inválidas descartadas", source, skipped)
    if skipped and not alerts:
        raise IngestionUnavailable(f"{source} retornou apenas registros inválidos.")
    return alerts


def feature_collection(data):
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        raise IngestionUnavailable("Resposta do TerraBrasilis sem coleção GeoJSON válida.")
    return data["features"]


def wfs_result_truncated(data, returned, limit):
    counts = (str(data.get(field, "")).strip() for field in ("numberMatched", "totalFeatures"))
    return returned >= limit or any(
        count.isascii() and count.isdecimal() and int(count) > returned for count in counts
    )


def deter_url():
    return f"{config.api.inpe_base_url}/geoserver/deter-amz/ows"


async def _deter_window(session, start, end):
    params = {
        "service": "WFS",
        "version": "1.0.0",
        "request": "GetFeature",
        "typeName": config.api.deter_layer,
        "outputFormat": "application/json",
        "CQL_FILTER": f"view_date >= '{start}' AND view_date <= '{end}'",
        "maxFeatures": DETER_FEATURE_LIMIT,
        "srsName": "EPSG:4326",
    }
    async with session.get(deter_url(), params=params) as response:
        if response.status != 200:
            raise IngestionUnavailable(f"TerraBrasilis respondeu HTTP {response.status}.")
        data = await response.json(content_type=None)
    features = feature_collection(data)
    if not wfs_result_truncated(data, len(features), DETER_FEATURE_LIMIT):
        return features
    if start == end:
        raise IngestionUnavailable(f"TerraBrasilis retornou uma resposta incompleta para {start}.")
    middle = start + (end - start) // 2
    first = await _deter_window(session, start, middle)
    second = await _deter_window(session, middle + timedelta(days=1), end)
    return first + second


async def _fetch_deter(days_back=7) -> List[Dict]:
    if not HAS_AIOHTTP:
        raise IngestionUnavailable("Instale aiohttp para consultar o TerraBrasilis.")
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=days_back)
    features = []
    try:
        timeout = aiohttp.ClientTimeout(total=config.api.request_timeout)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            while start <= end:
                window_end = min(start + timedelta(days=DETER_WINDOW_DAYS - 1), end)
                features.extend(await _deter_window(session, start, window_end))
                start = window_end + timedelta(days=1)
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        raise IngestionUnavailable("Não foi possível consultar o DETER no TerraBrasilis.") from exc
    alerts = parse_geojson_features(features, DETER_SOURCE)
    logger.info("DETER: %d alertas", len(alerts))
    return alerts


def ingest(days_back=7, sandbox=False, persist=True, n_sandbox=500) -> List[Dict]:
    tracked = persist and not sandbox
    started_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    try:
        if sandbox:
            end = datetime.now(timezone.utc).date()
            start = end - timedelta(days=days_back)
            alerts = generate_sandbox_alerts(n=n_sandbox, date_range=(start, end))
        else:
            alerts = asyncio.run(_fetch_deter(days_back=days_back))

        if persist and alerts:
            db.save_ingestion(
                alerts,
                source=SANDBOX_SOURCE if sandbox else DETER_SOURCE,
                endpoint=None if sandbox else deter_url(),
                data_hash=alert_dataset_hash(alerts),
                metadata={
                    "n": len(alerts),
                    "days_back": days_back,
                    "metodo_overlap": OVERLAP_METHOD,
                    "geometrias_reparadas": sum(alert.get("geometria_reparada", False) for alert in alerts),
                },
                sandbox=sandbox,
            )
    except (IngestionUnavailable, SQLAlchemyError):
        if tracked:
            try:
                db.record_ingestion_status(DETER_SOURCE, started_at, "failed")
            except SQLAlchemyError as exc:
                logger.warning("Estado da ingestão indisponível (%s)", type(exc).__name__)
        raise
    if tracked:
        finished_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        db.record_ingestion_status(DETER_SOURCE, started_at, "completed", finished_at, days_back=days_back)
    return alerts


if __name__ == "__main__":
    alerts = ingest(sandbox=True, persist=True)
    df_info = {"total":len(alerts),
               "criticos":sum(1 for a in alerts if a["nivel_risco"]=="CRÍTICO"),
               "em_ti":sum(1 for a in alerts if a["overlap_ti"]),
               "area_ha":sum(a["area_ha"] for a in alerts)}
    print(f"Ingestão: {df_info}")
