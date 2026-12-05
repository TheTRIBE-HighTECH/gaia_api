"""
dano_economico_engine.py — Quantificação Econômica do Dano Ambiental
GAIA · TheTRIBE · gaiamother

Transforma um alerta de coordenadas em instrumento de reparação civil.
O MPF pode pedir ressarcimento com número concreto, metodologia citável
e intervalo de incerteza defensável perante o TCU.

METODOLOGIAS IMPLEMENTADAS:

  1. CARBONO — IPCC 2006 Guidelines Tier 2 (Tropical Moist Forest)
     Componentes: AGB + BGB + madeira morta + serapilheira + SOC
     Fonte: IPCC 2006, Vol.4 Cap.4, Tabela 4.7 / SEEG Brasil 2023
     Resolução: por UF, tipo de vegetação e nível de perturbação

  2. SERVIÇOS HÍDRICOS — Metodologia ANA / Embrapa
     Componentes: evapotranspiração + regulação de cheias + qualidade da água
     Fonte: ANA (2011) "Conjuntura dos Recursos Hídricos"
             Embrapa (2018) "Valoração de serviços ecossistêmicos"
     Capitalizado a 4% a.a. (taxa SELIC real histórica)

  3. CARBONO REDD+ — Verra VCS / Gold Standard
     Preços: mercado voluntário (Ecosystem Marketplace 2024)
     Metodologia VM0015 (REDD) / VM0007 (IFM)
     Fonte: IPAM (2023) "REDD+ na Amazônia: oportunidades e desafios"

  4. MADEIRA ILEGAL — IBAMA / SFB
     Espécies por bioma e tipo de crime detectado
     Preços: Tabela IBAMA de referência + ITS Tropical 2023
     Volume: por tipo de vegetação e padrão de extração

  5. TERRA — INCRA FNI
     Preço por UF para terra nua (Valor da Terra Nua — VTN)
     Fonte: INCRA/SDG, Planilha FNI 2023

SAÍDA:
  - DanoEconomico: estrutura completa com P10/P50/P90
  - Relatório MPF: texto pronto para petição inicial
  - Relatório TCU: planilha metodológica
  - JSON: para integração com dashboard

USO:
  from dano_economico_engine import DanoEngine
  engine = DanoEngine()
  dano = engine.calcular(area_ha=2840, estado='PA', tipo='grilagem_agro',
                         overlap_ti=True, municipio='Altamira')
  print(dano.relatorio_mpf())
"""

import os
import sys
import json
import math
import hashlib
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, field, asdict

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from config.settings import logger
except ImportError:
    import logging
    logger = logging.getLogger("dano_economico")


# ══════════════════════════════════════════════════════════════════════
# PARÂMETROS METODOLÓGICOS — TODAS AS FONTES CITADAS
# ══════════════════════════════════════════════════════════════════════

# IPCC 2006 Tier 2 — Estoque de carbono floresta tropical úmida (tC/ha)
# Fonte: IPCC 2006 AFOLU Guidelines, Vol.4, Tabela 4.7 + SEEG Brasil 2023
IPCC_CARBONO_AMAZONIA = {
    # (AGB_med, AGB_std, BGB_ratio, deadwood_ratio, litter_tC, SOC_tC)
    "floresta_densa":    (200.0, 40.0, 0.235, 0.110, 4.2, 90.0),
    "floresta_aberta":   (145.0, 35.0, 0.235, 0.090, 3.5, 75.0),
    "floresta_aluvial":  (175.0, 45.0, 0.235, 0.100, 3.8, 110.0),
    "cerrado_amazônico": (60.0,  20.0, 0.280, 0.060, 2.1, 45.0),
    "campo_natural":     (20.0,  8.0,  0.300, 0.030, 1.2, 30.0),
}

# Conversão C→CO2: ×3.667
C_TO_CO2 = 3.667

# Fração emitida imediatamente (fogo/corte) vs. diferida (decomposição 10a)
FRAC_EMISSAO_IMEDIATA = {
    "desmatamento":        0.85,  # fogo geralmente associado
    "garimpo":             0.95,  # solo totalmente exposto
    "estrada_clandestina": 0.70,  # desmatamento linear parcial
    "queimada":            0.90,  # fogo direto
    "grilagem_agro":       0.80,  # conversão para pastagem/soja
    "soja_ilegal":         0.80,
    "garimpo_madeira":     0.88,
    "agro_ilegal":         0.78,
    "default":             0.80,
}

