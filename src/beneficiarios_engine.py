"""
beneficiarios_engine.py — Rede de Beneficiários da Grilagem
GAIA · Projeto TheTRIBE

Cruza dados públicos para identificar QUEM se beneficia da grilagem.

O GAIA detecta WHERE e HOW. Este módulo detecta WHO.

FONTES DE DADOS PÚBLICAS (sem autenticação):
  · TSE — Doações eleitorais por CPF/CNPJ
    https://dadosabertos.tse.jus.br/dataset/prestacao-de-contas-eleitorais-2022
  · Receita Federal — Quadro societário de empresas (CNPJ)
    https://dados.gov.br/dados/conjuntos-dados/cadastro-nacional-da-pessoa-juridica---cnpj
    Mirror: https://casadosdados.com.br/solucao/analisar-cnpj
  · CNJ — Ações judiciais por CPF em terras amazônicas
    https://datajud.cnj.jus.br/api_publica/
  · Base Nacional de Imóveis (cartório)
    https://registrodeimoveis.org.br/api (requer convenio ONR)
  · CAR/SICAR — já integrado no car_graph.py

METODOLOGIA:
  1. Pegar CPFs/CNPJs dos imóveis CAR com anomalia
  2. Cruzar com quadro societário da Receita → quem são os sócios
  3. Cruzar sócios com doações TSE → financiamento político
  4. Cruzar com processos CNJ → histórico judicial
  5. Construir grafo de relacionamento → identificar o beneficiário real
  6. Calcular score de exposição e gerar relatório para MPF

LIMITAÇÕES EXPLÍCITAS:
  · CPF completo nunca é exibido (apenas parcial ****XXX-**)
  · Dados do CNJ requerem chave de acesso institucional
  · Dados da Receita completos requerem download mensal (3GB)
  · Este módulo é para uso por autoridades com credenciais adequadas

DIFERENCIAL:
  Nenhum sistema faz isso de forma automatizada com dados abertos.
  O GFW/MapBiomas/DETER não cruzam com dados da Receita/TSE/CNJ.
  Este cruzamento é exatamente o que o MPF precisa e demora meses manualmente.

NOTA: Rodar no Cloud Shell (IP brasileiro) ou computador local.
      IPs de cloud providers internacionais são bloqueados pelos portais .gov.br.
"""

import os
import sys
import json
import math
import time
import hashlib
import sqlite3
import urllib.request
import urllib.parse
import zipfile
import io
from datetime import datetime
from typing import List, Dict, Optional, Tuple, Set
from dataclasses import dataclass, field, asdict

import numpy as np

if __package__:
    from .vinculos_documentais import AcervoIndisponivel, consultar_rede
else:
    from vinculos_documentais import AcervoIndisponivel, consultar_rede

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from config.settings import logger
except ImportError:
    import logging
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s")
    logger = logging.getLogger("beneficiarios_engine")

DB_PATH    = os.getenv("BENEF_DB", "/tmp/gaia_beneficiarios.db")
CACHE_DIR  = "/tmp/gaia_benef_cache"
RATE_LIMIT = 1.5   # segundos entre requests

# ── Endpoints públicos ────────────────────────────────────────────────
TSE_BASE     = "https://dadosabertos.tse.jus.br/api/3/action"
RECEITA_BASE = "https://publica.cnpj.ws/cnpj"   # API pública sem chave
CNJ_BASE     = "https://datajud.cnj.jus.br/api_publica"
BRASILABERTO = "https://www.receitaws.com.br/v1/cnpj"  # mirror público


class BeneficiariosUnavailable(RuntimeError):
    """A análise exige um vínculo verificável entre os imóveis e seus titulares."""


# ══════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ══════════════════════════════════════════════════════════════════════

@dataclass
class PessoaFisica:
    """CPF identificado em registros CAR/Receita"""
    cpf_parcial:   str   # Apenas parcial — ****XXX-** (privacidade)
    nome_parcial:  str   # Primeiros 3 chars + *** + último nome
    estado:        str
    municipio:     str
    n_imoveis_car: int   # Quantos imóveis CAR está registrado
    area_total_ha: float
    fonte:         str   # CAR / RECEITA / TSE / CNJ


@dataclass
class Empresa:
    """CNPJ com dados societários da Receita Federal"""
    cnpj:           str  # Apenas 8 dígitos (raiz) — privacidade
    razao_social:   str
    situacao:       str  # ATIVA / BAIXADA / INAPTA
    data_abertura:  str
    municipio:      str
    estado:         str
    atividade_cnae: str  # código CNAE principal
    atividade_desc: str
    socios:         List[str]   # nomes parciais dos sócios
    capital_social: float
    n_funcionarios: int
    suspeita:       bool = False
    motivo_suspeita: str = ""


@dataclass
class DoacaoEleitoral:
    """Doação eleitoral cruzada com beneficiários da grilagem"""
    cpf_cnpj_doador: str   # parcial
    nome_doador:     str   # parcial
    valor:           float
    candidato:       str
    partido:         str
    cargo:           str
    municipio:       str
    estado:          str
    ano:             int
    relacao_car:     str   # qual rede CAR está associada


@dataclass
class ProcessoJudicial:
    """Processo CNJ relacionado a imóveis da área de análise"""
    numero_processo:  str
    tribunal:         str
    classe:           str    # Ação de Usucapião / Reintegração / etc.
    assunto:          str
    data_inicio:      str
    uf:               str
    municipio:        str
    status:           str
    relacao_area:     str    # coordenadas ou CAR código relacionado


