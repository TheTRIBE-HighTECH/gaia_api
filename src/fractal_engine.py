"""
Fractal Engine v2 - Predição Ambiental com ARFIMA + Hurst
Corrige o problema de R² negativo da versão anterior.

Problemas resolvidos:
1. Predição fractal sem escala → ARFIMA calibrado por Hurst
2. Dados sintéticos sem estrutura → Simulação realista do PRODES
3. Série imprevisível detectada → Regime de monitoramento honesto
"""
import os as _os, sys as _sys
_ROOT_DIR = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT_DIR, _os.path.join(_ROOT_DIR, "src")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)



import numpy as np
import pandas as pd
from scipy import stats
from scipy.signal import periodogram
from sklearn.metrics import r2_score, mean_squared_error, mean_absolute_error
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

# ─────────────────────────────────────────────
# 1. GERADOR DE DADOS SINTÉTICOS REALISTAS
# ─────────────────────────────────────────────

def generate_prodes_like_series(n=120, seed=42):
    """
    Gera série mensal que replica estrutura real do PRODES (2000-2010):
    - Sazonalidade: pico set-nov (estação seca amazônica)
    - Tendência de queda 2004→2010
    - Eventos extremos (anos El Niño amplificam)
    - Autocorrelação positiva (memória longa, Hurst ~0.7)
    """
    rng = np.random.default_rng(seed)
    t = np.arange(n)

    # Tendência decrescente (política de combate ao desmatamento)
    trend = 2500 * np.exp(-0.015 * t)

    # Sazonalidade anual (pico agosto-outubro = meses 8-10)
    season = 800 * np.sin(2 * np.pi * (t % 12 - 2) / 12)

    # Memória longa via processo fracionário simples (fGn aproximado)
    # Método de Wood-Chan simplificado
    fgn = _generate_fgn(n, H=0.72, rng=rng)

    # Ruído com cauda gorda (eventos extremos — El Niño)
    noise = rng.standard_t(df=4, size=n) * 200

    series = trend + season + fgn * 300 + noise
    series = np.maximum(series, 50)  # desmatamento nunca é negativo

    dates = pd.date_range("2000-01", periods=n, freq="ME")
    return pd.Series(series, index=dates, name="deforestation_km2")


