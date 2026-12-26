import io
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import beneficiarios_engine, car_graph, politico_engine


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(beneficiarios_engine, "DB_PATH", str(tmp_path / "beneficiarios.db"))
    monkeypatch.setattr(beneficiarios_engine, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(car_graph, "CAR_CACHE_PATH", str(tmp_path / "car.db"))
    monkeypatch.delenv("GAIA_VINCULOS_ARQUIVO", raising=False)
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


def test_vinculos_documentais_cruzam_chaves_e_resolvem_nome_oficial(client, monkeypatch, tmp_path):
    common = {
        "rede_id": "REDE-TESTE", "fonte": "Acervo de teste", "referencia": "DOC-123",
        "descricao": "Registro de teste", "revisado_em": "2026-12-01",
    }
    car = {"car_codigo": "PA-TESTE", "titular_ref": "titular-interno"}
    identifying = {"parlamentar_id": "DEP-123"}
    rows = [
        {**common, **car, **identifying, "tipo": "titularidade", "titular_exibicao": "Titular A"},
        {**common, **car, **identifying, "tipo": "doacao"},
        {**common, **car, **identifying, "tipo": "imovel"},
        {**common, **identifying, "tipo": "voto"},
        {**common, **identifying, "tipo": "comissao"},
        {**common, **car, "tipo": "doacao", "parlamentar_id": "DEP-999", "titular_ref": "outra-chave"},
        {**common, **car, "tipo": "imovel", "parlamentar_id": "DEP-999"},
        {**common, "tipo": "voto", "parlamentar_id": "DEP-999"},
    ]
    arquivo = tmp_path / "acervo.json"
    arquivo.write_text(json.dumps(rows))
    monkeypatch.setenv("GAIA_VINCULOS_ARQUIVO", str(arquivo))
    monkeypatch.setenv("GAIA_POLITICO_DEMO_DB", str(tmp_path / "politico.db"))

    def detalhe(self, codigo):
        assert codigo == "123"
        return {"id": 123, "ultimoStatus": {"nome": "Nome da Câmara"}}

    monkeypatch.setattr(politico_engine.CamaraAPIConnector, "detalhe_deputado", detalhe)
    politico_engine.register_endpoints(client.app)
    params = {"rede_id": "REDE-TESTE", "sandbox": False}
    vinculos = client.get("/api/beneficiarios/analisar", params=params).json()
    assert vinculos["n_vinculos"] == 1
    assert vinculos["titularidades"][0]["referencia"] == "DOC-123"
    assert "titular_ref" not in vinculos["titularidades"][0]
    # O acervo manual continua consultável em separado e não alimenta a cadeia oficial.
    monkeypatch.setenv("POLITICO_DB", str(tmp_path / "oficial.db"))
    assert client.get("/api/politico/analisar", params=params).json()["POL_VINCULOS"] is None
    response = client.get("/api/politico/documentos", params=params)
    assert response.status_code == 200
    politico = response.json()
    assert politico["parlamentares"]["DEP-123"]["nome"] == "Nome da Câmara"
    assert "DEP-999" not in response.text
    assert politico["score"] is None
    assert [c["peso_pct"] for c in politico["componentes"].values()] == [40, 30, 20, 10]
    assert all(len(c["evidencias"]) == 1 for c in politico["componentes"].values())
    vazio = client.get("/api/beneficiarios/analisar", params={**params, "rede_id": "AUSENTE"})
    assert vazio.json()["titularidades"] == []
    arquivo.write_text(json.dumps([{"tipo": "titularidade"}]))
    assert client.get("/api/politico/documentos", params=params).status_code == 503


def test_busca_historica_senado_le_uf_do_mandato(client, monkeypatch, tmp_path):
    monkeypatch.setenv("GAIA_POLITICO_DEMO_DB", str(tmp_path / "politico.db"))

    def dados_historicos(self, path):
        assert path == "/senador/lista/legislatura/56"
        return {"ListaParlamentarLegislatura": {"Parlamentares": {"Parlamentar": [{
            "IdentificacaoParlamentar": {"CodigoParlamentar": "123", "NomeParlamentar": "Parlamentar Histórico"},
            "Mandatos": {"Mandato": [{"UfParlamentar": "RO"}]},
        }]}}}

    monkeypatch.setattr(politico_engine.SenadoAPIConnector, "_get", dados_historicos)
    politico_engine.register_endpoints(client.app)
    response = client.get("/api/politico/parlamentares", params={
        "nome": "historico", "casa": "senado", "legislatura": 56,
    })
    assert response.status_code == 200
    parlamentar, = response.json()["parlamentares"]
    assert (parlamentar["id"], parlamentar["uf"]) == ("SEN-123", "RO")