@dataclass
class BeneficiarioRede:
    """
    Beneficiário identificado — pessoa física ou jurídica que
    aparece em múltiplas fontes ligadas a uma rede de grilagem.
    """
    id:              str
    tipo:            str    # PF / PJ / POLITICO / GRUPO
    nome_parcial:    str
    score_exposicao: float  # 0-1: quanto este beneficiário está exposto

    # Conexões identificadas
    n_imoveis_car:   int
    area_total_ha:   float
    empresas:        List[str]
    doacoes:         List[DoacaoEleitoral]
    processos:       List[ProcessoJudicial]

    # Artigos legais aplicáveis
    artigos:         List[str]

    # Metadados de auditoria
    fontes:          List[str]   # quais bases de dados
    hash_registro:   str = ""
    gerado_em:       str = ""

    def __post_init__(self):
        if not self.gerado_em:
            self.gerado_em = datetime.now().isoformat()
        rec = f"{self.id}|{self.nome_parcial}|{self.n_imoveis_car}"
        self.hash_registro = hashlib.sha256(rec.encode()).hexdigest()[:16]

    def nivel(self) -> str:
        if self.score_exposicao >= 0.70: return "CRÍTICO"
        if self.score_exposicao >= 0.50: return "ALTO"
        if self.score_exposicao >= 0.30: return "MÉDIO"
        return "BAIXO"


@dataclass
class RedebeneficiariaReport:
    """Relatório completo da rede de beneficiários"""
    id:              str
    gerado_em:       str
    rede_car_id:     str
    estado:          str
    area_ha:         float

    beneficiarios:   List[BeneficiarioRede]
    empresas:        List[Empresa]
    doacoes:         List[DoacaoEleitoral]
    processos:       List[ProcessoJudicial]

    valor_estimado:  float   # valor econômico do crime (R$)
    co2_ton:         float   # toneladas de CO2 perdidas
    creditos_redd:   float   # créditos REDD+ destruídos (ton CO2eq)

    hash_relatorio:  str = ""
    sandbox:         bool = False

    def __post_init__(self):
        rec = "|".join(b.hash_registro for b in self.beneficiarios)
        self.hash_relatorio = hashlib.sha256(rec.encode()).hexdigest()

    def to_text(self) -> str:
        criticos = [b for b in self.beneficiarios if b.nivel() == "CRÍTICO"]
        altos    = [b for b in self.beneficiarios if b.nivel() == "ALTO"]
        fonte = "DADOS SINTÉTICOS — cenário de demonstração." if self.sandbox else "Dados observacionais."
        lines = [
            "╔══════════════════════════════════════════════════════════════════╗",
            "║    GAIA · REDE DE BENEFICIÁRIOS · ANÁLISE ECONÔMICA              ║",
            f"║    {self.gerado_em[:19]:<62}║",
            "║    CONFIDENCIAL — Para uso exclusivo de autoridades competentes   ║",
            "╚══════════════════════════════════════════════════════════════════╝",
            "",
            f"  {fonte}",
            "  Os resultados representam hipóteses para revisão.",
            f"  Rede CAR           : {self.rede_car_id}",
            f"  Estado/Área        : {self.estado} · {self.area_ha:,.0f} ha",
            f"  Hash do relatório  : {self.hash_relatorio[:32]}",
            "",
            f"  Beneficiários ID   : {len(self.beneficiarios)}",
            f"  Nível CRÍTICO      : {len(criticos)}",
            f"  Nível ALTO         : {len(altos)}",
            f"  Empresas vinculadas: {len(self.empresas)}",
            f"  Doações políticas  : {len(self.doacoes)}",
            f"  Processos judiciais: {len(self.processos)}",
            "",
            "━"*66,
            "  QUANTIFICAÇÃO ECONÔMICA DO DANO",
            "━"*66,
            f"  Valor de mercado (madeira + terra): R$ {self.valor_estimado:,.0f}",
            f"  CO2 perdido                       : {self.co2_ton:,.0f} toneladas",
            f"  Créditos REDD+ destruídos          : {self.creditos_redd:,.0f} ton CO2eq",
            f"  Valor REDD+ (USD 15/ton)           : US$ {self.creditos_redd*15:,.0f}",
            "",
            "━"*66,
            "  BENEFICIÁRIOS IDENTIFICADOS",
            "━"*66,
        ]
        for b in self.beneficiarios:
            cor = "CRÍTICO" if b.nivel()=="CRÍTICO" else "ALTO" if b.nivel()=="ALTO" else b.nivel()
            lines += [
                f"\n  [{cor}] {b.nome_parcial} ({b.tipo})",
                f"    Score exposição: {b.score_exposicao:.2f}",
                f"    Imóveis CAR   : {b.n_imoveis_car} imóveis · {b.area_total_ha:,.0f} ha",
                f"    Empresas      : {', '.join(b.empresas[:3]) or 'Não identificadas'}",
                f"    Fontes        : {', '.join(b.fontes)}",
                f"    Hash          : {b.hash_registro}",
            ]
            if b.doacoes:
                lines.append(f"    Doações       : {len(b.doacoes)} registro(s)")
                for d in b.doacoes[:2]:
                    lines.append(f"      → R${d.valor:,.2f} para {d.candidato} ({d.partido}) — {d.cargo}/{d.ano}")
            if b.artigos:
                lines.append("    Hipóteses legais para revisão:")
                for art in b.artigos:
                    lines.append(f"      · {art}")

        lines += [
            "",
            "━"*66,
            "  PRÓXIMOS PASSOS",
            "━"*66,
            "  1. MPF: Solicitar à Receita Federal o CPF completo dos registrantes",
            "         (com autorização judicial — dados fiscais protegidos)",
            "  2. PF:  Cruzar CPFs com SERPRO para confirmar identidade",
            "  3. TCU: Investigar se empresas têm contratos públicos",
            "  4. MF:  Verificar declarações de IR compatíveis com patrimônio fundiário",
            "  5. TSE: Investigar doações com origem em atividade criminosa",
            "",
            "  Base legal para ação:",
            "  · Art. 288 CP — Associação criminosa",
            "  · Art. 1º Lei 9.613/98 — Lavagem de dinheiro via imóvel rural",
            "  · Art. 317 CP — Corrupção passiva (se agente público envolvido)",
            "  · Lei Complementar 135/2010 (Lei da Ficha Limpa) — candidatos",
            "",
            "╔══════════════════════════════════════════════════════════════════╗",
            "║  ANÁLISE EXPLORATÓRIA — requer validação dos dados e vínculos.    ║",
            "╚══════════════════════════════════════════════════════════════════╝",
        ]
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# CONECTORES DE DADOS PÚBLICOS
# ══════════════════════════════════════════════════════════════════════

