from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import satellite_engine as satellite


def test_sentinel_catalog_only_selects_calibrated_cogs(monkeypatch):
    url = "https://sentinel-cogs.s3.us-west-2.amazonaws.com/example"
    assets = {
        "red": {"href": f"{url}/red.tif", "raster:bands": [{"scale": 0.0001, "offset": -0.1}]},
        "nir": {"href": f"{url}/nir.tif", "raster:bands": [{"scale": 0.0001, "offset": -0.1}]},
        "scl": {"href": f"{url}/scl.tif"},
    }
    scene = {"id": "s2-a", "properties": {"datetime": "2026-12-05T12:00:00Z"}, "assets": assets}
    wrong_host = {"href": "https://example.com/other.tif", "raster:bands": [{"scale": 0.0001}]}
    response = {"features": [
        scene,
        {**scene, "id": "incomplete", "assets": {"red": assets["red"]}},
        {**scene, "id": "unverified", "assets": {**assets, "red": wrong_host}},
    ]}

    def search(request, timeout):
        assert request.full_url == satellite.EARTH_SEARCH
        assert request.get_method() == "POST"
        assert json.loads(request.data)["collections"] == ["sentinel-2-l2a"]
        return BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(satellite.urllib.request, "urlopen", search)
    result = satellite._cenas_observadas((-54, -9, -52, -7), date(2026, 12, 1), date(2026, 12, 6))
    assert [item.id for item in result] == ["s2-a"]
    assert result[0].bandas["red"][1:] == (0.0001, -0.1)


def test_observed_satellite_compares_aligned_clear_pixels_and_labels_result(tmp_path, monkeypatch):
    rasterio = pytest.importorskip("rasterio")
    from rasterio.transform import from_origin
    from rasterio.warp import transform

    assert satellite.HAS_RASTERIO
    longitude, latitude = -53, -8
    east, north = transform("EPSG:4326", "EPSG:32722", [longitude], [latitude])
    today = datetime.now(timezone.utc).date()

    def scene(id, captured, red, nir, cloud=False):
        bands = {}
        for name, value, cells, spacing in (("red", red, 80, 20), ("nir", nir, 80, 20), ("scl", 4, 40, 40)):
            path = tmp_path / f"{id}-{name}.tif"
            values = np.full((cells, cells), value, dtype="uint16")
            if cloud and name == "scl":
                values[:, :cells // 2] = 9
            with rasterio.open(
                path, "w", driver="GTiff", width=cells, height=cells, count=1, dtype="uint16",
                crs="EPSG:32722", transform=from_origin(east[0] - 800, north[0] + 800, spacing, spacing),
                nodata=0,
            ) as image:
                image.write(values, 1)
            bands[name] = (str(path), 1 if name == "scl" else 0.0001, 0)
        return satellite.CenaObservada(id, captured, bands)

    current = scene("recent", today, 3000, 3300, cloud=True)
    old = scene("old-a", today - timedelta(days=365), 1000, 5000)
    prior = scene("old-b", today - timedelta(days=370), 1000, 5000)
    historical = [old, prior]

    def catalog(bbox, start, end):
        assert bbox[0] < longitude < bbox[2]
        assert bbox[1] < latitude < bbox[3]
        return [current] if end == today else historical

    monkeypatch.setattr(satellite, "_cenas_observadas", catalog)
    app = FastAPI()
    satellite.register_endpoints(app)
    with TestClient(app) as client:
        parameters = {"lat": latitude, "lon": longitude, "raio_km": 0.5, "sandbox": False}
        response = client.get("/api/satellite/analisar", params=parameters)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["sandbox"] is False
        assert result["observacao"]["cena_atual"] == "recent"
        assert [item["id"] for item in result["observacao"]["cenas_referencia"]] == ["old-a", "old-b"]
        assert 40 < result["observacao"]["cobertura_comparada_pct"] < 60
        assert result["quedas_ndvi"] == 1
        alert = result["alertas"][0]
        assert alert["lon"] > longitude
        assert 30 < alert["area_ha"] < 50
        assert alert["artigo_legal"] == ""
        assert alert["overlap_ti"] is None

        report = client.get("/api/satellite/report", params=parameters)
        assert "CENAS OBSERVADAS" in report.text
        assert "old-a" in report.text

        historical[:] = [old]
        unavailable = client.get("/api/satellite/analisar", params=parameters)
        assert unavailable.status_code == 503
        assert "Histórico Sentinel-2 insuficiente" in unavailable.json()["detail"]
