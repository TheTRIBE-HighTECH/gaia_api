import json
from dataclasses import replace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src import analysis_ai, database, deter_real, expansion_forecast, fractal_engine, hydro_engine, ml_engine
from src.ingestion import IngestionUnavailable


def test_fractal_analysis_produces_serializable_metrics():
    series = fractal_engine.generate_prodes_series(120)

    result = fractal_engine.run_analysis(series, persist=False)

    assert result["H_mean"] == pytest.approx(fractal_engine.estimate_hurst(series.values))
    assert result["n_windows"] > 0
    json.dumps(result, allow_nan=False)


def test_forecast_projects_slopes_in_degrees_across_missing_months():
    frente = {"nome": "Teste", "lat": -8.0, "lon": -53.0}
    alerts = [
        {
            "alert_date": f"2025-{month:02}-{day:02}",
            "lat": frente["lat"] + 0.1 * (month - 1),
            "lon": frente["lon"] - 0.05 * (month - 1),
            "area_ha": 10,
        }
        for month in (1, 3, 4, 7)
        for day in (1, 2, 3)
    ]

    vector = expansion_forecast.VectorExpansionModel().calcular(alerts, frente, horizonte_dias=120)

    assert vector is not None
    assert vector.lat_pred_30d == pytest.approx(-7.3)
    assert vector.lon_pred_30d == pytest.approx(-53.35)
    assert vector.lat_pred_horizonte == pytest.approx(-7.0)
    assert vector.lon_pred_horizonte == pytest.approx(-53.5)


def test_forecast_endpoints_honor_real_mode_and_months(monkeypatch):
    load_real = Mock(return_value=[])
    monkeypatch.setattr(deter_real, "load_deter_for_forecast", load_real)
    monkeypatch.setattr(expansion_forecast, "generate_expansion_data", Mock(side_effect=AssertionError))
    app = FastAPI()
    expansion_forecast.register_endpoints(app)
    client = TestClient(app)

    params = {"sandbox": "false", "n_meses": 8}
    json_response = client.get("/api/forecast/expansion", params=params)
    report_response = client.get("/api/forecast/expansion/report", params=params)

    assert json_response.status_code == 200
    assert json_response.json()["sandbox"] is False
    assert json_response.json()["n_alertas_input"] == 0
    assert report_response.status_code == 200
    assert "dados reais" in report_response.text
    assert len(load_real.call_args_list) == 2
    assert all(call.kwargs == {"n_months": 8} for call in load_real.call_args_list)

    load_real.side_effect = IngestionUnavailable("consulta indisponível")
    assert client.get("/api/forecast/expansion", params=params).status_code == 503


def test_ml_status_without_torch_and_sandbox_does_not_write(monkeypatch, tmp_path):
    path = tmp_path / "ml.db"
    monkeypatch.setattr(ml_engine, "HAS_TORCH", False)
    real_engine = ml_engine.MLEngine
    monkeypatch.setattr(ml_engine, "MLEngine", lambda: real_engine(db_path=str(path)))
    app = FastAPI()
    ml_engine.register_endpoints(app)
    client = TestClient(app)

    status = client.get("/api/ml/status")
    synthetic = client.get("/api/ml/analisar")

    assert status.status_code == 200
    assert status.json()["modo_atual"] == "threshold"
    assert synthetic.status_code == 200
    assert synthetic.json()["sandbox"] is True
    assert all(alert["fonte"] == "sintetico/calibrado" for alert in synthetic.json()["alertas"])
    assert not path.exists()

    monkeypatch.setattr(ml_engine, "HAS_RASTERIO", True)
    monkeypatch.setattr(ml_engine, "buscar_cenas_sentinel2", Mock(return_value=[]))
    monkeypatch.setattr(ml_engine, "gerar_patch_sintetico", Mock(side_effect=AssertionError))
    assert client.get("/api/ml/analisar", params={"sandbox": "false"}).status_code == 503


