"""
satellite_engine.py — Detecção Própria por Satélite · GAIA
TheTRIBE · gaiamother

O modo sandbox demonstra os quatro detectores com índices sintéticos. A análise
observada indica quedas de NDVI em cenas Sentinel-2 comparáveis ao mesmo período
do ano anterior, com máscara de nuvens e dados alinhados à mesma grade.

FONTE OBSERVADA:
  Earth Search STAC, coleção Sentinel-2 L2A, com GeoTIFFs públicos no AWS Open Data.

BANDAS UTILIZADAS (Sentinel-2 L2A):
  B04 — Red      (665nm)   — reflectância superfície
  B08 — NIR      (842nm)   — vegetação saudável absorve pouco
  B11 — SWIR1    (1610nm)  — umidade do solo, queimadas
  B12 — SWIR2    (2190nm)  — solo exposto, garimpo
  SCL — Scene Classification — máscara de nuvens

ÍNDICES CALCULADOS:
  NDVI = (B08 - B04) / (B08 + B04)
    > 0.6 = floresta densa
    0.2–0.6 = vegetação degradada
    < 0.2 = solo exposto / desmatado

  NBR  = (B08 - B11) / (B08 + B11)
    Queda brusca = queimada ou desmatamento

  BSI  = ((B11 + B04) - (B08 + B02)) / ((B11 + B04) + (B08 + B02))
    Alto = solo exposto → garimpo, estrada, pastagem nova

  EVI  = 2.5 × (B08 - B04) / (B08 + 6×B04 - 7.5×B02 + 1)
    Mais sensível que NDVI em regiões de alta biomassa

DETECÇÕES:
  1. DESMATAMENTO: NDVI atual < 0.3 E NDVI baseline > 0.6
  2. ESTRADA CLANDESTINA: BSI alto em padrão linear (morfologia)
  3. GARIMPO: BSI alto + NDWI alto (presença de água) + sem vegetação
  4. QUEIMADA RECENTE: NBR < -0.2 (cicatriz de fogo)

DEMONSTRAÇÃO LOCAL:
  python3 src/satellite_engine.py --modo sandbox
"""

import os
import sys
import json
import math
import time
import hashlib
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import List, Dict, Literal, Optional, Tuple
from dataclasses import dataclass, field, asdict

import numpy as np
from scipy import ndimage
from scipy.ndimage import label, binary_dilation, binary_erosion

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from config.settings import logger
except ImportError:
    import logging
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s")
    logger = logging.getLogger("satellite_engine")

try:
    import rasterio
    HAS_RASTERIO = True
except ImportError:
    HAS_RASTERIO = False
    logger.warning("rasterio não instalado: pip install rasterio")

try:
    from skimage.morphology import skeletonize, thin
    from skimage.measure import label as sk_label, regionprops
    HAS_SKIMAGE = True
except ImportError:
    HAS_SKIMAGE = False

# ── Configuração ──────────────────────────────────────────────────────
STAC_BASE    = "https://stac.dataspace.copernicus.eu/v1"
AWS_S2_BASE  = "https://sentinel-cogs.s3.us-west-2.amazonaws.com/sentinel-s2-l2a-cogs"
EARTH_SEARCH = "https://earth-search.aws.element84.com/v1/search"
SENTINEL_COG_HOSTS = {"sentinel-cogs.s3.us-west-2.amazonaws.com", "sentinel-cogs.s3.amazonaws.com"}
SentinelProvider = Literal["earth_search", "planetary_computer"]
SENTINEL_SOURCES = {
    "earth_search": "Earth Search/Sentinel-2 L2A",
    "planetary_computer": "Microsoft Planetary Computer/Sentinel-2 L2A",
}

# Thresholds de detecção (calibrados para bioma amazônico)
NDVI_FLORESTA       = 0.55   # acima = floresta saudável
NDVI_DEGRADADA      = 0.30   # abaixo = vegetação degradada
NDVI_DESMATADO      = 0.15   # abaixo = solo exposto
NBR_QUEIMADA        = -0.15  # abaixo = cicatriz de fogo
BSI_SOLO_EXPOSTO    = 0.05   # acima = solo exposto
NDWI_AGUA           = 0.10   # acima = presença de água (garimpo)
MUDANCA_NDVI_MIN    = 0.25   # queda mínima para gerar alerta
ROAD_MIN_PIXELS     = 30     # comprimento mínimo de estrada (pixels × 10m)
GARIMPO_MIN_AREA    = 0.5    # hectares mínimos para alerta de garimpo

# ══════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ══════════════════════════════════════════════════════════════════════

@dataclass
class CenaS2:
    """Metadados de uma cena Sentinel-2"""
    tile_id:        str
    data:           str         # YYYY-MM-DD
    cobertura_nuvem: float      # 0-100%
    url_b04:        str         # Red
    url_b08:        str         # NIR
    url_b11:        str         # SWIR1
    url_b12:        str         # SWIR2
    url_scl:        str         # Scene Classification
    lat_min:        float
    lat_max:        float
    lon_min:        float
    lon_max:        float
    fonte:          str = "Copernicus/AWS"


@dataclass
class IndicesEspectrais:
    """Índices espectrais calculados de uma cena"""
    tile_id:  str
    data:     str
    ndvi:     np.ndarray = field(default_factory=lambda: np.array([]))
    nbr:      np.ndarray = field(default_factory=lambda: np.array([]))
    bsi:      np.ndarray = field(default_factory=lambda: np.array([]))
    evi:      np.ndarray = field(default_factory=lambda: np.array([]))
    ndwi:     np.ndarray = field(default_factory=lambda: np.array([]))
    mascara_nuvem: np.ndarray = field(default_factory=lambda: np.array([]))
    shape:    Tuple = (0, 0)
    resolucao_m: float = 10.0


@dataclass
class AlertaSatelite:
    """Alerta gerado pela análise de imagens de satélite"""
    id:             str
    tipo:           str      # DESMATAMENTO / ESTRADA / GARIMPO / QUEIMADA
    lat:            float
    lon:            float
    area_ha:        float
    confianca:      float    # 0-1
    tile_id:        str
    data_deteccao:  str
    data_imagem:    str
    ndvi_atual:     float
    ndvi_baseline:  float
    delta_ndvi:     float
    estado:         str
    municipio:      str
    overlap_ti:     Optional[str]
    artigo_legal:   str
    hash_alerta:    str = ""
    fonte:          str = "GAIA/Sentinel-2"

    def __post_init__(self):
        rec = f"{self.tile_id}|{self.data_imagem}|{self.lat:.4f}|{self.lon:.4f}|{self.tipo}"
        self.hash_alerta = hashlib.sha256(rec.encode()).hexdigest()[:16]

    def nivel(self) -> str:
        if self.confianca >= 0.80: return "CRÍTICO"
        if self.confianca >= 0.60: return "ALTO"
        if self.confianca >= 0.40: return "MÉDIO"
        return "BAIXO"


# ══════════════════════════════════════════════════════════════════════
# CONECTOR STAC — COPERNICUS DATA SPACE
# ══════════════════════════════════════════════════════════════════════

