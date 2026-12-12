"""
analysis_ai.py — Análise Inter-Layer com IA · GAIA
TheTRIBE · gaiamother

Conecta os diferentes layers do GAIA (DETER, CAR, FIRMS, HIDRO, TI, Frentes)
e usa um provedor de IA para produzir hipóteses investigativas auditáveis.

PRINCÍPIOS DE DESIGN:
  1. O LLM recebe APENAS dados do banco — nunca preenche lacunas com conhecimento próprio
  2. Toda conclusão referencia os dados específicos que a sustentam
  3. O output é estruturado (JSON) e assinado com SHA-256
  4. A IA sugere — o humano decide — o sistema registra quem fez o quê

PIPELINE:
  Trigger (alerta DETER novo)
    → ContextAssembler coleta todos os layers num raio de 50km
    → Monta JSON determinístico e auditável
    → A IA analisa as conexões entre layers
    → InvestigativeReport gerado com hipótese + evidências + artigos legais
    → Salvo no banco com hash + timestamp
    → Webhook para MPF/IBAMA/FUNAI (opcional)

USO:
  from analysis_ai import AnalysisEngine
  engine = AnalysisEngine()
  report = engine.analisar_evento(lat=-6.0, lon=-53.0, raio_km=50)
  print(report.to_text())
"""

import os
import sys
import math
import json
import hashlib
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass, field, asdict
from uuid import uuid4

import numpy as np
import requests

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
    logger = logging.getLogger("analysis_ai")

# Tentar importar módulos GAIA
try:
    from hydro_engine import ESTACOES_ANA
    HAS_HYDRO = True
except ImportError:
    HAS_HYDRO = False
    logger.warning("hydro_engine não disponível")

# Anthropic SDK
try:
    import anthropic
    HAS_ANTHROPIC = True
except ImportError:
    HAS_ANTHROPIC = False
    logger.warning("anthropic SDK não instalado: pip install anthropic")

ANTHROPIC_MODEL = "claude-sonnet-4-6"
GEMINI_MODEL = "gemini-3.1-flash-lite"
MAX_OUTPUT_TOKENS = 4096
REPORT_DB_PATH  = os.getenv("REPORT_DB", "/tmp/gaia_reports.db")


class AnaliseIndisponivel(RuntimeError):
    """A análise real não dispõe de um provedor ou de um contexto validado."""


class RespostaIAInvalida(RuntimeError):
    """O provedor de IA não retornou um relatório utilizável."""

# ── Dados de referência (TIs e Frentes — sempre em memória) ───────────
TERRAS_INDIGENAS = [
    {"id":"TI-001","nome":"Yanomami",        "lat":2.5,  "lon":-63.0,"area_ha":9664975, "pressao":"CRÍTICA","estado":"AM/RR"},
    {"id":"TI-002","nome":"Kayapó",           "lat":-6.0, "lon":-53.0,"area_ha":11730000,"pressao":"ALTA",   "estado":"PA/MT"},
    {"id":"TI-003","nome":"Arariboia",        "lat":-4.2, "lon":-45.5,"area_ha":413288,  "pressao":"CRÍTICA","estado":"MA"},
    {"id":"TI-004","nome":"Uru-Eu-Wau-Wau",  "lat":-10.0,"lon":-62.5,"area_ha":1867117, "pressao":"CRÍTICA","estado":"RO"},
    {"id":"TI-005","nome":"Ituna/Itatá",     "lat":-2.8, "lon":-52.7,"area_ha":142327,  "pressao":"CRÍTICA","estado":"PA"},
    {"id":"TI-006","nome":"Trincheira Bacajá","lat":-3.8, "lon":-51.5,"area_ha":1650897, "pressao":"ALTA",   "estado":"PA"},
]

FRENTES_EXPANSAO = [
    {"nome":"Arco do Desmatamento PA/MT","lat":-8.0,"lon":-53.0,"vel_km_mes":4.7,"hurst":0.818,"dir":315,"cor":"#FF4444"},
    {"nome":"BR-163",                    "lat":-5.5,"lon":-55.2,"vel_km_mes":3.9,"hurst":0.801,"dir":0,  "cor":"#FF6B00"},
    {"nome":"BR-319",                    "lat":-7.0,"lon":-63.0,"vel_km_mes":5.3,"hurst":0.820,"dir":270,"cor":"#FF3366"},
    {"nome":"MATOPIBA",                  "lat":-6.5,"lon":-46.0,"vel_km_mes":2.1,"hurst":0.367,"dir":180,"cor":"#FFAA00"},
    {"nome":"Sul AM",                    "lat":-9.5,"lon":-64.0,"vel_km_mes":4.1,"hurst":0.790,"dir":315,"cor":"#FF8800"},
]

ARTIGOS_LEGAIS = {
    "ti_invasao":     "Art. 231 §2º CF/88 — são nulos os atos que visem à posse das terras indígenas. Crime imprescritível.",
    "associacao":     "Art. 288 CP — associação criminosa (3+ pessoas). Pena: 1-3 anos + multa.",
    "lavagem":        "Art. 1º Lei 9.613/98 — lavagem de dinheiro via imóvel rural.",
    "crime_ambiental":"Art. 50 Lei 9.605/98 — destruição de floresta. Pena: 1-3 anos.",
    "car_fraude":     "Art. 78-A Lei 12.651/2012 — declaração falsa no CAR. Art. 299 CP — falsidade ideológica.",
    "queimada_ti":    "Art. 231 CF/88 + Art. 41 Lei 9.605/98 — incêndio em TI. Crime federal.",
    "garimpo_ilegal": "Art. 2º Lei 7.805/89 — garimpo ilegal. Art. 55 Lei 9.605/98 — extração mineral sem autorização.",
    "grilagem":       "Art. 68 Lei 11.977/2009 — grilagem. Art. 171 CP — estelionato.",
}


# ══════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ══════════════════════════════════════════════════════════════════════

