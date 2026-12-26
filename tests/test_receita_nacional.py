"""Simula o catálogo e os trinta ZIPs da Receita sem substituir o leitor CSV ou o banco."""

import csv
import hashlib
import io
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
import requests

from src import politico_db as store
from src import politico_eleitoral as rf
from src import politico_sync as sync
from src import receita_nacional as national
from tests import test_database_integration

database = test_database_integration.database
PERSON = "Nome Sintético Reservado"
MASK = "***456789**"
BRANCH = "00000001000255"


def archive(rows):
    lines = io.StringIO()
    csv.writer(lines, delimiter=";", quoting=csv.QUOTE_ALL).writerows(rows)
    raw = io.BytesIO()
    with ZipFile(raw, "w", ZIP_DEFLATED) as z:
        z.writestr("dados.csv", lines.getvalue().encode("latin1"))
    return raw.getvalue()


def dataset(month):
    files = {}
    for i in range(10):
        root = f"{i + 1:08d}"
        for kind in rf.RF_PARTS:
            if kind == "Empresas":
                rows = [[root, f'Empresa Sintética; "{month}"', "2062", "", "", "", ""]]
            elif kind == "Estabelecimentos":
                rows = [[root, "0001", "99", "1", "", "02", "", "", "", "", "20030101"] + [""] * 19]
                if i == 0:
                    rows.append([root, "0002", "55", "2", "", "08", "", "", "", "", "20150417"] + [""] * 19)
            else:
                rows = [
                    [root, "2", PERSON, MASK, "22", "20140422", "", "00000000000", "representante", "00", "4"]
                ]
                if i == 0:
                    rows.append(
                        [
                            root,
                            "1",
                            "Empresa Sintética",
                            "00000002000199",
                            "22",
                            "20010501",
                            "",
                            "",
                            "",
                            "",
                            "",
                        ]
                    )
            files[rf.RECEITA + month + f"/{kind}{i}.zip"] = archive(rows)
    return files


class Response:
    def __init__(self, data, tag, start, end):
        self.headers = {"ETag": tag, "Content-Range": f"bytes {start}-{end}/{len(data)}"}
        self.data = data[start : end + 1]
        self.status_code = 206

    def raise_for_status(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, size):
        yield self.data


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("POLITICO_CACHE", str(tmp_path / "cache"))
    monkeypatch.delenv("POLITICO_RECEITA_NACIONAL", raising=False)
    monkeypatch.delenv("POLITICO_CNPJ_SOMENTE_TITULARES", raising=False)
    state = SimpleNamespace(files=dataset("2026-01"), calls=[], fail=None, changed=None)

    def tag(data):
        return '"' + hashlib.sha256(data).hexdigest() + '"'

    def dav(url):
        if url == rf.RECEITA:
            return {key.split("/")[-2]: None for key in state.files}
        return {
            key.split("/")[-1]: (tag(data), len(data))
            for key, data in state.files.items()
            if key.startswith(url)
        }

    def download(url, headers, **kwargs):
        data = state.files[url]
        start, end = map(int, headers["Range"][6:].split("-"))
        state.calls.append((url, start))
        if url == state.fail:
            raise requests.ConnectionError()
        assert headers["If-Match"] == tag(data)
        return Response(data, "changed" if state.changed == url else tag(data), start, end)

    monkeypatch.setattr(rf, "dav", dav)
    monkeypatch.setattr(rf.requests, "get", download)
    monkeypatch.setattr(rf.time, "sleep", lambda seconds: None)
    return state


