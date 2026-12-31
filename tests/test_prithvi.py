"""Testes offline. A paridade usa apenas os pesos oficiais previamente instalados."""

import hashlib
import json
from dataclasses import replace
from unittest.mock import Mock

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import ml_engine
from src import prithvi as p

A = "S2A_MSIL2A_20250812T135131_R024_T22MCB_20250812T184613"
B = "S2C_MSIL2A_20261103T134701_R024_T22MCB_20261103T170607"
PARAMS = {"lat": -3.33, "lon": -52.28, "anterior": A, "atual": B}
ROUTE = "/api/ml/analisar/prithvi"


@pytest.fixture
def pair():
    x = np.broadcast_to(p.MEAN[:, None, None], (6, 512, 512)).copy()
    scene = p.Scene(A, "2025-08-12", (0, 0, 1, 1), x, np.zeros((512, 512), bool), p.BANDS)
    return scene, replace(scene, day="2026-11-03", item=B, bands=x.copy(), excluded=scene.excluded.copy())


def test_masks_common_grid_and_cropped_bounds(pair):
    a, b = pair
    a.excluded[16:64, 16:64] = True
    b.bands[1, 64:112, 64:112] = np.nan
    a.excluded[160:163, 160:208] = True
    b.excluded[163:166, 160:208] = True
    b.bands[3] += p.STD[3]

    def encode(x, keep):
        assert x.shape == (2, 6, 160, 160) and np.isfinite(x).all()
        assert keep.sum() == 97
        np.testing.assert_allclose(x[0], 0, atol=1e-5)
        assert x[1, 3, 0, 0] == 0 and x[1, 3, -1, -1] == pytest.approx(1, abs=1e-5)
        return np.tile([1.0, 0.0], (97, 1)), np.tile([0.0, 1.0], (97, 1))

    out = p.compare(a, b, encode)
    assert out["mediana"] == out["p90"] == 1
    assert out["celulas_validas"] == 97
    assert out["bbox"] == [1 / 32, 1 / 32, 31 / 32, 31 / 32]
    for index in (0, 1, 3):
        assert out["distancias"][index][index] is None
    assert out["fontes"][0]["url"] == p.STAC + A
    assert "alertas" not in out and "area_ha" not in out
    json.dumps(out, allow_nan=False)


def test_incompatible_data_never_inferred(pair):
    a, b = pair
    for wrong in [
        a,
        replace(b, day=a.day),
        replace(b, bounds=(0, 0, 1.1, 1)),
        replace(b, names=tuple(ml_engine.BAND_NAMES)),
        replace(b, excluded=np.ones_like(b.excluded)),
    ]:
        with pytest.raises(p.InvalidPair):
            p.compare(a, wrong, Mock(side_effect=AssertionError))
    with pytest.raises(p.Unavailable):
        p.compare(a, b, lambda *_: np.zeros((2, 100, 768)))


def test_download_atomic_verified_and_cached(tmp_path, monkeypatch):
    data = b"peso de teste"
    monkeypatch.setattr(p, "SHA256", hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(p, "SIZE", len(data))

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            return [self.content]

    response = Response()
    get = Mock(return_value=response)
    monkeypatch.setattr(p.requests, "get", get)
    path = p.weight_path(tmp_path)
    for bad in (data[:-1], data + b"!", b"x" * len(data)):
        response.content = bad
        with pytest.raises(p.Unavailable):
            p.download(tmp_path)
        assert not list(path.parent.iterdir())
    response.content = data
    assert p.download(tmp_path).read_bytes() == data
    get.reset_mock()
    assert p.download(tmp_path) == path
    get.assert_not_called()


def test_scl_offset_and_band_order(monkeypatch):
    def band(item, name, bounds):
        if name == "SCL":
            return np.array([[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]])
        return np.full((1, 12), 1100 + p.BANDS.index(name))

    monkeypatch.setattr(p, "_read_band", band)
    older = p._scene(A, "2025-08-12", 3.0, (0, 0, 1, 1))
    recent = p._scene(B, "2026-11-03", 5.0, (0, 0, 1, 1))
    assert older.bands[3, 0, 0] == 1103 and recent.bands[3, 0, 0] == 103
    assert np.flatnonzero(~recent.excluded).tolist() == [2, 4, 5, 6]


def test_endpoint_rejects_bad_inputs_and_missing_weights(tmp_path, monkeypatch):
    monkeypatch.setattr(ml_engine, "MODEL_DIR", tmp_path)
    app = FastAPI()
    ml_engine.register_endpoints(app)
    client = TestClient(app)
    monkeypatch.setattr(p.requests, "get", Mock(side_effect=AssertionError))
    assert not client.get("/api/ml/status").json()["prithvi"]["pesos_presentes"]
    assert client.get(ROUTE, params=PARAMS).status_code == 503
    for bad in (A, "https://example.org", "../file"):
        assert client.get(ROUTE, params={**PARAMS, "atual": bad}).status_code == 422


def test_live_path_mocked_without_network(tmp_path, monkeypatch, pair):
    pytest.importorskip("rasterio")
    path = p.weight_path(tmp_path)
    path.parent.mkdir()
    path.touch()
    monkeypatch.setattr(p, "_encoder", lambda *args: {})
    monkeypatch.setattr(p, "_metadata", lambda item: ("2025-08-12" if item == A else "2026-11-03", 5))
    monkeypatch.setattr(p, "_scene", lambda item, *args: pair[int(item == B)])
    monkeypatch.setattr(p, "_encode", lambda *args: np.ones((2, 100, 768)))
    result = p.analyze(tmp_path, "cpu", -3.33, -52.28, A, B)
    assert result["mediana"] == 0 and result["celulas_validas"] == 100
    with pytest.raises(p.InvalidPair):
        p.analyze(tmp_path, "cpu", -3.33, -52.28, B, A)
    monkeypatch.setattr(p, "_metadata", Mock(side_effect=p.requests.Timeout))
    with pytest.raises(p.Unavailable):
        p.analyze(tmp_path, "cpu", -3.33, -52.28, A, B)


def test_reference_encoder_when_official_weights_present():
    path = p.weight_path(ml_engine.MODEL_DIR)
    if not path.exists():
        pytest.skip("Instale os pesos locais com --baixar-modelo para testar paridade.")
    pytest.importorskip("torch")
    # PrithviViT.forward_features da revisão oficial fixada, com T=1.
    x = np.linspace(-1, 1, 6 * 160 * 160, dtype=np.float32).reshape(1, 6, 160, 160)
    w = p._encoder(path, "cpu", path.stat().st_mtime_ns)
    vectors = p._encode(w, x, np.ones((10, 10), bool))
    expected = [
        [0.08265648, -0.01070186],
        [0.08616640, 0.02286384],
        [0.07834068, 0.03992312],
        [0.05308552, 0.05919768],
    ]
    assert vectors.shape == (1, 100, 768)
    np.testing.assert_allclose(vectors[0, [0, 19, 77, 99], :2], expected, atol=1e-5)
