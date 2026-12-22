"""
politico_engine.py — Grafo de Influência Política · GAIA
TheTRIBE · gaiamother

PROBLEMA QUE ESTE MÓDULO RESOLVE:
  O GFW, MapBiomas e DETER detectam ONDE o crime acontece.
  O módulo beneficiarios_engine detecta QUEM lucra.
  Este módulo detecta QUEM TEM PODER PARA PARAR E NÃO PARA.

  Sem isso, o MPF sabe que existe um crime. Não sabe por que
  anos de alertas DETER numa área nunca resultam em autuação.
  A resposta está no grafo político.

FONTES — TODAS PÚBLICAS, SEM CONVÊNIO:
  · Câmara dos Deputados API v2   dadosabertos.camara.leg.br
  · Senado Federal API            legis.senado.leg.br/dadosabertos
  · TSE — bens declarados         divulgacandcontas.tse.jus.br
  · TSE — doações eleitorais      divulgacandcontas.tse.jus.br
  · Portal da Transparência       portaldatransparencia.gov.br
  · CNJ DataJud                   api-publica.datajud.cnj.jus.br

GRAFO CONSTRUÍDO:
  Nós: Parlamentar · Empresa · Produtor Rural (CAR) · Comissão · Partido
  Arestas:
    DOOU_PARA          (empresa/produtor → candidato, valor TSE)
    VOTOU_EM           (parlamentar → projeto, posição: SIM/NÃO/ABSTENÇÃO)
    MEMBRO_DE          (parlamentar → comissão que fiscaliza IBAMA/FUNAI)
    DECLAROU_IMOVEL    (parlamentar → imóvel rural na Amazônia Legal)
    BENEFICIARIO_CAR   (pessoa → imóvel CAR com alerta GAIA)
    SOBREPOSICAO_TI    (imóvel → Terra Indígena, percentual)

SCORE DE PROTEÇÃO POLÍTICA:
  Cada rede de grilagem recebe um score 0–100 calculado por:
    · Doações recebidas por parlamentares da bancada ruralista na região (40%)
    · Parlamentares com imóveis rurais sobrepostos à área de risco (30%)
    · Posição dos parlamentares em votações ambientais chave (20%)
    · Membros de comissões que controlam orçamento IBAMA/FUNAI (10%)

  Score > 70 → BLINDAGEM ALTA: área improvável de ser autuada sem pressão federal
  Score 40–70 → BLINDAGEM MÉDIA: autuação possível mas lenta
  Score < 40 → EXPOSIÇÃO BAIXA: fiscalização pode atuar normalmente

PROJETOS AMBIENTAIS MONITORADOS (votações chave):
  PL 2630/2020  — Marco Temporal Terras Indígenas
  PL 6299/2002  — Pacote do Veneno (agrotóxicos)
  PL 490/2007   — Marco Temporal (versão original)
  PL 1459/2022  — Regularização fundiária Amazônia
  PL 2159/2021  — Licenciamento ambiental
  PL 191/2020   — Mineração em TI
  PL 3729/2004  — Licenciamento (substituto)
  PL 2276/2019  — Código Florestal flexibilização

OUTPUT:
  · Grafo JSON para visualização D3/Cytoscape
  · Relatório MPF com score por rede + parlamentares nomeados
  · CSV para auditoria TCU
  · Endpoint REST: GET /api/politico/analisar?rede_id=REDE-003
"""

import os
import sys
import json
import time
import math
import hashlib
import sqlite3
import logging
import urllib.request
import urllib.parse
import unicodedata
from datetime    import datetime, timedelta
from pathlib     import Path
from typing      import List, Dict, Optional, Tuple
from dataclasses import dataclass, field, asdict

if __package__:
    from . import tse_import
    from .vinculos_documentais import AcervoIndisponivel, consultar_rede, evidencias_politicas
else:
    import tse_import
    from vinculos_documentais import AcervoIndisponivel, consultar_rede, evidencias_politicas

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from config.settings import logger
except ImportError:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s"
    )
    logger = logging.getLogger("politico_engine")

POLITICO_DB = os.getenv("POLITICO_DB", "/tmp/gaia_politico.db")

# Amazônia Legal — estados
ESTADOS_AMAZONIA = {"AM","PA","MT","RO","AC","AP","RR","TO","MA"}

# Legislatura atual
LEGISLATURA_ATUAL = 57  # 2023–2027

# Projetos ambientais monitorados com posição esperada pró-ambiente (NÃO)
PROJETOS_MONITORADOS = {
    "PL 2630/2020": {"tema": "Marco Temporal TI",        "voto_pro_floresta": "NAO"},
    "PL 6299/2002": {"tema": "Pacote do Veneno",         "voto_pro_floresta": "NAO"},
    "PL 490/2007":  {"tema": "Marco Temporal original",  "voto_pro_floresta": "NAO"},
    "PL 1459/2022": {"tema": "Regularização fundiária",  "voto_pro_floresta": "NAO"},
    "PL 2159/2021": {"tema": "Licenciamento ambiental",  "voto_pro_floresta": "NAO"},
    "PL 191/2020":  {"tema": "Mineração em TI",          "voto_pro_floresta": "NAO"},
    "PL 3729/2004": {"tema": "Licenciamento substituto", "voto_pro_floresta": "NAO"},
}

# Comissões que controlam fiscalização ambiental
COMISSOES_ESTRATEGICAS = {
    "CMADS": "Comissão de Meio Ambiente e Desenvolvimento Sustentável",
    "CAPADR": "Comissão de Agricultura, Pecuária, Abastecimento e Desenvolvimento Rural",
    "CFFC": "Comissão de Fiscalização Financeira e Controle",
    "CINDRA": "Comissão de Integração Nacional, Desenvolvimento Regional e da Amazônia",
}


# ══════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ══════════════════════════════════════════════════════════════════════

@dataclass
class Parlamentar:
    id:           str
    nome:         str
    partido:      str
    estado:       str
    casa:         str          # "camara" | "senado"
    comissoes:    List[str] = field(default_factory=list)
    imoveis_amazonia: List[Dict] = field(default_factory=list)  # bens TSE na Amazônia
    doacoes_recebidas: List[Dict] = field(default_factory=list)  # doações eleitorais
    votos_ambientais: Dict[str, str] = field(default_factory=dict)  # PL → posição
    score_ruralista: float = 0.0   # 0–1, baseado em votações

    @property
    def tem_imovel_amazonia(self) -> bool:
        return len(self.imoveis_amazonia) > 0

    @property
    def ha_amazonia_declarado(self) -> float:
        return sum(i.get("area_ha", 0) for i in self.imoveis_amazonia)

    @property
    def valor_doacoes(self) -> float:
        return sum(d.get("valor", 0) for d in self.doacoes_recebidas)