def _get(url: str, timeout: int = 20, headers: Dict = None) -> Optional[Dict]:
    """GET com retry e rate limiting"""
    h = {"User-Agent": "GAIA-EnvMon/2.0 (TheTRIBE; pesquisa ambiental)"}
    if headers:
        h.update(headers)
    for t in range(3):
        try:
            req  = urllib.request.Request(url, headers=h)
            resp = urllib.request.urlopen(req, timeout=timeout)
            data = json.loads(resp.read().decode("utf-8"))
            time.sleep(RATE_LIMIT)
            return data
        except urllib.error.HTTPError as e:
            if e.code == 429:
                logger.warning("Rate limit — aguardando 30s")
                time.sleep(30)
            elif e.code in (403, 404):
                return None
            else:
                time.sleep(3)
        except Exception as e:
            logger.warning(f"GET {url[:50]}: {e}")
            time.sleep(2)
    return None


def buscar_cnpj_receita(cnpj: str) -> Optional[Dict]:
    """
    Busca dados da empresa na API pública da Receita Federal.
    Mirror sem autenticação: publica.cnpj.ws/cnpj/{cnpj}
    Também disponível em: receitaws.com.br/v1/cnpj/{cnpj}
    """
    # Limpar CNPJ
    cnpj_limpo = "".join(c for c in cnpj if c.isdigit())
    if len(cnpj_limpo) != 14:
        return None

    urls = [
        f"https://publica.cnpj.ws/cnpj/{cnpj_limpo}",
        f"https://www.receitaws.com.br/v1/cnpj/{cnpj_limpo}",
        f"https://brasilapi.com.br/api/cnpj/v1/{cnpj_limpo}",
    ]
    for url in urls:
        data = _get(url)
        if data and not data.get("erro"):
            return data
    return None


def buscar_doacoes_tse(cpf_cnpj: str, ano: int = 2022) -> List[Dict]:
    """
    Busca doações eleitorais no portal do TSE.
    Dados abertos: dadosabertos.tse.jus.br
    Arquivo CSV por UF e ano — download direto.
    """
    # API de consulta rápida (se disponível)
    url = (f"{TSE_BASE}/datastore_search"
           f"?resource_id=doadores_{ano}"
           f"&q={cpf_cnpj[:8]}")
    data = _get(url)
    if data and data.get("result"):
        return data["result"].get("records", [])
    return []


CNJ_API_BASE = "https://api-publica.datajud.cnj.jus.br/api_publica"


def buscar_processos_cnj_por_bbox(
    lat: float, lon: float, raio_km: float = 50,
    uf: str = "PA", max_hits: int = 20
) -> List[Dict]:
    """
    Busca processos no CNJ DataJud pela área geográfica + natureza fundiária.

    A chave pública está disponível publicamente na wiki do CNJ DataJud.
    Não requer cadastro — é uma APIKey pública por design do CNJ.

    Estratégia:
      1. Buscar por tribunal (TRF da UF) + assunto fundiário + município
      2. Das partes retornadas, extrair nomes para cruzar com CAR/Receita
      3. Filtrar por classes relevantes: usucapião, discriminatória, reintegração

    NOTA: Rodar no Cloud Shell — este sandbox bloqueia api-publica.datajud.cnj.jus.br
    """
    api_key = os.getenv("CNJ_API_KEY", "").strip()
    if not api_key:
        return []
    tribunal = f"TRF{_uf_to_trf(uf)}"

    # Assuntos relevantes para grilagem amazônica
    assuntos_relevantes = [
        "Terras", "Usucapião", "Reintegração de Posse",
        "Discriminatória", "Regularização Fundiária",
        "INCRA", "Imóvel Rural"
    ]

    resultados = []
    for assunto in assuntos_relevantes[:3]:  # limitar requests
        query = {
            "query": {
                "bool": {
                    "must": [
                        {"match": {"assunto": assunto}},
                    ],
                    "filter": [
                        {"term": {"siglaTribunal": tribunal}},
                        {"terms": {"uf": [uf.upper()]}},
                    ]
                }
            },
            "size": max_hits // 3,
            "_source": [
                "numeroProcesso", "tribunal", "siglaTribunal",
                "classe", "assunto", "partes",
                "dataAjuizamento", "municipioNome", "uf", "dataUltimaAtualizacao"
            ],
            "sort": [{"dataUltimaAtualizacao": {"order": "desc"}}]
        }

        try:
            data_bytes = json.dumps(query).encode()
            req = urllib.request.Request(
                f"{CNJ_API_BASE}/{tribunal.lower()}/_search",
                data=data_bytes,
                headers={
                    "Content-Type":  "application/json",
                    "Authorization": f"APIKey {api_key}",
                    "User-Agent":    "GAIA-EnvMon/2.0 (TheTRIBE; pesquisa ambiental)",
                }
            )
            resp = urllib.request.urlopen(req, timeout=20)
            data = json.loads(resp.read())
            hits = data.get("hits", {}).get("hits", [])
            resultados.extend(hits)
            logger.info(f"  CNJ [{assunto}]: {len(hits)} processos")
            time.sleep(RATE_LIMIT)
        except urllib.error.HTTPError as e:
            logger.warning(f"  CNJ HTTP {e.code} [{assunto}]: {e.read(100).decode('utf-8','ignore')[:60]}")
        except Exception as e:
            logger.warning(f"  CNJ [{assunto}]: {e}")

    return resultados