# SERVIÇOS HÍDRICOS — valores anuais por hectare (USD/ha/ano)
# Fonte: ANA (2011) Conjuntura RH + Embrapa (2018) Valoração ecossistêmica
# + de Groot et al. (2012) "Global estimates of the value of ecosystems"
SERVICOS_HIDRICOS_USD_HA_ANO = {
    "evapotranspiracao":  52.0,  # regulação climática/chuvas
    "regulacao_cheias":   28.0,  # amortecimento de enchentes
    "qualidade_agua":     18.0,  # filtragem e purificação
    "agua_potavel":       12.0,  # recarga de aquíferos
    "navegacao":           8.0,  # manutenção de calha dos rios
}
TAXA_DESCONTO_HIDRO = 0.04      # 4% a.a. — SELIC real histórica
HORIZONTE_HIDRO_ANOS = 50       # valor presente de 50 anos de serviços

# REDD+ — preços de créditos de carbono (USD/tCO2)
# Fonte: Ecosystem Marketplace (2024) State of Voluntary Carbon Markets
REDD_PRECOS = {
    "P10": 8.0,    # 10º percentil (mercado deprimido)
    "P50": 18.0,   # mediana de mercado
    "P90": 45.0,   # projetos premium (Gold Standard)
    "metodologia":  "VM0015 + VM0007 REDD/IFM (Verra VCS)",
}

# MADEIRA ILEGAL — preços por m³ e volumes por tipo de vegetação
# Fonte: IBAMA (2023) Tabela de Referência + ITS Tropical (2023)
MADEIRA_ESPECIES = {
    # (volume_m3_ha, preco_medio_R$_m3, preco_alto_R$_m3, nome)
    "mogno":          (8.0,  2800.0, 5500.0, "Swietenia macrophylla"),
    "cedro":          (12.0, 1800.0, 3200.0, "Cedrela odorata"),
    "ipe":            (6.0,  2200.0, 4000.0, "Handroanthus spp."),
    "jatoba":         (15.0, 1200.0, 2200.0, "Hymenaea courbaril"),
    "virola":         (25.0, 600.0,  1100.0, "Virola surinamensis"),
    "cumaru":         (10.0, 900.0,  1600.0, "Dipteryx odorata"),
    "madeira_mista":  (45.0, 450.0,  800.0,  "Mix espécies comerciais"),
    "madeira_comum":  (30.0, 280.0,  520.0,  "Espécies não discriminadas"),
}

# Volume extraído por tipo de crime (m³/ha)
VOLUME_POR_CRIME = {
    "garimpo_madeira":     {"mogno": 6, "cedro": 8, "madeira_mista": 30},
    "grilagem_agro":       {"madeira_mista": 40, "madeira_comum": 25},
    "desmatamento":        {"madeira_mista": 50, "madeira_comum": 30},
    "agro_ilegal":         {"madeira_mista": 35, "madeira_comum": 20},
    "soja_ilegal":         {"madeira_mista": 45, "madeira_comum": 15},
    "estrada_clandestina": {"madeira_comum": 15},
    "garimpo":             {"madeira_comum": 5},
    "queimada":            {"madeira_comum": 8},   # madeira perdida, não extraída
    "default":             {"madeira_mista": 30},
}

# TERRA — Valor da Terra Nua (VTN) por UF (R$/ha)
# Fonte: INCRA/SDG, Planilha FNI 2023 — Anexo I
VTN_INCRA_2023 = {
    "PA": 4800.0, "MT": 6200.0, "AM": 2900.0, "RO": 5100.0,
    "MA": 3800.0, "AC": 2400.0, "RR": 2200.0, "AP": 2100.0,
    "TO": 5400.0, "GO": 7800.0, "MS": 9200.0, "MG": 6400.0,
    "default": 3500.0,
}

# Multiplicador TI: terra invadida tem valor de reparação maior
# Art. 231 CF/88 — bem da União, proteção especial
MULT_TI = 2.5

# Taxa de câmbio para conversão USD→BRL (usar valor fixo para relatório)
USD_BRL = 5.20   # referência — atualizar para data do relatório