@dataclass
class ContextoEvento:
    """Contexto completo de um evento — tudo que a IA vai receber"""
    lat:              float
    lon:              float
    raio_km:          float
    timestamp:        str

    # Layer DETER
    alertas_deter:    List[Dict] = field(default_factory=list)

    # Layer CAR
    redes_car:        List[Dict] = field(default_factory=list)

    # Layer FIRMS (queimadas)
    focos_fogo:       List[Dict] = field(default_factory=list)

    # Layer HIDRO
    estacoes_hidro:   List[Dict] = field(default_factory=list)

    # Layer TI
    tis_proximas:     List[Dict] = field(default_factory=list)

    # Layer Frentes
    frentes_proximas: List[Dict] = field(default_factory=list)
    sandbox: bool = True
    camadas_indisponiveis: List[str] = field(default_factory=list)

    def to_prompt_json(self) -> str:
        """Serializa o contexto para o prompt da IA — formato legível e estruturado"""
        return json.dumps({
            "ponto_analise": {"lat": self.lat, "lon": self.lon, "raio_km": self.raio_km},
            "timestamp": self.timestamp,
            "sandbox": self.sandbox,
            "camadas_indisponiveis": self.camadas_indisponiveis,
            "layers": {
                "DETER": {
                    "descricao": "Registros simulados de desmatamento" if self.sandbox else "Alertas DETER persistidos no GAIA",
                    "n_alertas":  len(self.alertas_deter),
                    "dados":      self.alertas_deter,
                },
                "CAR": {
                    "descricao": "Exemplos simulados de redes CAR" if self.sandbox else "Redes CAR",
                    "n_redes":   len(self.redes_car),
                    "dados":     self.redes_car,
                },
                "FIRMS": {
                    "descricao": "Focos de calor simulados" if self.sandbox else "Focos de calor VIIRS/NASA",
                    "n_focos":   len(self.focos_fogo),
                    "dados":     self.focos_fogo[:20],  # limitar para o prompt
                },
                "HIDRO": {
                    "descricao": "Análise hidrológica ANA/HidroWeb — expoente de Hurst e distribuição",
                    "n_estacoes": len(self.estacoes_hidro),
                    "dados":     self.estacoes_hidro,
                },
                "TERRAS_INDIGENAS": {
                    "descricao": "Terras indígenas dentro do raio de análise",
                    "n_tis":    len(self.tis_proximas),
                    "dados":    self.tis_proximas,
                },
                "FRENTES_EXPANSAO": {
                    "descricao": "Frentes de expansão agropecuária com predição Hurst",
                    "n_frentes": len(self.frentes_proximas),
                    "dados":    self.frentes_proximas,
                },
            }
        }, ensure_ascii=False, indent=2)


@dataclass
class InvestigativeReport:
    """Relatório investigativo produzido pela IA"""
    id:                str
    gerado_em:         str
    lat:               float
    lon:               float
    raio_km:           float

    # Hipótese investigativa
    hipotese:          str
    probabilidade_pct: int        # 0-100
    nivel_urgencia:    str        # IMEDIATO / URGENTE / MONITORAR / BAIXO

    # Conexões inter-layer identificadas
    conexoes:          List[Dict]

    # Evidências específicas
    evidencias:        List[str]

    # Artigos legais aplicáveis
    artigos_legais:    List[str]

    # Recomendações de encaminhamento
    encaminhar_para:   List[str]

    # Raciocínio completo (auditável)
    raciocinio:        str

    # Limitações e incertezas declaradas pela IA
    incertezas:        List[str]

    # Dados de auditoria
    modelo_ia:         str
    contexto_hash:     str    # hash do contexto que gerou este relatório
    hash_relatorio:    str = ""
    sandbox:          bool = True
    camadas_indisponiveis: List[str] = field(default_factory=list)

    def __post_init__(self):
        rec = f"{self.id}|{self.hipotese}|{self.contexto_hash}"
        self.hash_relatorio = hashlib.sha256(rec.encode()).hexdigest()

    def to_dict(self) -> Dict:
        return asdict(self)

    def to_text(self) -> str:
        """Versão em texto do relatório analítico."""
        lines = [
            "╔══════════════════════════════════════════════════════════════════╗",
            "║    GAIA · RELATÓRIO INVESTIGATIVO INTER-LAYER · IA               ║",
            f"║    {self.gerado_em:<62}║",
            "╚══════════════════════════════════════════════════════════════════╝",
            "",
            f"  ID              : {self.id}",
            f"  Modo            : {'SIMULAÇÃO' if self.sandbox else 'dados observados'}",
            f"  Modelo          : {self.modelo_ia}",
            f"  Camadas indisponíveis: {', '.join(self.camadas_indisponiveis) or 'nenhuma'}",
            f"  Localização     : {self.lat:.4f}°, {self.lon:.4f}°",
            f"  Raio analisado  : {self.raio_km} km",
            f"  Hash relatório  : {self.hash_relatorio[:32]}",
            f"  Hash contexto   : {self.contexto_hash[:32]}",
            "",
            "━"*66,
            f"  HIPÓTESE INVESTIGATIVA",
            "━"*66,
            f"  {self.hipotese}",
            "",
            f"  Probabilidade   : {self.probabilidade_pct}%",
            f"  Urgência        : {self.nivel_urgencia}",
            "",
            "━"*66,
            "  CONEXÕES INTER-LAYER IDENTIFICADAS",
            "━"*66,
        ]
        for c in self.conexoes:
            lines.append(f"  [{c.get('layers','')}] {c.get('descricao','')}")
            lines.append(f"    Força: {c.get('forca','?')} — {c.get('evidencia','')}")

        lines += ["", "━"*66, "  EVIDÊNCIAS ESPECÍFICAS", "━"*66]
        for i, e in enumerate(self.evidencias, 1):
            lines.append(f"  {i}. {e}")

        lines += ["", "━"*66, "  BASE LEGAL", "━"*66]
        for a in self.artigos_legais:
            lines.append(f"  · {a}")

        lines += ["", "━"*66, "  ENCAMINHAR PARA", "━"*66]
        for e in self.encaminhar_para:
            lines.append(f"  → {e}")

        lines += ["", "━"*66, "  RACIOCÍNIO (AUDITÁVEL)", "━"*66, f"  {self.raciocinio}"]

        if self.incertezas:
            lines += ["", "━"*66, "  LIMITAÇÕES E INCERTEZAS DECLARADAS PELA IA", "━"*66]
            for inc in self.incertezas:
                lines.append(f"  ⚠ {inc}")

        lines += [
            "",
            "╔══════════════════════════════════════════════════════════════════╗",
            "║  AVISO: Este relatório é uma hipótese investigativa gerada por   ║",
            "║  IA. Requer validação humana antes de qualquer ação legal.       ║",
            "║  A decisão final é sempre do agente público responsável.         ║",
            "╚══════════════════════════════════════════════════════════════════╝",
        ]
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# CONTEXT ASSEMBLER
# ══════════════════════════════════════════════════════════════════════

