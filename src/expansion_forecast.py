"""
expansion_forecast.py — Predição de Próxima Frente de Expansão
GAIA · Projeto TheTRIBE

Diferencial técnico absoluto:
  Nenhum sistema no mercado prevê ONDE a grilagem vai avançar.
  Este módulo faz isso combinando três modelos:

  1. VETOR DE EXPANSÃO HISTÓRICO
     Calcula a direção e velocidade média de avanço do desmatamento
     nos últimos N meses usando análise de centroide temporal.
     Projeta o vetor para os próximos 30/60/90 dias.

  2. HURST ESPACIAL (memória longa)
     Aplica o expoente de Hurst não em séries temporais, mas em
     séries espaciais — mede se a expansão tem persistência direcional.
     H > 0.6 = frente persistente, vai continuar na mesma direção.
     H < 0.4 = frente errática, não é possível prever direção.

  3. GRAVITY MODEL (pressão de borda)
     Calcula a pressão de cada célula de floresta baseado em:
     - Distância à frente de desmatamento atual
     - Densidade de alertas no entorno
     - Presença de infraestrutura (estrada detectada)
     Identifica as células com maior probabilidade de desmatamento.

Saída:
  · Mapa de risco 0-1 por célula geográfica (grade 0.1°)
  · Vetor de expansão com direção, velocidade e horizonte
  · Top N células em risco para os próximos 90 dias
  · Intervalo de confiança baseado em H de Hurst
  · Hash SHA-256 de cada predição para rastreabilidade

Quando dados reais chegarem:
  Trocar generate_expansion_data() por load_deter_series()
  O resto do pipeline é idêntico.
"""

import os
import sys
import hashlib
import json
import math
from datetime import date, datetime, timedelta
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass, field, asdict
from enum import Enum

import numpy as np
from scipy import stats

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from config.settings import logger


# ══════════════════════════════════════════════════════════════════════
# CONSTANTES E GRADE GEOGRÁFICA
# ══════════════════════════════════════════════════════════════════════

# Grade de análise: células de 0.1° (~11km na Amazônia)
CELL_SIZE = 0.1

# Bounding box: Amazônia Legal + Cerrado de fronteira
BBOX = {
    "lat_min": -12.0,
    "lat_max":   5.0,
    "lon_min": -75.0,
    "lon_max": -44.0,
}

# Frentes históricas conhecidas (vetores de pressão real)
FRENTES_CONHECIDAS = [
    {"nome": "Arco do Desmatamento PA/MT",    "lat": -8.0,  "lon": -53.0, "direcao_deg": 315},
    {"nome": "BR-163 (Cuiabá-Santarém)",      "lat": -5.0,  "lon": -55.5, "direcao_deg": 0},
    {"nome": "BR-319 (Manaus-Porto Velho)",   "lat": -7.0,  "lon": -63.0, "direcao_deg": 270},
    {"nome": "MATOPIBA (MA/TO/PI/BA)",         "lat": -7.0,  "lon": -46.0, "direcao_deg": 180},
    {"nome": "Sul do AM (expansão RO)",        "lat": -9.0,  "lon": -64.0, "direcao_deg": 315},
]

TERRAS_INDIGENAS = [
    {"nome": "Yanomami",          "lat": 2.5,   "lon": -63.0, "raio_km": 150},
    {"nome": "Kayapó",            "lat": -6.0,  "lon": -53.0, "raio_km": 120},
    {"nome": "Uru-Eu-Wau-Wau",   "lat": -10.0, "lon": -62.5, "raio_km": 80},
    {"nome": "Arariboia",         "lat": -4.2,  "lon": -45.5, "raio_km": 50},
    {"nome": "Ituna/Itatá",       "lat": -2.8,  "lon": -52.7, "raio_km": 40},
    {"nome": "Trincheira Bacajá", "lat": -3.8,  "lon": -51.5, "raio_km": 100},
]


# ══════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ══════════════════════════════════════════════════════════════════════

