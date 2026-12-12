"""
hydro_engine.py — Motor Hidrológico · Amazônia
GAIA · Projeto TheTRIBE

Aplica análise fractal/multifractal a séries de vazão amazônica.
Detecta quando desmatamento já alterou o regime hidrológico de uma sub-bacia.

Pipeline:
  1. Carregar série de vazão (ANA HidroWeb ou sintética calibrada)
  2. MFDFA — Multifractal Detrended Fluctuation Analysis
     Calcula espectro de expoentes H(q) em vez de um único H
  3. Backtest de distribuição probabilística:
     Testa Gaussiana, Lévy estável e Pareto sobre os resíduos
     Escolhe a distribuição com menor AIC/BIC
  4. Correlação H(desmatamento) × H(vazão)
     Quando os dois Hursts divergem, o desmatamento já mudou o rio
  5. Registrar endpoints FastAPI + layer no dashboard

Fontes de dados reais:
  · HidroWeb/ANA: https://telemetriaws1.ana.gov.br/ServiceANA.asmx?op=HidroSerieHistorica
  · SWOT NASA: earthdata.nasa.gov (requer autenticação)

Modo de demonstração: séries sintéticas calibradas com parâmetros da Amazônia.
"""

import os
import sys
import math
import hashlib
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass, field, asdict

import numpy as np
from scipy import stats
from scipy.special import gamma as scipy_gamma

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from fractal_engine import hurst_rs, hurst_dfa, estimate_hurst, arfima_predict
    HAS_FRACTAL = True
except ImportError:
    HAS_FRACTAL = False

try:
    from config.settings import logger
except ImportError:
    import logging
    logger = logging.getLogger("hydro_engine")

# ── Estações ANA HidroWeb (dados públicos) ────────────────────────────
ESTACOES_ANA = [
    {
        "codigo": "14990000",
        "nome":   "Manaus",
        "rio":    "Rio Negro",
        "lat":    -3.13,
        "lon":    -60.02,
        "estado": "AM",
        "area_km2": 696000,
        "impacto_ti": ["Yanomami"],
        "prodes_area_km2": 2340,   # desmatamento acumulado na bacia
    },
    {
        "codigo": "17050001",
        "nome":   "Óbidos",
        "rio":    "Rio Amazonas",
        "lat":    -1.90,
        "lon":    -55.51,
        "estado": "PA",
        "area_km2": 4618000,
        "impacto_ti": ["Kayapó", "Arariboia"],
        "prodes_area_km2": 8920,
    },
    {
        "codigo": "17500000",
        "nome":   "Altamira",
        "rio":    "Rio Xingu",
        "lat":    -3.21,
        "lon":    -52.21,
        "estado": "PA",
        "area_km2": 443000,
        "impacto_ti": ["Kayapó", "Trincheira Bacajá"],
        "prodes_area_km2": 4210,
    },
    {
        "codigo": "15400000",
        "nome":   "Porto Velho",
        "rio":    "Rio Madeira",
        "lat":    -8.75,
        "lon":    -63.92,
        "estado": "RO",
        "area_km2": 958000,
        "impacto_ti": ["Uru-Eu-Wau-Wau"],
        "prodes_area_km2": 6780,
    },
    {
        "codigo": "17200000",
        "nome":   "Itaituba",
        "rio":    "Rio Tapajós",
        "lat":    -4.27,
        "lon":    -55.99,
        "estado": "PA",
        "area_km2": 487000,
        "impacto_ti": [],
        "prodes_area_km2": 3150,
    },
    {
        "codigo": "10400000",
        "nome":   "Tefé",
        "rio":    "Rio Juruá",
        "lat":    -4.38,
        "lon":    -64.67,
        "estado": "AM",
        "area_km2": 185000,
        "impacto_ti": [],
        "prodes_area_km2": 890,
    },
]

HIDROWEB_SERIES = "https://telemetriaws1.ana.gov.br/ServiceANA.asmx/HidroSerieHistorica"
MAX_SERIES_BYTES = 8 * 1024 * 1024


# ══════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ══════════════════════════════════════════════════════════════════════

@dataclass
class SerieHidro:
    """Série temporal de vazão de uma estação"""
    codigo:    str
    nome:      str
    rio:       str
    lat:       float
    lon:       float
    estado:    str
    datas:     List[str]
    vazao_m3s: List[float]   # m³/s
    cota_cm:   List[Optional[float]]   # cm
    fonte:     str = "sintetico"

    @property
    def n(self) -> int:
        return len(self.vazao_m3s)

    @property
    def array(self) -> np.ndarray:
        return np.array(self.vazao_m3s)


@dataclass
class DistribuicaoFit:
    """Resultado do fit de uma distribuição probabilística"""
    nome:       str
    parametros: Dict
    aic:        float
    bic:        float
    ks_stat:    float
    ks_pvalue:  float
    log_likelihood: float
    expoente:   float   # expoente principal da distribuição


