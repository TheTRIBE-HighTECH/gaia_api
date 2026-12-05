"""src/analysis.py — Análise de grilagem + relatório WWF"""
import hashlib, json, os, sys
from datetime import datetime
from typing import List, Dict, Optional
import numpy as np
import pandas as pd

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path: sys.path.insert(0, _p)

from config.settings import config, logger
from database import db

def analyze(alerts: List[Dict]) -> Dict:
    if not alerts: return {"error":"sem alertas"}
    df = pd.DataFrame(alerts)
    df["area_ha"]    = pd.to_numeric(df["area_ha"],    errors="coerce").fillna(0)
    df["risk_score"] = pd.to_numeric(df["risk_score"], errors="coerce").fillna(0)
    df["alert_date"] = pd.to_datetime(df["alert_date"], errors="coerce")
    df["mes"]        = df["alert_date"].dt.month.fillna(0).astype(int)

    ti_df  = df[df["overlap_ti"].notna()].copy()
    uc_df  = df[df["overlap_uc"].notna()].copy()
    crit_df= df[df["nivel_risco"]=="CRÍTICO"].copy()

    ti_by = ti_df.groupby("overlap_ti").agg(
        alertas=("id","count"), area_ha=("area_ha","sum"), risco_medio=("risk_score","mean")
    ).round(2).to_dict("index") if not ti_df.empty else {}

    uc_by = uc_df.groupby("overlap_uc").agg(
        alertas=("id","count"), area_ha=("area_ha","sum")
    ).round(2).to_dict("index") if not uc_df.empty else {}

    top10 = []
    if not crit_df.empty:
        for c in crit_df.nlargest(10,"area_ha")[
            ["id","lon","lat","area_ha","tipo_pressao","estado",
             "overlap_ti","alert_date","hash_integridade"]].to_dict("records"):
            c["alert_date"] = str(c["alert_date"])[:10]
            top10.append(c)

    monthly  = df.groupby("mes").agg(alertas=("id","count"), area_ha=("area_ha","sum"))
    total_m  = monthly["alertas"].sum()
    pct_seca = round(float(
        monthly.loc[monthly.index.isin([6,7,8,9,10]),"alertas"].sum() / total_m * 100
    ), 1) if total_m > 0 else 0

    dataset_hash = hashlib.sha256(
        json.dumps(sorted([a["id"] for a in alerts])).encode()
    ).hexdigest()[:32]

    return {
        "resumo": {
            "total_alertas":         len(df),
            "area_total_ha":         round(float(df["area_ha"].sum()), 1),
            "area_critica_ha":       round(float(df[df["nivel_risco"].isin(["CRÍTICO","ALTO"])]["area_ha"].sum()), 1),
            "pct_em_area_protegida": round(float((df["overlap_ti"].notna()|df["overlap_uc"].notna()).sum()/len(df)*100), 1),
            "estados_afetados":      df.groupby("estado")["area_ha"].sum().nlargest(5).round(1).to_dict(),
            "data_analise":          datetime.now().strftime("%Y-%m-%d %H:%M"),
            "dataset_hash":          dataset_hash,
            "fonte": "PRODES/DETER-INPE + FIRMS + geometrias FUNAI/MMA",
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
            "pico_meses": monthly.nlargest(3,"alertas").index.tolist(),
        },
    }

def build_wwf_report(a: Dict) -> str:
    s  = a["resumo"]; ti = a["ti_violations"]
    uc = a["uc_violations"]; cr = a["criticos"]; sz = a["sazonalidade"]
    lines = [
        "╔══════════════════════════════════════════════════════════════════╗",
        "║    RELATÓRIO DE MONITORAMENTO — GRILAGEM E DESMATAMENTO ILEGAL   ║",
        f"║    Amazônia Legal · {s['data_analise']:<44}║",
        "║    Destinatário: WWF-Brasil / IBAMA / FUNAI                      ║",
        "╚══════════════════════════════════════════════════════════════════╝",
        "", f"  Hash dataset  : {s['dataset_hash']}",
        f"  Fonte         : {s['fonte']}",
        "", "━"*66, "  SUMÁRIO",  "━"*66,
        f"  Total alertas        : {s['total_alertas']:,}",
        f"  Área total           : {s['area_total_ha']:,.1f} ha",
        f"  Área CRÍTICO/ALTO    : {s['area_critica_ha']:,.1f} ha",
        f"  Em área protegida    : {s['pct_em_area_protegida']}%",
        "", "  Estados:"
    ]
    for est, area in s["estados_afetados"].items():
        lines.append(f"    • {est}: {area:,.0f} ha")
    lines += ["", "━"*66, "  VIOLAÇÕES EM TI  [Art. 231 CF/88]", "━"*66,
              f"  Alertas: {ti['total']}  |  Área: {ti['area_total_ha']:,.1f} ha  |  Críticos: {ti['criticos']}"]
    for nome, d in ti["por_ti"].items():
        lines.append(f"    ► {nome}: {d['alertas']} alertas · {d['area_ha']:,.0f} ha")
    lines += ["", "━"*66, "  VIOLAÇÕES EM UC", "━"*66,
              f"  Alertas: {uc['total']}  |  Área: {uc['area_total_ha']:,.1f} ha"]
    lines += ["", "━"*66, "  TOP 10 CASOS CRÍTICOS", "━"*66]
    for i, c in enumerate(cr["top_casos"], 1):
        ti_f = f" ⚠ TI:{c['overlap_ti']}" if c.get("overlap_ti") else ""
        lines += [f"  [{i:02d}] {c['id']}  {c['lat']:.4f}°,{c['lon']:.4f}°  {c['area_ha']:,.0f}ha  {c['estado']}{ti_f}"]
    lines += ["", "━"*66, "  SAZONALIDADE", "━"*66,
              f"  {sz['pct_estacao_seca']}% dos alertas na estação seca (jun-out)",
              "", "━"*66, "  RECOMENDAÇÕES", "━"*66,
              f"  1. MPF: {cr['total']} casos críticos para inquérito",
              "  2. IBAMA/PF: cruzar top-10 com CAR/SICAR",
              "  3. FUNAI: reforço em Ituna/Itatá e Uru-Eu-Wau-Wau",
              "  4. PF: operação ago-set (pico histórico)",
              "", "  Sistema: código + hashes disponíveis para auditoria.",
              "╔══════════════════════════════════════════════════════════════════╗",
              "║  EnvMon v2 · IBAMA · FUNAI · WWF-Brasil · FIRMS/NASA           ║",
              "╚══════════════════════════════════════════════════════════════════╝"]
    return "\n".join(lines)

def run(alerts=None, print_report=True, save_csv="") -> Dict:
    if alerts is None:
        from ingestion import ingest
        alerts = ingest(sandbox=True, persist=False)
    result = analyze(alerts)
    if print_report: print(build_wwf_report(result))
    if save_csv:
        df = pd.DataFrame(alerts)
        crit = df[df["nivel_risco"]=="CRÍTICO"].sort_values("area_ha", ascending=False)
        crit.to_csv(save_csv, index=False)
    return result

if __name__ == "__main__":
    run(save_csv="/tmp/casos_criticos.csv")