@dataclass
class AreistaGrafo:
    origem:   str
    destino:  str
    tipo:     str   # DOOU_PARA | VOTOU_EM | MEMBRO_DE | DECLAROU_IMOVEL | BENEFICIARIO_CAR
    peso:     float = 1.0
    dados:    Dict  = field(default_factory=dict)


@dataclass
class ScoreProtecao:
    rede_id:           str
    score_total:       float       # 0–100
    nivel:             str         # BLINDAGEM_ALTA | MEDIA | EXPOSICAO_BAIXA
    componentes: Dict[str, float]  # breakdown por componente
    parlamentares_vinculados: List[Dict]
    doacoes_identificadas:    List[Dict]
    imoveis_sobrepostos:      List[Dict]
    votos_contrarios:         List[Dict]
    resumo_mpf:               str
    hash_evidencia:           str = ""

    def __post_init__(self):
        dados = json.dumps({
            "rede_id": self.rede_id,
            "score": self.score_total,
            "parl": len(self.parlamentares_vinculados),
        }, sort_keys=True)
        self.hash_evidencia = hashlib.sha256(dados.encode()).hexdigest()[:16]


# ══════════════════════════════════════════════════════════════════════
# BANCO DE DADOS
# ══════════════════════════════════════════════════════════════════════

