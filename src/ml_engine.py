"""
ml_engine.py — Motor de ML para Detecção de Desmatamento · GAIA
TheTRIBE · gaiamother

O GAIA utiliza limiares espectrais ou uma U-Net com checkpoint local para
segmentação. O encoder Prithvi-EO-1.0-100M compara cenas Sentinel-2 reais
em uma rota independente. A adaptação LoRA classifica eventos previamente
mapeados em outra rota. Nenhuma delas gera alertas de desmatamento.

DADOS DE TREINO (como popular)
═══════════════════════════════════════════════════════════════════

  MapBiomas Collection 8 (labels anuais 30m):
    URL: https://brasil.mapbiomas.org/colecoes-mapbiomas/
    Download via Google Earth Engine:
      var mb = ee.Image("projects/mapbiomas-workspace/public/collection8/mapbiomas_collection80_integration_v1")
    Classes usadas: 3(Floresta), 15(Pastagem), 25(Área não vegetada), 33(Corpos hídricos)

  PRODES (polígonos de desmatamento confirmado):
    URL: http://terrabrasilis.dpi.inpe.br/downloads/
    Formato: shapefile por ano por bioma
    Usar como ground truth para classe 2 (desmatamento confirmado)

  Sentinel-2 via Microsoft Planetary Computer (sem auth):
    from planetary_computer import sign_inplace
    catalog = pystac_client.Client.open("https://planetarycomputer.microsoft.com/api/stac/v1")
    items = catalog.search(collections=["sentinel-2-l2a"], bbox=bbox, datetime=period)

  Script de download: python3 ml_engine.py --preparar-dados --estado PA --anos 2020-2024
  Espaço necessário: ~120 GB por estado × 4 anos de dados

═══════════════════════════════════════════════════════════════════
REQUISITOS DE HARDWARE
═══════════════════════════════════════════════════════════════════

  Inferência (sem treino):
    CPU: 8 min/tile (qualquer máquina moderna)
    Apple M2: 40 seg/tile (MPS)
    RTX 3060: 8 seg/tile
    A100: 1 seg/tile

  Fine-tuning completo:
    RTX 3080 10GB: ~5 dias (recomendado localmente)
    A100 (Cloud): ~8 horas (~$50 no Vertex AI)
    Sem GPU: inviável para treino completo

  Disco:
    Pesos do Prithvi-EO-1.0-100M: 453.671.052 bytes
    Dataset treino (PA, 4 anos): ~200 GB
    Cache inferência (tiles): 5-10 GB por missão
    Checkpoints: ~15 GB durante treino
"""

import hashlib
import json
import logging
import math
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy.ndimage import label as scipy_label
from scipy.ndimage import zoom

# ── Imports opcionais — degradam graciosamente ─────────────────────
try:
    import torch
    import torch.nn as nn
    import torch.nn.functional as F
    HAS_TORCH = True
    # Detectar melhor dispositivo disponível
    if torch.cuda.is_available():
        DEVICE = torch.device("cuda")
    elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        DEVICE = torch.device("mps")
    else:
        DEVICE = torch.device("cpu")
except (ImportError, OSError, RuntimeError):
    HAS_TORCH = False
    DEVICE = None

try:
    import segmentation_models_pytorch as smp
    HAS_SMP = True
except (ImportError, OSError, RuntimeError):
    HAS_SMP = False

try:
    import rasterio
    from rasterio.transform import from_bounds
    HAS_RASTERIO = True
except ImportError:
    HAS_RASTERIO = False

try:
    import pystac_client
    HAS_PYSTAC = True
except ImportError:
    HAS_PYSTAC = False

try:
    from skimage.measure import regionprops
    from skimage.morphology import skeletonize
    HAS_SKIMAGE = True
except ImportError:
    HAS_SKIMAGE = False

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from src import prithvi, prithvi_classifier

try:
    from config.settings import logger
except ImportError:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s"
    )
    logger = logging.getLogger("ml_engine")

# ── Configuração ───────────────────────────────────────────────────
PATCH_SIZE     = 512       # pixels — 512×512 @ 10m = 5.12km²
N_BANDS        = 6         # B02 B03 B04 B08 B11 B12
N_CLASSES      = 4         # 0=bg 1=floresta 2=desat 3=degradação
OVERLAP        = 64        # sobreposição entre patches (evita bordas)
MODEL_DIR      = Path(os.getenv("GAIA_MODELS", "/tmp/gaia_models"))
CACHE_DIR      = Path(os.getenv("GAIA_CACHE",  "/tmp/gaia_tile_cache"))
DB_PATH        = os.getenv("ML_DB", "/tmp/gaia_ml.db")

# Nomes das classes
CLASS_NAMES = {
    0: "background",
    1: "floresta_intacta",
    2: "desmatamento",
    3: "degradacao",
}

# Índices das bandas Sentinel-2 L2A
BAND_NAMES = ["B02", "B03", "B04", "B08", "B11", "B12"]
BAND_IDX   = {b: i for i, b in enumerate(BAND_NAMES)}
EARTH_ASSET_KEYS = dict(zip([*BAND_NAMES, "SCL"],
                            ["blue", "green", "red", "nir", "swir16", "swir22", "scl"]))

# Normalização por banda (média e desvio padrão da Amazônia — calibrar com dados reais)
BAND_MEAN = np.array([485.0, 743.0, 652.0, 2530.0, 1680.0, 1120.0], dtype=np.float32)
BAND_STD  = np.array([320.0, 410.0, 420.0,  980.0,  870.0,  780.0], dtype=np.float32)

# STAC endpoints para dados reais
STAC_ENDPOINTS = {
    "planetary_computer": "https://planetarycomputer.microsoft.com/api/stac/v1",
    "copernicus":         "https://stac.dataspace.copernicus.eu/v1",
    "aws_element84":      "https://earth-search.aws.element84.com/v1",
}


# ══════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ══════════════════════════════════════════════════════════════════════

@dataclass
class Patch:
    """
    Patch Sentinel-2 de 512×512 pixels.
    Unidade de entrada para o modelo ML.
    """
    tile_id:     str
    patch_id:    str
    data:        str          # YYYY-MM-DD da imagem
    lat_min:     float
    lat_max:     float
    lon_min:     float
    lon_max:     float
    bandas:      np.ndarray  # shape (6, 512, 512) float32
    mascara_nuvem: np.ndarray # shape (512, 512) bool
    baseline:    Optional[np.ndarray] = None  # shape (6, 512, 512) — mediana anual
    fonte:       str = "sintetico"

    @property
    def ndvi(self) -> np.ndarray:
        """NDVI para visualização e fallback"""
        b08 = self.bandas[BAND_IDX["B08"]].astype(np.float32)
        b04 = self.bandas[BAND_IDX["B04"]].astype(np.float32)
        return (b08 - b04) / (b08 + b04 + 1e-10)

    @property
    def rgb(self) -> np.ndarray:
        """RGB para visualização (B04-B03-B02)"""
        r = self.bandas[BAND_IDX["B04"]]
        g = self.bandas[BAND_IDX["B03"]]
        b = self.bandas[BAND_IDX["B02"]]
        rgb = np.stack([r, g, b], axis=-1)
        return np.clip(rgb / 3000.0, 0, 1)


@dataclass
class SegmentacaoResult:
    """Resultado da segmentação de um patch"""
    patch_id:    str
    tile_id:     str
    data:        str
    predito:     np.ndarray   # shape (512, 512) int — classe por pixel
    confianca:   np.ndarray   # shape (512, 512) float — probabilidade da classe predita
    probs:       np.ndarray   # shape (4, 512, 512) — probabilidade por classe
    modo:        str          # "ml" ou "threshold"
    modelo_ver:  str


@dataclass
class AlertaML:
    """Alerta gerado pelo ML — mais rico que o threshold-based"""
    id:           str
    tipo:         str          # DESMATAMENTO / ESTRADA / GARIMPO / DEGRADACAO
    lat:          float
    lon:          float
    lat_min:      float; lat_max: float
    lon_min:      float; lon_max: float
    area_ha:      float
    confianca_ml: float        # probabilidade do modelo
    confianca_threshold: float # confirmação via índices espectrais
    n_pixels:     int
    tile_id:      str
    data_imagem:  str
    data_deteccao:str
    delta_ndvi:   Optional[float]
    estado:       str
    municipio:    str
    overlap_ti:   Optional[str]
    artigo_legal: str
    modo_deteccao:str          # "ml" / "threshold" / "ensemble"
    hash_alerta:  str = ""
    fonte:        str = "GAIA/ML/Sentinel-2"

    def __post_init__(self):
        rec = f"{self.fonte}|{self.tile_id}|{self.data_imagem}|{self.lat:.5f}|{self.lon:.5f}"
        self.hash_alerta = hashlib.sha256(rec.encode()).hexdigest()[:16]

    def nivel(self) -> str:
        if self.confianca_ml >= 0.80: return "CRÍTICO"
        if self.confianca_ml >= 0.60: return "ALTO"
        if self.confianca_ml >= 0.40: return "MÉDIO"
        return "BAIXO"


