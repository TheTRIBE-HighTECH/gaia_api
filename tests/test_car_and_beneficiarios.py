import io
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import beneficiarios_engine, car_graph


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(beneficiarios_engine, "DB_PATH", str(tmp_path / "beneficiarios.db"))
    monkeypatch.setattr(beneficiarios_engine, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(car_graph, "CAR_CACHE_PATH", str(tmp_path / "car.db"))
    app = FastAPI()
    beneficiarios_engine.register_endpoints(app)
    car_graph.register_endpoints(app)
    with TestClient(app) as test_client:
        yield test_client


def test_car_indisponivel_preserva_erro_e_demo_explicita(client, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("fonte fora do ar")

    monkeypatch.setattr(car_graph.urllib.request, "urlopen", unavailable)
    for endpoint in ("/api/car/analise", "/api/car/report"):
        assert client.get(endpoint, params={"sandbox": "false"}).status_code == 503
    assert client.post("/api/car/refresh").status_code == 503
    demo = client.get("/api/car/analise", params={"sandbox": "true"})
    assert demo.status_code == 200
    assert demo.json()["origem"] == "CAR/SINTETICO"
    assert demo.json()["tipo_resultado"] == "indicios_heuristicos"


def test_car_resposta_valida_vazia_permanece_real(client, monkeypatch):
    def empty(*args, **kwargs):
        return io.BytesIO(json.dumps({"type": "FeatureCollection", "features": []}).encode())

    monkeypatch.setattr(car_graph.urllib.request, "urlopen", empty)
    response = client.get("/api/car/analise", params={"sandbox": "false"})
    assert response.status_code == 200
    assert response.json()["origem"] == car_graph.CAR_WFS_SOURCE
    assert response.json()["imoveis_analisados"] == 0


def test_beneficiarios_exige_fontes_vinculadas_e_rotula_simulacao(client, monkeypatch):
    def unexpected_network(*args, **kwargs):
        pytest.fail("Não há fonte configurada que vincule titulares à rede de imóveis")

    monkeypatch.setattr(beneficiarios_engine.urllib.request, "urlopen", unexpected_network)
    assert client.get("/api/beneficiarios/analisar", params={"sandbox": "false"}).status_code == 503
    demo = client.get("/api/beneficiarios/analisar", params={"sandbox": "true"})
    assert demo.status_code == 200
    assert demo.json()["sandbox"] is True
    assert all(entry["fontes"] == ["sandbox/synthetic"] for entry in demo.json()["beneficiarios"])
    assert "DADOS SINTÉTICOS" in client.get("/api/beneficiarios/report").text


def test_car_uses_the_published_state_layer_and_fields(client, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    def observed(request, **_):
        params = parse_qs(urlsplit(request.full_url).query)
        assert params["typeNames"] == ["sicar:sicar_imoveis_pa"]
        assert params["srsName"] == ["EPSG:4326"]
        assert params["CQL_FILTER"] == ["municipio ILIKE '%Altamira%'"]
        ring = [[-53, -6], [-52.99, -6], [-52.99, -5.99], [-53, -5.99], [-53, -6]]
        return io.BytesIO(json.dumps({"features": [{
            "id": "public-test",
            "geometry": {"type": "MultiPolygon", "coordinates": [[ring]]},
            "properties": {"uf": "PA", "municipio": "Altamira", "area": 100, "cod_imovel": "PA-Teste",
                           "status_imovel": "AT", "dat_criacao": "2023-11-09"},
        }]}).encode())

    monkeypatch.setattr(car_graph.urllib.request, "urlopen", observed)
    response = client.get("/api/car/analise", params={"sandbox": "false", "estado": "PA", "municipio": "Altamira"})
    assert response.status_code == 200
    assert response.json()["imoveis_analisados"] == 1
    record, = car_graph._load_car_cache("PA", "Altamira")
    assert record.car_codigo == "PA-Teste"
    assert record.area_ha == 100
    assert record.data_inscricao == "2023-11-09"