def haversine(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * \
        math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(max(0, min(1, a))))


class ContextAssembler:
    """
    Monta contexto observado ou um cenário de demonstração para um raio.
    """

    def __init__(self, raio_km: float = 50):
        self.raio_km = raio_km

    def montar(self, lat: float, lon: float, *, sandbox: bool = True) -> ContextoEvento:
        ctx = ContextoEvento(
            lat=lat, lon=lon, raio_km=self.raio_km,
            timestamp=datetime.now().isoformat(), sandbox=sandbox,
        )

        if sandbox:
            ctx.tis_proximas = self._tis_proximas(lat, lon)
            ctx.frentes_proximas = self._frentes_proximas(lat, lon)
            ctx.alertas_deter = self._alertas_deter_demo(lat, lon)
            ctx.redes_car = self._redes_car(lat, lon)
            ctx.focos_fogo = self._focos_fogo(lat, lon)
            ctx.estacoes_hidro = self._estacoes_hidro(lat, lon)
        else:
            ctx.alertas_deter = self._alertas_deter_real(lat, lon)
            ctx.camadas_indisponiveis = ["CAR", "FIRMS", "HIDRO", "TERRAS_INDIGENAS", "FRENTES_EXPANSAO"]

        logger.info(
            f"ContextAssembler: lat={lat:.4f} lon={lon:.4f} raio={self.raio_km}km | "
            f"DETER={len(ctx.alertas_deter)} CAR={len(ctx.redes_car)} "
            f"FOGO={len(ctx.focos_fogo)} HIDRO={len(ctx.estacoes_hidro)} "
            f"TI={len(ctx.tis_proximas)} FRENTES={len(ctx.frentes_proximas)}"
        )
        return ctx

    def _tis_proximas(self, lat, lon) -> List[Dict]:
        result = []
        for ti in TERRAS_INDIGENAS:
            dist = haversine(lat, lon, ti["lat"], ti["lon"])
            if dist <= self.raio_km * 2:  # TIs numa faixa maior (impacto indireto)
                result.append({**ti, "dist_km": round(dist, 1), "fonte": "sandbox/referencia_aproximada"})
        return sorted(result, key=lambda x: x["dist_km"])

    def _frentes_proximas(self, lat, lon) -> List[Dict]:
        result = []
        for f in FRENTES_EXPANSAO:
            dist = haversine(lat, lon, f["lat"], f["lon"])
            if dist <= self.raio_km * 3:
                # Calcular se a frente está se aproximando deste ponto
                ang    = math.radians(f["dir"])
                vx     = math.cos(ang - math.pi/2)
                vy     = math.sin(ang - math.pi/2)
                dlat   = lat - f["lat"]
                dlon   = lon - f["lon"]
                # Produto escalar: positivo = frente se aproxima
                dot    = vx * dlon + vy * dlat
                aprox  = dot > 0
                # Tempo até chegar (meses)
                meses  = round(dist / f["vel_km_mes"], 1) if aprox else None
                result.append({
                    **f, "dist_km": round(dist, 1),
                    "se_aproxima": aprox,
                    "meses_ate_ponto": meses,
                    "persistente": f["hurst"] > 0.6,
                    "fonte": "sandbox/synthetic",
                })
        return sorted(result, key=lambda x: x["dist_km"])

    def _alertas_deter_real(self, lat, lon) -> List[Dict]:
        if __package__:
            from .database import db
        else:
            from database import db
        result = []
        for alerta in db.get_alerts_for_report(days=90, sandbox=False):
            if not (alerta.get("fonte") or "").upper().startswith("DETER"):
                continue
            dist = haversine(lat, lon, alerta["lat"], alerta["lon"])
            if dist <= self.raio_km:
                result.append({**alerta, "dist_km": round(dist, 1)})
        return sorted(result, key=lambda alerta: alerta["dist_km"])[:100]

    def _alertas_deter_demo(self, lat, lon) -> List[Dict]:
        """Seleciona os alertas do cenário de demonstração."""
        alertas_ref = [
            {"id":"ALT-2023-00001","lat":-4.5,"lon":-53.8,"area_ha":2840,"nivel":"CRITICO","estado":"PA","overlap_ti":"Kayapo","tipo":"grilagem_agro","score":0.91},
            {"id":"ALT-2023-00002","lat":-5.2,"lon":-55.0,"area_ha":1920,"nivel":"CRITICO","estado":"PA","overlap_ti":None,"tipo":"agro_ilegal","score":0.88},
            {"id":"ALT-2023-00003","lat":-8.0,"lon":-63.5,"area_ha":4200,"nivel":"CRITICO","estado":"AM","overlap_ti":"Uru-Eu-Wau-Wau","tipo":"garimpo_madeira","score":0.95},
            {"id":"ALT-2023-00004","lat":-3.8,"lon":-46.5,"area_ha":890, "nivel":"CRITICO","estado":"MA","overlap_ti":"Arariboia","tipo":"soja_ilegal","score":0.87},
            {"id":"ALT-2023-00005","lat":-6.5,"lon":-52.0,"area_ha":3100,"nivel":"ALTO",   "estado":"PA","overlap_ti":None,"tipo":"grilagem_agro","score":0.72},
            {"id":"ALT-2023-00006","lat":-2.8,"lon":-52.7,"area_ha":142, "nivel":"CRITICO","estado":"PA","overlap_ti":"Ituna/Itata","tipo":"agro_ilegal","score":0.93},
        ]
        result = []
        for a in alertas_ref:
            dist = haversine(lat, lon, float(a["lat"]), float(a["lon"]))
            if dist <= self.raio_km:
                result.append({**a, "dist_km": round(dist, 1), "fonte": "sandbox/synthetic"})
        return sorted(result, key=lambda x: x["dist_km"])

    def _redes_car(self, lat, lon) -> List[Dict]:
        """Busca redes CAR próximas"""
        redes_ref = [
            {"id":"REDE-CAR-001","lat":-4.5,"lon":-53.8,"n_imoveis":8, "area_ha":2840,"score":0.71,"anomalias":["sobreposicao","geometria_identica"]},
            {"id":"REDE-CAR-002","lat":-5.2,"lon":-55.0,"n_imoveis":6, "area_ha":1920,"score":0.68,"anomalias":["geometria_identica"]},
            {"id":"REDE-CAR-003","lat":-8.0,"lon":-63.5,"n_imoveis":12,"area_ha":4200,"score":0.82,"anomalias":["sobreposicao","fragmentacao","geometria_identica"]},
            {"id":"REDE-CAR-004","lat":-3.8,"lon":-46.5,"n_imoveis":4, "area_ha":890, "score":0.74,"anomalias":["sobreposicao","fragmentacao"]},
            {"id":"REDE-CAR-005","lat":-6.5,"lon":-52.0,"n_imoveis":7, "area_ha":3100,"score":0.65,"anomalias":["fragmentacao"]},
        ]
        result = []
        for r in redes_ref:
            dist = haversine(lat, lon, float(r["lat"]), float(r["lon"]))
            if dist <= self.raio_km:
                result.append({**r, "dist_km": round(dist, 1), "fonte": "sandbox/synthetic"})
        return sorted(result, key=lambda x: x.get("score", 0), reverse=True)

    def _focos_fogo(self, lat, lon) -> List[Dict]:
        """Focos de calor FIRMS próximos"""
        # Focos sintéticos calibrados com parâmetros reais
        rng   = np.random.default_rng(int(abs(lat*1000 + lon*100)))
        focos = []
        # Gerar focos ao redor do ponto de interesse
        for _ in range(30):
            dlat = rng.uniform(-self.raio_km/111, self.raio_km/111)
            dlon = rng.uniform(-self.raio_km/111, self.raio_km/111)
            frp  = float(rng.choice([
                rng.uniform(30, 150),    # baixo
                rng.uniform(200, 600),   # médio
                rng.uniform(700, 1200),  # alto
            ], p=[0.5, 0.35, 0.15]))
            focos.append({
                "lat": round(lat + dlat, 4),
                "lon": round(lon + dlon, 4),
                "frp_mw": round(frp, 1),
                "intensidade": "EXTREMO" if frp > 1000 else "ALTO" if frp > 500 else "MÉDIO" if frp > 150 else "BAIXO",
                "dist_km": round(haversine(lat, lon, lat+dlat, lon+dlon), 1),
                "fonte": "sandbox/synthetic",
            })
        # Focos dentro do raio, ordenados por FRP
        result = [f for f in focos if f["dist_km"] <= self.raio_km]
        return sorted(result, key=lambda x: x["frp_mw"], reverse=True)[:15]

    def _estacoes_hidro(self, lat, lon) -> List[Dict]:
        """Análise hidrológica das estações próximas"""
        result = []

        if HAS_HYDRO:
            for est in ESTACOES_ANA:
                dist = haversine(lat, lon, est["lat"], est["lon"])
                if dist <= self.raio_km * 5:
                    result.append({
                        "codigo": est["codigo"],
                        "nome":   est["nome"],
                        "rio":    est["rio"],
                        "lat":    est["lat"],
                        "lon":    est["lon"],
                        "dist_km": round(dist, 1),
                        "H_vazao":  0.76,
                        "H_demat":  0.67,
                        "delta_h":  0.09,
                        "mfdfa_dh": 0.38,
                        "regime":   "MULTIFRACTAL",
                        "dist_vencedora": "Normal (Gaussiana)",
                        "dist_alpha": 2.0,
                        "nivel_alerta": "CRITICO",
                        "tis": est.get("impacto_ti", []),
                        "fonte": "sandbox/synthetic",
                    })
        return sorted(result, key=lambda x: x["dist_km"])


