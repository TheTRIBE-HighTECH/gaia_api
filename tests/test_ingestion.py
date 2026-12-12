import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest

from src import deter_real, ingestion
from src.analysis import analyze, build_wwf_report


def test_multipolygon_preserves_all_components_and_area_units():
    components = [
        [[[-53, -7], [-52, -7], [-52, -6], [-53, -6], [-53, -7]]],
        [[[-46, -14], [-44, -14], [-44, -12], [-46, -12], [-46, -14]]],
    ]
    feature = {
        "type": "Feature",
        "geometry": {"type": "MultiPolygon", "coordinates": components},
        "properties": {"gid": 17, "view_date": "2025-05-18T13:20:00Z", "areakm": 2},
    }

    alert, = ingestion.parse_geojson_features([feature], ingestion.DETER_SOURCE)
    assert alert["id"] == "17"
    assert alert["alert_date"] == "2025-05-18"
    assert alert["area_ha"] == 200
    assert alert["lat"] == pytest.approx(-11.7)
    assert alert["lon"] == pytest.approx(-46.5)
    assert alert["overlap_ti"] == "Kayapó"
    assert alert["metodo_overlap"] == "bbox_aproximada"
    assert ingestion.parse_geojson_features([feature], ingestion.DETER_SOURCE) == [alert]

    feature["properties"]["area_ha"] = 0.2
    tiny_alert, = ingestion.parse_geojson_features([feature], ingestion.DETER_SOURCE)
    assert tiny_alert["area_ha"] == 0.2
    assert tiny_alert["hash_integridade"] != alert["hash_integridade"]


def test_official_deter_geometry_supplies_total_area():
    ring = [[-53.0, -6.0], [-52.999, -6.0], [-52.999, -5.999], [-53.0, -5.999], [-53.0, -6.0]]
    feature = {
        "type": "Feature",
        "geometry": {"type": "MultiPolygon", "coordinates": [[ring]]},
        "properties": {
            "gid": "sample-1", "view_date": "2025-05-18", "areamunkm": 0.001,
            "areauckm": 0.0, "municipality": "Município de teste", "uf": "PA",
        },
    }
    alert, = ingestion.parse_geojson_features([feature], ingestion.DETER_SOURCE)
    assert alert["area_ha"] == pytest.approx(1.22, abs=0.04)
    assert alert["estado"] == "PA"
    assert alert["municipio"] == "Município de teste"


def test_deter_keeps_surface_of_repairable_self_intersection():
    ring = [[-53, -6], [-52.99, -5.99], [-53, -5.99], [-52.99, -6], [-53, -6]]
    feature = {
        "type": "Feature",
        "geometry": {"type": "MultiPolygon", "coordinates": [[ring]]},
        "properties": {"gid": "repairable", "view_date": "2018-01-14", "uf": "PA"},
    }
    alert, = ingestion.parse_geojson_features([feature], ingestion.DETER_SOURCE)
    assert alert["geometria_reparada"] is True
    assert alert["area_ha"] > 0


def test_deter_requeries_truncated_result_with_disjoint_dates():
    import asyncio
    from types import SimpleNamespace

    queried = []
    features = [{"id": 1}, {"id": 2}]

    class Session:
        @asynccontextmanager
        async def get(self, _url, *, params):
            queried.append(params["CQL_FILTER"])
            assert params["typeName"] == "deter-amz:deter_amz"

            async def payload(**_):
                if len(queried) == 1:
                    return {"features": [features[0]], "totalFeatures": 2}
                return {"features": [features[len(queried) - 2]], "totalFeatures": 1}

            yield SimpleNamespace(status=200, json=payload)

    day = datetime(2026, 1, 1).date()
    following_day = day + timedelta(days=1)
    result = asyncio.run(ingestion._deter_window(Session(), day, following_day))
    assert result == features
    assert queried[1:] == [
        "view_date >= '2026-01-01' AND view_date <= '2026-01-01'",
        "view_date >= '2026-01-02' AND view_date <= '2026-01-02'",
    ]


def test_historical_ingestion_requests_small_disjoint_windows(monkeypatch):
    import asyncio

    windows = []

    async def fetch(_session, start, end):
        windows.append((start, end))
        return []

    monkeypatch.setattr(ingestion, "_deter_window", fetch)
    assert asyncio.run(ingestion._fetch_deter(days_back=30)) == []
    assert [(end - start).days + 1 for start, end in windows] == [8, 8, 8, 7]
    assert all(left[1] + timedelta(days=1) == right[0] for left, right in zip(windows, windows[1:]))


