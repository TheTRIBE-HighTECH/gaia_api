"""
gaia_fusion.py — GAIA · Satellite Data Fusion Engine · Satellite Data Fusion Engine
Fusão: Amazonia-1 (INPE) + Landsat (NASA) + MODIS + NASA FIRMS
Integração: Google Earth Engine + TerraBrasilis + EnvMon DB

Correções sobre v1:
  - SatelliteImage.area_km2 adicionado
  - FusedAlert.alert_type serializado como string (não Enum)
  - coordinates como List[float] (JSON-serializável)
  - GEE loop corrigido (toList para iterar coleção, não first() repetido)
  - TerraBrasilis endpoint corrigido para WFS real
  - NASA FIRMS implementado (API pública, sem GEE necessário)
  - Fallback completo quando GEE não disponível
  - Integração com banco EnvMon (tabela fire_alerts)
  - Cruzamento automático com TI/UC
"""

import os
import sys
import csv
import hashlib
import logging
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, asdict, field
from enum import Enum

import numpy as np
import requests

# Path setup para importar módulos EnvMon
_ROOT = os.path.dirname(os.path.abspath(__file__))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

logger = logging.getLogger("gaia")

# ── Tentar importar módulos EnvMon (opcional) ─────────────────────────
try:
    from config.settings import config, logger as envmon_logger
    logger = envmon_logger
except ImportError:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s"
    )

# ── Tentar Google Earth Engine (opcional) ────────────────────────────
try:
    import ee
    HAS_GEE = True
except ImportError:
    HAS_GEE = False
    logger.info("earthengine-api indisponível.")


# ============================================================================
# CONFIGURAÇÃO DE REGIÕES
# ============================================================================

REGIONS = {
    "amazon": {
        "name": "Amazônia",
        "bounds": {"north": 5.0, "south": -12.0, "east": -50.0, "west": -75.0},
        "priority": "high"
    },
    "cerrado": {
        "name": "Cerrado",
        "bounds": {"north": -2.0, "south": -25.0, "east": -45.0, "west": -65.0},
        "priority": "high"
    },
    "pantanal": {
        "name": "Pantanal",
        "bounds": {"north": -16.0, "south": -22.0, "east": -54.0, "west": -62.0},
        "priority": "medium"
    },
    "atlantic_forest": {
        "name": "Mata Atlântica",
        "bounds": {"north": -12.0, "south": -33.0, "east": -35.0, "west": -55.0},
        "priority": "medium"
    }
}

# Terras Indígenas críticas (subset para cruzamento rápido)
TERRAS_INDIGENAS = [
    {"nome": "Yanomami",          "bbox": (-65.5, 0.5,   -61.0, 4.5)},
    {"nome": "Kayapó",            "bbox": (-55.0, -8.5,  -51.5, -4.0)},
    {"nome": "Arariboia",         "bbox": (-46.5, -4.8,  -44.5, -3.5)},
    {"nome": "Uru-Eu-Wau-Wau",   "bbox": (-64.0, -11.5, -61.5, -8.5)},
    {"nome": "Ituna/Itatá",       "bbox": (-53.5, -3.5,  -52.0, -2.0)},
]

UCS = [
    {"nome": "APA Triunfo do Xingu",  "bbox": (-53.5, -6.5, -51.0, -4.5)},
    {"nome": "Floresta Est. do Paru", "bbox": (-56.0, -2.0, -53.0,  1.5)},
    {"nome": "APA Tapajós",           "bbox": (-57.5, -5.5, -54.5, -2.5)},
]


# ============================================================================
# MODELOS DE DADOS (corrigidos)
# ============================================================================

class AlertType(str, Enum):
    """Tipo de alerta — herda de str para serialização JSON automática"""
    DEFORESTATION           = "deforestation"
    FIRE                    = "fire"
    DEFORESTATION_WITH_FIRE = "deforestation_with_fire"
    VEGETATION_STRESS       = "vegetation_stress"


class FusionUnavailable(RuntimeError):
    """Nenhuma fonte operacional retornou um resultado."""


