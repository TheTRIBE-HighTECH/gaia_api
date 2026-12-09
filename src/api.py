"""src/api.py — REST API + Dashboard visual · Cloud Run ready"""
import os, sys
from datetime import datetime

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path: sys.path.insert(0, _p)

try:
    from fastapi import FastAPI, HTTPException, BackgroundTasks, Query, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import HTMLResponse, PlainTextResponse
    import uvicorn
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False

from config.settings import config, logger, ENV
from database import db
from ingestion import ingest
from analysis import analyze, build_wwf_report

# ─────────────────────────────────────────────────────────────────────
HOME_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>EnvMon · Amazônia</title>
<link href="https://fonts.googleapis.com/css2?family=Space+Mono:wght@400;700&family=Fraunces:ital,wght@0,300;0,700;1,300&display=swap" rel="stylesheet">
<style>
:root{--bg:#0a0f0a;--surface:#111a11;--border:#1e2e1e;--green:#3ddc68;--green2:#1a6b33;--green3:#0d3318;--amber:#f5a623;--red:#e05252;--blue:#4fc3f7;--text:#c8e6c9;--muted:#4a7a4f;--white:#eef5ee}
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--text);font-family:'Space Mono',monospace;min-height:100vh;overflow-x:hidden}
body::after{content:'';position:fixed;inset:0;background-image:linear-gradient(var(--border) 1px,transparent 1px),linear-gradient(90deg,var(--border) 1px,transparent 1px);background-size:48px 48px;pointer-events:none;z-index:0;opacity:.35}
.wrap{position:relative;z-index:1;max-width:1100px;margin:0 auto;padding:0 32px}
header{padding:40px 0 0;border-bottom:1px solid var(--border)}
.header-inner{display:flex;align-items:flex-end;justify-content:space-between;padding-bottom:24px;gap:24px;flex-wrap:wrap}
.logo-eyebrow{font-size:10px;letter-spacing:.3em;text-transform:uppercase;color:var(--muted)}
.logo-title{font-family:'Fraunces',serif;font-size:clamp(36px,6vw,64px);font-weight:700;color:var(--green);line-height:1}
.logo-sub{font-size:11px;color:var(--muted);letter-spacing:.15em;margin-top:6px}
.status-pill{display:flex;align-items:center;gap:8px;background:var(--green3);border:1px solid var(--green2);padding:8px 16px;font-size:12px;color:var(--green);white-space:nowrap}
.dot{width:8px;height:8px;border-radius:50%;background:var(--green);animation:pulse 2s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.4;transform:scale(.8)}}
.hero{padding:56px 0 40px;border-bottom:1px solid var(--border)}
.hero-label{font-size:10px;letter-spacing:.4em;text-transform:uppercase;color:var(--muted);margin-bottom:16px}
.hero-text{font-family:'Fraunces',serif;font-size:clamp(16px,2.5vw,24px);font-weight:300;color:var(--white);line-height:1.6;max-width:760px}
.hero-text em{font-style:italic;color:var(--green)}
.stats{display:grid;grid-template-columns:repeat(4,1fr);border-bottom:1px solid var(--border)}
.stat{padding:28px 20px;border-right:1px solid var(--border);position:relative;overflow:hidden;transition:background .2s}
.stat:last-child{border-right:none}
.stat:hover{background:var(--surface)}
.stat::before{content:'';position:absolute;top:0;left:0;right:0;height:2px;background:var(--green);transform:scaleX(0);transform-origin:left;transition:transform .3s}
.stat:hover::before{transform:scaleX(1)}
.stat-label{font-size:9px;letter-spacing:.3em;text-transform:uppercase;color:var(--muted);margin-bottom:10px}
.stat-value{font-family:'Fraunces',serif;font-size:32px;font-weight:700;color:var(--green);line-height:1}
.stat-value.amber{color:var(--amber)}.stat-value.red{color:var(--red)}.stat-value.blue{color:var(--blue)}
.stat-desc{font-size:10px;color:var(--muted);margin-top:6px}
.section{padding:48px 0;border-bottom:1px solid var(--border)}
.section-header{display:flex;align-items:baseline;gap:16px;margin-bottom:28px}
.section-title{font-family:'Fraunces',serif;font-size:20px;font-weight:700;color:var(--white)}
.section-line{flex:1;height:1px;background:var(--border)}
.section-badge{font-size:9px;letter-spacing:.2em;padding:3px 8px;border:1px solid var(--green2);color:var(--green);text-transform:uppercase}

