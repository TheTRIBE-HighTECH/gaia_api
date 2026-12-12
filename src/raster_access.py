"""Acesso a COGs por intervalos HTTP com a configuração TLS do ambiente."""

from functools import lru_cache
from urllib.parse import urlsplit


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