@pytest.mark.parametrize(("status", "payload", "is_error"), [
    (200, {"type": "FeatureCollection", "features": []}, False),
    (200, {"exception": "Unexpected layer"}, True),
    (503, {}, True),
])
def test_real_ingest_distinguishes_empty_from_source_failure(monkeypatch, status, payload, is_error):
    class Response:
        def __init__(self):
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def json(self, **_):
            return payload

    class Session:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        def get(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(ingestion.aiohttp, "ClientSession", Session)
    if is_error:
        with pytest.raises(ingestion.IngestionUnavailable):
            ingestion.ingest(sandbox=False)
    else:
        assert ingestion.ingest(sandbox=False) == []


def test_sandbox_date_range_and_provenance(monkeypatch):
    batches = []

    def save_ingestion(alerts, **kwargs):
        batches.append((alerts, kwargs))

    monkeypatch.setattr(ingestion.db, "save_ingestion", save_ingestion)
    alerts = ingestion.ingest(days_back=3, sandbox=True, n_sandbox=10)
    assert alerts == ingestion.ingest(days_back=3, sandbox=True, n_sandbox=10)
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=3)
    assert all(start.isoformat() <= alert["alert_date"] <= today.isoformat() for alert in alerts)
    assert len(batches) == 2
    assert batches[0] == batches[1]
    assert batches[0][1]["source"] == ingestion.SANDBOX_SOURCE
    assert batches[0][1]["endpoint"] is None
    assert batches[0][1]["sandbox"] is True


def test_forecast_source_does_not_query_prodes_or_substitute_simulation(monkeypatch, tmp_path):
    monkeypatch.setattr(deter_real, "CACHE_PATH", str(tmp_path / "deter.sqlite"))
    queries = []

    def fetch(_url, layer, filter_query, *, max_features):
        queries.append((layer, filter_query, max_features))
        assert layer == deter_real.config.api.deter_layer
        if len(queries) > 1:
            raise ingestion.IngestionUnavailable("TerraBrasilis fora do ar")
        return []

    monkeypatch.setattr(deter_real, "_fetch_wfs", fetch)
    assert deter_real.load_deter_for_forecast(n_months=6) == []
    assert deter_real.load_deter_for_forecast(n_months=3) == []
    with pytest.raises(ingestion.IngestionUnavailable):
        deter_real.load_deter_for_forecast(n_months=12)
    assert len(queries) == 2


def test_report_provenance_content_hash_and_json_safe_missing_fields():
    demo = {
        "id": "sim-1",
        "alert_date": "2025-08-02",
        "area_ha": 7,
        "lat": float("nan"),
        "lon": float("inf"),
        "nivel_risco": "CRÍTICO",
        "fonte": ingestion.SANDBOX_SOURCE,
        "metodo_overlap": ingestion.OVERLAP_METHOD,
    }
    prodes = {"id": "prodes-1", "alert_date": "2024", "fonte": ingestion.PRODES_SOURCE}
    report = analyze([demo, prodes])
    assert report["resumo"]["periodo"] == {"inicio": "2024", "fim": "2025-08-02"}
    assert report["resumo"]["fontes"] == [ingestion.PRODES_SOURCE, ingestion.SANDBOX_SOURCE]
    assert report["resumo"]["inclui_simulacao"] is True
    assert report["criticos"]["top_casos"][0]["lat"] is None
    assert report["criticos"]["top_casos"][0]["lon"] is None
    assert report["sazonalidade"]["pico_meses"] == [8]
    json.dumps(report, allow_nan=False)
    assert "Dados simulados" in build_wwf_report(report)
    assert "caixas delimitadoras aproximadas" in build_wwf_report(report)
    assert report["resumo"]["dataset_hash"] == analyze([prodes, demo])["resumo"]["dataset_hash"]
    changed = analyze([{**demo, "area_ha": 9}, prodes])
    assert report["resumo"]["dataset_hash"] != changed["resumo"]["dataset_hash"]
    assert "Nenhum alerta" in build_wwf_report(analyze([]))