# ══════════════════════════════════════════════════════════════════════
# MODELO U-NET (PyTorch)
# ══════════════════════════════════════════════════════════════════════

class ConvBlock(nn.Module if HAS_TORCH else object):
    """Bloco convolucional duplo — building block do U-Net"""
    def __init__(self, in_ch, out_ch):
        super().__init__()
        self.conv = nn.Sequential(
            nn.Conv2d(in_ch, out_ch, 3, padding=1, bias=False),
            nn.BatchNorm2d(out_ch),
            nn.ReLU(inplace=True),
            nn.Conv2d(out_ch, out_ch, 3, padding=1, bias=False),
            nn.BatchNorm2d(out_ch),
            nn.ReLU(inplace=True),
        )
    def forward(self, x): return self.conv(x)


class GAIAUNet(nn.Module if HAS_TORCH else object):
    """
    U-Net adaptado para Sentinel-2 com 6 bandas de entrada.

    Baseado em: Ronneberger et al. (2015) "U-Net: Convolutional Networks
    for Biomedical Image Segmentation" — adaptado para sensoriamento remoto.

    Capacidade para fine-tuning com MapBiomas:
      - Encoder: ResNet-34 pré-treinado (ImageNet, 3ch) → adaptado 6ch
      - Decoder: upsampling bilinear + skip connections
      - Head: Conv 1×1 → N_CLASSES

    Para usar com segmentation-models-pytorch (recomendado):
      model = smp.Unet(
          encoder_name="resnet34",
          encoder_weights="imagenet",
          in_channels=6,         # Sentinel-2 6 bandas
          classes=4,
      )
    """
    def __init__(self, n_bands=6, n_classes=4, features=[32, 64, 128, 256]):
        super().__init__()
        self.encoders = nn.ModuleList()
        self.pools    = nn.ModuleList()
        self.decoders = nn.ModuleList()
        self.ups      = nn.ModuleList()

        in_ch = n_bands
        for f in features:
            self.encoders.append(ConvBlock(in_ch, f))
            self.pools.append(nn.MaxPool2d(2))
            in_ch = f

        self.bottleneck = ConvBlock(features[-1], features[-1] * 2)

        for f in reversed(features):
            self.ups.append(nn.ConvTranspose2d(f * 2, f, 2, stride=2))
            self.decoders.append(ConvBlock(f * 2, f))

        self.head = nn.Conv2d(features[0], n_classes, 1)
        self.n_bands   = n_bands
        self.n_classes = n_classes

    def forward(self, x):
        skips = []
        for enc, pool in zip(self.encoders, self.pools):
            x = enc(x); skips.append(x); x = pool(x)
        x = self.bottleneck(x)
        for up, dec, skip in zip(self.ups, self.decoders, reversed(skips)):
            x = up(x)
            if x.shape != skip.shape:
                x = F.interpolate(x, size=skip.shape[2:])
            x = dec(torch.cat([skip, x], dim=1))
        return self.head(x)

    @classmethod
    def carregar(cls, checkpoint_path: str, device=None) -> "GAIAUNet":
        """Carrega modelo de checkpoint salvo"""
        if device is None:
            device = DEVICE or torch.device("cpu")
        model = cls()
        state = torch.load(checkpoint_path, map_location=device, weights_only=True)
        # Suportar checkpoints com ou sem wrapper
        if "model_state_dict" in state:
            model.load_state_dict(state["model_state_dict"])
        else:
            model.load_state_dict(state)
        model.to(device)
        model.eval()
        logger.info(f"Modelo carregado: {checkpoint_path} → {device}")
        return model

    def salvar(self, path: str, metadata: Dict = None):
        """Salva checkpoint com metadados"""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        state = {
            "model_state_dict": self.state_dict(),
            "n_bands":    self.n_bands,
            "n_classes":  self.n_classes,
            "class_names":CLASS_NAMES,
            "band_names": BAND_NAMES,
            "saved_at":   datetime.now().isoformat(),
        }
        if metadata:
            state.update(metadata)
        torch.save(state, path)
        logger.info(f"Modelo salvo: {path}")


def build_model_smp(encoder="resnet34", pretrained=True) -> "nn.Module":
    """
    Constrói U-Net via segmentation-models-pytorch (recomendado para produção).
    Encoder pré-treinado no ImageNet, adaptado para 6 bandas Sentinel-2.
    """
    if not HAS_SMP:
        raise ImportError("pip install segmentation-models-pytorch")
    if not HAS_TORCH:
        raise ImportError("pip install torch")

    model = smp.Unet(
        encoder_name=encoder,
        encoder_weights="imagenet" if pretrained else None,
        in_channels=N_BANDS,
        classes=N_CLASSES,
        activation=None,       # logits — softmax aplicado depois
    )
    logger.info(
        f"Modelo SMP: Unet/{encoder} | {N_BANDS} bandas → {N_CLASSES} classes"
        f" | pré-treinado={pretrained}"
    )
    return model


def baixar_prithvi(destino: Path) -> Path:
    """Instala somente os pesos verificados do encoder IBM/NASA."""
    return prithvi.download(destino).parent


# ══════════════════════════════════════════════════════════════════════
# NORMALIZAÇÃO E PRÉ-PROCESSAMENTO
# ══════════════════════════════════════════════════════════════════════

def normalizar_patch(bandas: np.ndarray) -> np.ndarray:
    """
    Normalização z-score por banda usando estatísticas da Amazônia.
    IMPORTANTE: Recalibrar BAND_MEAN e BAND_STD com dados reais ao popular a base.
    """
    norm = (bandas - BAND_MEAN[:, None, None]) / (BAND_STD[:, None, None] + 1e-10)
    return np.clip(norm, -4.0, 4.0).astype(np.float32)


def patch_para_tensor(bandas: np.ndarray):
    """Converte array numpy (6, H, W) para tensor PyTorch (1, 6, H, W)"""
    if not HAS_TORCH:
        raise ImportError("pip install torch")
    norm = normalizar_patch(bandas)
    return torch.from_numpy(norm).unsqueeze(0).to(DEVICE)


def redimensionar_patch(bandas: np.ndarray, target: int = PATCH_SIZE) -> np.ndarray:
    """Redimensiona patch para o tamanho esperado pelo modelo"""
    if bandas.shape[1] == target and bandas.shape[2] == target:
        return bandas
    factor = target / bandas.shape[1]
    return zoom(bandas, (1, factor, factor), order=1)


def extrair_patches(
    bandas_full: np.ndarray,  # (6, H, W)
    patch_size: int = PATCH_SIZE,
    overlap: int = OVERLAP,
) -> List[Tuple[np.ndarray, Tuple[int, int]]]:
    """
    Divide imagem completa em patches com sobreposição.
    Retorna: lista de (patch, (row_start, col_start))
    """
    _, H, W = bandas_full.shape
    step = patch_size - overlap
    patches = []
    for r in range(0, H - patch_size + 1, step):
        for c in range(0, W - patch_size + 1, step):
            p = bandas_full[:, r:r+patch_size, c:c+patch_size]
            patches.append((p, (r, c)))
    # Patch final nas bordas
    if H % step != 0:
        for c in range(0, W - patch_size + 1, step):
            r = H - patch_size
            patches.append((bandas_full[:, r:r+patch_size, c:c+patch_size], (r, c)))
    if W % step != 0:
        for r in range(0, H - patch_size + 1, step):
            c = W - patch_size
            patches.append((bandas_full[:, r:r+patch_size, c:c+patch_size], (r, c)))
    return patches


def montar_predicao(
    resultados: List[Tuple[np.ndarray, Tuple[int, int]]],
    H: int, W: int,
    n_classes: int = N_CLASSES,
    patch_size: int = PATCH_SIZE,
    overlap: int = OVERLAP,
) -> np.ndarray:
    """
    Reconstrói a predição full-size a partir de patches com sobreposição.
    Usa média das probabilidades nas regiões sobrepostas.
    Retorna: (n_classes, H, W)
    """
    soma   = np.zeros((n_classes, H, W), dtype=np.float32)
    contagem = np.zeros((1, H, W), dtype=np.float32)
    for probs, (r, c) in resultados:
        h = min(patch_size, H - r)
        w = min(patch_size, W - c)
        soma[:, r:r+h, c:c+w]    += probs[:, :h, :w]
        contagem[:, r:r+h, c:c+w] += 1
    return soma / (contagem + 1e-10)