/* endpoints grid */
.endpoints{display:grid;grid-template-columns:repeat(2,1fr);gap:1px;background:var(--border);border:1px solid var(--border)}
.endpoint{background:var(--bg);padding:18px 22px;display:flex;flex-direction:column;gap:6px;text-decoration:none;transition:background .15s}
.endpoint:hover{background:var(--surface)}
.endpoint:hover .ep-arrow{opacity:1;transform:translateX(0)}
.ep-top{display:flex;align-items:center;gap:10px}
.ep-method{font-size:9px;letter-spacing:.2em;padding:3px 7px;background:var(--green3);color:var(--green);border:1px solid var(--green2)}
.ep-method.post{background:#1a1500;color:var(--amber);border-color:#5a4000}
.ep-method.sat{background:#0d1a2e;color:var(--blue);border-color:#1a3a5a}
.ep-path{font-size:13px;color:var(--white);font-weight:700}
.ep-arrow{margin-left:auto;color:var(--green);opacity:0;transform:translateX(-8px);transition:all .2s;font-size:16px}
.ep-desc{font-size:11px;color:var(--muted);line-height:1.5;padding-left:2px}

/* GAIA Fusion section */
.gaia-fusion-banner{background:linear-gradient(135deg,#0d1a2e 0%,var(--green3) 100%);border:1px solid #1a3a5a;padding:32px;margin-bottom:1px;display:grid;grid-template-columns:1fr auto;gap:24px;align-items:center}
.gaia-fusion-title{font-family:'Fraunces',serif;font-size:28px;font-weight:700;color:var(--blue);margin-bottom:6px}
.gaia-fusion-sub{font-size:12px;color:#7ab8d4;line-height:1.6}
.gaia-fusion-badges{display:flex;flex-wrap:wrap;gap:6px;justify-content:flex-end}
.sat-badge{font-size:9px;letter-spacing:.2em;padding:4px 10px;border:1px solid #1a3a5a;color:var(--blue);background:#0d1a2e;white-space:nowrap}

/* sources */
.sources{display:grid;grid-template-columns:repeat(3,1fr);gap:1px;background:var(--border);border:1px solid var(--border)}
.source{background:var(--bg);padding:22px;transition:background .15s}
.source:hover{background:var(--surface)}
.source-tag{font-size:9px;letter-spacing:.3em;text-transform:uppercase;color:var(--green);margin-bottom:8px}
.source-tag.blue{color:var(--blue)}
.source-name{font-family:'Fraunces',serif;font-size:17px;color:var(--white);margin-bottom:6px}
.source-desc{font-size:11px;color:var(--muted);line-height:1.6}

/* stack */
.stack{display:flex;flex-wrap:wrap;gap:8px}
.tag{font-size:10px;letter-spacing:.15em;padding:5px 11px;border:1px solid var(--border);color:var(--muted);background:var(--surface);transition:all .15s}
.tag:hover{border-color:var(--green2);color:var(--green);background:var(--green3)}
.tag.blue-tag:hover{border-color:#1a3a5a;color:var(--blue);background:#0d1a2e}

/* footer */
footer{padding:28px 0;display:flex;justify-content:space-between;align-items:center;font-size:10px;color:var(--muted);letter-spacing:.1em}
.footer-links{display:flex;gap:20px}
.footer-links a{color:var(--muted);text-decoration:none;transition:color .15s}
.footer-links a:hover{color:var(--green)}

@keyframes scan{0%{top:-2px}100%{top:100%}}
.scan-line{position:fixed;left:0;right:0;height:1px;background:linear-gradient(90deg,transparent,var(--green),transparent);opacity:.07;animation:scan 8s linear infinite;pointer-events:none;z-index:2}
@media(max-width:768px){
  .stats{grid-template-columns:repeat(2,1fr)}
  .endpoints{grid-template-columns:1fr}
  .sources{grid-template-columns:1fr}
  .gaia-fusion-banner{grid-template-columns:1fr}
  .gaia-fusion-badges{justify-content:flex-start}
}
</style>
</head>
<body>
<div class="scan-line"></div>
<div class="wrap">

<header>
  <div class="header-inner">
    <div class="logo">
      <span class="logo-eyebrow">Sistema de Monitoramento Ambiental · Projeto GAIA · TheTRIBE</span>
      <div class="logo-title">EnvMon</div>
      <span class="logo-sub">v2.0 · Amazônia Legal · southamerica-east1</span>
    </div>
    <div class="status-pill">
      <div class="dot"></div>
      <span id="status-text">VERIFICANDO...</span>
    </div>
  </div>
</header>

<div class="hero">
  <div class="hero-label">// missão</div>
  <p class="hero-text">
    Detecção de <em>desmatamento ilegal</em> e grilagem na Amazônia Legal.<br>
    Engine fractal <em>Hurst/ARFIMA</em> · Fusão satelital <em>GAIA Fusion</em>.<br>
    Dados INPE/DETER · NASA FIRMS · Amazonia-1 · Landsat · MODIS.<br>
    Entregável: WWF-Brasil · IBAMA · FUNAI.
  </p>
</div>

<div class="stats">
  <div class="stat">
    <div class="stat-label">// cobertura</div>
    <div class="stat-value">9M+</div>
    <div class="stat-desc">km² monitorados</div>
  </div>
  <div class="stat">
    <div class="stat-label">// resolução</div>
    <div class="stat-value amber">375m</div>
    <div class="stat-desc">VIIRS/FIRMS (focos de calor)</div>
  </div>
  <div class="stat">
    <div class="stat-label">// latência</div>
    <div class="stat-value amber">~3h</div>
    <div class="stat-desc">FIRMS near real-time</div>
  </div>
  <div class="stat">
    <div class="stat-label">// fontes</div>
    <div class="stat-value blue">5</div>
    <div class="stat-desc">satélites + APIs fusionados</div>
  </div>
</div>

<div class="section">
  <div class="section-header">
    <span class="section-title">GAIA Fusion · Fusão Satelital</span>
    <div class="section-line"></div>
    <span class="section-badge">novo</span>
  </div>

  <div class="gaia-fusion-banner">
    <div>
      <div class="gaia-fusion-title">GAIA Fusion</div>
      <div class="gaia-fusion-sub">
        Satellite Data Fusion Engine · Amazonia-1 + Landsat + MODIS + NASA FIRMS<br>
        Detecção de focos de calor, NDVI baixo, estresse de vegetação.<br>
        Cruzamento automático com Terras Indígenas e Unidades de Conservação.
      </div>
    </div>
    <div class="gaia-fusion-badges">
      <span class="sat-badge">🛰 Amazonia-1</span>
      <span class="sat-badge">🛰 Landsat 8</span>
      <span class="sat-badge">🛰 MODIS</span>
      <span class="sat-badge">🔥 NASA FIRMS</span>
      <span class="sat-badge">🌿 GEE</span>
    </div>
  </div>

  <div class="endpoints">
    <a class="endpoint" href="/api/gaia/amazon">
      <div class="ep-top">
        <span class="ep-method sat">GET</span>
        <span class="ep-path">/api/gaia/amazon</span>
        <span class="ep-arrow">→</span>
      </div>
      <span class="ep-desc">Fusão satelital — Amazônia · FIRMS + GEE + DETER</span>
    </a>
    <a class="endpoint" href="/api/gaia/cerrado">
      <div class="ep-top">
        <span class="ep-method sat">GET</span>
        <span class="ep-path">/api/gaia/cerrado</span>
        <span class="ep-arrow">→</span>
      </div>
      <span class="ep-desc">Fusão satelital — Cerrado</span>
    </a>
    <a class="endpoint" href="/api/gaia/pantanal">
      <div class="ep-top">
        <span class="ep-method sat">GET</span>
        <span class="ep-path">/api/gaia/pantanal</span>
        <span class="ep-arrow">→</span>
      </div>
      <span class="ep-desc">Fusão satelital — Pantanal</span>
    </a>
    <a class="endpoint" href="/api/gaia/atlantic_forest">
      <div class="ep-top">
        <span class="ep-method sat">GET</span>
        <span class="ep-path">/api/gaia/atlantic_forest</span>
        <span class="ep-arrow">→</span>
      </div>
      <span class="ep-desc">Fusão satelital — Mata Atlântica</span>
    </a>
  </div>
</div>

<div class="section">
  <div class="section-header">
    <span class="section-title">Endpoints EnvMon</span>
    <div class="section-line"></div>
  </div>
  <div class="endpoints">
    <a class="endpoint" href="/health">
      <div class="ep-top"><span class="ep-method">GET</span><span class="ep-path">/health</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Status do sistema, versão e timestamp</span>
    </a>
    <a class="endpoint" href="/api/summary">
      <div class="ep-top"><span class="ep-method">GET</span><span class="ep-path">/api/summary</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Resumo de alertas dos últimos 30 dias</span>
    </a>
    <a class="endpoint" href="/api/alerts/critical">
      <div class="ep-top"><span class="ep-method">GET</span><span class="ep-path">/api/alerts/critical</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Top 20 alertas críticos por área afetada</span>
    </a>
    <a class="endpoint" href="/api/report/wwf">
      <div class="ep-top"><span class="ep-method">GET</span><span class="ep-path">/api/report/wwf</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Relatório completo WWF/IBAMA/FUNAI</span>
    </a>
    <a class="endpoint" href="/api/report/json">
      <div class="ep-top"><span class="ep-method">GET</span><span class="ep-path">/api/report/json</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Relatório estruturado em JSON</span>
    </a>
    <a class="endpoint" href="/api/fractal">
      <div class="ep-top"><span class="ep-method">GET</span><span class="ep-path">/api/fractal</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Análise Hurst/ARFIMA — engine preditivo fractal</span>
    </a>
    <a class="endpoint" href="/docs">
      <div class="ep-top"><span class="ep-method">GET</span><span class="ep-path">/docs</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Swagger UI — documentação interativa</span>
    </a>
    <a class="endpoint" href="/api/grilagem">
      <div class="ep-top"><span class="ep-method" style="background:#1a0a00;color:#ff6b35;border-color:#5a2000;">DET</span><span class="ep-path">/api/grilagem</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Detecção de padrões de grilagem — assinatura temporal</span>
    </a>
    <a class="endpoint" href="/api/grilagem/report">
      <div class="ep-top"><span class="ep-method" style="background:#1a0a00;color:#ff6b35;border-color:#5a2000;">DET</span><span class="ep-path">/api/grilagem/report</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Relatório técnico-jurídico de grilagem para MPF/IBAMA</span>
    </a>
    <a class="endpoint" href="/api/forense/hotspots">
      <div class="ep-top"><span class="ep-method" style="background:#1a0505;color:#ff4444;border-color:#5a0000;">FOR</span><span class="ep-path">/api/forense/hotspots</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Top 10 hotspots críticos para análise forense prioritária</span>
    </a>
    <a class="endpoint" href="/api/forense/timeline?lat=-6.0&lon=-53.0&raio=5">
      <div class="ep-top"><span class="ep-method" style="background:#1a0505;color:#ff4444;border-color:#5a0000;">FOR</span><span class="ep-path">/api/forense/timeline</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Linha do tempo forense por coordenada — para MPF/IBAMA</span>
    </a>
    <a class="endpoint" href="/api/forecast/expansion?horizonte=90&sandbox=false">
      <div class="ep-top"><span class="ep-method" style="background:#1a001a;color:#ce93d8;border-color:#4a0072;">PRD</span><span class="ep-path">/api/forecast/expansion</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Predição de próxima frente — vetores Hurst + gravity model</span>
    </a>
    <a class="endpoint" href="/api/deter/status">
      <div class="ep-top"><span class="ep-method">GET</span><span class="ep-path">/api/deter/status</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Status do cache DETER real (dados INPE)</span>
    </a>
    <a class="endpoint" href="#" style="opacity:.5;cursor:default;">
      <div class="ep-top"><span class="ep-method post">POST</span><span class="ep-path">/api/ingest</span></div>
      <span class="ep-desc">Ingestão manual DETER — via curl ou Cloud Scheduler</span>
    </a>
  </div>
</div>

<div class="section">
  <div class="section-header">
    <span class="section-title">Fontes de Dados</span>
    <div class="section-line"></div>
  </div>
  <div class="sources">
    <div class="source">
      <div class="source-tag">// INPE</div>
      <div class="source-name">PRODES / DETER</div>
      <div class="source-desc">Desmatamento anual validado e alertas diários. Resolução mínima 3ha. Cobertura: Amazônia Legal.</div>
    </div>
    <div class="source">
      <div class="source-tag blue">// NASA</div>
      <div class="source-name">FIRMS · VIIRS · MODIS</div>
      <div class="source-desc">Focos de calor em tempo real. VIIRS 375m, latência ~3h. Fire Radiative Power para estimativa de área.</div>
    </div>
    <div class="source">
      <div class="source-tag blue">// INPE</div>
      <div class="source-name">Amazonia-1</div>
      <div class="source-desc">Satélite brasileiro. Imageamento óptico 60m. NDVI para detecção de desmatamento. Via Google Earth Engine.</div>
    </div>
    <div class="source">
      <div class="source-tag blue">// NASA/USGS</div>
      <div class="source-name">Landsat 8</div>
      <div class="source-desc">30m resolução. Thermal band ST_B10 para detecção de fogo. Revisita 16 dias. Via GEE.</div>
    </div>
    <div class="source">
      <div class="source-tag">// FUNAI</div>
      <div class="source-name">Terras Indígenas</div>
      <div class="source-desc">Geometrias oficiais. Cruzamento automático com todos os alertas DETER e FIRMS.</div>
    </div>
    <div class="source">
      <div class="source-tag">// MMA / ICMBio</div>
      <div class="source-name">Unidades de Conservação</div>
      <div class="source-desc">APAs, FLONAs, RESEXs. Violações detectadas e sinalizadas no relatório WWF.</div>
    </div>
  </div>
</div>

<div class="section">
  <div class="section-header">
    <span class="section-title">Stack</span>
    <div class="section-line"></div>
  </div>
  <div class="stack">
    <span class="tag">Python 3.12</span>
    <span class="tag">FastAPI</span>
    <span class="tag">PostgreSQL 15</span>
    <span class="tag">Cloud Run</span>
    <span class="tag">Cloud SQL</span>
    <span class="tag">Terraform</span>
    <span class="tag">Docker</span>
    <span class="tag blue-tag">ARFIMA</span>
    <span class="tag blue-tag">Hurst R/S + DFA</span>
    <span class="tag blue-tag">GAIA Fusion Fusion</span>
    <span class="tag blue-tag">NASA FIRMS</span>
    <span class="tag blue-tag">Google Earth Engine</span>
    <span class="tag blue-tag">Amazonia-1</span>
    <span class="tag">GeoPandas</span>
    <span class="tag">SHA-256</span>
    <span class="tag">Pub/Sub</span>
    <span class="tag">GitHub Actions</span>
    <span class="tag">southamerica-east1</span>
  </div>
</div>

<footer>
  <span id="footer-text">EnvMon v2 · Projeto GAIA · TheTRIBE</span>
  <div class="footer-links">
    <a href="/health">health</a>
    <a href="/docs">docs</a>
    <a href="/api/report/wwf">relatório</a>
    <a href="/api/gaia/amazon">gaia</a>
  </div>
</footer>

</div>
<script>
document.getElementById("footer-text").textContent =
  "EnvMon v2 · Projeto GAIA · TheTRIBE · " + new Date().getFullYear();

fetch("/health")
  .then(r => r.json())
  .then(d => {
    document.getElementById("status-text").textContent =
      "ONLINE · " + d.env.toUpperCase() + " · v" + d.version;
  })
  .catch(() => {
    const el = document.getElementById("status-text");
    el.textContent = "VERIFICANDO...";
  });
</script>
</body>
</html>"""

# ─────────────────────────────────────────────────────────────────────

if HAS_FASTAPI:
    app = FastAPI(
        title="EnvMon — Environmental Monitoring API",
        description="Sistema de monitoramento de desmatamento e grilagem na Amazônia",
        version="3.0.0",
        docs_url="/docs",
    )
    app.add_middleware(CORSMiddleware, allow_origins=["*"],
                       allow_methods=["GET","POST"], allow_headers=["*"])

    # Registrar endpoints GAIA Fusion e Grilagem
    try:
        from gaia_fusion import register_endpoints as reg_gaia
        reg_gaia(app)
    except Exception as e:
        logger.warning(f"GAIA Fusion endpoints: {e}")
    try:
        from grilagem_engine import register_endpoints as reg_grilagem
        reg_grilagem(app)
    except Exception as e:
        logger.warning(f"Grilagem endpoints: {e}")
    try:
        from forensic_timeline import register_endpoints as reg_forense
        reg_forense(app)
    except Exception as e:
        logger.warning(f"Forense endpoints: {e}")
    try:
        from expansion_forecast import register_endpoints as reg_forecast
        reg_forecast(app)
    except Exception as e:
        logger.warning(f"Forecast endpoints: {e}")
    try:
        from deter_real import register_endpoints as reg_deter
        reg_deter(app)
    except Exception as e:
        logger.warning(f"DETER real endpoints: {e}")
    try:
        from car_graph import register_endpoints as reg_car
        reg_car(app)
    except Exception as e:
        logger.warning(f"CAR endpoints: {e}")
    try:
        from hydro_engine import register_endpoints as reg_hydro
        reg_hydro(app)
    except Exception as e:
        logger.warning(f"Hydro endpoints: {e}")
    try:
        from analysis_ai import register_endpoints as reg_ai
        reg_ai(app)
    except Exception as e:
        logger.warning(f"AnalysisAI endpoints: {e}")
    try:
        from beneficiarios_engine import register_endpoints as reg_benef
        reg_benef(app)
    except Exception as e:
        logger.warning(f"Beneficiarios endpoints: {e}")
    try:
        from satellite_engine import register_endpoints as reg_sat
        reg_sat(app)
    except Exception as e:
        logger.warning(f"Satellite endpoints: {e}")
    try:
        from blockchain_custody import register_endpoints as reg_custody
        reg_custody(app)
    except Exception as e:
        logger.warning(f"BlockchainCustody endpoints: {e}")
    try:
        from dano_economico_engine import register_endpoints as reg_dano
        reg_dano(app)
    except Exception as e:
        logger.warning(f"DanoEconomico endpoints: {e}")
    try:
        from ml_engine import register_endpoints as reg_ml
        reg_ml(app)
    except Exception as e:
        logger.warning(f"MLEngine endpoints: {e}")
    try:
        from feedback_loop import register_endpoints as reg_fb
        reg_fb(app)
    except Exception as e:
        logger.warning(f"FeedbackLoop endpoints: {e}")
    try:
        from politico_engine import register_endpoints as reg_pol
        reg_pol(app)
    except Exception as e:
        logger.warning(f"PoliticoEngine endpoints: {e}")

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def home(): return HOME_HTML

    @app.get("/health")
    def health():
        return {"status":"ok","env":ENV,
                "timestamp":datetime.utcnow().isoformat(),"version":"3.0.0"}

    @app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
    def dashboard(request: Request):
        import os as _os
        dash_path = _os.path.join(_os.path.dirname(__file__), "gaia_dashboard.html")
        if not _os.path.exists(dash_path):
            return "<h1>Dashboard não encontrado</h1>"
        with open(dash_path) as f:
            html = f.read()
        # Injeta <meta name="api-base"> com a origem do request para auto-descoberta
        origin = str(request.base_url).rstrip("/")
        meta_tag = f'<meta name="api-base" content="{origin}">'
        html = html.replace("<head>", f"<head>\n  {meta_tag}", 1)
        return html


    @app.get("/api/summary")
    def summary(days: int = Query(30, ge=1, le=365)):
        try: return {"days":days,"summary":db.get_alerts_summary(days=days)}
        except Exception as e: raise HTTPException(500, str(e))

    @app.get("/api/alerts/critical")
    def critical_alerts(n: int = Query(20, ge=1, le=200),
                        nivel: str = Query("CRÍTICO")):
        try:
            alerts = db.get_top_alerts(n=n, nivel=nivel)
            return {"total":len(alerts),"alerts":alerts}
        except Exception as e: raise HTTPException(500, str(e))

    @app.post("/api/ingest")
    async def trigger_ingest(background_tasks: BackgroundTasks,
                             days_back: int = Query(7, ge=1, le=90),
                             sandbox: bool = Query(False)):
        job_id = datetime.utcnow().strftime("%Y%m%d%H%M%S")
        def _run():
            alerts = ingest(days_back=days_back, sandbox=sandbox, persist=True)
            logger.info(f"Job {job_id}: {len(alerts)} alertas")
        background_tasks.add_task(_run)
        return {"job_id":job_id,"status":"running","sandbox":sandbox,"days_back":days_back}

    @app.get("/api/report/wwf", response_class=PlainTextResponse)
    def wwf_report():
        try:
            alerts = ingest(sandbox=True, persist=False)
            return build_wwf_report(analyze(alerts))
        except Exception as e: raise HTTPException(500, str(e))

    @app.get("/api/report/json")
    def wwf_report_json():
        try:
            alerts = ingest(sandbox=True, persist=False)
            return analyze(alerts)
        except Exception as e: raise HTTPException(500, str(e))

    @app.get("/api/fractal")
    def fractal_analysis(n: int = Query(120, ge=60, le=300),
                         H_target: float = Query(0.72, ge=0.1, le=0.99)):
        try:
            from fractal_engine import generate_prodes_series, run_analysis as fa
            series = generate_prodes_series(n=n, H_target=H_target)
            result = fa(series, name=f"PRODES-like H={H_target}", persist=False)
            for k in ("y_true","y_pred","y_baseline"): result.pop(k, None)
            return result
        except Exception as e: raise HTTPException(500, str(e))

    # ──────────────────────────────────────────────────────────────────
    # ENDPOINT AGREGADO — alimenta o dashboard GAIA com dados sandbox
    # ──────────────────────────────────────────────────────────────────
    @app.get("/api/dashboard/data")
    def dashboard_data(sandbox: bool = Query(True)):
        """
        Retorna todos os dados necessários para o dashboard GAIA em formato
        JS-compatível. Cada chave corresponde a uma variável global do dashboard.
        Chaves com valor null indicam que o dashboard deve manter seu fallback.
        """
        import random as _rnd, hashlib as _hl, math as _math
        rng = _rnd.Random(42)
        result: dict = {}

        # ── PRODES (série histórica INPE) ────────────────────────────
        result["PRODES"] = [
            {"y":2000,"k":18226},{"y":2001,"k":18165},{"y":2002,"k":21651},
            {"y":2003,"k":25396},{"y":2004,"k":27772},{"y":2005,"k":19014},
            {"y":2006,"k":14286},{"y":2007,"k":11651},{"y":2008,"k":12911},
            {"y":2009,"k":7464}, {"y":2010,"k":7000}, {"y":2011,"k":6418},
            {"y":2012,"k":4571}, {"y":2013,"k":5891}, {"y":2014,"k":5012},
            {"y":2015,"k":6207}, {"y":2016,"k":7893}, {"y":2017,"k":6947},
            {"y":2018,"k":7536}, {"y":2019,"k":10129},{"y":2020,"k":10851},
            {"y":2021,"k":13235},{"y":2022,"k":11568},{"y":2023,"k":9001},
            {"y":2024,"k":7200}, {"y":2025,"k":5796},
        ]

        # ── TERRAS INDÍGENAS ─────────────────────────────────────────
        result["TIS"] = [
            {"id":"TI-001","nome":"Yanomami","lat":2.5,"lon":-63.0,
             "area":9664975,"pressao":"CRITICA","estado":"AM/RR"},
            {"id":"TI-002","nome":"Kayapo","lat":-6.0,"lon":-53.0,
             "area":11730000,"pressao":"ALTA","estado":"PA/MT"},
            {"id":"TI-003","nome":"Arariboia","lat":-4.2,"lon":-45.5,
             "area":413288,"pressao":"CRITICA","estado":"MA"},
            {"id":"TI-004","nome":"Uru-Eu-Wau-Wau","lat":-10.0,"lon":-62.5,
             "area":1867117,"pressao":"CRITICA","estado":"RO"},
            {"id":"TI-005","nome":"Ituna/Itata","lat":-2.8,"lon":-52.7,
             "area":142327,"pressao":"CRITICA","estado":"PA"},
            {"id":"TI-006","nome":"T.Bacaja","lat":-3.8,"lon":-51.5,
             "area":1650897,"pressao":"ALTA","estado":"PA"},
        ]

        # ── UNIDADES DE CONSERVAÇÃO ──────────────────────────────────
        result["UCS"] = [
            {"id":"UC-001","nome":"Jaú","lat":-1.9,"lon":-61.9,"area":2272000,"cat":"PI"},
            {"id":"UC-002","nome":"Juruena","lat":-9.5,"lon":-58.5,"area":1958020,"cat":"PN"},
            {"id":"UC-003","nome":"Mapinguari","lat":-8.5,"lon":-64.0,"area":1776914,"cat":"PN"},
            {"id":"UC-004","nome":"Pico da Neblina","lat":1.0,"lon":-66.0,"area":2200000,"cat":"PN"},
        ]

        # ── FRENTES DE PRESSÃO ───────────────────────────────────────
        _fnames = ["Arco do Desmatamento Sul","Rodovia Transamazônica",
                   "BR-319 Expansão","Garimpo Yanomami","Madeireiros Pará E"]
        _fcores = ["#e74c3c","#e67e22","#f39c12","#c0392b","#8e44ad"]
        result["FRENTES"] = [
            {"nome":n,"lat":round(-4.5-i*1.5,2),"lon":round(-55.0+i*2.0,2),
             "vel":round(rng.uniform(1.2,4.8),1),
             "hurst":round(rng.uniform(0.65,0.89),3),
             "cor":c,
             "p90":round(rng.uniform(2000,8000)),
             "p180":round(rng.uniform(4000,15000))}
            for i,(n,c) in enumerate(zip(_fnames,_fcores))
        ]

        # ── ALERTAS DETER (sandbox via ingestion) ────────────────────
        try:
            import sys as _sys, os as _os
            _sys.path.insert(0, _os.path.dirname(__file__))
            from ingestion import generate_sandbox_alerts
            raw = generate_sandbox_alerts(n=12, seed=42)
            result["ALERTAS"] = [{
                "id": a.get("id",""),
                "lat": a.get("lat",0.0), "lon": a.get("lon",0.0),
                "area_ha": round(a.get("area_ha",0.0),2),
                "nivel_risco": a.get("nivel_risco","ALTO"),
                "overlap_ti": bool(a.get("overlap_ti",False)),
                "tipo": a.get("tipo_pressao","DESMATAMENTO"),
                "score": round(float(a.get("risk_score",0.7)),3),
                "hash": a.get("hash_integridade",""),
            } for a in raw[:12]]
        except Exception as _e:
            logger.warning(f"dashboard/data ALERTAS: {_e}")
            result["ALERTAS"] = None

        # ── REDES CAR ────────────────────────────────────────────────
        result["REDES"] = [
            {"id":f"REDE-{i+1:03d}",
             "lat":round(-5.0-i*1.2,2),"lon":round(-53.0+i*1.5,2),
             "n":rng.randint(4,18),
             "area":round(rng.uniform(500,8000)),
             "score":round(rng.uniform(0.6,0.95),2)}
            for i in range(5)
        ]

        # ── ESTAÇÕES HIDROLÓGICAS ────────────────────────────────────
        try:
            from hydro_engine import HydroEngine
            _he = HydroEngine()
            _analises = _he.analisar_todas(usar_real=False)
            hidro_out = []
            for a in _analises:
                d = a.to_dict()
                est = d.get("estacao", {})
                mfdfa = d.get("mfdfa", {})
                dv = d.get("dist_vencedora", {})
                hidro_out.append({
                    "id":   est.get("codigo",""),
                    "nome": est.get("nome",""),
                    "rio":  est.get("rio",""),
                    "lat":  est.get("lat",0.0),
                    "lon":  est.get("lon",0.0),
                    "estado": est.get("estado",""),
                    "H_vazao": round(float(d.get("hurst_vazao",0.72)),3),
                    "H_demat": round(float(d.get("hurst_demat",0.68)),3),
                    "MFDFA":   round(float(mfdfa.get("delta_h",0.3)),3) if isinstance(mfdfa,dict) else 0.3,
                    "Levy":    round(float(dv.get("expoente",1.5)),2) if isinstance(dv,dict) else 1.5,
                    "nivel_alerta": d.get("nivel_alerta","NORMAL"),
                })
            result["ESTACOES_HIDRO"] = hidro_out
        except Exception as _e:
            logger.warning(f"dashboard/data HIDRO: {_e}")
            result["ESTACOES_HIDRO"] = None

        # ── FEEDBACK STATS ───────────────────────────────────────────
        try:
            from feedback_loop import init_db as _fb_init
            _conn = _fb_init()
            _total = _conn.execute("SELECT COUNT(*) FROM feedback_records").fetchone()[0]
            _conf  = _conn.execute(
                "SELECT COUNT(*) FROM feedback_records WHERE confirmado=1"
            ).fetchone()[0]
            _conn.close()
            result["FEEDBACK_STATS"] = {
                "total": _total,
                "confirmados": _conf,
                "taxa_conf": round(_conf/max(_total,1),3),
                "historico": [],
                "por_tipo": {},
            }
        except Exception as _e:
            logger.warning(f"dashboard/data FEEDBACK: {_e}")
            result["FEEDBACK_STATS"] = None

        # ── ML ENGINE ────────────────────────────────────────────────
        try:
            from ml_engine import MLEngine
            _ml = MLEngine()
            _ml_raw = _ml.analisar_patch(-8.0, -53.0, "PA", sandbox=True)
            from dataclasses import asdict as _asdict
            result["ML_ALERTAS"] = [
                {"id": a.id, "lat": a.lat, "lon": a.lon,
                 "area_ha": round(a.area_ha,2), "tipo": a.tipo,
                 "nivel_risco": a.nivel_risco, "overlap_ti": a.overlap_ti,
                 "score": round(a.score,3)}
                for a in _ml_raw
            ]
            result["ML_STATUS"] = {
                "modo": _ml.segmenter.modo,
                "modelo": _ml.segmenter.model_ver,
                "treinado": False,
            }
        except Exception as _e:
            logger.warning(f"dashboard/data ML: {_e}")
            result["ML_ALERTAS"] = None
            result["ML_STATUS"] = None

        # ── SATÉLITE ─────────────────────────────────────────────────
        try:
            from satellite_engine import SatelliteEngine
            _sat = SatelliteEngine()
            _sat_raw = _sat.analisar_tile(-8.0, -53.0, 30, "PA", sandbox=True)
            from dataclasses import asdict as _asdict2
            result["SAT_DATA"] = [
                {"id": a.id, "lat": a.lat, "lon": a.lon,
                 "area_ha": round(a.area_ha,2), "tipo": a.tipo,
                 "nivel_risco": a.nivel_risco,
                 "score": round(a.score,3), "overlap_ti": a.overlap_ti}
                for a in _sat_raw
            ]
        except Exception as _e:
            logger.warning(f"dashboard/data SAT: {_e}")
            result["SAT_DATA"] = None

        # ── POLÍTICO ─────────────────────────────────────────────────
        try:
            from politico_engine import PoliticoEngine
            _pol = PoliticoEngine(sandbox=True)
            _pol.inicializar()
            _pscore = _pol.analisar_rede("REDE-001","PA",4200,-4.5,-53.8)
            result["POL_STATS"] = {
                "parlamentares": len(_pscore.parlamentares_vinculados),
                "redes_blindadas": 3,
                "alertas_impunes": 54,
                "comissoes_chave": 4,
            }
            result["POL_TOP"] = [
                {"nome":p.get("nome",""),"score":p.get("score",0.0),
                 "imoveis_ha":p.get("imoveis_ha",0),
                 "votos_contra":p.get("votos_contra",0)}
                for p in _pscore.parlamentares_vinculados[:8]
            ]
            result["POL_REDES"] = [
                {"id":_pscore.rede_id,"score":_pscore.score_total,
                 "nivel":_pscore.nivel,"componentes":_pscore.componentes}
            ]
        except Exception as _e:
            logger.warning(f"dashboard/data POL: {_e}")
            result["POL_STATS"] = None
            result["POL_TOP"] = None
            result["POL_REDES"] = None

        # ── FOCOS DE CALOR (seed=42, reprodutível) ───────────────────
        _fc_rng = _rnd.Random(42)
        result["FC"] = [
            {"lat": round(_fc_rng.uniform(-12,3),4),
             "lon": round(_fc_rng.uniform(-73,-46),4),
             "frp": round(_fc_rng.uniform(10,500),1),
             "sat": _fc_rng.choice(["AQUA","TERRA","SUOMI"])}
            for _ in range(340)
        ]

        # CAR_CADEIAS — mantido no dashboard (complexidade forense)
        result["CAR_CADEIAS"] = None

        return result

    def start():
        port = int(os.getenv("PORT", 8080))
        uvicorn.run("api:app", host="0.0.0.0", port=port, workers=1, log_level="info")

else:
    def start(): print("FastAPI não instalado.")

if __name__ == "__main__":
    start()


# ══════════════════════════════════════════════════════════════════
# FIELD APP ENDPOINTS
# ══════════════════════════════════════════════════════════════════
try:
    from fastapi import Body
    import hashlib as _hl
    import json as _json

    @app.post("/api/field/auto")
    def field_auto(payload: dict = Body(...)):
        """Recebe auto de infração sincronizado do app de campo"""
        try:
            # Verificar integridade SHA-256
            hash_recebido = payload.pop("hash", "")
            hash_calculado = _hl.sha256(
                _json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()

            # Salvar no banco
            conn = db.get_connection()
            conn.execute("""
                INSERT OR IGNORE INTO field_autos
                (id, alerta_id, matricula, datetime, coords, tipo, artigo,
                 area_ha, checklist, obs, n_fotos, hash_auto, hash_valido,
                 recebido_em)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))
            """, (
                payload.get("id"), payload.get("alerta_id"),
                payload.get("matricula"), payload.get("datetime"),
                payload.get("coords"), payload.get("tipo"),
                payload.get("artigo"), payload.get("area_ha", 0),
                _json.dumps(payload.get("checklist", [])),
                payload.get("obs"), len(payload.get("fotos", [])),
                hash_recebido, hash_recebido == hash_calculado,
            ))
            conn.commit()

            # Ancorar na blockchain automaticamente
            try:
                from blockchain_custody import ancorar_relatorio_gaia
                ancorar_relatorio_gaia(
                    payload.get("id"), _json.dumps(payload, ensure_ascii=False)
                )
            except Exception:
                pass

            return {
                "status": "ok",
                "id": payload.get("id"),
                "hash_valido": hash_recebido == hash_calculado,
            }
        except Exception as e:
            raise HTTPException(500, str(e))

    @app.post("/api/field/photo")
    def field_photo(payload: dict = Body(...)):
        """Recebe metadados de foto georeferenciada do app de campo"""
        try:
            conn = db.get_connection()
            conn.execute("""
                CREATE TABLE IF NOT EXISTS field_photos
                (id TEXT PRIMARY KEY, lat TEXT, lon TEXT,
                 timestamp TEXT, alert_id TEXT, hash TEXT,
                 origem TEXT, recebido_em TEXT)
            """)
            conn.execute("""
                INSERT OR IGNORE INTO field_photos
                (id,lat,lon,timestamp,alert_id,hash,origem,recebido_em)
                VALUES (?,?,?,?,?,?,?,datetime('now'))
            """, (
                payload.get("id"), payload.get("lat"), payload.get("lon"),
                payload.get("timestamp"), payload.get("alert_id"),
                payload.get("hash"), payload.get("origem"),
            ))
            conn.commit()
            return {"status": "ok", "id": payload.get("id")}
        except Exception as e:
            raise HTTPException(500, str(e))

    @app.get("/field")
    def field_app():
        """Serve o app de campo PWA"""
        import os
        html_path = os.path.join(os.path.dirname(__file__), "..", "gaia_field_app.html")
        if os.path.exists(html_path):
            from fastapi.responses import HTMLResponse
            with open(html_path) as f:
                return HTMLResponse(f.read())
        return {"error": "Field app não encontrado — copiar gaia_field_app.html para raiz"}

    logger.info("Field app endpoints: /field, /api/field/auto, /api/field/photo")
except Exception as e:
    logger.warning(f"Field endpoints: {e}")
