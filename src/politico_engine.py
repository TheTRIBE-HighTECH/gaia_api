"""Motor político. A API só publica vínculos materializados e identificados."""

import argparse
import hmac
import json
import os
import re
import sqlite3
import unicodedata
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from typing import Dict, Optional

from fastapi import BackgroundTasks, Depends, Header, HTTPException
from fastapi import Query as FQ
from fastapi.responses import PlainTextResponse

from config.settings import logger
from src import politico_sync as sync
from src import receita_nacional, tse_import
from src.politico_cadeia import _gerar_resumo_mpf, analysis, graph
from src.politico_db import POLITICO_DB, database, init_db, political_manager
from src.politico_eleitoral import ReceitaError
from src.politico_sync import SCHEDULER_SETUP_POLITICO
from src.vinculos_documentais import (
    AcervoIndisponivel,
    consultar_rede,
    evidencias_politicas,
)

__all__ = ["POLITICO_DB", "init_db", "SCHEDULER_SETUP_POLITICO", "register_endpoints", "dashboard"]
LEGISLATURA_ATUAL = 57


class CamaraAPIConnector:
    """
    Câmara dos Deputados — API aberta, sem autenticação.
    Documentação: dadosabertos.camara.leg.br/swagger/api.html
    """

    BASE = "https://dadosabertos.camara.leg.br/api/v2"
    HEADERS = {"Accept": "application/json", "User-Agent": "GAIA-IBAMA/2.0"}

    def _get(self, path: str, params: Dict = None, timeout: int = 15) -> Optional[Dict]:
        url = f"{self.BASE}{path}"
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        try:
            req = urllib.request.Request(url, headers=self.HEADERS)
            resp = urllib.request.urlopen(req, timeout=timeout)
            return json.loads(resp.read())
        except Exception as e:
            logger.debug(f"CamaraAPI [{path}]: {e}")
            return None

    def detalhe_deputado(self, dep_id: str) -> Optional[Dict]:
        data = self._get(f"/deputados/{dep_id}")
        return data["dados"] if data and "dados" in data else None


class SenadoAPIConnector:
    BASE = "https://legis.senado.leg.br/dadosabertos"
    HEADERS = {"Accept": "application/json", "User-Agent": "GAIA-IBAMA/2.0"}

    def _get(self, path: str, timeout: int = 15) -> Optional[Dict]:
        url = f"{self.BASE}{path}"
        try:
            req = urllib.request.Request(url, headers=self.HEADERS)
            resp = urllib.request.urlopen(req, timeout=timeout)
            return json.loads(resp.read())
        except Exception as e:
            logger.debug(f"SenadoAPI [{path}]: {e}")
            return None


def public_tse(result, kind):
    # As descrições livres de bens podem incluir nomes, documentos e endereços de terceiros.
    safe = []
    for r in result["registros"]:
        if kind == "receitas":
            safe.append(
                {
                    **r,
                    "NM_DOADOR": None,
                    "doadores_originarios": [
                        {**d, "NM_DOADOR_ORIGINARIO": None} for d in r["doadores_originarios"]
                    ],
                }
            )
        else:
            matches = re.findall(
                r"(?<![\d.,])((?:\d{1,3}(?:\.\d{3})+|\d+)(?:,\d+)?)\s*(?:ha|hectares?)\b",
                r["DS_BEM_CANDIDATO"] or "",
                re.I,
            )
            if len(matches) == 1:
                safe.append(
                    {
                        **r,
                        "DS_BEM_CANDIDATO": None,
                        "area_ha": float(matches[0].replace(".", "").replace(",", ".")),
                        "confianca": "declarado_nao_verificado",
                    }
                )
    return {**result, "registros": safe}


def admin(authorization: str | None = Header(None)):
    expected = os.getenv("GAIA_ADMIN_TOKEN", "").strip()
    if not expected:
        raise HTTPException(503, "Autenticação administrativa não configurada.")
    if not hmac.compare_digest((authorization or "").encode(), ("Bearer " + expected).encode()):
        raise HTTPException(401, "Token administrativo ausente ou inválido.")


