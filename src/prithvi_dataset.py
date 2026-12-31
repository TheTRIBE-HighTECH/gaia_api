"""Amostras com rótulo por polígono e recorte Sentinel-2 de 2,4 km, sem simulação."""

import hashlib
import math
from datetime import date, timedelta

import numpy as np
import requests

from src.prithvi import BANDS, CROPS, SCENE_ID, STAC

SIDE = 80
ASSETS = (*BANDS, "SCL")


def bounds(lat, lon):
    dy = 1200 / 111000
    dx = dy / math.cos(math.radians(lat))
    return tuple(round(x, 8) for x in (lon - dx, lat - dy, lon + dx, lat + dy))


def scenes(row):
    from shapely.geometry import box, shape

    extent = bounds(row["lat"], row["lon"])
    area = box(*extent)
    start = date.fromisoformat(row["data"])
    end = min(start + timedelta(days=90), date(start.year, 12, 31))
    response = requests.get(
        STAC.split("/collections/")[0] + "/search",
        params={
            "collections": "sentinel-2-l2a",
            "bbox": ",".join(map(str, extent)),
            "datetime": f"{start}/{end}",
            "limit": 60,
            "fields": "id,properties.datetime,properties.eo:cloud_cover,properties.s2:processing_baseline,bbox,geometry",
        },
        timeout=(8, 40),
    )
    response.raise_for_status()
    candidates = []
    for item in response.json()["features"]:
        props = item["properties"]
        day = date.fromisoformat(props["datetime"][:10])
        if start <= day <= end and shape(item["geometry"]).covers(area):
            candidates.append(
                (
                    float(props["eo:cloud_cover"]),
                    day.isoformat(),
                    item["id"],
                    float(props["s2:processing_baseline"]),
                )
            )
    return sorted(candidates)


def fetch(row, item):
    import re

    import rasterio

    if not re.fullmatch(SCENE_ID, item):
        raise ValueError("ID de cena inválido.")
    extent = bounds(row["lat"], row["lon"])
    params = {
        "collection": "sentinel-2-l2a",
        "item": item,
        "assets": ASSETS,
        "resampling": "nearest",
        "reproject": "nearest",
        "nodata": 0,
        "return_mask": "false",
    }
    with requests.get(
        CROPS + ",".join(map(str, extent)) + f"/{SIDE}x{SIDE}.tif",
        params=params,
        timeout=(10, 65),
        stream=True,
    ) as response:
        response.raise_for_status()
        content = bytearray()
        for chunk in response.iter_content(65536):
            content.extend(chunk)
            if len(content) > 512 * 1024:
                raise ValueError("Recorte excedeu o limite de tamanho.")
    with rasterio.io.MemoryFile(bytes(content)) as mem, mem.open() as src:
        if (
            src.count != 7
            or src.shape != (SIDE, SIDE)
            or src.crs is None
            or src.crs.to_epsg() != 4326
            or any(t != "uint16" for t in src.dtypes)
            or not np.allclose(src.bounds, extent, rtol=0, atol=1e-7)
        ):
            raise ValueError("Recorte Sentinel-2 incompatível.")
        return src.read()


def checksum(data):
    return hashlib.sha256(data.astype("<u2").tobytes()).hexdigest()


def valid(data):
    return np.isin(data[6], [2, 4, 5, 6]) & (data[:6] > 0).all(axis=0)


def usable(data):
    mask = valid(data)
    return mask.mean() >= 0.7 and mask[32:48, 32:48].mean() >= 0.90 and mask[39:41, 39:41].all()