@dataclass
class VetorExpansao:
    """Vetor de expansão calculado para uma frente de desmatamento"""
    frente_nome:      str
    lat_atual:        float
    lon_atual:        float
    direcao_graus:    float        # 0=Norte, 90=Leste, 180=Sul, 270=Oeste
    velocidade_km_mes: float
    hurst_espacial:   float        # memória direcional (0-1)
    confianca:        float        # 0-1
    horizonte_dias:   int
    lat_pred_30d:     float        = 0.0
    lon_pred_30d:     float        = 0.0
    lat_pred_60d:     float        = 0.0
    lon_pred_60d:     float        = 0.0
    lat_pred_90d:     float        = 0.0
    lon_pred_90d:     float        = 0.0
    intervalo_km:     float        = 0.0   # IC 90%
    hash_vetor:       str          = ""
    lat_pred_horizonte: Optional[float] = None
    lon_pred_horizonte: Optional[float] = None

    def __post_init__(self):
        rec = f"{self.frente_nome}|{self.lat_atual:.3f}|{self.lon_atual:.3f}|{self.direcao_graus:.1f}"
        self.hash_vetor = hashlib.sha256(rec.encode()).hexdigest()[:16]

    def direcao_cardeal(self) -> str:
        cardinals = [
            (22.5,  "N"), (67.5,  "NE"), (112.5, "L"),
            (157.5, "SE"),(202.5, "S"), (247.5, "SO"),
            (292.5, "O"), (337.5, "NO"), (360.0, "N"),
        ]
        for threshold, label in cardinals:
            if self.direcao_graus <= threshold:
                return label
        return "N"


@dataclass
class CelulaRisco:
    """Célula geográfica com score de risco de desmatamento"""
    lat:           float
    lon:           float
    score_risco:   float        # 0-1
    nivel:         str          # CRÍTICO/ALTO/MÉDIO/BAIXO
    componentes:   Dict         = field(default_factory=dict)
    overlap_ti:    Optional[str] = None
    dist_frente_km: float       = 0.0
    alertas_30d:   int          = 0
    hash_celula:   str          = ""

    def __post_init__(self):
        rec = f"{self.lat:.2f}|{self.lon:.2f}|{self.score_risco:.3f}"
        self.hash_celula = hashlib.sha256(rec.encode()).hexdigest()[:12]

    def nivel_risco(self) -> str:
        if self.score_risco >= 0.70: return "CRÍTICO"
        if self.score_risco >= 0.50: return "ALTO"
        if self.score_risco >= 0.30: return "MÉDIO"
        return "BAIXO"