def buscar_cenas_stac(
    lat: float, lon: float,
    raio_km: float = 30,
    dias_back: int = 5,
    max_nuvem: float = 20.0,
) -> List[CenaS2]:
    """
    Busca cenas Sentinel-2 recentes via STAC API Copernicus.
    Sem autenticação para consulta do catálogo.

    NOTA: Bloqueado no sandbox (IP GCP). Funciona no Cloud Shell.
    """
    delta = raio_km / 111  # graus
    bbox  = [lon-delta, lat-delta, lon+delta, lat+delta]
    data_ini = (datetime.now()-timedelta(days=dias_back)).strftime("%Y-%m-%dT00:00:00Z")
    data_fim = datetime.now().strftime("%Y-%m-%dT23:59:59Z")

    params = urllib.parse.urlencode({
        "bbox": ",".join(map(str, bbox)),
        "datetime": f"{data_ini}/{data_fim}",
        "limit": 10,
    })
    url = f"{STAC_BASE}/collections/sentinel-2-l2a/items?{params}"

    logger.info(f"STAC: buscando cenas em bbox={bbox} período={data_ini[:10]}→{data_fim[:10]}")

    try:
        req  = urllib.request.Request(
            url, headers={"User-Agent": "GAIA-EnvMon/2.0 (TheTRIBE)"}
        )
        resp = urllib.request.urlopen(req, timeout=20)
        data = json.loads(resp.read())
    except Exception as e:
        logger.warning(f"STAC falhou: {e} (esperado no sandbox — usar Cloud Shell)")
        return []

    cenas = []
    for feat in data.get("features", []):
        props  = feat.get("properties", {})
        assets = feat.get("assets", {})
        geo    = feat.get("bbox", [lon-delta, lat-delta, lon+delta, lat+delta])
        nuvem  = float(props.get("eo:cloud_cover", 100))

        if nuvem > max_nuvem:
            continue

        def asset_url(keys):
            for k in keys:
                if k in assets:
                    return assets[k].get("href", "")
            return ""

        cenas.append(CenaS2(
            tile_id=props.get("s2:mgrs_tile", "UNKNOWN"),
            data=props.get("datetime", "")[:10],
            cobertura_nuvem=nuvem,
            url_b04=asset_url(["B04", "red", "b04"]),
            url_b08=asset_url(["B08", "nir", "b08"]),
            url_b11=asset_url(["B11", "swir16", "b11"]),
            url_b12=asset_url(["B12", "swir22", "b12"]),
            url_scl=asset_url(["SCL", "scl"]),
            lat_min=geo[1], lat_max=geo[3],
            lon_min=geo[0], lon_max=geo[2],
        ))

    logger.info(f"STAC: {len(cenas)} cenas disponíveis (cobertura ≤ {max_nuvem}%)")
    return cenas


def buscar_cenas_aws(
    tile_id: str,
    ano: int = None, mes: int = None,
) -> List[CenaS2]:
    """
    Busca cenas Sentinel-2 no AWS Open Data Registry.
    COGs públicos sem autenticação.

    URL pattern:
    s3://sentinel-cogs/sentinel-s2-l2a-cogs/{utm_zone}/{lat_band}/{grid_sq}/{year}/{month}/{tile}/
    """
    if ano  is None: ano  = datetime.now().year
    if mes  is None: mes  = datetime.now().month

    # Parse tile_id: ex "21LYH" → zone=21, lat_band=L, grid_sq=YH
    zone     = tile_id[:2]
    lat_band = tile_id[2]
    grid_sq  = tile_id[3:]

    base = f"{AWS_S2_BASE}/{zone}/{lat_band}/{grid_sq}/{ano}/{mes}"
    url  = f"https://sentinel-cogs.s3.us-west-2.amazonaws.com/sentinel-s2-l2a-cogs/{zone}/{lat_band}/{grid_sq}/{ano}/{mes}/"

    try:
        req  = urllib.request.Request(url, headers={"User-Agent": "GAIA-EnvMon/2.0"})
        resp = urllib.request.urlopen(req, timeout=15)
        # ListBucketResult XML — parsear básico
        body = resp.read().decode("utf-8")
        import re
        tiles = re.findall(r'<Key>([^<]+/TCI\.tif)</Key>', body)

        cenas = []
        for tile_path in tiles[:5]:
            tile_name = tile_path.split("/")[-2]
            data_str  = tile_name.split("_")[2][:8]
            data_fmt  = f"{data_str[:4]}-{data_str[4:6]}-{data_str[6:]}"
            base_path = "/".join(tile_path.split("/")[:-1])
            base_url  = f"https://sentinel-cogs.s3.us-west-2.amazonaws.com/{base_path}"

            cenas.append(CenaS2(
                tile_id=tile_id,
                data=data_fmt,
                cobertura_nuvem=0,  # verificar no SCL depois
                url_b04=f"{base_url}/B04.tif",
                url_b08=f"{base_url}/B08.tif",
                url_b11=f"{base_url}/B11.tif",
                url_b12=f"{base_url}/B12.tif",
                url_scl=f"{base_url}/SCL.tif",
                lat_min=-10, lat_max=0, lon_min=-70, lon_max=-40,
                fonte="AWS/Sentinel-2-COGs",
            ))
        logger.info(f"AWS: {len(cenas)} cenas para tile {tile_id} {ano}/{mes}")
        return cenas

    except Exception as e:
        logger.warning(f"AWS S3 {tile_id}: {e}")
        return []


# ══════════════════════════════════════════════════════════════════════
# LEITURA DE BANDAS (COG)
# ══════════════════════════════════════════════════════════════════════

def ler_banda_cog(url: str, bbox: Tuple = None) -> Optional[np.ndarray]:
    """
    Lê uma banda de um COG (Cloud Optimized GeoTIFF) via URL.
    Lê apenas o tile/overview necessário — não baixa o arquivo inteiro.
    """
    if not HAS_RASTERIO:
        logger.warning("rasterio não disponível")
        return None
    try:
        with rasterio.open(url) as src:
            if bbox:
                from rasterio.mask import mask as rio_mask
                from shapely.geometry import box
                geom = [box(*bbox).__geo_interface__]
                data, _ = rio_mask(src, geom, crop=True, nodata=0)
                return data[0].astype(np.float32)
            else:
                # Ler overview (baixa resolução) se disponível
                ovr = src.overviews(1)
                if ovr:
                    data = src.read(1, out_shape=(
                        512, int(512 * src.width / src.height)
                    ))
                else:
                    data = src.read(1)
                return data.astype(np.float32)
    except Exception as e:
        logger.warning(f"Leitura COG {url[:50]}: {e}")
        return None