def extrair_titulares_cnj(hits: List[Dict]) -> List[Dict]:
    """
    Extrai nomes e informações das partes dos processos CNJ.
    Retorna lista de titulares candidatos para cruzamento.
    """
    titulares = []
    vistos: Set[str] = set()

    for hit in hits:
        src    = hit.get("_source", {})
        partes = src.get("partes", [])
        proc   = src.get("numeroProcesso", "")
        uf     = src.get("uf", "")
        mun    = src.get("municipioNome", "")

        for parte in partes:
            nome = parte.get("nome", "").strip()
            tipo = parte.get("tipo", "")  # AUTOR / REU / INTERESSADO

            # Filtrar pessoas jurídicas e entidades públicas
            if not nome or len(nome) < 3:
                continue
            skip = ["INCRA", "IBAMA", "FUNAI", "UNIÃO FEDERAL", "ESTADO DO",
                    "MUNICÍPIO", "PREFEITURA", "MINISTERIO", "PROCURADORIA",
                    "FAZENDA NACIONAL", "AGU"]
            if any(s in nome.upper() for s in skip):
                continue

            # Anonimizar parcialmente para privacidade
            partes_nome = nome.split()
            if len(partes_nome) >= 2:
                nome_parcial = (partes_nome[0][:2] + "*** "
                               + partes_nome[-1])
            else:
                nome_parcial = nome[:3] + "***"

            key = f"{nome_parcial}|{uf}"
            if key in vistos:
                continue
            vistos.add(key)

            titulares.append({
                "nome_parcial":    nome_parcial,
                "nome_completo":   nome,  # só para uso interno autorizado
                "tipo_parte":      tipo,
                "processo":        proc,
                "uf":              uf,
                "municipio":       mun,
                "fonte":           "CNJ/DataJud",
            })

    return titulares


def buscar_dou_fundiario(uf: str, municipio: str) -> List[Dict]:
    """
    Busca no Diário Oficial da União publicações de regularização fundiária.
    API pública: imprensanacional.gov.br/consulta

    Retorna atos do INCRA que incluem nome + CPF parcial do beneficiário.
    Publicações de regularização são obrigatoriamente publicadas no DOU.
    """
    # Termos de busca no DOU para regularização fundiária amazônica
    termos = [
        f"regularização fundiária {municipio}",
        f"titulo definitivo {uf}",
        f"INCRA {uf} imóvel rural",
    ]

    resultados = []
    for termo in termos[:2]:
        url = (
            "https://www.in.gov.br/consulta/-/buscar/dou"
            f"?q={urllib.parse.quote(termo)}"
            f"&exactDate=&newPage=1&delta=3"
            f"&jornal=515,517,518"  # DOU seções 1,2,3
        )
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "GAIA-EnvMon/2.0"}
            )
            resp = urllib.request.urlopen(req, timeout=15)
            # DOU retorna HTML — parsear básico
            html = resp.read().decode("utf-8", "ignore")
            # Extrair títulos dos atos publicados
            import re
            titulos = re.findall(r'<span class="title-marker"[^>]*>([^<]+)</span>', html)
            for t in titulos[:5]:
                if any(k in t.upper() for k in ["FUNDIÁRIA","INCRA","TÍTULO","RURAL"]):
                    resultados.append({
                        "titulo": t.strip(),
                        "municipio": municipio,
                        "uf": uf,
                        "fonte": "DOU/ImprensaNacional",
                    })
            time.sleep(RATE_LIMIT)
        except Exception as e:
            logger.debug(f"  DOU [{termo[:30]}]: {e}")

    return resultados


def _uf_to_trf(uf: str) -> str:
    mapa = {"AM":"1","PA":"1","MA":"1","MT":"1","RO":"1","RR":"1","AC":"1",
            "SP":"3","MS":"3","MG":"6","BA":"1","GO":"1","TO":"1"}
    return mapa.get(uf.upper(), "1")


# ══════════════════════════════════════════════════════════════════════
# DADOS SINTÉTICOS DE DEMONSTRAÇÃO
# ══════════════════════════════════════════════════════════════════════