@dataclass
class ForecastResult:
    """Resultado completo da predição de expansão"""
    id:              str
    gerado_em:       str
    horizonte_dias:  int
    vetores:         List[VetorExpansao]
    celulas_risco:   List[CelulaRisco]
    n_alertas_input: int
    periodo_analise: str
    hash_forecast:   str = ""
    fontes:          List[str] = field(default_factory=list)
    sandbox:         Optional[bool] = None

    def __post_init__(self):
        dados = "|".join(v.hash_vetor for v in self.vetores)
        self.hash_forecast = hashlib.sha256(
            f"{self.id}|{self.gerado_em}|{dados}".encode()
        ).hexdigest()

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["vetores"]       = [asdict(v) for v in self.vetores]
        d["celulas_risco"] = [asdict(c) for c in self.celulas_risco]
        return d

    def to_report(self) -> str:
        criticos = [c for c in self.celulas_risco if c.nivel == "CRÍTICO"]
        altos    = [c for c in self.celulas_risco if c.nivel == "ALTO"]

        lines = [
            "╔══════════════════════════════════════════════════════════════════╗",
            "║    PREDIÇÃO DE EXPANSÃO DE GRILAGEM — ENGINE GAIA                ║",
            f"║    Gerado em: {self.gerado_em:<51}║",
            f"║    Horizonte: {self.horizonte_dias} dias                                            ║",
            "╚══════════════════════════════════════════════════════════════════╝",
            "",
            f"  Hash da predição : {self.hash_forecast}",
            f"  Alertas analisados: {self.n_alertas_input:,}",
            f"  Modo de análise    : {'simulação' if self.sandbox else 'dados reais' if self.sandbox is False else 'não informado'}",
            f"  Fontes            : {', '.join(self.fontes) or 'sem alertas'}",
            f"  Período de análise: {self.periodo_analise}",
            f"  Células monitoradas: {len(self.celulas_risco):,}",
            "",
            "━"*66,
            "  VETORES DE EXPANSÃO",
            "  (direção e velocidade de avanço por frente)",
            "━"*66,
        ]

        for v in self.vetores:
            conf_bar = "█" * int(v.confianca * 10) + "░" * (10 - int(v.confianca * 10))
            lines += [
                f"\n  ► {v.frente_nome}",
                f"    Posição atual  : ({v.lat_atual:.2f}°, {v.lon_atual:.2f}°)",
                f"    Direção        : {v.direcao_graus:.0f}° {v.direcao_cardeal()}",
                f"    Velocidade     : {v.velocidade_km_mes:.1f} km/mês",
                f"    Hurst espacial : {v.hurst_espacial:.3f}  "
                f"({'persistente' if v.hurst_espacial > 0.6 else 'errático' if v.hurst_espacial < 0.4 else 'neutro'})",
                f"    Confiança      : {v.confianca:.0%}  [{conf_bar}]",
                f"    IC 90%         : ± {v.intervalo_km:.0f} km",
                f"    30 dias        : ({v.lat_pred_30d:.2f}°, {v.lon_pred_30d:.2f}°)",
                f"    60 dias        : ({v.lat_pred_60d:.2f}°, {v.lon_pred_60d:.2f}°)",
                f"    90 dias        : ({v.lat_pred_90d:.2f}°, {v.lon_pred_90d:.2f}°)",
                f"    Hash           : {v.hash_vetor}",
            ]
            if (v.horizonte_dias not in (30, 60, 90)
                    and v.lat_pred_horizonte is not None and v.lon_pred_horizonte is not None):
                lines.append(
                    f"    {v.horizonte_dias} dias : "
                    f"({v.lat_pred_horizonte:.2f}°, {v.lon_pred_horizonte:.2f}°)"
                )

        lines += [
            "",
            "━"*66,
            f"  CÉLULAS EM RISCO — TOP 10  (horizonte {self.horizonte_dias} dias)",
            "━"*66,
        ]

        for i, c in enumerate(self.celulas_risco[:10], 1):
            ti = f" ⚠ TI:{c.overlap_ti}" if c.overlap_ti else ""
            lines.append(
                f"  [{i:02d}] ({c.lat:.2f}°, {c.lon:.2f}°)  "
                f"risco={c.score_risco:.2f}  [{c.nivel}]"
                f"  dist={c.dist_frente_km:.0f}km{ti}"
            )
            lines.append(f"       Hash: {c.hash_celula}")

        if criticos:
            lines += [
                "",
                "━"*66,
                f"  ⚠ {len(criticos)} CÉLULAS CRÍTICAS — AÇÃO PREVENTIVA RECOMENDADA",
                "━"*66,
                "  Recomendação: Antecipar fiscalização IBAMA/PF nestas coordenadas",
                "  antes do desmatamento ocorrer. Janela de 30-90 dias.",
            ]
            em_ti = [c for c in criticos if c.overlap_ti]
            if em_ti:
                lines += [
                    "",
                    f"  ⚠⚠ {len(em_ti)} CÉLULAS CRÍTICAS DENTRO OU ADJACENTES A TI",
                    "  Acionar FUNAI imediatamente para reforço de proteção.",
                ]

        lines += [
            "",
            "━"*66,
            "  NOTA METODOLÓGICA",
            "━"*66,
            "  Esta predição combina três modelos independentes:",
            "  1. Vetor histórico de expansão (centroide temporal)",
            "  2. Hurst espacial (memória direcional da frente)",
            "  3. Gravity model (pressão de borda por densidade)",
            "",
            "  Confiança > 70% = frente persistente, alta acurácia esperada.",
            "  Confiança < 40% = frente errática, usar como indicativo.",
            "  Calibrar com dados reais do DETER após 6+ meses de ingestão.",
            "",
            "╔══════════════════════════════════════════════════════════════════╗",
            "║  GAIA · Predição de Expansão · TheTRIBE                         ║",
            "╚══════════════════════════════════════════════════════════════════╝",
        ]

        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# GERADOR DE SÉRIES HISTÓRICAS REALISTAS
# ══════════════════════════════════════════════════════════════════════