def _generate_fgn(n, H=0.7, rng=None):
    """Fractional Gaussian Noise via método espectral (Davies-Harte)"""
    if rng is None:
        rng = np.random.default_rng()

    # Autocovariância do fGn
    k = np.arange(n)
    gamma = 0.5 * (np.abs(k - 1) ** (2 * H) - 2 * np.abs(k) ** (2 * H) + np.abs(k + 1) ** (2 * H))
    gamma[0] = 1.0

    # Circulante embedding
    row = np.concatenate([gamma, gamma[-2:0:-1]])
    eigenvalues = np.real(np.fft.fft(row))
    eigenvalues = np.maximum(eigenvalues, 0)

    # Gerar ruído complexo
    z = rng.standard_normal(len(row)) + 1j * rng.standard_normal(len(row))
    z[0] = np.sqrt(2) * np.real(z[0])
    z[len(row) // 2] = np.sqrt(2) * np.real(z[len(row) // 2])

    fgn_full = np.real(np.fft.ifft(np.sqrt(eigenvalues) * z))
    return fgn_full[:n]


# ─────────────────────────────────────────────
# 2. ESTIMAÇÃO DO EXPOENTE DE HURST
# ─────────────────────────────────────────────

def hurst_rs(series):
    """R/S Analysis — método clássico de Hurst"""
    n = len(series)
    lags = np.unique(np.floor(np.logspace(np.log10(10), np.log10(n // 2), 20)).astype(int))

    rs_values = []
    valid_lags = []

    for lag in lags:
        sub_rs = []
        for start in range(0, n - lag, lag):
            chunk = series[start:start + lag]
            if len(chunk) < 5:
                continue
            mean_c = np.mean(chunk)
            devs = np.cumsum(chunk - mean_c)
            R = np.max(devs) - np.min(devs)
            S = np.std(chunk, ddof=1)
            if S > 0:
                sub_rs.append(R / S)
        if sub_rs:
            rs_values.append(np.mean(sub_rs))
            valid_lags.append(lag)

    if len(valid_lags) < 5:
        return 0.5

    log_lags = np.log(valid_lags)
    log_rs = np.log(rs_values)
    H, _, _, _, _ = stats.linregress(log_lags, log_rs)
    return float(np.clip(H, 0.01, 0.99))


def hurst_dfa(series):
    """Detrended Fluctuation Analysis — mais robusto para séries curtas"""
    n = len(series)
    y = np.cumsum(series - np.mean(series))
    scales = np.unique(np.floor(np.logspace(np.log10(10), np.log10(n // 4), 15)).astype(int))

    fluctuations = []
    valid_scales = []

    for s in scales:
        n_windows = n // s
        if n_windows < 2:
            continue
        f2 = []
        for i in range(n_windows):
            segment = y[i * s:(i + 1) * s]
            x = np.arange(s)
            poly = np.polyfit(x, segment, 1)
            trend = np.polyval(poly, x)
            f2.append(np.mean((segment - trend) ** 2))
        fluctuation = np.sqrt(np.mean(f2))
        if fluctuation > 0:
            fluctuations.append(fluctuation)
            valid_scales.append(s)

    if len(valid_scales) < 5:
        return 0.5

    H, _, _, _, _ = stats.linregress(np.log(valid_scales), np.log(fluctuations))
    return float(np.clip(H, 0.01, 0.99))


def estimate_hurst(series):
    """Combina R/S e DFA — média ponderada"""
    return _hurst_components(series)["H_mean"]


def _hurst_components(series):
    h_rs = hurst_rs(series)
    h_dfa = hurst_dfa(series)
    # DFA tem peso maior (mais estável para n < 200)
    return {"H_rs": h_rs, "H_dfa": h_dfa, "H_mean": 0.35 * h_rs + 0.65 * h_dfa}


# ─────────────────────────────────────────────
# 3. ARFIMA SIMPLIFICADO (d = H - 0.5)
# ─────────────────────────────────────────────

def arfima_diff(series, d):
    """
    Diferenciação fracionária (core do ARFIMA).
    Transforma série com memória longa em processo estacionário de curto prazo.
    d = H - 0.5  para séries com memória longa (H > 0.5)
    """
    n = len(series)
    # Coeficientes binomiais generalizados
    weights = np.zeros(n)
    weights[0] = 1.0
    for k in range(1, n):
        weights[k] = -weights[k - 1] * (d - k + 1) / k

    # Aplicar como filtro (convolução)
    result = np.zeros(n)
    for t in range(n):
        result[t] = np.dot(weights[:t + 1][::-1], series[:t + 1])
    return result


def arfima_predict(train, steps, H):
    """
    Predição ARFIMA:
    1. Diferencia a série com d = H - 0.5
    2. Ajusta AR(p) no resíduo estacionário
    3. Inverte a diferenciação fracionária
    """
    d = max(0.0, H - 0.5)

    # Normalizar para estabilidade numérica
    mu = np.mean(train)
    sigma = np.std(train) + 1e-10
    train_norm = (train - mu) / sigma

    # Diferenciação fracionária
    if d > 0.05:
        diff_series = arfima_diff(train_norm, d)
    else:
        diff_series = train_norm.copy()

    # AR(p) no resíduo — p determinado por AIC simplificado
    p = _select_ar_order(diff_series, max_p=8)
    ar_coefs = _fit_ar(diff_series, p)

    # Predição step-by-step
    history = list(diff_series)
    predictions_diff = []

    for _ in range(steps):
        lag_values = history[-p:][::-1] if p > 0 else [0]
        pred = float(np.dot(ar_coefs, lag_values))
        # Clamp para evitar explosão
        pred = np.clip(pred, -5, 5)
        predictions_diff.append(pred)
        history.append(pred)

    # Inversão da diferenciação fracionária
    if d > 0.05:
        # Reconstrução: X_t = fracdiff^{-1}(Y_t)
        # Usando acumulação ponderada
        inv_weights = np.zeros(len(train_norm) + steps)
        inv_weights[0] = 1.0
        for k in range(1, len(inv_weights)):
            inv_weights[k] = inv_weights[k - 1] * (d + k - 1) / k

        full_diff = np.concatenate([diff_series, predictions_diff])
        full_orig = np.zeros(len(full_diff))
        for t in range(len(full_diff)):
            full_orig[t] = np.dot(inv_weights[:t + 1][::-1], full_diff[:t + 1])

        preds_norm = full_orig[len(train_norm):]
    else:
        preds_norm = np.array(predictions_diff)

    # Desnormalizar
    preds = preds_norm * sigma + mu
    return preds


def _select_ar_order(series, max_p=8):
    """Seleção de ordem AR via AIC simplificado"""
    n = len(series)
    best_aic = np.inf
    best_p = 1

    for p in range(1, min(max_p + 1, n // 4)):
        try:
            coefs = _fit_ar(series, p)
            resid = series[p:] - np.array([
                np.dot(coefs, series[i:i + p][::-1])
                for i in range(len(series) - p)
            ])
            sigma2 = np.var(resid) + 1e-10
            aic = n * np.log(sigma2) + 2 * p
            if aic < best_aic:
                best_aic = aic
                best_p = p
        except Exception:
            pass

    return best_p


def _fit_ar(series, p):
    """OLS para coeficientes AR(p)"""
    n = len(series)
    if n <= p:
        return np.zeros(p)

    X = np.array([series[i:n - p + i] for i in range(p)]).T
    y = series[p:]

    try:
        coefs, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
        return coefs
    except Exception:
        return np.zeros(p)


# ─────────────────────────────────────────────
# 4. REGIME DE DECISÃO
# ─────────────────────────────────────────────

def classify_regime(H):
    """
    Classifica o regime da série e define estratégia de predição.
    Honesto sobre imprevisibilidade — Demônio de Laplace não existe.
    """
    if H < 0.4:
        return {
            "regime": "ANTI-PERSISTENTE",
            "strategy": "MONITOR",  # não prever — série reverte rápido
            "description": "Série reverte à média rapidamente. Predição além de 1-2 passos é ruído.",
            "predictable_horizon": 2
        }
    elif H < 0.6:
        return {
            "regime": "ALEATÓRIO (Browniano)",
            "strategy": "ARIMA",
            "description": "Sem memória longa significativa. Modelos ARIMA clássicos adequados.",
            "predictable_horizon": 6
        }
    elif H < 0.8:
        return {
            "regime": "MEMÓRIA LONGA (Persistente)",
            "strategy": "ARFIMA",
            "description": "Série tem memória. Tendências passadas influenciam futuro. ARFIMA ótimo.",
            "predictable_horizon": 12
        }
    else:
        return {
            "regime": "FORTEMENTE PERSISTENTE",
            "strategy": "ARFIMA+TREND",
            "description": "Alta persistência. Componente de tendência dominante. Atenção a quebras estruturais.",
            "predictable_horizon": 18
        }


# ─────────────────────────────────────────────
# 5. BACKTESTING WALK-FORWARD
# ─────────────────────────────────────────────

def walk_forward_backtest(series, train_size=0.7, horizon=6):
    """
    Walk-forward: treina em janela deslizante, prediz horizonte fixo.
    Retorna métricas reais e comparação com baseline.
    """
    n = len(series)
    values = series.values
    initial_train = int(n * train_size)

    all_true = []
    all_pred_arfima = []
    all_pred_baseline = []

    H_estimates = []

    step = max(1, horizon // 2)

    for start in range(initial_train, n - horizon + 1, step):
        train = values[:start]
        test = values[start:start + horizon]

        if len(test) < horizon:
            break

        # Estimar Hurst no treino
        H = estimate_hurst(train)
        H_estimates.append(H)
        regime = classify_regime(H)

        # Predição ARFIMA
        try:
            if regime["strategy"] in ("ARFIMA", "ARFIMA+TREND"):
                preds = arfima_predict(train, horizon, H)
            else:
                # ARIMA simples (AR com d=0)
                preds = arfima_predict(train, horizon, 0.5)
        except Exception:
            preds = np.full(horizon, np.mean(train))

        # Baseline: last-value (naive forecast)
        baseline = np.full(horizon, train[-1])

        all_true.extend(test)
        all_pred_arfima.extend(preds[:len(test)])
        all_pred_baseline.extend(baseline[:len(test)])

    all_true = np.array(all_true)
    all_pred_arfima = np.array(all_pred_arfima)
    all_pred_baseline = np.array(all_pred_baseline)

    # Métricas
    if len(all_true) < 2:
        raise ValueError("Série sem dados suficientes para avaliar a previsão.")
    r2_model = r2_score(all_true, all_pred_arfima)
    r2_baseline = r2_score(all_true, all_pred_baseline)
    rmse_model = np.sqrt(mean_squared_error(all_true, all_pred_arfima))
    rmse_baseline = np.sqrt(mean_squared_error(all_true, all_pred_baseline))
    mae_model = mean_absolute_error(all_true, all_pred_arfima)

    # Skill score: melhora relativa sobre naive
    skill_score = 1 - (rmse_model / (rmse_baseline + 1e-10))

    return {
        "H_mean": float(np.mean(H_estimates)),
        "H_std": float(np.std(H_estimates)),
        "regime": classify_regime(np.mean(H_estimates)),
        "r2_model": float(r2_model),
        "r2_baseline": float(r2_baseline),
        "rmse_model": float(rmse_model),
        "rmse_baseline": float(rmse_baseline),
        "mae_model": float(mae_model),
        "skill_score": float(skill_score),
        "n_windows": len(H_estimates),
        "y_true": all_true,
        "y_pred": all_pred_arfima,
        "y_baseline": all_pred_baseline
    }


# ─────────────────────────────────────────────
# 6. MAIN — DEMONSTRAÇÃO COMPLETA
# ─────────────────────────────────────────────

def run_full_demo():
    print("=" * 65)
    print("  FRACTAL ENGINE v2 — ARFIMA + HURST + BACKTESTING REAL")
    print("=" * 65)

    # Gerar séries realistas
    series_prodes = generate_prodes_like_series(n=120, seed=42)
    series_garimpo = generate_prodes_like_series(n=96, seed=7)   # mais curta
    series_noise = pd.Series(
        np.random.default_rng(99).standard_normal(80) * 100 + 500,
        name="pure_noise"
    )

    datasets = [
        ("PRODES-like (desmatamento)", series_prodes),
        ("Garimpo-like (área afetada)", series_garimpo),
        ("Série imprevisível (ruído)", series_noise),
    ]

    results = []

    for name, series in datasets:
        print(f"\n{'─'*65}")
        print(f"  SÉRIE: {name}  (n={len(series)})")
        print(f"{'─'*65}")

        # Estimativa global de Hurst
        H = estimate_hurst(series.values)
        regime = classify_regime(H)

        print(f"  Expoente de Hurst : {H:.3f}")
        print(f"  Regime            : {regime['regime']}")
        print(f"  Estratégia        : {regime['strategy']}")
        print(f"  Horizonte viável  : {regime['predictable_horizon']} meses")
        print(f"  → {regime['description']}")

        # Teste gaussianidade
        _, p_jb = stats.jarque_bera(series.values)
        is_gaussian = p_jb > 0.05
        print(f"  Gaussiana?        : {'Sim' if is_gaussian else 'Não'} (JB p={p_jb:.4f})")

        # Backtesting
        bt = walk_forward_backtest(series, train_size=0.70, horizon=6)

        print(f"\n  BACKTESTING (walk-forward, horizonte=6 meses):")
        print(f"  R² modelo         : {bt['r2_model']:+.4f}")
        print(f"  R² baseline naive : {bt['r2_baseline']:+.4f}")
        print(f"  RMSE modelo       : {bt['rmse_model']:.2f} km²")
        print(f"  RMSE baseline     : {bt['rmse_baseline']:.2f} km²")
        print(f"  Skill Score       : {bt['skill_score']:+.3f}  {'✅ Melhor que naive' if bt['skill_score'] > 0 else '⚠️ Não supera naive'}")
        print(f"  Janelas testadas  : {bt['n_windows']}")

        # Avaliação
        if bt['skill_score'] > 0.1:
            verdict = "✅ APROVADO — predição operacional"
        elif bt['skill_score'] > 0:
            verdict = "🔶 MARGINAL — útil com cautela"
        else:
            verdict = "🔴 MONITORAR — predição não confiável neste horizonte"

        print(f"  Veredito          : {verdict}")
        results.append({"name": name, "H": H, "regime": regime["regime"], **bt})

    # Sumário final
    print(f"\n{'='*65}")
    print("  SUMÁRIO PARA IBAMA/FUNAI")
    print(f"{'='*65}")
    for r in results:
        skill = r['skill_score']
        bar = "█" * max(0, int(skill * 20)) if skill > 0 else "░" * 5
        print(f"  {r['name'][:35]:<35} | H={r['H']:.2f} | Skill={skill:+.2f} {bar}")

    print(f"\n{'─'*65}")
    print("  NOTA EPISTEMOLÓGICA (Demônio de Laplace):")
    print("  Hurst mede memória, não determinismo. O engine pode")
    print("  prever a direção e magnitude provável — não o ponto")
    print("  exato. Incerteza honesta é operacionalmente superior")
    print("  a falsa precisão.")
    print(f"{'='*65}\n")

    return results


if __name__ == "__main__":
    run_full_demo()


# ── Aliases para compatibilidade com api.py e testes ──────────────────
def generate_prodes_series(n=120, H_target=0.72, seed=42):
    """Alias de generate_prodes_like_series com parâmetro H_target"""
    import numpy as np
    rng = np.random.default_rng(seed)
    import pandas as pd
    t = np.arange(n)
    trend  = 2500 * np.exp(-0.015 * t)
    season = 800  * np.sin(2 * np.pi * (t % 12 - 2) / 12)
    fgn    = _generate_fgn(n, H_target, rng)
    noise  = rng.standard_t(df=4, size=n) * 180
    s = trend + season + fgn * 280 + noise
    s = np.maximum(s, 30)
    return pd.Series(s, index=pd.date_range("2000-01", periods=n, freq="ME"),
                     name="deforestation_km2")

def test_gaussianity(x):
    """Testa normalidade da série"""
    if len(x) < 4 or np.all(x == x[0]):
        return {
            "is_gaussian": False,
            "jarque_bera_p": None,
            "skewness": None,
            "excess_kurtosis": None,
        }
    _, p_jb = stats.jarque_bera(x)
    return {
        "is_gaussian":    bool(p_jb > 0.05),
        "jarque_bera_p":  float(p_jb),
        "skewness":       round(float(stats.skew(x)), 3),
        "excess_kurtosis":round(float(stats.kurtosis(x)), 3),
    }

def run_analysis(series, name="série", persist=True):
    """Roda análise completa e persiste métricas"""
    logger.info(f"Analisando '{name}' (n={len(series)})")
    if len(series) < 20 or not np.isfinite(series.values).all():
        raise ValueError("A análise requer ao menos 20 observações finitas.")

    gauss  = test_gaussianity(series.values)
    h_info = _hurst_components(series.values)
    regime = classify_regime(h_info["H_mean"])
    horizon = 6
    bt = walk_forward_backtest(series, horizon=horizon)
    verdict = ("✅ APROVADO" if bt["skill_score"] > 0.10 else
               "🔶 MARGINAL" if bt["skill_score"] > 0   else "🔴 MONITORAR")
    result = {
        **{key: value for key, value in bt.items()
           if key not in {"y_true", "y_pred", "y_baseline"}},
        **h_info,
        "name": name,
        "series_name": name,
        "n": len(series),
        "n_samples": len(series),
        "horizon": horizon,
        "gaussianity": gauss,
        "regime": regime,
        "verdict": verdict,
    }
    if persist:
        try:
            from database import db
            db.save_fractal_metrics(result)
        except Exception as e:
            logger.warning(f"Não persistiu métricas: {e}")
    return result

logger = __import__("logging").getLogger("envmon")