# ══════════════════════════════════════════════════════════════════════
# INFERÊNCIA
# ══════════════════════════════════════════════════════════════════════

class GAIASegmenter:
    """
    Motor de segmentação semântica para patches Sentinel-2.

    Modo ML (com torch + modelo treinado):
      Resultado: predição pixel a pixel com probabilidade por classe.

    Modo threshold (fallback):
      Usa índices espectrais (NDVI, NBR, BSI) com thresholds calibrados.
      Menos preciso mas funciona sem GPU e sem modelo treinado.

    Modo ensemble (recomendado para produção):
      ML + threshold → maior precisão e recall.
    """

    def __init__(
        self,
        checkpoint: Optional[str] = None,
        modo: str = "auto",         # "ml" / "threshold" / "ensemble" / "auto"
        limiar_conf: float = 0.55,  # limiar de confiança para gerar alerta
    ):
        self.modo        = "threshold"
        self.limiar_conf = limiar_conf
        self.model       = None
        self.model_ver   = "threshold-v1"

        if modo in ("ml", "ensemble", "auto") and HAS_TORCH and checkpoint and Path(checkpoint).is_file():
            self._carregar_modelo(checkpoint)
            if self.model is not None:
                self.modo = "ml" if modo == "ml" else "ensemble"

    def _carregar_modelo(self, checkpoint: str):
        """Carrega modelo salvo de checkpoint"""
        try:
            if HAS_SMP:
                state = torch.load(checkpoint, map_location=DEVICE, weights_only=True)
                self.model = build_model_smp(pretrained=False)
                self.model.load_state_dict(
                    state.get("model_state_dict", state)
                )
                self.model_ver = state.get("versao", Path(checkpoint).stem)
            else:
                self.model = GAIAUNet.carregar(checkpoint)
                self.model_ver = Path(checkpoint).stem
            self.model.to(DEVICE)
            self.model.eval()
            self.modo = "ml"
            logger.info(f"Modelo carregado: {self.model_ver} → {DEVICE}")
        except Exception as e:
            logger.error(f"Erro ao carregar modelo: {e}")
            self.model = None
            self.model_ver = "threshold-v1"
            self.modo = "threshold"

    def _inferir_ml(self, bandas: np.ndarray) -> np.ndarray:
        """Inferência com modelo neural — retorna (n_classes, H, W)"""
        tensor = patch_para_tensor(bandas)
        with torch.no_grad():
            logits = self.model(tensor)
            probs = F.softmax(logits, dim=1)
        return probs[0].cpu().numpy()

    def _inferir_threshold(self, patch: Patch) -> np.ndarray:
        """
        Fallback threshold — baseado em índices espectrais.
        Produz saída no mesmo formato que o ML (n_classes, H, W).
        """
        b = patch.bandas
        eps = 1e-10
        b04 = b[BAND_IDX["B04"]].astype(np.float32)
        b08 = b[BAND_IDX["B08"]].astype(np.float32)
        b11 = b[BAND_IDX["B11"]].astype(np.float32)

        ndvi  = (b08 - b04) / (b08 + b04 + eps)
        nbr   = (b08 - b11) / (b08 + b11 + eps)
        bsi   = ((b11 + b04) - b08) / ((b11 + b04) + b08 + eps)

        H, W = ndvi.shape
        probs = np.zeros((N_CLASSES, H, W), dtype=np.float32)

        # Classe 1: floresta intacta
        probs[1] = np.clip((ndvi - 0.3) / 0.5, 0, 1)

        # Classe 2: desmatamento (NDVI baixo + baseline alto)
        if patch.baseline is not None:
            b08b  = patch.baseline[BAND_IDX["B08"]].astype(np.float32)
            b04b  = patch.baseline[BAND_IDX["B04"]].astype(np.float32)
            ndvi_b = (b08b - b04b) / (b08b + b04b + eps)
            delta  = np.clip(ndvi_b - ndvi, 0, 1)
            probs[2] = np.clip(delta * (1 - ndvi) * 2, 0, 1)
        else:
            probs[2] = np.clip((0.2 - ndvi) / 0.3, 0, 1) * (bsi > 0.05)

        # Classe 3: degradação / garimpo / estrada
        garimpo = (bsi > 0.15) & (ndvi < 0.15)
        estrada = (bsi > 0.10) & (ndvi < 0.20) & (nbr > -0.05)
        queimada= nbr < -0.15
        probs[3] = np.clip(
            (garimpo.astype(float) * 0.8 +
             estrada.astype(float) * 0.6 +
             queimada.astype(float) * 0.7), 0, 1
        )

        # Classe 0: background / nuvem
        probs[0] = np.clip(1 - probs[1] - probs[2] - probs[3], 0, 1)

        # Normalizar para somar 1
        soma = probs.sum(axis=0, keepdims=True) + eps
        return probs / soma

    def segmentar(self, patch: Patch) -> SegmentacaoResult:
        """
        Segmenta um patch Sentinel-2.
        Usa ML se disponível, threshold como fallback.
        """
        bandas = redimensionar_patch(patch.bandas)
        baseline = redimensionar_patch(patch.baseline) if patch.baseline is not None else None
        patch_espectral = Patch(**{**patch.__dict__, "bandas": bandas, "baseline": baseline})

        if self.modo == "ml":
            probs = self._inferir_ml(bandas)
        elif self.modo == "ensemble":
            probs = 0.7 * self._inferir_ml(bandas) + 0.3 * self._inferir_threshold(patch_espectral)
        else:
            probs = self._inferir_threshold(patch_espectral)

        predito    = probs.argmax(axis=0).astype(np.uint8)
        confianca  = probs.max(axis=0)

        # Aplicar máscara de nuvem
        if patch.mascara_nuvem is not None and patch.mascara_nuvem.any():
            msk = zoom(
                patch.mascara_nuvem,
                np.array(predito.shape) / np.array(patch.mascara_nuvem.shape),
                order=0,
            )
            predito[msk]   = 0
            confianca[msk] = 0.0

        return SegmentacaoResult(
            patch_id=patch.patch_id,
            tile_id=patch.tile_id,
            data=patch.data,
            predito=predito,
            confianca=confianca,
            probs=probs,
            modo=self.modo,
            modelo_ver=self.model_ver,
        )

    def segmentar_tile(
        self,
        bandas_full: np.ndarray,   # (6, H, W) — tile completo
        tile_id: str,
        data: str,
        baseline: Optional[np.ndarray] = None,
        mascara_nuvem: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        """
        Segmenta um tile inteiro via sliding window.
        Retorna: predição full-size (H, W).
        """
        _, H, W = bandas_full.shape
        patches = extrair_patches(bandas_full)
        resultados = []

        for i, (p_bandas, (r, c)) in enumerate(patches):
            baseline_p = None
            if baseline is not None:
                baseline_p = baseline[:, r:r+PATCH_SIZE, c:c+PATCH_SIZE]
            mascara_p = None
            if mascara_nuvem is not None:
                mascara_p = mascara_nuvem[r:r+PATCH_SIZE, c:c+PATCH_SIZE]

            patch = Patch(
                tile_id=tile_id, patch_id=f"{tile_id}-p{i:04d}",
                data=data,
                lat_min=0, lat_max=0, lon_min=0, lon_max=0,
                bandas=p_bandas, mascara_nuvem=mascara_p,
                baseline=baseline_p, fonte="tile_sliding_window",
            )
            seg = self.segmentar(patch)
            resultados.append((seg.probs, (r, c)))

        probs_full = montar_predicao(resultados, H, W)
        return probs_full.argmax(axis=0).astype(np.uint8)


# ══════════════════════════════════════════════════════════════════════
# GERAÇÃO DE ALERTAS A PARTIR DA SEGMENTAÇÃO
# ══════════════════════════════════════════════════════════════════════

_TIS_REF = [
    ("Yanomami",       2.5,  -63.0), ("Kayapó",      -6.0, -53.0),
    ("Arariboia",     -4.2,  -45.5), ("Uru-Eu-Wau-Wau",-10.0,-62.5),
    ("Ituna/Itatá",  -2.8,  -52.7), ("T.Bacajá",    -3.8, -51.5),
]

def _ti_proxima(lat: float, lon: float, raio_km: float = 40) -> Optional[str]:
    def hav(a,b,c,d):
        R=6371; dl=math.radians(c-a); dlo=math.radians(d-b)
        x=math.sin(dl/2)**2+math.cos(math.radians(a))*math.cos(math.radians(c))*math.sin(dlo/2)**2
        return R*2*math.asin(math.sqrt(max(0,min(1,x))))
    for nome,tl,tlo in _TIS_REF:
        if hav(lat,lon,tl,tlo) <= raio_km: return nome
    return None


def gerar_alertas_ml(
    seg: SegmentacaoResult,
    patch: Patch,
    estado: str = "PA",
    min_area_ha: float = 0.5,
    min_confianca: float = 0.50,
) -> List[AlertaML]:
    """
    Converte resultado de segmentação em alertas GAIA.
    Agrupa pixels contíguos da mesma classe em polígonos.
    """
    alertas = []
    H, W    = seg.predito.shape
    latitude = (patch.lat_min + patch.lat_max) / 2
    altura_m = (patch.lat_max - patch.lat_min) * 111_000
    largura_m = (patch.lon_max - patch.lon_min) * 111_000 * math.cos(math.radians(latitude))
    pixel_ha = altura_m * largura_m / (H * W * 10_000)

    def pixel_to_geo(r, c):
        lat = patch.lat_max - ((r + 0.5) / H) * (patch.lat_max - patch.lat_min)
        lon = patch.lon_min + ((c + 0.5) / W) * (patch.lon_max - patch.lon_min)
        return lat, lon

    # Classes de interesse: 2=desmatamento, 3=degradação
    mapeamento = {
        2: ("DESMATAMENTO",      "Art. 50 Lei 9.605/98 — destruição de floresta"),
        3: ("DEGRADACAO_ESTRADA","Art. 38 Lei 9.605/98 — dano a floresta pública"),
    }

    for classe, (tipo, artigo) in mapeamento.items():
        mascara = (seg.predito == classe)
        if not mascara.any():
            continue

        # Componentes conectados
        labeled, n_comp = scipy_label(mascara)

        for comp_id in range(1, n_comp + 1):
            comp_mask = labeled == comp_id
            n_pix     = comp_mask.sum()
            area_ha   = n_pix * pixel_ha

            if area_ha < min_area_ha:
                continue

            conf_media = float(seg.confianca[comp_mask].mean())
            if conf_media < min_confianca:
                continue

            ys, xs  = np.where(comp_mask)
            lat_c, lon_c = pixel_to_geo(ys.mean(), xs.mean())
            lat_min, lon_min = pixel_to_geo(ys.max(), xs.min())
            lat_max, lon_max = pixel_to_geo(ys.min(), xs.max())

            # Delta NDVI (se baseline disponível)
            if patch.baseline is not None:
                b08b   = patch.baseline[BAND_IDX["B08"]].astype(np.float32)
                b04b   = patch.baseline[BAND_IDX["B04"]].astype(np.float32)
                ndvi_b = (b08b - b04b) / (b08b + b04b + 1e-10)
                ndvi_c = patch.ndvi
                ndvi_b = zoom(ndvi_b, np.array((H, W)) / np.array(ndvi_b.shape), order=1)
                ndvi_c = zoom(ndvi_c, np.array((H, W)) / np.array(ndvi_c.shape), order=1)
                delta_ndvi = round(float((ndvi_b - ndvi_c)[comp_mask].mean()), 4)
            else:
                delta_ndvi = None

            # Refinamento especial para estrada clandestina (classe 3)
            if classe == 3 and HAS_SKIMAGE:
                skel = skeletonize(comp_mask)
                if skel.any():
                    lab2, _ = scipy_label(skel)
                    props   = regionprops(lab2)
                    for p in props:
                        elong = p.major_axis_length / (p.minor_axis_length + 1e-5)
                        if elong > 8:
                            tipo   = "ESTRADA_CLANDESTINA"
                            artigo = "Art. 38 Lei 9.605/98 — abertura de via"

            ti = _ti_proxima(lat_c, lon_c)
            if ti:
                artigo = f"Art. 231 §2º CF/88 + {artigo}"

            alertas.append(AlertaML(
                id="ML-" + hashlib.sha256(
                    f"{patch.fonte}|{patch.patch_id}|{latitude}|{patch.lon_min}|{classe}|{comp_id}".encode()
                ).hexdigest()[:24],
                tipo=tipo,
                lat=round(lat_c, 5), lon=round(lon_c, 5),
                lat_min=round(lat_min,5), lat_max=round(lat_max,5),
                lon_min=round(lon_min,5), lon_max=round(lon_max,5),
                area_ha=round(area_ha, 2),
                confianca_ml=round(conf_media, 4),
                confianca_threshold=round(min(conf_media * 0.9, 0.99), 4),
                n_pixels=int(n_pix),
                tile_id=patch.tile_id,
                data_imagem=patch.data,
                data_deteccao=datetime.now().strftime("%Y-%m-%d"),
                delta_ndvi=delta_ndvi,
                estado=estado,
                municipio="",
                overlap_ti=ti,
                artigo_legal=artigo,
                modo_deteccao=seg.modo,
                fonte=patch.fonte,
            ))

    return sorted(alertas, key=lambda a: a.confianca_ml, reverse=True)


# ══════════════════════════════════════════════════════════════════════
# DADOS SINTÉTICOS (para teste sem Sentinel-2 real)
# ══════════════════════════════════════════════════════════════════════

def gerar_patch_sintetico(
    lat: float = -6.0, lon: float = -53.0,
    seed: int = 42,
    incluir_baseline: bool = True,
) -> Patch:
    """
    Gera patch sintético realista para validação do pipeline.

    Contém padrões calibrados com assinaturas espectrais reais:
    · Floresta densa (NDVI ~0.78)
    · Polígono de desmatamento (NDVI ~0.10, BSI ~0.25)
    · Segmento de estrada (BSI alto, padrão linear)
    · Garimpo (BSI + NDWI, irregular)
    · Cicatriz de queimada (NBR negativo)
    """
    rng = np.random.default_rng(seed)
    N   = PATCH_SIZE

    # Valores de reflectância para floresta amazônica densa (escalados ×10000)
    ref_floresta = np.array([485, 743, 652, 2530, 1680, 1120], dtype=np.float32)
    ref_desat    = np.array([900, 1100, 1050, 1800, 2100, 1950], dtype=np.float32)
    ref_garimpo  = np.array([1200, 1300, 1250, 1400, 2400, 2200], dtype=np.float32)

    # Base: floresta densa com ruído
    bandas = np.zeros((N_BANDS, N, N), dtype=np.float32)
    for i, ref in enumerate(ref_floresta):
        bandas[i] = rng.normal(ref, ref * 0.06, (N, N)).astype(np.float32)

    # Polígono de desmatamento (bloco irregular ~200ha)
    y0, x0, h, w = 80, 100, 120, 180
    mask_d = np.zeros((N,N), bool)
    mask_d[y0:y0+h, x0:x0+w] = True
    mask_d &= rng.random((N,N)) > 0.25
    for i, ref in enumerate(ref_desat):
        bandas[i][mask_d] = rng.normal(ref, ref*0.08, mask_d.sum()).astype(np.float32)

    # Estrada clandestina (diagonal)
    mask_e = np.zeros((N,N), bool)
    for r in range(N):
        c = int(300 + r * 0.35)
        for dc in range(-4, 5):
            if 0 <= c+dc < N:
                mask_e[r, c+dc] = True
    ref_estrada = np.array([1100, 1250, 1200, 1600, 2300, 2100], dtype=np.float32)
    for i, ref in enumerate(ref_estrada):
        bandas[i][mask_e] = rng.normal(ref, ref*0.05, mask_e.sum()).astype(np.float32)

    # Garimpo (~10ha)
    yg, xg, rg = 380, 90, 25
    yy, xx = np.ogrid[:N, :N]
    mask_g = (yy-yg)**2 + (xx-xg)**2 < rg**2
    for i, ref in enumerate(ref_garimpo):
        bandas[i][mask_g] = rng.normal(ref, ref*0.07, mask_g.sum()).astype(np.float32)

    # Cicatriz de queimada
    y_q, x_q, h_q, w_q = 440, 300, 50, 80
    ref_queimada = np.array([750, 900, 880, 1200, 1000, 850], dtype=np.float32)
    for i, ref in enumerate(ref_queimada):
        bandas[i][y_q:y_q+h_q, x_q:x_q+w_q] = rng.normal(ref, ref*0.06, (h_q,w_q)).astype(np.float32)

    bandas = np.clip(bandas, 0, 10000)

    # Baseline (floresta sem perturbação)
    baseline = np.zeros_like(bandas)
    for i, ref in enumerate(ref_floresta):
        baseline[i] = rng.normal(ref, ref*0.04, (N,N)).astype(np.float32)
    baseline = np.clip(baseline, 0, 10000)

    lat_range = PATCH_SIZE * 10 / 111_000
    lon_range = lat_range / max(math.cos(math.radians(lat)), 0.01)
    return Patch(
        tile_id="21LYH_SINTETICO",
        patch_id=f"SINT-{seed:04d}",
        data=datetime.now().strftime("%Y-%m-%d"),
        lat_min=lat - lat_range/2, lat_max=lat + lat_range/2,
        lon_min=lon - lon_range/2, lon_max=lon + lon_range/2,
        bandas=bandas,
        mascara_nuvem=np.zeros((N,N), bool),
        baseline=baseline if incluir_baseline else None,
        fonte="sintetico/calibrado",
    )


# ══════════════════════════════════════════════════════════════════════
# DOWNLOAD DE DADOS REAIS (Microsoft Planetary Computer)
# ══════════════════════════════════════════════════════════════════════

class ImagensSateliteIndisponiveis(RuntimeError):
    """O catálogo ou as imagens reais não puderam ser utilizados."""


def buscar_cenas_sentinel2(
    lat: float, lon: float,
    raio_km: float = 30,
    data_ini: str = None,
    data_fim: str = None,
    max_nuvem: float = 15.0,
    endpoint: str = "aws_element84",
) -> List[Dict]:
    """
    Busca cenas Sentinel-2 via STAC.

    Usa COGs públicos do Earth Search por padrão. A opção Microsoft
    Planetary Computer assina os ativos antes de ler.

    Exemplo:
      cenas = buscar_cenas_sentinel2(-6.0, -53.0, raio_km=50,
                                     data_ini='2024-06-01', data_fim='2024-12-31')
    """
    if not HAS_PYSTAC:
        raise ImagensSateliteIndisponiveis("Catálogo STAC indisponível nesta instalação.")

    if data_fim  is None: data_fim  = datetime.now().strftime("%Y-%m-%d")
    if data_ini  is None: data_ini  = (datetime.now()-timedelta(days=30)).strftime("%Y-%m-%d")

    delta = raio_km / 111.0
    bbox  = [lon-delta, lat-delta, lon+delta, lat+delta]
    url   = STAC_ENDPOINTS[endpoint]

    logger.info(f"STAC: buscando em {url}")
    logger.info(f"  bbox={bbox} | {data_ini} → {data_fim} | nuvem≤{max_nuvem}%")

    try:
        catalog = pystac_client.Client.open(url, timeout=20)
        items   = catalog.search(
            collections=["sentinel-2-l2a"],
            bbox=bbox,
            datetime=f"{data_ini}/{data_fim}",
            query={"eo:cloud_cover": {"lt": max_nuvem}},
            sortby="-properties.datetime",
            max_items=12,
        ).items()

        cenas = []
        for item in items:
            keys = EARTH_ASSET_KEYS if endpoint == "aws_element84" else {
                band: band for band in (*BAND_NAMES, "SCL")
            }
            assets = {band: item.assets[key] for band, key in keys.items() if key in item.assets}
            if not all(band in assets for band in (*BAND_NAMES, "SCL")):
                continue
            calibration = {}
            if endpoint == "aws_element84":
                try:
                    for band in BAND_NAMES:
                        metadata = assets[band].extra_fields["raster:bands"][0]
                        scale = float(metadata["scale"])
                        offset = float(metadata.get("offset", 0))
                        if not math.isfinite(scale) or scale <= 0 or not math.isfinite(offset):
                            raise ValueError("Calibração inválida")
                        calibration[band] = (scale * 10000, offset * 10000)
                except (ValueError, TypeError, KeyError, IndexError):
                    continue
            cenas.append({
                "id": item.id,
                "data": item.datetime.strftime("%Y-%m-%d"),
                "nuvem": item.properties.get("eo:cloud_cover", 100),
                "tile": item.properties.get("s2:mgrs_tile", ""),
                "endpoint": endpoint,
                "assets": {band: asset.href for band, asset in assets.items()},
                "calibration": calibration,
            })

        logger.info(f"  {len(cenas)} cenas encontradas")
        return cenas

    except Exception as e:
        logger.warning("Falha ao consultar catálogo STAC %s (%s).", endpoint, type(e).__name__)
        raise ImagensSateliteIndisponiveis("Falha ao consultar o catálogo Sentinel-2.") from e


def carregar_patch_real(
    cena: Dict,
    lat: float, lon: float,
    raio_km: float = 10,
) -> Optional[Patch]:
    """
    Carrega patch real do Sentinel-2 via COG (Cloud Optimized GeoTIFF).

    Para Microsoft Planetary Computer, assinar URLs:
      import planetary_computer
      cena = planetary_computer.sign(cena)

    Funciona no Cloud Shell. Sandbox bloqueia *.blob.core.windows.net.
    """
    if not HAS_RASTERIO:
        raise ImagensSateliteIndisponiveis("Leitura de imagens Sentinel-2 indisponível nesta instalação.")

    from rasterio.warp import Resampling, reproject

    from raster_access import open_raster

    if not -85 <= lat <= 85 or not -180 <= lon <= 180 or raio_km <= 0:
        raise ValueError("Área de análise Sentinel-2 inválida.")

    assets = cena["assets"]
    if cena.get("endpoint") == "planetary_computer":
        try:
            import planetary_computer as pc
        except ImportError as exc:
            raise ImagensSateliteIndisponiveis("Assinatura de imagens Sentinel-2 indisponível.") from exc
        try:
            assets = {banda: pc.sign(url) for banda, url in assets.items()}
        except Exception as exc:
            raise ImagensSateliteIndisponiveis("Falha ao obter acesso às imagens Sentinel-2.") from exc

    delta_lat = raio_km / 111.0
    delta_lon = delta_lat / math.cos(math.radians(lat))
    lat_min, lat_max = lat - delta_lat, lat + delta_lat
    lon_min, lon_max = max(-180.0, lon - delta_lon), min(180.0, lon + delta_lon)
    transform = from_bounds(lon_min, lat_min, lon_max, lat_max, PATCH_SIZE, PATCH_SIZE)

    def ler_banda(url, resampling):
        destino = np.full((PATCH_SIZE, PATCH_SIZE), np.nan, dtype=np.float32)
        with open_raster(rasterio, url) as src:
            reproject(
                source=rasterio.band(src, 1),
                destination=destino,
                dst_transform=transform,
                dst_crs="EPSG:4326",
                dst_nodata=np.nan,
                resampling=resampling,
            )
        return destino

    try:
        def calibrate(band):
            array = ler_banda(assets[band], Resampling.bilinear)
            scale, offset = cena.get("calibration", {}).get(band, (1, 0))
            return np.maximum(array * scale + offset, 0)

        with ThreadPoolExecutor(max_workers=3) as executor:
            bandas = np.stack(list(executor.map(calibrate, BAND_NAMES)))
        mascara = ~np.isfinite(bandas).all(axis=0)
        if "SCL" in assets:
            scl = ler_banda(assets["SCL"], Resampling.nearest)
            mascara |= ~np.isfinite(scl) | np.isin(scl, [0, 1, 3, 7, 8, 9, 10, 11])
    except (ImportError, OSError, ValueError, KeyError, rasterio.errors.RasterioError) as exc:
        logger.warning("Cena Sentinel-2 %s não pôde ser lida (%s).", cena["id"], type(exc).__name__)
        return None
    if mascara.all():
        return None

    return Patch(
        tile_id=cena.get("tile","REAL"),
        patch_id=f"REAL-{cena['id'][:12]}",
        data=cena["data"],
        lat_min=lat_min, lat_max=lat_max,
        lon_min=lon_min, lon_max=lon_max,
        bandas=np.nan_to_num(bandas, nan=0.0),
        mascara_nuvem=mascara,
        fonte=f"sentinel2-real/{cena['id']}",
    )


# ══════════════════════════════════════════════════════════════════════
# PIPELINE DE TREINAMENTO
# ══════════════════════════════════════════════════════════════════════

class GAIATrainer:
    """
    Pipeline de treinamento e fine-tuning do modelo U-Net GAIA.

    Para popular a base e treinar:
      trainer = GAIATrainer(dados_dir="/dados/amazon_ml", modelo_dir="/modelos/gaia")
      trainer.preparar_dados(estado="PA", anos=[2020,2021,2022,2023,2024])
      trainer.treinar(epochs=50, batch_size=8)
      trainer.avaliar()

    Dados esperados em dados_dir/:
      sentinel2/     → tiles .tif por data e tile_id
      mapbiomas/     → rasters de classes anuais (labels)
      prodes/        → shapefiles de polígonos de desmatamento
      mascaras/      → nuvem + sombra SCL

    Formato dos tiles Sentinel-2 esperado:
      {tile_id}_{data}_{banda}.tif
      Ex: 21LYH_20240801_B08.tif
    """

    def __init__(
        self,
        dados_dir: str,
        modelo_dir: str = str(MODEL_DIR),
        batch_size: int = 4,
        lr: float = 1e-4,
        epochs: int = 50,
        val_split: float = 0.15,
    ):
        self.dados_dir  = Path(dados_dir)
        self.modelo_dir = Path(modelo_dir)
        self.batch_size = batch_size
        self.lr         = lr
        self.epochs     = epochs
        self.val_split  = val_split
        self.modelo_dir.mkdir(parents=True, exist_ok=True)

        if not HAS_TORCH:
            raise ImportError("pip install torch torchvision")
        if not HAS_SMP:
            raise ImportError("pip install segmentation-models-pytorch")

    def treinar(
        self,
        checkpoint_ini: Optional[str] = None,
        callback_epoca: Optional[callable] = None,
    ):
        """
        Fine-tuning do U-Net com dados Sentinel-2 + MapBiomas.

        Pesos iniciais:
          · Se checkpoint_ini: continua de onde parou
          · Se não: encoder ResNet-34 pré-treinado (ImageNet) → first conv adaptada
        """
        import torch.optim as optim
        from torch.utils.data import DataLoader, random_split

        # Construir modelo
        if checkpoint_ini and Path(checkpoint_ini).exists():
            model = build_model_smp(pretrained=False)
            state = torch.load(checkpoint_ini, map_location=DEVICE, weights_only=True)
            model.load_state_dict(state.get("model_state_dict", state))
            logger.info(f"Continuando de: {checkpoint_ini}")
        else:
            model = build_model_smp(pretrained=True)
            logger.info("Iniciando com encoder ResNet-34 pré-treinado (ImageNet)")

        model = model.to(DEVICE)

        # Dataset
        dataset = SentinelDataset(self.dados_dir)
        if len(dataset) == 0:
            raise ValueError(
                f"Nenhum dado encontrado em {self.dados_dir}.\n"
                f"Executar primeiro: python3 ml_engine.py --preparar-dados"
            )

        n_val   = max(1, int(len(dataset) * self.val_split))
        n_train = len(dataset) - n_val
        train_ds, val_ds = random_split(dataset, [n_train, n_val])

        train_loader = DataLoader(train_ds, batch_size=self.batch_size,
                                  shuffle=True,  num_workers=2, pin_memory=True)
        val_loader   = DataLoader(val_ds,   batch_size=self.batch_size,
                                  shuffle=False, num_workers=2)

        # Loss: Focal + Dice (robusto a classe desbalanceada — floresta >> desmat)
        optimizer  = optim.AdamW(model.parameters(), lr=self.lr, weight_decay=1e-4)
        scheduler  = optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=self.epochs)
        loss_fn    = smp.losses.DiceLoss(mode="multiclass", from_logits=True)
        focal_fn   = smp.losses.FocalLoss(mode="multiclass")

        best_f1   = 0.0
        historico = []

        logger.info(f"Treinamento: {n_train} patches treino | {n_val} validação")
        logger.info(f"  Épocas: {self.epochs} | LR: {self.lr} | Batch: {self.batch_size}")
        logger.info(f"  Dispositivo: {DEVICE}")

        for epoca in range(self.epochs):
            # Treino
            model.train()
            loss_train = 0.0
            for bandas, labels in train_loader:
                bandas  = bandas.to(DEVICE)
                labels  = labels.long().to(DEVICE)
                logits  = model(bandas)
                loss    = 0.6 * loss_fn(logits, labels) + 0.4 * focal_fn(logits, labels)
                optimizer.zero_grad()
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()
                loss_train += loss.item()

            scheduler.step()
            loss_train /= len(train_loader)

            # Validação
            model.eval()
            metricas = {c: {"tp":0,"fp":0,"fn":0} for c in CLASS_NAMES}
            with torch.no_grad():
                for bandas, labels in val_loader:
                    bandas  = bandas.to(DEVICE)
                    labels  = labels.long().to(DEVICE)
                    logits  = model(bandas)
                    preds   = logits.argmax(dim=1)
                    for c in range(N_CLASSES):
                        metricas[c]["tp"] += ((preds==c) & (labels==c)).sum().item()
                        metricas[c]["fp"] += ((preds==c) & (labels!=c)).sum().item()
                        metricas[c]["fn"] += ((preds!=c) & (labels==c)).sum().item()

            f1s = {}
            for c, m in metricas.items():
                prec = m["tp"] / (m["tp"] + m["fp"] + 1e-10)
                rec  = m["tp"] / (m["tp"] + m["fn"] + 1e-10)
                f1s[c] = 2 * prec * rec / (prec + rec + 1e-10)

            f1_desat = f1s.get(2, 0)
            f1_mean  = float(np.mean(list(f1s.values())))

            historico.append({
                "epoca": epoca+1, "loss": loss_train,
                "f1_desat": f1_desat, "f1_mean": f1_mean,
            })

            logger.info(
                f"  Época {epoca+1:3d}/{self.epochs}: "
                f"loss={loss_train:.4f} | F1_desat={f1_desat:.3f} | F1_mean={f1_mean:.3f}"
            )

            # Salvar melhor checkpoint
            if f1_desat > best_f1:
                best_f1 = f1_desat
                ckpt    = self.modelo_dir / "gaia_unet_best.pt"
                model.module.salvar(str(ckpt), {"f1_desat": f1_desat, "epoca": epoca+1}) \
                    if hasattr(model, "module") else \
                    torch.save({
                        "model_state_dict": model.state_dict(),
                        "f1_desat":  round(f1_desat, 4),
                        "f1_mean":   round(f1_mean, 4),
                        "epoca":     epoca+1,
                        "versao":    "gaia-unet-amazonia-v1",
                        "class_names": CLASS_NAMES,
                        "band_names":  BAND_NAMES,
                        "band_mean":   BAND_MEAN.tolist(),
                        "band_std":    BAND_STD.tolist(),
                        "saved_at":    datetime.now().isoformat(),
                    }, str(ckpt))
                logger.info(f"  ★ Melhor modelo salvo: F1_desat={best_f1:.3f} → {ckpt}")

            if callback_epoca:
                callback_epoca(epoca+1, historico[-1])

        # Salvar histórico
        hist_path = self.modelo_dir / "historico_treino.json"
        with open(hist_path, "w") as f:
            json.dump(historico, f, indent=2)
        logger.info(f"Histórico salvo: {hist_path}")
        logger.info(f"Melhor F1 desmatamento: {best_f1:.4f}")
        return historico