@dataclass
class SatelliteImage:
    """Imagem de satélite processada"""
    id:                     str
    satellite:              str       # amazonia1 | landsat | modis | firms
    timestamp:              str
    region:                 str
    bounds:                 Dict
    resolution_m:           int
    cloud_cover:            float     # 0–1
    area_km2:               float = 0.0          # FIX: campo estava ausente
    ndvi:                   Optional[float] = None
    thermal_k:              Optional[float] = None  # Kelvin
    fire_radiative_power:   Optional[float] = None  # MW (FIRMS)
    fire_detected:          bool = False
    deforestation_detected: bool = False
    overlap_ti:             Optional[str] = None
    overlap_uc:             Optional[str] = None
    url:                    Optional[str] = None


@dataclass
class FusedAlert:
    """Alerta gerado por fusão de múltiplas fontes"""
    id:                  str
    timestamp:           str
    alert_type:          str          # FIX: str em vez de Enum (JSON-safe)
    region:              str
    lat:                 float        # FIX: separado de coordinates (JSON-safe)
    lon:                 float
    area_km2:            float
    confidence:          float        # 0–1
    satellites_involved: List[str]
    overlap_ti:          Optional[str] = None
    overlap_uc:          Optional[str] = None
    ndvi_mean:           Optional[float] = None
    thermal_max_k:       Optional[float] = None
    fire_area_km2:       Optional[float] = None
    deforestation_area_km2: Optional[float] = None
    nivel_risco:         str = "MÉDIO"
    hash_integridade:    str = ""
    message:             str = ""

    def __post_init__(self):
        # Hash de integridade gerado automaticamente
        if not self.hash_integridade:
            rec = f"{self.lat:.4f}|{self.lon:.4f}|{self.timestamp}|{self.area_km2}"
            self.hash_integridade = hashlib.sha256(rec.encode()).hexdigest()[:16]

        # Nível de risco automático
        if not self.nivel_risco or self.nivel_risco == "MÉDIO":
            if self.alert_type == AlertType.DEFORESTATION_WITH_FIRE:
                self.nivel_risco = "CRÍTICO"
            elif self.confidence >= 0.85:
                self.nivel_risco = "ALTO"
            elif self.confidence >= 0.65:
                self.nivel_risco = "MÉDIO"
            else:
                self.nivel_risco = "BAIXO"

    def to_dict(self) -> Dict:
        """Serialização JSON-safe"""
        d = asdict(self)
        return d


# ============================================================================
# NASA FIRMS — Fire Information for Resource Management System
# ============================================================================

