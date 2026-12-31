"""Ajuste supervisionado do Prithvi. Treino em 2023, teste espacial e temporal em 2024."""

import argparse
import hashlib
import json
import math
import os
import re
from datetime import date
from pathlib import Path

import numpy as np

from src import prithvi as base
from src import prithvi_classifier as model
from src import prithvi_dataset as data

SEED = 17
BUFFER_KM = 15
EPOCHS = (4, 8, 12, 20, 30)
MANIFEST = Path(__file__).resolve().parents[1] / "docs" / "prithvi" / "amostras.json"


def distance(a, b):
    """Haversine sobre os centros dos recortes em quilômetros."""
    lat1, lat2 = map(math.radians, (a["lat"], b["lat"]))
    dlon = math.radians(a["lon"] - b["lon"])
    h = math.sin((lat1 - lat2) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


def split(rows):
    """Só aceita uma ocorrência por polígono, fonte de garimpo ou recorte."""
    train, test = [], []
    seen = set()
    for r in rows:
        label = r["classe"]
        day = date.fromisoformat(r["data"])
        image = date.fromisoformat(r["data_cena"])
        if day.year not in {2023, 2024} or image.year != day.year or not 0 <= (image - day).days <= 90:
            raise ValueError("Imagem fora da janela temporal do rótulo.")
        if (
            label not in model.CLASSES
            or not re.fullmatch(base.SCENE_ID, r["cena"])
            or image.strftime("%Y%m%d") != r["cena"].split("_")[2][:8]
            or not math.isfinite(r["baseline"])
            or r["baseline"] <= 0
            or not (-19 <= r["lat"] <= 6 and -75 <= r["lon"] <= -42)
            or not re.fullmatch("[a-f0-9]{64}", r["sha256"])
        ):
            raise ValueError("Amostra inválida.")
        prefix = "yearly_deforestation_biome." if label == "desmatamento" else "deter_amz."
        if not r["id"].startswith(prefix):
            raise ValueError("Fonte incompatível com a classe.")
        keys = [r["id"], r["sha256"]]
        if label == "garimpo":
            if (
                not r.get("sipam")
                or not r["sipam"].startswith("tb_alerta_garimpo.")
                or date.fromisoformat(r["data_sipam"]).year != day.year
                or not 0 <= (image - date.fromisoformat(r["data_sipam"])).days <= 90
                or not 0.25 <= r["intersecao"] <= 1
            ):
                raise ValueError("Garimpo exige interseção DETER e Censipam.")
            keys.append(r["sipam"])
        if seen.intersection(keys):
            raise ValueError("Polígono ou imagem duplicado.")
        seen.update(keys)
        (train if day.year == 2023 else test).append(r)
    if not train or not test:
        raise ValueError("São necessários os dois anos de referência.")
    holdout = [r for r in test if min(distance(r, t) for t in train) >= BUFFER_KM]
    for group in (train, holdout):
        if {r["classe"] for r in group} != set(model.CLASSES):
            raise ValueError("Classe ausente após separação espacial.")
    return train, holdout


def signature(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def extract(rows, weights, cache, offline=False):
    """Gera as ativações uma vez. A cache contém apenas recortes verificados."""
    cache.mkdir(exist_ok=True, parents=True)
    records = []
    for i, row in enumerate(rows, 1):
        path = cache / (row["sha256"] + ".npy")
        if path.exists():
            raw = np.load(path, allow_pickle=False)
        elif offline:
            raise FileNotFoundError(path)
        else:
            raw = data.fetch(row, row["cena"])
        if (
            raw.dtype != np.uint16
            or raw.shape != (7, data.SIDE, data.SIDE)
            or data.checksum(raw) != row["sha256"]
        ):
            raise ValueError(f"Recorte divergente do manifesto em {row['id']}")
        if not path.exists():
            tmp = path.with_suffix(".tmp")
            with tmp.open("wb") as f:
                np.save(f, raw, allow_pickle=False)
            os.replace(tmp, path)
        records.append(model.features(weights, raw, row["baseline"]))
        if i % 20 == 0:
            print(f"Prithvi · {i}/{len(rows)} recortes", flush=True)
    return np.stack(records)


def wilson(hits, n):
    """IC binomial descritivo de 95%. Não cobre viés de amostragem ou dependência espacial."""
    if not n:
        return None
    z = 1.959963984540054
    p = hits / n
    center = p + z * z / (2 * n)
    radius = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return [max(0.0, (center - radius) / (1 + z * z / n)), min(1.0, (center + radius) / (1 + z * z / n))]


def metrics(actual, predicted):
    """Matriz com a referência nas linhas. Precisão sem previsões é indefinida."""
    matrix = np.zeros((3, 3), dtype=int)
    np.add.at(matrix, (np.asarray(actual), np.asarray(predicted)), 1)
    per_class = {}
    for i, label in enumerate(model.CLASSES):
        tp = int(matrix[i, i])
        n = int(matrix[i].sum())
        positives = int(matrix[:, i].sum())
        per_class[label] = {
            "amostras": n,
            "previstos": positives,
            "acertos": tp,
            "precisao": tp / positives if positives else None,
            "revocacao": tp / n if n else None,
            "ic95_precisao_wilson": wilson(tp, positives),
            "ic95_revocacao_wilson": wilson(tp, n),
            "f1": 2 * tp / (positives + n) if positives + n else 0.0,
        }
    return {
        "n": int(matrix.sum()),
        "acuracia": float(matrix.trace() / matrix.sum()),
        "f1_macro": float(np.mean([m["f1"] for m in per_class.values()])),
        "classes": per_class,
        "ordem": list(model.CLASSES),
        "matriz": matrix.tolist(),
    }


def _fit(weights, x, y, epochs, validation=None):
    import torch
    from torch.nn import functional as F

    torch.manual_seed(SEED)
    net = model.build(weights)
    optimizer = torch.optim.AdamW(
        [
            {"params": [*net.up.parameters(), *net.down.parameters()], "lr": 0.001},
            {"params": net.head.parameters(), "lr": 0.003},
        ],
        weight_decay=0.01,
    )
    counts = torch.bincount(y, minlength=3)
    if (counts == 0).any():
        raise ValueError("Treino sem exemplo de uma das classes.")
    class_weight = len(y) / (3 * counts.float())
    scores = {}
    for epoch in range(1, epochs + 1):
        net.train()
        for idx in torch.randperm(len(y)).split(16):
            optimizer.zero_grad()
            loss = F.cross_entropy(net(x[idx]), y[idx], weight=class_weight)
            if not torch.isfinite(loss):
                raise ValueError("Perda não finita.")
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            optimizer.step()
        if validation is not None and epoch in EPOCHS:
            with torch.no_grad():
                scores[epoch] = net.eval()(validation).argmax(dim=1).numpy()
    return net.eval(), scores


def train(weights, rows, features):
    """Escolhe o número de épocas apenas nos blocos de 2023 agrupados por tile MGRS."""
    import torch
    from sklearn.model_selection import StratifiedGroupKFold

    if any(not r["data"].startswith("2023-") for r in rows):
        raise ValueError("A seleção de épocas aceita somente treino de 2023.")
    x = torch.from_numpy(features)
    y = torch.tensor([model.CLASSES.index(r["classe"]) for r in rows])
    tiles = [r["cena"].split("_")[4] for r in rows]
    splitter = StratifiedGroupKFold(n_splits=4, shuffle=True, random_state=SEED)
    oof = {e: np.full(len(y), -1) for e in EPOCHS}
    for ti, vi in splitter.split(features, y.numpy(), tiles):
        _, fold = _fit(weights, x[ti], y[ti], max(EPOCHS), x[vi])
        for epoch in EPOCHS:
            oof[epoch][vi] = fold[epoch]
    scores = {e: metrics(y.numpy(), v)["f1_macro"] for e, v in oof.items()}
    best = max(EPOCHS, key=scores.get)
    final, _ = _fit(weights, x, y, best)
    return final, {"epocas": best, "f1_macro_validacao_cruzada": scores, "tiles": len(set(tiles))}


def geography(training, holdout, truth, predictions):
    """Sensibilidade a uma separação mais estrita, sem reajuste do modelo."""
    tiles = {r["cena"].split("_")[4] for r in training}
    other = {r["cena"].split("_")[4] for r in holdout}
    indices = [i for i, r in enumerate(holdout) if r["cena"].split("_")[4] not in tiles]
    return {
        "tiles_teste": len(other),
        "tiles_comuns": len(tiles & other),
        "cenas_comuns": len({r["cena"] for r in training} & {r["cena"] for r in holdout}),
        "teste_apenas_tiles_ineditos": metrics([truth[i] for i in indices], [predictions[i] for i in indices])
        if indices
        else None,
    }


def run(rows, weights, output, cache, offline):
    import torch

    torch.set_num_threads(min(2, torch.get_num_threads()))
    training, holdout = split(rows)
    train_features = extract(training, weights, cache, offline)
    final, selection = train(weights, training, train_features)
    output.mkdir(parents=True, exist_ok=True)
    dest = output / model.CHECKPOINT.name
    model.write_model(dest, final, signature(training))
    # O teste externo só é processado após gravar e reabrir o modelo final.
    deployed = model.load_model(dest, weights)
    test_features = extract(holdout, weights, cache, offline)
    with torch.inference_mode():
        predictions = deployed(torch.from_numpy(test_features)).argmax(dim=1).tolist()
    truth = [model.CLASSES.index(r["classe"]) for r in holdout]
    result = {
        "versao": model.SCHEMA,
        "seed": SEED,
        "rank": model.RANK,
        "sha256_base": base.SHA256,
        "sha256_adaptador": hashlib.sha256(dest.read_bytes()).hexdigest(),
        "sha256_treino": signature(training),
        "sha256_teste": signature(holdout),
        "n_treino": len(training),
        "treino_por_classe": {k: sum(r["classe"] == k for r in training) for k in model.CLASSES},
        "n_excluidos_distancia": len(rows) - len(training) - len(holdout),
        "distancia_minima_km": min(distance(t, v) for t in training for v in holdout),
        "selecao": selection,
        "teste": metrics(truth, predictions),
        "geografia": geography(training, holdout, truth, predictions),
        "predicoes": [
            {"id": row["id"], "referencia": row["classe"], "predicao": model.CLASSES[i]}
            for row, i in zip(holdout, predictions, strict=True)
        ],
    }
    (output / "metricas.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--manifesto", type=Path, default=MANIFEST)
    cli.add_argument("--saida", type=Path, default=Path("data/treino-prithvi"))
    cli.add_argument("--cache", type=Path, default=Path("data/recortes-prithvi"))
    cli.add_argument("--offline", action="store_true")
    args = cli.parse_args()
    checkpoint = base.weight_path(os.environ.get("GAIA_MODELS", "/tmp/gaia_models"))
    weights = base._encoder(checkpoint, "cpu", checkpoint.stat().st_mtime_ns)
    report = run(json.loads(args.manifesto.read_text()), weights, args.saida, args.cache, args.offline)
    print(json.dumps(report["teste"], indent=2))