def carregar_indices(cena: CenaS2, bbox: Tuple = None) -> Optional[IndicesEspectrais]:
    """
    Baixa bandas e calcula todos os índices espectrais.
    """
    logger.info(f"Carregando bandas: {cena.tile_id} {cena.data}")

    b04 = ler_banda_cog(cena.url_b04, bbox)
    b08 = ler_banda_cog(cena.url_b08, bbox)
    b11 = ler_banda_cog(cena.url_b11, bbox)
    b12 = ler_banda_cog(cena.url_b12, bbox)

    if b04 is None or b08 is None:
        logger.warning("Bandas essenciais (B04/B08) indisponíveis")
        return None

    # Normalizar (Sentinel-2 L2A: escala 0-10000)
    def norm(b): return np.clip(b / 10000.0, 0, 1).astype(np.float32)
    b04 = norm(b04); b08 = norm(b08)
    if b11 is not None: b11 = norm(b11)
    if b12 is not None: b12 = norm(b12)

    eps = 1e-10

    # NDVI
    ndvi = (b08 - b04) / (b08 + b04 + eps)

    # NBR (Normalized Burn Ratio)
    nbr  = (b08 - b11) / (b08 + b11 + eps) if b11 is not None else np.zeros_like(ndvi)

    # BSI (Bare Soil Index)
    bsi = np.zeros_like(ndvi)
    if b11 is not None:
        bsi = ((b11 + b04) - (b08)) / ((b11 + b04) + b08 + eps)

    # EVI
    evi = 2.5 * (b08 - b04) / (b08 + 6*b04 - 7.5*0.03 + 1 + eps)  # B02~0.03 médio
    evi = np.clip(evi, -1, 1)

    # NDWI (presença de água — proxy para garimpo aluvial)
    ndwi = (0.03 - b08) / (0.03 + b08 + eps)  # aproximação sem B03

    # Máscara de nuvens (do SCL)
    mascara = np.zeros_like(ndvi, dtype=bool)
    if cena.url_scl:
        scl = ler_banda_cog(cena.url_scl, bbox)
        if scl is not None:
            # SCL: 4=vegetação, 5=solo, 6=água, 7=nuvem baixa, 8/9=nuvem
            mascara = np.isin(scl, [7, 8, 9, 10])

    return IndicesEspectrais(
        tile_id=cena.tile_id, data=cena.data,
        ndvi=ndvi, nbr=nbr, bsi=bsi, evi=evi, ndwi=ndwi,
        mascara_nuvem=mascara,
        shape=ndvi.shape,
        resolucao_m=10.0,
    )


# ══════════════════════════════════════════════════════════════════════
# DADOS SINTÉTICOS DA DEMONSTRAÇÃO
# ══════════════════════════════════════════════════════════════════════

def gerar_indices_sinteticos(
    lat: float, lon: float, raio_km: float = 30, seed: int = 42
) -> IndicesEspectrais:
    """
    Gera índices espectrais sintéticos calibrados para testar os detectores.
    Baseado em assinaturas espectrais reais da Amazônia documentadas na literatura.

    Padrões embutidos (para validação do pipeline):
      - Floresta densa: NDVI~0.8
      - Polígono de desmatamento: NDVI~0.1, BSI~0.2
      - Estrada clandestina: NDVI~0.05 em linha
      - Garimpo: BSI~0.3, NDWI~0.2
      - Queimada: NBR~-0.4
    """
    rng = np.random.default_rng(seed)
    N   = 512   # 512×512 pixels @ 10m = ~26km²

    # Base: floresta densa (NDVI alto + ruído)
    ndvi = np.clip(
        rng.normal(0.78, 0.06, (N, N)).astype(np.float32),
        0, 1
    )
    nbr  = np.clip(rng.normal(0.35, 0.05, (N, N)).astype(np.float32), -1, 1)
    bsi  = np.clip(rng.normal(-0.10, 0.04, (N, N)).astype(np.float32), -1, 1)
    ndwi = np.clip(rng.normal(-0.20, 0.05, (N, N)).astype(np.float32), -1, 1)

    # Polígono de desmatamento recente (bloco irregular)
    y0, x0 = 100, 150; h, w = 80, 120
    mask_demat = np.zeros((N,N), bool)
    mask_demat[y0:y0+h, x0:x0+w] = True
    # Adicionar irregularidade
    noise = rng.random((N,N)) < 0.3
    mask_demat &= ~noise
    ndvi[mask_demat] = rng.uniform(0.05, 0.18, mask_demat.sum()).astype(np.float32)
    bsi[mask_demat]  = rng.uniform(0.15, 0.28, mask_demat.sum()).astype(np.float32)
    nbr[mask_demat]  = rng.uniform(-0.05, 0.10, mask_demat.sum()).astype(np.float32)

    # Estrada clandestina (linha diagonal de baixo NDVI)
    for i in range(N):
        j = int(300 + i * 0.4)
        if 0 <= j < N:
            for dj in range(-3, 4):
                if 0 <= j+dj < N:
                    ndvi[i, j+dj] = float(rng.uniform(0.03, 0.12))
                    bsi[i,  j+dj] = float(rng.uniform(0.18, 0.35))

    # Garimpo (área pequena com água + solo exposto)
    y_g, x_g = 350, 80; r_g = 20
    yy, xx = np.ogrid[:N, :N]
    mask_garimpo = (yy-y_g)**2 + (xx-x_g)**2 < r_g**2
    ndvi[mask_garimpo] = rng.uniform(0.02, 0.10, mask_garimpo.sum()).astype(np.float32)
    bsi[mask_garimpo]  = rng.uniform(0.25, 0.40, mask_garimpo.sum()).astype(np.float32)
    ndwi[mask_garimpo] = rng.uniform(0.15, 0.35, mask_garimpo.sum()).astype(np.float32)

    # Cicatriz de queimada (NBR negativo)
    y_q, x_q = 420, 300; h_q, w_q = 60, 90
    ndvi[y_q:y_q+h_q, x_q:x_q+w_q] = rng.uniform(0.05, 0.20, (h_q,w_q)).astype(np.float32)
    nbr[y_q:y_q+h_q,  x_q:x_q+w_q] = rng.uniform(-0.45,-0.20, (h_q,w_q)).astype(np.float32)
    bsi[y_q:y_q+h_q,  x_q:x_q+w_q] = rng.uniform(0.10, 0.25, (h_q,w_q)).astype(np.float32)

    evi = np.clip(ndvi * 0.85 + rng.normal(0,0.03,(N,N)).astype(np.float32), -1, 1)

    return IndicesEspectrais(
        tile_id="21LYH_SINTETICO",
        data=datetime.now().strftime("%Y-%m-%d"),
        ndvi=ndvi, nbr=nbr, bsi=bsi, evi=evi, ndwi=ndwi,
        mascara_nuvem=np.zeros((N,N), bool),
        shape=(N,N), resolucao_m=10.0,
    )


def gerar_baseline_sintetico(seed: int = 99) -> np.ndarray:
    """
    NDVI baseline — mediana de um ano de imagens sem desmatamento.
    Em produção: calcular sobre 12 meses de cenas do mesmo tile.
    """
    rng = np.random.default_rng(seed)
    N   = 512
    return np.clip(rng.normal(0.78, 0.04, (N,N)).astype(np.float32), 0, 1)


# ══════════════════════════════════════════════════════════════════════
# DETECTORES
# ══════════════════════════════════════════════════════════════════════