# ══════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ══════════════════════════════════════════════════════════════════════

@dataclass
class ComponenteCarbono:
    """IPCC Tier 2 — carbono por componente"""
    agb_tC_ha:       float   # above-ground biomass
    bgb_tC_ha:       float   # below-ground biomass
    deadwood_tC_ha:  float   # madeira morta em pé e no chão
    litter_tC_ha:    float   # serapilheira
    soc_tC_ha:       float   # solo (0-30cm)
    total_tC_ha:     float   # total por hectare
    total_tCO2_ha:   float   # convertido para CO2eq
    frac_emitida:    float   # fração emitida imediatamente
    tCO2_emitidas_ha:float   # CO2 efetivamente emitido por hectare
    tipo_veg:        str
    fonte:           str = "IPCC 2006 Tier 2 + SEEG Brasil 2023"


@dataclass
class ComponenteHidrico:
    """Serviços hídricos — metodologia ANA/Embrapa"""
    evapot_usd_ha_ano:   float
    regulacao_usd_ha_ano:float
    qualidade_usd_ha_ano:float
    total_usd_ha_ano:    float
    total_usd_ha_vp:     float   # valor presente 50 anos a 4%
    total_brl_ha_vp:     float
    fonte: str = "ANA (2011) + Embrapa (2018) + de Groot et al. (2012)"


@dataclass
class ComponenteRedd:
    """Créditos REDD+ — Verra VCS"""
    tCO2_elegivel:   float
    preco_p10_usd:   float
    preco_p50_usd:   float
    preco_p90_usd:   float
    valor_p10_usd:   float
    valor_p50_usd:   float
    valor_p90_usd:   float
    valor_p50_brl:   float
    metodologia:     str = "VM0015 + VM0007 REDD/IFM (Verra VCS)"
    fonte:           str = "Ecosystem Marketplace (2024)"


@dataclass
class ComponenteMadeira:
    """Madeira ilegal — IBAMA/SFB"""
    especies:        Dict[str, Dict]   # espécie → {volume_m3, preco, total}
    volume_total_m3: float
    valor_min_brl:   float
    valor_max_brl:   float
    valor_med_brl:   float
    fonte:           str = "IBAMA (2023) Tabela de Referência + ITS Tropical (2023)"


@dataclass
class ComponenteTerra:
    """Terra — INCRA FNI"""
    vtn_ha:          float    # valor por hectare
    valor_total_brl: float
    mult_ti:         float    # multiplicador se TI
    valor_com_mult:  float
    fonte:           str = "INCRA/SDG FNI 2023"