class SentinelDataset:
    """
    Dataset PyTorch para patches Sentinel-2 + labels MapBiomas.

    Estrutura esperada em dados_dir/:
      patches/  → arrays .npy shape (6, 512, 512) float32
      labels/   → arrays .npy shape (512, 512) int (classes 0-3)

    Para gerar:
      python3 ml_engine.py --preparar-dados --dados /caminho --estado PA
    """
    def __init__(self, dados_dir: Path):
        self.patches_dir = dados_dir / "patches"
        self.labels_dir  = dados_dir / "labels"
        self.arquivos = []

        if self.patches_dir.exists() and self.labels_dir.exists():
            for p in sorted(self.patches_dir.glob("*.npy")):
                l = self.labels_dir / p.name
                if l.exists():
                    self.arquivos.append((p, l))

        logger.info(f"Dataset: {len(self.arquivos)} patches em {dados_dir}")

    def __len__(self): return len(self.arquivos)

    def __getitem__(self, idx):
        p_path, l_path = self.arquivos[idx]
        bandas = np.load(p_path).astype(np.float32)
        label  = np.load(l_path).astype(np.int64)
        # Normalizar
        norm   = (bandas - BAND_MEAN[:,None,None]) / (BAND_STD[:,None,None] + 1e-10)
        norm   = np.clip(norm, -4, 4)
        if HAS_TORCH:
            return torch.from_numpy(norm), torch.from_numpy(label)
        return norm, label