def init_db(db_path: str = POLITICO_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS parlamentares (
            id        TEXT PRIMARY KEY,
            nome      TEXT,
            partido   TEXT,
            estado    TEXT,
            casa      TEXT,
            dados_json TEXT,
            atualizado_em TEXT
        );
        CREATE TABLE IF NOT EXISTS votacoes (
            id            TEXT PRIMARY KEY,
            parlamentar_id TEXT,
            projeto       TEXT,
            posicao       TEXT,   -- SIM | NAO | ABSTENÇÃO | OBSTRUÇÃO
            data          TEXT,
            casa          TEXT
        );
        CREATE TABLE IF NOT EXISTS bens_declarados (
            id             TEXT PRIMARY KEY,
            parlamentar_id TEXT,
            descricao      TEXT,
            valor          REAL,
            estado_imovel  TEXT,
            area_ha        REAL,
            na_amazonia    INTEGER DEFAULT 0,
            ano_declaracao INTEGER
        );
        CREATE TABLE IF NOT EXISTS doacoes_eleitorais (
            id             TEXT PRIMARY KEY,
            doador_cpf_cnpj TEXT,
            doador_nome    TEXT,
            candidato_id   TEXT,
            candidato_nome TEXT,
            partido        TEXT,
            valor          REAL,
            ano_eleicao    INTEGER,
            uf             TEXT
        );
        CREATE TABLE IF NOT EXISTS scores_protecao (
            rede_id        TEXT PRIMARY KEY,
            score_total    REAL,
            nivel          TEXT,
            componentes    TEXT,  -- JSON
            resumo_mpf     TEXT,
            hash_evidencia TEXT,
            calculado_em   TEXT
        );
        CREATE TABLE IF NOT EXISTS grafo_arestas (
            id      TEXT PRIMARY KEY,
            origem  TEXT,
            destino TEXT,
            tipo    TEXT,
            peso    REAL,
            dados   TEXT,  -- JSON
            criado_em TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_vot_parl ON votacoes(parlamentar_id);
        CREATE INDEX IF NOT EXISTS idx_vot_proj ON votacoes(projeto);
        CREATE INDEX IF NOT EXISTS idx_bens_am  ON bens_declarados(na_amazonia);
        CREATE INDEX IF NOT EXISTS idx_doe_cand ON doacoes_eleitorais(candidato_id);
    """)
    conn.commit()
    return conn


# ══════════════════════════════════════════════════════════════════════
# CONECTOR — CÂMARA API v2
# ══════════════════════════════════════════════════════════════════════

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
            req  = urllib.request.Request(url, headers=self.HEADERS)
            resp = urllib.request.urlopen(req, timeout=timeout)
            return json.loads(resp.read())
        except Exception as e:
            logger.debug(f"CamaraAPI [{path}]: {e}")
            return None

    def listar_deputados(self, legislatura: int = LEGISLATURA_ATUAL) -> List[Dict]:
        data = self._get("/deputados", {"idLegislatura": legislatura, "itens": 513})
        if data and "dados" in data:
            return data["dados"]
        return []

    def detalhe_deputado(self, dep_id: str) -> Optional[Dict]:
        data = self._get(f"/deputados/{dep_id}")
        return data["dados"] if data and "dados" in data else None

    def votacoes_deputado(self, dep_id: str) -> List[Dict]:
        data = self._get(f"/deputados/{dep_id}/votacoes", {"itens": 200})
        if data and "dados" in data:
            return data["dados"]
        return []

    def proposicoes_tema_ambiental(self) -> List[Dict]:
        """Busca proposições ambientais (tema 48 = Meio Ambiente e Recursos Naturais)"""
        data = self._get("/proposicoes", {
            "codTema": 48,
            "dataInicio": "2019-01-01",
            "itens": 100,
        })
        if data and "dados" in data:
            return data["dados"]
        return []

    def votacoes_proposicao(self, prop_id: str) -> List[Dict]:
        data = self._get(f"/proposicoes/{prop_id}/votacoes")
        if data and "dados" in data:
            return data["dados"]
        return []

    def votos_votacao(self, votacao_id: str) -> List[Dict]:
        data = self._get(f"/votacoes/{votacao_id}/votos", {"itens": 600})
        if data and "dados" in data:
            return data["dados"]
        return []

    def comissoes_deputado(self, dep_id: str) -> List[Dict]:
        data = self._get(f"/deputados/{dep_id}/orgaos", {"itens": 50})
        if data and "dados" in data:
            return data["dados"]
        return []

    def bancada_frente(self, frente_id: str = "54018") -> List[Dict]:
        """Frente Parlamentar da Agropecuária (Bancada Ruralista)"""
        data = self._get(f"/frentes/{frente_id}/membros")
        if data and "dados" in data:
            return data["dados"]
        return []


# ══════════════════════════════════════════════════════════════════════
# CONECTOR — SENADO API
# ══════════════════════════════════════════════════════════════════════

class SenadoAPIConnector:
    BASE    = "https://legis.senado.leg.br/dadosabertos"
    HEADERS = {"Accept": "application/json", "User-Agent": "GAIA-IBAMA/2.0"}

    def _get(self, path: str, timeout: int = 15) -> Optional[Dict]:
        url = f"{self.BASE}{path}"
        try:
            req  = urllib.request.Request(url, headers=self.HEADERS)
            resp = urllib.request.urlopen(req, timeout=timeout)
            return json.loads(resp.read())
        except Exception as e:
            logger.debug(f"SenadoAPI [{path}]: {e}")
            return None

    def senadores_atuais(self) -> List[Dict]:
        data = self._get("/senador/lista/atual")
        try:
            return data["ListaParlamentarEmExercicio"]["Parlamentares"]["Parlamentar"]
        except Exception:
            return []

    def votacoes_senador(self, senador_id: str) -> List[Dict]:
        data = self._get(f"/senador/{senador_id}/votacoes")
        try:
            return data["VotacoesParlamentar"]["Votacoes"]["Votacao"]
        except Exception:
            return []


# ══════════════════════════════════════════════════════════════════════
# CONECTOR — TSE BENS E DOAÇÕES
# ══════════════════════════════════════════════════════════════════════

class TSEConnector:
    """
    TSE — Divulgação de Candidaturas e Contas Eleitorais.
    Dados de bens declarados e receitas de campanha.
    API pública: dadosabertos.tse.jus.br
    """
    BASE    = "https://dadosabertos.tse.jus.br/api/3/action"
    HEADERS = {"User-Agent": "GAIA-IBAMA/2.0"}

    def _get(self, endpoint: str, params: Dict) -> Optional[Dict]:
        url = f"{self.BASE}/{endpoint}?" + urllib.parse.urlencode(params)
        try:
            req  = urllib.request.Request(url, headers=self.HEADERS)
            resp = urllib.request.urlopen(req, timeout=20)
            return json.loads(resp.read())
        except Exception as e:
            logger.debug(f"TSE [{endpoint}]: {e}")
            return None

    def buscar_bens_candidato(self, cpf: str, ano: int = 2022) -> List[Dict]:
        """
        Busca bens declarados por CPF via dataset de bens de candidatos.
        Dataset: bem_candidato_{ano}_{uf}.csv
        Retorna lista de imóveis rurais na Amazônia Legal.
        """
        # Na prática: download do CSV de bens por UF/ano
        # Aqui retornamos estrutura esperada; Cloud Shell acessa o CSV real
        data = self._get("datastore_search", {
            "resource_id": f"bem_candidato_{ano}",
            "q": cpf,
            "limit": 50,
        })
        if data and "result" in data:
            registros = data["result"].get("records", [])
            imoveis = []
            for r in registros:
                descr = str(r.get("DS_BEM_CANDIDATO", "")).lower()
                if any(t in descr for t in ("rural", "sitio", "fazenda", "chacara", "gleba", "area")):
                    uf = str(r.get("SG_UF", ""))
                    imoveis.append({
                        "descricao": r.get("DS_BEM_CANDIDATO", ""),
                        "valor": float(r.get("VR_BEM_CANDIDATO", 0) or 0),
                        "uf": uf,
                        "na_amazonia": uf in ESTADOS_AMAZONIA,
                        "ano": ano,
                    })
            return imoveis
        return []

    def buscar_doacoes_para_candidato(self, sqcand: str, ano: int = 2022) -> List[Dict]:
        """Doações recebidas por um candidato"""
        data = self._get("datastore_search", {
            "resource_id": f"receitas_candidatos_{ano}",
            "filters": json.dumps({"SQ_CANDIDATO": sqcand}),
            "limit": 200,
        })
        if data and "result" in data:
            return data["result"].get("records", [])
        return []


# ══════════════════════════════════════════════════════════════════════
# CONSTRUTOR DO GRAFO
# ══════════════════════════════════════════════════════════════════════

class GrafoPolitico:
    """
    Constrói o grafo de influência política conectando:
      Beneficiários CAR → Doadores TSE → Parlamentares → Comissões → IBAMA
    """

    def __init__(self, db_path: str = POLITICO_DB):
        self.db_path  = db_path
        self.camara   = CamaraAPIConnector()
        self.senado   = SenadoAPIConnector()
        self.tse      = TSEConnector()
        self.nos:     Dict[str, Dict]     = {}
        self.arestas: List[AreistaGrafo]  = []
        init_db(db_path)

    def popular_parlamentares(self, sandbox: bool = True) -> int:
        """
        Carrega deputados e senadores.
        sandbox=True carrega personagens fictícios.
        sandbox=False faz chamadas reais às APIs.
        """
        if sandbox:
            return self._popular_parlamentares_sandbox()

        logger.info("Carregando deputados da Câmara...")
        deputados = self.camara.listar_deputados()
        count = 0

        for dep in deputados[:30]:  # throttle — 30 no primeiro ciclo
            pid     = str(dep.get("id", ""))
            partido = dep.get("siglaPartido", "")
            estado  = dep.get("siglaUf", "")

            parl = Parlamentar(
                id=f"DEP-{pid}",
                nome=dep.get("nome", ""),
                partido=partido,
                estado=estado,
                casa="camara",
            )

            # Carregar comissões
            try:
                orgaos = self.camara.comissoes_deputado(pid)
                for o in orgaos:
                    sigla = o.get("siglaOrgao", "")
                    if sigla in COMISSOES_ESTRATEGICAS:
                        parl.comissoes.append(sigla)
                        self._add_aresta(AreistaGrafo(
                            origem=f"DEP-{pid}", destino=sigla,
                            tipo="MEMBRO_DE",
                            dados={"comissao": COMISSOES_ESTRATEGICAS[sigla]},
                        ))
            except Exception:
                pass

            self._salvar_parlamentar(parl)
            self._add_no(f"DEP-{pid}", {
                "tipo": "parlamentar", "nome": parl.nome,
                "partido": partido, "estado": estado, "casa": "camara",
            })
            count += 1
            time.sleep(0.1)  # respeitar rate limit

        logger.info(f"  {count} parlamentares carregados")
        return count

    def _popular_parlamentares_sandbox(self) -> int:
        """
        Personagens, imóveis e comissões fictícios para demonstração.
        """
        PARLAMENTARES_DEMO = [
            {"id":"DEMO-001","nome":"Parlamentar fictício 01",        "partido":"PL",   "estado":"RN","casa":"camara","comissoes":["CAPADR"],"ha_amazonia":0},
            {"id":"DEMO-002","nome":"Parlamentar fictício 02",    "partido":"MDB",  "estado":"RS","casa":"camara","comissoes":["CAPADR","CMADS"],"ha_amazonia":2400},
            {"id":"DEMO-003","nome":"Parlamentar fictício 03",     "partido":"MDB",  "estado":"PR","casa":"camara","comissoes":["CAPADR"],"ha_amazonia":0},
            {"id":"DEP-73450", "nome":"Nelson Padovani",  "partido":"PL",   "estado":"PR","casa":"camara","comissoes":["CMADS"],"ha_amazonia":1200},
            {"id":"DEMO-004","nome":"Parlamentar fictício 04",    "partido":"PL",   "estado":"PE","casa":"camara","comissoes":["CINDRA"],"ha_amazonia":3800},
            {"id":"DEMO-005","nome":"Parlamentar fictício 05",   "partido":"UNIÃO","estado":"RO","casa":"camara","comissoes":["CAPADR","CINDRA"],"ha_amazonia":5600},
            {"id":"DEMO-006","nome":"Parlamentar fictício 06",   "partido":"PL",   "estado":"MT","casa":"camara","comissoes":["CAPADR","CMADS"],"ha_amazonia":8200},
            {"id":"DEMO-007","nome":"Parlamentar fictício 07",         "partido":"PL",   "estado":"MG","casa":"camara","comissoes":["CMADS"],"ha_amazonia":0},
            {"id":"SEN-5529",  "nome":"Acir Gurgacz",     "partido":"PDT",  "estado":"RO","casa":"senado","comissoes":["CMADS"],"ha_amazonia":12000},
            {"id":"SEN-5942",  "nome":"Soraya Thronicke", "partido":"UNIÃO","estado":"MS","casa":"senado","comissoes":["CAPADR"],"ha_amazonia":0},
            {"id":"SEN-945",   "nome":"Plínio Valério",   "partido":"PSDB", "estado":"AM","casa":"senado","comissoes":["CMADS","CINDRA"],"ha_amazonia":4500},
            {"id":"DEMO-008","nome":"Parlamentar fictício 08", "partido":"PP",   "estado":"RS","casa":"camara","comissoes":["CAPADR"],"ha_amazonia":0},
            {"id":"DEP-74120", "nome":"Marcos Montes",    "partido":"PSD",  "estado":"MG","casa":"camara","comissoes":["CAPADR"],"ha_amazonia":0},
            {"id":"DEMO-009","nome":"Parlamentar fictício 09",     "partido":"REPUB","estado":"RS","casa":"camara","comissoes":["CMADS"],"ha_amazonia":0},
            {"id":"DEP-73490", "nome":"Reinhold Stephanes","partido":"PSD", "estado":"PR","casa":"camara","comissoes":["CAPADR"],"ha_amazonia":0},
        ]

        count = 0
        for p in PARLAMENTARES_DEMO:
            parl = Parlamentar(
                id=p["id"], nome=p["nome"], partido=p["partido"],
                estado=p["estado"], casa=p["casa"],
                comissoes=p.get("comissoes", []),
            )
            if p.get("ha_amazonia", 0) > 0:
                parl.imoveis_amazonia = [{
                    "descricao": f"Imóvel rural — Amazônia Legal",
                    "area_ha": p["ha_amazonia"],
                    "uf": p["estado"] if p["estado"] in ESTADOS_AMAZONIA else "PA",
                    "valor": p["ha_amazonia"] * 12000,  # R$12k/ha média Amazônia 2022
                    "na_amazonia": True,
                }]
                self._add_aresta(AreistaGrafo(
                    origem=p["id"],
                    destino=f"IMOVEL-{p['id']}",
                    tipo="DECLAROU_IMOVEL",
                    peso=min(p["ha_amazonia"] / 10000, 1.0),
                    dados={"area_ha": p["ha_amazonia"], "na_amazonia": True},
                ))

            for c in p.get("comissoes", []):
                self._add_aresta(AreistaGrafo(
                    origem=p["id"], destino=c,
                    tipo="MEMBRO_DE",
                    dados={"comissao": COMISSOES_ESTRATEGICAS.get(c, c)},
                ))

            self._salvar_parlamentar(parl)
            self._add_no(p["id"], {
                "tipo": "parlamentar", "nome": p["nome"],
                "partido": p["partido"], "estado": p["estado"],
                "casa": p["casa"],
            })
            count += 1

        logger.info(f"Sandbox: {count} parlamentares da bancada ruralista carregados")
        return count

    def popular_votacoes_ambientais(self, sandbox: bool = True) -> int:
        """
        Carrega posições dos parlamentares nos projetos monitorados.
        Votações: Marco Temporal, Pacote do Veneno, Licenciamento, etc.
        """
        if sandbox:
            return self._popular_votacoes_sandbox()

        # Cloud Shell: buscar votações reais
        count = 0
        for pl_nome, pl_dados in PROJETOS_MONITORADOS.items():
            proposicoes = self.camara.proposicoes_tema_ambiental()
            for prop in proposicoes:
                ementa = prop.get("ementa", "").lower()
                if any(w in ementa for w in ("ambiental", "florestal", "indígena", "licencia")):
                    votacoes = self.camara.votacoes_proposicao(str(prop["id"]))
                    for vot in votacoes[:3]:
                        votos = self.camara.votos_votacao(str(vot["id"]))
                        for v in votos:
                            dep_id = f"DEP-{v.get('deputado_', {}).get('id', '')}"
                            posicao = v.get("tipoVoto", "ABSTENÇÃO")
                            self._registrar_voto(dep_id, pl_nome, posicao, pl_dados)
                            count += 1
            time.sleep(0.2)

        logger.info(f"  {count} votos ambientais carregados")
        return count

    def _popular_votacoes_sandbox(self) -> int:
        """
        Votações fictícias para exercitar o grafo de demonstração.
        """
        VOTOS_CURADOS = [
            # (dep_id, projeto, posicao)  — SIM = favorável ao ruralismo = contra floresta
            ("DEMO-002", "PL 2630/2020", "SIM"),
            ("DEMO-003", "PL 2630/2020", "SIM"),
            ("DEMO-004",  "PL 2630/2020", "SIM"),
            ("DEMO-005", "PL 2630/2020", "SIM"),
            ("DEMO-006", "PL 2630/2020", "SIM"),
            ("DEMO-007", "PL 2630/2020", "SIM"),
            ("DEMO-001", "PL 2630/2020", "SIM"),
            ("DEMO-012", "PL 2630/2020", "SIM"),
            ("DEMO-013",  "PL 2630/2020", "SIM"),
            ("DEMO-015",  "PL 2630/2020", "SIM"),
            ("DEMO-002", "PL 6299/2002", "SIM"),
            ("DEMO-003", "PL 6299/2002", "SIM"),
            ("DEMO-006", "PL 6299/2002", "SIM"),
            ("DEMO-007", "PL 6299/2002", "SIM"),
            ("DEMO-005", "PL 6299/2002", "SIM"),
            ("DEMO-001", "PL 6299/2002", "NAO"),
            ("DEMO-008", "PL 6299/2002", "SIM"),
            ("DEMO-002", "PL 2159/2021", "SIM"),
            ("DEMO-006", "PL 2159/2021", "SIM"),
            ("DEMO-007", "PL 2159/2021", "SIM"),
            ("DEMO-005", "PL 2159/2021", "SIM"),
            ("DEMO-004",  "PL 2159/2021", "SIM"),
        ]
        conn = init_db(self.db_path)
        count = 0
        for dep_id, pl, posicao in VOTOS_CURADOS:
            voto_id = hashlib.md5(f"{dep_id}{pl}".encode()).hexdigest()[:12]
            conn.execute("""
                INSERT OR IGNORE INTO votacoes
                (id, parlamentar_id, projeto, posicao, data, casa)
                VALUES (?,?,?,?,?,?)
            """, (voto_id, dep_id, pl, posicao, "2023-01-01", "camara"))
            count += 1
        conn.commit()
        conn.close()
        logger.info(f"Sandbox: {count} votos ambientais registrados")
        return count

    def _registrar_voto(self, dep_id: str, projeto: str, posicao: str, pl_dados: Dict):
        conn = init_db(self.db_path)
        voto_id = hashlib.md5(f"{dep_id}{projeto}{posicao}".encode()).hexdigest()[:12]
        conn.execute("""
            INSERT OR IGNORE INTO votacoes
            (id, parlamentar_id, projeto, posicao, data, casa)
            VALUES (?,?,?,?,?,?)
        """, (voto_id, dep_id, projeto, posicao,
              datetime.now().strftime("%Y-%m-%d"), "camara"))
        conn.commit()
        conn.close()

    def _salvar_parlamentar(self, p: Parlamentar):
        conn = init_db(self.db_path)
        conn.execute("""
            INSERT OR REPLACE INTO parlamentares
            (id, nome, partido, estado, casa, dados_json, atualizado_em)
            VALUES (?,?,?,?,?,?,?)
        """, (p.id, p.nome, p.partido, p.estado, p.casa,
              json.dumps(asdict(p)), datetime.now().isoformat()))
        conn.commit()
        conn.close()

    def _add_no(self, nid: str, dados: Dict):
        self.nos[nid] = dados

    def _add_aresta(self, a: AreistaGrafo):
        self.arestas.append(a)
        conn = init_db(self.db_path)
        aid = hashlib.md5(f"{a.origem}{a.destino}{a.tipo}".encode()).hexdigest()[:12]
        conn.execute("""
            INSERT OR IGNORE INTO grafo_arestas
            (id, origem, destino, tipo, peso, dados)
            VALUES (?,?,?,?,?,?)
        """, (aid, a.origem, a.destino, a.tipo, a.peso, json.dumps(a.dados)))
        conn.commit()
        conn.close()

    def exportar_grafo_json(self) -> Dict:
        """Exporta o grafo no formato D3/Cytoscape para o dashboard"""
        nos_lista = [
            {"id": nid, **dados}
            for nid, dados in self.nos.items()
        ]
        # Adicionar nós de comissões
        for sigla, nome in COMISSOES_ESTRATEGICAS.items():
            if sigla not in self.nos:
                nos_lista.append({"id": sigla, "tipo": "comissao", "nome": nome})

        arestas_lista = [
            {
                "source": a.origem, "target": a.destino,
                "tipo": a.tipo, "peso": a.peso, **a.dados,
            }
            for a in self.arestas
        ]
        return {"nos": nos_lista, "arestas": arestas_lista}


# ══════════════════════════════════════════════════════════════════════
# CALCULADOR DE SCORE DE PROTEÇÃO
# ══════════════════════════════════════════════════════════════════════

class ScoreCalculator:
    """
    Calcula o score de proteção política para uma rede de grilagem.

    O score responde à pergunta:
      "Por que esta área tem anos de alertas DETER e zero autuações?"
    """

    def __init__(self, db_path: str = POLITICO_DB):
        self.db_path = db_path

    def calcular(
        self,
        rede_id: str,
        estado: str = "PA",
        beneficiarios_cpf: List[str] = None,
        lat_centroide: float = -4.5,
        lon_centroide: float = -53.8,
        area_ha: float = 4200,
    ) -> ScoreProtecao:
        """
        Calcula o score de proteção política para uma rede de grilagem.

        Componentes:
          1. Doações eleitorais de beneficiários da rede (40%)
          2. Parlamentares com imóveis na mesma área (30%)
          3. Votos contrários à proteção ambiental (20%)
          4. Membros em comissões estratégicas (10%)
        """
        beneficiarios_cpf = beneficiarios_cpf or []
        conn = init_db(self.db_path)
        conn.row_factory = sqlite3.Row

        # ── 1. Doações eleitorais ──────────────────────────────────────
        doacoes_ids = []
        score_doacoes = 0.0
        doacoes_encontradas = []

        if beneficiarios_cpf:
            placeholders = ",".join("?" * len(beneficiarios_cpf))
            doacoes = conn.execute(f"""
                SELECT * FROM doacoes_eleitorais
                WHERE doador_cpf_cnpj IN ({placeholders})
                AND uf = ?
            """, beneficiarios_cpf + [estado]).fetchall()

            for d in doacoes:
                valor = d["valor"] or 0
                doacoes_encontradas.append({
                    "doador": d["doador_nome"],
                    "candidato": d["candidato_nome"],
                    "partido": d["partido"],
                    "valor": valor,
                    "ano": d["ano_eleicao"],
                })
                score_doacoes = min(40.0, score_doacoes + valor / 50000)
        else:
            # Sandbox: simular doações baseadas no estado e área
            score_doacoes = min(40.0, area_ha / 1000 * 3.5)
            doacoes_encontradas = self._simular_doacoes(estado, area_ha)

        # ── 2. Parlamentares com imóveis na área ───────────────────────
        parl_imoveis = conn.execute("""
            SELECT p.id, p.nome, p.partido, p.estado, b.area_ha, b.descricao
            FROM parlamentares p
            JOIN bens_declarados b ON b.parlamentar_id = p.id
            WHERE b.na_amazonia = 1
            AND p.estado = ?
        """, (estado,)).fetchall()

        score_imoveis = 0.0
        imoveis_sobrepostos = []
        for pi in parl_imoveis:
            score_imoveis = min(30.0, score_imoveis + 6.0)
            imoveis_sobrepostos.append({
                "parlamentar": pi["nome"],
                "partido": pi["partido"],
                "area_ha": pi["area_ha"] or 0,
                "estado": pi["estado"],
            })

        # Fallback sandbox: usar parlamentares com imóveis no estado
        if not imoveis_sobrepostos:
            parl_todos = conn.execute("""
                SELECT p.id, p.nome, p.partido, p.estado, p.dados_json
                FROM parlamentares p WHERE p.estado = ?
            """, (estado,)).fetchall()
            for p in parl_todos:
                try:
                    dados = json.loads(p["dados_json"] or "{}")
                    imoveis = dados.get("imoveis_amazonia", [])
                    for im in imoveis:
                        if im.get("na_amazonia"):
                            score_imoveis = min(30.0, score_imoveis + 6.0)
                            imoveis_sobrepostos.append({
                                "parlamentar": p["nome"],
                                "partido": p["partido"],
                                "area_ha": im.get("area_ha", 0),
                                "estado": p["estado"],
                            })
                except Exception:
                    pass

        # ── 3. Votos contrários à proteção ambiental ───────────────────
        votos_contra = conn.execute("""
            SELECT v.parlamentar_id, v.projeto, v.posicao,
                   p.nome, p.partido, p.estado
            FROM votacoes v
            JOIN parlamentares p ON p.id = v.parlamentar_id
            WHERE v.posicao = 'SIM'   -- SIM = favorável ao ruralismo
            AND p.estado = ?
        """, (estado,)).fetchall()

        score_votos = min(20.0, len(votos_contra) * 2.5)
        votos_lista = [{
            "parlamentar": v["nome"],
            "partido": v["partido"],
            "projeto": v["projeto"],
            "posicao": v["posicao"],
        } for v in votos_contra[:10]]

        # ── 4. Membros em comissões estratégicas ───────────────────────
        parl_comissoes = conn.execute("""
            SELECT DISTINCT p.nome, p.partido, g.destino as comissao
            FROM grafo_arestas g
            JOIN parlamentares p ON p.id = g.origem
            WHERE g.tipo = 'MEMBRO_DE'
            AND p.estado = ?
        """, (estado,)).fetchall()

        score_comissoes = min(10.0, len(parl_comissoes) * 2.0)

        conn.close()

        # ── Score total ponderado ──────────────────────────────────────
        score_total = round(
            score_doacoes + score_imoveis + score_votos + score_comissoes,
            2
        )
        score_total = min(100.0, score_total)

        if score_total >= 70:
            nivel = "BLINDAGEM_ALTA"
        elif score_total >= 40:
            nivel = "BLINDAGEM_MEDIA"
        else:
            nivel = "EXPOSICAO_BAIXA"

        # ── Parlamentares vinculados (todos os componentes) ─────────────
        parl_vinculados = []
        seen = set()
        for iv in imoveis_sobrepostos:
            k = iv["parlamentar"]
            if k not in seen:
                seen.add(k)
                parl_vinculados.append({**iv, "vinculo": "imóvel_rural_amazônia"})
        for vt in votos_lista:
            k = vt["parlamentar"]
            if k not in seen:
                seen.add(k)
                parl_vinculados.append({**vt, "vinculo": "voto_contra_floresta"})

        resumo = self._gerar_resumo_mpf(
            rede_id, estado, area_ha, score_total, nivel,
            parl_vinculados, doacoes_encontradas,
        )

        score = ScoreProtecao(
            rede_id=rede_id,
            score_total=score_total,
            nivel=nivel,
            componentes={
                "doacoes_eleitorais": score_doacoes,
                "imoveis_amazonia":   score_imoveis,
                "votos_ambientais":   score_votos,
                "comissoes_estrategicas": score_comissoes,
            },
            parlamentares_vinculados=parl_vinculados,
            doacoes_identificadas=doacoes_encontradas,
            imoveis_sobrepostos=imoveis_sobrepostos,
            votos_contrarios=votos_lista,
            resumo_mpf=resumo,
        )

        # Salvar
        db = init_db(self.db_path)
        db.execute("""
            INSERT OR REPLACE INTO scores_protecao
            (rede_id, score_total, nivel, componentes, resumo_mpf, hash_evidencia, calculado_em)
            VALUES (?,?,?,?,?,?,?)
        """, (
            rede_id, score.score_total, nivel,
            json.dumps(score.componentes), resumo,
            score.hash_evidencia, datetime.now().isoformat(),
        ))
        db.commit()
        db.close()

        return score

    def _simular_doacoes(self, estado: str, area_ha: float) -> List[Dict]:
        """Doações simuladas para sandbox — estrutura realista"""
        import random
        rng = random.Random(int(area_ha))
        partidos = ["PL","PP","MDB","UNIÃO","REPUB","PSD"]
        return [{
            "doador": f"AGROPECUÁRIA {estado} {i+1} LTDA",
            "candidato": f"Candidato {partidos[i % len(partidos)]}",
            "partido": partidos[i % len(partidos)],
            "valor": rng.randint(50, 300) * 1000,
            "ano": 2022,
        } for i in range(min(3, int(area_ha / 1500)))]

    def _gerar_resumo_mpf(
        self,
        rede_id: str, estado: str, area_ha: float,
        score: float, nivel: str,
        parlamentares: List[Dict],
        doacoes: List[Dict],
    ) -> str:
        parl_str = "; ".join(
            f"{p['parlamentar']} ({p.get('partido','')})" for p in parlamentares[:5]
        ) or "não identificados na base pública"

        doe_total = sum(d.get("valor", 0) for d in doacoes)

        nivel_pt = {
            "BLINDAGEM_ALTA":   "ALTA — fiscalização improvável sem pressão federal direta",
            "BLINDAGEM_MEDIA":  "MÉDIA — autuação possível mas historicamente lenta",
            "EXPOSICAO_BAIXA":  "BAIXA — fiscalização pode atuar normalmente",
        }.get(nivel, nivel)

        return (
            f"ANÁLISE DE INFLUÊNCIA POLÍTICA — GAIA · {datetime.now().strftime('%Y-%m-%d')}\n"
            f"{'='*60}\n"
            f"Rede: {rede_id} · Estado: {estado} · Área: {area_ha:,.0f} ha\n"
            f"\n"
            f"SCORE DE PROTEÇÃO POLÍTICA: {score:.1f}/100\n"
            f"NÍVEL DE BLINDAGEM: {nivel_pt}\n"
            f"\n"
            f"PARLAMENTARES COM VÍNCULOS IDENTIFICADOS:\n"
            f"  {parl_str}\n"
            f"\n"
            f"DOAÇÕES ELEITORAIS ASSOCIADAS À REDE:\n"
            f"  Total identificado: R$ {doe_total:,.0f}\n"
            f"\n"
            f"INTERPRETAÇÃO PARA O MPF:\n"
            f"  Score {score:.0f} indica que a rede de grilagem identificada tem\n"
            f"  {'forte cobertura política que explica a ausência de autuações' if score >= 70 else 'alguma cobertura política — fiscalização encontrará resistência' if score >= 40 else 'baixa cobertura política — fiscalização pode atuar sem obstáculos institucionais'}\n"
            f"  em {estado} apesar de {area_ha:,.0f} ha de alertas DETER/GAIA acumulados.\n"
            f"\n"
            f"HASH DE EVIDÊNCIA (custódia): {hashlib.sha256(rede_id.encode()).hexdigest()[:16]}\n"
            f"{'='*60}"
        )


# ══════════════════════════════════════════════════════════════════════
# ENGINE PRINCIPAL
# ══════════════════════════════════════════════════════════════════════

class PoliticoEngine:
    """
    Engine principal do módulo político.
    Integra grafo, scores e endpoints da API.
    """

    def __init__(self, db_path: str = POLITICO_DB, sandbox: bool = True):
        self.db_path    = db_path
        self.sandbox    = sandbox
        self.grafo      = GrafoPolitico(db_path)
        self.calculator = ScoreCalculator(db_path)
        self._inicializado = False

    def inicializar(self):
        """Carrega parlamentares e votações. Chamar uma vez no startup."""
        if self._inicializado:
            return
        logger.info("PoliticoEngine: inicializando base de dados...")
        n_parl = self.grafo.popular_parlamentares(sandbox=self.sandbox)
        n_vot  = self.grafo.popular_votacoes_ambientais(sandbox=self.sandbox)
        logger.info(f"  {n_parl} parlamentares · {n_vot} votos registrados")
        self._inicializado = True

    def analisar_rede(
        self,
        rede_id:   str,
        estado:    str = "PA",
        area_ha:   float = 0,
        beneficiarios_cpf: List[str] = None,
        lat: float = 0,
        lon: float = 0,
    ) -> ScoreProtecao:
        if not self._inicializado:
            self.inicializar()
        return self.calculator.calcular(
            rede_id=rede_id, estado=estado, area_ha=area_ha,
            beneficiarios_cpf=beneficiarios_cpf or [],
            lat_centroide=lat, lon_centroide=lon,
        )

    def grafo_json(self) -> Dict:
        if not self._inicializado:
            self.inicializar()
        return self.grafo.exportar_grafo_json()

    def relatorio_bancada(self) -> str:
        """Relatório da bancada ruralista com scores por estado"""
        conn = init_db(self.db_path)
        conn.row_factory = sqlite3.Row

        parlamentares = conn.execute(
            "SELECT * FROM parlamentares ORDER BY estado"
        ).fetchall()
        votos = conn.execute(
            "SELECT parlamentar_id, COUNT(*) as n_contra "
            "FROM votacoes WHERE posicao='SIM' GROUP BY parlamentar_id"
        ).fetchall()
        votos_map = {v["parlamentar_id"]: v["n_contra"] for v in votos}
        conn.close()

        linhas = [
            "╔══════════════════════════════════════════════════════════════╗",
            "║  GAIA · BANCADA RURALISTA · INFLUÊNCIA POLÍTICA               ║",
            f"║  {datetime.now().strftime('%Y-%m-%d %H:%M'):<62}║",
            "╚══════════════════════════════════════════════════════════════╝",
            "",
            f"  {'PARLAMENTAR':<28} {'PARTIDO':<8} {'UF':<4} {'CASA':<7} {'VOTOS↓':<7} {'IMÓVEL AM'}",
            f"  {'─'*72}",
        ]
        for p in parlamentares:
            try:
                dados = json.loads(p["dados_json"] or "{}")
            except Exception:
                dados = {}
            imoveis = dados.get("imoveis_amazonia", [])
            ha_am   = sum(i.get("area_ha", 0) for i in imoveis)
            n_contra = votos_map.get(p["id"], 0)
            im_str   = f"{ha_am:,.0f} ha" if ha_am > 0 else "—"
            linhas.append(
                f"  {p['nome']:<28} {p['partido']:<8} {p['estado']:<4} "
                f"{p['casa']:<7} {n_contra:<7} {im_str}"
            )

        linhas += [
            "",
            f"  Total: {len(parlamentares)} parlamentares monitorados",
            "  Fonte: registros de demonstração.",
            "╚══════════════════════════════════════════════════════════════╝",
        ]
        return "\n".join(linhas)


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    try:
        from threading import Lock

        from fastapi import Query as FQ, HTTPException
        from fastapi.responses import PlainTextResponse

        engine = PoliticoEngine(db_path=os.getenv("GAIA_POLITICO_DEMO_DB", "/tmp/gaia_politico_demo_v2.db"), sandbox=True)
        initialization_lock = Lock()
        disclaimer = "DEMONSTRAÇÃO — associações e pontuações simuladas para a interface."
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
                pessoa = dados.get("DetalheParlamentar", {}).get("Parlamentar", {}).get("IdentificacaoParlamentar", {})
                nome = pessoa.get("NomeParlamentar")
                if str(pessoa.get("CodigoParlamentar")) == codigo and nome:
                    return {"nome": nome, "referencia": f"{senado.BASE}/senador/{codigo}"}
            return None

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
                "sandbox": False, "rede_id": rede_id, "score": None,
                "parlamentares": identidades,
                "aviso": "Triagem documental. A pontuação requer cobertura e calibração dos quatro componentes.",
                "componentes": {
                    tipo: {
                        "peso_pct": peso,
                        "evidencias": [row.model_dump(mode="json", exclude_none=True, exclude={"titular_ref"})
                                       for row in evidencias if row.tipo == tipo],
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
            return result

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
                    {"id": f"DEP-{row['id']}", "nome": row["nome"], "uf": row["siglaUf"],
                     "partido": row["siglaPartido"], "referencia": f"{base}/{row['id']}"}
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
                    return "".join(c for c in unicodedata.normalize("NFKD", texto).casefold()
                                   if not unicodedata.combining(c))

                termo = normalizar(nome.strip())
                pessoas = []
                for item in rows:
                    pessoa = item["IdentificacaoParlamentar"]
                    if termo not in normalizar(pessoa["NomeParlamentar"]):
                        continue
                    mandatos = item.get("Mandatos", {}).get("Mandato", [])
                    estados = {m["UfParlamentar"] for m in mandatos if m.get("UfParlamentar")}
                    codigo = pessoa["CodigoParlamentar"]
                    pessoas.append({
                        "id": f"SEN-{codigo}", "nome": pessoa["NomeParlamentar"],
                        "uf": pessoa.get("UfParlamentar") or "/".join(sorted(estados)),
                        "partido": pessoa.get("SiglaPartidoParlamentar"),
                        "referencia": f"{base}/{codigo}",
                    })
                fonte = "Senado Federal · Dados Abertos"
            return {"sandbox": False, "fonte": fonte, "parlamentares": pessoas}

        def initialize_demo(sandbox: bool):
            if not sandbox:
                raise HTTPException(503, "A base política operacional ainda não está disponível.")
            with initialization_lock:
                engine.inicializar()

        @app.get("/api/politico/analisar")
        def politico_analisar(
            rede_id: str = FQ("REDE-001"),
            estado:  str = FQ("PA"),
            area_ha: float = FQ(4200),
            lat:     float = FQ(-4.5),
            lon:     float = FQ(-53.8),
            sandbox: bool = True,
        ):
            if not sandbox:
                return rede_observada(rede_id)
            initialize_demo(sandbox)
            try:
                score = engine.analisar_rede(
                    rede_id=rede_id, estado=estado,
                    area_ha=area_ha, lat=lat, lon=lon,
                )
                return {
                    "sandbox": True,
                    "aviso": disclaimer,
                    "rede_id":    score.rede_id,
                    "score":      score.score_total,
                    "nivel":      score.nivel,
                    "componentes":score.componentes,
                    "parlamentares_vinculados": score.parlamentares_vinculados[:10],
                    "doacoes_identificadas":    score.doacoes_identificadas[:5],
                    "imoveis_sobrepostos":      score.imoveis_sobrepostos[:5],
                    "votos_contrarios":         score.votos_contrarios[:5],
                    "hash_evidencia":           score.hash_evidencia,
                }
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.get("/api/politico/report", response_class=PlainTextResponse)
        def politico_report(
            rede_id: str = FQ("REDE-001"),
            estado:  str = FQ("PA"),
            area_ha: float = FQ(4200),
            sandbox: bool = True,
        ):
            if not sandbox:
                observado = rede_observada(rede_id)
                return "\n".join([
                    f"Evidências políticas da rede {rede_id}", observado["aviso"],
                    *(f"{tipo} · "
                      f"{(observado['parlamentares'][row['parlamentar_id']] or {}).get('nome', row['parlamentar_id'])}"
                      f" · {row['fonte']} · {row['referencia']}"
                      for tipo, componente in observado["componentes"].items()
                      for row in componente["evidencias"]),
                ])
            initialize_demo(sandbox)
            try:
                score = engine.analisar_rede(
                    rede_id=rede_id, estado=estado, area_ha=area_ha,
                )
                return f"{disclaimer}\n\n{score.resumo_mpf}"
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.get("/api/politico/bancada", response_class=PlainTextResponse)
        def politico_bancada(sandbox: bool = True):
            initialize_demo(sandbox)
            return f"{disclaimer}\n\n{engine.relatorio_bancada()}"

        @app.get("/api/politico/grafo")
        def politico_grafo(sandbox: bool = True):
            initialize_demo(sandbox)
            return {**engine.grafo_json(), "sandbox": True, "aviso": disclaimer}

        @app.post("/api/politico/construir")
        def construir_grafo(sandbox: bool = True):
            started_at = time.monotonic()
            initialize_demo(sandbox)
            parliamentarians = sum(node["tipo"] == "parlamentar" for node in engine.grafo_json()["nos"])
            return {
                "status": "ok", "parlamentares": parliamentarians,
                "tempo_s": round(time.monotonic() - started_at, 2),
                "sandbox": True, "aviso": disclaimer,
            }

        logger.info("PoliticoEngine: endpoints em /api/politico/")
    except ImportError:
        logger.warning("FastAPI não disponível — endpoints políticos não registrados")


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    os.environ.setdefault("POLITICO_DB", "/tmp/gaia_politico_demo.db")
    DB = os.environ["POLITICO_DB"]

    parser = argparse.ArgumentParser(description="GAIA Grafo Político")
    parser.add_argument("--bancada",  action="store_true")
    parser.add_argument("--analisar", action="store_true")
    parser.add_argument("--rede",     default="REDE-003")
    parser.add_argument("--estado",   default="AM")
    parser.add_argument("--area",     type=float, default=4200)
    args = parser.parse_args()

    print("="*66)
    print("GAIA · Grafo de Influência Política")
    print("TheTRIBE · gaiamother")
    print("="*66)

    engine = PoliticoEngine(db_path=DB, sandbox=True)
    engine.inicializar()

    if args.bancada or not args.analisar:
        print()
        print(engine.relatorio_bancada())

    if args.analisar or True:
        print(f"\nAnalisando {args.rede} · {args.estado} · {args.area:,.0f} ha...")
        score = engine.analisar_rede(
            rede_id=args.rede, estado=args.estado, area_ha=args.area,
        )
        print()
        print(score.resumo_mpf)
        print(f"\nGrafo: {len(engine.grafo.nos)} nós · {len(engine.grafo.arestas)} arestas")
        g = engine.grafo_json()
        print(f"JSON exportado: {len(g['nos'])} nós · {len(g['arestas'])} arestas")