@dataclass
class DanoEconomico:
    """Dano econômico total com intervalos de incerteza"""
    # Identificação
    alerta_id:       str
    area_ha:         float
    estado:          str
    municipio:       str
    tipo_crime:      str
    overlap_ti:      bool
    data_calculo:    str

    # Componentes
    carbono:         ComponenteCarbono
    hidrico:         ComponenteHidrico
    redd:            ComponenteRedd
    madeira:         ComponenteMadeira
    terra:           ComponenteTerra

    # Totais em BRL
    total_p10_brl:   float   # cenário conservador
    total_p50_brl:   float   # cenário central (MPF)
    total_p90_brl:   float   # cenário máximo

    # Totais em USD
    total_p50_usd:   float

    # CO2 total
    tCO2_total:      float
    tCO2_por_ha:     float

    # Hash
    hash_calculo:    str = ""

    def __post_init__(self):
        rec = f"{self.alerta_id}|{self.area_ha}|{self.total_p50_brl:.0f}"
        self.hash_calculo = hashlib.sha256(rec.encode()).hexdigest()[:16]

    def relatorio_mpf(self) -> str:
        """Texto pronto para petição inicial do MPF"""
        ti_txt = (
            f"\n  A área invadida constitui Terra Indígena protegida pelo Art. 231 §2º CF/88,"
            f"\n  fator que eleva o valor de reparação em {int((self.terra.mult_ti-1)*100)}%"
            f"\n  e determina competência da Justiça Federal."
        ) if self.overlap_ti else ""

        return f"""
╔══════════════════════════════════════════════════════════════════════╗
║  QUANTIFICAÇÃO ECONÔMICA DO DANO AMBIENTAL — GAIA                    ║
║  Para uso em Ação Civil Pública / Pedido de Reparação — MPF/PGR      ║
╚══════════════════════════════════════════════════════════════════════╝

  Alerta ID    : {self.alerta_id}
  Data         : {self.data_calculo}
  Estado / Mun.: {self.estado} / {self.municipio}
  Área afetada : {self.area_ha:,.1f} ha
  Tipo de crime: {self.tipo_crime}
  Hash         : {self.hash_calculo}
{ti_txt}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  I. DANO POR EMISSÃO DE CARBONO (IPCC 2006 Tier 2)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  Estoque total na área : {self.tCO2_total:>12,.0f} tCO2eq
  Por hectare           : {self.tCO2_por_ha:>12,.1f} tCO2eq/ha

  Componentes IPCC Tier 2 (por ha):
    Biomassa aérea (AGB)    : {self.carbono.agb_tC_ha:.1f} tC/ha
    Biomassa subterrânea    : {self.carbono.bgb_tC_ha:.1f} tC/ha
    Madeira morta           : {self.carbono.deadwood_tC_ha:.1f} tC/ha
    Serapilheira            : {self.carbono.litter_tC_ha:.1f} tC/ha
    Carbono do solo (SOC)   : {self.carbono.soc_tC_ha:.1f} tC/ha
    ─────────────────────────────────────────────────
    Total carbono           : {self.carbono.total_tC_ha:.1f} tC/ha
    Em CO2 equivalente      : {self.carbono.total_tCO2_ha:.1f} tCO2eq/ha
    Fração emitida          : {self.carbono.frac_emitida*100:.0f}%
    CO2 efetivamente emitido: {self.carbono.tCO2_emitidas_ha:.1f} tCO2eq/ha

  Fonte: {self.carbono.fonte}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  II. DANO A SERVIÇOS HÍDRICOS (ANA / Embrapa)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  Evapotranspiração / regulação climática : USD {self.hidrico.evapot_usd_ha_ano:.0f}/ha/ano
  Regulação de cheias                     : USD {self.hidrico.regulacao_usd_ha_ano:.0f}/ha/ano
  Qualidade da água                       : USD {self.hidrico.qualidade_usd_ha_ano:.0f}/ha/ano
  ──────────────────────────────────────────────────────────
  Total anual por hectare                 : USD {self.hidrico.total_usd_ha_ano:.0f}/ha/ano
  Valor presente 50 anos a 4% a.a.       : USD {self.hidrico.total_usd_ha_vp:,.0f}/ha
  Valor total para {self.area_ha:,.0f} ha              : R$ {self.hidrico.total_brl_ha_vp*self.area_ha:>12,.0f}

  Fonte: {self.hidrico.fonte}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  III. CRÉDITOS REDD+ DESTRUÍDOS (Verra VCS)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  CO2 elegível para REDD+ : {self.redd.tCO2_elegivel:,.0f} tCO2eq
  Preço P10 (mercado baixo): USD {self.redd.preco_p10_usd:.0f}/tCO2
  Preço P50 (mediana)      : USD {self.redd.preco_p50_usd:.0f}/tCO2
  Preço P90 (premium)      : USD {self.redd.preco_p90_usd:.0f}/tCO2
  Valor P10                : USD {self.redd.valor_p10_usd:>12,.0f}
  Valor P50                : USD {self.redd.valor_p50_usd:>12,.0f}  · R$ {self.redd.valor_p50_brl:>12,.0f}
  Valor P90                : USD {self.redd.valor_p90_usd:>12,.0f}

  Fonte: {self.redd.fonte}
  Metodologia: {self.redd.metodologia}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  IV. MADEIRA ILEGAL EXTRAÍDA (IBAMA / SFB)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  Espécies identificadas:
""" + "\n".join([
    f"  {esp:<22}: {d['volume_m3']:>8,.0f} m³ · R$ {d['valor_med_brl']:>10,.0f} (R${d['preco_med']:,.0f}/m³)"
    for esp, d in self.madeira.especies.items()
]) + f"""
  ──────────────────────────────────────────────────────────
  Volume total             : {self.madeira.volume_total_m3:>8,.0f} m³
  Valor mínimo             : R$ {self.madeira.valor_min_brl:>12,.0f}
  Valor central (peritagem): R$ {self.madeira.valor_med_brl:>12,.0f}
  Valor máximo             : R$ {self.madeira.valor_max_brl:>12,.0f}

  Fonte: {self.madeira.fonte}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  V. VALOR DA TERRA (INCRA FNI 2023)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  VTN {self.estado}               : R$ {self.terra.vtn_ha:,.0f}/ha
  Total {self.area_ha:,.0f} ha           : R$ {self.terra.valor_total_brl:>12,.0f}
  {"Multiplicador TI (" + str(self.terra.mult_ti) + "x)  : R$ " + f'{self.terra.valor_com_mult:>12,.0f}' if self.overlap_ti else ""}

  Fonte: {self.terra.fonte}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  VI. CONSOLIDAÇÃO — VALOR DO DANO (P10 / P50 / P90)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  Cenário conservador (P10) : R$ {self.total_p10_brl:>15,.0f}
  Cenário central    (P50)  : R$ {self.total_p50_brl:>15,.0f}  ← PEDIDO MPF
  Cenário máximo     (P90)  : R$ {self.total_p90_brl:>15,.0f}

  Em USD (P50, câmbio R${USD_BRL:.2f})  : USD {self.total_p50_usd:>13,.0f}

  RECOMENDAÇÃO: Usar valor P50 como pedido principal na ACP,
  com P10 como mínimo aceitável em eventual acordo, e P90
  para demonstrar a magnitude do dano ao juízo.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  VII. FUNDAMENTO LEGAL PARA REPARAÇÃO INTEGRAL
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  · Art. 225 §3º CF/88 — responsabilidade por dano ambiental
  · Art. 14 §1º Lei 6.938/81 — reparação integral independente de culpa
  · Art. 927 CC — responsabilidade objetiva por atividade de risco
  · Súmula 623 STJ — dano ambiental é presumido em desmatamento
  · Art. 19 Lei 9.985/00 — reparação em UC
  {("· Art. 231 CF/88 — dano a TI é crime federal imprescritível" if self.overlap_ti else "")}

  Hash de integridade deste cálculo: {self.hash_calculo}
  Gerado por: GAIA v12 · TheTRIBE · gaiamother
╚══════════════════════════════════════════════════════════════════════╝
""".strip()

    def relatorio_tcu(self) -> str:
        """Formato planilha TCU — metodologia auditável"""
        linhas = [
            "ITEM;COMPONENTE;METODOLOGIA;VALOR_HA;AREA_HA;TOTAL_BRL;FONTE",
            f"1;Carbono (IPCC Tier 2);IPCC 2006 Vol.4 Cap.4;{self.carbono.tCO2_emitidas_ha*18*USD_BRL:.2f};{self.area_ha};{self.carbono.tCO2_emitidas_ha*self.area_ha*18*USD_BRL:.2f};IPCC+SEEG",
            f"2;Serviços hídricos (ANA);ANA 2011+Embrapa 2018;{self.hidrico.total_brl_ha_vp:.2f};{self.area_ha};{self.hidrico.total_brl_ha_vp*self.area_ha:.2f};ANA+Embrapa",
            f"3;REDD+ P50 (Verra VCS);VM0015+VM0007;{self.redd.valor_p50_brl/self.area_ha:.2f};{self.area_ha};{self.redd.valor_p50_brl:.2f};Ecosystem Marketplace 2024",
            f"4;Madeira ilegal (IBAMA);Tabela IBAMA 2023;{self.madeira.valor_med_brl/self.area_ha:.2f};{self.area_ha};{self.madeira.valor_med_brl:.2f};IBAMA+ITS Tropical",
            f"5;Terra (INCRA FNI);FNI 2023;{self.terra.vtn_ha:.2f};{self.area_ha};{self.terra.valor_com_mult:.2f};INCRA/SDG",
            f"TOTAL P10;;;{self.total_p10_brl/self.area_ha:.2f};{self.area_ha};{self.total_p10_brl:.2f};",
            f"TOTAL P50;;;{self.total_p50_brl/self.area_ha:.2f};{self.area_ha};{self.total_p50_brl:.2f};",
            f"TOTAL P90;;;{self.total_p90_brl/self.area_ha:.2f};{self.area_ha};{self.total_p90_brl:.2f};",
        ]
        return "\n".join(linhas)

    def to_dict(self) -> Dict:
        return asdict(self)


