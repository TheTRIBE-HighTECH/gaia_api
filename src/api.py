"""API REST e interfaces web do GAIA."""
import hmac
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path: sys.path.insert(0, _p)

try:
    from fastapi import FastAPI, HTTPException, Query, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
    import uvicorn
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False

from config.settings import ENV, IS_GCP, logger
from database import db
from ingestion import DETER_SOURCE, IngestionUnavailable, ingest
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
      <span class="logo-sub">Monitoramento da Amazônia Legal</span>
    </div>
    <div class="status-pill">
      <div class="dot"></div>
      <span id="status-text">VERIFICANDO...</span>
    </div>
  </div>
</header>

<div class="hero">
  <p class="hero-text">
    Alertas de monitoramento ambiental, triagem e registros de fiscalização de campo.<br>
    Consulte os <a href="/docs">endpoints da API</a> ou abra o <a href="/dashboard">painel DETER</a> e o <a href="/field">aplicativo de campo</a>.
  </p>
</div>

<div class="section">
  <div class="section-header">
    <span class="section-title">GAIA Fusion · Fusão Satelital</span>
    <div class="section-line"></div>
  </div>

  <div class="gaia-fusion-banner">
    <div>
      <div class="gaia-fusion-title">GAIA Fusion</div>
      <div class="gaia-fusion-sub">
        Alertas DETER e pontos de calor FIRMS organizados por região.<br>
        A resposta informa quais fontes puderam ser consultadas.
      </div>
    </div>
    <div class="gaia-fusion-badges">
      <span class="sat-badge">DETER/INPE</span>
      <span class="sat-badge">🔥 NASA FIRMS</span>
    </div>
  </div>

  <div class="endpoints">
    <a class="endpoint" href="/api/gaia/amazon">
      <div class="ep-top">
        <span class="ep-method sat">GET</span>
        <span class="ep-path">/api/gaia/amazon</span>
        <span class="ep-arrow">→</span>
      </div>
      <span class="ep-desc">Observações por fonte — Amazônia</span>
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
      <span class="ep-desc">Relatório de triagem com fontes dos alertas</span>
    </a>
    <a class="endpoint" href="/api/report/json">
      <div class="ep-top"><span class="ep-method">GET</span><span class="ep-path">/api/report/json</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Relatório estruturado em JSON</span>
    </a>
    <a class="endpoint" href="/api/fractal">
      <div class="ep-top"><span class="ep-method">GET</span><span class="ep-path">/api/fractal</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Demonstração Hurst/ARFIMA com série sintética</span>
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
      <span class="ep-desc">Relatório de triagem de possíveis padrões de grilagem</span>
    </a>
    <a class="endpoint" href="/api/forense/hotspots">
      <div class="ep-top"><span class="ep-method" style="background:#1a0505;color:#ff4444;border-color:#5a0000;">FOR</span><span class="ep-path">/api/forense/hotspots</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Top 10 hotspots críticos para análise forense prioritária</span>
    </a>
    <a class="endpoint" href="/api/forense/timeline?lat=-6.0&lon=-53.0&raio=5">
      <div class="ep-top"><span class="ep-method" style="background:#1a0505;color:#ff4444;border-color:#5a0000;">FOR</span><span class="ep-path">/api/forense/timeline</span><span class="ep-arrow">→</span></div>
      <span class="ep-desc">Linha do tempo de alertas e sinais por coordenada</span>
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
      <div class="source-desc">Pontos de detecção de calor com coordenadas, data e potência radiativa.</div>
    </div>
    <div class="source">
      <div class="source-tag">// TRIAGEM</div>
      <div class="source-name">Áreas protegidas</div>
      <div class="source-desc">Sobreposição preliminar com retângulos de referência.</div>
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
    <span class="tag">PostgreSQL · SQLite</span>
    <span class="tag">Cloud Run</span>
    <span class="tag">Cloud SQL</span>
    <span class="tag">Docker</span>
    <span class="tag blue-tag">ARFIMA</span>
    <span class="tag blue-tag">Hurst R/S + DFA</span>
    <span class="tag blue-tag">NASA FIRMS</span>
    <span class="tag">Shapely</span>
    <span class="tag">SHA-256</span>
  </div>
</div>