def test_nacional_sem_embargos_com_filial_e_qsa_privado(database, server, monkeypatch):
    db = store.init_db(manager=database)
    result = sync.run(db, "cnpj", nationwide=True)
    assert result["erro"] is None
    published = result["receita_nacional"]["ativa"]
    assert published["por_grupo"] == {"Empresas": 10, "Estabelecimentos": 11, "Socios": 11}
    assert len(server.calls) == 30 and published["arquivos_concluidos"] == 30
    assert not db.execute("SELECT id FROM proprietarios_pj")
    assert not db.execute("SELECT id FROM titularidades")
    assert db.execute("SELECT COUNT(*) AS n FROM receita_empresas_atuais")[0]["n"] == 10
    assert db.execute("SELECT COUNT(*) AS n FROM receita_estabelecimentos_atuais")[0]["n"] == 11
    partners = db.execute("SELECT * FROM receita_socios_atuais")
    assert len(partners) == 11 and PERSON not in str(partners) and MASK not in str(partners)
    assert "representante" not in str(partners)
    assert all(r["fonte_url"].startswith(rf.RECEITA) and r["hash_registro"] for r in partners)
    assert any(r["chave_socio"] == rf.partner_key(PERSON, "12345678901") for r in partners)
    assert any(r["cnpj_socio"] == "00000002000199" for r in partners)
    again = sync.run(db, "cnpj")
    assert len(server.calls) == 30 and again["receita_nacional"]["ativa"] == published
    assert again["fontes"]["cnpj"]["lidos"] == 0

    # Uma nova filial de interesse é resolvida localmente, sem requisição à Receita.
    monkeypatch.setattr(rf, "companies", lambda db: {BRANCH})
    monkeypatch.setattr(rf, "dav", lambda url: pytest.fail("Consulta deveria ser local"))
    batch = store.Batch("cnpj")
    selected = list(national.load(db, batch, None, lambda conn: None, refresh=False))
    company = selected[0][1]
    assert company["cnpj"] == BRANCH and company["situacao"] == "08"
    assert company["data_abertura"] == "2015-04-17"
    assert company["razao_social"] == 'Empresa Sintética; "2026-01"'
    assert company["razao_social_url"].endswith("/Empresas0.zip")
    assert [table for table, _ in selected] == ["proprietarios_pj", "socios_pj", "socios_pj"]


def test_nova_competencia_interrompida_preserva_anterior_e_retoma(database, server, monkeypatch):
    db = store.init_db(manager=database)
    monkeypatch.setattr(rf, "companies", lambda db: {BRANCH})
    first = sync.run(db, "cnpj", nationwide=True)["receita_nacional"]["ativa"]
    assert first["competencia"] == "2026-01"
    initial = next(store.rows(db, "proprietarios_pj"))
    server.files.update(dataset("2026-02"))
    server.fail = rf.RECEITA + "2026-02/Estabelecimentos5.zip"
    failed = sync.run(db, "cnpj")
    assert failed["fontes"]["cnpj"]["status"] == "erro"
    assert failed["receita_nacional"]["ativa"] == first
    assert failed["receita_nacional"]["em_carga"]["arquivos_concluidos"] == 15
    assert next(store.rows(db, "proprietarios_pj")) == initial
    assert db.execute("SELECT DISTINCT competencia FROM receita_empresas_atuais") == [
        {"competencia": "2026-01"}
    ]
    server.calls.clear()
    server.fail = None
    state = sync.run(db, "cnpj")
    assert state["receita_nacional"]["ativa"]["competencia"] == "2026-02"
    assert state["receita_nacional"]["em_carga"] is None
    assert len(server.calls) == 15 and server.calls[0][0].endswith("Estabelecimentos5.zip")
    assert next(store.rows(db, "proprietarios_pj"))["competencia"] == "2026-02"
    assert db.execute("SELECT COUNT(*) AS n FROM receita_empresas")[0]["n"] == 20
    assert db.execute("SELECT COUNT(*) AS n FROM receita_empresas_atuais")[0]["n"] == 10
    assert db.execute("SELECT 1 FROM historico_alteracoes WHERE campo='razao_social'")
    previous = sync.run(db, "cnpj", month="2026-01")
    assert previous["erro"] and previous["receita_nacional"]["ativa"]["competencia"] == "2026-02"