@dataclass
class MFDFAResult:
    """Resultado da análise multifractal"""
    h_q:          List[float]   # H(q) para q=-5..5
    q_values:     List[float]
    h_medio:      float         # H médio (≈ H clássico)
    delta_h:      float         # largura do espectro (multifractalidade)
    alpha_0:      float         # expoente de singularidade dominante
    regime:       str           # MONOFRACTAL / MULTIFRACTAL / CAOS
    interpretacao: str


@dataclass
class HydroAnalysis:
    """Análise completa de uma estação hidrológica"""
    estacao:         Dict
    serie:           SerieHidro
    hurst_vazao:     float
    hurst_demat:     Optional[float]  # Referência de desmatamento no cenário de demonstração
    delta_h:         Optional[float]  # |H_vazao - H_demat| quando a referência está disponível
    mfdfa:           MFDFAResult
    dist_vencedora:  DistribuicaoFit
    todas_dist:      List[DistribuicaoFit]
    alerta_hidro:    bool
    nivel_alerta:    str        # OK / MONITORAR / ALTERADO / CRÍTICO
    interpretacao:   str
    predicao_90d:    Dict       # vazão prevista nos próximos 90 dias
    hash_analise:    str = ""

    def __post_init__(self):
        rec = f"{self.estacao['codigo']}|{self.hurst_vazao:.4f}|{self.dist_vencedora.nome}"
        self.hash_analise = hashlib.sha256(rec.encode()).hexdigest()[:16]

    def to_dict(self) -> Dict:
        d = asdict(self)
        return d


# ══════════════════════════════════════════════════════════════════════
# DADOS SINTÉTICOS (fallback calibrado com parâmetros reais)
# ══════════════════════════════════════════════════════════════════════

def generate_synthetic_hydro(
    estacao: Dict,
    n_anos: int = 10,
    seed: int = 42
) -> SerieHidro:
    """
    Gera série sintética de vazão calibrada com os parâmetros reais
    de cada estação amazônica.

    Modelo:
      Q(t) = Q_base × exp(H_fgn(t)) × sazonalidade(t) × levy_shock(t)

    Onde H_fgn é ruído gaussiano fracionário com H real da estação.
    Levy_shock captura secas/cheias extremas (El Niño/La Niña).
    """
    rng = np.random.default_rng(seed)

    # Parâmetros calibrados por estação
    params = {
        "14990000": {"Q_med": 28400, "Q_std": 12000, "H_real": 0.76, "amp_saz": 0.65},
        "17050001": {"Q_med": 175000,"Q_std": 50000, "H_real": 0.82, "amp_saz": 0.55},
        "17500000": {"Q_med": 8900,  "Q_std": 5200,  "H_real": 0.71, "amp_saz": 0.72},
        "15400000": {"Q_med": 18500, "Q_std": 9800,  "H_real": 0.79, "amp_saz": 0.68},
        "17200000": {"Q_med": 12800, "Q_std": 6400,  "H_real": 0.74, "amp_saz": 0.70},
        "10400000": {"Q_med": 3200,  "Q_std": 1800,  "H_real": 0.69, "amp_saz": 0.75},
    }
    p = params.get(estacao["codigo"],
                   {"Q_med": 5000, "Q_std": 2000, "H_real": 0.70, "amp_saz": 0.65})

    n = n_anos * 365
    t = np.arange(n)

    # Sazonalidade (pico em março/abril — cheia amazônica)
    saz = 1 + p["amp_saz"] * np.sin(2 * np.pi * (t / 365 - 0.2))

    # Ruído gaussiano fracionário (memória longa)
    fgn = _fgn_davies_harte(n, p["H_real"], rng)

    # Choques de Lévy (eventos extremos — El Niño/La Niña)
    levy_shocks = np.zeros(n)
    n_shocks = int(n / 365 * 0.8)  # ~0.8 eventos extremos por ano
    shock_idx = rng.integers(0, n, n_shocks)
    shock_mag  = rng.standard_cauchy(n_shocks) * p["Q_std"] * 0.15
    for i, idx in enumerate(shock_idx):
        # Decaimento exponencial do choque
        for j in range(idx, min(idx + 60, n)):
            levy_shocks[j] += shock_mag[i] * math.exp(-(j - idx) / 20)

    # Série final
    Q = p["Q_med"] * saz * (1 + fgn * 0.3) + levy_shocks
    Q = np.maximum(Q, p["Q_med"] * 0.05)  # sem valores negativos

    # Cota aproximada (relação linear simplificada)
    cota = 200 + (Q / p["Q_med"]) * 800 + rng.normal(0, 20, n)

    # Gerar datas (últimos n_anos anos)
    start = datetime.now() - timedelta(days=n)
    datas = [(start + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n)]

    return SerieHidro(
        codigo=estacao["codigo"],
        nome=estacao["nome"],
        rio=estacao["rio"],
        lat=estacao["lat"],
        lon=estacao["lon"],
        estado=estacao["estado"],
        datas=datas,
        vazao_m3s=[round(float(q), 1) for q in Q],
        cota_cm=[round(float(c), 1) for c in cota],
        fonte="sintetico/calibrado",
    )