def demo():
    return {
        "status": "ok",
        "sandbox": True,
        "sintetico": True,
        "aviso": "DEMONSTRAÇÃO · dados sintéticos",
        "rede_id": None,
        "score": None,
        "nivel": None,
        "componentes": {},
        "parlamentares": {},
        "parlamentares_vinculados": [{"nome": "Parlamentar Sintético 01", "sintetico": True}],
        "doacoes_identificadas": [],
        "imoveis_sobrepostos": [],
        "votos_contrarios": [],
        "hash_evidencia": None,
        "vinculos": [],
        "nos": [
            {"tipo": "parlamentar", "label": "Parlamentar Sintético 01", "sintetico": True},
            {"tipo": "empresa", "label": "Empresa Sintética A", "sintetico": True},
        ],
        "arestas": [],
    }


def read(rede_id=None):
    db = database()
    return analysis(db, sync.status(db), rede_id)


def dashboard():
    data = read()
    ready = data.get("status") == "ok" and bool(data["vinculos"])
    return {
        "POL_VINCULOS": data["vinculos"] if ready else None,
        "POL_TOP": data["parlamentares_vinculados"] if ready else None,
        "POL_RESUMO": {
            k: data[k] for k in ("aviso", "atualizado_em", "por_confianca", "desatualizado", "sintetico")
        }
        if ready
        else None,
        "POL_STATUS": {k: data[k] for k in ("status", "progresso", "erro", "desatualizado") if k in data},
    }