class FIRMSDataSource:
    """NASA FIRMS por API de área ou arquivo público da América do Sul."""

    BASE_URL = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"
    PUBLIC_URL = "https://firms.modaps.eosdis.nasa.gov/data/active_fire"
    PUBLIC_MAX_AGE = timedelta(hours=6)

    # Fontes disponíveis por ordem de resolução
    SOURCES = ("VIIRS_NOAA21_NRT", "VIIRS_NOAA20_NRT", "VIIRS_SNPP_NRT", "MODIS_NRT")
    PUBLIC_PRODUCTS = (
        ("VIIRS_NOAA21_NRT", "noaa-21-viirs-c2", "J2"),
        ("VIIRS_NOAA20_NRT", "noaa-20-viirs-c2", "J1"),
    )

    def __init__(self):
        self.map_key = os.getenv("NASA_FIRMS_KEY", "").strip()
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "EnvMon/2.0 (IBAMA monitoring system)"

    def get_fire_alerts(self, region: Dict, days: int = 1) -> List[SatelliteImage]:
        """Coleta focos observados do FIRMS e diferencia falha de uma consulta vazia."""
        logger.info(f"FIRMS: buscando focos de calor — {region['name']} (últimos {days} dias)")

        b = region["bounds"]
        bbox = f"{b['west']},{b['south']},{b['east']},{b['north']}"

        successful = False
        if self.map_key and 1 <= days <= 5:
            for source in self.SOURCES:
                url = f"{self.BASE_URL}/{self.map_key}/{source}/{bbox}/{days}"
                images = self._fetch_source(source, url, region)
                successful = successful or images is not None
                if images:
                    return images
            if successful:
                return []

        if 1 <= days <= 7:
            now = datetime.now(timezone.utc)
            window = {1: "24h", 2: "48h"}.get(days, "7d")
            for source, directory, prefix in self.PUBLIC_PRODUCTS:
                url = f"{self.PUBLIC_URL}/{directory}/csv/{prefix}_VIIRS_C2_South_America_{window}.csv"
                images = self._fetch_source(source, url, region, period=(now - timedelta(days=days), now))
                successful = successful or images is not None
                if images:
                    return images
            if successful:
                return []
        raise FusionUnavailable("As fontes FIRMS estão indisponíveis.")

    def _fetch_source(self, source: str, url: str, region: Dict, *,
                      period: tuple[datetime, datetime] | None = None) -> Optional[List[SatelliteImage]]:
        try:
            resp = self.session.get(url, timeout=20)
            if resp.status_code != 200:
                return None
            if period:
                modified = parsedate_to_datetime(resp.headers.get("Last-Modified") or "")
                age = period[1] - modified
                if not timedelta(0) <= age <= self.PUBLIC_MAX_AGE:
                    logger.warning("FIRMS/%s: arquivo público fora da janela de atualização", source)
                    return None
            images = self._parse_csv(resp.text, source, region, period=period)
            logger.info(f"FIRMS/{source}: {len(images)} focos detectados")
            return images

        except (requests.RequestException, ValueError, TypeError, csv.Error) as exc:
            logger.warning("FIRMS/%s indisponível (%s)", source, type(exc).__name__)
            return None

    def _parse_csv(self, csv_text: str, source: str,
                   region: Dict, *, period: tuple[datetime, datetime] | None = None) -> List[SatelliteImage]:
        """Parse do CSV do FIRMS"""
        images = []
        rows = csv.DictReader(csv_text.lstrip("\ufeff").splitlines())
        rows.fieldnames = [name.strip().lower() for name in rows.fieldnames or []]
        required = {"latitude", "longitude", "acq_date"}
        if period:
            required.add("acq_time")
        if not required.issubset(rows.fieldnames):
            raise ValueError("Colunas FIRMS ausentes")
        valid_rows = malformed_rows = 0
        bounds = region["bounds"]
        for row in rows:
            try:
                lat = float(row["latitude"])
                lon = float(row["longitude"])
                frp = float(row.get("frp", 0))       # Fire Radiative Power (MW)
                bright = float(row.get("bright_ti4", row.get("brightness", 320)))
                if not np.isfinite([lat, lon, frp, bright]).all():
                    raise ValueError("Valor não finito")
                capture = datetime.fromisoformat(row["acq_date"]).replace(tzinfo=timezone.utc)
                time_code = row.get("acq_time") or ("" if period else "0000")
                if not 1 <= len(time_code) <= 4 or not time_code.isdecimal():
                    raise ValueError("Hora FIRMS inválida")
                time_code = time_code.zfill(4)
                capture = capture.replace(hour=int(time_code[:2]), minute=int(time_code[2:]))
                valid_rows += 1
                if period and not period[0] <= capture <= period[1]:
                    continue
                if not (bounds["south"] <= lat <= bounds["north"] and bounds["west"] <= lon <= bounds["east"]):
                    continue
                capture_date = capture.date().isoformat()
                reference = f"{source}|{capture_date}|{time_code}|{lat}|{lon}"
                images.append(SatelliteImage(
                    id=f"firms_{hashlib.sha256(reference.encode()).hexdigest()[:20]}",
                    satellite=f"firms_{source.removesuffix('_NRT').lower()}",
                    timestamp=capture_date,
                    region=region["name"],
                    bounds={"north": lat, "south": lat, "west": lon, "east": lon},
                    resolution_m=375 if "VIIRS" in source else 1000,
                    cloud_cover=0.0,
                    area_km2=0.0,  # FIRMS fornece pontos de calor, não área queimada.
                    thermal_k=bright,
                    fire_radiative_power=frp,
                    fire_detected=True,
                    overlap_ti=self._check_ti(lon, lat),
                    overlap_uc=self._check_uc(lon, lat),
                ))
            except (TypeError, ValueError):
                malformed_rows += 1

        if malformed_rows and not valid_rows:
            raise ValueError("Nenhuma linha FIRMS válida")
        return images

    def _fallback_fires(self, region: Dict) -> List[SatelliteImage]:
        """Dados sintéticos quando FIRMS não responde (sandbox)"""
        rng = np.random.default_rng(42)
        b = region["bounds"]
        n = int(rng.integers(5, 30))
        images = []
        for i in range(n):
            lon = float(rng.uniform(b["west"], b["east"]))
            lat = float(rng.uniform(b["south"], b["north"]))
            frp = float(rng.lognormal(2.5, 1.2))
            images.append(SatelliteImage(
                id=f"firms_fallback_{i}",
                satellite="firms_viirs_fallback",
                timestamp=datetime.now().strftime("%Y-%m-%d"),
                region=region["name"],
                bounds={"north": lat, "south": lat, "west": lon, "east": lon},
                resolution_m=375,
                cloud_cover=0.0,
                area_km2=frp * 0.1,
                thermal_k=float(rng.uniform(310, 450)),
                fire_radiative_power=frp,
                fire_detected=True,
                overlap_ti=self._check_ti(lon, lat),
                overlap_uc=self._check_uc(lon, lat),
            ))
        return images

    @staticmethod
    def _check_ti(lon: float, lat: float) -> Optional[str]:
        for ti in TERRAS_INDIGENAS:
            b = ti["bbox"]
            if b[0] <= lon <= b[2] and b[1] <= lat <= b[3]:
                return ti["nome"]
        return None

    @staticmethod
    def _check_uc(lon: float, lat: float) -> Optional[str]:
        for uc in UCS:
            b = uc["bbox"]
            if b[0] <= lon <= b[2] and b[1] <= lat <= b[3]:
                return uc["nome"]
        return None