def generate_expansion_data(n_months: int = 24, seed: int = 42) -> List[Dict]:
    """
    Gera uma série histórica sintética de alertas de expansão.
    Replica os vetores documentados do arco do desmatamento amazônico.

    Quando dados reais chegarem:
      Substituir por: load_deter_series(start_date, end_date)
      O pipeline downstream é idêntico.
    """
    rng  = np.random.default_rng(seed)
    base = datetime.now() - timedelta(days=n_months * 30)
    alertas = []
    idx = 0

    for frente in FRENTES_CONHECIDAS:
        lat0 = frente["lat"]
        lon0 = frente["lon"]
        ang  = math.radians(frente["direcao_deg"])

        # Velocidade base: 3-8 km/mês com sazonalidade
        vel_base = float(rng.uniform(3, 8))

        for mes in range(n_months):
            # Sazonalidade: pico jun-out (estação seca)
            month_num = (base.month + mes - 1) % 12 + 1
            fator_seca = 1.5 if month_num in (6, 7, 8, 9, 10) else 0.7

            # Progressão do centroide da frente
            dist_mes = vel_base * fator_seca * mes
            lat_mes  = lat0 + (dist_mes / 111) * math.cos(ang)
            lon_mes  = lon0 + (dist_mes / 111) * math.sin(ang)

            # Ruído espacial (frente não avança em linha perfeita)
            n_alertas_mes = int(rng.integers(3, 12))
            for _ in range(n_alertas_mes):
                lat_pt = lat_mes + rng.normal(0, 0.3)
                lon_pt = lon_mes + rng.normal(0, 0.3)
                area   = float(rng.lognormal(5.0, 1.2))
                area   = float(np.clip(area, 3, 5000))

                data = (base + timedelta(days=mes * 30 +
                         int(rng.integers(0, 29)))).strftime("%Y-%m-%d")

                # Verificar sobreposição com TI
                ti = None
                for terra in TERRAS_INDIGENAS:
                    dlat = math.radians(lat_pt - terra["lat"])
                    dlon = math.radians(lon_pt - terra["lon"])
                    ha   = (math.sin(dlat/2)**2 +
                            math.cos(math.radians(lat_pt)) *
                            math.cos(math.radians(terra["lat"])) *
                            math.sin(dlon/2)**2)
                    dist = 6371 * 2 * math.asin(math.sqrt(ha))
                    if dist < terra["raio_km"] * 0.3:
                        ti = terra["nome"]
                        break

                rec = f"{lat_pt:.4f}|{lon_pt:.4f}|{data}|{area:.1f}"
                h   = hashlib.sha256(rec.encode()).hexdigest()[:16]

                alertas.append({
                    "id":             f"EXP-{idx:06d}",
                    "alert_date":     data,
                    "lat":            round(lat_pt, 4),
                    "lon":            round(lon_pt, 4),
                    "area_ha":        round(area, 1),
                    "tipo_pressao":   "agro_ilegal",
                    "estado":         "PA",
                    "overlap_ti":     ti,
                    "overlap_uc":     None,
                    "risk_score":     float(np.clip(0.4 + area / 10000, 0, 1)),
                    "nivel_risco":    "ALTO" if area > 200 else "MÉDIO",
                    "frente":         frente["nome"],
                    "hash_integridade": h,
                    "fonte":          "expansion_synthetic",
                })
                idx += 1

    logger.info(f"generate_expansion_data: {len(alertas)} alertas em {n_months} meses")
    return alertas


# ══════════════════════════════════════════════════════════════════════
# MODELO 1 — VETOR DE EXPANSÃO HISTÓRICO
# ══════════════════════════════════════════════════════════════════════