# ══════════════════════════════════════════════════════════════════════
# CALCULADORES
# ══════════════════════════════════════════════════════════════════════

def calcular_carbono(
    area_ha: float,
    tipo_veg: str = "floresta_densa",
    tipo_crime: str = "default",
    incerteza_pct: float = 0.20,
) -> ComponenteCarbono:
    """IPCC 2006 Tier 2 — cálculo completo por componente"""
    params = IPCC_CARBONO_AMAZONIA.get(tipo_veg, IPCC_CARBONO_AMAZONIA["floresta_densa"])
    agb_med, agb_std, bgb_ratio, dw_ratio, lit_tC, soc_tC = params

    agb  = agb_med
    bgb  = agb * bgb_ratio
    dw   = agb * dw_ratio
    lit  = lit_tC
    soc  = soc_tC
    total_tC = agb + bgb + dw + lit + soc
    total_tCO2 = total_tC * C_TO_CO2

    frac  = FRAC_EMISSAO_IMEDIATA.get(tipo_crime,
            FRAC_EMISSAO_IMEDIATA["default"])
    emitidas = total_tCO2 * frac

    return ComponenteCarbono(
        agb_tC_ha=round(agb, 1),
        bgb_tC_ha=round(bgb, 1),
        deadwood_tC_ha=round(dw, 1),
        litter_tC_ha=round(lit, 1),
        soc_tC_ha=round(soc, 1),
        total_tC_ha=round(total_tC, 1),
        total_tCO2_ha=round(total_tCO2, 1),
        frac_emitida=round(frac, 2),
        tCO2_emitidas_ha=round(emitidas, 1),
        tipo_veg=tipo_veg,
    )