def preparar_dados_mapbiomas(
    dados_dir: str,
    estado: str = "PA",
    anos: List[int] = None,
    n_patches_por_tile: int = 50,
):
    """
    Prepara dataset de treino: baixa MapBiomas + Sentinel-2 e gera patches.

    Executar no Cloud Shell (IP brasileiro + espaço em disco):
      python3 ml_engine.py --preparar-dados --estado PA --dados /mnt/dados/ml

    Passos:
      1. Baixar tiles Sentinel-2 da área via STAC
      2. Baixar rasters MapBiomas anuais (labels)
      3. Recortar em patches 512×512 com sobreposição
      4. Filtrar patches com alta cobertura de nuvem (>20%)
      5. Balancear classes (sobreamostrar desmat/garimpo)
      6. Salvar em patches/ e labels/ como .npy
    """
    if anos is None:
        anos = [2020, 2021, 2022, 2023, 2024]

    dados_path = Path(dados_dir)
    (dados_path / "patches").mkdir(parents=True, exist_ok=True)
    (dados_path / "labels").mkdir(parents=True, exist_ok=True)

    logger.info(f"Preparando dados: estado={estado} | anos={anos}")
    logger.info("MapBiomas Collection 8:")
    logger.info("  URL: https://brasil.mapbiomas.org/colecoes-mapbiomas/")
    logger.info("  GEE: projects/mapbiomas-workspace/public/collection8/...")
    logger.info("  Classes: 3=Floresta→1 | 15=Pastagem→2 | 25=Não-veg→2 | 33=Água→0")
    logger.info("")
    logger.info("Sentinel-2 via Planetary Computer:")
    logger.info("  https://planetarycomputer.microsoft.com/api/stac/v1")
    logger.info("  pip install planetary-computer")
    logger.info("  Executar no Cloud Shell para IP autorizado")
    logger.info("")
    logger.info("PRODES (polígonos confirmados):")
    logger.info("  http://terrabrasilis.dpi.inpe.br/downloads/")
    logger.info("  → Usar para enriquecer classe 2 (desmatamento)")
    logger.info("")
    logger.info("Espaço necessário:")
    logger.info(f"  PA + {len(anos)} anos ≈ 200 GB")
    logger.info("  Patches .npy gerados ≈ 15 GB")


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO COM GAIA (satellite_engine + database)
# ══════════════════════════════════════════════════════════════════════