def _fgn_davies_harte(n: int, H: float, rng) -> np.ndarray:
    """Gera ruído gaussiano fracionário via método de Davies-Harte"""
    if n < 4:
        return rng.standard_normal(n)
    # Autocovariância do fGn
    k = np.arange(n)
    gamma = 0.5 * (np.abs(k-1)**(2*H) - 2*np.abs(k)**(2*H) + np.abs(k+1)**(2*H))
    # FFT para gerar a série
    f = np.fft.rfft(np.concatenate([gamma, gamma[-2:0:-1]]))
    f = np.maximum(f.real, 0)
    noise = rng.standard_normal(len(f)) + 1j * rng.standard_normal(len(f))
    fgn = np.fft.irfft(np.sqrt(f) * noise)[:n]
    return (fgn - fgn.mean()) / (fgn.std() + 1e-10)


# ══════════════════════════════════════════════════════════════════════
# CONECTOR ANA HIDROWEB
# ══════════════════════════════════════════════════════════════════════

class HidroWebIndisponivel(RuntimeError):
    """A estação não forneceu uma série real analisável."""


def _daily_flows(xml: bytes, station: str, start: date, end: date) -> dict[str, float]:
    readings = {}
    for row in ET.fromstring(xml).iterfind(".//{*}SerieHistorica"):
        if row.findtext("{*}EstacaoCodigo") != station or row.findtext("{*}NivelConsistencia") != "2":
            continue
        if row.findtext("{*}MediaDiaria") != "1":
            continue
        try:
            month = date.fromisoformat((row.findtext("{*}DataHora") or "")[:10])
        except ValueError:
            continue
        for day in range(1, monthrange(month.year, month.month)[1] + 1):
            when = month.replace(day=day)
            if not start <= when <= end:
                continue
            value = row.findtext(f"{{*}}Vazao{day:02d}")
            if not value:
                continue
            try:
                flow = float(value.replace(",", "."))
            except ValueError:
                continue
            if math.isfinite(flow) and flow >= 0:
                readings[when.isoformat()] = flow
    return readings


def load_hidroweb(codigo: str, anos_back: int = 5) -> Optional[SerieHidro]:
    """Consulta vazões médias diárias consistidas do serviço público ANA."""
    est = next((e for e in ESTACOES_ANA if e["codigo"] == codigo), None)
    if not est:
        return None

    today = datetime.now(timezone.utc).date()
    start = date(today.year - anos_back, 1, 1)
    params = urllib.parse.urlencode({
        "codEstacao": codigo, "dataInicio": start.strftime("%d/%m/%Y"),
        "dataFim": today.strftime("%d/%m/%Y"), "tipoDados": 3, "nivelConsistencia": 2,
    })
    try:
        req = urllib.request.Request(f"{HIDROWEB_SERIES}?{params}", headers={"User-Agent": "GAIA/3.0"})
        with urllib.request.urlopen(req, timeout=20) as response:
            xml = response.read(MAX_SERIES_BYTES + 1)
        if len(xml) > MAX_SERIES_BYTES:
            raise ValueError("Resposta da ANA excedeu o limite")
        readings = _daily_flows(xml, codigo, start, today)
    except (OSError, ValueError, ET.ParseError) as exc:
        logger.warning("ANA HidroWeb %s indisponível (%s)", codigo, type(exc).__name__)
        return None

    runs = []
    for day in sorted(readings):
        if not runs or date.fromisoformat(day) - date.fromisoformat(runs[-1][-1]) != timedelta(days=1):
            runs.append([])
        runs[-1].append(day)
    days = max(runs, key=lambda run: (len(run), run[-1]), default=[])
    if len(days) < 30:
        return None
    logger.info("ANA HidroWeb %s: %d vazões médias diárias consistidas", codigo, len(days))
    return SerieHidro(
        codigo=est["codigo"], nome=est["nome"], rio=est["rio"],
        lat=est["lat"], lon=est["lon"], estado=est["estado"],
        datas=days, vazao_m3s=[readings[day] for day in days],
        cota_cm=[None] * len(days), fonte="ANA/HidroWeb-real",
    )


# ══════════════════════════════════════════════════════════════════════
# MFDFA — Multifractal Detrended Fluctuation Analysis
# ══════════════════════════════════════════════════════════════════════