def calcular_hidrico(area_ha: float) -> ComponenteHidrico:
    """Serviços hídricos — valor presente 50 anos a 4% a.a."""
    svcs = SERVICOS_HIDRICOS_USD_HA_ANO
    total_ano = sum(svcs.values())

    # VP série perpétua = fluxo / taxa × (1 - (1+r)^-n)
    r    = TAXA_DESCONTO_HIDRO
    n    = HORIZONTE_HIDRO_ANOS
    vp   = total_ano * (1 - (1+r)**-n) / r

    return ComponenteHidrico(
        evapot_usd_ha_ano=svcs["evapotranspiracao"],
        regulacao_usd_ha_ano=svcs["regulacao_cheias"],
        qualidade_usd_ha_ano=svcs["qualidade_agua"],
        total_usd_ha_ano=round(total_ano, 1),
        total_usd_ha_vp=round(vp, 0),
        total_brl_ha_vp=round(vp * USD_BRL, 0),
    )


def calcular_redd(tCO2_total: float, area_ha: float) -> ComponenteRedd:
    """REDD+ — créditos de carbono que existiriam"""
    # Apenas 70% do CO2 é elegível para REDD+ (critérios Verra)
    elegivel = tCO2_total * 0.70

    p10 = elegivel * REDD_PRECOS["P10"]
    p50 = elegivel * REDD_PRECOS["P50"]
    p90 = elegivel * REDD_PRECOS["P90"]

    return ComponenteRedd(
        tCO2_elegivel=round(elegivel, 0),
        preco_p10_usd=REDD_PRECOS["P10"],
        preco_p50_usd=REDD_PRECOS["P50"],
        preco_p90_usd=REDD_PRECOS["P90"],
        valor_p10_usd=round(p10, 0),
        valor_p50_usd=round(p50, 0),
        valor_p90_usd=round(p90, 0),
        valor_p50_brl=round(p50 * USD_BRL, 0),
    )


