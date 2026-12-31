"""Testes offline de separação, recortes e adaptação do Prithvi com exemplos sintéticos."""

import hashlib

import numpy as np
import pytest

from src import prithvi
from src import prithvi_classifier as classifier
from src import prithvi_dataset as dataset
from src import train_prithvi as training


@pytest.fixture
def samples():
    rows = []
    for year in (2023, 2024):
        for i, label in enumerate(("desmatamento", "degradacao", "garimpo")):
            number = year * 10 + i
            prefix = "yearly_deforestation_biome" if label == "desmatamento" else "deter_amz"
            rows.append(
                {
                    "classe": label,
                    "id": f"{prefix}.{number}",
                    "data": f"{year}-06-01",
                    "data_cena": f"{year}-06-18",
                    "cena": f"S2A_MSIL2A_{year}0618T135131_R024_T22MCB_{year}0618T184613",
                    "baseline": 5.0,
                    "lat": -6.0 if year == 2023 else -7.0,
                    "lon": -55.0 + i,
                    "sha256": hashlib.sha256(str(number).encode()).hexdigest(),
                    "sipam": f"tb_alerta_garimpo.{number}" if i == 2 else None,
                    "data_sipam": f"{year}-06-10" if i == 2 else None,
                    "intersecao": 0.25 if i == 2 else None,
                }
            )
    return rows


def test_distance_filter_only_excludes_nearby_test_samples(samples):
    # Deslocamentos de 0,1 e 0,2 graus de latitude correspondem a 11,1 e 22,2 km.
    near = {**samples[3], "id": "yearly_deforestation_biome.999", "sha256": "b" * 64, "lat": -6.1}
    samples[3]["lat"] = -6.2
    train, test = training.split([near, *samples])
    assert train == samples[:3] and test == samples[3:]
    assert training.distance(near, train[0]) == pytest.approx(11.12, abs=0.02)
    assert all(training.distance(a, b) >= 15 for a in train for b in test)
    # Único representante do garimpo no teste agora fica dentro da margem.
    samples[5]["lat"] = -6.1
    with pytest.raises(ValueError):
        training.split(samples)


@pytest.mark.parametrize(
    "change",
    [
        {"classe": "mineracao"},
        {"id": "yearly_deforestation_biome.444"},
        {"sipam": None},
        {"intersecao": 0.249},
        {"data_sipam": "2023-06-10"},
        {"data_sipam": "2024-06-19"},
        {"data_sipam": "2024-02-01"},
        {"data": "2024-06-19"},  # Imagem anterior ao evento.
        {"data": "2024-03-19"},  # Janela excede 90 dias.
        {"data": "2023-12-30", "data_cena": "2024-01-01"},
        {"data_cena": "2024-06-19"},  # Dia incompatível com o ID da cena.
        {"baseline": float("nan")},
    ],
)
def test_split_rejects_invalid_provenance(samples, change):
    samples[5].update(change)
    with pytest.raises(ValueError):
        training.split(samples)


@pytest.mark.parametrize("key", ["id", "sipam", "sha256"])
def test_split_rejects_repeated_polygons_and_images(samples, key):
    samples[5][key] = samples[2][key]
    with pytest.raises(ValueError):
        training.split(samples)


def test_metrics_distinguish_precision_recall_and_undefined_precision():
    result = training.metrics([0, 0, 0, 1, 2, 2], [0, 0, 1, 1, 1, 1])
    assert result["ordem"] == ["desmatamento", "degradacao", "garimpo"]
    assert result["matriz"] == [[2, 1, 0], [0, 1, 0], [0, 2, 0]]
    assert result["n"] == 6 and result["acuracia"] == 0.5
    assert result["classes"]["desmatamento"]["revocacao"] == pytest.approx(2 / 3)
    assert result["classes"]["degradacao"]["precisao"] == 0.25
    assert result["classes"]["garimpo"]["precisao"] is None
    assert result["classes"]["garimpo"]["revocacao"] == 0
    assert result["f1_macro"] == pytest.approx((0.8 + 0.4 + 0) / 3)


@pytest.fixture
def raw():
    crop = np.full((7, 80, 80), 2000, dtype=np.uint16)
    crop[6] = 4
    return crop


def test_cloud_masks_and_missing_band_exclude_bad_crops(raw):
    assert dataset.usable(raw)
    raw[0, 39, 40] = 0
    assert not dataset.usable(raw)
    raw[0, 39, 40] = 2000
    raw[6, 32:34, 32:48] = 9  # Célula central com cobertura de 87,5%.
    assert not dataset.usable(raw)
    raw[6] = 4
    raw[6, :25] = 3  # Cobertura total de 68,75% apesar de centro limpo.
    assert not dataset.usable(raw)
    with pytest.raises(prithvi.InvalidPair):
        classifier.features({}, raw, 5.0)


def test_rotations_preserve_center_and_scale(raw, monkeypatch):
    # A célula inválida muda de quadrante a cada rotação, alterando o índice do centro.
    raw[6, :16, :16] = 9

    def encode(weights, inputs, mask, *, last_block):
        assert last_block and mask.sum() == 24
        np.testing.assert_allclose(inputs[0, :, 40, 40], (1000 - prithvi.MEAN) / prithvi.STD)
        indices = np.flatnonzero(mask)[None, :, None]
        return np.broadcast_to(indices, (1, 24, 768)), np.broadcast_to(-indices, (1, 24, 3072))

    monkeypatch.setattr(prithvi, "_encode", encode)
    features = classifier.features({}, raw, 5.0)
    assert features.shape == (4, 3840)
    assert np.all(features[:, :768] == 12)
    assert np.all(features[:, 768:] == -12)


