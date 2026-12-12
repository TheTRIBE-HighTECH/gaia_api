"""src/analysis.py — Análise de grilagem + relatório WWF"""
import os
import sys
from datetime import datetime, timezone
from typing import List, Dict
import numpy as np
import pandas as pd

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path: sys.path.insert(0, _p)

if __package__:
    from .ingestion import DETER_SOURCE, OVERLAP_METHOD, PRODES_SOURCE, SANDBOX_SOURCE
    from .ingestion import alert_dataset_hash, ingest
else:
    from ingestion import DETER_SOURCE, OVERLAP_METHOD, PRODES_SOURCE, SANDBOX_SOURCE
    from ingestion import alert_dataset_hash, ingest


def _records(frame):
    return frame.astype(object).where(frame.notna(), None).to_dict("records")


def analyze(alerts: List[Dict]) -> Dict:
    if not alerts:
        return {"error": "sem alertas"}

    df = pd.DataFrame(alerts).replace([np.inf, -np.inf], np.nan)
    dataset_hash = alert_dataset_hash(_records(df))
    df = df.reindex(columns=[
        "id", "alert_date", "lon", "lat", "area_ha", "tipo_pressao", "estado",
        "overlap_ti", "overlap_uc", "risk_score", "nivel_risco", "hash_integridade",
        "fonte", "metodo_overlap",
    ])
    for name in ("area_ha", "risk_score", "lat", "lon"):
        df[name] = pd.to_numeric(df[name], errors="coerce").replace([np.inf, -np.inf], np.nan)
    df[["area_ha", "risk_score"]] = df[["area_ha", "risk_score"]].fillna(0)
    for name in ("estado", "overlap_ti", "overlap_uc", "fonte", "metodo_overlap"):
        df[name] = df[name].astype("string").str.strip().replace("", pd.NA)
    known_bbox_source = df["fonte"].isin([DETER_SOURCE, PRODES_SOURCE, SANDBOX_SOURCE])
    df.loc[known_bbox_source & df["metodo_overlap"].isna(), "metodo_overlap"] = OVERLAP_METHOD

    raw_dates = df["alert_date"].astype("string")
    annual = raw_dates.str.fullmatch(r"[1-9]\d{3}", na=False)
    dated = pd.to_datetime(raw_dates.where(~annual), errors="coerce", format="ISO8601", utc=True)
    df["alert_date"] = dated.dt.strftime("%Y-%m-%d").where(~annual, raw_dates)
    df["mes"] = dated.dt.month.astype("Int64")

    sources = sorted(df["fonte"].dropna().unique().tolist())
    overlap_methods = sorted(df["metodo_overlap"].dropna().unique().tolist())
    recorded_dates = df["alert_date"].dropna()
    period = {
        "inicio": recorded_dates.min() if not recorded_dates.empty else None,
        "fim": recorded_dates.max() if not recorded_dates.empty else None,
    }

    ti_df = df[df["overlap_ti"].notna()]
    uc_df = df[df["overlap_uc"].notna()]
    crit_df = df[df["nivel_risco"] == "CRÍTICO"]

    ti_by = ti_df.groupby("overlap_ti").agg(
        alertas=("id","count"), area_ha=("area_ha","sum"), risco_medio=("risk_score","mean")
    ).round(2).to_dict("index") if not ti_df.empty else {}

    uc_by = uc_df.groupby("overlap_uc").agg(
        alertas=("id","count"), area_ha=("area_ha","sum")
    ).round(2).to_dict("index") if not uc_df.empty else {}

    top10 = _records(crit_df.nlargest(10, "area_ha")[[
        "id", "lon", "lat", "area_ha", "tipo_pressao", "estado", "overlap_ti",
        "alert_date", "hash_integridade", "fonte", "metodo_overlap",
    ]])

    monthly = df.groupby("mes").size()
    total_m = monthly.sum()
    dry_season_count = monthly.loc[monthly.index.isin([6, 7, 8, 9, 10])].sum()
    pct_seca = round(float(dry_season_count / total_m * 100), 1) if total_m else 0

    return {
        "resumo": {
            "total_alertas":         len(df),
            "area_total_ha":         round(float(df["area_ha"].sum()), 1),
            "area_critica_ha":       round(float(df[df["nivel_risco"].isin(["CRÍTICO","ALTO"])]["area_ha"].sum()), 1),
            "pct_em_area_protegida": round(float((df["overlap_ti"].notna()|df["overlap_uc"].notna()).sum()/len(df)*100), 1),
            "estados_afetados":      df.groupby("estado")["area_ha"].sum().nlargest(5).round(1).to_dict(),
            "data_analise":          datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "dataset_hash":          dataset_hash,
            "fonte":                 " + ".join(sources) or "Fonte não informada",
            "fontes":                sources,
            "periodo":               period,
            "metodos_overlap":       overlap_methods,
            "inclui_simulacao":      SANDBOX_SOURCE in sources,
        },
        "ti_violations": {
            "total": len(ti_df),
            "area_total_ha": round(float(ti_df["area_ha"].sum()), 1),
            "criticos": int((ti_df["nivel_risco"]=="CRÍTICO").sum()),
            "por_ti": ti_by,
        },
        "uc_violations": {
            "total": len(uc_df),
            "area_total_ha": round(float(uc_df["area_ha"].sum()), 1),
            "por_uc": uc_by,
        },
        "criticos": {
            "total": len(crit_df),
            "area_total_ha": round(float(crit_df["area_ha"].sum()), 1),
            "por_estado": crit_df.groupby("estado")["area_ha"].sum().round(1).to_dict() if not crit_df.empty else {},
            "top_casos": top10,
        },
        "sazonalidade": {
            "pct_estacao_seca": pct_seca,
            "pico_meses": monthly.nlargest(3).index.tolist(),
        },
    }