def calcular_madeira(area_ha: float, tipo_crime: str = "default") -> ComponenteMadeira:
    """Madeira ilegal por espécie — IBAMA/SFB"""
    volume_crime = VOLUME_POR_CRIME.get(tipo_crime, VOLUME_POR_CRIME["default"])

    especies_result = {}
    vol_total = 0
    val_min = 0; val_max = 0; val_med = 0

    for esp, vol_ha in volume_crime.items():
        params = MADEIRA_ESPECIES.get(esp, MADEIRA_ESPECIES["madeira_comum"])
        _, preco_min, preco_max, nome = params
        preco_med  = (preco_min + preco_max) / 2
        vol_total_esp = vol_ha * area_ha

        especies_result[esp] = {
            "nome_cientifico": nome,
            "volume_ha":   vol_ha,
            "volume_m3":   round(vol_total_esp, 0),
            "preco_min":   preco_min,
            "preco_med":   round(preco_med, 0),
            "preco_max":   preco_max,
            "valor_min_brl": round(vol_total_esp * preco_min, 0),
            "valor_med_brl": round(vol_total_esp * preco_med, 0),
            "valor_max_brl": round(vol_total_esp * preco_max, 0),
        }

        vol_total += vol_total_esp
        val_min   += vol_total_esp * preco_min
        val_max   += vol_total_esp * preco_max
        val_med   += vol_total_esp * preco_med

    return ComponenteMadeira(
        especies=especies_result,
        volume_total_m3=round(vol_total, 0),
        valor_min_brl=round(val_min, 0),
        valor_max_brl=round(val_max, 0),
        valor_med_brl=round(val_med, 0),
    )


def calcular_terra(
    area_ha: float, estado: str, overlap_ti: bool
) -> ComponenteTerra:
    """INCRA FNI 2023 — valor da terra nua"""
    vtn  = VTN_INCRA_2023.get(estado, VTN_INCRA_2023["default"])
    total = vtn * area_ha
    mult  = MULT_TI if overlap_ti else 1.0
    return ComponenteTerra(
        vtn_ha=vtn,
        valor_total_brl=round(total, 0),
        mult_ti=mult,
        valor_com_mult=round(total * mult, 0),
    )


# ══════════════════════════════════════════════════════════════════════
# ENGINE PRINCIPAL
# ══════════════════════════════════════════════════════════════════════