# ══════════════════════════════════════════════════════════════════════
# SYSTEM PROMPT DA IA
# ══════════════════════════════════════════════════════════════════════

SYSTEM_PROMPT = """Você é o módulo de análise investigativa do GAIA (Geospatial Amazon Intelligence Architecture), sistema de monitoramento ambiental da Amazônia Legal desenvolvido pelo TheTRIBE.

Sua função é analisar dados de múltiplos layers geoespaciais e identificar conexões que sugiram crimes ambientais ou padrões de grilagem.

REGRAS ABSOLUTAS:
1. Baseie TODAS as conclusões exclusivamente nos dados fornecidos no contexto JSON. Nunca invente dados, coordenadas, áreas ou nomes que não estejam nos dados.
2. Declare explicitamente quando um dado é insuficiente para uma conclusão.
3. Separe claramente o que é EVIDÊNCIA (dado concreto) do que é HIPÓTESE (interpretação).
4. Se os layers não tiverem dados suficientes para uma hipótese sólida, diga isso.
5. Incertezas e limitações devem ser declaradas — nunca as omita.
6. Se uma camada estiver em camadas_indisponiveis, não infira ausência de eventos a partir dela nem proponha conexões que dependam dessa camada.

LAYERS DISPONÍVEIS:
- DETER: Alertas de desmatamento do INPE com área, tipo, score de risco
- CAR: Redes de grilagem detectadas no Cadastro Ambiental Rural com anomalias documentadas
- FIRMS: Focos de calor VIIRS/NASA com Fire Radiative Power (MW) — proxy de intensidade do fogo
- HIDRO: Análise hidrológica via expoente de Hurst e distribuição probabilística (Lévy vs Normal)
- TERRAS_INDIGENAS: TIs demarcadas com distância ao ponto de análise
- FRENTES_EXPANSAO: Frentes de expansão agropecuária com velocidade e expoente de Hurst preditivo

PADRÕES DE CRIME QUE VOCÊ DEVE IDENTIFICAR:
1. SUPRESSÃO COORDENADA: DETER + FIRMS na mesma área e período → fogo usado para suprimir vegetação
2. GRILAGEM DOCUMENTAL: CAR com sobreposição + geometria idêntica → múltiplos registros fraudulentos da mesma área
3. ENCURRALAMENTO DE TI: Frente persistente (Hurst > 0.6) se aproximando de TI + alertas DETER no entorno
4. IMPACTO HIDROLÓGICO: só discuta uma possível associação se houver séries comparáveis de vazão e de desmatamento da mesma bacia. Uma divergência entre os expoentes de Hurst não estabelece causalidade.
5. OPERAÇÃO INTEGRADA: Todos os padrões acima operando simultaneamente na mesma área → organização criminosa

FORMATO DE RESPOSTA — JSON ESTRITO:
{
  "hipotese": "descrição clara da hipótese investigativa em 2-3 frases",
  "probabilidade_pct": número de 0 a 100,
  "nivel_urgencia": "IMEDIATO | URGENTE | MONITORAR | BAIXO",
  "conexoes": [
    {
      "layers": "LAYER_A + LAYER_B",
      "descricao": "como esses dois layers se conectam neste caso",
      "forca": "FORTE | MODERADA | FRACA",
      "evidencia": "dado específico que suporta esta conexão"
    }
  ],
  "evidencias": ["lista de evidências concretas dos dados, com valores específicos"],
  "artigos_legais": ["artigos aplicáveis com texto"],
  "encaminhar_para": ["instituições com justificativa"],
  "raciocinio": "justificativa concisa e verificável com base nas evidências",
  "incertezas": ["limitações declaradas — o que falta para conclusão mais sólida"]
}

Responda APENAS com o JSON. Sem texto antes ou depois."""