def test_offline_cache_rejects_missing_or_tampered_image(raw, samples, tmp_path, monkeypatch):
    monkeypatch.setattr(dataset, "fetch", lambda *args: pytest.fail("Acesso à rede"))
    row = {**samples[0], "sha256": dataset.checksum(raw)}
    with pytest.raises(FileNotFoundError):
        training.extract([row], {}, tmp_path, offline=True)
    raw[1, 1, 1] += 1
    np.save(tmp_path / (row["sha256"] + ".npy"), raw, allow_pickle=False)
    with pytest.raises(ValueError):
        training.extract([row], {}, tmp_path, offline=True)


def test_lora_training_and_checkpoint_round_trip(tmp_path):
    torch = pytest.importorskip("torch")
    weights = {"norm.weight": torch.ones(768), "norm.bias": torch.zeros(768)}
    inputs = torch.randn((6, 4, 3840), generator=torch.Generator().manual_seed(17))
    labels = torch.tensor([0, 1, 2, 0, 1, 2])
    net, _ = training._fit(weights, inputs, labels, epochs=2)
    assert torch.count_nonzero(net.up.weight) > 0
    with torch.no_grad():
        state, hidden = inputs.split([768, 3072], dim=-1)
        delta = net.up.weight @ net.down.weight
        expected = torch.nn.functional.layer_norm(state + hidden @ delta.T, (768,), eps=1e-6)
        logits = net(inputs)
        assert logits.shape == (6, 3)
        torch.testing.assert_close(logits, net.head(expected).mean(dim=1), atol=1e-5, rtol=1e-5)
    path = tmp_path / "adapter.npz"
    training_hash = training.signature([{"id": "test"}])
    classifier.write_model(path, net, training_hash)
    restored = classifier.load_model(path, weights)
    torch.testing.assert_close(restored(inputs), logits)
    with np.load(path, allow_pickle=False) as saved:
        assert str(saved["treino"]) == training_hash
        incompatible = {**saved, "classes": np.array(classifier.CLASSES[::-1])}
    np.savez(path, **incompatible)
    with pytest.raises(prithvi.Unavailable):
        classifier.load_model(path, weights)


def test_epoch_selection_cannot_use_external_holdout(samples):
    pytest.importorskip("torch")
    with pytest.raises(ValueError):
        training.train({}, samples, np.zeros((len(samples), 4, 3840), dtype=np.float32))


def test_checkpoint_and_published_scores_agree_with_heldout_predictions():
    import json

    from sklearn.metrics import classification_report

    rows = json.loads(training.MANIFEST.read_text())
    train, test = training.split(rows)
    report = json.loads(training.MANIFEST.with_name("metricas.json").read_text())
    assert training.signature(train) == report["sha256_treino"]
    assert training.signature(test) == report["sha256_teste"]
    digest = hashlib.sha256(classifier.CHECKPOINT.read_bytes()).hexdigest()
    assert digest == classifier.ADAPTER_SHA256 == report["sha256_adaptador"]
    with np.load(classifier.CHECKPOINT, allow_pickle=False) as adapter:
        assert str(adapter["treino"]) == report["sha256_treino"]
        assert str(adapter["base"]) == prithvi.SHA256 == report["sha256_base"]
        assert tuple(adapter["classes"]) == classifier.CLASSES
        assert np.count_nonzero(adapter["up.weight"]) > 0
    events = report["predicoes"]
    assert [(x["id"], x["referencia"]) for x in events] == [(x["id"], x["classe"]) for x in test]
    actual = [x["referencia"] for x in events]
    predictions = [x["predicao"] for x in events]
    check = classification_report(actual, predictions, output_dict=True)
    scores = report["teste"]
    assert scores["acuracia"] == pytest.approx(check["accuracy"])
    assert scores["f1_macro"] == pytest.approx(check["macro avg"]["f1-score"])
    for label, c in scores["classes"].items():
        assert c["precisao"] == pytest.approx(check[label]["precision"])
        assert c["revocacao"] == pytest.approx(check[label]["recall"])
        assert c["f1"] == pytest.approx(check[label]["f1-score"])
    truth, pred = ([classifier.CLASSES.index(label) for label in labels] for labels in [actual, predictions])
    assert scores == training.metrics(truth, pred)
    assert report["geografia"] == training.geography(train, test, truth, pred)
    assert report["geografia"]["cenas_comuns"] == 0
    assert report["distancia_minima_km"] == pytest.approx(
        min(training.distance(t, v) for t in train for v in test)
    )


def test_no_inference_for_unverified_adapter(tmp_path, monkeypatch, samples):
    pytest.importorskip("torch")
    pytest.importorskip("rasterio")
    checkpoint = prithvi.weight_path(tmp_path)
    checkpoint.parent.mkdir()
    checkpoint.touch()
    monkeypatch.setattr(prithvi, "_encoder", lambda *args: {})
    monkeypatch.setattr(prithvi, "_metadata", lambda *args: pytest.fail("Acesso à rede"))
    with pytest.raises(prithvi.Unavailable, match="adaptador"):
        classifier.classify(tmp_path, "cpu", -6, -55, samples[0]["cena"], checkpoint=checkpoint)