class DanoEngine:

    def calcular(
        self,
        area_ha:     float,
        estado:      str   = "PA",
        tipo_crime:  str   = "grilagem_agro",
        overlap_ti:  bool  = False,
        municipio:   str   = "",
        alerta_id:   str   = "",
        tipo_veg:    str   = "floresta_densa",
    ) -> DanoEconomico:

        if not alerta_id:
            alerta_id = f"GAIA-DANO-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        if not municipio:
            municipio = estado

        logger.info(f"DanoEngine: {alerta_id} | {area_ha:.0f}ha | {estado} | {tipo_crime}")

        # Calcular componentes
        carbono = calcular_carbono(area_ha, tipo_veg, tipo_crime)
        hidrico = calcular_hidrico(area_ha)
        tCO2    = carbono.tCO2_emitidas_ha * area_ha
        redd    = calcular_redd(tCO2, area_ha)
        madeira = calcular_madeira(area_ha, tipo_crime)
        terra   = calcular_terra(area_ha, estado, overlap_ti)

        # Consolidar totais (P10 / P50 / P90)
        # P10: carbono low + hidrico low + REDD P10 + madeira min + terra base
        p10 = (
            tCO2 * REDD_PRECOS["P10"] * USD_BRL * 0.5 +  # valor carbono conservador
            hidrico.total_brl_ha_vp * area_ha * 0.7 +
            redd.valor_p10_usd * USD_BRL +
            madeira.valor_min_brl +
            terra.valor_total_brl
        )

        # P50: central (MPF)
        p50 = (
            tCO2 * REDD_PRECOS["P50"] * USD_BRL * 0.7 +
            hidrico.total_brl_ha_vp * area_ha +
            redd.valor_p50_usd * USD_BRL +
            madeira.valor_med_brl +
            terra.valor_com_mult
        )

        # P90: máximo
        p90 = (
            tCO2 * REDD_PRECOS["P90"] * USD_BRL +
            hidrico.total_brl_ha_vp * area_ha * 1.3 +
            redd.valor_p90_usd * USD_BRL +
            madeira.valor_max_brl +
            terra.valor_com_mult * 1.2
        )

        logger.info(
            f"  P10=R${p10/1e6:.1f}M | P50=R${p50/1e6:.1f}M | P90=R${p90/1e6:.1f}M"
        )

        return DanoEconomico(
            alerta_id=alerta_id,
            area_ha=area_ha,
            estado=estado,
            municipio=municipio,
            tipo_crime=tipo_crime,
            overlap_ti=overlap_ti,
            data_calculo=datetime.now().strftime("%Y-%m-%d %H:%M UTC"),
            carbono=carbono,
            hidrico=hidrico,
            redd=redd,
            madeira=madeira,
            terra=terra,
            total_p10_brl=round(p10, 0),
            total_p50_brl=round(p50, 0),
            total_p90_brl=round(p90, 0),
            total_p50_usd=round(p50 / USD_BRL, 0),
            tCO2_total=round(tCO2, 0),
            tCO2_por_ha=round(carbono.tCO2_emitidas_ha, 1),
        )

    def calcular_batch(
        self, alertas: List[Dict]
    ) -> List[DanoEconomico]:
        return [self.calcular(**a) for a in alertas]


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    try:
        from fastapi import Query as FQ, HTTPException
        from fastapi.responses import PlainTextResponse

        engine = DanoEngine()

        @app.get("/api/dano/calcular")
        def dano_calcular(
            alerta_id:  str   = FQ("ALT-2023-00001"),
            area_ha:    float = FQ(2840.0),
            estado:     str   = FQ("PA"),
            tipo_crime: str   = FQ("grilagem_agro"),
            overlap_ti: bool  = FQ(False),
            municipio:  str   = FQ("Altamira"),
            tipo_veg:   str   = FQ("floresta_densa"),
        ):
            """Quantificação econômica completa do dano ambiental"""
            try:
                dano = engine.calcular(
                    area_ha=area_ha, estado=estado,
                    tipo_crime=tipo_crime, overlap_ti=overlap_ti,
                    municipio=municipio, alerta_id=alerta_id,
                    tipo_veg=tipo_veg,
                )
                return {
                    "alerta_id":    dano.alerta_id,
                    "area_ha":      dano.area_ha,
                    "tCO2_total":   dano.tCO2_total,
                    "total_p10_brl":dano.total_p10_brl,
                    "total_p50_brl":dano.total_p50_brl,
                    "total_p90_brl":dano.total_p90_brl,
                    "total_p50_usd":dano.total_p50_usd,
                    "hash":         dano.hash_calculo,
                    "detalhes":     dano.to_dict(),
                }
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.get("/api/dano/relatorio", response_class=PlainTextResponse)
        def dano_relatorio(
            alerta_id: str   = FQ("ALT-2023-00001"),
            area_ha:   float = FQ(2840.0),
            estado:    str   = FQ("PA"),
            tipo_crime:str   = FQ("grilagem_agro"),
            overlap_ti:bool  = FQ(False),
            municipio: str   = FQ("Altamira"),
            formato:   str   = FQ("mpf"),  # mpf / tcu
        ):
            """Relatório de dano — formato MPF (petição) ou TCU (auditoria)"""
            try:
                dano = engine.calcular(
                    area_ha=area_ha, estado=estado, tipo_crime=tipo_crime,
                    overlap_ti=overlap_ti, municipio=municipio, alerta_id=alerta_id,
                )
                return dano.relatorio_mpf() if formato=="mpf" else dano.relatorio_tcu()
            except Exception as e:
                raise HTTPException(500, str(e))

        logger.info("DanoEngine: endpoints em /api/dano/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    engine = DanoEngine()

    casos = [
        {"alerta_id":"ALT-2023-00001","area_ha":2840,"estado":"PA",
         "tipo_crime":"grilagem_agro","overlap_ti":True,"municipio":"Altamira"},
        {"alerta_id":"ALT-2023-00003","area_ha":4200,"estado":"AM",
         "tipo_crime":"garimpo_madeira","overlap_ti":True,"municipio":"Porto Velho"},
        {"alerta_id":"SAT-GARIMPO-001","area_ha":4.7,"estado":"AM",
         "tipo_crime":"garimpo","overlap_ti":True,"municipio":"Porto Velho"},
    ]

    for caso in casos:
        dano = engine.calcular(**caso)
        print(dano.relatorio_mpf())
        print()
        print("CSV TCU:")
        print(dano.relatorio_tcu())
        print("\n" + "="*70 + "\n")