def build_wwf_report(a: Dict) -> str:
    if "error" in a:
        return "Nenhum alerta no período consultado.\n"

    s = a["resumo"]
    ti = a["ti_violations"]
    uc = a["uc_violations"]
    cr = a["criticos"]
    sz = a["sazonalidade"]
    period = s["periodo"]
    lines = [
        "╔══════════════════════════════════════════════════════════════════╗",
        "║    RELATÓRIO DE MONITORAMENTO AMBIENTAL                            ║",
        f"║    Amazônia Legal · {s['data_analise']:<44}║",
        "║    Destinatário: WWF-Brasil / IBAMA / FUNAI                      ║",
        "╚══════════════════════════════════════════════════════════════════╝",
        "", f"  Hash dos registros {s['dataset_hash']}",
        f"  Fonte         {s['fonte']}",
        f"  Período       {period['inicio'] or 'indisponível'} a {period['fim'] or 'indisponível'}",
    ]
    if s["inclui_simulacao"]:
        lines.append("  Dados simulados para demonstração.")
    if OVERLAP_METHOD in s["metodos_overlap"]:
        lines.append("  TI e UC avaliadas por caixas delimitadoras aproximadas.")
    lines += [
        "", "━"*66, "  SUMÁRIO",  "━"*66,
        f"  Total alertas        : {s['total_alertas']:,}",
        f"  Área total           : {s['area_total_ha']:,.1f} ha",
        f"  Área CRÍTICO/ALTO    : {s['area_critica_ha']:,.1f} ha",
        f"  Com indicação de TI/UC: {s['pct_em_area_protegida']}%",
        "", "  Estados:"
    ]
    for est, area in s["estados_afetados"].items():
        lines.append(f"    • {est}: {area:,.0f} ha")
    lines += ["", "━"*66, "  ALERTAS COM INDICAÇÃO DE TERRA INDÍGENA", "━"*66,
              f"  Alertas: {ti['total']}  |  Área: {ti['area_total_ha']:,.1f} ha  |  Críticos: {ti['criticos']}"]
    for nome, d in ti["por_ti"].items():
        lines.append(f"    ► {nome}: {d['alertas']} alertas · {d['area_ha']:,.0f} ha")
    lines += ["", "━"*66, "  ALERTAS COM INDICAÇÃO DE UNIDADE DE CONSERVAÇÃO", "━"*66,
              f"  Alertas: {uc['total']}  |  Área: {uc['area_total_ha']:,.1f} ha"]
    lines += ["", "━"*66, "  TOP 10 CASOS CRÍTICOS", "━"*66]
    for i, c in enumerate(cr["top_casos"], 1):
        ti_f = f" ⚠ TI:{c['overlap_ti']}" if c.get("overlap_ti") else ""
        location = "coordenadas indisponíveis"
        if c["lat"] is not None and c["lon"] is not None:
            location = f"{c['lat']:.4f}°,{c['lon']:.4f}°"
        lines.append(
            f"  [{i:02d}] {c['id']}  {location}  {c['area_ha']:.0f} ha  "
            f"{c['estado'] or 'UF indisponível'}{ti_f}"
        )
    lines += ["", "━"*66, "  SAZONALIDADE", "━"*66,
              f"  {sz['pct_estacao_seca']}% dos alertas datados na estação seca (jun-out)",
              "╚══════════════════════════════════════════════════════════════════╝"]
    return "\n".join(lines)

def run(alerts=None, print_report=True, save_csv="") -> Dict:
    if alerts is None:
        alerts = ingest(sandbox=True, persist=False)
    result = analyze(alerts)
    if print_report: print(build_wwf_report(result))
    if save_csv:
        df = pd.DataFrame(alerts)
        if alerts:
            df = df[df["nivel_risco"] == "CRÍTICO"].sort_values("area_ha", ascending=False)
        df.to_csv(save_csv, index=False)
    return result

if __name__ == "__main__":
    run(save_csv="/tmp/casos_criticos.csv")