def detectar_desmatamento(
    indices: IndicesEspectrais,
    baseline_ndvi: np.ndarray,
    lat_min: float, lat_max: float,
    lon_min: float, lon_max: float,
    estado: str = "PA",
) -> List[AlertaSatelite]:
    """
    Detecção de desmatamento por queda de NDVI vs baseline histórico.
    Baseline = mediana de 12 meses de imagens sem nuvem do mesmo tile.
    """
    ndvi   = indices.ndvi
    mascara = indices.mascara_nuvem

    if ndvi.shape != baseline_ndvi.shape:
        # Redimensionar baseline se necessário
        from scipy.ndimage import zoom
        fator = ndvi.shape[0] / baseline_ndvi.shape[0]
        baseline_ndvi = zoom(baseline_ndvi, fator)

    delta = baseline_ndvi - ndvi  # positivo = perdeu vegetação

    # Máscara de detecção
    demat = (
        (delta >= MUDANCA_NDVI_MIN) &   # queda significativa de NDVI
        (baseline_ndvi >= NDVI_FLORESTA) &  # era floresta antes
        (ndvi <= NDVI_DEGRADADA) &       # agora degradado/desmatado
        (~mascara)                        # sem nuvem
    )

    if not demat.any():
        return []

    # Agrupar pixels contíguos (componentes conectados)
    labeled, n_comp = label(demat)
    alertas = []
    H, W    = ndvi.shape
    res     = indices.resolucao_m

    for comp_id in range(1, n_comp+1):
        comp_mask = labeled == comp_id
        n_pixels  = comp_mask.sum()
        area_ha   = (n_pixels * res * res) / 10000

        if area_ha < 0.5:  # mínimo 0.5 ha
            continue

        # Centroide em coordenadas geo
        ys, xs = np.where(comp_mask)
        cy = ys.mean() / H; cx = xs.mean() / W
        lat = lat_max - cy * (lat_max - lat_min)
        lon = lon_min + cx * (lon_max - lon_min)

        ndvi_atual    = float(ndvi[comp_mask].mean())
        ndvi_base     = float(baseline_ndvi[comp_mask].mean())
        delta_med     = float(delta[comp_mask].mean())

        # Confiança baseada na magnitude e consistência da queda
        confianca = min(
            0.95,
            0.5 * (delta_med / 0.5) +        # peso da queda
            0.3 * min(area_ha / 10, 1.0) +   # peso da área
            0.2 * (1 - ndvi_atual / 0.3)     # peso do estado atual
        )

        ti_proxima = _ti_proxima(lat, lon)
        alertas.append(AlertaSatelite(
            id=f"SAT-DEMAT-{indices.tile_id}-{comp_id:04d}",
            tipo="DESMATAMENTO",
            lat=round(lat,5), lon=round(lon,5),
            area_ha=round(area_ha,2),
            confianca=round(confianca,3),
            tile_id=indices.tile_id,
            data_deteccao=datetime.now().strftime("%Y-%m-%d"),
            data_imagem=indices.data,
            ndvi_atual=round(ndvi_atual,3),
            ndvi_baseline=round(ndvi_base,3),
            delta_ndvi=round(delta_med,3),
            estado=estado,
            municipio=_municipio_por_coords(lat,lon),
            overlap_ti=ti_proxima,
            artigo_legal=(
                "Art. 231 §2º CF/88 — invasão de TI" if ti_proxima else
                "Art. 50 Lei 9.605/98 — destruição de floresta"
            ),
        ))

    logger.info(f"Desmatamento: {len(alertas)} polígonos detectados")
    return sorted(alertas, key=lambda a: a.area_ha, reverse=True)


def detectar_estradas(
    indices: IndicesEspectrais,
    lat_min: float, lat_max: float,
    lon_min: float, lon_max: float,
    estado: str = "PA",
) -> List[AlertaSatelite]:
    """
    Detecção de estradas clandestinas por análise morfológica.

    Estradas têm assinatura espectral característica:
    - BSI alto (solo exposto / cascalho)
    - NDVI baixo em padrão LINEAR
    - Largura típica: 4-8m (menos de 1 pixel a 10m/pixel)
    - Comprimento: centenas a milhares de metros

    Algoritmo:
    1. Threshold BSI + NDVI baixo → máscara de solo exposto
    2. Esqueletonização morfológica → extrai estrutura linear
    3. Filtrar por elongation ratio → só elementos lineares
    4. Gerar alerta para segmentos > ROAD_MIN_PIXELS
    """
    ndvi    = indices.ndvi
    bsi     = indices.bsi
    mascara = indices.mascara_nuvem

    # Máscara de solo exposto baixo-NDVI
    solo_exposto = (
        (ndvi < NDVI_DEGRADADA) &
        (bsi > BSI_SOLO_EXPOSTO) &
        (~mascara)
    )

    if not solo_exposto.any():
        return []

    # Fechar pequenos buracos (ruído)
    solo_fechado = ndimage.binary_closing(solo_exposto, iterations=2)

    # Esqueletonizar → extrair linhas
    if HAS_SKIMAGE:
        skeleton = skeletonize(solo_fechado)
    else:
        # Fallback: erosão iterativa
        skeleton = binary_erosion(solo_fechado, iterations=3)

    # Rotular componentes e filtrar por linearidade
    if HAS_SKIMAGE:
        labeled_sk = sk_label(skeleton)
        regioes    = regionprops(labeled_sk)
    else:
        labeled_sk, n = label(skeleton)
        # Fallback simplificado sem regionprops
        regioes = []

    alertas   = []
    H, W      = ndvi.shape
    res       = indices.resolucao_m

    if HAS_SKIMAGE:
        for reg in regioes:
            n_pixels = reg.area
            if n_pixels < ROAD_MIN_PIXELS:
                continue

            # Elongation: maior eixo / menor eixo
            if reg.minor_axis_length < 1:
                continue
            elongation = reg.major_axis_length / (reg.minor_axis_length + 1e-5)
            if elongation < 8:  # estradas têm alta razão comprimento/largura
                continue

            comprimento_m = reg.major_axis_length * res
            cy = reg.centroid[0] / H; cx = reg.centroid[1] / W
            lat = lat_max - cy * (lat_max - lat_min)
            lon = lon_min + cx * (lon_max - lon_min)

            confianca = min(0.90, 0.4 + 0.4*(elongation/30) + 0.2*(comprimento_m/5000))
            ti_proxima = _ti_proxima(lat, lon)

            alertas.append(AlertaSatelite(
                id=f"SAT-ROAD-{indices.tile_id}-{reg.label:04d}",
                tipo="ESTRADA_CLANDESTINA",
                lat=round(lat,5), lon=round(lon,5),
                area_ha=round(comprimento_m * 8 / 10000, 2),  # ~8m largura
                confianca=round(confianca,3),
                tile_id=indices.tile_id,
                data_deteccao=datetime.now().strftime("%Y-%m-%d"),
                data_imagem=indices.data,
                ndvi_atual=float(ndvi[labeled_sk==reg.label].mean()),
                ndvi_baseline=0.75,
                delta_ndvi=0.0,
                estado=estado,
                municipio=_municipio_por_coords(lat,lon),
                overlap_ti=ti_proxima,
                artigo_legal=(
                    "Art. 231 §2º CF/88 — abertura de via em TI" if ti_proxima else
                    "Art. 38 Lei 9.605/98 — destruição de floresta pública"
                ),
            ))
    else:
        # Fallback sem skimage: detectar regiões lineares via variance direcional
        for comp_id in range(1, labeled_sk.max()+1 if hasattr(labeled_sk,'max') else 0):
            comp = labeled_sk == comp_id
            if comp.sum() < ROAD_MIN_PIXELS:
                continue
            ys, xs = np.where(comp)
            lat = lat_max - (ys.mean()/H)*(lat_max-lat_min)
            lon = lon_min  + (xs.mean()/W)*(lon_max-lon_min)
            alertas.append(AlertaSatelite(
                id=f"SAT-ROAD-{indices.tile_id}-{comp_id:04d}",
                tipo="ESTRADA_CLANDESTINA",
                lat=round(lat,5), lon=round(lon,5),
                area_ha=round(comp.sum()*res*res/10000,2),
                confianca=0.55,
                tile_id=indices.tile_id,
                data_deteccao=datetime.now().strftime("%Y-%m-%d"),
                data_imagem=indices.data,
                ndvi_atual=float(ndvi[comp].mean()),
                ndvi_baseline=0.75, delta_ndvi=0.0,
                estado=estado,
                municipio=_municipio_por_coords(lat,lon),
                overlap_ti=_ti_proxima(lat,lon),
                artigo_legal="Art. 38 Lei 9.605/98 — destruição de floresta",
            ))

    logger.info(f"Estradas: {len(alertas)} segmentos detectados")
    return sorted(alertas, key=lambda a: a.confianca, reverse=True)


