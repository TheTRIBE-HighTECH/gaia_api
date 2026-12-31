"""Adaptação LoRA da última projeção do Prithvi para triagem de eventos.

O modelo escolhe entre três classes em um ponto de alteração já identificado.
Não existe uma quarta classe de fundo. Não usar para localizar novos eventos.
"""

import hashlib
import math
import re
import zipfile
from pathlib import Path

import numpy as np
import requests

from src import prithvi as base
from src import prithvi_dataset as data

CLASSES = ("desmatamento", "degradacao", "garimpo")
RANK = 4
ADAPTER_SHA256 = "07ef6486238353bb59f5c3880b2ac26cbae8532828411a9936a730d5ad7941aa"
CHECKPOINT = Path(__file__).with_name("prithvi_amazonia.npz")
SCHEMA = "prithvi-100m-lora-amazonia-v1"


def features(weights, raw, baseline):
    """Centro do polígono em quatro orientações. Retorna uma única amostra."""
    if raw.shape != (7, 80, 80) or not math.isfinite(baseline) or baseline <= 0:
        raise base.InvalidPair("Recorte ou calibração incompatível.")
    if not data.usable(raw):
        raise base.InvalidPair("Cobertura insuficiente no recorte ou na célula central.")
    clear = data.valid(raw)
    signal = np.maximum(raw[:6].astype(np.float32) - (1000 if baseline >= 4 else 0), 0)
    image = (signal - base.MEAN[:, None, None]) / base.STD[:, None, None]
    image[:, ~clear] = 0
    keep = clear.reshape(5, 16, 5, 16).mean(axis=(1, 3)) >= 0.70
    vectors = []
    for rotation in range(4):
        mask = np.rot90(keep, rotation).copy()
        inputs = np.rot90(image, rotation, axes=(-2, -1)).copy()[None]
        x, hidden = base._encode(weights, inputs, mask, last_block=True)
        center = int(mask.ravel()[:12].sum())
        vectors.append(np.concatenate((x[0, center], hidden[0, center])))
    return np.stack(vectors)


def build(weights):
    """ΔW = B @ A (α/r=1) na blocks.11.mlp.fc2. Mais uma cabeça de três classes.

    Para o token central, o estado da rede base x já inclui W @ h. Aplicar
    B @ A @ h antes da LayerNorm equivale a usar W + ΔW na última projeção.
    Após essa projeção não há mistura entre tokens. Isso permite reutilizar
    as ativações congeladas e calcular gradientes apenas para A, B e a cabeça.
    """
    from torch import nn
    from torch.nn import functional as F

    class EventClassifier(nn.Module):
        def __init__(self):
            super().__init__()
            self.down = nn.Linear(3072, RANK, bias=False)
            self.up = nn.Linear(RANK, 768, bias=False)
            nn.init.zeros_(self.up.weight)
            self.head = nn.Linear(768, len(CLASSES))
            for name in ("weight", "bias"):
                self.register_buffer(name, weights["norm." + name].detach().cpu().clone(), persistent=False)

        def forward(self, batch):
            state, hidden = batch.split([768, 3072], dim=-1)
            adapted = state + self.up(self.down(hidden))
            normalized = F.layer_norm(adapted, (768,), self.weight, self.bias, eps=1e-6)
            return self.head(normalized).mean(dim=1)

    return EventClassifier()


def write_model(path, model, training_hash):
    import os
    import tempfile

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            np.savez_compressed(
                f,
                schema=SCHEMA,
                base=base.SHA256,
                classes=CLASSES,
                treino=training_hash,
                **{k: v.detach().cpu().numpy() for k, v in model.state_dict().items()},
            )
            f.close()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def load_model(path, weights):
    import torch

    model = build(weights)
    try:
        with np.load(path, allow_pickle=False) as arrays:
            if (
                str(arrays["schema"]) != SCHEMA
                or str(arrays["base"]) != base.SHA256
                or tuple(arrays["classes"]) != CLASSES
            ):
                raise ValueError("Versão incompatível")
            state = {name: torch.from_numpy(arrays[name]) for name in model.state_dict()}
            if not all(torch.isfinite(v).all() for v in state.values()):
                raise ValueError("Parâmetros inválidos")
            model.load_state_dict(state, strict=True)
    except (KeyError, OSError, ValueError, RuntimeError, zipfile.BadZipFile, EOFError, TypeError) as exc:
        raise base.Unavailable("Adaptador Prithvi ausente ou incompatível.") from exc
    return model.eval()


def classify(directory, device, lat, lon, item, *, checkpoint=CHECKPOINT):
    """Dado um ponto de evento e um ID STAC. Sem URLs, caminhos ou pesos enviados por HTTP."""
    if not re.fullmatch(base.SCENE_ID, item) or not (-19 <= lat <= 6 and -75 <= lon <= -42):
        raise base.InvalidPair("Coordenadas ou cena inválidas.")
    path = base.weight_path(directory)
    try:
        import rasterio
        import torch

        with base._LOCK:
            weights = base._encoder(path, str(device or "cpu"), path.stat().st_mtime_ns)
            digest = hashlib.sha256(Path(checkpoint).read_bytes()).hexdigest()
            if digest != ADAPTER_SHA256:
                raise base.Unavailable("O adaptador diverge do modelo avaliado.")
            model = load_model(checkpoint, weights)
    except (OSError, ImportError) as exc:
        raise base.Unavailable("Confira os pesos locais, PyTorch e Rasterio.") from exc
    try:
        day, baseline = base._metadata(item)
        raw = data.fetch({"lat": lat, "lon": lon}, item)
    except base.InvalidPair:
        raise
    except (
        requests.RequestException,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        rasterio.errors.RasterioError,
    ) as exc:
        raise base.Unavailable("Falha ao obter o recorte Sentinel-2.") from exc
    try:
        with base._LOCK, torch.inference_mode():
            inputs = features(weights, raw, baseline)
            logits = model(torch.from_numpy(inputs[None]))[0]
        if not torch.isfinite(logits).all():
            raise base.Unavailable("Saída inválida na classificação.")
    except RuntimeError as exc:
        raise base.Unavailable("Falha na inferência Prithvi.") from exc
    return {
        "classe": CLASSES[int(logits.argmax())],
        "modelo": SCHEMA,
        "base": base.MODEL,
        "sha256_pesos": base.SHA256,
        "sha256_adaptador": digest,
        "sha256_recorte": data.checksum(raw),
        "fonte_url": base.STAC + item,
        "data": day,
        "cena": item,
        "centro": [lon, lat],
        "cobertura_central": float(data.valid(raw)[32:48, 32:48].mean()),
        "sintetico": False,
        "aviso": "Triagem experimental de evento previamente identificado. "
        "Escolha restrita a três classes. Não comprova ocorrência, extensão ou ilegalidade.",
    }