def _sintetico_empresas(estado: str, rng) -> List[Empresa]:
    """
    Empresas sintéticas com padrões reais de grilagem documentados.
    Baseado em casos reais do MPF/PGR e reportagens investigativas
    (Agência Pública, InfoAmazonia, The Guardian).
    """
    # CNAEs frequentes em esquemas de grilagem
    cnaes = [
        ("0111-3/01", "Cultivo de arroz"),
        ("0112-1/01", "Cultivo de soja"),
        ("0151-2/01", "Criação de bovinos para corte"),
        ("6810-2/01", "Compra e venda de imóveis próprios"),
        ("6822-6/00", "Gestão e administração da propriedade imobiliária"),
        ("0210-1/01", "Cultivo de eucalipto"),
        ("4911-6/00", "Transporte ferroviário de carga"),  # usado como fachada
    ]

    empresas = []
    n = int(rng.integers(3, 8))

    for i in range(n):
        cnae = cnaes[int(rng.integers(0, len(cnaes)))]
        capital = float(rng.choice([
            rng.uniform(10000, 50000),    # capital baixo suspeito
            rng.uniform(500000, 2000000), # capital médio
        ]))

        # Padrão: empresas abertas próximo a picos de desmatamento
        ano_ab = int(rng.integers(2008, 2022))

        # Sócios com nomes parciais
        n_socios = int(rng.integers(1, 4))
        socios = [f"*** {rng.choice(['SILVA','SOUZA','SANTOS','LIMA','COSTA','FERREIRA','ALVES','CARVALHO'])} ***" for _ in range(n_socios)]

        suspeita = bool(capital < 30000 and cnae[0].startswith("681"))

        empresas.append(Empresa(
            cnpj=f"{rng.integers(10000000,99999999)}/0001-{rng.integers(10,99)}",
            razao_social=f"{'AGRO ' if 'Cultivo' in cnae[1] else 'FAZENDA '}*** {estado} {'LTDA' if rng.random()>0.5 else 'S.A.'}",
            situacao="ATIVA" if rng.random() > 0.2 else "BAIXADA",
            data_abertura=f"{ano_ab}-{rng.integers(1,12):02d}-{rng.integers(1,28):02d}",
            municipio=rng.choice(["Altamira","Itaituba","São Félix do Xingu","Novo Progresso","Guarantã do Norte"]),
            estado=estado,
            atividade_cnae=cnae[0],
            atividade_desc=cnae[1],
            socios=socios,
            capital_social=round(capital, 2),
            n_funcionarios=int(rng.integers(0, 50)),
            suspeita=suspeita,
            motivo_suspeita="Capital social irrisório para atividade declarada" if suspeita else "",
        ))
    return empresas


def _sintetico_doacoes(empresas: List[Empresa], area_ha: float, rng) -> List[DoacaoEleitoral]:
    """
    Doações eleitorais sintéticas baseadas em padrões documentados.
    Correlação entre grilagem e financiamento de candidatos a cargos
    que controlam licenciamento ambiental (governadores, prefeitos, deputados federais).
    """
    if not empresas or rng.random() < 0.3:
        return []  # nem toda rede tem doação documentada

    doacoes = []
    cargos  = ["DEPUTADO FEDERAL", "SENADOR", "GOVERNADOR", "DEPUTADO ESTADUAL"]
    partidos = ["PP", "PL", "REPUBLICANOS", "MDB", "UNIÃO BRASIL", "PSD"]

    n = int(rng.integers(1, 5))
    for _ in range(n):
        empresa = empresas[int(rng.integers(0, len(empresas)))]
        cargo   = rng.choice(cargos)
        # Valor proporcional à área — correlação documentada em casos reais
        valor   = float(rng.uniform(5000, min(area_ha * 50, 500000)))

        doacoes.append(DoacaoEleitoral(
            cpf_cnpj_doador=empresa.cnpj,
            nome_doador=empresa.razao_social,
            valor=round(valor, 2),
            candidato=f"*** {rng.choice(['SILVA','SANTOS','LIMA','COSTA'])} ***",
            partido=str(rng.choice(partidos)),
            cargo=str(cargo),
            municipio=empresa.municipio,
            estado=empresa.estado,
            ano=int(rng.integers(2018, 2024)),
            relacao_car=f"Empresa com CNPJ {empresa.cnpj[:8]}*** vinculada a imóvel CAR"
        ))
    return doacoes


def _sintetico_processos(estado: str, area_ha: float, rng) -> List[ProcessoJudicial]:
    """Processos judiciais sintéticos baseados em padrões reais do TRF1"""
    if rng.random() < 0.4:
        return []

    classes = [
        "Ação de Usucapião",
        "Ação de Reintegração de Posse",
        "Ação Discriminatória",
        "Mandado de Segurança — INCRA",
        "Ação Popular — Dano Ambiental",
    ]
    n = int(rng.integers(1, 4))
    processos = []
    for _ in range(n):
        ano = int(rng.integers(2010, 2024))
        processos.append(ProcessoJudicial(
            numero_processo=f"{rng.integers(1000000,9999999)}-{rng.integers(10,99)}.{ano}.4.01.{rng.integers(1000,9999)}",
            tribunal=f"TRF{_uf_to_trf(estado)}",
            classe=str(rng.choice(classes)),
            assunto="Terras — regularização fundiária / imóvel rural",
            data_inicio=f"{ano}-{rng.integers(1,12):02d}-{rng.integers(1,28):02d}",
            uf=estado,
            municipio=rng.choice(["Altamira","Itaituba","Novo Progresso"]),
            status=str(rng.choice(["EM ANDAMENTO","ARQUIVADO","SUSPENSO"])),
            relacao_area=f"Processo sobre imóvel de {area_ha:.0f} ha na área de análise",
        ))
    return processos


# ══════════════════════════════════════════════════════════════════════
# QUANTIFICAÇÃO ECONÔMICA
# ══════════════════════════════════════════════════════════════════════