def test_hidroweb_unavailability_is_not_simulation(monkeypatch):
    monkeypatch.setattr(hydro_engine, "load_hidroweb", Mock(return_value=None))
    monkeypatch.setattr(hydro_engine, "generate_synthetic_hydro", Mock(side_effect=AssertionError))
    app = FastAPI()
    hydro_engine.register_endpoints(app)
    client = TestClient(app)

    result = client.get(
        "/api/hidro/analise",
        params={"sandbox": "false", "codigo": hydro_engine.ESTACOES_ANA[0]["codigo"]},
    )

    assert result.status_code == 503
    assert client.get("/api/hidro/report", params={"sandbox": "false"}).status_code == 503


def test_observed_hydro_keeps_flow_without_unavailable_basin_comparison(monkeypatch):
    estacao = hydro_engine.ESTACOES_ANA[0]
    serie = replace(hydro_engine.generate_synthetic_hydro(estacao, n_anos=1), fonte="ANA/HidroWeb-real")
    monkeypatch.setattr(hydro_engine, "load_hidroweb", Mock(return_value=serie))
    monkeypatch.setattr(hydro_engine, "hurst_demat_para_bacia", Mock(side_effect=AssertionError))
    app = FastAPI()
    hydro_engine.register_endpoints(app)

    response = TestClient(app).get("/api/hidro/analise", params={"sandbox": False, "codigo": estacao["codigo"]})

    assert response.status_code == 200
    resultado = response.json()["analises"][0]
    assert resultado["serie"]["fonte"] == "ANA/HidroWeb-real"
    assert resultado["hurst_vazao"] > 0
    assert resultado["hurst_demat"] is None
    assert resultado["nivel_alerta"] == "INDETERMINADO"


def test_ai_real_mode_uses_only_verified_context_and_persists_real_report(monkeypatch, tmp_path):
    local_report_db = tmp_path / "reports.db"
    monkeypatch.setattr(analysis_ai, "REPORT_DB_PATH", str(local_report_db))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "mock-test")
    monkeypatch.setattr(analysis_ai, "HAS_ANTHROPIC", True)
    load_alerts = Mock(return_value=[
        {"id": "deter-verified", "fonte": "DETER/INPE", "lat": -4.5, "lon": -53.8},
        {"id": "sandbox-record", "fonte": "sandbox/synthetic", "lat": -4.5, "lon": -53.8},
    ])
    monkeypatch.setattr(database.db, "get_alerts_for_report", load_alerts)
    claude = Mock(return_value={"hipotese": "Hipótese de teste", "probabilidade_pct": 20})
    monkeypatch.setattr(analysis_ai.AnalysisEngine, "_chamar_claude", claude)
    app = FastAPI()
    analysis_ai.register_endpoints(app)
    client = TestClient(app)
    params = {"lat": -4.5, "lon": -53.8}

    sandbox = client.post("/api/ai/analisar", params=params)
    actual = client.post("/api/ai/analisar", params={**params, "sandbox": False})

    assert sandbox.status_code == actual.status_code == 200
    assert sandbox.json()["sandbox"] is True
    assert actual.json()["sandbox"] is False
    assert "FIRMS" in actual.json()["camadas_indisponiveis"]
    load_alerts.assert_called_once_with(days=90, sandbox=False)
    claude.assert_called_once()
    prompt = json.loads(claude.call_args.args[0])
    assert "deter-verified" in str(prompt)
    assert "sandbox-record" not in str(prompt)
    assert [report["id"] for report in client.get("/api/ai/reports").json()["reports"]] == [actual.json()["id"]]