# ============================================================================
# GOOGLE EARTH ENGINE (corrigido)
# ============================================================================

class GEEProcessor:
    """
    Google Earth Engine — Amazonia-1, Landsat, MODIS.
    Fallback automático se GEE não disponível.
    """

    def __init__(self, initialize: bool = True):
        self._ready = False
        if initialize and HAS_GEE:
            self._init_ee()

    def _init_ee(self):
        try:
            sa_key = os.getenv("GEE_SERVICE_ACCOUNT_KEY")
            if sa_key:
                credentials = ee.ServiceAccountCredentials(
                    os.getenv("GEE_SERVICE_ACCOUNT_EMAIL"), sa_key
                )
                ee.Initialize(credentials)
            else:
                ee.Initialize()
            self._ready = True
            logger.info("GEE: inicializado")
        except Exception as e:
            logger.warning(f"GEE: não disponível ({e}) — usando fallback")

    def get_amazonia1(self, region: Dict, days: int = 5) -> List[SatelliteImage]:
        if not self._ready:
            return self._fallback_ndvi(region, "amazonia1", resolution=60)
        try:
            return self._fetch_collection(
                "INPE/AMAZONIA1/PAN", region, days,
                satellite="amazonia1", resolution=60,
                ndvi_bands=("nir", "red")
            )
        except Exception as e:
            logger.error(f"GEE Amazonia-1: {e}")
            return self._fallback_ndvi(region, "amazonia1", resolution=60)

    def get_landsat(self, region: Dict, days: int = 16) -> List[SatelliteImage]:
        if not self._ready:
            return self._fallback_ndvi(region, "landsat", resolution=30)
        try:
            return self._fetch_collection(
                "LANDSAT/LC08/C02/T1_L2", region, days,
                satellite="landsat", resolution=30,
                ndvi_bands=("SR_B5", "SR_B4"),
                thermal_band="ST_B10",
                cloud_filter=50
            )
        except Exception as e:
            logger.error(f"GEE Landsat: {e}")
            return self._fallback_ndvi(region, "landsat", resolution=30)

    def get_modis(self, region: Dict, days: int = 1) -> List[SatelliteImage]:
        if not self._ready:
            return self._fallback_ndvi(region, "modis", resolution=1000)
        try:
            return self._fetch_collection(
                "MODIS/061/MOD09GA", region, days,
                satellite="modis", resolution=1000,
                ndvi_bands=("sur_refl_b02", "sur_refl_b01"),
                thermal_band="sur_refl_b31"
            )
        except Exception as e:
            logger.error(f"GEE MODIS: {e}")
            return self._fallback_ndvi(region, "modis", resolution=1000)

    def _fetch_collection(self, collection_id: str, region: Dict, days: int,
                          satellite: str, resolution: int,
                          ndvi_bands: Tuple[str, str] = None,
                          thermal_band: str = None,
                          cloud_filter: int = 100) -> List[SatelliteImage]:
        """Busca e processa coleção GEE — FIX: usa toList para iterar corretamente"""
        b = region["bounds"]
        geometry = ee.Geometry.Rectangle([b["west"], b["south"], b["east"], b["north"]])

        col = (ee.ImageCollection(collection_id)
               .filterBounds(geometry)
               .filterDate(
                   ee.Date.now().advance(-days, "day"),
                   ee.Date.now()
               ))

        if cloud_filter < 100:
            col = col.filterMetadata("CLOUD_COVER", "less_than", cloud_filter)

        col = col.sort("system:time_start", False)

        # FIX: toList para acessar índices corretos (não .first() em loop)
        size = min(col.size().getInfo(), 5)
        if size == 0:
            return []

        img_list = col.toList(size)
        images = []

        for i in range(size):
            try:
                img = ee.Image(img_list.get(i))

                ndvi_val = None
                if ndvi_bands:
                    ndvi = img.normalizedDifference(list(ndvi_bands))
                    ndvi_val = ndvi.reduceRegion(
                        ee.Reducer.mean(), geometry, resolution * 10
                    ).getInfo().get("nd")

                thermal_val = None
                if thermal_band:
                    thermal_img = img.select(thermal_band)
                    thermal_val = thermal_img.reduceRegion(
                        ee.Reducer.max(), geometry, resolution * 10
                    ).getInfo().get(thermal_band)

                cloud = img.get("CLOUD_COVER").getInfo() or 0
                ts = img.get("system:time_start").getInfo()
                ts_str = datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d") if ts else datetime.now().strftime("%Y-%m-%d")

                fire = bool(thermal_val and thermal_val > 350)
                defor = bool(ndvi_val and ndvi_val < 0.3)

                images.append(SatelliteImage(
                    id=f"{satellite}_{region['name']}_{i}_{datetime.now().timestamp():.0f}",
                    satellite=satellite,
                    timestamp=ts_str,
                    region=region["name"],
                    bounds=b,
                    resolution_m=resolution,
                    cloud_cover=float(cloud) / 100,
                    area_km2=0.0,
                    ndvi=ndvi_val,
                    thermal_k=thermal_val,
                    fire_detected=fire,
                    deforestation_detected=defor,
                ))
            except Exception as e:
                logger.debug(f"GEE imagem {i}: {e}")
                continue

        return images

    def _fallback_ndvi(self, region: Dict, satellite: str,
                       resolution: int) -> List[SatelliteImage]:
        """Dados sintéticos para quando GEE não está disponível"""
        seed = int(hashlib.sha256(region["name"].encode()).hexdigest()[:8], 16)
        rng = np.random.default_rng(seed)
        b = region["bounds"]
        images = []
        for i in range(3):
            ndvi = float(rng.uniform(0.1, 0.7))
            thermal = float(rng.uniform(290, 380))
            images.append(SatelliteImage(
                id=f"{satellite}_fallback_{region['name']}_{i}",
                satellite=f"{satellite}_fallback",
                timestamp=datetime.now().strftime("%Y-%m-%d"),
                region=region["name"],
                bounds=b,
                resolution_m=resolution,
                cloud_cover=float(rng.uniform(0, 0.4)),
                area_km2=0.0,
                ndvi=ndvi,
                thermal_k=thermal,
                fire_detected=thermal > 350,
                deforestation_detected=ndvi < 0.3,
            ))
        return images


