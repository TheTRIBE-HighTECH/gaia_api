"""Comparação experimental de duas cenas Sentinel-2 com Prithvi-EO-1.0-100M.

Encoder congelado IBM/NASA (Apache-2.0), sem executar código remoto.
A distância entre embeddings é descritiva e não classifica uso do solo.
"""

import hashlib
import math
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from threading import Lock

import numpy as np
import requests

MODEL = "ibm-nasa-geospatial/Prithvi-EO-1.0-100M"
REVISION = "f3a9ea7a1723621b0aeceb4de993093704d712c5"
WEIGHTS = "Prithvi_EO_V1_100M.pt"
SHA256 = "7fac0c8a8693198e32a055e0c5a967f8b005f382182b63df1b29fdcd5c880731"
SIZE = 453671052
URL = f"https://huggingface.co/{MODEL}/resolve/{REVISION}/{WEIGHTS}"
STAC = "https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/"
CROPS = "https://planetarycomputer.microsoft.com/api/data/v1/item/bbox/"
SCENE_ID = r"^S2[ABC]_MSIL2A_\d{8}T\d{6}_R\d{3}_T\d{2}[A-Z]{3}_\d{8}T\d{6}$"
BANDS = ("B02", "B03", "B04", "B8A", "B11", "B12")
# config.json da revisão acima, reflectância de superfície x 10000, ordem HLS L30.
MEAN = np.array([775.229021, 1080.992780, 1228.585525, 2497.202262, 2204.213915, 1610.832482], np.float32)
STD = np.array([1281.526140, 1270.029797, 1399.480251, 1368.344614, 1291.676401, 1154.505683], np.float32)
MIN_CLEAR = 0.90
_LOCK = Lock()


class Unavailable(RuntimeError):
    """Falha de infraestrutura ou da fonte de imagens."""


class InvalidPair(ValueError):
    """Cenas que não permitem a comparação."""


def weight_path(directory):
    return Path(directory) / "prithvi-100m" / WEIGHTS


def _verify(fp):
    valid = hashlib.file_digest(fp, "sha256").hexdigest() == SHA256
    fp.seek(0)
    if not valid:
        raise Unavailable("Os pesos Prithvi não correspondem ao SHA-256 publicado.")