def detectar_garimpo(
    indices: IndicesEspectrais,
    lat_min: float, lat_max: float,
    lon_min: float, lon_max: float,
    estado: str = "PA",
) -> List[AlertaSatelite]:
    """
    Detecção de garimpo ilegal por assinatura espectral:
    - Solo altamente exposto (BSI alto)
    - Presença de água turva (NDWI positivo em área não-florestal)
    - NDVI próximo de zero

    Garimpo aluvial deixa uma assinatura inconfundível:
    lagos de rejeito (altamente reflexivos no SWIR),
    solo revolvido (BSI elevado) e
    ausência total de vegetação em padrão irregular.
    """
    ndvi    = indices.ndvi
    bsi     = indices.bsi
    ndwi    = indices.ndwi
    mascara = indices.mascara_nuvem

    garimpo = (
        (ndvi < 0.10) &           # sem vegetação
        (bsi > 0.20) &            # muito solo exposto
        (ndwi > NDWI_AGUA) &      # presença de água (rejeito/barragem)
        (~mascara)
    )

    if not garimpo.any():
        return []

    labeled, n_comp = label(garimpo)
    alertas = []
    H, W    = ndvi.shape
    res     = indices.resolucao_m

    for comp_id in range(1, n_comp+1):
        comp_mask = labeled == comp_id
        area_ha   = comp_mask.sum() * res * res / 10000

        if area_ha < GARIMPO_MIN_AREA:
            continue

        ys, xs = np.where(comp_mask)
        lat = lat_max - (ys.mean()/H) * (lat_max-lat_min)
        lon = lon_min  + (xs.mean()/W) * (lon_max-lon_min)

        bsi_med  = float(bsi[comp_mask].mean())
        ndwi_med = float(ndwi[comp_mask].mean())

        confianca = min(0.95, 0.4*(bsi_med/0.4) + 0.3*(ndwi_med/0.3) + 0.3*min(area_ha/5,1))
        ti_proxima = _ti_proxima(lat, lon)

        alertas.append(AlertaSatelite(
            id=f"SAT-GARIMPO-{indices.tile_id}-{comp_id:04d}",
            tipo="GARIMPO_ILEGAL",
            lat=round(lat,5), lon=round(lon,5),
            area_ha=round(area_ha,2),
            confianca=round(confianca,3),
            tile_id=indices.tile_id,
            data_deteccao=datetime.now().strftime("%Y-%m-%d"),
            data_imagem=indices.data,
            ndvi_atual=float(ndvi[comp_mask].mean()),
            ndvi_baseline=0.75,
            delta_ndvi=0.75-float(ndvi[comp_mask].mean()),
            estado=estado,
            municipio=_municipio_por_coords(lat,lon),
            overlap_ti=ti_proxima,
            artigo_legal=(
                "Art. 231 §2º CF/88 + Art. 2º Lei 7.805/89 — garimpo ilegal em TI"
                if ti_proxima else
                "Art. 2º Lei 7.805/89 — garimpo sem autorização. Art. 55 Lei 9.605/98"
            ),
        ))

    logger.info(f"Garimpo: {len(alertas)} áreas detectadas")
    return sorted(alertas, key=lambda a: a.area_ha, reverse=True)


def detectar_queimadas_recentes(
    indices: IndicesEspectrais,
    lat_min: float, lat_max: float,
    lon_min: float, lon_max: float,
    estado: str = "PA",
) -> List[AlertaSatelite]:
    """
    Detecção de cicatrizes de queimada via NBR.
    Complementa o FIRMS (que detecta fogo ativo) com cicatrizes pós-fogo.
    """
    nbr     = indices.nbr
    ndvi    = indices.ndvi
    mascara = indices.mascara_nuvem

    queimada = (
        (nbr < NBR_QUEIMADA) &
        (ndvi < NDVI_FLORESTA) &
        (~mascara)
    )

    if not queimada.any():
        return []

    labeled, n_comp = label(queimada)
    alertas = []
    H, W    = ndvi.shape
    res     = indices.resolucao_m

    for comp_id in range(1, n_comp+1):
        comp_mask = labeled == comp_id
        area_ha   = comp_mask.sum() * res * res / 10000
        if area_ha < 1.0:
            continue

        ys, xs = np.where(comp_mask)
        lat = lat_max - (ys.mean()/H) * (lat_max-lat_min)
        lon = lon_min  + (xs.mean()/W) * (lon_max-lon_min)

        nbr_med   = float(nbr[comp_mask].mean())
        confianca = min(0.92, 0.5 + abs(nbr_med)/0.5 * 0.4 + 0.1*min(area_ha/20,1))
        ti_proxima = _ti_proxima(lat, lon)

        alertas.append(AlertaSatelite(
            id=f"SAT-QUEIMADA-{indices.tile_id}-{comp_id:04d}",
            tipo="QUEIMADA_RECENTE",
            lat=round(lat,5), lon=round(lon,5),
            area_ha=round(area_ha,2),
            confianca=round(confianca,3),
            tile_id=indices.tile_id,
            data_deteccao=datetime.now().strftime("%Y-%m-%d"),
            data_imagem=indices.data,
            ndvi_atual=float(ndvi[comp_mask].mean()),
            ndvi_baseline=0.75,
            delta_ndvi=float(0.75-ndvi[comp_mask].mean()),
            estado=estado,
            municipio=_municipio_por_coords(lat,lon),
            overlap_ti=ti_proxima,
            artigo_legal=(
                "Art. 231 CF/88 + Art. 41 Lei 9.605/98 — incêndio em TI"
                if ti_proxima else
                "Art. 41 Lei 9.605/98 — provocar incêndio em floresta"
            ),
        ))

    logger.info(f"Queimadas recentes: {len(alertas)} cicatrizes detectadas")
    return sorted(alertas, key=lambda a: a.area_ha, reverse=True)


# ══════════════════════════════════════════════════════════════════════
# HELPERS GEOGRÁFICOS
# ══════════════════════════════════════════════════════════════════════