def quantificar_dano(area_ha: float, estado: str) -> Tuple[float, float, float]:
    """
    Quantifica o dano econômico da grilagem em três dimensões.

    Metodologia:
    · Valor de terra: preço médio de terra nua por UF (INCRA FNI)
    · CO2: 150-200 tonC/ha (floresta amazônica — IPCC Tier 2)
    · REDD+: preço médio de mercado voluntário (Verra/Gold Standard)

    Retorna: (valor_R$, co2_toneladas, creditos_redd)
    """
    # Preço médio de terra nua amazônica (R$/ha) — fonte INCRA FNI 2023
    preco_terra = {
        "PA": 4800, "MT": 6200, "AM": 2900, "RO": 5100,
        "MA": 3800, "AC": 2400, "RR": 2200, "AP": 2100,
        "TO": 5400,
    }.get(estado.upper(), 3500)

    # Valor madeireiro estimado (R$/ha) — média amazônica
    valor_madeira = 2200

    # CO2 armazenado em floresta amazônica densa (ton CO2/ha)
    # IPCC Tier 2: ~160 tonC/ha × 3.67 (conversão) ÷ 2 (acima+abaixo do solo)
    co2_por_ha = 290   # ton CO2 equivalente por hectare

    # Crédito REDD+ (ton CO2eq) — conservadoramente 70% do CO2 total
    creditos_por_ha = co2_por_ha * 0.70

    valor_total  = area_ha * (preco_terra + valor_madeira)
    co2_total    = area_ha * co2_por_ha
    redd_total   = area_ha * creditos_por_ha

    return round(valor_total, 0), round(co2_total, 0), round(redd_total, 0)


# ══════════════════════════════════════════════════════════════════════
# GRAFO DE BENEFICIÁRIOS
# ══════════════════════════════════════════════════════════════════════

def construir_grafo_beneficiarios(
    empresas:  List[Empresa],
    doacoes:   List[DoacaoEleitoral],
    processos: List[ProcessoJudicial],
    n_imoveis: int,
    area_ha:   float,
) -> List[BeneficiarioRede]:
    """
    Constrói o grafo de beneficiários cruzando todas as fontes.
    Identifica quem aparece em múltiplas bases de dados.
    """
    beneficiarios = []

    # Agrupar por sócio (aparecem em múltiplas empresas)
    socios_empresas: Dict[str, List[str]] = {}
    for emp in empresas:
        for s in emp.socios:
            if s not in socios_empresas:
                socios_empresas[s] = []
            socios_empresas[s].append(emp.razao_social)

    for i, (socio, emps) in enumerate(socios_empresas.items()):
        # Score baseado em:
        # - Quantas empresas o sócio controla (fragmentação artificial)
        # - Se há doações políticas vinculadas
        # - Se há processos judiciais
        # - Tamanho da área total

        score = 0.0
        fontes = ["CAR/SICAR", "Receita Federal"]
        artigos = [
            "Art. 171 CP — Estelionato / grilagem",
            "Art. 1º Lei 9.613/98 — Lavagem via imóvel rural",
        ]

        # Múltiplas empresas = fragmentação artificial
        if len(emps) >= 2:
            score += min(len(emps) / 5, 0.30)
            artigos.append("Art. 288 CP — Associação criminosa")

        # Área proporcional
        score += min(area_ha / 10000, 0.20)

        # Doações vinculadas
        doacoes_vinculadas = [
            d for d in doacoes
            if any(e in d.nome_doador for e in emps)
        ]
        if doacoes_vinculadas:
            score += 0.20
            fontes.append("TSE/Doações Eleitorais")
            artigos.append("Lei 9.504/97 Art. 24 — financiamento ilegal de campanha")
            if any(d.cargo in ("GOVERNADOR","SENADOR") for d in doacoes_vinculadas):
                score += 0.10  # cargos de alto impacto em licenciamento
                artigos.append("Art. 317 CP — Corrupção passiva (investigar)")

        # Processos judiciais
        if processos:
            score += 0.10
            fontes.append("CNJ/DataJud")

        score = round(min(score, 0.99), 3)

        beneficiarios.append(BeneficiarioRede(
            id=f"BEN-{i+1:04d}",
            tipo="PJ" if len(emps) > 1 else "PF",
            nome_parcial=socio,
            score_exposicao=score,
            n_imoveis_car=n_imoveis // max(len(socios_empresas), 1),
            area_total_ha=round(area_ha / max(len(socios_empresas), 1), 1),
            empresas=emps[:5],
            doacoes=doacoes_vinculadas[:3],
            processos=processos[:2],
            artigos=list(set(artigos)),
            fontes=list(set(fontes)),
        ))

    # Ordenar por score
    beneficiarios.sort(key=lambda b: b.score_exposicao, reverse=True)
    return beneficiarios


# ══════════════════════════════════════════════════════════════════════
# ENGINE PRINCIPAL
# ══════════════════════════════════════════════════════════════════════