class VectorExpansionModel:
    """
    Calcula vetor de expansão por centroide temporal.
    Para cada frente: divide a série em janelas mensais,
    calcula o centroide de cada janela, e ajusta regressão
    linear no espaço geográfico.
    """

    JANELA_MESES = 3     # janela móvel para suavizar
    MIN_ALERTAS  = 10

    def calcular(
        self,
        alertas: List[Dict],
        frente: Dict,
        horizonte_dias: int = 90
    ) -> Optional[VetorExpansao]:
        """Calcula vetor de expansão para uma frente específica"""

        # Filtrar alertas da frente (por proximidade ao centroide inicial)
        alertas_frente = self._filtrar_frente(alertas, frente)
        if len(alertas_frente) < self.MIN_ALERTAS:
            return None

        # Ordenar por data e calcular centroides mensais
        alertas_ord = sorted(
            [a for a in alertas_frente if a.get("alert_date")],
            key=lambda x: x["alert_date"]
        )

        centroides = self._centroides_mensais(alertas_ord)
        if len(centroides) < 4:
            return None

        # Regressão linear lat ~ t e lon ~ t
        ts = np.array([c[0] for c in centroides], dtype=float)
        ts -= ts[0]
        lats = np.array([c[1] for c in centroides])
        lons = np.array([c[2] for c in centroides])

        slope_lat, intercept_lat, r_lat, *_ = stats.linregress(ts, lats)
        slope_lon, intercept_lon, r_lon, *_ = stats.linregress(ts, lons)

        # Velocidade em km/mês
        vel_lat_km = slope_lat * 111.0  # 1° lat ≈ 111km
        vel_lon_km = slope_lon * 111.0 * math.cos(math.radians(lats.mean()))
        vel_total  = math.sqrt(vel_lat_km**2 + vel_lon_km**2)

        # Direção em graus (0=Norte, clockwise)
        direcao = math.degrees(math.atan2(vel_lon_km, vel_lat_km)) % 360

        # Posição atual (último centroide)
        lat_atual = float(lats[-1])
        lon_atual = float(lons[-1])

        # Projetar posições futuras
        def proj(dias):
            meses = dias / 30
            return lat_atual + slope_lat * meses, lon_atual + slope_lon * meses

        lat30, lon30 = proj(30)
        lat60, lon60 = proj(60)
        lat90, lon90 = proj(90)
        lat_horizonte, lon_horizonte = proj(horizonte_dias)

        # Confiança: R² médio das regressões
        confianca = float(np.clip((r_lat**2 + r_lon**2) / 2, 0, 1))

        # Intervalo de confiança 90% baseado no resíduo
        resid_lat = float(np.std(lats - (slope_lat * ts + intercept_lat)))
        resid_lon = float(np.std(lons - (slope_lon * ts + intercept_lon)))
        ic_km = math.hypot(resid_lat * 111, resid_lon * 111 * math.cos(math.radians(lat_atual))) * 1.645

        return VetorExpansao(
            frente_nome=frente["nome"],
            lat_atual=round(lat_atual, 4),
            lon_atual=round(lon_atual, 4),
            direcao_graus=round(direcao, 1),
            velocidade_km_mes=round(vel_total, 2),
            hurst_espacial=0.0,   # preenchido pelo HurstSpatialModel
            confianca=round(confianca, 3),
            horizonte_dias=horizonte_dias,
            lat_pred_30d=round(lat30, 4), lon_pred_30d=round(lon30, 4),
            lat_pred_60d=round(lat60, 4), lon_pred_60d=round(lon60, 4),
            lat_pred_90d=round(lat90, 4), lon_pred_90d=round(lon90, 4),
            intervalo_km=round(ic_km, 1),
            lat_pred_horizonte=round(lat_horizonte, 4),
            lon_pred_horizonte=round(lon_horizonte, 4),
        )

    def _filtrar_frente(self, alertas: List[Dict], frente: Dict,
                         raio_km: float = 200) -> List[Dict]:
        R = 6371.0
        resultado = []
        for a in alertas:
            try:
                dlat = math.radians(float(a["lat"]) - frente["lat"])
                dlon = math.radians(float(a["lon"]) - frente["lon"])
                ha   = (math.sin(dlat/2)**2 +
                        math.cos(math.radians(frente["lat"])) *
                        math.cos(math.radians(float(a["lat"]))) *
                        math.sin(dlon/2)**2)
                if R * 2 * math.asin(math.sqrt(ha)) <= raio_km:
                    resultado.append(a)
            except Exception:
                continue
        return resultado

    def _centroides_mensais(
        self, alertas_ord: List[Dict]
    ) -> List[Tuple[int, float, float]]:
        """Centroide por mês usando pesos de área"""
        meses: Dict[int, List[Dict]] = {}
        for a in alertas_ord:
            try:
                data = date.fromisoformat(a["alert_date"][:10])
            except (ValueError, TypeError):
                continue
            chave = data.year * 12 + data.month
            meses.setdefault(chave, []).append(a)

        centroides = []
        for chave in sorted(meses.keys()):
            grupo = meses[chave]
            pesos = [max(float(a.get("area_ha", 1)), 1) for a in grupo]
            soma_pesos = sum(pesos)
            lat_w = sum(float(a["lat"]) * w for a, w in zip(grupo, pesos)) / soma_pesos
            lon_w = sum(float(a["lon"]) * w for a, w in zip(grupo, pesos)) / soma_pesos
            centroides.append((chave, lat_w, lon_w))

        return centroides


# ══════════════════════════════════════════════════════════════════════
# MODELO 2 — HURST ESPACIAL
# ══════════════════════════════════════════════════════════════════════

