"""Acesso a COGs por intervalos HTTP com a configuração TLS do ambiente."""

from contextlib import contextmanager
from functools import lru_cache
from math import isfinite
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen


PLANETARY_STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
PLANETARY_DATA = "https://planetarycomputer.microsoft.com/api/data/v1"


def earth_search_reflectance(metadata, properties):
    scale = float(metadata["scale"])
    offset = 0.0 if properties.get("earthsearch:boa_offset_applied") is True else float(metadata.get("offset", 0))
    if not isfinite(scale) or not isfinite(offset) or scale <= 0:
        raise ValueError("Calibração Sentinel-2 inválida.")
    return scale, offset


def planetary_reflectance(properties):
    """Converte números digitais Sentinel-2 L2A em reflectância de superfície."""
    baseline = float(properties["s2:processing_baseline"])
    if not isfinite(baseline) or baseline <= 0:
        raise ValueError("Baseline Sentinel-2 inválida.")
    return 0.0001, -0.1 if baseline >= 4 else 0.0


@contextmanager
def open_planetary_crop(rasterio, item, band, bbox, shape, *, categorical=False):
    """Lê uma banda original por meio do recorte GeoTIFF público do provedor."""
    height, width = shape
    bounds = ",".join(f"{coordinate:.8f}" for coordinate in bbox)
    method = "nearest" if categorical else "bilinear"
    query = urlencode({
        "collection": "sentinel-2-l2a", "item": item, "assets": band,
        "resampling": method, "reproject": method,
        "nodata": 0, "return_mask": "false",
    })
    url = f"{PLANETARY_DATA}/item/bbox/{bounds}/{width}x{height}.tif?{query}"
    # Uma banda Sentinel-2 UInt16 e a pequena sobrecarga do GeoTIFF.
    limit = 4 * width * height + 64 * 1024
    with urlopen(url, timeout=25) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Recorte Sentinel-2 excedeu o tamanho esperado.")
    with rasterio.io.MemoryFile(data) as memory, memory.open() as raster:
        if raster.shape != shape or raster.count != 1 or raster.crs is None:
            raise ValueError("O Planetary Computer devolveu um GeoTIFF incompatível.")
        yield raster


@lru_cache(maxsize=1)
def _http_filesystem():
    from aiohttp import ClientTimeout
    from fsspec.implementations.http import HTTPFileSystem

    return HTTPFileSystem(
        client_kwargs={"trust_env": True, "timeout": ClientTimeout(total=20)},
        block_size=256 * 1024,
    )


def open_raster(rasterio, path):
    if urlsplit(str(path)).scheme == "https":
        return rasterio.open(path, opener=_http_filesystem())
    return rasterio.open(path)
