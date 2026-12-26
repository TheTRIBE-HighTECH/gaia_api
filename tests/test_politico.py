"""Respostas pequenas simuladas no limite HTTP. Nenhuma consulta externa."""

import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import politico_db as store
from src import politico_eleitoral as tse
from src import politico_engine as engine
from src import politico_geo as geo
from src import politico_legislativo as leg
from src import politico_sync as sync
from src.politico_cadeia import AVISO, analysis, graph
from tests import test_database_integration

database = test_database_integration.database

DOC = "12345678000190"
OTHER = "87654321000190"
CODE = "PA-1500602-" + "A" * 32
URL = "https://www.gov.br/teste"
NAME = "Sócio Sintético Reservado"


def polygon(n):
    return {"type": "Polygon", "coordinates": [[[0, 0], [n, 0], [n, n], [0, n], [0, 0]]]}


@pytest.fixture
def feed(monkeypatch, tmp_path):
    monkeypatch.setenv("POLITICO_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("POLITICO_ELEICOES", "2014,2022")
    monkeypatch.setenv("POLITICO_TSE_UFS", "PA")
    monkeypatch.setenv("POLITICO_UFS", "PA")
    state = SimpleNamespace(
        owner=DOC,
        embargo="ativo",
        alert=False,
        ambiguous=False,
        malformed=False,
        homonym=False,
        missing=False,
        seen=[],
        has_title=True,
        donor="12345678901",
        sightings=0,
    )

    def api(url, **params):
        assert url == geo.IBAMA + "/query"
        return {"count": int(not state.missing)}, URL

    def arc(layer, *args, **kwargs):
        if layer == geo.SIGEF or state.missing:
            return
        state.sightings += 1
        yield (
            dict(
                objectid=1,
                seq_tad=7,
                num_tad="7",
                serie_tad=None,
                uf="PA",
                municipio="Teste",
                dat_embargo=1700000000000,
                dat_ult_alteracao=None,
                cpf_cnpj_embargado=state.owner,
                qtd_area_embargada=3,
                origem_geom="Polígono",
                num_longitude_tad=None,
                num_latitude_tad=None,
            ),
            polygon(1),
            URL,
        )
        if state.malformed:
            yield {}, None, URL

    def wfs(base, layer, **params):
        if base == geo.CAR:
            for code in [CODE] + ([CODE.replace("AAAA", "BBBB")] if state.ambiguous else []):
                yield dict(cod_imovel=code, uf="PA", status_imovel="AT", area=9), polygon(2), URL
        elif state.alert:
            yield (
                dict(
                    gid="1",
                    view_date=geo.date.today().isoformat(),
                    classname="Alerta",
                    municipality="Teste",
                    areamunkm=0.03,
                    uf="PA",
                ),
                polygon(1),
                URL,
            )

    def docs(kind):
        common = dict(url=URL, consulta="2026-01-01", sha256="a" * 64)
        if kind == "situacao_embargo" and state.embargo:
            yield dict(**common, seq_tad=7, situacao=state.embargo)
        elif kind == "proprietario_atual" and state.has_title:
            yield dict(
                **common, imovel_id="CAR:" + CODE, cnpj=state.owner, natureza="PJ", data_aquisicao=None
            )

    monkeypatch.setattr(geo, "get", api)
    monkeypatch.setattr(geo, "arcgis", arc)
    monkeypatch.setattr(geo, "wfs", wfs)
    monkeypatch.setattr(geo, "public_documents", docs)
    monkeypatch.setattr(geo, "cached_parcels", lambda uf, g: geo.parcels(uf, g.bounds))

    def dav(url):
        if url == tse.RECEITA:
            return ["2026-01"]
        return {f"{f}{n}.zip": None for f in ("Socios", "Estabelecimentos", "Empresas") for n in range(10)}

    def rf(url, length, version):
        if not url.endswith("0.zip"):
            return
        root = state.owner[:8]
        if length == 7:
            yield [root, "Empresa Sintética A"] + [""] * 5
        elif length == 30:
            yield [root, state.owner[8:12], state.owner[-2:], "", "", "02", "", "", "", "", "19990101"] + [
                ""
            ] * 19
        else:
            for role in ["01", "02"] if state.homonym else ["01"]:
                yield [root, "2", NAME, "***456789**", role, "20100101"] + [""] * 5

    monkeypatch.setattr(tse, "dav", dav)
    monkeypatch.setattr(tse, "file_version", lambda url: ("mock", 1))
    monkeypatch.setattr(tse, "rf_file", rf)

    class Archive:
        def __init__(self, url):
            self.etag = store.digest([state.owner, state.donor, state.homonym])
            state.seen.append(url)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def files(url, member, version, fields):
        year = "2014" if "2014" in member else "2022"
        if member.startswith("consulta_cand"):
            yield dict(
                ANO_ELEICAO=year,
                SG_UF="PA",
                SQ_CANDIDATO="11",
                NM_CANDIDATO="Parlamentar Sintético 01",
                DS_CARGO="CARGO",
                SG_PARTIDO="TESTE",
                DT_NASCIMENTO="01/02/1970",
            )
        elif year == "2014":
            yield dict(
                zip(
                    tse.OLD,
                    [
                        "PA",
                        "11",
                        "Recursos de pessoas jurídicas",
                        state.owner,
                        "Empresa Sintética A",
                        "01/09/201400:00:00",
                        "120,55",
                        "R1",
                        "CARGO",
                    ],
                )
            )
        else:
            for origin, doc in (
                ("Recursos de pessoas físicas", state.donor),
                ("Recursos de pessoas jurídicas", DOC),
            ):
                yield dict(
                    zip(
                        tse.NEW,
                        [
                            "PA",
                            "11",
                            origin,
                            doc,
                            NAME,
                            "02/09/2022",
                            "99,00",
                            "R2",
                            "CARGO",
                            "33",
                            "02",
                            "05",
                            "1",
                            "FINAL",
                        ],
                    ),
                    AA_ELEICAO=year,
                )

    monkeypatch.setattr(tse, "TSEArchive", Archive)
    monkeypatch.setattr(tse, "tse_file", files)

    def legislative(url, **kwargs):
        if url.startswith(leg.CAMARA):
            return {"dados": [], "links": []}, url
        if url.endswith("/atual.json"):
            return {
                "ListaParlamentarEmExercicio": {
                    "Parlamentares": {
                        "Parlamentar": [
                            {
                                "IdentificacaoParlamentar": {"CodigoParlamentar": "123"},
                                "Mandato": {"PrimeiraLegislaturaDoMandato": {"NumeroLegislatura": "57"}},
                            }
                        ]
                    }
                }
            }, url
        return {"ListaParlamentarLegislatura": {"Parlamentares": {"Parlamentar": []}}}, url

    monkeypatch.setattr(leg, "get", legislative)
    return state


def read(db):
    return analysis(db, sync.status(db))


def test_carga_dupla_e_mudanca_de_titular(database, feed):
    db = store.init_db(manager=database)
    store.init_db(manager=db)
    assert sync.run(db)["pronto"]
    response = read(db)
    assert response["por_confianca"] == {"confirmado_na_fonte": 1, "indicio": 1}
    assert AVISO in response["aviso"]
    assert {i["doacao"]["valor_centavos"] for i in response["vinculos"]} == {12055, 9900}
    assert all(v["doacao"]["ano"] <= 2014 for v in response["vinculos"] if v["vinculo_tipo"] == "pj_direto")
    assert all(v["titularidade"]["data_aquisicao"] is None for v in response["vinculos"])
    public = json.dumps(graph(response), ensure_ascii=False) + engine._gerar_resumo_mpf(response)
    assert NAME not in public and feed.donor not in public and "456789**" not in public

    def times():
        return {
            t: db.execute(f"SELECT id,atualizado_em,hash_registro FROM {t} ORDER BY id")
            for t in store.COLUMNS
        }

    before = times()
    sync.run(db)
    assert times() == before
    assert not db.execute("SELECT * FROM historico_alteracoes")
    feed.owner = OTHER
    assert sync.run(db)["erro"] is None
    assert len(db.execute("SELECT id FROM titularidades")) == 2
    assert [r["cnpj"] for r in store.rows(db, "titularidades")] == [OTHER]
    assert db.execute("SELECT 1 FROM historico_alteracoes WHERE tabela='titularidades' AND campo='ativo'")
    assert len(read(db)["vinculos"]) == 2


def test_desembargo_e_alerta_sem_estimativa(database, feed):
    db = store.init_db(manager=database)
    feed.has_title = False
    assert sync.run(db)["pronto"] and read(db)["vinculos"] == [] and not feed.seen
    feed.has_title = True
    feed.ambiguous = True
    sync.run(db)
    assert not list(store.rows(db, "cruzamentos"))
    feed.ambiguous = False
    feed.embargo = None
    sync.run(db)
    assert not read(db)["vinculos"]
    feed.embargo = "ativo"
    sync.run(db)
    assert len(read(db)["vinculos"]) == 2
    feed.embargo = "desembargado"
    sync.run(db, "embargos")
    assert db.execute("SELECT ativo,situacao FROM embargos") == [dict(ativo=0, situacao="desembargado")]
    assert not read(db)["vinculos"]
    feed.alert = True
    sync.run(db, "deter")
    assert all(v["evento"]["id"].startswith("DETER:") for v in read(db)["vinculos"])
    assert len(read(db)["vinculos"]) == 2


def test_pf_so_com_mascara_e_nome_e_revisao(database, feed):
    db = store.init_db(manager=database)
    feed.homonym = True
    sync.run(db)
    assert read(db)["por_confianca"] == {"confirmado_na_fonte": 1, "revisao_humana": 1}
    feed.donor = "12345678001"
    sync.run(db, "tse_doacoes")
    assert read(db)["por_confianca"] == {"confirmado_na_fonte": 1}
    assert not tse.partner_key(NAME, "12345678901", qsa=True)
    assert tse.partner_key(NAME, "***456789**") != tse.partner_key("Pessoa Diferente", "***456789**")
    feed.missing = True
    sync.run(db, "embargos")
    assert db.execute("SELECT ativo FROM embargos") == [{"ativo": 0}]
    assert not read(db)["vinculos"]


def test_falha_isolada_lock_e_retomada(database, feed, monkeypatch):
    db = store.init_db(manager=database)
    job = sync.reserve(db, "tudo")
    with pytest.raises(sync.Busy):
        sync.reserve(db, "deter")
    original = sync.SOURCES["deter"]

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setitem(sync.SOURCES, "deter", (interrupted, geo.INPE))
    with pytest.raises(KeyboardInterrupt):
        sync.run(db, job=job)
    assert read(db)["status"] == "populando" and read(db)["POL_VINCULOS"] is None
    monkeypatch.setitem(sync.SOURCES, "deter", original)
    assert sync.run(db)["pronto"] and feed.sightings == 1
    feed.malformed = True
    feed.owner = OTHER
    feed.alert = True
    first = sync.run(db)
    assert first["fontes"]["embargos"]["status"] == "erro" and first["fontes"]["deter"]["status"] == "ok"
    assert next(store.rows(db, "embargos"))["cnpj"] == DOC
    assert read(db)["desatualizado"]
    monkeypatch.setattr(sync, "POLITICO_FALHAS", 2)
    sync.run(db, "embargos")
    assert sync.status(db)["fontes"]["embargos"]["alerta"] == 1


def test_administracao_e_api_sem_dados(monkeypatch, tmp_path, feed):
    app = FastAPI()
    monkeypatch.setenv("POLITICO_DB", str(tmp_path / "pol.db"))
    monkeypatch.delenv("GAIA_ADMIN_TOKEN", raising=False)
    engine.register_endpoints(app)
    base = "/api/politico/"
    with TestClient(app) as c:
        assert c.get(base + "sincronizacao/status").status_code == 503
        assert engine.dashboard()["POL_VINCULOS"] is None
        assert c.get(base + "analisar").json()["status"] == "vazio"
        assert c.get(base + "analisar?sandbox=true").json()["sintetico"]
        token = uuid4().hex
        monkeypatch.setenv("GAIA_ADMIN_TOKEN", token)
        headers = {"Authorization": "Bearer " + token}
        assert c.post(base + "sincronizar").status_code == 401
        assert c.get(base + "sincronizacao/status").status_code == 401
        assert c.post(base + "sincronizar?fonte=x", headers=headers).status_code == 422
        response = c.post(base + "sincronizar", headers=headers)
        assert response.status_code == 202 and response.json()["job_id"]
        assert c.get(base + "sincronizacao/status", headers=headers).json()["pronto"]
        assert len(engine.dashboard()["POL_VINCULOS"]) == 2
        assert c.get(base + "grafo").json()["arestas"]
        assert NAME not in c.get(base + "report").text
        sync.reserve(store.database(), "tudo")
        assert c.post(base + "sincronizar", headers=headers).status_code == 409


def test_index_publico_tem_hash_e_dominio(monkeypatch, tmp_path):
    index = tmp_path / "index.jsonl"
    monkeypatch.setenv("POLITICO_DOCUMENTOS", str(index))

    class Response:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_content(self, n):
            yield b"fixture"

    monkeypatch.setattr(geo.requests, "get", lambda *args, **kwargs: Response())
    data = dict(
        url=URL,
        tipo="proprietario_atual",
        revisado=True,
        consulta="2025-01-01",
        sha256=hashlib.sha256(b"fixture").hexdigest(),
    )
    index.write_text(json.dumps(data))
    assert next(geo.public_documents("proprietario_atual")) == data
    for change in (dict(url="https://example.com/falso"), dict(sha256="0" * 64)):
        index.write_text(json.dumps({**data, **change}))
        with pytest.raises(ValueError):
            list(geo.public_documents("proprietario_atual"))


def test_rollback_em_transacao_e_preservacao_de_registro(database):
    db = store.init_db(manager=database)
    batch = store.Batch("deter")
    first = store.record("alertas_deter", "DETER:1", "INPE", URL, data_evento="2025-01-01")
    with pytest.raises(ValueError, match="repetida"):
        with db.transaction() as conn:
            store.persist(
                conn,
                batch,
                [first] + [store.record("alertas_deter", str(i), "INPE", URL) for i in range(249)] + [first],
                store.now(),
            )
    assert db.execute("SELECT id FROM alertas_deter") == []
    with db.transaction() as conn:
        store.persist(conn, batch, [first], store.now())
    batch.snapshot("alertas_deter", since="2026-01-01")
    with db.transaction() as conn:
        store.persist(conn, batch, [], store.now())
    assert next(store.rows(db, "alertas_deter"))["id"] == "DETER:1"


def test_mandatos_e_votos_restritos_a_identidade_comprovada(database, feed, monkeypatch):
    db = store.init_db(manager=database)
    original = leg.get

    def legislature(url, **params):
        if url.endswith("/deputados"):
            data = [{"id": 1}, {"id": 2}]
        elif url.endswith(("/deputados/1", "/deputados/2")):
            data = {
                "id": int(url[-1]),
                "nomeCivil": "Parlamentar Sintético 01",
                "dataNascimento": "1970-02-01" if url.endswith("1") else "1971-02-01",
                "ultimoStatus": {"situacao": "Exercício", "siglaPartido": "ATUAL"},
            }
        elif url.endswith("/orgaos"):
            data = [
                {"idOrgao": 1, "nomeOrgao": "Comissão de Teste", "dataInicio": "2024-01-01", "codTitulo": 1}
            ]
        elif url.endswith("/votacoes"):
            data = (
                [{"id": "123", "data": params["dataFim"].isoformat()}]
                if params["dataFim"] == geo.date.today()
                else []
            )
        elif url.endswith("/votos"):
            data = [{"deputado_": {"id": n}, "tipoVoto": "Sim"} for n in (1, 2)]
        elif url.endswith("/votacoes/123"):
            data = {"proposicoesAfetadas": [{"id": 77, "ementa": "Teste"}]}
        elif url.endswith("/temas"):
            data = [{"codTema": 48}]
        else:
            return original(url, **params)
        return {"dados": data, "links": []}, url

    monkeypatch.setattr(leg, "get", legislature)
    assert sync.run(db)["erro"] is None
    for item in read(db)["vinculos"]:
        assert item["mandatos"][0]["partido"] == "ATUAL"
        assert item["comissoes"][0]["nome"] == "Comissão de Teste"
        (vote,) = item["votos"]
        assert vote["proposicao_id"] == "camara:77" and vote["posicao"] == "Sim"


def test_senado_so_voto_aberto_e_tema_oficial(monkeypatch):
    def api(url, **kwargs):
        if url.endswith("/votacao"):
            return [
                {"votacaoSecreta": "S"},
                {
                    "votacaoSecreta": "N",
                    "idProcesso": 12,
                    "codigoSessaoVotacao": 13,
                    "dataSessao": "2025-01-01",
                    "votos": [{"codigoParlamentar": 9, "descricaoVotoParlamentar": "Não"}],
                },
            ], url
        return {
            "identificacao": "Matéria teste",
            "classificacoes": [{"descricaoHierarquia": "Meio Ambiente"}],
        }, url

    monkeypatch.setattr(leg, "get", api)
    (item,) = leg.sen_votes({"SEN-9"}, "2025-01-01", "2025-01-02")
    assert item[2] == "12" and item[7] == {"SEN-9": "Não"}


def test_anonimizacao_da_consulta_legada():
    payload = {"registros": [{"NM_DOADOR": NAME, "doadores_originarios": [{"NM_DOADOR_ORIGINARIO": NAME}]}]}
    assert NAME not in str(engine.public_tse(payload, "receitas"))
    assets = engine.public_tse(
        {
            "registros": [
                {"DS_BEM_CANDIDATO": NAME + " · 2.003,7 hectares"},
                {"DS_BEM_CANDIDATO": "1 ha mais 2 ha"},
                {"DS_BEM_CANDIDATO": "Sem área"},
            ]
        },
        "bens",
    )
    assert NAME not in str(assets)
    assert assets["registros"] == [
        dict(DS_BEM_CANDIDATO=None, area_ha=2003.7, confianca="declarado_nao_verificado")
    ]


def test_pf_e_datas_sem_cnpj_nao_iniciam_fluxo_doacoes(database, feed):
    db = store.init_db(manager=database)
    feed.owner = "12345678901"
    sync.run(db)
    assert feed.donor not in db.execute("SELECT dados_json FROM embargos")[0]["dados_json"]
    assert not feed.seen and read(db)["vinculos"] == []


def test_sem_busca_direta_pos_2014_sem_socios(database, feed, monkeypatch):
    db = store.init_db(manager=database)
    original = tse.rf_file
    monkeypatch.setattr(tse, "rf_file", lambda url, n, v: () if n == 11 else original(url, n, v))
    assert sync.run(db)["pronto"]
    assert feed.seen and all("2014" in u for u in feed.seen)


def test_agendador_opcional(monkeypatch, tmp_path):
    monkeypatch.setenv("POLITICO_AGENDADOR", "1")
    monkeypatch.setenv("POLITICO_DB", str(tmp_path / "scheduler.db"))
    app = FastAPI()
    engine.register_endpoints(app)
    with TestClient(app):
        assert app.state.politico_scheduler.running
        assert {job.id for job in app.state.politico_scheduler.get_jobs()} == set(sync.POLITICO_CRON)
    assert not app.state.politico_scheduler.running