REPORT_LIST_FIELDS = {
    "conexoes": dict,
    "evidencias": str,
    "artigos_legais": str,
    "encaminhar_para": str,
    "incertezas": str,
}
REPORT_PROPERTIES = {
    "hipotese": {"type": "string"},
    "probabilidade_pct": {"type": "integer", "minimum": 0, "maximum": 100},
    "nivel_urgencia": {"type": "string", "enum": ["IMEDIATO", "URGENTE", "MONITORAR", "BAIXO"]},
    "raciocinio": {"type": "string"},
    **{campo: {"type": "array", "items": {"type": "string"}}
       for campo, tipo in REPORT_LIST_FIELDS.items() if tipo is str},
    "conexoes": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "layers": {"type": "string"},
                "descricao": {"type": "string"},
                "forca": {"type": "string", "enum": ["FORTE", "MODERADA", "FRACA"]},
                "evidencia": {"type": "string"},
            },
            "required": ["layers", "descricao", "forca", "evidencia"],
        },
    },
}
REPORT_SCHEMA = {"type": "object", "properties": REPORT_PROPERTIES, "required": list(REPORT_PROPERTIES)}


# ══════════════════════════════════════════════════════════════════════
# ANÁLISE ENGINE
# ══════════════════════════════════════════════════════════════════════