def test_falha_publicacao_rollback_conjunto(database, server, monkeypatch):
    db = store.init_db(manager=database)
    monkeypatch.setattr(rf, "companies", lambda db: {BRANCH})
    original = national.publish

    def fail(conn, version):
        original(conn, version)
        raise ValueError("Simula interrupção da publicação")

    with monkeypatch.context() as m:
        m.setattr(national, "publish", fail)
        state = sync.run(db, "cnpj", nationwide=True)
    assert state["erro"] and state["receita_nacional"]["ativa"] is None
    assert not db.execute("SELECT 1 FROM receita_estabelecimentos_atuais")
    assert not db.execute("SELECT 1 FROM proprietarios_pj")
    state = sync.run(db, "cnpj", nationwide=True)
    assert state["receita_nacional"]["ativa"]["linhas"] == 32 and len(server.calls) == 30


def test_formato_incompativel_aborta_particao(database, server):
    db = store.init_db(manager=database)
    # O erro ocorre depois do primeiro lote já enviado ao banco.
    valid = [[f"{i:08d}"] + [""] * 6 for i in range(100, 10100)]
    server.files[rf.RECEITA + "2026-01/Empresas1.zip"] = archive([*valid, ["formato inesperado"]])
    result = sync.run(db, "cnpj", nationwide=True)
    assert result["erro"] and result["receita_nacional"]["ativa"] is None
    assert result["receita_nacional"]["em_carga"]["arquivos_concluidos"] == 1
    assert db.execute("SELECT COUNT(*) AS n FROM receita_empresas")[0]["n"] == 1
    assert not db.execute("SELECT * FROM receita_empresas_atuais")


def test_catalogo_incompleto_etag_e_retomada_http(server, monkeypatch):
    server.files[rf.RECEITA + "2026-02/Empresas0.zip"] = b"parcial"
    assert national.plan()["competencia"] == "2026-01"
    with pytest.raises(rf.ReceitaError):
        rf.rf_manifest("2026-02")
    month, manifest = rf.rf_manifest()
    url = rf.RECEITA + month + "/Empresas0.zip"
    tag, size = manifest[url]
    server.changed = url
    with pytest.raises(rf.ReceitaError, match="mudou"):
        rf.rf_download(url, (tag, size))
    partial = rf.cache() / (store.digest([url, tag, size]) + ".part")
    partial.write_bytes(server.files[url][:11])
    server.changed = None
    monkeypatch.setattr(rf, "RANGE_SIZE", 37)
    server.calls.clear()
    path = rf.rf_download(url, (tag, size))
    assert server.calls[0][1] == 11 and len(server.calls) > 1 and path.read_bytes() == server.files[url]
    path.write_bytes(b"x" * size)
    with pytest.raises(rf.ReceitaError, match="CRC"):
        list(rf.rf_records(path, 7))
    assert not path.exists()


def test_naturezas_pf_e_empresario_individual_sem_nome(database, server, monkeypatch):
    db = store.init_db(manager=database)
    monkeypatch.setenv("POLITICO_RECEITA_NACIONAL", "1")
    for i, (nature, name) in enumerate(
        [("2135", PERSON), ("4120", PERSON), ("2062", "Empresa 000.000.000-00")]
    ):
        server.files[rf.RECEITA + f"2026-01/Empresas{i}.zip"] = archive(
            [[f"{i + 1:08d}", name, nature, "", "", "", ""]]
        )
    monkeypatch.setattr(rf, "companies", lambda db: {BRANCH})
    state = sync.run(db, "cnpj")
    assert state["fontes"]["cnpj"]["inseridos"] == 32
    assert db.execute("SELECT COUNT(*) AS n FROM receita_empresas_atuais WHERE razao_social IS NULL") == [
        {"n": 3}
    ]
    assert not db.execute("SELECT 1 FROM proprietarios_pj")
    assert not db.execute("SELECT 1 FROM socios_pj")