_TIS_REF = [
    ("Yanomami",       2.5,  -63.0, 4.0),
    ("Kayapó",        -6.0,  -53.0, 2.5),
    ("Arariboia",     -4.2,  -45.5, 1.0),
    ("Uru-Eu-Wau-Wau",-10.0,-62.5, 1.8),
    ("Ituna/Itatá",  -2.8,  -52.7, 0.5),
    ("T.Bacajá",     -3.8,  -51.5, 1.5),
]

def _ti_proxima(lat: float, lon: float, raio_km: float = 30) -> Optional[str]:
    def hav(a,b,c,d):
        R=6371; dl=math.radians(c-a); dlo=math.radians(d-b)
        x=math.sin(dl/2)**2+math.cos(math.radians(a))*math.cos(math.radians(c))*math.sin(dlo/2)**2
        return R*2*math.asin(math.sqrt(x))
    for nome,tl,tlo,rlon in _TIS_REF:
        if hav(lat,lon,tl,tlo) <= raio_km + rlon*111:
            return nome
    return None

def _municipio_por_coords(lat: float, lon: float) -> str:
    refs = [
        (-4.5,-53.8,"Altamira/PA"),(-5.2,-55.0,"Itaituba/PA"),
        (-8.0,-63.5,"Porto Velho/RO"),(-3.8,-46.5,"Grajaú/MA"),
        (-6.5,-52.0,"São Félix do Xingu/PA"),(-7.0,-54.5,"Novo Progresso/PA"),
    ]
    best,bdist = "Amazônia Legal", 999
    for rl,rlo,nm in refs:
        d = math.sqrt((lat-rl)**2+(lon-rlo)**2)
        if d < bdist: bdist,best = d,nm
    return best


# ══════════════════════════════════════════════════════════════════════
# ENGINE PRINCIPAL
# ══════════════════════════════════════════════════════════════════════

class SatelliteUnavailable(RuntimeError):
    """A análise observada não reúne os insumos necessários."""


@dataclass(frozen=True)
class CenaObservada:
    id: str
    data: date
    bandas: dict[str, tuple[str, float, float]]
    provedor: SentinelProvider = "earth_search"


@dataclass
class ObservacaoSatelite:
    alertas: list[AlertaSatelite]
    cena_atual: str
    data_atual: str
    cenas_referencia: list[dict[str, str]]
    cobertura_comparada_pct: float
    resolucao_m: float
    fonte: str