def register_endpoints(app):
    camara = CamaraAPIConnector()
    senado = SenadoAPIConnector()

    def resolver_identidade(identificador: str):
        prefixo, codigo = identificador.split("-", 1)
        if prefixo == "DEP":
            pessoa = camara.detalhe_deputado(codigo) or {}
            if str(pessoa.get("id")) == codigo:
                nome = (pessoa.get("ultimoStatus") or {}).get("nome") or pessoa.get("nomeCivil")
                return {"nome": nome, "referencia": f"{camara.BASE}/deputados/{codigo}"} if nome else None
        else:
            dados = senado._get(f"/senador/{codigo}") or {}
            pessoa = (
                dados.get("DetalheParlamentar", {}).get("Parlamentar", {}).get("IdentificacaoParlamentar", {})
            )
            nome = pessoa.get("NomeParlamentar")
            if str(pessoa.get("CodigoParlamentar")) == codigo and nome:
                return {"nome": nome, "referencia": f"{senado.BASE}/senador/{codigo}"}
        return None

    @app.get("/api/politico/documentos")
    def rede_observada(rede_id: str):
        try:
            registros = consultar_rede(rede_id)
        except AcervoIndisponivel as exc:
            raise HTTPException(503, str(exc)) from exc
        evidencias = evidencias_politicas(registros)
        pesos = {"doacao": 40, "imovel": 30, "voto": 20, "comissao": 10}
        identidades = dict.fromkeys(row.parlamentar_id for row in evidencias)
        for identificador in identidades:
            identidades[identificador] = resolver_identidade(identificador)
        return {
            "sandbox": False,
            "rede_id": rede_id,
            "score": None,
            "origem": "acervo_externo_nao_validado",
            "parlamentares": identidades,
            "aviso": "Triagem documental. A pontuação requer cobertura e calibração dos quatro componentes.",
            "componentes": {
                tipo: {
                    "peso_pct": peso,
                    "evidencias": [
                        row.model_dump(
                            mode="json",
                            exclude_none=True,
                            exclude={"titular_ref", "titular_exibicao", "descricao"},
                        )
                        for row in evidencias
                        if row.tipo == tipo
                    ],
                }
                for tipo, peso in pesos.items()
            },
        }

    @app.get("/api/politico/tse")
    def consultar_tse(
        ano: int = FQ(..., ge=2022, le=9999),
        uf: str = FQ(..., pattern=r"^[A-Z]{2}$"),
        candidato: str = FQ(..., pattern=r"^[0-9]{1,20}$"),
        tipo: str = FQ("bens", pattern=r"^(bens|receitas)$"),
        limite: int = FQ(25, ge=1, le=100),
        offset: int = FQ(0, ge=0),
    ):
        if uf not in tse_import.UFS:
            raise HTTPException(422, "UF inválida.")
        try:
            result = tse_import.consultar(ano, uf, candidato, tipo, limite, offset)
        except sqlite3.Error as exc:
            raise HTTPException(503, "Base eleitoral do TSE indisponível.") from exc
        if result is None:
            raise HTTPException(404, "Eleição e UF ainda não importadas.")
        return public_tse(result, tipo)

    @app.get("/api/politico/parlamentares")
    def buscar_parlamentares(
        nome: str = FQ(..., min_length=2, max_length=100),
        casa: str = FQ("camara", pattern="^(camara|senado)$"),
        legislatura: int = FQ(LEGISLATURA_ATUAL, ge=1),
    ):
        if casa == "camara":
            base = f"{camara.BASE}/deputados"
            data = camara._get("/deputados", {"nome": nome, "idLegislatura": legislatura, "itens": 100})
            rows = data.get("dados") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise HTTPException(503, "Dados Abertos da Câmara indisponíveis.")
            pessoas = [
                {
                    "id": f"DEP-{row['id']}",
                    "nome": row["nome"],
                    "uf": row["siglaUf"],
                    "partido": row["siglaPartido"],
                    "referencia": f"{base}/{row['id']}",
                }
                for row in rows
            ]
            fonte = "Câmara dos Deputados · Dados Abertos"
        else:
            base = f"{senado.BASE}/senador"
            if legislatura == LEGISLATURA_ATUAL:
                endpoint = "/senador/lista/atual"
                raiz = "ListaParlamentarEmExercicio"
            else:
                endpoint = f"/senador/lista/legislatura/{legislatura}"
                raiz = "ListaParlamentarLegislatura"
            data = senado._get(endpoint)
            try:
                rows = data[raiz]["Parlamentares"]["Parlamentar"]
                if not isinstance(rows, list):
                    raise TypeError
            except (KeyError, TypeError) as exc:
                raise HTTPException(503, "Dados Abertos do Senado indisponíveis.") from exc

            def normalizar(texto):
                return "".join(
                    c for c in unicodedata.normalize("NFKD", texto).casefold() if not unicodedata.combining(c)
                )

            termo = normalizar(nome.strip())
            pessoas = []
            for item in rows:
                pessoa = item["IdentificacaoParlamentar"]
                if termo not in normalizar(pessoa["NomeParlamentar"]):
                    continue
                mandatos = item.get("Mandatos", {}).get("Mandato", [])
                estados = {m["UfParlamentar"] for m in mandatos if m.get("UfParlamentar")}
                codigo = pessoa["CodigoParlamentar"]
                pessoas.append(
                    {
                        "id": f"SEN-{codigo}",
                        "nome": pessoa["NomeParlamentar"],
                        "uf": pessoa.get("UfParlamentar") or "/".join(sorted(estados)),
                        "partido": pessoa.get("SiglaPartidoParlamentar"),
                        "referencia": f"{base}/{codigo}",
                    }
                )
            fonte = "Senado Federal · Dados Abertos"
        return {"sandbox": False, "fonte": fonte, "parlamentares": pessoas}

    @app.post("/api/politico/sincronizar", status_code=202, dependencies=[Depends(admin)])
    def start(
        background: BackgroundTasks,
        fonte: str = FQ("tudo", pattern="^(embargos|deter|cnpj|tse_doacoes|camara|senado|votacoes|tudo)$"),
    ):
        db = database()
        try:
            job = sync.reserve(db, fonte)
        except sync.Busy as exc:
            raise HTTPException(409, str(exc)) from exc
        background.add_task(sync.run, db, fonte, job)
        return {"job_id": job, "status": "agendado", "fonte": fonte}

    @app.get("/api/politico/sincronizacao/status", dependencies=[Depends(admin)])
    def state():
        return sync.status(database())

    @app.get("/api/politico/analisar")
    def analisar(
        rede_id: str | None = None,
        estado: str | None = None,
        area_ha: float | None = None,
        lat: float | None = None,
        lon: float | None = None,
        sandbox: bool = False,
    ):
        return demo() if sandbox else read(rede_id)

    @app.get("/api/politico/grafo")
    def grafo(sandbox: bool = False, rede_id: str | None = None):
        return demo() if sandbox else graph(read(rede_id))

    @app.get("/api/politico/report", response_class=PlainTextResponse)
    @app.get("/api/politico/bancada", response_class=PlainTextResponse)
    def report(sandbox: bool = False, rede_id: str | None = None):
        if sandbox:
            return demo()["aviso"]
        data = read(rede_id)
        return _gerar_resumo_mpf(data) if data["status"] == "ok" else data["status"]

    @app.post("/api/politico/construir")
    def construir(sandbox: bool = True):
        if not sandbox:
            raise HTTPException(409, "Use /api/politico/sincronizar com autorização administrativa.")
        return {**demo(), "parlamentares": 1, "tempo_s": 0}

    if os.getenv("POLITICO_AGENDADOR") == "1":
        original = app.router.lifespan_context

        @asynccontextmanager
        async def with_scheduler(application):
            async with original(application) as state:
                service = sync.scheduler(database())
                application.state.politico_scheduler = service
                try:
                    yield state
                finally:
                    service.shutdown(wait=False)

        app.router.lifespan_context = with_scheduler


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--popular-banco", action="store_true")
    group.add_argument(
        "--receita-nacional",
        action="store_true",
        help="Carrega Empresas, Estabelecimentos e Sócios do Brasil",
    )
    group.add_argument(
        "--planejar-receita", action="store_true", help="Consulta o catálogo e os tamanhos dos ZIPs"
    )
    group.add_argument(
        "--status-receita", action="store_true", help="Exibe o progresso e a competência nacional publicada"
    )
    parser.add_argument("--competencia", help="Competência da Receita no formato AAAA-MM")
    group.add_argument("--scheduler", action="store_true")
    group.add_argument("--analisar", action="store_true")
    group.add_argument("--bancada", action="store_true")
    parser.add_argument("--rede")
    args = parser.parse_args()
    if args.competencia and not (args.receita_nacional or args.planejar_receita):
        parser.error("--competencia requer --receita-nacional ou --planejar-receita")
    if args.planejar_receita:
        try:
            print(json.dumps(receita_nacional.plan(args.competencia), ensure_ascii=False))
        except ReceitaError as exc:
            parser.error(str(exc))
        except OSError:
            parser.error("Não foi possível consultar o catálogo ou acessar o cache da Receita")
    elif args.status_receita:
        print(json.dumps(receita_nacional.summary(political_manager(), include_job=True), ensure_ascii=False))
    elif args.receita_nacional:
        try:
            state = sync.run(database(), "cnpj", nationwide=True, month=args.competencia)
        except sync.Busy as exc:
            parser.error(str(exc))
        result = state["fontes"]["cnpj"]
        print(
            json.dumps(
                {"cnpj": result, "receita_nacional": state["receita_nacional"], "erro": state["erro"]},
                ensure_ascii=False,
            )
        )
        if result["status"] != "ok":
            raise SystemExit(1)
    elif args.scheduler:
        print(SCHEDULER_SETUP_POLITICO)
    elif args.popular_banco:
        state = sync.run(database())
        print(json.dumps(state, ensure_ascii=False))
        if state["erro"] or not state["pronto"]:
            raise SystemExit(1)
    else:
        print(json.dumps(read(args.rede), ensure_ascii=False))