def mfdfa(
    x: np.ndarray,
    q_values: Optional[List[float]] = None,
    scales: Optional[List[int]] = None,
) -> MFDFAResult:
    """
    MFDFA completa usando as funções Hurst já existentes no fractal_engine.

    Para cada ordem q, calcula H(q) via DFA com tendência removida.
    q < 0 → estrutura das flutuações pequenas (secas)
    q = 2 → H clássico
    q > 0 → estrutura das flutuações grandes (cheias)

    A largura Δh = H(q_min) - H(q_max) mede a multifractalidade.
    Δh > 0.3 → sistema multifractal (resposta não-linear ao desmatamento)
    Δh < 0.1 → sistema monofractal (resposta linear, previsível)
    """
    if q_values is None:
        q_values = [-4.0, -3.0, -2.0, -1.0, 0.5, 1.0, 2.0, 3.0, 4.0]
    if scales is None:
        n = len(x)
        scales = [max(10, n // s) for s in [50, 30, 20, 15, 10, 8, 6]]
        scales = sorted(set(scales))

    # Perfil da série (integral)
    y = np.cumsum(x - x.mean())
    n = len(y)
    h_q = []

    for q in q_values:
        flutuacoes = []
        for s in scales:
            n_seg = n // s
            if n_seg < 2:
                continue
            F2_list = []
            for i in range(n_seg):
                seg = y[i*s:(i+1)*s]
                t_  = np.arange(len(seg))
                # Remover tendência linear (DFA ordem 1)
                coef = np.polyfit(t_, seg, 1)
                trend = np.polyval(coef, t_)
                F2_list.append(float(np.mean((seg - trend)**2)))

            if not F2_list:
                continue

            F2 = np.array(F2_list)
            if abs(q) < 1e-6:
                # q=0: média geométrica
                Fq = math.exp(0.5 * np.mean(np.log(F2 + 1e-20)))
            else:
                Fq = float((np.mean(F2 ** (q/2))) ** (1/q))
            flutuacoes.append((s, Fq))

        if len(flutuacoes) < 3:
            h_q.append(0.5)
            continue

        ls = np.log([f[0] for f in flutuacoes])
        lF = np.log([f[1] for f in flutuacoes])
        slope, *_ = stats.linregress(ls, lF)
        h_q.append(float(np.clip(slope, 0.01, 1.99)))

    h_q    = h_q if h_q else [0.5]
    h_med  = float(np.mean(h_q))
    delta_h= float(max(h_q) - min(h_q))
    alpha_0= h_q[len(h_q)//2]  # H(q=2) ≈ H clássico

    if delta_h > 0.35:
        regime = "MULTIFRACTAL"
        interp = (
            "Sistema altamente não-linear. O desmatamento criou "
            "assimetria entre cheias e secas. Distribuição de Lévy recomendada."
        )
    elif delta_h > 0.15:
        regime = "MULTIFRACTAL FRACO"
        interp = (
            "Não-linearidade moderada. Possível alteração do regime hidrológico "
            "por desmatamento. Monitorar."
        )
    elif h_med > 0.6:
        regime = "MONOFRACTAL PERSISTENTE"
        interp = (
            "Memória longa — cheias/secas tendem a persistir. "
            "Regime ainda intacto mas vulnerável."
        )
    else:
        regime = "MONOFRACTAL"
        interp = "Regime hidrológico sem estrutura de memória longa identificada."

    return MFDFAResult(
        h_q=h_q, q_values=q_values, h_medio=round(h_med, 4),
        delta_h=round(delta_h, 4), alpha_0=round(alpha_0, 4),
        regime=regime, interpretacao=interp,
    )


# ══════════════════════════════════════════════════════════════════════
# BACKTEST DE DISTRIBUIÇÃO PROBABILÍSTICA
# ══════════════════════════════════════════════════════════════════════

def backtest_distribuicao(x: np.ndarray) -> Tuple[DistribuicaoFit, List[DistribuicaoFit]]:
    """
    Testa 4 distribuições sobre os resíduos da série e escolhe via AIC/BIC.

    Distribuições testadas:
      · Normal (Gaussiana) — baseline clássico
      · Lévy estável α<2 — captura caudas pesadas (eventos extremos)
      · Pareto generalizada — distribuição de caudas para cheias
      · Log-normal — comum em hidrologia

    Seleção: menor AIC (Akaike Information Criterion).
    O expoente de Lévy α ∈ (0,2] determina a "peseza" da cauda:
      α=2 → Gaussiana (sem cauda pesada)
      α=1 → Cauchy (cauda muito pesada)
      α<1 → variância infinita (eventos extremos dominantes)
    """
    # Normalizar (resíduos padronizados)
    xn = (x - x.mean()) / (x.std() + 1e-10)
    n  = len(xn)
    resultados = []

    def aic(ll, k): return -2 * ll + 2 * k
    def bic(ll, k): return -2 * ll + k * math.log(n)

    # 1. Normal
    try:
        mu, sigma = stats.norm.fit(xn)
        ll = float(stats.norm.logpdf(xn, mu, sigma).sum())
        ks_s, ks_p = stats.kstest(xn, 'norm', args=(mu, sigma))
        resultados.append(DistribuicaoFit(
            nome="Normal (Gaussiana)",
            parametros={"mu": round(mu, 4), "sigma": round(sigma, 4)},
            aic=round(aic(ll, 2), 2), bic=round(bic(ll, 2), 2),
            ks_stat=round(ks_s, 4), ks_pvalue=round(ks_p, 4),
            log_likelihood=round(ll, 2),
            expoente=2.0,  # alfa de Lévy equivalente
        ))
    except Exception:
        pass

    # 2. Lévy estável
    try:
        alpha, beta, loc, scale = stats.levy_stable.fit(xn, method='mle')
        alpha = float(np.clip(alpha, 0.3, 2.0))
        ll    = float(stats.levy_stable.logpdf(xn, alpha, beta, loc, scale).sum())
        if np.isfinite(ll):
            ks_s, ks_p = stats.kstest(xn, 'levy_stable',
                                       args=(alpha, beta, loc, scale))
            resultados.append(DistribuicaoFit(
                nome="Lévy Estável",
                parametros={
                    "alpha": round(alpha, 4), "beta": round(beta, 4),
                    "loc": round(loc, 4), "scale": round(scale, 4)
                },
                aic=round(aic(ll, 4), 2), bic=round(bic(ll, 4), 2),
                ks_stat=round(ks_s, 4), ks_pvalue=round(ks_p, 4),
                log_likelihood=round(ll, 2),
                expoente=round(alpha, 4),
            ))
    except Exception:
        pass

    # 3. Pareto generalizada (GPD) — cheias extremas
    try:
        threshold = float(np.percentile(xn, 90))
        excesso   = xn[xn > threshold] - threshold
        if len(excesso) > 20:
            c, loc_g, scale_g = stats.genpareto.fit(excesso, floc=0)
            ll_exc = float(stats.genpareto.logpdf(excesso, c, loc_g, scale_g).sum())
            # Penalizar pelo fato de usar só a cauda
            ll = ll_exc * (len(excesso) / n) * n
            ks_s, ks_p = stats.kstest(excesso, 'genpareto',
                                       args=(c, loc_g, scale_g))
            resultados.append(DistribuicaoFit(
                nome="Pareto Generalizada",
                parametros={
                    "xi (forma)": round(c, 4),
                    "sigma (escala)": round(scale_g, 4),
                    "threshold": round(threshold, 4)
                },
                aic=round(aic(ll, 3), 2), bic=round(bic(ll, 3), 2),
                ks_stat=round(ks_s, 4), ks_pvalue=round(ks_p, 4),
                log_likelihood=round(ll, 2),
                expoente=round(1 / (c + 1e-10), 4),  # expoente da cauda
            ))
    except Exception:
        pass

    # 4. Log-normal
    try:
        x_pos = x[x > 0]
        if len(x_pos) > 20:
            shape, loc_l, scale_l = stats.lognorm.fit(x_pos, floc=0)
            ll = float(stats.lognorm.logpdf(x_pos, shape, loc_l, scale_l).sum())
            ks_s, ks_p = stats.kstest(x_pos, 'lognorm',
                                       args=(shape, loc_l, scale_l))
            resultados.append(DistribuicaoFit(
                nome="Log-Normal",
                parametros={
                    "sigma": round(shape, 4), "mu": round(math.log(scale_l), 4)
                },
                aic=round(aic(ll, 2), 2), bic=round(bic(ll, 2), 2),
                ks_stat=round(ks_s, 4), ks_pvalue=round(ks_p, 4),
                log_likelihood=round(ll, 2),
                expoente=round(shape, 4),
            ))
    except Exception:
        pass

    if not resultados:
        # Fallback seguro
        dummy = DistribuicaoFit(
            nome="Normal (fallback)", parametros={},
            aic=999, bic=999, ks_stat=1, ks_pvalue=0,
            log_likelihood=-999, expoente=2.0,
        )
        return dummy, [dummy]

    resultados.sort(key=lambda d: d.aic)
    return resultados[0], resultados


# ══════════════════════════════════════════════════════════════════════
# CORRELAÇÃO H(desmatamento) × H(vazão)
# ══════════════════════════════════════════════════════════════════════

def hurst_demat_para_bacia(estacao: Dict) -> float:
    """Calcula uma referência ilustrativa a partir de totais regionais do PRODES."""
    # PRODES histórico (km²/ano) — dados reais 2000-2025
    prodes = np.array([
        18226, 18165, 21651, 25396, 27772, 19014, 14286, 11651,
        12911, 7464,  7000,  6418,  4571,  5891,  5012,  6207,
        7893,  6947,  7536,  10129, 10851, 13235, 11568, 9001,
        7200,  5796
    ], dtype=float)

    # Ponderar pelo percentual de desmatamento da bacia relativo ao total
    peso = min(estacao.get("prodes_area_km2", 5000) / 100000, 1.0)
    serie_ponderada = prodes * peso + prodes * (1 - peso) * 0.3

    if HAS_FRACTAL:
        try:
            return float(estimate_hurst(serie_ponderada))
        except Exception:
            pass

    # Fallback: H empírico calibrado
    return 0.72 + (peso - 0.5) * 0.1


def nivel_alerta(H_vazao: float, H_demat: float, delta_h: float) -> Tuple[str, bool, str]:
    """
    Determina nível de alerta hidrológico baseado em:
      · H_vazao vs H_demat: divergência indica alteração
      · delta_h: multifractalidade indica não-linearidade
    """
    divergencia = abs(H_vazao - H_demat)

    if divergencia > 0.25 and delta_h > 0.30:
        return "CRÍTICO", True, (
            "ALERTA: O regime hidrológico desta sub-bacia foi estruturalmente alterado. "
            "O expoente de Hurst da vazão diverge significativamente do desmatamento, "
            "indicando que o rio não responde mais de forma previsível. "
            "Secas e cheias extremas são mais prováveis. "
            "Impacto direto em TIs ribeirinhas e comunidades de várzea."
        )
    elif divergencia > 0.15 or delta_h > 0.25:
        return "ALTERADO", True, (
            "Divergência detectada entre regime hidrológico e desmatamento. "
            "Possível início de alteração estrutural. Monitoramento intensificado."
        )
    elif divergencia > 0.08 or delta_h > 0.18:
        return "MONITORAR", False, (
            "Sinal de alerta incipiente. O sistema ainda está dentro dos "
            "parâmetros históricos mas mostra tendência de mudança."
        )
    return "OK", False, "Regime hidrológico compatível com o padrão histórico da bacia."


# ══════════════════════════════════════════════════════════════════════
# PREDIÇÃO 90 DIAS (reutiliza arfima_predict do fractal_engine)
# ══════════════════════════════════════════════════════════════════════

def prever_90d(serie: SerieHidro, H: float, dist: DistribuicaoFit) -> Dict:
    """
    Predição de vazão para os próximos 90 dias.
    Usa ARFIMA (já implementado no fractal_engine) e incorpora
    a distribuição vencedora para calcular intervalos de confiança.
    """
    Q = serie.array[-365:] if serie.n >= 365 else serie.array

    try:
        if HAS_FRACTAL:
            pred = arfima_predict(Q, steps=90, H=H)
        else:
            # Fallback: naive + ruído proporcional ao Hurst
            last = float(Q[-1])
            pred = np.array([last * (1 + np.random.normal(0, 0.05)) for _ in range(90)])
    except Exception:
        last = float(Q.mean())
        pred = np.full(90, last)

    # Intervalo de confiança baseado na distribuição vencedora
    # Lévy: IC mais largo (caudas pesadas), Normal: IC padrão
    fator_ic = 2.0 if dist.nome == "Normal (Gaussiana)" else \
               2.5 if dist.nome == "Log-Normal" else \
               3.2 if dist.nome == "Pareto Generalizada" else \
               3.8  # Lévy estável

    sigma_pred = float(Q.std()) * fator_ic / math.sqrt(90)

    return {
        "horizonte_dias":  90,
        "vazao_media_m3s": round(float(pred.mean()), 1),
        "vazao_min_m3s":   round(float(pred.min() - sigma_pred), 1),
        "vazao_max_m3s":   round(float(pred.max() + sigma_pred), 1),
        "ic_90pct_inf":    round(float(pred.mean()) - 1.645 * sigma_pred, 1),
        "ic_90pct_sup":    round(float(pred.mean()) + 1.645 * sigma_pred, 1),
        "distribuicao":    dist.nome,
        "expoente":        dist.expoente,
        "nota":            (
            "IC mais largo que o clássico porque a distribuição vencedora "
            "tem caudas pesadas — eventos extremos são mais prováveis."
            if dist.nome not in ("Normal (Gaussiana)", "Log-Normal") else
            "Intervalo de confiança padrão (distribuição simétrica)."
        ),
    }


# ══════════════════════════════════════════════════════════════════════
# ENGINE PRINCIPAL
# ══════════════════════════════════════════════════════════════════════

class HydroEngine:
    """
    Analisa todas as estações ANA e retorna HydroAnalysis completo.
    Reutiliza fractal_engine para Hurst, implementa MFDFA e backtest aqui.
    """

    def analisar_estacao(
        self,
        estacao: Dict,
        usar_real: bool = False,
        n_anos: int = 8,
    ) -> HydroAnalysis:
        logger.info(f"HydroEngine: analisando {estacao['nome']} ({estacao['rio']})")

        # 1. Carregar série
        if usar_real:
            serie = load_hidroweb(estacao["codigo"], anos_back=n_anos)
            if serie is None:
                raise HidroWebIndisponivel(f"Sem série válida para a estação {estacao['codigo']}.")
        else:
            serie = generate_synthetic_hydro(estacao, n_anos=n_anos)

        Q = serie.array

        # 2. Hurst da vazão
        if HAS_FRACTAL:
            try:
                # Usar retornos log (diferenças) para evitar inflação do H por tendência
                Q_ret = np.diff(np.log(Q + 1))
                H_vazao = float(estimate_hurst(Q_ret))
            except Exception:
                H_vazao = float(np.clip(hurst_rs(Q), 0.01, 0.99))
        else:
            H_vazao = 0.70

        # Totais regionais escalonados não substituem observações por bacia.
        H_demat = None if usar_real else hurst_demat_para_bacia(estacao)

        # 4. MFDFA
        mfdfa_result = mfdfa(Q)

        # 5. Backtest de distribuição
        dist_venc, todas_dist = backtest_distribuicao(Q)
        logger.info(f"  Distribuição vencedora: {dist_venc.nome} "
                    f"(AIC={dist_venc.aic}, α={dist_venc.expoente})")

        # 6. Nível de alerta
        if H_demat is None:
            nivel, tem_alerta = "INDETERMINADO", False
            interp = "Indicadores de vazão observados. Comparação indisponível sem uma série de desmatamento da bacia."
        else:
            nivel, tem_alerta, interp = nivel_alerta(H_vazao, H_demat, mfdfa_result.delta_h)

        # 7. Predição 90 dias
        pred = prever_90d(serie, H_vazao, dist_venc)
        base_date = date.fromisoformat(serie.datas[-1])
        horizon_end = base_date + timedelta(days=90)
        pred.update(
            data_base=base_date.isoformat(), fim_horizonte=horizon_end.isoformat(),
            horizonte_encerrado=horizon_end < datetime.now(timezone.utc).date(),
        )

        return HydroAnalysis(
            estacao=estacao,
            serie=serie,
            hurst_vazao=round(H_vazao, 4),
            hurst_demat=round(H_demat, 4) if H_demat is not None else None,
            delta_h=round(abs(H_vazao - H_demat), 4) if H_demat is not None else None,
            mfdfa=mfdfa_result,
            dist_vencedora=dist_venc,
            todas_dist=todas_dist,
            alerta_hidro=tem_alerta,
            nivel_alerta=nivel,
            interpretacao=interp,
            predicao_90d=pred,
        )

    def analisar_todas(
        self, usar_real: bool = False
    ) -> List[HydroAnalysis]:
        resultados = []
        for est in ESTACOES_ANA:
            try:
                r = self.analisar_estacao(est, usar_real=usar_real)
                resultados.append(r)
                logger.info(
                    f"  {est['nome']}: H_vazao={r.hurst_vazao} "
                    f"H_demat={r.hurst_demat} "
                    f"dist={r.dist_vencedora.nome} "
                    f"nivel={r.nivel_alerta}"
                )
            except Exception as e:
                logger.error(f"  {est['nome']}: erro — {e}")
        if usar_real and not resultados:
            raise HidroWebIndisponivel("Nenhuma estação forneceu uma série válida.")
        return resultados


def gerar_relatorio_hidro(analises: List[HydroAnalysis]) -> str:
    now   = datetime.now().strftime("%Y-%m-%d %H:%M")
    criticos  = [a for a in analises if a.nivel_alerta == "CRÍTICO"]
    alterados = [a for a in analises if a.nivel_alerta == "ALTERADO"]

    lines = [
        "╔══════════════════════════════════════════════════════════════════╗",
        "║    ANÁLISE HIDROLÓGICA · AMAZÔNIA · ENGINE GAIA                  ║",
        f"║    {now:<62}║",
        "╚══════════════════════════════════════════════════════════════════╝",
        "",
        f"  Fontes das séries   : {', '.join(sorted({a.serie.fonte for a in analises})) or 'sem séries'}",
        f"  Estações analisadas : {len(analises)}",
        f"  CRÍTICO             : {len(criticos)}",
        f"  ALTERADO            : {len(alterados)}",
        "",
        "━"*66,
        "  ESTAÇÕES ANALISADAS",
        "━"*66,
    ]
    for a in analises:
        referencia = "indisponível" if a.hurst_demat is None else str(a.hurst_demat)
        lines += [
            f"\n  [{a.nivel_alerta}] {a.estacao['nome']} · {a.estacao['rio']}",
            f"    H_vazão  : {a.hurst_vazao}",
            f"    H_demat  : {referencia}",
            f"    Δh MFDFA : {a.mfdfa.delta_h} — {a.mfdfa.regime}",
            f"    Dist.    : {a.dist_vencedora.nome} · α={a.dist_vencedora.expoente}",
            f"    AIC      : {a.dist_vencedora.aic}",
            f"    TIs      : {', '.join(a.estacao.get('impacto_ti', [])) or 'Nenhuma'}",
            f"    Hash     : {a.hash_analise}",
            f"    Projeção de {a.predicao_90d['data_base']} a {a.predicao_90d['fim_horizonte']}"
            f"{' (horizonte encerrado)' if a.predicao_90d['horizonte_encerrado'] else ''}: "
            f"{a.predicao_90d['vazao_media_m3s']} m³/s "
            f"IC90: [{a.predicao_90d['ic_90pct_inf']}, {a.predicao_90d['ic_90pct_sup']}]",
            f"    → {a.interpretacao}",
        ]

    lines += [
        "",
        "━"*66,
        "  METODOLOGIA",
        "━"*66,
        "  · Hurst via R/S + DFA (fractal_engine.py reutilizado)",
        "  · MFDFA q∈{-4,-3,-2,-1,0.5,1,2,3,4}: espectro multifractal",
        "  · Backtest: Normal, Lévy estável, Pareto GP, Log-Normal",
        "  · Seleção por AIC (Akaike Information Criterion)",
        "  · Cenário de demonstração usa referência regional ilustrativa de desmatamento",
        "  · Predição ARFIMA 90 dias com IC da distribuição vencedora",
        "",
        "╔══════════════════════════════════════════════════════════════════╗",
        "║  GAIA · HydroEngine · TheTRIBE                                  ║",
        "╚══════════════════════════════════════════════════════════════════╝",
    ]
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    try:
        from fastapi import Query as FQ, HTTPException
        from fastapi.responses import PlainTextResponse

        @app.get("/api/hidro/analise")
        def hidro_analise(
            codigo: str  = FQ("todas", description="Código ANA ou 'todas'"),
            sandbox: bool = FQ(True),
        ):
            """Análise hidrológica com MFDFA e backtest de distribuição"""
            try:
                engine = HydroEngine()
                if codigo == "todas":
                    analises = engine.analisar_todas(usar_real=not sandbox)
                else:
                    est = next((e for e in ESTACOES_ANA if e["codigo"] == codigo), None)
                    if not est:
                        raise HTTPException(404, f"Estação {codigo} não encontrada")
                    analises = [engine.analisar_estacao(est, usar_real=not sandbox)]

                return {
                    "timestamp": datetime.now().isoformat(),
                    "sandbox": sandbox,
                    "estacoes":  len(analises),
                    "criticos":  sum(1 for a in analises if a.nivel_alerta == "CRÍTICO"),
                    "alterados": sum(1 for a in analises if a.nivel_alerta == "ALTERADO"),
                    "analises":  [a.to_dict() for a in analises],
                    "estacoes_indisponiveis": sorted(
                        {est["codigo"] for est in ESTACOES_ANA} -
                        {a.estacao["codigo"] for a in analises}
                    ) if codigo == "todas" else [],
                }
            except HTTPException:
                raise
            except HidroWebIndisponivel as exc:
                raise HTTPException(503, str(exc)) from exc
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.get("/api/hidro/report", response_class=PlainTextResponse)
        def hidro_report(sandbox: bool = FQ(True)):
            """Relatório hidrológico completo"""
            try:
                engine   = HydroEngine()
                analises = engine.analisar_todas(usar_real=not sandbox)
                return gerar_relatorio_hidro(analises)
            except HidroWebIndisponivel as exc:
                raise HTTPException(503, str(exc)) from exc
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.get("/api/hidro/estacoes")
        def hidro_estacoes():
            """Lista todas as estações monitoradas"""
            return {"estacoes": ESTACOES_ANA}

        logger.info("HydroEngine: endpoints em /api/hidro/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    os.environ.setdefault("ENV", "local")
    os.environ.setdefault("SQLITE_PATH", ":memory:")

    print("="*66)
    print("GAIA · HydroEngine · Amazônia")
    print("="*66)

    engine   = HydroEngine()
    analises = engine.analisar_todas(usar_real=False)

    print(gerar_relatorio_hidro(analises))

    print("\n\nRESUMO BACKTEST DE DISTRIBUIÇÕES:")
    print("-"*50)
    for a in analises:
        print(f"\n{a.estacao['nome']} ({a.estacao['rio']}):")
        print(f"  Vencedora: {a.dist_vencedora.nome}")
        print(f"  Expoente α: {a.dist_vencedora.expoente}")
        print(f"  AIC: {a.dist_vencedora.aic}")
        print(f"  H vazão: {a.hurst_vazao} | H demat: {a.hurst_demat}")
        print(f"  MFDFA Δh: {a.mfdfa.delta_h} → {a.mfdfa.regime}")
        for d in a.todas_dist:
            tag = " ← VENCEDORA" if d.nome == a.dist_vencedora.nome else ""
            print(f"    {d.nome:<25} AIC={d.aic:>8.1f} α={d.expoente}{tag}")