def test_ai_gemini_default_sends_structured_request_and_rejects_truncation(monkeypatch, tmp_path):
    monkeypatch.setattr(analysis_ai, "REPORT_DB_PATH", str(tmp_path / "reports.db"))
    monkeypatch.delenv("GAIA_AI_PROVIDER", raising=False)
    monkeypatch.delenv("GAIA_AI_MODEL", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-test")
    monkeypatch.setattr(database.db, "get_alerts_for_report", Mock(return_value=[
        {"id": "deter-verified", "fonte": "DETER/INPE", "lat": -4.5, "lon": -53.8},
    ]))
    report = {
        "hipotese": "Hipótese de teste", "probabilidade_pct": 20,
        "nivel_urgencia": "MONITORAR", "raciocinio": "Dados limitados ao alerta DETER.",
        "conexoes": [], "evidencias": [], "artigos_legais": [], "encaminhar_para": [], "incertezas": [],
    }
    candidate = {"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(report)}]}}
    upstream = Mock(status_code=200)
    upstream.json.return_value = {"candidates": [candidate]}
    post = Mock(return_value=upstream)
    monkeypatch.setattr(analysis_ai.requests, "post", post)
    app = FastAPI()
    analysis_ai.register_endpoints(app)
    client = TestClient(app)
    params = {"lat": -4.5, "lon": -53.8, "sandbox": False}

    result = client.post("/api/ai/analisar", params=params)

    assert result.status_code == 200
    assert result.json()["modelo_ia"] == "gemini-3.1-flash-lite"
    request = post.call_args
    assert request.args == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent",
    )
    assert request.kwargs["headers"] == {"x-goog-api-key": "gemini-test"}
    body = request.kwargs["json"]
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert "hipotese" in body["generationConfig"]["responseJsonSchema"]["required"]
    context = json.loads(body["contents"][0]["parts"][0]["text"])
    assert "deter-verified" in str(context)
    assert "HIDRO" in context["camadas_indisponiveis"]

    candidate["finishReason"] = "MAX_TOKENS"
    assert client.post("/api/ai/analisar", params=params).status_code == 502
    assert len(client.get("/api/ai/reports").json()["reports"]) == 1


def test_public_ml_catalog_uses_earth_search_band_names_and_scale(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    assets = {
        key: SimpleNamespace(href=f"https://example.invalid/{key}.tif", extra_fields={
            "raster:bands": [{"scale": 0.0001, "offset": -0.1}],
        }) for key in ml_engine.EARTH_ASSET_KEYS.values()
    }
    item = SimpleNamespace(id="public-test", datetime=datetime(2025, 7, 15, tzinfo=timezone.utc),
                           properties={}, assets=assets)
    catalog = Mock()
    catalog.search.return_value.items.return_value = iter([item])
    client = SimpleNamespace(open=Mock(return_value=catalog))
    monkeypatch.setattr(ml_engine, "HAS_PYSTAC", True)
    monkeypatch.setattr(ml_engine, "pystac_client", SimpleNamespace(Client=client), raising=False)

    scene, = ml_engine.buscar_cenas_sentinel2(-9.5, -63.05, data_ini="2025-07-01", data_fim="2025-07-15")
    assert scene["endpoint"] == "aws_element84"
    assert scene["assets"]["B08"].endswith("/nir.tif")
    assert scene["calibration"]["B04"] == pytest.approx((1.0, -1000.0))
    assert catalog.search.call_args.kwargs["sortby"] == "-properties.datetime"


def test_public_hidroweb_parses_consistent_daily_flows():
    from datetime import date

    xml = b"""<DataTable xmlns="http://MRCS/"><diff><data xmlns="">
    <SerieHistorica><EstacaoCodigo>17050001</EstacaoCodigo><NivelConsistencia>2</NivelConsistencia>
    <DataHora>2024-02-01 00:00:00</DataHora><MediaDiaria>1</MediaDiaria>
    <Vazao27>999</Vazao27><Vazao28>32,25</Vazao28><Vazao29>0</Vazao29><Vazao30>100</Vazao30>
    </SerieHistorica>
    <SerieHistorica><EstacaoCodigo>17050001</EstacaoCodigo><NivelConsistencia>1</NivelConsistencia>
    <DataHora>2024-02-01</DataHora><MediaDiaria>1</MediaDiaria><Vazao29>10</Vazao29>
    </SerieHistorica></data></diff></DataTable>"""
    assert hydro_engine._daily_flows(xml, "17050001", date(2024, 2, 28), date(2024, 3, 1)) == {
        "2024-02-28": 32.25, "2024-02-29": 0,
    }