def download(directory):
    """Só instalar o arquivo de pesos fixado. Nunca baixar código executável."""
    path = weight_path(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.stat().st_size == SIZE:
        with path.open("rb") as fp:
            try:
                _verify(fp)
                return path
            except Unavailable:
                pass
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            with requests.get(URL, stream=True, timeout=(15, 120)) as response:
                response.raise_for_status()
                for chunk in response.iter_content(1024**2):
                    if temp.tell() + len(chunk) > SIZE:
                        raise Unavailable("Tamanho inesperado do arquivo Prithvi.")
                    temp.write(chunk)
            temp.flush()
            if temp.tell() != SIZE:
                raise Unavailable("Download incompleto do Prithvi.")
            temp.seek(0)
            _verify(temp)
            temp.close()
            os.replace(temp.name, path)
        except requests.RequestException as exc:
            raise Unavailable("Falha ao baixar os pesos oficiais do Prithvi.") from exc
        finally:
            Path(temp.name).unlink(missing_ok=True)
    return path


@lru_cache(maxsize=1)
def _encoder(path, device, modified):
    """O cache muda quando o administrador substitui o checkpoint local."""
    try:
        import torch

        with path.open("rb") as fp:
            _verify(fp)
            state = torch.load(fp, map_location="cpu", weights_only=True)
        return {
            k.removeprefix("encoder."): v.to(device) for k, v in state.items() if k.startswith("encoder.")
        }
    except Unavailable:
        raise
    except (ImportError, OSError, RuntimeError) as exc:
        raise Unavailable("Não foi possível carregar o encoder Prithvi com PyTorch.") from exc


def _encode(weights, images, keep, *, last_block=False):
    """forward_features do ViT, T=1 por data, sem máscara aleatória ou decodificador MAE.

    As posições espaciais fixas seno/cosseno são recortadas no plano temporal
    zero da grade original 14x14. Na comparação as datas têm a mesma máscara.
    Para LoRA, expõe o estado residual e a entrada da última projeção, antes
    da normalização final. As camadas anteriores são congeladas.
    """
    import torch
    from torch.nn import functional as F

    def params(prefix):
        return weights[prefix + ".weight"], weights[prefix + ".bias"]

    def norm(x, prefix):
        return F.layer_norm(x, (768,), *params(prefix), eps=1e-6)

    with torch.inference_mode():
        device = weights["cls_token"].device
        x = torch.as_tensor(images, device=device).unsqueeze(2)
        x = F.conv3d(x, *params("patch_embed.proj"), stride=(1, 16, 16)).flatten(2).transpose(1, 2)
        h, w = keep.shape
        if h > 14 or w > 14 or images.shape[-2:] != (16 * h, 16 * w):
            raise InvalidPair("Grade incompatível com as posições do Prithvi.")
        pos = weights["pos_embed"][:, 1:197].reshape(1, 14, 14, 768)[:, :h, :w].reshape(1, h * w, 768)
        x = (x + pos)[:, torch.as_tensor(keep.ravel(), device=device)]
        cls = weights["cls_token"] + weights["pos_embed"][:, :1]
        x = torch.cat([cls.expand(len(images), -1, -1), x], dim=1)
        for i in range(12):
            block = f"blocks.{i}."
            qkv = F.linear(norm(x, block + "norm1"), *params(block + "attn.qkv"))
            q, k, v = qkv.reshape(*x.shape[:2], 3, 12, 64).permute(2, 0, 3, 1, 4).unbind()
            attention = F.scaled_dot_product_attention(q, k, v).transpose(1, 2).reshape_as(x)
            x = x + F.linear(attention, *params(block + "attn.proj"))
            hidden = F.gelu(F.linear(norm(x, block + "norm2"), *params(block + "mlp.fc1")))
            x = x + F.linear(hidden, *params(block + "mlp.fc2"))
        if last_block:
            return x[:, 1:].cpu().numpy(), hidden[:, 1:].cpu().numpy()
        return norm(x, "norm")[:, 1:].cpu().numpy()


@dataclass(frozen=True)
class Scene:
    item: str
    day: str
    bounds: tuple[float, float, float, float]
    bands: np.ndarray
    excluded: np.ndarray
    names: tuple[str, ...]


def _prepare(first, second):
    if first.day >= second.day or first.item == second.item:
        raise InvalidPair("Use duas cenas distintas, da mais antiga para a mais recente.")
    if not np.allclose(first.bounds, second.bounds, rtol=0, atol=1e-8):
        raise InvalidPair("As duas cenas devem cobrir a mesma grade.")
    for scene in (first, second):
        if (
            scene.names != BANDS
            or scene.bands.shape != (6, 512, 512)
            or scene.excluded.shape != (512, 512)
            or scene.excluded.dtype != np.bool_
        ):
            raise InvalidPair("Grade ou bandas incompatíveis. É necessária a banda B8A.")
    # Janela central 480x480 a ~10 m, média de 3x3 para ~30 m.
    crop = np.s_[16:496, 16:496]
    values = np.stack([s.bands[:, 16:496, 16:496] for s in (first, second)]).astype(np.float32)
    clear = ~(first.excluded[crop] | second.excluded[crop]) & np.isfinite(values).all(axis=(0, 1))
    coverage = clear.reshape(10, 48, 10, 48).mean(axis=(1, 3))
    keep = coverage >= MIN_CLEAR
    if not keep.any():
        raise InvalidPair("Nenhuma célula tem cobertura comum suficiente para comparar as datas.")
    n = clear.reshape(160, 3, 160, 3).sum(axis=(1, 3), dtype=np.float32)
    sums = np.where(clear, values, 0).reshape(2, 6, 160, 3, 160, 3).sum(axis=(3, 5))
    mean = MEAN[None, :, None, None]
    # O mesmo suporte espacial vale para as duas datas. Sem amostras,
    # o pixel de entrada é neutro (zero depois da normalização).
    inputs = (sums / np.maximum(n, 1) - mean) / STD[None, :, None, None]
    inputs[:, :, n == 0] = 0
    return inputs, keep, coverage


def compare(first, second, encoder):
    images, keep, coverage = _prepare(first, second)
    a, b = encoder(images, keep)
    lengths = np.linalg.norm(a, axis=1) * np.linalg.norm(b, axis=1)
    if not np.isfinite(lengths).all() or (lengths <= 0).any():
        raise Unavailable("O Prithvi produziu vetores inválidos.")
    distances = 1 - np.clip((a * b).sum(axis=1) / lengths, -1, 1)
    if not np.isfinite(distances).all():
        raise Unavailable("O Prithvi produziu distâncias inválidas.")
    grid = np.full((10, 10), np.nan)
    grid[keep] = distances
    left, bottom, right, top = first.bounds
    dx, dy = (right - left) / 32, (top - bottom) / 32
    return {
        "modelo": MODEL,
        "revisao": REVISION,
        "sha256_pesos": SHA256,
        "modo": "prithvi_distancia_cosseno",
        "sintetico": False,
        "fontes": [{"cena": s.item, "data": s.day, "url": STAC + s.item} for s in (first, second)],
        "bandas": list(BANDS),
        "bbox": [left + dx, bottom + dy, right - dx, top - dy],
        "crs": "EPSG:4326",
        "celula_m_aprox": 480,
        "cobertura_minima": MIN_CLEAR,
        "celulas_validas": int(keep.sum()),
        "fracao_valida": coverage.round(4).tolist(),
        "mediana": round(float(np.median(distances)), 6),
        "p90": round(float(np.percentile(distances, 90)), 6),
        "distancias": [[round(float(v), 6) if np.isfinite(v) else None for v in row] for row in grid],
        "aviso": "Distância entre representações das cenas. Sazonalidade, nuvens e água podem afetá-la. "
        "Não é uma probabilidade nem uma confirmação de desmatamento.",
    }


def _metadata(item):
    response = requests.get(STAC + item, timeout=(10, 30))
    if response.status_code == 404:
        raise InvalidPair("Cena Sentinel-2 não encontrada.")
    response.raise_for_status()
    meta = response.json()
    if meta["id"] != item or not {*BANDS, "SCL"}.issubset(meta["assets"]):
        raise Unavailable("Cena STAC incompleta ou divergente.")
    day = date.fromisoformat(meta["properties"]["datetime"][:10]).isoformat()
    baseline = float(meta["properties"]["s2:processing_baseline"])
    if not math.isfinite(baseline) or baseline <= 0:
        raise Unavailable("Não foi possível conferir a calibração da cena.")
    return day, baseline


def _read_band(item, band, bounds):
    """Recorte de uma banda original na API Planetary Computer, reprojetado para a grade comum."""
    import rasterio
    from rasterio.warp import Resampling, reproject

    method = "nearest" if band == "SCL" else "bilinear"
    box = ",".join(f"{v:.8f}" for v in bounds)
    params = {
        "collection": "sentinel-2-l2a",
        "item": item,
        "assets": band,
        "nodata": 0,
        "resampling": method,
        "reproject": method,
        "return_mask": "false",
    }
    with requests.get(CROPS + box + "/512x512.tif", params=params, stream=True, timeout=(10, 45)) as r:
        r.raise_for_status()
        data = bytearray()
        for chunk in r.iter_content(65536):
            data.extend(chunk)
            if len(data) > 4 * 512**2 + 65536:
                raise Unavailable("Recorte excedeu o limite de tamanho.")
    with rasterio.io.MemoryFile(bytes(data)) as mem, mem.open() as src:
        if src.shape != (512, 512) or src.count != 1 or src.crs is None:
            raise Unavailable("O recorte Sentinel-2 não possui a grade esperada.")
        target = np.full((512, 512), np.nan, dtype=np.float32)
        reproject(
            source=rasterio.band(src, 1),
            destination=target,
            dst_transform=rasterio.transform.from_bounds(*bounds, 512, 512),
            dst_crs="EPSG:4326",
            src_nodata=0,
            dst_nodata=np.nan,
            resampling=Resampling[method],
        )
    return target


def _scene(item, day, baseline, bounds):
    with ThreadPoolExecutor(max_workers=4) as pool:
        *channels, scl = pool.map(lambda b: _read_band(item, b, bounds), (*BANDS, "SCL"))
    # Sentinel-2 L2A no Planetary Computer. A partir de PB 04.00,
    # BOA_ADD_OFFSET = -1000 DN antes da divisão por 10000.
    values = np.maximum(np.stack(channels) - (1000 if baseline >= 4 else 0), 0)
    invalid = ~np.isfinite(values).all(axis=0) | ~np.isin(scl, [2, 4, 5, 6])
    return Scene(item, day, bounds, values, invalid, BANDS)


def analyze(directory, device, lat, lon, before, after):
    """Processa apenas IDs de cenas públicas. A API nunca recebe URLs nem caminhos de pesos."""
    if not all(re.fullmatch(SCENE_ID, s) for s in (before, after)) or before == after:
        raise InvalidPair("Informe dois IDs STAC distintos do Sentinel-2 L2A do Planetary Computer.")
    if not (-85 <= lat <= 85 and -180 <= lon <= 180):
        raise InvalidPair("Coordenadas inválidas.")
    dy = 2.56 / 111
    dx = dy / math.cos(math.radians(lat))
    bounds = (lon - dx, lat - dy, lon + dx, lat + dy)
    if bounds[0] < -180 or bounds[2] > 180:
        raise InvalidPair("O recorte cruza o antimeridiano.")
    path = weight_path(directory)
    try:
        modified = path.stat().st_mtime_ns
    except OSError as exc:
        raise Unavailable("Prithvi indisponível. Execute python -m src.ml_engine --baixar-modelo.") from exc
    with _LOCK:
        weights = _encoder(path, str(device or "cpu"), modified)
    try:
        import rasterio
    except (ImportError, OSError) as exc:
        raise Unavailable("Instale Rasterio para ler os recortes do Prithvi.") from exc
    try:
        info1, info2 = _metadata(before), _metadata(after)
        if info1[0] >= info2[0]:
            raise InvalidPair("Informe as cenas em ordem cronológica e com dias distintos.")
        first = _scene(before, *info1, bounds)
        second = _scene(after, *info2, bounds)
    except InvalidPair:
        raise
    except (
        requests.RequestException,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        rasterio.errors.RasterioError,
    ) as exc:
        raise Unavailable("Falha ao consultar ou ler as cenas do Planetary Computer.") from exc
    with _LOCK:
        try:
            return compare(first, second, lambda images, keep: _encode(weights, images, keep))
        except RuntimeError as exc:
            raise Unavailable("Falha na inferência Prithvi.") from exc