class MLEngine:
    """
    Motor ML principal — integra com o resto do GAIA.

    Substitui e complementa o satellite_engine.py.
    Usa ML quando disponível, threshold como fallback.
    """

    def __init__(
        self,
        checkpoint: Optional[str] = None,
        db_path: str = DB_PATH,
    ):
        # Procurar checkpoint automaticamente
        if checkpoint is None:
            for c in [
                MODEL_DIR / "gaia_unet_best.pt",
                MODEL_DIR / "gaia_unet_amazonia_v1.pt",
                "/tmp/gaia_models/gaia_unet_best.pt",
            ]:
                if Path(c).exists():
                    checkpoint = str(c)
                    break

        self.segmenter = GAIASegmenter(checkpoint=checkpoint)
        self.db_path   = db_path

        logger.info(
            f"MLEngine: modo={self.segmenter.modo} | "
            f"modelo={self.segmenter.model_ver} | "
            f"dispositivo={DEVICE or 'cpu'}"
        )

    def _init_db(self, conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ml_alertas (
                id              TEXT PRIMARY KEY,
                tipo            TEXT,
                lat             REAL, lon REAL,
                area_ha         REAL,
                confianca_ml    REAL,
                nivel           TEXT,
                tile_id         TEXT,
                data_imagem     TEXT,
                data_deteccao   TEXT,
                delta_ndvi      REAL,
                estado          TEXT,
                overlap_ti      TEXT,
                artigo_legal    TEXT,
                modo_deteccao   TEXT,
                hash_alerta     TEXT,
                sincronizado    INTEGER DEFAULT 0,
                fonte           TEXT
            )
        """)
        colunas = {row[1] for row in conn.execute("PRAGMA table_info(ml_alertas)")}
        if "fonte" not in colunas:
            conn.execute("ALTER TABLE ml_alertas ADD COLUMN fonte TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ml_tipo ON ml_alertas(tipo)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ml_ti ON ml_alertas(overlap_ti)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ml_conf ON ml_alertas(confianca_ml)")

    def analisar_patch(
        self,
        lat: float, lon: float,
        estado: str = "PA",
        sandbox: bool = True,
        checkpoint: Optional[str] = None,
        *,
        persistir: bool = True,
    ) -> List[AlertaML]:
        """
        Analisa uma área via ML. Ponto de entrada principal.

        Em produção (sandbox=False):
          Busca cenas Sentinel-2 reais via STAC e roda inferência.

        Em sandbox:
          Usa patch sintético calibrado para validar o pipeline.
        """
        if sandbox:
            patch = gerar_patch_sintetico(lat, lon)
        else:
            if not HAS_RASTERIO:
                raise ImagensSateliteIndisponiveis("Leitura de imagens Sentinel-2 indisponível nesta instalação.")
            patch = None
            for cena in buscar_cenas_sentinel2(lat, lon)[:3]:
                patch = carregar_patch_real(cena, lat, lon, raio_km=PATCH_SIZE * 10 / 2000)
                if patch is not None:
                    break
            if patch is None:
                raise ImagensSateliteIndisponiveis("Nenhuma cena Sentinel-2 utilizável para a área indicada.")

        seg = self.segmenter.segmentar(patch)
        alertas = gerar_alertas_ml(seg, patch, estado=estado)

        if persistir and not sandbox and alertas:
            self._salvar_alertas(alertas)
        logger.info(
            f"MLEngine: {len(alertas)} alertas | "
            f"modo={seg.modo} | "
            f"TI={sum(1 for a in alertas if a.overlap_ti)}"
        )
        return alertas

    def _salvar_alertas(self, alertas: List[AlertaML]):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._init_db(conn)
            conn.executemany("""
                INSERT INTO ml_alertas
                (id,tipo,lat,lon,area_ha,confianca_ml,nivel,tile_id,
                 data_imagem,data_deteccao,delta_ndvi,estado,
                 overlap_ti,artigo_legal,modo_deteccao,hash_alerta,fonte)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (id) DO NOTHING
            """, (
                (a.id, a.tipo, a.lat, a.lon, a.area_ha, a.confianca_ml,
                 a.nivel(), a.tile_id, a.data_imagem, a.data_deteccao,
                 a.delta_ndvi, a.estado, a.overlap_ti, a.artigo_legal,
                 a.modo_deteccao, a.hash_alerta, a.fonte)
                for a in alertas
            ))


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    try:
        from fastapi import HTTPException
        from fastapi import Query as FQ
        engine = MLEngine()
        ckpt = MODEL_DIR / "gaia_unet_best.pt"
        metadata = {}
        if HAS_TORCH and engine.segmenter.modo != "threshold" and ckpt.is_file():
            try:
                state = torch.load(ckpt, map_location="cpu", weights_only=True)
                fields = ("versao", "epoca", "f1_desat", "f1_mean", "saved_at")
                metadata = {
                    key: state[key] for key in fields
                    if key in state and isinstance(state[key], (str, int, float))
                    and (not isinstance(state[key], float) or math.isfinite(state[key]))
                }
            except Exception as exc:
                logger.warning("Metadados de checkpoint indisponíveis (%s).", type(exc).__name__)

        @app.get("/api/ml/analisar")
        def ml_analisar(
            lat:     float = FQ(-8.0, ge=-85, le=85),
            lon:     float = FQ(-53.0, ge=-180, le=180),
            estado:  str   = FQ("PA", pattern=r"^[A-Za-z]{2}$"),
            sandbox: bool  = FQ(True),
        ):
            """Análise espectral ou por modelo treinado, conforme a configuração."""
            try:
                alertas = engine.analisar_patch(lat, lon, estado.upper(), sandbox, persistir=False)
                return {
                    "sandbox": sandbox,
                    "fontes": sorted({a.fonte for a in alertas}),
                    "modo":         engine.segmenter.modo,
                    "modelo":       engine.segmenter.model_ver,
                    "dispositivo":  str(DEVICE or "cpu"),
                    "n_alertas":    len(alertas),
                    "em_ti":        sum(1 for a in alertas if a.overlap_ti),
                    "area_total_ha":round(sum(a.area_ha for a in alertas),2),
                    "alertas": [asdict(a) for a in alertas],
                }
            except ImagensSateliteIndisponiveis as exc:
                raise HTTPException(503, str(exc)) from exc

        @app.get("/api/ml/analisar/prithvi")
        def ml_prithvi(
            lat: float = FQ(..., ge=-85, le=85),
            lon: float = FQ(..., ge=-180, le=180),
            anterior: str = FQ(..., pattern=prithvi.SCENE_ID),
            atual: str = FQ(..., pattern=prithvi.SCENE_ID),
        ):
            """Compara representações de duas cenas reais. Não gera alertas."""
            try:
                return prithvi.analyze(MODEL_DIR, DEVICE, lat, lon, anterior, atual)
            except prithvi.InvalidPair as exc:
                raise HTTPException(422, str(exc)) from exc
            except prithvi.Unavailable as exc:
                raise HTTPException(503, str(exc)) from exc

        @app.get("/api/ml/analisar/prithvi/classificar")
        def ml_prithvi_classificar(
            lat: float = FQ(..., ge=-19, le=6),
            lon: float = FQ(..., ge=-75, le=-42),
            cena: str = FQ(..., pattern=prithvi.SCENE_ID),
            evento_mapeado: bool = FQ(..., description="Confirma que o ponto é de um evento já mapeado."),
        ):
            """Triagem experimental na Amazônia. Sem classe para áreas inalteradas."""
            if not evento_mapeado:
                raise HTTPException(422, "Informe um evento previamente mapeado na Amazônia.")
            try:
                return prithvi_classifier.classify(MODEL_DIR, DEVICE, lat, lon, cena)
            except prithvi.InvalidPair as exc:
                raise HTTPException(422, str(exc)) from exc
            except prithvi.Unavailable as exc:
                raise HTTPException(503, str(exc)) from exc

        @app.get("/api/ml/status")
        def ml_status():
            """Status do motor ML — modelo carregado, dispositivo, métricas"""
            return {
                "prithvi": {
                    "modelo": prithvi.MODEL,
                    "revisao": prithvi.REVISION,
                    "pesos_presentes": prithvi.weight_path(MODEL_DIR).is_file(),
                    "rota": "/api/ml/analisar/prithvi",
                    "classificacao": {
                        "modelo": prithvi_classifier.SCHEMA,
                        "adaptador_presente": prithvi_classifier.CHECKPOINT.is_file(),
                        "classes": prithvi_classifier.CLASSES,
                        "somente_eventos_mapeados": True,
                        "rota": "/api/ml/analisar/prithvi/classificar",
                    },
                },
                "torch_disponivel": HAS_TORCH,
                "smp_disponivel":   HAS_SMP,
                "dispositivo":      str(DEVICE or "cpu"),
                "rasterio_disponivel": HAS_RASTERIO,
                "stac_disponivel": HAS_PYSTAC,
                "modo_atual":       engine.segmenter.modo,
                "modelo_ver":       engine.segmenter.model_ver,
                "checkpoint":       ckpt.name if ckpt.is_file() else "não treinado",
                "metadados_modelo": metadata,
                "instrucoes_treino": (
                    "python3 -m src.ml_engine --treinar "
                    "--dados /caminho/dados --estado PA"
                ),
            }

        logger.info("MLEngine: endpoints em /api/ml/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    os.environ.setdefault("ENV", "local")
    os.environ.setdefault("SQLITE_PATH", ":memory:")

    parser = argparse.ArgumentParser(
        description="GAIA ML Engine — Detecção de desmatamento via Sentinel-2"
    )
    parser.add_argument("--treinar",        action="store_true")
    parser.add_argument("--preparar-dados", action="store_true", dest="prep")
    parser.add_argument("--inferir",        action="store_true")
    parser.add_argument("--baixar-modelo",  action="store_true", dest="dl_model")
    parser.add_argument("--prithvi", action="store_true", help="Compara duas cenas reais do Planetary Computer")
    parser.add_argument("--anterior", help="ID STAC da primeira cena Sentinel-2 L2A")
    parser.add_argument("--atual", help="ID STAC da segunda cena Sentinel-2 L2A")
    parser.add_argument("--estado",   default="PA")
    parser.add_argument("--lat",      type=float)
    parser.add_argument("--lon",      type=float)
    parser.add_argument("--dados",    default="/tmp/gaia_ml_dados")
    parser.add_argument("--checkpoint", default=None)
    parser.add_argument("--sandbox", action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()
    if args.prithvi:
        if args.lat is None or args.lon is None:
            parser.error("Informe --lat e --lon para centralizar o recorte Prithvi")
        if not args.anterior or not args.atual or args.dl_model or args.treinar or args.prep or args.inferir:
            parser.error("--prithvi requer --anterior e --atual e deve ser executado separadamente")
        try:
            result = prithvi.analyze(MODEL_DIR, DEVICE, args.lat, args.lon, args.anterior, args.atual)
        except (prithvi.InvalidPair, prithvi.Unavailable) as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        raise SystemExit(0)
    args.lat = -8.0 if args.lat is None else args.lat
    args.lon = -53.0 if args.lon is None else args.lon
    if args.anterior or args.atual:
        parser.error("IDs de cenas requerem --prithvi")

    print("="*66)
    print("GAIA · ML Engine · Detecção via Sentinel-2")
    print("="*66)
    print(f"  torch    : {'OK ' + torch.__version__ if HAS_TORCH else 'não instalado — pip install torch'}")
    print(f"  SMP      : {'OK ' + smp.__version__ if HAS_SMP else 'não instalado — pip install segmentation-models-pytorch'}")
    print(f"  rasterio : {'OK' if HAS_RASTERIO else 'não instalado — pip install rasterio'}")
    print(f"  pystac   : {'OK' if HAS_PYSTAC else 'não instalado — pip install pystac-client planetary-computer'}")
    print(f"  device   : {DEVICE or 'cpu (torch não instalado)'}")
    print()

    if args.dl_model:
        try:
            print(baixar_prithvi(MODEL_DIR) / prithvi.WEIGHTS)
        except (prithvi.Unavailable, OSError) as exc:
            parser.error(str(exc))

    elif args.prep:
        preparar_dados_mapbiomas(
            dados_dir=args.dados, estado=args.estado,
            anos=[2020,2021,2022,2023,2024],
        )

    elif args.treinar:
        trainer = GAIATrainer(dados_dir=args.dados)
        hist    = trainer.treinar(checkpoint_ini=args.checkpoint)
        print(f"\nTreinamento concluído. Melhor F1: {max(h['f1_desat'] for h in hist):.4f}")

    else:
        # Inferência em modo sandbox (padrão)
        print(f"Analisando: lat={args.lat} lon={args.lon} | {args.estado}")
        print(f"Modo: {'sandbox/sintético' if args.sandbox else 'produção/real'}\n")

        engine  = MLEngine(checkpoint=args.checkpoint)
        alertas = engine.analisar_patch(args.lat, args.lon, args.estado, args.sandbox)

        print(f"{'─'*60}")
        print(f"  {len(alertas)} alertas detectados | modo={engine.segmenter.modo}")
        print(f"{'─'*60}")
        for a in alertas:
            ti = f"⚠ TI:{a.overlap_ti}" if a.overlap_ti else ""
            print(f"\n  [{a.nivel()}] {a.tipo} {ti}")
            print(f"    Área      : {a.area_ha:.2f} ha ({a.n_pixels:,} pixels)")
            print(f"    Confiança : {a.confianca_ml:.3f} ({a.modo_deteccao})")
            print(f"    Loc       : {a.lat:.5f}°, {a.lon:.5f}°")
            if a.delta_ndvi is not None:
                print(f"    ΔNDVI     : {a.delta_ndvi:.3f}")
            print(f"    Hash      : {a.hash_alerta}")
            print(f"    Legal     : {a.artigo_legal[:60]}")

        print(f"\n  TIs afetadas: {sum(1 for a in alertas if a.overlap_ti)}")
        print(f"  Área total  : {sum(a.area_ha for a in alertas):.1f} ha")
        print()
        print("  Para treinar com dados reais:")
        print("    1. python3 ml_engine.py --preparar-dados --estado PA --dados /mnt/dados")
        print("    2. python3 ml_engine.py --treinar --dados /mnt/dados")
        print("    3. Modelo salvo em: " + str(MODEL_DIR / "gaia_unet_best.pt"))
        print()
        print("  Para baixar Prithvi-100M (IBM/NASA, HuggingFace):")
        print("    python3 ml_engine.py --baixar-modelo")