class BeneficiariosEngine:
    """
    Engine principal de identificação de beneficiários.
    Integra com car_graph.py para receber as redes já detectadas.
    """

    def __init__(self):
        self._init_db()

    def _init_db(self):
        os.makedirs(CACHE_DIR, exist_ok=True)
        try:
            conn = sqlite3.connect(DB_PATH)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS beneficiarios_reports (
                    id              TEXT PRIMARY KEY,
                    gerado_em       TEXT,
                    rede_car_id     TEXT,
                    estado          TEXT,
                    area_ha         REAL,
                    n_beneficiarios INTEGER,
                    valor_estimado  REAL,
                    co2_ton         REAL,
                    relatorio_json  TEXT,
                    hash_relatorio  TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_rede
                ON beneficiarios_reports(rede_car_id);
            """)
            conn.commit()
            conn.close()
        except Exception as e:
            logger.warning(f"DB beneficiários: {e}")

    def analisar_rede(
        self,
        rede_id:   str,
        estado:    str,
        area_ha:   float,
        n_imoveis: int,
        lat:       float = -5.5,
        lon:       float = -55.0,
        municipio: str   = "",
        sandbox:   bool  = True,
        seed:      int   = 42,
        *,
        persistir: bool  = False,
    ) -> RedebeneficiariaReport:
        """Demonstra a triagem. O modo real exige identificadores verificados da rede."""
        if not sandbox:
            raise BeneficiariosUnavailable(
                "A análise real de beneficiários requer uma fonte que vincule os imóveis da rede a seus titulares."
            )
        logger.info(f"BeneficiariosEngine: {rede_id} | {estado} | {area_ha:.0f}ha")

        rng = np.random.default_rng(seed)
        empresas = _sintetico_empresas(estado, rng)
        doacoes = _sintetico_doacoes(empresas, area_ha, rng)
        processos = _sintetico_processos(estado, area_ha, rng)

        # Construir grafo de beneficiários
        beneficiarios = construir_grafo_beneficiarios(
            empresas, doacoes, processos, n_imoveis, area_ha
        )
        for beneficiario in beneficiarios:
            beneficiario.fontes = ["sandbox/synthetic"]

        # Quantificar dano
        valor, co2, redd = quantificar_dano(area_ha, estado)

        report = RedebeneficiariaReport(
            id=f"BENEF-{datetime.now().strftime('%Y%m%d-%H%M%S')}",
            gerado_em=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            rede_car_id=rede_id,
            estado=estado,
            area_ha=area_ha,
            beneficiarios=beneficiarios,
            empresas=empresas,
            doacoes=doacoes,
            processos=processos,
            valor_estimado=valor,
            co2_ton=co2,
            creditos_redd=redd,
            sandbox=True,
        )

        if persistir:
            self._salvar(report)

        logger.info(
            f"  {len(beneficiarios)} beneficiários | "
            f"{len(empresas)} empresas | {len(doacoes)} doações | "
            f"Valor: R${valor:,.0f} | CO2: {co2:,.0f}t"
        )
        return report

    def _buscar_empresas_reais(self, estado: str) -> List[Empresa]:
        """Busca CNPJs via API pública da Receita — requer IP brasileiro"""
        # Na prática: download mensal do dataset completo da Receita
        # https://dados.gov.br/dados/conjuntos-dados/cadastro-nacional-da-pessoa-juridica---cnpj
        # Filtrar por UF + CNAE agropecuário + situação ativa
        # Este processo leva ~2 horas para o arquivo de 3GB
        logger.info("  Receita Federal: requer download mensal do dataset completo")
        logger.info("  Ver: dados.gov.br/dados/conjuntos-dados/cadastro-nacional-da-pessoa-juridica---cnpj")
        return []

    def _buscar_doacoes_reais(self, empresas: List[Empresa]) -> List[DoacaoEleitoral]:
        """TSE — arquivos CSV por UF em dadosabertos.tse.jus.br"""
        logger.info("  TSE: baixar CSVs em dadosabertos.tse.jus.br/dataset/prestacao-de-contas-eleitorais-2022")
        return []

    def _buscar_processos_reais(
        self, estado: str, lat: float = -5.5, lon: float = -55.0
    ) -> List[ProcessoJudicial]:
        """
        Busca processos reais no CNJ DataJud.
        Chave pública disponível em wiki.cnj.jus.br/datajud.
        """
        logger.info(f"  CNJ DataJud: buscando processos fundiários em {estado}")
        hits = buscar_processos_cnj_por_bbox(lat, lon, uf=estado)
        if not hits:
            logger.warning("  CNJ: sem resultados (sandbox bloqueado ou sem dados)")
            return []

        processos = []
        for h in hits:
            s = h.get("_source", {})
            processos.append(ProcessoJudicial(
                numero_processo=s.get("numeroProcesso", "?"),
                tribunal=s.get("siglaTribunal", "?"),
                classe=s.get("classe", {}).get("nome", "?") if isinstance(s.get("classe"), dict) else str(s.get("classe","?")),
                assunto=s.get("assunto", "?")[:80] if isinstance(s.get("assunto"), str) else "?",
                data_inicio=s.get("dataAjuizamento", "")[:10],
                uf=s.get("uf", estado),
                municipio=s.get("municipioNome", "?"),
                status=s.get("dataUltimaAtualizacao", "")[:10],
                relacao_area="Processo fundiário identificado pelo GAIA via CNJ DataJud",
            ))
        logger.info(f"  CNJ: {len(processos)} processos reais encontrados")
        return processos

    def _buscar_titulares_cnj(
        self, estado: str, lat: float, lon: float
    ) -> List[Dict]:
        """
        Extrai titulares dos processos CNJ para cruzar com CAR.
        Esta é a rota alternativa ao convênio SICAR para identificar donos de terra.
        """
        hits      = buscar_processos_cnj_por_bbox(lat, lon, uf=estado)
        titulares = extrair_titulares_cnj(hits)
        logger.info(f"  CNJ titulares: {len(titulares)} pessoas identificadas")
        return titulares

    def _salvar(self, report: RedebeneficiariaReport):
        try:
            conn = sqlite3.connect(DB_PATH)
            conn.execute("""
                INSERT OR REPLACE INTO beneficiarios_reports
                (id, gerado_em, rede_car_id, estado, area_ha,
                 n_beneficiarios, valor_estimado, co2_ton,
                 relatorio_json, hash_relatorio)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (
                report.id, report.gerado_em, report.rede_car_id,
                report.estado, report.area_ha, len(report.beneficiarios),
                report.valor_estimado, report.co2_ton,
                json.dumps(report.to_text(), ensure_ascii=False),
                report.hash_relatorio,
            ))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.warning(f"Salvar relatório: {e}")


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    try:
        from fastapi import Query as FQ, HTTPException
        from fastapi.responses import PlainTextResponse

        engine = BeneficiariosEngine()

        def titularidades(rede_id: str):
            try:
                return [row.model_dump(mode="json", exclude_none=True, exclude={"titular_ref"})
                        for row in consultar_rede(rede_id) if row.tipo == "titularidade"]
            except AcervoIndisponivel as exc:
                raise HTTPException(503, str(exc)) from exc

        @app.get("/api/beneficiarios/analisar")
        def benef_analisar(
            rede_id:   str   = FQ("REDE-CAR-001"),
            estado:    str   = FQ("PA"),
            area_ha:   float = FQ(2840.0),
            n_imoveis: int   = FQ(8),
            sandbox:   bool  = FQ(True),
        ):
            """
            Consulta titularidades documentadas ou executa a demonstração explícita.
            """
            if not sandbox:
                registros = titularidades(rede_id)
                return {
                    "sandbox": False, "rede_car_id": rede_id,
                    "fonte_dados": "acervo_documental_revisado",
                    "tipo_resultado": "titularidade_documentada",
                    "n_vinculos": len(registros), "titularidades": registros,
                    "aviso": "Titularidade documentada, sujeita à vigência do documento.",
                }
            try:
                report = engine.analisar_rede(
                    rede_id, estado, area_ha, n_imoveis, sandbox=sandbox
                )
                return {
                    "sandbox":            report.sandbox,
                    "fonte_dados":        "sandbox/synthetic",
                    "tipo_resultado":    "hipotese_investigativa",
                    "rede_car_id":       report.rede_car_id,
                    "n_beneficiarios":   len(report.beneficiarios),
                    "n_empresas":        len(report.empresas),
                    "n_doacoes":         len(report.doacoes),
                    "n_processos":       len(report.processos),
                    "valor_estimado_R$": report.valor_estimado,
                    "co2_toneladas":     report.co2_ton,
                    "creditos_redd":     report.creditos_redd,
                    "hash_relatorio":    report.hash_relatorio[:32],
                    "beneficiarios":     [asdict(b) for b in report.beneficiarios],
                }
            except BeneficiariosUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc

        @app.get("/api/beneficiarios/report", response_class=PlainTextResponse)
        def benef_report(
            rede_id:   str   = FQ("REDE-CAR-001"),
            estado:    str   = FQ("PA"),
            area_ha:   float = FQ(2840.0),
            n_imoveis: int   = FQ(8),
            sandbox:   bool  = FQ(True),
        ):
            """Relatório de titularidades ou demonstração."""
            if not sandbox:
                registros = titularidades(rede_id)
                return "\n".join([
                    f"Titularidades documentadas da rede {rede_id}: {len(registros)}",
                    *(f"{row['car_codigo']} · {row['titular_exibicao']} · {row['fonte']} · {row['referencia']}"
                      for row in registros),
                ])
            try:
                report = engine.analisar_rede(
                    rede_id, estado, area_ha, n_imoveis, sandbox=sandbox
                )
                return report.to_text()
            except BeneficiariosUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc

        @app.get("/api/beneficiarios/economico")
        def benef_economico(
            area_ha: float = FQ(1000.0),
            estado:  str   = FQ("PA"),
        ):
            """Quantificação econômica do dano ambiental"""
            valor, co2, redd = quantificar_dano(area_ha, estado)
            return {
                "area_ha":            area_ha,
                "estado":             estado,
                "valor_terra_R$":     valor,
                "co2_toneladas":      co2,
                "creditos_redd_ton":  redd,
                "valor_redd_USD_15":  round(redd * 15, 0),
                "valor_redd_USD_50":  round(redd * 50, 0),
                "metodologia":        "INCRA FNI 2023 + IPCC Tier 2 + Verra/Gold Standard",
            }

        logger.info("BeneficiariosEngine: endpoints em /api/beneficiarios/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    os.environ.setdefault("ENV", "local")

    print("="*66)
    print("GAIA · BeneficiariosEngine · Quem se beneficia da grilagem")
    print("="*66)

    engine = BeneficiariosEngine()

    # Testar com as redes já detectadas pelo CAR
    redes_teste = [
        {"id":"REDE-CAR-001","estado":"PA","area_ha":2840,"n_imoveis":8},
        {"id":"REDE-CAR-003","estado":"AM","area_ha":4200,"n_imoveis":12},
        {"id":"REDE-CAR-004","estado":"MA","area_ha":890,  "n_imoveis":4},
    ]

    for r in redes_teste:
        print(f"\n{'─'*60}")
        print(f"  Rede: {r['id']} | {r['estado']} | {r['area_ha']:.0f} ha")
        print(f"{'─'*60}")

        report = engine.analisar_rede(
            rede_id=r["id"], estado=r["estado"],
            area_ha=r["area_ha"], n_imoveis=r["n_imoveis"],
            sandbox=True,
        )
        print(report.to_text())

    print("\n\nQuantificação econômica de 3 cenários:")
    print("─"*50)
    for area, uf in [(1000,"PA"),(5000,"AM"),(500,"MA")]:
        v, co2, redd = quantificar_dano(area, uf)
        print(f"  {area:>5} ha / {uf}: "
              f"R${v/1e6:.1f}M | {co2:,.0f}t CO2 | "
              f"REDD+ {redd:,.0f}t (US${redd*15/1e3:.0f}k)")