<footer>
  <span id="footer-text">EnvMon · Projeto GAIA · TheTRIBE</span>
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
    from sqlalchemy.exc import SQLAlchemyError
    from field_routes import router as field_router

    app = FastAPI(
        title="EnvMon — Environmental Monitoring API",
        description="Sistema de monitoramento de desmatamento e grilagem na Amazônia",
        version="3.0.0",
        docs_url="/docs",
    )
    app.state.db = db
    app.state.api_key = os.getenv("GAIA_API_KEY", "").strip()
    app.state.require_api_key = IS_GCP or ENV.lower() in {"production", "staging"}

    protected_reads = (
        "/api/field", "/api/custody", "/api/feedback", "/api/ai/reports",
        "/api/ml/analisar", "/api/satellite/analisar", "/api/satellite/report",
        "/api/gaia", "/api/beneficiarios", "/api/politico",
    )

    def requires_api_key(path: str, method: str) -> bool:
        if not path.startswith("/api/") or method == "OPTIONS":
            return False
        if path in {"/api/politico/sincronizar", "/api/politico/sincronizacao/status"}:
            return False  # Dependência exclusiva GAIA_ADMIN_TOKEN nas duas rotas
        return method not in {"GET", "HEAD"} or any(
            path == route or path.startswith(route + "/") for route in protected_reads
        )

    @app.middleware("http")
    async def protect_api(request: Request, call_next):
        path = request.url.path
        root_path = request.scope.get("root_path", "").rstrip("/")
        if root_path and path.startswith(root_path + "/"):
            path = path[len(root_path):]
        if requires_api_key(path.rstrip("/"), request.method):
            key = request.app.state.api_key
            if not key and request.app.state.require_api_key:
                return JSONResponse({"detail": "Autenticação da API indisponível."}, status_code=503)
            presented = request.headers.get("X-GAIA-API-Key", "")
            if key and not hmac.compare_digest(presented.encode("utf-8"), key.encode("utf-8")):
                return JSONResponse({"detail": "Chave de API ausente ou inválida."}, status_code=401)
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[origin.strip() for origin in os.getenv("GAIA_CORS_ORIGINS", "").split(",")
                       if origin.strip() and origin.strip() != "*"],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-GAIA-API-Key", "Authorization"],
    )
    app.include_router(field_router)

    @app.exception_handler(SQLAlchemyError)
    async def database_unavailable(request: Request, exc: SQLAlchemyError):
        logger.error("Operação de banco falhou em %s (%s)", request.url.path, type(exc).__name__)
        return JSONResponse({"detail": "Banco de dados indisponível."}, status_code=503)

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
        from src.politico_engine import register_endpoints as reg_pol
        reg_pol(app)
    except Exception as e:
        logger.warning(f"PoliticoEngine endpoints: {e}")

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def home(): return HOME_HTML

    @app.get("/health")
    def health():
        return {"status":"ok","env":ENV,
                "timestamp":datetime.now(timezone.utc).isoformat(),"version":"3.0.0"}

    @app.get("/ready")
    def ready(request: Request):
        if request.app.state.require_api_key and not request.app.state.api_key:
            raise HTTPException(503, "Configure a autenticação da API.")
        try:
            request.app.state.db.ping()
        except Exception as exc:
            logger.error("Banco de dados indisponível na prontidão (%s)", type(exc).__name__)
            raise HTTPException(503, "Banco de dados indisponível.") from exc
        return {"status": "ready"}

    @app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
    def dashboard():
        return FileResponse(Path(__file__).with_name("deter_dashboard.html"), media_type="text/html")

    @app.get("/dashboard/politico.js", include_in_schema=False)
    def dashboard_politico():
        return FileResponse(Path(__file__).with_name("politico.js"), media_type="application/javascript")

    @app.get("/dashboard/demo", response_class=HTMLResponse, include_in_schema=False)
    def dashboard_demo():
        return FileResponse(Path(__file__).with_name("gaia_dashboard.html"), media_type="text/html")

    @app.get("/api/dashboard/data")
    def dashboard_data(request: Request, days: int = Query(30, ge=1, le=365)):
        end = datetime.now(timezone.utc).date()
        start = (end - timedelta(days=days - 1)).isoformat()
        data = request.app.state.db.get_dashboard_alerts(DETER_SOURCE, start, end.isoformat())
        from src.politico_engine import dashboard as political_data
        try:
            political = political_data()
        except SQLAlchemyError:
            logger.error("Base política indisponível")
            political = {"POL_TOP": None, "POL_VINCULOS": None, "POL_RESUMO": None,
                         "POL_STATUS": {"status": "erro", "desatualizado": True}}
        return JSONResponse(
            {**data, **political, "source": DETER_SOURCE, "period": {"start": start, "end": end.isoformat()}},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/summary")
    def summary(request: Request, days: int = Query(30, ge=1, le=365), sandbox: bool = False):
        summary_data = request.app.state.db.get_alerts_summary(days=days, sandbox=sandbox)
        return {"days": days, "sandbox": sandbox, "summary": summary_data}

    @app.get("/api/alerts/critical")
    def critical_alerts(
        request: Request, n: int = Query(20, ge=1, le=200),
        nivel: str = Query("CRÍTICO", max_length=30), sandbox: bool = False,
    ):
        alerts = request.app.state.db.get_top_alerts(n=n, nivel=nivel, sandbox=sandbox)
        return {"total": len(alerts), "sandbox": sandbox, "alerts": alerts}

    @app.post("/api/ingest")
    def trigger_ingest(days_back: int = Query(7, ge=1, le=90), sandbox: bool = False):
        job_id = uuid4().hex
        try:
            alerts = ingest(days_back=days_back, sandbox=sandbox, persist=True)
        except IngestionUnavailable as exc:
            logger.warning("Ingestão %s indisponível: %s", job_id, exc)
            raise HTTPException(503, "A fonte DETER está indisponível. Tente novamente.") from exc
        logger.info("Ingestão %s concluída com %d alertas (sandbox=%s)", job_id, len(alerts), sandbox)
        return {
            "job_id": job_id, "status": "completed", "sandbox": sandbox,
            "days_back": days_back, "total": len(alerts),
        }

    def report_data(request: Request, sandbox: bool, days: int | None):
        if sandbox:
            alerts = ingest(sandbox=True, days_back=days or 30, persist=False)
        else:
            alerts = request.app.state.db.get_alerts_for_report(days=days, sandbox=False)
        return {**analyze(alerts), "sandbox": sandbox}

    @app.get("/api/report/wwf", response_class=PlainTextResponse)
    def wwf_report(request: Request, sandbox: bool = False, days: int | None = Query(None, ge=1, le=365)):
        return build_wwf_report(report_data(request, sandbox, days))

    @app.get("/api/report/json")
    def wwf_report_json(request: Request, sandbox: bool = False, days: int | None = Query(None, ge=1, le=365)):
        return report_data(request, sandbox, days)

    @app.get("/api/fractal")
    def fractal_analysis(n: int = Query(120, ge=60, le=300),
                         H_target: float = Query(0.72, ge=0.1, le=0.99)):
        from fractal_engine import generate_prodes_series, run_analysis

        series = generate_prodes_series(n=n, H_target=H_target)
        return {**run_analysis(series, name=f"PRODES-like H={H_target}", persist=False),
                "sandbox": True, "fonte": "sandbox/synthetic"}

    @app.get("/field", response_class=HTMLResponse, include_in_schema=False)
    def field_app():
        page = Path(_ROOT) / "gaia_field_app.html"
        if not page.is_file():
            raise HTTPException(404, "Aplicativo de campo indisponível.")
        return FileResponse(page, media_type="text/html")

    @app.get("/field-sw.js", include_in_schema=False)
    def field_service_worker():
        script = Path(__file__).with_name("field-sw.js")
        if not script.is_file():
            raise HTTPException(404, "Service worker indisponível.")
        return FileResponse(script, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    default_openapi = app.openapi

    def openapi_with_api_key():
        schema = default_openapi()
        schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
        schemes["GaiaApiKey"] = {"type": "apiKey", "in": "header", "name": "X-GAIA-API-Key"}
        for path, operations in schema["paths"].items():
            for method, operation in operations.items():
                if method.upper() in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"} and requires_api_key(
                    path, method.upper(),
                ):
                    operation["security"] = [{"GaiaApiKey": []}]
                    operation.setdefault("responses", {}).setdefault("401", {
                        "description": "Chave de API ausente ou inválida",
                    })
        return schema

    app.openapi = openapi_with_api_key

    def start():
        port = int(os.getenv("PORT", 8080))
        uvicorn.run(app, host="0.0.0.0" if IS_GCP else "127.0.0.1", port=port, log_level="info")

else:
    def start(): print("FastAPI não instalado.")

if __name__ == "__main__":
    start()