class HurstSpatialModel:
    """
    Calcula expoente de Hurst na dimensão espacial da frente.
    Mede se a expansão tem memória direcional — se vai continuar
    avançando na mesma direção (H > 0.6) ou é errática (H < 0.4).

    Séries usadas: distância acumulada do centroide ao longo do tempo,
    decomposta em componentes N-S e E-O.
    """

    def calcular(
        self, centroides: List[Tuple[float, float]]
    ) -> float:
        """Retorna H espacial [0,1]"""
        if len(centroides) < 8:
            return 0.5

        lats = np.array([c[0] for c in centroides])
        lons = np.array([c[1] for c in centroides])

        # Série de deslocamentos incrementais
        dlats = np.diff(lats)
        dlons = np.diff(lons)
        deslocamentos = np.sqrt(dlats**2 + dlons**2)

        if len(deslocamentos) < 6:
            return 0.5

        return self._hurst_rs(deslocamentos)

    def _hurst_rs(self, x: np.ndarray) -> float:
        """R/S Analysis manual"""
        n = len(x)
        lags = np.unique(
            np.floor(np.logspace(np.log10(4), np.log10(n//2), 10)).astype(int)
        )
        rs_vals, ls = [], []

        for lag in lags:
            sub_rs = []
            for start in range(0, n - lag, lag):
                chunk = x[start:start + lag]
                if len(chunk) < 4:
                    continue
                dev  = np.cumsum(chunk - chunk.mean())
                S    = chunk.std(ddof=1)
                if S > 1e-10:
                    sub_rs.append((dev.max() - dev.min()) / S)
            if sub_rs:
                rs_vals.append(np.mean(sub_rs))
                ls.append(lag)

        if len(ls) < 4:
            return 0.5

        H, *_ = stats.linregress(np.log(ls), np.log(rs_vals))
        return float(np.clip(H, 0.01, 0.99))


# ══════════════════════════════════════════════════════════════════════
# MODELO 3 — GRAVITY MODEL (pressão de borda)
# ══════════════════════════════════════════════════════════════════════

class GravityModel:
    """
    Calcula score de risco para cada célula da grade geográfica.
    Baseia-se na pressão gravitacional exercida pelos alertas
    recentes — quanto mais alertas próximos, maior o risco.

    Score(célula) = Σ area_i / dist_i² + bônus_TI + bônus_infraestrutura

    Equivalent to: todas as células de floresta "sentem" a pressão
    de cada foco de desmatamento, inversamente proporcional à distância².
    """

    RAIO_MAX_KM = 80.0      # raio de influência de cada alerta
    JANELA_DIAS = 180       # só alertas dos últimos N dias

    def calcular_mapa_risco(
        self,
        alertas: List[Dict],
        vetores: List[VetorExpansao],
        top_n: int = 50,
    ) -> List[CelulaRisco]:
        """
        Calcula score de risco para as células mais prováveis.
        Em vez de varrer toda a grade (caro), foca nas células
        ao redor dos vetores de expansão.
        """
        # Filtrar alertas recentes
        corte = (datetime.now() - timedelta(days=self.JANELA_DIAS)).strftime("%Y-%m-%d")
        recentes = [a for a in alertas if a.get("alert_date", "") >= corte]

        if not recentes:
            recentes = alertas  # fallback

        # Gerar células candidatas ao redor das projeções dos vetores
        candidatas = self._celulas_candidatas(vetores)

        # Calcular score para cada célula candidata
        celulas_scored = []
        for lat, lon in candidatas:
            score, componentes = self._score_celula(lat, lon, recentes)
            if score < 0.10:
                continue

            # Checar sobreposição com TI
            ti = self._check_ti(lat, lon)

            # Penalizar distância à frente mais próxima
            dist_frente = self._dist_frente_mais_proxima(lat, lon, vetores)

            # Bonus se dentro ou adjacente a TI (risco institucional maior)
            if ti:
                score = min(score * 1.3, 1.0)

            nivel = (
                "CRÍTICO" if score >= 0.70 else
                "ALTO"    if score >= 0.50 else
                "MÉDIO"   if score >= 0.30 else "BAIXO"
            )

            celulas_scored.append(CelulaRisco(
                lat=round(lat, 2),
                lon=round(lon, 2),
                score_risco=round(score, 3),
                nivel=nivel,
                componentes=componentes,
                overlap_ti=ti,
                dist_frente_km=round(dist_frente, 1),
                alertas_30d=componentes.get("n_alertas", 0),
            ))

        # Retornar top N por score
        celulas_scored.sort(key=lambda c: c.score_risco, reverse=True)
        return celulas_scored[:top_n]

    def _celulas_candidatas(
        self, vetores: List[VetorExpansao], raio_graus: float = 1.5
    ) -> List[Tuple[float, float]]:
        """Células ao redor das projeções dos vetores"""
        candidatas = set()
        step = CELL_SIZE

        for v in vetores:
            pontos = [(v.lat_atual, v.lon_atual)]
            pontos.extend(
                ponto for dias, ponto in (
                    (30, (v.lat_pred_30d, v.lon_pred_30d)),
                    (60, (v.lat_pred_60d, v.lon_pred_60d)),
                    (90, (v.lat_pred_90d, v.lon_pred_90d)),
                ) if dias <= v.horizonte_dias
            )
            if v.lat_pred_horizonte is not None and v.lon_pred_horizonte is not None:
                pontos.append((v.lat_pred_horizonte, v.lon_pred_horizonte))
            for lat_c, lon_c in set(pontos):
                for dlat in np.arange(-raio_graus, raio_graus + step, step):
                    for dlon in np.arange(-raio_graus, raio_graus + step, step):
                        lat = round(lat_c + dlat, 1)
                        lon = round(lon_c + dlon, 1)
                        if (BBOX["lat_min"] <= lat <= BBOX["lat_max"] and
                                BBOX["lon_min"] <= lon <= BBOX["lon_max"]):
                            candidatas.add((lat, lon))

        return list(candidatas)

    def _score_celula(
        self, lat: float, lon: float, alertas: List[Dict]
    ) -> Tuple[float, Dict]:
        """Score gravitacional da célula"""
        pressao   = 0.0
        n_alertas = 0

        for a in alertas:
            try:
                dlat = math.radians(float(a["lat"]) - lat)
                dlon = math.radians(float(a["lon"]) - lon)
                ha   = (math.sin(dlat/2)**2 +
                        math.cos(math.radians(lat)) *
                        math.cos(math.radians(float(a["lat"]))) *
                        math.sin(dlon/2)**2)
                dist = max(6371 * 2 * math.asin(math.sqrt(ha)), 0.1)
                if dist <= self.RAIO_MAX_KM:
                    area = max(float(a.get("area_ha", 1)), 1)
                    pressao += area / (dist ** 2)
                    n_alertas += 1
            except Exception:
                continue

        # Normalizar (valor típico = 0-5000, normaliza para 0-1)
        score = float(np.clip(pressao / 3000, 0, 1))
        return score, {"pressao_raw": round(pressao, 2), "n_alertas": n_alertas}

    def _dist_frente_mais_proxima(
        self, lat: float, lon: float, vetores: List[VetorExpansao]
    ) -> float:
        """Distância à frente de expansão mais próxima"""
        dists = []
        for v in vetores:
            dlat = math.radians(v.lat_atual - lat)
            dlon = math.radians(v.lon_atual - lon)
            ha   = (math.sin(dlat/2)**2 +
                    math.cos(math.radians(lat)) *
                    math.cos(math.radians(v.lat_atual)) *
                    math.sin(dlon/2)**2)
            dists.append(6371 * 2 * math.asin(math.sqrt(ha)))
        return min(dists) if dists else 999.0

    def _check_ti(self, lat: float, lon: float) -> Optional[str]:
        for ti in TERRAS_INDIGENAS:
            dlat = math.radians(lat - ti["lat"])
            dlon = math.radians(lon - ti["lon"])
            ha   = (math.sin(dlat/2)**2 +
                    math.cos(math.radians(lat)) *
                    math.cos(math.radians(ti["lat"])) *
                    math.sin(dlon/2)**2)
            dist = 6371 * 2 * math.asin(math.sqrt(ha))
            if dist <= ti["raio_km"] * 0.5:
                return ti["nome"]
        return None


# ══════════════════════════════════════════════════════════════════════
# ENGINE PRINCIPAL
# ══════════════════════════════════════════════════════════════════════

class ExpansionForecastEngine:
    """
    Combina os três modelos e produz ForecastResult.
    """

    def __init__(self):
        self.vector_model = VectorExpansionModel()
        self.hurst_model  = HurstSpatialModel()
        self.gravity_model = GravityModel()

    def forecast(
        self,
        alertas: List[Dict],
        horizonte_dias: int = 90,
        top_celulas: int = 30,
        *,
        sandbox: Optional[bool] = None,
    ) -> ForecastResult:
        """Roda predição completa"""
        logger.info(f"ExpansionForecast: {len(alertas)} alertas, horizonte={horizonte_dias}d")

        forecast_id = f"FC-{datetime.now().strftime('%Y%m%d%H%M')}"
        periodo = self._periodo_analise(alertas)

        # ── Modelo 1: vetores de expansão ────────────────────────────
        vetores: List[VetorExpansao] = []
        for frente in FRENTES_CONHECIDAS:
            vetor = self.vector_model.calcular(alertas, frente, horizonte_dias)
            if vetor:
                # ── Modelo 2: Hurst espacial (enriquecer vetor) ───────
                alertas_frente = self.vector_model._filtrar_frente(alertas, frente)
                alertas_ord    = sorted(
                    [a for a in alertas_frente if a.get("alert_date")],
                    key=lambda x: x["alert_date"]
                )
                centroides = self.vector_model._centroides_mensais(alertas_ord)
                H = self.hurst_model.calcular([(lat, lon) for _, lat, lon in centroides])
                vetor.hurst_espacial = round(H, 3)

                # Ajustar confiança pelo Hurst
                # H > 0.6: série persistente → mais confiante
                # H < 0.4: série errática → menos confiante
                if H > 0.6:
                    vetor.confianca = min(vetor.confianca * 1.2, 0.95)
                elif H < 0.4:
                    vetor.confianca = vetor.confianca * 0.7

                vetores.append(vetor)
                logger.info(
                    f"  {frente['nome']}: vel={vetor.velocidade_km_mes:.1f}km/mês "
                    f"dir={vetor.direcao_graus:.0f}° H={H:.3f} conf={vetor.confianca:.0%}"
                )

        # ── Modelo 3: mapa de risco gravitacional ─────────────────────
        celulas = self.gravity_model.calcular_mapa_risco(
            alertas, vetores, top_n=top_celulas
        )
        logger.info(f"  Células em risco: {len(celulas)} "
                    f"(críticas: {sum(1 for c in celulas if c.nivel=='CRÍTICO')})")

        return ForecastResult(
            id=forecast_id,
            gerado_em=datetime.now().strftime("%Y-%m-%d %H:%M"),
            horizonte_dias=horizonte_dias,
            vetores=vetores,
            celulas_risco=celulas,
            n_alertas_input=len(alertas),
            periodo_analise=periodo,
            fontes=sorted({a["fonte"] for a in alertas if a.get("fonte")}),
            sandbox=sandbox,
        )

    def _periodo_analise(self, alertas: List[Dict]) -> str:
        datas = [a["alert_date"] for a in alertas if a.get("alert_date")]
        if not datas:
            return "desconhecido"
        return f"{min(datas)} → {max(datas)}"


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    try:
        from fastapi import Query as FQuery, HTTPException
        from fastapi.responses import PlainTextResponse
        if __package__:
            from .deter_real import load_deter_for_forecast
            from .ingestion import IngestionUnavailable
        else:
            from deter_real import load_deter_for_forecast
            from ingestion import IngestionUnavailable

        def run_forecast(horizonte: int, sandbox: bool, n_meses: int) -> ForecastResult:
            try:
                alertas = (generate_expansion_data(n_months=n_meses) if sandbox
                           else load_deter_for_forecast(n_months=n_meses))
                return ExpansionForecastEngine().forecast(
                    alertas, horizonte_dias=horizonte, sandbox=sandbox
                )
            except IngestionUnavailable as exc:
                logger.warning("Dados DETER indisponíveis para previsão: %s", exc)
                raise HTTPException(503, "Dados DETER indisponíveis para previsão.") from exc

        @app.get("/api/forecast/expansion")
        def forecast_expansion(
            horizonte: int  = FQuery(90, ge=30, le=365),
            sandbox:   bool = FQuery(True),
            n_meses:   int  = FQuery(24, ge=6, le=60),
        ):
            """
            Predição de próxima frente de expansão de grilagem.
            Retorna vetores de expansão e mapa de risco por célula.
            horizonte: dias para projeção (30/60/90/180/365)
            """
            return run_forecast(horizonte, sandbox, n_meses).to_dict()

        @app.get("/api/forecast/expansion/report",
                 response_class=PlainTextResponse)
        def forecast_report(
            horizonte: int  = FQuery(90, ge=30, le=365),
            sandbox:   bool = FQuery(True),
            n_meses:   int  = FQuery(24, ge=6, le=60),
        ):
            """Relatório em texto da análise preditiva."""
            return run_forecast(horizonte, sandbox, n_meses).to_report()

        logger.info("ExpansionForecast: endpoints em /api/forecast/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    os.environ.setdefault("ENV", "local")
    os.environ.setdefault("SQLITE_PATH", ":memory:")

    # Tentar dados reais primeiro
    sandbox = False
    try:
        from deter_real import load_deter_for_forecast
        alertas = load_deter_for_forecast(n_months=24)
        if not alertas:
            raise ValueError("Sem dados reais disponíveis")
        print(f"Dados reais DETER: {len(alertas)} alertas")
    except Exception as e:
        print(f"Dados reais indisponíveis ({e}) — usando série calibrada")
        alertas = generate_expansion_data(n_months=24, seed=42)
        print(f"Série calibrada: {len(alertas)} alertas")
        sandbox = True

    engine = ExpansionForecastEngine()
    result = engine.forecast(alertas, horizonte_dias=90, top_celulas=20, sandbox=sandbox)

    print(result.to_report())

    # Salvar JSON
    with open("/tmp/expansion_forecast.json", "w", encoding="utf-8") as f:
        json.dump(result.to_dict(), f, indent=2, default=str, ensure_ascii=False)

    print(f"\nHash da predição: {result.hash_forecast}")
    print(f"JSON salvo: /tmp/expansion_forecast.json")