class AnalysisEngine:
    """
    Engine principal de análise inter-layer com IA.
    """

    def __init__(self, api_key: Optional[str] = None):
        gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
        anthropic_key = (api_key or os.getenv("ANTHROPIC_API_KEY", "")).strip()
        self.provedor = os.getenv("GAIA_AI_PROVIDER", "").strip().lower()
        if not self.provedor:
            self.provedor = "anthropic" if api_key or (anthropic_key and not gemini_key) else "gemini"
        self.api_key = {"gemini": gemini_key, "anthropic": anthropic_key}.get(self.provedor, "")
        default_model = {"gemini": GEMINI_MODEL, "anthropic": ANTHROPIC_MODEL}.get(self.provedor, "")
        self.modelo = os.getenv("GAIA_AI_MODEL", "").strip() or default_model
        self._init_report_db()

    @property
    def disponivel(self) -> bool:
        return bool(self.api_key and (self.provedor == "gemini" or HAS_ANTHROPIC))

    def _init_report_db(self):
        with closing(sqlite3.connect(REPORT_DB_PATH)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS investigative_reports (
                    id              TEXT PRIMARY KEY,
                    gerado_em       TEXT,
                    lat             REAL,
                    lon             REAL,
                    raio_km         REAL,
                    hipotese        TEXT,
                    probabilidade   INTEGER,
                    nivel_urgencia  TEXT,
                    conexoes        TEXT,
                    evidencias      TEXT,
                    artigos_legais  TEXT,
                    encaminhar_para TEXT,
                    raciocinio      TEXT,
                    incertezas      TEXT,
                    modelo_ia       TEXT,
                    contexto_hash   TEXT,
                    hash_relatorio  TEXT,
                    status          TEXT DEFAULT 'pendente',
                    sandbox         INTEGER
                )
            """)
            colunas = {row[1] for row in conn.execute("PRAGMA table_info(investigative_reports)")}
            if "sandbox" not in colunas:
                conn.execute("ALTER TABLE investigative_reports ADD COLUMN sandbox INTEGER")

    def analisar_evento(
        self,
        lat: float,
        lon: float,
        raio_km: float = 50,
        sandbox: bool = False,
    ) -> InvestigativeReport:
        """
        Análise completa de um evento geoespacial.
        Monta o contexto das camadas e consulta o provedor configurado.
        """
        logger.info(f"AnalysisEngine: lat={lat:.4f} lon={lon:.4f} raio={raio_km}km")

        if not sandbox and not self.disponivel:
            raise AnaliseIndisponivel("Provedor de IA não configurado nesta instalação.")

        ctx = ContextAssembler(raio_km).montar(lat, lon, sandbox=sandbox)
        if not sandbox and not ctx.alertas_deter:
            raise AnaliseIndisponivel("Sem alertas DETER observados no raio nos últimos 90 dias.")

        # 2. Hash do contexto (para auditoria)
        ctx_str     = ctx.to_prompt_json()
        ctx_hash    = hashlib.sha256(ctx_str.encode()).hexdigest()[:32]
        report_id   = f"GAIA-AI-{uuid4().hex}"

        logger.info(f"  Contexto montado — hash: {ctx_hash}")
        logger.info(f"  Layers: {len(ctx.alertas_deter)} DETER, "
                    f"{len(ctx.redes_car)} CAR, {len(ctx.focos_fogo)} FOGO, "
                    f"{len(ctx.estacoes_hidro)} HIDRO, {len(ctx.tis_proximas)} TI")

        # 3. Gerar a análise
        if sandbox:
            logger.info("  Modo sandbox — usando análise heurística")
            resultado = self._analise_heuristica(ctx)
        else:
            logger.info("  Chamando %s/%s...", self.provedor, self.modelo)
            resultado = self._chamar_gemini(ctx_str) if self.provedor == "gemini" else self._chamar_claude(ctx_str)

        # 4. Montar relatório
        report = InvestigativeReport(
            id=report_id,
            gerado_em=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            lat=lat, lon=lon, raio_km=raio_km,
            hipotese=resultado.get("hipotese", ""),
            probabilidade_pct=int(resultado.get("probabilidade_pct", 0)),
            nivel_urgencia=resultado.get("nivel_urgencia", "MONITORAR"),
            conexoes=resultado.get("conexoes", []),
            evidencias=resultado.get("evidencias", []),
            artigos_legais=resultado.get("artigos_legais", []),
            encaminhar_para=resultado.get("encaminhar_para", []),
            raciocinio=resultado.get("raciocinio", ""),
            incertezas=resultado.get("incertezas", []) + (
                [f"Camadas sem observações integradas: {', '.join(ctx.camadas_indisponiveis)}."]
                if ctx.camadas_indisponiveis else []
            ),
            modelo_ia="heuristica-sandbox" if sandbox else self.modelo,
            contexto_hash=ctx_hash,
            sandbox=sandbox,
            camadas_indisponiveis=ctx.camadas_indisponiveis,
        )

        if not sandbox:
            self._salvar_report(report)

        logger.info(f"  Relatório gerado: {report.id} | urgência: {report.nivel_urgencia}")
        return report

    def _chamar_gemini(self, ctx_json: str) -> Dict:
        try:
            response = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{self.modelo}:generateContent",
                headers={"x-goog-api-key": self.api_key},
                json={
                    "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                    "contents": [{"role": "user", "parts": [{"text": ctx_json}]}],
                    "generationConfig": {
                        "maxOutputTokens": MAX_OUTPUT_TOKENS,
                        "responseMimeType": "application/json",
                        "responseJsonSchema": REPORT_SCHEMA,
                    },
                },
                timeout=(5, 45),
                allow_redirects=False,
            )
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("Resposta HTTP inesperada")
            candidate = response.json()["candidates"][0]
            if candidate.get("finishReason") != "STOP":
                raise ValueError("Geração incompleta")
            raw = "".join(
                part.get("text", "") for part in candidate["content"]["parts"] if not part.get("thought")
            )
            resultado = json.loads(raw)
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            logger.warning("Falha na resposta Gemini (%s).", type(exc).__name__)
            raise RespostaIAInvalida("Resposta do provedor de IA indisponível ou inválida.") from exc
        if not isinstance(resultado, dict) or not REPORT_PROPERTIES.keys() <= resultado.keys():
            raise RespostaIAInvalida("O provedor de IA devolveu um relatório incompleto.")
        self._validar_relatorio(resultado)
        if (resultado["nivel_urgencia"] not in REPORT_PROPERTIES["nivel_urgencia"]["enum"]
                or not isinstance(resultado["raciocinio"], str)):
            raise RespostaIAInvalida("O provedor de IA devolveu campos inválidos.")
        return resultado

    def _chamar_claude(self, ctx_json: str) -> Dict:
        """Chama a API Claude com o contexto montado"""
        try:
            with anthropic.Anthropic(api_key=self.api_key, timeout=45.0, max_retries=1) as client:
                message = client.messages.create(
                    model=self.modelo,
                    max_tokens=MAX_OUTPUT_TOKENS,
                    system=SYSTEM_PROMPT,
                    messages=[
                        {
                            "role": "user",
                            "content": (
                                "Analise os dados GAIA abaixo e produza o relatório investigativo JSON.\n\n"
                                f"CONTEXTO DOS LAYERS:\n{ctx_json}\n\n"
                                "Responda APENAS com o JSON estruturado conforme as instruções."
                            )
                        }
                    ],
                )
            raw = "".join(bloco.text for bloco in message.content if bloco.type == "text").strip()
            if raw.startswith("```"):
                raw = raw.split("```", 2)[1].removeprefix("json").strip()
            resultado = json.loads(raw)
        except (ValueError, anthropic.APIError) as exc:
            logger.warning("Falha na resposta Anthropic (%s).", type(exc).__name__)
            raise RespostaIAInvalida("Resposta do provedor de IA indisponível ou inválida.") from exc

        return self._validar_relatorio(resultado)

    @staticmethod
    def _validar_relatorio(resultado: Dict) -> Dict:
        if not isinstance(resultado, dict) or not isinstance(resultado.get("hipotese"), str):
            raise RespostaIAInvalida("O provedor de IA devolveu um relatório incompleto.")
        probabilidade = resultado.get("probabilidade_pct")
        if type(probabilidade) not in (int, float) or not 0 <= probabilidade <= 100:
            raise RespostaIAInvalida("O provedor de IA devolveu uma pontuação inválida.")
        for campo, tipo in REPORT_LIST_FIELDS.items():
            valores = resultado.get(campo, [])
            if not isinstance(valores, list) or any(not isinstance(valor, tipo) for valor in valores):
                raise RespostaIAInvalida("O provedor de IA devolveu campos inválidos.")
        return resultado

    def _analise_heuristica(self, ctx: ContextoEvento) -> Dict:
        """
        Análise heurística para o ambiente de demonstração.
        Usa regras determinísticas baseadas nos dados dos layers.
        NÃO é um substituto para a análise IA — é apenas para testes.
        """
        evidencias = []
        artigos    = []
        conexoes   = []
        urgencia   = "BAIXO"
        prob       = 20

        ti_proxima = ctx.tis_proximas[0]["nome"] if ctx.tis_proximas else None
        n_alertas  = len(ctx.alertas_deter)
        n_redes    = len(ctx.redes_car)
        n_focos    = len(ctx.focos_fogo)
        hidro_alerta = any(e.get("nivel_alerta") in ("CRITICO","ALTERADO")
                           for e in ctx.estacoes_hidro)
        frente_aprox = any(f.get("se_aproxima") and f.get("persistente")
                           for f in ctx.frentes_proximas)

        # Regra 1: DETER + CAR + FOGO = operação coordenada
        if n_alertas >= 1 and n_redes >= 1 and n_focos >= 3:
            evidencias.append(
                f"{n_alertas} alertas DETER + {n_redes} redes CAR + {n_focos} focos FIRMS "
                f"no mesmo raio de {ctx.raio_km}km"
            )
            conexoes.append({
                "layers": "DETER + CAR + FIRMS",
                "descricao": "Desmatamento documentado + grilagem documental + supressão por fogo",
                "forca": "FORTE",
                "evidencia": f"Três layers convergentes no raio de {ctx.raio_km}km",
            })
            artigos += [ARTIGOS_LEGAIS["grilagem"], ARTIGOS_LEGAIS["crime_ambiental"]]
            prob    += 30
            urgencia = "URGENTE"

        # Regra 2: TI próxima eleva urgência
        if ti_proxima and ctx.tis_proximas[0]["dist_km"] < 50:
            evidencias.append(
                f"TI {ti_proxima} a {ctx.tis_proximas[0]['dist_km']}km — "
                f"pressão: {ctx.tis_proximas[0]['pressao']}"
            )
            artigos += [ARTIGOS_LEGAIS["ti_invasao"]]
            prob    += 20
            urgencia = "IMEDIATO" if urgencia == "URGENTE" else "URGENTE"
            conexoes.append({
                "layers": "DETER + TERRAS_INDIGENAS",
                "descricao": f"Alertas a {ctx.tis_proximas[0]['dist_km']}km da TI {ti_proxima}",
                "forca": "FORTE",
                "evidencia": f"Distância: {ctx.tis_proximas[0]['dist_km']}km",
            })

        # Regra 3: Frente persistente se aproximando
        if frente_aprox:
            frente = next(f for f in ctx.frentes_proximas
                          if f.get("se_aproxima") and f.get("persistente"))
            evidencias.append(
                f"Frente '{frente['nome']}' se aproximando — Hurst={frente['hurst']} "
                f"(persistente), chegada em {frente.get('meses_ate_ponto','?')} meses"
            )
            artigos += [ARTIGOS_LEGAIS["associacao"]]
            prob    += 10
            conexoes.append({
                "layers": "FRENTES_EXPANSAO + DETER",
                "descricao": "Frente persistente convergindo com alertas DETER",
                "forca": "MODERADA",
                "evidencia": f"H={frente['hurst']} > 0.6 confirma persistência direcional",
            })

        # Regra 4: Impacto hidrológico
        if hidro_alerta:
            est = next(e for e in ctx.estacoes_hidro
                       if e.get("nivel_alerta") in ("CRITICO","ALTERADO"))
            evidencias.append(
                f"Estação {est.get('nome','?')}: H_vazao={est.get('H_vazao','?')} "
                f"diverge de H_demat={est.get('H_demat','?')} — regime hidrológico alterado"
            )
            conexoes.append({
                "layers": "HIDRO + DETER",
                "descricao": "Desmatamento já alterou o regime hidrológico da sub-bacia",
                "forca": "MODERADA",
                "evidencia": f"delta_H={est.get('delta_h','?')} | {est.get('regime','?')}",
            })
            prob += 10

        hipotese = (
            f"Possível operação coordenada de supressão vegetal e grilagem documental "
            f"na área ({ctx.lat:.3f}°, {ctx.lon:.3f}°), "
            f"{'dentro da área de influência da TI ' + ti_proxima if ti_proxima else 'sem TI no raio imediato'}. "
            f"{'Frente de expansão persistente convergindo.' if frente_aprox else ''}"
        )

        encaminhar = ["IBAMA — fiscalização de campo"]
        if ti_proxima and ctx.tis_proximas[0]["dist_km"] < 30:
            encaminhar = ["MPF — ação civil pública (Art. 231 CF/88)", "FUNAI — proteção territorial", "PF — inquérito policial federal"] + encaminhar
        if n_redes >= 2:
            encaminhar.append("SFB — auditoria do CAR nos imóveis identificados")

        return {
            "hipotese": hipotese,
            "probabilidade_pct": min(prob, 95),
            "nivel_urgencia": urgencia,
            "conexoes": conexoes,
            "evidencias": evidencias,
            "artigos_legais": list(set(artigos)),
            "encaminhar_para": encaminhar,
            "raciocinio": (
                "ANÁLISE HEURÍSTICA DE DEMONSTRAÇÃO. "
                "Regras aplicadas: convergência de layers DETER+CAR+FIRMS, "
                "proximidade de TI, frentes persistentes (Hurst > 0.6), "
                "divergência hidrológica. "
                "Para análise completa configure GEMINI_API_KEY."
            ),
            "incertezas": [
                "As conclusões da análise heurística são preliminares.",
                "Dados de focos FIRMS são sintéticos neste ambiente.",
                "Thresholds de alerta hidrológico não calibrados com dados reais.",
            ],
        }

    def _salvar_report(self, report: InvestigativeReport):
        with closing(sqlite3.connect(REPORT_DB_PATH)) as conn, conn:
            conn.execute("""
                INSERT INTO investigative_reports
                (id, gerado_em, lat, lon, raio_km, hipotese, probabilidade,
                 nivel_urgencia, conexoes, evidencias, artigos_legais,
                 encaminhar_para, raciocinio, incertezas, modelo_ia,
                 contexto_hash, hash_relatorio, sandbox)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                report.id, report.gerado_em, report.lat, report.lon, report.raio_km,
                report.hipotese, report.probabilidade_pct, report.nivel_urgencia,
                json.dumps(report.conexoes, ensure_ascii=False),
                json.dumps(report.evidencias, ensure_ascii=False),
                json.dumps(report.artigos_legais, ensure_ascii=False),
                json.dumps(report.encaminhar_para, ensure_ascii=False),
                report.raciocinio,
                json.dumps(report.incertezas, ensure_ascii=False),
                report.modelo_ia, report.contexto_hash, report.hash_relatorio, report.sandbox,
            ))


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    try:
        from fastapi import Query as FQ, HTTPException
        from fastapi.responses import PlainTextResponse

        engine = AnalysisEngine()

        def analisar(lat: float, lon: float, raio_km: float, sandbox: bool):
            try:
                return engine.analisar_evento(lat, lon, raio_km, sandbox=sandbox)
            except AnaliseIndisponivel as exc:
                raise HTTPException(503, str(exc)) from exc
            except RespostaIAInvalida as exc:
                raise HTTPException(502, str(exc)) from exc

        @app.post("/api/ai/analisar")
        def ai_analisar(
            lat:     float = FQ(..., ge=-90, le=90),
            lon:     float = FQ(..., ge=-180, le=180),
            raio_km: float = FQ(50.0, gt=0, le=500),
            sandbox: bool  = FQ(True, description="Usar dados de demonstração"),
        ):
            """
            Análise inter-layer com o provedor de IA configurado.
            Conecta DETER + CAR + FIRMS + HIDRO + TI + Frentes e produz hipótese investigativa.
            """
            return analisar(lat, lon, raio_km, sandbox).to_dict()

        @app.post("/api/ai/analisar/report", response_class=PlainTextResponse)
        def ai_analisar_report(
            lat:     float = FQ(..., ge=-90, le=90),
            lon:     float = FQ(..., ge=-180, le=180),
            raio_km: float = FQ(50.0, gt=0, le=500),
            sandbox: bool  = FQ(True),
        ):
            """Relatório investigativo em texto."""
            return analisar(lat, lon, raio_km, sandbox).to_text()

        @app.get("/api/ai/reports")
        def ai_reports(limit: int = FQ(20, ge=1, le=500)):
            """Lista relatórios investigativos gerados"""
            with closing(sqlite3.connect(REPORT_DB_PATH)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute("""
                    SELECT id, gerado_em, lat, lon, hipotese,
                           probabilidade, nivel_urgencia, hash_relatorio, sandbox
                    FROM investigative_reports
                    ORDER BY gerado_em DESC LIMIT ?
                """, (limit,)).fetchall()
            return {"reports": [
                {**dict(row), "sandbox": bool(row["sandbox"]) if row["sandbox"] is not None else None}
                for row in rows
            ]}

        logger.info("AnalysisAI: endpoints em /api/ai/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    os.environ.setdefault("ENV", "local")
    os.environ.setdefault("SQLITE_PATH", ":memory:")

    print("="*66)
    print("GAIA · AnalysisAI · Raciocínio Inter-Layer")
    print("="*66)

    # Verificar API key
    engine = AnalysisEngine()
    sandbox = not engine.disponivel

    if sandbox:
        print("\n⚠ Provedor de IA indisponível — modo heurístico")
        print("  Configure GEMINI_API_KEY para habilitar a análise real.")
    else:
        print(f"\n✅ Provedor configurado — {engine.provedor}/{engine.modelo}")

    print("\nTestando análise em 3 pontos críticos da Amazônia...\n")

    pontos = [
        {"lat": -8.0, "lon": -53.0, "desc": "Arco do Desmatamento PA/MT"},
        {"lat": -3.8, "lon": -46.5, "desc": "Arariboia TI — MA"},
        {"lat": -7.0, "lon": -63.0, "desc": "BR-319 — AM/RO"},
    ]

    for pt in pontos:
        print(f"\n{'─'*60}")
        print(f"  Analisando: {pt['desc']} ({pt['lat']:.1f}°, {pt['lon']:.1f}°)")
        print(f"{'─'*60}")
        try:
            report = engine.analisar_evento(
                lat=pt["lat"], lon=pt["lon"],
                raio_km=60, sandbox=sandbox,
            )
            print(report.to_text())
        except Exception as e:
            print(f"  ERRO: {e}")
            import traceback; traceback.print_exc()