def _cenas_observadas(bbox, inicio: date, fim: date,
                      provedor: SentinelProvider = "earth_search") -> list[CenaObservada]:
    from raster_access import PLANETARY_STAC, earth_search_reflectance, planetary_reflectance

    planetary = provedor == "planetary_computer"
    query = {
        "collections": ["sentinel-2-l2a"],
        "bbox": bbox,
        "datetime": f"{inicio.isoformat()}T00:00:00Z/{fim.isoformat()}T23:59:59Z",
        "query": {"eo:cloud_cover": {"lte": 50}},
        "limit": 40,
    }
    request = urllib.request.Request(
        f"{PLANETARY_STAC}/search" if planetary else EARTH_SEARCH, data=json.dumps(query).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "GAIA-EnvMon/2.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            features = json.load(response)["features"]
    except (OSError, TypeError, ValueError, KeyError) as exc:
        raise SatelliteUnavailable(f"Catálogo {SENTINEL_SOURCES[provedor]} indisponível.") from exc
    if not isinstance(features, list):
        raise SatelliteUnavailable("O catálogo Sentinel-2 retornou um formato inesperado.")

    scenes = []
    for feature in features:
        try:
            properties = feature["properties"]
            captured = date.fromisoformat(properties["datetime"][:10])
            if not inicio <= captured <= fim:
                continue
            bands = {}
            for name in ("red", "nir", "scl"):
                if planetary:
                    key = {"red": "B04", "nir": "B08", "scl": "SCL"}[name]
                    if key not in feature["assets"]:
                        break
                    scale, offset = (1.0, 0.0) if name == "scl" else planetary_reflectance(properties)
                    bands[name] = (key, scale, offset)
                    continue
                asset = feature["assets"][name]
                url = urllib.parse.urlsplit(asset["href"])
                if url.scheme != "https" or url.hostname not in SENTINEL_COG_HOSTS:
                    break
                if name == "scl":
                    bands[name] = (url.geturl(), 1.0, 0.0)
                    continue
                metadata = asset["raster:bands"][0]
                scale, offset = earth_search_reflectance(metadata, properties)
                bands[name] = (url.geturl(), scale, offset)
            if len(bands) == 3:
                scenes.append(CenaObservada(str(feature["id"]), captured, bands, provedor))
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            continue
    return scenes


def _ler_ndvi_observado(cena, crs, transform, shape, bbox) -> np.ndarray | None:
    from rasterio.enums import Resampling
    from rasterio.warp import reproject
    from raster_access import open_planetary_crop, open_raster

    def read_band(item):
        name, (url, scale, offset) = item
        destination = np.full(shape, np.nan, dtype=np.float32)
        categorical = name == "scl"
        with rasterio.Env(GDAL_HTTP_TIMEOUT="20", GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
            if cena.provedor == "planetary_computer":
                raster = open_planetary_crop(rasterio, cena.id, url, bbox, shape, categorical=categorical)
            else:
                raster = open_raster(rasterio, url)
            with raster as source:
                reproject(
                    source=rasterio.band(source, 1), destination=destination,
                    src_nodata=source.nodata if source.nodata is not None else 0,
                    dst_crs=crs, dst_transform=transform, dst_nodata=np.nan,
                    resampling=Resampling.nearest if categorical else Resampling.bilinear,
                )
        return name, destination * scale + offset

    try:
        with ThreadPoolExecutor(max_workers=3) as executor:
            bands = dict(executor.map(read_band, cena.bandas.items()))
    except (ImportError, OSError, TypeError, ValueError, rasterio.errors.RasterioError) as exc:
        logger.info("Cena Sentinel-2 %s indisponível (%s)", cena.id, type(exc).__name__)
        return None

    red, nir, scl = (bands[name] for name in ("red", "nir", "scl"))
    valid = np.isin(scl, [4, 5, 6]) & np.isfinite(red) & np.isfinite(nir)
    valid &= (red >= 0) & (nir >= 0) & (red + nir > 0)
    return np.divide(nir - red, nir + red, out=np.full(shape, np.nan, dtype=np.float32), where=valid)


def _alertas_ndvi_observado(atual, referencia, cena, estado, crs, transform, resolucao):
    from rasterio.transform import xy
    from rasterio.warp import transform as transform_coords

    queda = referencia - atual
    mask = (queda >= MUDANCA_NDVI_MIN) & (referencia >= NDVI_FLORESTA) & (atual <= NDVI_DEGRADADA)
    components, count = label(mask)
    if not count:
        return []
    pixels = np.arange(1, count + 1)
    counts = np.bincount(components.ravel(), minlength=count + 1)[1:]
    areas = counts * (resolucao ** 2 / 10_000)
    selected = areas >= 0.5
    if not selected.any():
        return []

    components_ids = pixels[selected]
    rows, columns = zip(*ndimage.center_of_mass(mask, components, components_ids))
    east, north = xy(transform, rows, columns)
    longitudes, latitudes = transform_coords(crs, "EPSG:4326", east, north)
    actual_values = ndimage.mean(atual, components, components_ids)
    baseline_values = ndimage.mean(referencia, components, components_ids)
    alertas = []
    for index, lat, lon, area, ndvi, baseline in zip(
        components_ids, latitudes, longitudes, areas[selected], actual_values, baseline_values
    ):
        delta = float(baseline - ndvi)
        score = min(0.95, delta + 0.3 * min(area / 10, 1) + 0.2 * (1 - ndvi / 0.3))
        alertas.append(AlertaSatelite(
            id=f"S2-NDVI-{cena.id}-{index:04d}", tipo="QUEDA_NDVI",
            lat=round(lat, 5), lon=round(lon, 5), area_ha=round(float(area), 2),
            confianca=round(float(score), 3), tile_id=cena.id,
            data_deteccao=datetime.now(timezone.utc).date().isoformat(),
            data_imagem=cena.data.isoformat(), ndvi_atual=round(float(ndvi), 3),
            ndvi_baseline=round(float(baseline), 3), delta_ndvi=round(delta, 3),
            estado=estado, municipio="", overlap_ti=None, artigo_legal="",
            fonte=SENTINEL_SOURCES[cena.provedor],
        ))
    return sorted(alertas, key=lambda alert: alert.confianca, reverse=True)


class SatelliteEngine:
    """Compara vegetação observada e executa os detectores sintéticos."""

    def analisar_observacoes(
        self, lat: float, lon: float, raio_km: float, estado: str, dias_back: int,
        data_referencia: date | None = None,
        *, provedor: SentinelProvider = "earth_search",
    ) -> ObservacaoSatelite:
        if not HAS_RASTERIO:
            raise SatelliteUnavailable("Leitura de imagens Sentinel-2 indisponível: instale rasterio.")
        if not (-84 <= lat <= 84 and -180 <= lon <= 180 and 0.25 <= raio_km <= 50 and 1 <= dias_back <= 30):
            raise ValueError("Parâmetros inválidos para análise Sentinel-2.")
        from rasterio.crs import CRS
        from rasterio.transform import from_bounds
        from rasterio.warp import transform_bounds

        radius = 1000 * raio_km
        size = min(1024, math.ceil(2 * radius / 20))
        resolution = 2 * radius / size
        shape = (size, size)
        crs = CRS.from_string(f"+proj=laea +lat_0={lat} +lon_0={lon} +datum=WGS84 +units=m")
        transform = from_bounds(-radius, -radius, radius, radius, size, size)
        bbox = transform_bounds(crs, "EPSG:4326", -radius, -radius, radius, radius)
        if bbox[2] - bbox[0] > 180 or bbox[0] > bbox[2]:
            raise SatelliteUnavailable("Use uma área Sentinel-2 que não atravesse o antimeridiano.")

        today = data_referencia or datetime.now(timezone.utc).date()
        scenes = _cenas_observadas(bbox, today - timedelta(days=dias_back), today, provedor)
        rows, columns = np.ogrid[:size, :size]
        circle = (rows + 0.5 - size / 2) ** 2 + (columns + 0.5 - size / 2) ** 2 <= (size / 2) ** 2
        minimum_pixels = int(np.count_nonzero(circle) * 0.25)
        for scene in sorted(scenes, key=lambda item: item.data, reverse=True)[:3]:
            current = _ler_ndvi_observado(scene, crs, transform, shape, bbox)
            if current is not None and np.count_nonzero(circle & np.isfinite(current)) >= minimum_pixels:
                break
        else:
            raise SatelliteUnavailable("Nenhuma cena Sentinel-2 recente cobre a área com pouco mascaramento.")

        target = scene.data - timedelta(days=365)
        historical = _cenas_observadas(bbox, target - timedelta(days=45), target + timedelta(days=45), provedor)
        reference = []
        dates_seen = set()
        ordered = sorted(historical, key=lambda item: abs(item.data - target))
        for previous in ordered[:8]:
            if previous.data in dates_seen:
                continue
            candidate = _ler_ndvi_observado(previous, crs, transform, shape, bbox)
            if candidate is None or np.count_nonzero(circle & np.isfinite(candidate)) < minimum_pixels:
                continue
            reference.append((previous, candidate))
            dates_seen.add(previous.data)
            if len(reference) >= 4:
                break
        if len(reference) < 2:
            raise SatelliteUnavailable("Histórico Sentinel-2 insuficiente para a mesma estação do ano.")

        stack = np.stack([candidate for _, candidate in reference])
        overlap = circle & np.isfinite(current) & (np.isfinite(stack).sum(axis=0) >= 2)
        if np.count_nonzero(overlap) < minimum_pixels:
            raise SatelliteUnavailable("As cenas Sentinel-2 não cobrem área comum suficiente para comparação.")
        baseline = np.full(shape, np.nan, dtype=np.float32)
        baseline[overlap] = np.nanmedian(stack[:, overlap], axis=0)
        alertas = _alertas_ndvi_observado(current, baseline, scene, estado, crs, transform, resolution)
        return ObservacaoSatelite(
            alertas, scene.id, scene.data.isoformat(),
            [{"id": previous.id, "data": previous.data.isoformat()} for previous, _ in reference],
            round(float(np.count_nonzero(overlap) / np.count_nonzero(circle) * 100), 1),
            round(resolution, 2), SENTINEL_SOURCES[provedor],
        )

    def analisar_tile(
        self,
        lat: float, lon: float,
        raio_km: float = 30,
        estado: str = "PA",
        sandbox: bool = True,
        dias_back: int = 5,
    ) -> List[AlertaSatelite]:
        if not sandbox:
            return self.analisar_observacoes(lat, lon, raio_km, estado, dias_back).alertas

        logger.info("SatelliteEngine: modo sandbox — índices sintéticos")
        indices = gerar_indices_sinteticos(lat, lon, raio_km)
        baseline = gerar_baseline_sintetico()
        delta = raio_km / 111
        bounds = (lat - delta, lat + delta, lon - delta, lon + delta)

        alertas = detectar_desmatamento(indices, baseline, *bounds, estado)
        alertas += detectar_estradas(indices, *bounds, estado)
        alertas += detectar_garimpo(indices, *bounds, estado)
        alertas += detectar_queimadas_recentes(indices, *bounds, estado)
        for alerta in alertas:
            alerta.fonte = "sandbox/synthetic"
        logger.info("SatelliteEngine: %d alertas sintéticos", len(alertas))
        return sorted(alertas, key=lambda alerta: alerta.confianca, reverse=True)


def gerar_relatorio_sat(alertas: List[AlertaSatelite], observacao: ObservacaoSatelite | None = None) -> str:
    now    = datetime.now().strftime("%Y-%m-%d %H:%M")
    tipos  = {}
    for a in alertas:
        tipos[a.tipo] = tipos.get(a.tipo,0)+1

    linhas = [
        "╔══════════════════════════════════════════════════════════════════╗",
        "║    GAIA · ANÁLISE DE SATÉLITE SENTINEL-2                         ║",
        f"║    {now:<62}║",
        ("║    CENAS OBSERVADAS · INDÍCIOS DE QUEDA DE VEGETAÇÃO             ║" if observacao else
         "║    MODO SANDBOX · DADOS SINTÉTICOS                              ║"),
        "╚══════════════════════════════════════════════════════════════════╝",
        "",
        f"  Total de alertas : {len(alertas)}",
    ]
    for tipo,n in sorted(tipos.items()):
        linhas.append(f"  {tipo:<25}: {n}")
    linhas += ["","━"*66,"  TOP ALERTAS (por confiança)","━"*66]

    for a in alertas[:10]:
        ti = f" ⚠ TI:{a.overlap_ti}" if a.overlap_ti else ""
        linhas += [
            f"\n  [{a.nivel()}] {a.tipo}{ti}",
            f"    ID       : {a.id}",
            f"    Localização: {a.lat:.4f}°, {a.lon:.4f}° · {a.municipio}",
            f"    Área     : {a.area_ha:.1f} ha",
            f"    Confiança: {a.confianca:.2f}",
            f"    NDVI     : {a.ndvi_atual:.3f} (era {a.ndvi_baseline:.3f}, Δ={a.delta_ndvi:.3f})",
            f"    Tile     : {a.tile_id} · Imagem: {a.data_imagem}",
            f"    Hash     : {a.hash_alerta}",
            f"    Legal    : {a.artigo_legal}",
        ]

    linhas += ["", "━"*66, "  METODOLOGIA", "━"*66]
    if observacao:
        referencias = ", ".join(f"{item['id']} ({item['data']})" for item in observacao.cenas_referencia)
        linhas += [
            f"  · Fonte {observacao.fonte}",
            f"  · Cena atual {observacao.cena_atual} ({observacao.data_atual})",
            f"  · Cenas de referência {referencias}",
            f"  · Grade de {observacao.resolucao_m} m, cobertura comparada de {observacao.cobertura_comparada_pct}%",
            "  · Queda de NDVI estimada com mediana histórica sazonal e máscara de nuvens.",
            "  · A confiança expressa uma pontuação heurística.",
            "  · Os indícios apontam perda de vegetação e precisam de confirmação temática e de campo.",
        ]
    else:
        linhas += [
            "  · Índices sintéticos de NDVI, NBR, BSI, EVI e NDWI",
            "  · Referência histórica simulada para demonstração",
            "  · Detectores de desmatamento, estrada, garimpo e queimada",
        ]
    linhas += [
        "",
        "╔══════════════════════════════════════════════════════════════════╗",
        "║  GAIA · SatelliteEngine · TheTRIBE                              ║",
        "╚══════════════════════════════════════════════════════════════════╝",
    ]
    return "\n".join(linhas)


def register_endpoints(app) -> None:
    try:
        from fastapi import Query as FQ, HTTPException
        from fastapi.responses import PlainTextResponse

        engine = SatelliteEngine()

        @app.get("/api/satellite/analisar")
        def sat_analisar(
            lat:     float = FQ(-8.0, ge=-84, le=84),
            lon:     float = FQ(-53.0, ge=-180, le=180),
            raio_km: float = FQ(30.0, ge=0.25, le=50),
            estado:  str   = FQ("PA"),
            sandbox: bool  = FQ(True),
            dias_back: int = FQ(15, ge=1, le=30),
            data_referencia: date | None = None,
            provedor: SentinelProvider = "earth_search",
        ):
            """Compara a vegetação observada ou executa os detectores de demonstração."""
            try:
                observacao = None if sandbox else engine.analisar_observacoes(
                    lat, lon, raio_km, estado, dias_back, data_referencia, provedor=provedor,
                )
                alertas = observacao.alertas if observacao else engine.analisar_tile(lat, lon, raio_km, estado)
                return {
                    "sandbox":       sandbox,
                    "fonte":         observacao.fonte if observacao else "sandbox/synthetic",
                    "metodo":        "detectores_sinteticos" if sandbox else "comparacao_sazonal_ndvi",
                    "observacao":    {
                        key: value for key, value in vars(observacao).items() if key != "alertas"
                    } if observacao else None,
                    "n_alertas":     len(alertas),
                    "quedas_ndvi":   sum(1 for a in alertas if a.tipo=="QUEDA_NDVI"),
                    "desmatamento":  sum(1 for a in alertas if a.tipo=="DESMATAMENTO"),
                    "estradas":      sum(1 for a in alertas if a.tipo=="ESTRADA_CLANDESTINA"),
                    "garimpo":       sum(1 for a in alertas if a.tipo=="GARIMPO_ILEGAL"),
                    "queimadas":     sum(1 for a in alertas if a.tipo=="QUEIMADA_RECENTE"),
                    "em_ti":         sum(1 for a in alertas if a.overlap_ti),
                    "area_total_ha": round(sum(a.area_ha for a in alertas),1),
                    "alertas":       [asdict(a) for a in alertas],
                }
            except SatelliteUnavailable as e:
                raise HTTPException(503, str(e)) from e

        @app.get("/api/satellite/report", response_class=PlainTextResponse)
        def sat_report(
            lat: float = FQ(-8.0, ge=-84, le=84), lon: float = FQ(-53.0, ge=-180, le=180),
            estado: str = FQ("PA"), sandbox: bool = FQ(True), raio_km: float = FQ(30, ge=0.25, le=50),
            dias_back: int = FQ(15, ge=1, le=30),
            data_referencia: date | None = None,
            provedor: SentinelProvider = "earth_search",
        ):
            try:
                observacao = None if sandbox else engine.analisar_observacoes(
                    lat, lon, raio_km, estado, dias_back, data_referencia, provedor=provedor,
                )
                alertas = observacao.alertas if observacao else engine.analisar_tile(lat, lon, raio_km, estado)
                return gerar_relatorio_sat(alertas, observacao)
            except SatelliteUnavailable as e:
                raise HTTPException(503, str(e)) from e

        logger.info("SatelliteEngine: endpoints em /api/satellite/")
    except ImportError:
        logger.warning("FastAPI não disponível")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--lat",    type=float, default=-8.0)
    parser.add_argument("--lon",    type=float, default=-53.0)
    parser.add_argument("--raio",   type=float, default=30.0)
    parser.add_argument("--estado", default="PA")
    parser.add_argument("--modo",   default="sandbox", choices=["sandbox","producao"])
    args = parser.parse_args()

    sandbox = (args.modo == "sandbox")

    print("="*66)
    print("GAIA · SatelliteEngine · Detecção via Sentinel-2")
    print(f"Modo: {'SANDBOX' if sandbox else 'PRODUÇÃO'}")
    print("="*66)

    engine  = SatelliteEngine()
    pontos  = [
        (-8.0,-53.0,"PA","Arco do Desmatamento"),
        (-3.8,-46.5,"MA","Arariboia/TI"),
        (-8.0,-63.5,"AM","BR-319"),
    ] if args.modo=="sandbox" else [
        (args.lat, args.lon, args.estado, "Ponto especificado")
    ]

    for lat,lon,est,desc in pontos:
        print(f"\n{'─'*60}")
        print(f"  Analisando: {desc} ({lat:.1f}°, {lon:.1f}°)")
        try:
            observacao = None if sandbox else engine.analisar_observacoes(lat, lon, args.raio, est, 15)
            alertas = observacao.alertas if observacao else engine.analisar_tile(lat, lon, args.raio, est)
        except (SatelliteUnavailable, ValueError) as e:
            parser.exit(status=1, message=f"{e}\n")
        print(gerar_relatorio_sat(alertas, observacao))