# ============================================================================
# TERRABRASILIS WFS (corrigido)
# ============================================================================

class TerraBrasilisSource:
    """
    TerraBrasilis — endpoint WFS real (não /api/alerts que não existe).
    """

    WFS_BASE = "https://terrabrasilis.dpi.inpe.br/geoserver"

    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "EnvMon/2.0"

    def get_deter_alerts(self, days: int = 7) -> List[Dict]:
        """Alertas DETER via WFS real"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        params = {
            "service":      "WFS",
            "version":      "1.0.0",
            "request":      "GetFeature",
            "typeName":     config.api.deter_layer,
            "outputFormat": "application/json",
            "CQL_FILTER":   f"view_date >= '{cutoff}'",
            "maxFeatures":  500,
        }
        try:
            url = f"{self.WFS_BASE}/deter-amz/ows"
            resp = self.session.get(url, params=params, timeout=30)
            if resp.status_code == 200:
                data = resp.json()
                alerts = data.get("features", [])
                logger.info(f"TerraBrasilis DETER: {len(alerts)} alertas")
                return alerts
        except Exception as e:
            logger.warning(f"TerraBrasilis: {e}")
        return []


# ============================================================================
# GAIA Fusion FUSION ENGINE
# ============================================================================

class GAIAFusionEngine:
    """Agrega observações DETER e FIRMS por região, com simulação explícita."""

    def __init__(self):
        self.firms = FIRMSDataSource()

    def fuse(self, region_key: str = "amazon", *, sandbox: bool = False) -> Dict:
        """Reúne observações por região. A simulação precisa ser solicitada."""
        from ingestion import IngestionUnavailable, ingest

        region = REGIONS.get(region_key)
        if not region:
            raise ValueError(f"Região desconhecida: {region_key}")

        started_at = datetime.now()
        coverage = {"DETER": "disponivel", "FIRMS": "disponivel"}
        deter = []
        if sandbox:
            coverage = {"DETER": "nao_consultado", "FIRMS": "simulado", "NDVI": "simulado"}
            gee = GEEProcessor(initialize=False)
            amazonia1 = gee.get_amazonia1(region)
            landsat = gee.get_landsat(region)
            modis = gee.get_modis(region)
            firms = self.firms._fallback_fires(region)
        else:
            amazonia1, landsat, modis = [], [], []
            try:
                bounds = region["bounds"]
                deter = [
                    alert for alert in ingest(days_back=7, persist=False)
                    if bounds["south"] <= alert["lat"] <= bounds["north"]
                    and bounds["west"] <= alert["lon"] <= bounds["east"]
                ]
            except IngestionUnavailable:
                coverage["DETER"] = "indisponivel"
            try:
                firms = self.firms.get_fire_alerts(region)
            except FusionUnavailable:
                firms = []
                coverage["FIRMS"] = "indisponivel"
            if all(status == "indisponivel" for status in coverage.values()):
                raise FusionUnavailable("INPE/DETER e NASA/FIRMS indisponíveis.")

        all_images = amazonia1 + landsat + modis + firms
        alerts = [item.to_dict() for item in self._generate_alerts(all_images, region)]
        for alert in alerts:
            alert["fonte"] = "sandbox/synthetic" if sandbox else "NASA/FIRMS"
            alert["area_medida"] = False
        alerts.extend({
            "id": item["id"], "timestamp": item["alert_date"], "region": region["name"],
            "alert_type": "deter_alert", "tipo_pressao": item["tipo_pressao"],
            "lat": item["lat"], "lon": item["lon"],
            "area_km2": item["area_ha"] / 100, "area_medida": item.get("area_ha") is not None,
            "confidence": None, "risk_score": item["risk_score"],
            "satellites_involved": ["DETER"], "overlap_ti": item["overlap_ti"],
            "overlap_uc": item["overlap_uc"], "nivel_risco": item["nivel_risco"],
            "hash_integridade": item["hash_integridade"], "fonte": item["fonte"],
        } for item in deter)
        source_counts = {
            "amazonia1": len(amazonia1), "landsat": len(landsat), "modis": len(modis),
            "firms": len(firms), "deter": len(deter),
        }
        result = {
            "timestamp": datetime.now().isoformat(), "region": region["name"], "region_key": region_key,
            "duration_s": round((datetime.now() - started_at).total_seconds(), 2),
            "sandbox": sandbox, "coverage": coverage, "data_sources": source_counts,
            "total_images": len(all_images), "alerts_total": len(alerts),
            "alerts_criticos": sum(alert["nivel_risco"] == "CRÍTICO" for alert in alerts),
            "alerts_em_ti": sum(bool(alert.get("overlap_ti")) for alert in alerts),
            "persisted_db": 0, "alerts": alerts[:20],
        }
        self._print_summary(result)
        return result

    def fuse_all(self, *, sandbox: bool = False) -> List[Dict]:
        return [self.fuse(key, sandbox=sandbox) for key in REGIONS]

    def _generate_alerts(self, images: List[SatelliteImage],
                         region: Dict) -> List[FusedAlert]:
        """Gera alertas fundidos a partir das imagens coletadas"""
        alerts = []

        # Agrupar focos de fogo do FIRMS
        fire_imgs = [i for i in images if i.fire_detected]
        defor_imgs = [i for i in images if i.deforestation_detected]

        # FIRMS: cada foco vira um alerta individual (com coordenadas reais)
        for img in [i for i in images if i.satellite.startswith("firms")]:
            b = img.bounds
            lat = (b["north"] + b["south"]) / 2
            lon = (b["east"]  + b["west"])  / 2

            alert_type = AlertType.FIRE.value

            confidence = min(0.95, 0.60 + (img.fire_radiative_power or 0) / 500)

            alerts.append(FusedAlert(
                id=f"gaia_{img.id}",
                timestamp=img.timestamp,
                alert_type=alert_type,
                region=img.region,
                lat=lat, lon=lon,
                area_km2=img.area_km2,
                confidence=confidence,
                satellites_involved=[img.satellite],
                overlap_ti=img.overlap_ti,
                overlap_uc=img.overlap_uc,
                thermal_max_k=img.thermal_k,
                fire_area_km2=img.area_km2,
                message=self._build_message(alert_type, img),
            ))

        # GEE: alertas de desmatamento por região (centroide)
        if defor_imgs and not fire_imgs:
            b = region["bounds"]
            alerts.append(FusedAlert(
                id=f"gaia_defor_{region['name']}_{datetime.now().timestamp():.0f}",
                timestamp=datetime.now().strftime("%Y-%m-%d"),
                alert_type=AlertType.DEFORESTATION.value,
                region=region["name"],
                lat=(b["north"] + b["south"]) / 2,
                lon=(b["east"]  + b["west"])  / 2,
                area_km2=float(len(defor_imgs) * 50),
                confidence=0.80,
                satellites_involved=list({i.satellite for i in defor_imgs}),
                ndvi_mean=float(np.mean([i.ndvi for i in defor_imgs if i.ndvi])) if defor_imgs else None,
                message=f"Desmatamento detectado via NDVI em {region['name']}",
            ))

        # Estresse de vegetação (NDVI baixo mas não confirmado)
        stress_imgs = [i for i in images if i.ndvi and 0.2 < i.ndvi < 0.4]
        if stress_imgs and not defor_imgs:
            b = region["bounds"]
            alerts.append(FusedAlert(
                id=f"gaia_stress_{region['name']}_{datetime.now().timestamp():.0f}",
                timestamp=datetime.now().strftime("%Y-%m-%d"),
                alert_type=AlertType.VEGETATION_STRESS.value,
                region=region["name"],
                lat=(b["north"] + b["south"]) / 2,
                lon=(b["east"]  + b["west"])  / 2,
                area_km2=0.0,
                confidence=0.60,
                satellites_involved=list({i.satellite for i in stress_imgs}),
                ndvi_mean=float(np.mean([i.ndvi for i in stress_imgs])),
                message=f"Estresse de vegetação (NDVI baixo) em {region['name']}",
            ))

        return sorted(alerts, key=lambda a: a.confidence, reverse=True)

    @staticmethod
    def _build_message(alert_type: str, img: SatelliteImage) -> str:
        ti_flag = f" ⚠ TI: {img.overlap_ti}" if img.overlap_ti else ""
        uc_flag = f" · UC: {img.overlap_uc}" if img.overlap_uc else ""
        frp = f" · FRP: {img.fire_radiative_power:.0f} MW" if img.fire_radiative_power else ""
        return f"{alert_type.upper()} · {img.satellite}{frp}{ti_flag}{uc_flag}"

    @staticmethod
    def _print_summary(r: Dict) -> None:
        print(f"\n{'='*60}")
        print(f"GAIA Fusion · {r['region'].upper()}")
        print(f"{'='*60}")
        ds = r["data_sources"]
        print(f"  Amazonia-1  : {ds['amazonia1']} imagens")
        print(f"  Landsat     : {ds['landsat']} imagens")
        print(f"  MODIS       : {ds['modis']} imagens")
        print(f"  FIRMS       : {ds['firms']} focos")
        print(f"  DETER       : {ds['deter']} alertas")
        print(f"  Total       : {r['total_images']} imagens processadas")
        print(f"  Alertas     : {r['alerts_total']} ({r['alerts_criticos']} críticos)")
        print(f"  Em TI       : {r['alerts_em_ti']}")
        print(f"  Duração     : {r['duration_s']}s")
        print(f"{'='*60}\n")


# ============================================================================
# ENDPOINT FastAPI (integração com api.py)
# ============================================================================

def register_endpoints(app) -> None:
    """
    Registra endpoints GAIA Fusion no app FastAPI existente.
    Chamar de api.py: from gaia_fusion import register_endpoints; register_endpoints(app)
    """
    try:
        from fastapi import HTTPException

        @app.get("/api/gaia/{region}")
        def gaia_fusion_region(region: str = "amazon", sandbox: bool = False):
            """Reúne alertas DETER e focos FIRMS de uma região."""
            if region not in REGIONS:
                raise HTTPException(404, "Região desconhecida.")
            try:
                return GAIAFusionEngine().fuse(region, sandbox=sandbox)
            except FusionUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc

        @app.get("/api/gaia")
        def gaia_fusion_all(sandbox: bool = False):
            """Reúne alertas DETER e focos FIRMS por região."""
            try:
                return GAIAFusionEngine().fuse_all(sandbox=sandbox)
            except FusionUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc

        logger.info("GAIA Fusion: endpoints registrados em /api/gaia")

    except ImportError:
        logger.warning("FastAPI não disponível — endpoints não registrados")


# ============================================================================
# MAIN
# ============================================================================

if __name__ == "__main__":
    from argparse import ArgumentParser

    parser = ArgumentParser(description="Consulta regional DETER/FIRMS.")
    parser.add_argument("regions", nargs="*", default=["amazon"], choices=list(REGIONS))
    parser.add_argument("--sandbox", action="store_true", help="Gerar somente observações sintéticas.")
    args = parser.parse_args()
    engine = GAIAFusionEngine()

    for region_key in args.regions:
        result = engine.fuse(region_key, sandbox=args.sandbox)

        # Salvar resultado
        out_path = Path(f"gaia_{region_key}_{datetime.now().strftime('%Y%m%d_%H%M')}.json")
        with open(out_path, "w") as f:
            json.dump(result, f, indent=2, default=str, ensure_ascii=False)
        print(f"Resultado salvo: {out_path}")