def test_sem_espaco_e_catalogo_mudou_nao_publicam(database, server, monkeypatch):
    db = store.init_db(manager=database)
    with monkeypatch.context() as m:
        m.setattr(national.shutil, "disk_usage", lambda path: SimpleNamespace(free=1))
        state = sync.run(db, "cnpj", nationwide=True)
        assert "Espaço insuficiente" in state["fontes"]["cnpj"]["erro"]
        assert not server.calls
    fetch = rf.rf_download

    def changed(url, *args, **kwargs):
        path = fetch(url, *args, **kwargs)
        if url.endswith("Socios9.zip"):
            server.files[url] = archive(
                [["00000010", "2", PERSON, MASK, "22", "20140422", "", "", "", "", ""]]
            )
        return path

    monkeypatch.setattr(rf, "rf_download", changed)
    state = sync.run(db, "cnpj", nationwide=True)
    assert "Manifesto alterado" in state["fontes"]["cnpj"]["erro"]
    assert state["receita_nacional"]["ativa"] is None
    assert not db.execute("SELECT 1 FROM receita_socios_atuais")


def test_socios_mesma_mascara_permitem_revisao_sem_id_por_linha(database, server, monkeypatch):
    db = store.init_db(manager=database)
    monkeypatch.setattr(rf, "companies", lambda db: {BRANCH})

    def load(month, reverse):
        pf = ["00000001", "2", PERSON, MASK, "22", "20140422", "", "", "", "", ""]
        pj = ["00000001", "1", "Empresa Sintética", "00000002000199", "22", "20010501", "", "", "", "", ""]
        server.files.update(dataset(month))
        server.files[rf.RECEITA + month + "/Socios0.zip"] = archive([pf, pf, pj] if reverse else [pj, pf, pf])
        result = sync.run(db, "cnpj", nationwide=True)
        assert result["fontes"]["cnpj"]["status"] == "ok"
        return {r["id"] for r in store.rows(db, "socios_pj")}

    first = load("2026-01", False)
    assert len(first) == 3 and load("2026-02", True) == first


def test_status_em_outra_conexao_sem_disputar_escrita(tmp_path, server, monkeypatch):
    path = str(tmp_path / "nacional.db")
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    reader = store.political_manager(path)
    assert national.summary(reader, include_job=True)["cnpj"]["status"] == "pendente"
    db = store.init_db(path)
    original = national.ingest_file
    seen = []

    def check(conn, *args):
        lines = original(conn, *args)
        current = national.summary(reader, include_job=True)
        assert current["cnpj"]["status"] == "executando"
        assert current["ativa"] is None
        seen.append(current["em_carga"]["arquivos_concluidos"])
        return lines

    monkeypatch.setattr(national, "ingest_file", check)
    assert sync.run(db, "cnpj", nationwide=True)["erro"] is None
    assert seen == list(range(30))
    assert national.summary(reader, include_job=True)["ativa"]["arquivos_concluidos"] == 30


def test_catalogo_webdav_e_particao_inesperada(monkeypatch):
    def propfind(method, url, headers, timeout):
        assert method == "PROPFIND" and headers["Depth"] == "1"
        names = ["2026-01"] if url == rf.RECEITA else [*rf.RF_FILES, "Empresas10.zip"]
        entries = "".join(
            f"""<d:response>
            <d:href>{url}{name}</d:href>
            <d:propstat><d:prop>
                <d:getetag>"valor"</d:getetag>
                <d:getcontentlength>12345</d:getcontentlength>
            </d:prop></d:propstat></d:response>"""
            for name in names
        )
        doc = f'<d:multistatus xmlns:d="DAV:">{entries}</d:multistatus>'
        return SimpleNamespace(status_code=207, content=doc.encode())

    monkeypatch.setattr(rf.requests, "request", propfind)
    assert rf.dav(rf.RECEITA + "2026-01/")["Empresas0.zip"] == ('"valor"', 12345)
    with pytest.raises(rf.ReceitaError, match="desconhecidas"):
        rf.rf_manifest()
