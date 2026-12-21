"""
car_graph.py — Análise de Grafo do CAR para Detecção de Redes de Grilagem
GAIA · Projeto TheTRIBE

O CAR (Cadastro Ambiental Rural) é público e gratuito.
Grileiros deixam assinaturas detectáveis:

  ANOMALIA 1 — SOBREPOSIÇÃO DE POLÍGONOS
    Dois ou mais imóveis registrados na mesma área física.

  ANOMALIA 2 — ÁREA DECLARADA > CAPACIDADE DO BIOMA
    Imóvel declara área maior que o polígono comporta.

  ANOMALIA 3 — PADRÃO GEOMÉTRICO IDÊNTICO
    Polígonos vizinhos têm forma quase idêntica E DISTANTES —
    indica cópia de geometria entre operações.

  ANOMALIA 4 — REDE DE ADJACÊNCIA SUSPEITA (GRAFO)
    Componentes conectados com muitos nós, área total alta
    e múltiplas anomalias internas = operação coordenada.

  ANOMALIA 5 — FRAGMENTAÇÃO ARTIFICIAL
    Propriedade grande dividida em registros < 4 módulos fiscais.

CORREÇÃO v2 (sobre v1, que gerava falsos positivos em massa):
  - shape_similarity exige >= 6 vértices (polígonos triviais davam
    falso-positivo de 100% de similaridade)
  - Threshold de similaridade subiu de 0.82 para 0.93 (mais estrito)
  - Distância mínima entre comparações subiu de 1km para 3km
  - Score de rede agora exige pelo menos 1 anomalia de alta confiança
    (não soma score fraco de várias anomalias fracas)
  - Sobreposição exige bbox overlap > 25% (era 15%, capturava ruído
    de bounding boxes apenas próximos, não realmente sobrepostos)

Fontes de dados:
  · WFS público: geoserver.car.gov.br/geoserver/sicar/wfs
  · Download por estado: car.gov.br/publico/estados/downloads
  · Sem autenticação, sem SERPRO

Dados sintéticos são usados apenas no modo de demonstração. As análises
observacionais geram indícios para revisão, sem comprovar infrações.
"""

import os
import sys
import hashlib
import json
import math
import urllib.request
import urllib.parse
import sqlite3
from datetime import datetime
from typing import List, Dict, Optional, Set, Tuple
from dataclasses import dataclass, field, asdict
from enum import Enum

import numpy as np
from shapely.geometry import shape
from shapely.errors import GEOSException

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
    logger = logging.getLogger("car_graph")

# ── Endpoints CAR ─────────────────────────────────────────────────────
CAR_WFS_BASE      = "https://geoserver.car.gov.br/geoserver/sicar/wfs"
CAR_DOWNLOAD_BASE = "https://www.car.gov.br/publico/estados/downloads"
CAR_CACHE_PATH    = os.getenv("CAR_CACHE", "/tmp/gaia_car_cache.db")
TIMEOUT           = int(os.getenv("CAR_TIMEOUT", "30"))
CAR_WFS_SOURCE    = "CAR/SICAR-WFS-REAL"


class CARUnavailable(RuntimeError):
    """A fonte de imóveis CAR não forneceu dados utilizáveis."""

# Módulos fiscais por estado (ha) — fonte: INCRA
MODULOS_FISCAIS = {
    "AC": 75, "AL": 25, "AM": 100, "AP": 100, "BA": 30,
    "CE": 30, "DF": 10, "ES": 18, "GO": 25, "MA": 75,
    "MG": 25, "MS": 35, "MT": 65, "PA": 65, "PB": 25,
    "PE": 25, "PI": 35, "PR": 15, "RJ": 10, "RN": 25,
    "RO": 65, "RR": 75, "RS": 18, "SC": 18, "SE": 20,
    "SP": 20, "TO": 35,
}

# ── Thresholds calibrados contra falso positivo ────────────────────────
THRESHOLD_REDE_HA      = 500.0
THRESHOLD_REDE_NOS     = 3
THRESHOLD_OVERLAP      = 0.25     # bbox overlap real > 25% (era 0.15)
THRESHOLD_SIMILAR      = 0.93     # similaridade geométrica > 93% (era 0.82)
THRESHOLD_DIST_MIN_KM  = 3.0      # comparar só imóveis a > 3km (era 1km)
MIN_VERTICES_SHAPE     = 6        # polígonos com < 6 vértices não comparam forma
SCORE_REDE_MIN_ANOMALIA_ALTA = 0.55  # exige 1 anomalia forte, não soma de fracas


# ══════════════════════════════════════════════════════════════════════
# MODELOS
# ══════════════════════════════════════════════════════════════════════

class TipoAnomalia(str, Enum):
    SOBREPOSICAO       = "sobreposicao_poligonos"
    AREA_EXCESSIVA     = "area_declarada_excessiva"
    GEOMETRIA_IDENTICA = "geometria_identica"
    REDE_ADJACENTE     = "rede_adjacencia_suspeita"
    FRAGMENTACAO       = "fragmentacao_artificial"


@dataclass
class Imovel:
    car_codigo:     str
    estado:         str
    municipio:      str
    area_ha:        float
    status:         str
    lat_centroide:  float
    lon_centroide:  float
    vertices:       List[Tuple[float, float]] = field(default_factory=list)
    data_inscricao: str = ""
    tipo:           str = ""
    fonte:          str = "CAR/SICAR"

    @property
    def bbox(self) -> Tuple[float, float, float, float]:
        if not self.vertices:
            d = 0.05
            return (self.lon_centroide - d, self.lat_centroide - d,
                    self.lon_centroide + d, self.lat_centroide + d)
        lons = [v[0] for v in self.vertices]
        lats = [v[1] for v in self.vertices]
        return (min(lons), min(lats), max(lons), max(lats))


@dataclass
class AnomaliaCAR:
    tipo:          str
    descricao:     str
    score:         float
    imoveis:       List[str]
    area_ha:       float = 0.0
    estado:        str   = ""
    municipio:     str   = ""
    lat:           float = 0.0
    lon:           float = 0.0
    evidencia:     Dict  = field(default_factory=dict)
    hash_anomalia: str   = ""
    artigo_legal:  str   = ""

    def __post_init__(self):
        rec = f"{self.tipo}|{'|'.join(sorted(self.imoveis))}|{self.area_ha:.1f}"
        self.hash_anomalia = hashlib.sha256(rec.encode()).hexdigest()[:16]


@dataclass
class RedeGrilagem:
    id:               str
    gerado_em:        str
    estado:           str
    municipio:        str
    n_imoveis:        int
    area_total_ha:    float
    score_suspeicao:  float
    anomalias:        List[AnomaliaCAR]
    imoveis:          List[Imovel]
    componente_grafo: List[str]
    overlap_deter:    bool = False
    hash_rede:        str  = ""
    recomendacao:     str  = ""

    def __post_init__(self):
        hashes = "|".join(a.hash_anomalia for a in self.anomalias)
        self.hash_rede = hashlib.sha256(
            f"{self.id}|{self.gerado_em}|{hashes}".encode()
        ).hexdigest()

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["anomalias"] = [asdict(a) for a in self.anomalias]
        d["imoveis"]   = [asdict(i) for i in self.imoveis]
        return d

    def nivel(self) -> str:
        if self.score_suspeicao >= 0.70: return "CRÍTICO"
        if self.score_suspeicao >= 0.50: return "ALTO"
        if self.score_suspeicao >= 0.30: return "MÉDIO"
        return "BAIXO"

    def to_report_section(self) -> str:
        lines = [
            f"  ╔─── REDE [{self.nivel()}] {self.id} ───",
            f"  ║ Estado/Município : {self.estado} / {self.municipio}",
            f"  ║ Imóveis na rede  : {self.n_imoveis}",
            f"  ║ Área total       : {self.area_total_ha:,.1f} ha",
            f"  ║ Score suspeição  : {self.score_suspeicao:.2f}",
            f"  ║ Sobreposição DETER: {'Sim ⚠' if self.overlap_deter else 'Não'}",
            f"  ║ Hash da rede     : {self.hash_rede[:32]}",
            f"  ║ Recomendação     : {self.recomendacao}",
            f"  ╠─── Anomalias detectadas:",
        ]
        for a in self.anomalias:
            lines.append(f"  ║   [{a.tipo}] score={a.score:.2f} — {a.descricao[:60]}")
            if a.artigo_legal:
                lines.append(f"  ║   → {a.artigo_legal}")
            lines.append(f"  ║   hash: {a.hash_anomalia}")
        lines.append(f"  ╚{'─'*50}")
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# GEOMETRIA AUXILIAR (zero dependência)
# ══════════════════════════════════════════════════════════════════════

def haversine(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) *
         math.cos(math.radians(lat2)) * math.sin(dlon/2)**2)
    return R * 2 * math.asin(math.sqrt(max(0, min(1, a))))


def bbox_overlap_ratio(b1, b2) -> float:
    """Razão de sobreposição real (IoU) entre dois bounding boxes"""
    ix_min = max(b1[0], b2[0]); ix_max = min(b1[2], b2[2])
    iy_min = max(b1[1], b2[1]); iy_max = min(b1[3], b2[3])
    if ix_max <= ix_min or iy_max <= iy_min:
        return 0.0
    ix = (ix_max - ix_min) * (iy_max - iy_min)
    a1 = (b1[2]-b1[0]) * (b1[3]-b1[1])
    a2 = (b2[2]-b2[0]) * (b2[3]-b2[1])
    union = a1 + a2 - ix
    return float(ix / union) if union > 0 else 0.0


def shape_signature(vertices: List[Tuple]) -> np.ndarray:
    """
    Assinatura geométrica invariante a rotação/translação/escala.
    Exige MIN_VERTICES_SHAPE vértices — polígonos triviais (quadrados
    genéricos de 4 vértices) davam falso-positivo de quase 100% de
    similaridade entre quaisquer dois imóveis.
    """
    if len(vertices) < MIN_VERTICES_SHAPE:
        return np.array([])
    pts    = np.array(vertices)
    centro = pts.mean(axis=0)
    dists  = np.linalg.norm(pts - centro, axis=1)
    if dists.max() < 1e-10:
        return np.array([])
    dists_norm = np.sort(dists / dists.max())
    idx = np.linspace(0, len(dists_norm) - 1, 10).astype(int)
    return dists_norm[idx]


def shape_similarity(v1: List[Tuple], v2: List[Tuple]) -> float:
    """Similaridade geométrica [0,1]. Retorna 0 se não houver assinatura válida."""
    s1 = shape_signature(v1)
    s2 = shape_signature(v2)
    if len(s1) == 0 or len(s2) == 0:
        return 0.0
    diff = np.abs(s1 - s2)
    return float(max(0.0, 1 - diff.mean() * 3))  # penalização mais agressiva


def polygon_area_ha(vertices: List[Tuple]) -> float:
    """Área via fórmula de Shoelace em coordenadas geográficas"""
    if len(vertices) < 3:
        return 0.0
    n    = len(vertices)
    area = 0.0
    lat0 = vertices[0][1]
    for i in range(n):
        j = (i + 1) % n
        area += vertices[i][0] * vertices[j][1]
        area -= vertices[j][0] * vertices[i][1]
    # 1 grau ≈ 111.32 km no equador; aproximação suficiente para detecção de anomalia
    return abs(area) * 0.5 * (111320 ** 2) * math.cos(math.radians(lat0)) / 10000


# ══════════════════════════════════════════════════════════════════════
# CONECTOR CAR (WFS público) — não validado neste ambiente
# ══════════════════════════════════════════════════════════════════════

def _init_car_cache():
    conn = sqlite3.connect(CAR_CACHE_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS car_imoveis (
            car_codigo TEXT PRIMARY KEY,
            estado TEXT, municipio TEXT,
            area_ha REAL, status TEXT,
            lat_centroide REAL, lon_centroide REAL,
            vertices_json TEXT,
            data_inscricao TEXT, tipo TEXT,
            fonte TEXT, cached_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_estado ON car_imoveis(estado)")
    conn.commit()
    conn.close()


def _fetch_car_wfs(estado: str, municipio: str = "",
                    bbox: Tuple = None, max_features: int = 500, *,
                    car_codigo: str = "") -> List[Imovel]:
    """Busca uma amostra de imóveis reais via WFS público."""
    uf = estado.upper()
    if len(uf) != 2 or not uf.isascii() or not uf.isalpha():
        raise CARUnavailable("Informe a sigla da UF para consultar o SICAR.")
    params = {
        "service": "WFS", "version": "2.0.0", "request": "GetFeature",
        "typeNames": f"sicar:sicar_imoveis_{uf.lower()}",
        "outputFormat": "application/json", "count": str(max_features),
        "srsName": "EPSG:4326",
    }
    if bbox:
        params["bbox"] = f"{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]},EPSG:4326"
    if car_codigo:
        escaped_code = car_codigo.replace("'", "''")
        params["CQL_FILTER"] = f"cod_imovel = '{escaped_code}'"
    elif municipio:
        escaped = municipio.replace("'", "''")
        params["CQL_FILTER"] = f"municipio ILIKE '%{escaped}%'"
    url = CAR_WFS_BASE + "?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "GAIA-EnvMon/2.0 (TheTRIBE)"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.load(resp)
    except (OSError, ValueError) as exc:
        logger.warning("CAR WFS %s falhou (%s)", uf, type(exc).__name__)
        raise CARUnavailable("SICAR/WFS indisponível.") from exc
    features = data.get("features") if isinstance(data, dict) else None
    if not isinstance(features, list):
        raise CARUnavailable("SICAR/WFS não retornou uma coleção GeoJSON.")
    imoveis = _parse_car_features(features)
    if features and not imoveis:
        raise CARUnavailable("SICAR/WFS não retornou imóveis utilizáveis.")
    if car_codigo and any(imovel.car_codigo != car_codigo for imovel in imoveis):
        raise CARUnavailable("SICAR/WFS retornou imóvel fora do filtro solicitado.")
    if imoveis and not car_codigo:
        _save_car_cache(imoveis)
    return imoveis


def _parse_car_features(features: list) -> List[Imovel]:
    imoveis = []
    for feat in features:
        try:
            props = feat["properties"]
            geometry = shape(feat["geometry"])
            if geometry.is_empty or geometry.geom_type not in ("Polygon", "MultiPolygon"):
                continue
            polygon = max(geometry.geoms, key=lambda part: part.area) if geometry.geom_type == "MultiPolygon" else geometry
            verts = [(point[0], point[1]) for point in polygon.exterior.coords]
            center = geometry.centroid
            if not (-180 <= center.x <= 180 and -90 <= center.y <= 90):
                continue

            area = float(props.get("area", props.get("num_area", props.get("area_ha"))) or 0)
            if not math.isfinite(area) or area < 0:
                continue
            if not area:
                area = polygon_area_ha(verts)

            code = props.get("cod_imovel") or props.get("car_codigo") or feat.get("id")
            if not code:
                continue
            imoveis.append(Imovel(
                car_codigo=str(code),
                estado=str(props.get("uf") or props.get("estado_sigla") or props.get("estado") or ""),
                municipio=str(props.get("municipio") or props.get("nom_municipio") or ""),
                area_ha=round(area, 2),
                status=str(props.get("status_imovel") or props.get("ind_status") or ""),
                lat_centroide=round(center.y, 5),
                lon_centroide=round(center.x, 5),
                vertices=verts,
                data_inscricao=str(props.get("dat_criacao") or props.get("dat_inscricao") or "")[:10],
                tipo=str(props.get("tipo_imovel") or props.get("tipo") or ""),
                fonte=CAR_WFS_SOURCE,
            ))
        except (AttributeError, GEOSException, KeyError, TypeError, ValueError):
            continue
    return imoveis


def _save_car_cache(imoveis: List[Imovel]):
    try:
        _init_car_cache()
        conn = sqlite3.connect(CAR_CACHE_PATH)
        conn.executemany("""
            INSERT OR IGNORE INTO car_imoveis
            (car_codigo, estado, municipio, area_ha, status,
             lat_centroide, lon_centroide, vertices_json,
             data_inscricao, tipo, fonte, cached_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, [(
            i.car_codigo, i.estado, i.municipio, i.area_ha, i.status,
            i.lat_centroide, i.lon_centroide, json.dumps(i.vertices),
            i.data_inscricao, i.tipo, i.fonte, datetime.now().isoformat()
        ) for i in imoveis])
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"CAR cache write: {e}")


def _load_car_cache(estado: str = "", municipio: str = "") -> List[Imovel]:
    try:
        conn = sqlite3.connect(CAR_CACHE_PATH)
        conn.row_factory = sqlite3.Row
        q, params = "SELECT * FROM car_imoveis WHERE fonte = ?", [CAR_WFS_SOURCE]
        if estado:
            q += " AND estado = ?"; params.append(estado.upper())
        if municipio:
            q += " AND municipio LIKE ?"; params.append(f"%{municipio}%")
        rows = conn.execute(q, params).fetchall()
        conn.close()
        result = []
        for r in rows:
            try:
                verts = json.loads(r["vertices_json"] or "[]")
                result.append(Imovel(
                    car_codigo=r["car_codigo"], estado=r["estado"],
                    municipio=r["municipio"], area_ha=r["area_ha"],
                    status=r["status"], lat_centroide=r["lat_centroide"],
                    lon_centroide=r["lon_centroide"], vertices=verts,
                    data_inscricao=r["data_inscricao"] or "",
                    tipo=r["tipo"] or "", fonte=r["fonte"] or "cache",
                ))
            except Exception:
                continue
        return result
    except Exception:
        return []


def _synthetic_car_data(estado: str = "PA", n: int = 80, seed: int = 42) -> List[Imovel]:
    """
    Dados sintéticos calibrados para demonstração.
    Todo imóvel sintético tem fonte="CAR/SINTETICO" para nunca ser
    confundido com dado real em relatório.
    """
    rng = np.random.default_rng(seed)
    imoveis = []
    modulo  = MODULOS_FISCAIS.get(estado, 50)

    clusters = [
        (-4.5, -53.8, "Altamira"),
        (-5.2, -55.0, "Itaituba"),
        (-8.0, -63.5, "Porto Velho"),
        (-3.8, -46.5, "Arariboia"),
    ]

    for c_lat, c_lon, mun in clusters:
        # ── Padrão 1: fragmentação artificial ────────────────────────
        area_total = float(rng.uniform(500, 3000))
        n_frags    = max(2, min(8, int(area_total / (modulo * 3.8))))
        lat_base   = c_lat + rng.normal(0, 0.1)
        lon_base   = c_lon + rng.normal(0, 0.1)

        for i in range(n_frags):
            area_frag = area_total / n_frags
            dlat = i * 0.05
            verts = [
                (lon_base + 0.01*i,        lat_base + dlat),
                (lon_base + 0.04 + 0.01*i, lat_base + dlat),
                (lon_base + 0.04 + 0.01*i, lat_base + dlat + 0.04),
                (lon_base + 0.01*i,        lat_base + dlat + 0.04),
            ]
            imoveis.append(Imovel(
                car_codigo=f"{estado}-{mun[:3].upper()}-{len(imoveis):06d}-FRAG",
                estado=estado, municipio=mun, area_ha=round(area_frag, 1),
                status="ATIVO",
                lat_centroide=round(lat_base + dlat + 0.02, 5),
                lon_centroide=round(lon_base + 0.02 + 0.01*i, 5),
                vertices=verts, tipo="IRU", fonte="CAR/SINTETICO",
            ))

        # ── Padrão 2: sobreposição real (não bbox coincidente) ───────
        for i in range(3):
            lat_ovl  = c_lat + rng.uniform(-0.3, 0.3)
            lon_ovl  = c_lon + rng.uniform(-0.3, 0.3)
            area_ovl = float(rng.uniform(100, 800))
            verts_a = [
                (lon_ovl,      lat_ovl),
                (lon_ovl+0.08, lat_ovl),
                (lon_ovl+0.08, lat_ovl+0.06),
                (lon_ovl,      lat_ovl+0.06),
            ]
            # ~50% de sobreposição real de área
            verts_b = [
                (lon_ovl+0.04, lat_ovl+0.02),
                (lon_ovl+0.12, lat_ovl+0.02),
                (lon_ovl+0.12, lat_ovl+0.08),
                (lon_ovl+0.04, lat_ovl+0.08),
            ]
            for verts, suf in [(verts_a, "A"), (verts_b, "B")]:
                imoveis.append(Imovel(
                    car_codigo=f"{estado}-{mun[:3].upper()}-{len(imoveis):06d}-OVL{suf}",
                    estado=estado, municipio=mun, area_ha=round(area_ovl, 1),
                    status="ATIVO",
                    lat_centroide=round(float(np.mean([v[1] for v in verts])), 5),
                    lon_centroide=round(float(np.mean([v[0] for v in verts])), 5),
                    vertices=verts, tipo="IRU", fonte="CAR/SINTETICO",
                ))

        # ── Padrão 3: geometria idêntica, polígono não-trivial ───────
        # 7 vértices irregulares — acima do MIN_VERTICES_SHAPE
        for i in range(2):
            lat_cp = c_lat + rng.uniform(-0.6, 0.6)
            lon_cp = c_lon + rng.uniform(-0.6, 0.6)
            verts_orig = [
                (lon_cp,        lat_cp),
                (lon_cp+0.05,   lat_cp+0.01),
                (lon_cp+0.07,   lat_cp+0.04),
                (lon_cp+0.05,   lat_cp+0.08),
                (lon_cp+0.02,   lat_cp+0.10),
                (lon_cp-0.01,   lat_cp+0.07),
                (lon_cp-0.02,   lat_cp+0.03),
            ]
            delta = float(rng.uniform(0.20, 0.40))  # > THRESHOLD_DIST_MIN_KM
            verts_copy = [(v[0]+delta, v[1]+delta) for v in verts_orig]
            for verts, suf in [(verts_orig, "_ORIG"), (verts_copy, "_COPIA")]:
                imoveis.append(Imovel(
                    car_codigo=f"{estado}-{mun[:3].upper()}-{len(imoveis):06d}-GEO{suf}",
                    estado=estado, municipio=mun,
                    area_ha=round(float(rng.uniform(200, 600)), 1),
                    status="ATIVO",
                    lat_centroide=round(float(np.mean([v[1] for v in verts])), 5),
                    lon_centroide=round(float(np.mean([v[0] for v in verts])), 5),
                    vertices=verts, tipo="IRU", fonte="CAR/SINTETICO",
                ))

        # ── Ruído: imóveis normais, sem anomalia (controle) ──────────
        for i in range(6):
            lat_n = c_lat + rng.uniform(-0.8, 0.8)
            lon_n = c_lon + rng.uniform(-0.8, 0.8)
            side  = float(rng.uniform(0.02, 0.05))
            verts_n = [
                (lon_n,        lat_n),
                (lon_n+side,   lat_n + rng.uniform(-0.005,0.005)),
                (lon_n+side*1.1, lat_n+side),
                (lon_n+0.005,  lat_n+side*1.05),
            ]
            imoveis.append(Imovel(
                car_codigo=f"{estado}-{mun[:3].upper()}-{len(imoveis):06d}-OK",
                estado=estado, municipio=mun,
                area_ha=round(polygon_area_ha(verts_n), 1),
                status="ATIVO",
                lat_centroide=round(lat_n, 5), lon_centroide=round(lon_n, 5),
                vertices=verts_n, tipo="IRU", fonte="CAR/SINTETICO",
            ))

    logger.info(f"CAR sintético ({estado}): {len(imoveis)} imóveis "
                f"(fonte=CAR/SINTETICO — não é dado real)")
    return imoveis


# ══════════════════════════════════════════════════════════════════════
# DETECTORES DE ANOMALIA
# ══════════════════════════════════════════════════════════════════════

class DetectorSobreposicao:
    def detectar(self, imoveis: List[Imovel]) -> List[AnomaliaCAR]:
        anomalias = []
        n = len(imoveis)
        for i in range(n):
            for j in range(i + 1, n):
                a, b = imoveis[i], imoveis[j]
                ratio = bbox_overlap_ratio(a.bbox, b.bbox)
                if ratio >= THRESHOLD_OVERLAP:
                    score = float(np.clip(ratio, 0, 1))
                    anomalias.append(AnomaliaCAR(
                        tipo=TipoAnomalia.SOBREPOSICAO,
                        descricao=(
                            f"Sobreposição de {ratio:.0%} entre {a.car_codigo} "
                            f"e {b.car_codigo} ({a.area_ha:.0f}ha + {b.area_ha:.0f}ha)"
                        ),
                        score=score, imoveis=[a.car_codigo, b.car_codigo],
                        area_ha=a.area_ha + b.area_ha,
                        estado=a.estado, municipio=a.municipio,
                        lat=(a.lat_centroide + b.lat_centroide) / 2,
                        lon=(a.lon_centroide + b.lon_centroide) / 2,
                        evidencia={"overlap_ratio": round(ratio, 3)},
                        artigo_legal=(
                            "Art. 29 Lei 12.651/2012 — inscrição irregular no CAR. "
                            "Art. 171 CP — fraude documental."
                        ),
                    ))
        return anomalias


class DetectorAreaExcessiva:
    TOLERANCIA = 0.20

    def detectar(self, imoveis: List[Imovel]) -> List[AnomaliaCAR]:
        anomalias = []
        for im in imoveis:
            if len(im.vertices) < 3:
                continue
            area_calc = polygon_area_ha(im.vertices)
            if area_calc < 1:
                continue
            ratio = im.area_ha / area_calc
            if ratio > (1 + self.TOLERANCIA):
                score = float(np.clip((ratio - 1) / 2, 0, 1))
                anomalias.append(AnomaliaCAR(
                    tipo=TipoAnomalia.AREA_EXCESSIVA,
                    descricao=(
                        f"{im.car_codigo}: declara {im.area_ha:.0f}ha mas polígono "
                        f"comporta {area_calc:.0f}ha (excesso de {ratio-1:.0%})"
                    ),
                    score=score, imoveis=[im.car_codigo], area_ha=im.area_ha,
                    estado=im.estado, municipio=im.municipio,
                    lat=im.lat_centroide, lon=im.lon_centroide,
                    evidencia={
                        "area_declarada": im.area_ha,
                        "area_calculada": round(area_calc, 1),
                        "excesso_ratio":  round(ratio, 2),
                    },
                    artigo_legal=(
                        "Art. 78-A Lei 12.651/2012 — declaração falsa no CAR. "
                        "Art. 299 CP — falsidade ideológica."
                    ),
                ))
        return anomalias


class DetectorGeometriaIdentica:
    def detectar(self, imoveis: List[Imovel]) -> List[AnomaliaCAR]:
        anomalias  = []
        candidatos = [im for im in imoveis if len(im.vertices) >= MIN_VERTICES_SHAPE]
        n = len(candidatos)
        for i in range(n):
            for j in range(i + 1, n):
                a, b = candidatos[i], candidatos[j]
                dist = haversine(a.lat_centroide, a.lon_centroide,
                                  b.lat_centroide, b.lon_centroide)
                if dist < THRESHOLD_DIST_MIN_KM:
                    continue
                sim = shape_similarity(a.vertices, b.vertices)
                if sim >= THRESHOLD_SIMILAR:
                    score = float(np.clip(
                        (sim - THRESHOLD_SIMILAR) / (1 - THRESHOLD_SIMILAR), 0, 1
                    ))
                    anomalias.append(AnomaliaCAR(
                        tipo=TipoAnomalia.GEOMETRIA_IDENTICA,
                        descricao=(
                            f"Geometria idêntica ({sim:.0%} similar) entre "
                            f"{a.car_codigo} e {b.car_codigo} a {dist:.1f}km de distância"
                        ),
                        score=score, imoveis=[a.car_codigo, b.car_codigo],
                        area_ha=(a.area_ha + b.area_ha) / 2,
                        estado=a.estado, municipio=a.municipio,
                        lat=(a.lat_centroide + b.lat_centroide) / 2,
                        lon=(a.lon_centroide + b.lon_centroide) / 2,
                        evidencia={"similaridade": round(sim, 3), "distancia_km": round(dist, 1)},
                        artigo_legal=(
                            "Art. 171 CP — estelionato / fraude. "
                            "Indica mesma operação usando registros diferentes."
                        ),
                    ))
        return anomalias


class DetectorFragmentacao:
    def detectar(self, imoveis: List[Imovel]) -> List[AnomaliaCAR]:
        anomalias = []
        if not imoveis:
            return []
        estado = imoveis[0].estado
        modulo = MODULOS_FISCAIS.get(estado, 50)
        limite = modulo * 4

        pequenos = [im for im in imoveis if 0 < im.area_ha < limite]
        if len(pequenos) < 3:
            return []

        visitados: Set[str] = set()
        for im in pequenos:
            if im.car_codigo in visitados:
                continue
            cluster = [im]
            visitados.add(im.car_codigo)
            for outro in pequenos:
                if outro.car_codigo in visitados:
                    continue
                if haversine(im.lat_centroide, im.lon_centroide,
                             outro.lat_centroide, outro.lon_centroide) <= 5.0:
                    cluster.append(outro)
                    visitados.add(outro.car_codigo)

            if len(cluster) < 3:
                continue
            area_total = sum(c.area_ha for c in cluster)
            if area_total < limite * 2:
                continue

            score = float(np.clip(len(cluster) / 10 * (area_total / (limite * 5)), 0, 1))
            if score < 0.20:
                continue

            lat_c = float(np.mean([c.lat_centroide for c in cluster]))
            lon_c = float(np.mean([c.lon_centroide for c in cluster]))

            anomalias.append(AnomaliaCAR(
                tipo=TipoAnomalia.FRAGMENTACAO,
                descricao=(
                    f"{len(cluster)} imóveis de {area_total:.0f}ha total fragmentados "
                    f"em lotes < {limite:.0f}ha ({estado}: 4 módulos fiscais) — "
                    f"possível evasão do Código Florestal"
                ),
                score=score, imoveis=[c.car_codigo for c in cluster],
                area_ha=area_total, estado=estado, municipio=cluster[0].municipio,
                lat=lat_c, lon=lon_c,
                evidencia={
                    "n_imoveis": len(cluster), "area_total_ha": round(area_total, 1),
                    "modulo_fiscal_ha": modulo, "limite_4mf_ha": limite,
                },
                artigo_legal=(
                    "Art. 12 Lei 12.651/2012 — Reserva Legal obrigatória. "
                    "Decreto 7.830/2012 Art. 15 — fraude no cadastramento."
                ),
            ))
        return anomalias


# ══════════════════════════════════════════════════════════════════════
# ANÁLISE DE GRAFO
# ══════════════════════════════════════════════════════════════════════

class GrafoAdjacencia:
    DIST_ADJACENCIA_KM = 3.0

    def construir(self, imoveis: List[Imovel]) -> Dict[str, List[str]]:
        grafo: Dict[str, List[str]] = {im.car_codigo: [] for im in imoveis}
        n = len(imoveis)
        for i in range(n):
            for j in range(i + 1, n):
                a, b = imoveis[i], imoveis[j]
                if haversine(a.lat_centroide, a.lon_centroide,
                             b.lat_centroide, b.lon_centroide) <= self.DIST_ADJACENCIA_KM:
                    grafo[a.car_codigo].append(b.car_codigo)
                    grafo[b.car_codigo].append(a.car_codigo)
        return grafo

    def componentes_conectados(self, grafo: Dict[str, List[str]]) -> List[List[str]]:
        visitados: Set[str] = set()
        componentes: List[List[str]] = []
        for no in grafo:
            if no in visitados:
                continue
            componente: List[str] = []
            fila: List[str] = [no]
            while fila:
                atual = fila.pop(0)
                if atual in visitados:
                    continue
                visitados.add(atual)
                componente.append(atual)
                for vizinho in grafo.get(atual, []):
                    if vizinho not in visitados:
                        fila.append(vizinho)
            componentes.append(componente)
        return sorted(componentes, key=len, reverse=True)

    def detectar_redes(self, imoveis: List[Imovel],
                        anomalias: List[AnomaliaCAR]) -> List[AnomaliaCAR]:
        grafo       = self.construir(imoveis)
        componentes = self.componentes_conectados(grafo)
        im_por_cod  = {im.car_codigo: im for im in imoveis}
        resultado: List[AnomaliaCAR] = []

        for comp in componentes:
            if len(comp) < THRESHOLD_REDE_NOS:
                continue
            imoveis_comp = [im_por_cod[c] for c in comp if c in im_por_cod]
            area_total   = sum(im.area_ha for im in imoveis_comp)
            if area_total < THRESHOLD_REDE_HA:
                continue

            anom_comp = [a for a in anomalias if any(c in comp for c in a.imoveis)]
            # Exige pelo menos 1 anomalia de alta confiança — não soma fracas
            anom_forte = [a for a in anom_comp if a.score >= SCORE_REDE_MIN_ANOMALIA_ALTA]
            if not anom_forte:
                continue

            score = float(np.clip(
                0.5 * max(a.score for a in anom_forte) +
                0.3 * min(len(comp) / 15, 1) +
                0.2 * min(area_total / 5000, 1),
                0, 1
            ))

            lat_c = float(np.mean([im.lat_centroide for im in imoveis_comp]))
            lon_c = float(np.mean([im.lon_centroide for im in imoveis_comp]))

            resultado.append(AnomaliaCAR(
                tipo=TipoAnomalia.REDE_ADJACENTE,
                descricao=(
                    f"Componente com {len(comp)} imóveis adjacentes "
                    f"({area_total:,.0f}ha) com {len(anom_forte)} anomalia(s) forte(s) — "
                    f"possível operação coordenada"
                ),
                score=round(score, 3), imoveis=comp[:20], area_ha=round(area_total, 1),
                estado=imoveis_comp[0].estado, municipio=imoveis_comp[0].municipio,
                lat=lat_c, lon=lon_c,
                evidencia={"n_imoveis": len(comp), "area_ha": round(area_total, 1),
                           "n_anomalias_fortes": len(anom_forte)},
                artigo_legal=(
                    "Art. 288 CP — associação criminosa (3+ pessoas). "
                    "Art. 1º Lei 9.613/98 — lavagem via imóvel rural. "
                    "Titularidade requer SERPRO via MP/PF."
                ),
            ))
        return resultado


# ══════════════════════════════════════════════════════════════════════
# ENGINE PRINCIPAL
# ══════════════════════════════════════════════════════════════════════

class CARGraphEngine:
    def __init__(self):
        self.detectores = [
            DetectorSobreposicao(),
            DetectorAreaExcessiva(),
            DetectorGeometriaIdentica(),
            DetectorFragmentacao(),
        ]
        self.grafo = GrafoAdjacencia()

    def analisar(self, imoveis: List[Imovel],
                 alertas_deter: List[Dict] = None) -> List[RedeGrilagem]:
        if not imoveis:
            logger.warning("CAR: nenhum imóvel para analisar")
            return []

        logger.info(f"CARGraph: analisando {len(imoveis)} imóveis")

        todas_anomalias: List[AnomaliaCAR] = []
        for detector in self.detectores:
            anomalias = detector.detectar(imoveis)
            todas_anomalias.extend(anomalias)
            logger.info(f"  {detector.__class__.__name__}: {len(anomalias)} anomalias")

        redes_anomalia = self.grafo.detectar_redes(imoveis, todas_anomalias)
        todas_anomalias.extend(redes_anomalia)
        logger.info(f"  GrafoAdjacencia: {len(redes_anomalia)} redes")

        im_por_cod  = {im.car_codigo: im for im in imoveis}
        grafo       = self.grafo.construir(imoveis)
        componentes = self.grafo.componentes_conectados(grafo)

        redes: List[RedeGrilagem] = []
        for i, comp in enumerate(componentes):
            imoveis_comp = [im_por_cod[c] for c in comp if c in im_por_cod]
            if not imoveis_comp:
                continue

            anom_comp = [a for a in todas_anomalias if any(c in comp for c in a.imoveis)]
            if not anom_comp:
                continue  # sem evidência alguma, não é caso de interesse

            area_total = sum(im.area_ha for im in imoveis_comp)
            score      = self._score_rede(imoveis_comp, anom_comp)
            if score < 0.20:
                continue

            overlap_deter = False
            if alertas_deter:
                lat_c = float(np.mean([im.lat_centroide for im in imoveis_comp]))
                lon_c = float(np.mean([im.lon_centroide for im in imoveis_comp]))
                overlap_deter = any(
                    haversine(lat_c, lon_c, float(a.get("lat", 0)), float(a.get("lon", 0))) <= 20
                    for a in alertas_deter
                )

            rede = RedeGrilagem(
                id=f"REDE-CAR-{datetime.now().strftime('%Y%m%d')}-{i+1:04d}",
                gerado_em=datetime.now().strftime("%Y-%m-%d %H:%M"),
                estado=imoveis_comp[0].estado, municipio=imoveis_comp[0].municipio,
                n_imoveis=len(imoveis_comp), area_total_ha=round(area_total, 1),
                score_suspeicao=round(score, 3), anomalias=anom_comp,
                imoveis=imoveis_comp[:10], componente_grafo=comp,
                overlap_deter=overlap_deter,
                recomendacao=self._recomendar(score, anom_comp, overlap_deter),
            )
            redes.append(rede)

        redes.sort(key=lambda r: r.score_suspeicao, reverse=True)
        logger.info(f"CARGraph: {len(redes)} redes suspeitas detectadas "
                    f"(de {len(componentes)} componentes totais)")
        return redes

    def _score_rede(self, imoveis: List[Imovel], anomalias: List[AnomaliaCAR]) -> float:
        if not anomalias:
            return 0.0
        pesos = {
            TipoAnomalia.SOBREPOSICAO:       0.30,
            TipoAnomalia.GEOMETRIA_IDENTICA: 0.30,
            TipoAnomalia.REDE_ADJACENTE:     0.25,
            TipoAnomalia.FRAGMENTACAO:       0.20,
            TipoAnomalia.AREA_EXCESSIVA:     0.15,
        }
        # Score = máxima anomalia ponderada (não soma) + pequeno bônus de escala
        melhor = max(a.score * pesos.get(a.tipo, 0.10) for a in anomalias)
        bonus  = float(np.clip(len(imoveis) / 30, 0, 0.10))
        return float(np.clip(melhor + bonus, 0, 1))

    def _recomendar(self, score: float, anomalias: List[AnomaliaCAR],
                     overlap_deter: bool) -> str:
        tipos = {a.tipo for a in anomalias}
        if score >= 0.65:
            if TipoAnomalia.REDE_ADJACENTE in tipos:
                return (
                    "URGENTE: Encaminhar ao MPF para investigação de associação "
                    "criminosa (Art. 288 CP). Solicitar à PF acesso ao SERPRO."
                )
            return ("Encaminhar ao IBAMA com coordenadas e hashes. "
                    "Solicitar análise do CAR pelo SFB.")
        elif score >= 0.40:
            if overlap_deter:
                return ("Incluir na próxima fiscalização IBAMA. "
                        "Há alertas DETER na mesma área.")
            return "Monitorar e incluir em auditoria do CAR pelo SFB."
        return "Manter em watchlist."


# ══════════════════════════════════════════════════════════════════════
# RELATÓRIO
# ══════════════════════════════════════════════════════════════════════

def gerar_relatorio_car(redes: List[RedeGrilagem], n_imoveis: int,
                        fonte_dados: str = "indefinida", origem: str | None = None) -> str:
    criticos = [r for r in redes if r.nivel() == "CRÍTICO"]
    altos    = [r for r in redes if r.nivel() == "ALTO"]
    now      = datetime.now().strftime("%Y-%m-%d %H:%M")
    hash_rel = hashlib.sha256(
        "|".join(r.hash_rede for r in redes).encode()
    ).hexdigest()[:32]

    avisos = {
        "sintetico": "DADOS SINTÉTICOS — demonstração com imóveis fictícios.",
        "real": "Amostra de imóveis observados no SICAR/CAR.",
    }
    aviso_fonte = avisos.get(fonte_dados, "Origem dos imóveis não informada.")

    lines = [
        "╔══════════════════════════════════════════════════════════════════╗",
        "║    ANÁLISE DE GRAFO CAR — DETECÇÃO DE REDES DE GRILAGEM          ║",
        f"║    GAIA · TheTRIBE · {now:<43}║",
        "║    TRIAGEM DE ANOMALIAS PARA REVISÃO TÉCNICA                    ║",
        "╚══════════════════════════════════════════════════════════════════╝",
        "",
        f"  {aviso_fonte}",
        "  Os resultados são indícios heurísticos sujeitos a conferência.",
        "",
        f"  Hash do relatório  : {hash_rel}",
        f"  Imóveis analisados : {n_imoveis:,}",
        f"  Redes detectadas   : {len(redes)}",
        f"  Nível CRÍTICO      : {len(criticos)}",
        f"  Nível ALTO         : {len(altos)}",
        "",
        "━"*66, "  METODOLOGIA", "━"*66,
        "  4 detectores + análise de grafo sobre os imóveis selecionados:",
        "  1. Sobreposição aproximada por caixas delimitadoras (> 25%)",
        "  2. Área declarada > área do polígono (> 20% excesso)",
        "  3. Geometria idêntica a > 3km de distância (similaridade > 93%)",
        "  4. Fragmentação artificial (< 4 módulos fiscais, cluster contíguo)",
        "  5. Grafo de adjacência — exige ao menos 1 anomalia forte por rede",
        "",
        f"  Fonte: {origem or fonte_dados}",
        "  Sem acesso ao SERPRO — identificação de titulares é função do MP/PF.",
        "",
    ]

    if criticos:
        lines += ["━"*66, "  REDES CRÍTICAS — PRIORIDADE PARA REVISÃO", "━"*66, ""]
        for r in criticos:
            lines.append(r.to_report_section()); lines.append("")

    if altos:
        lines += ["━"*66, "  REDES DE ALTO RISCO — PRIORIDADE PARA CONFERÊNCIA", "━"*66, ""]
        for r in altos[:5]:
            lines.append(r.to_report_section()); lines.append("")

    if not criticos and not altos:
        lines += ["  Nenhuma rede de alto risco neste dataset.", ""]

    lines += [
        "━"*66, "  PRÓXIMOS PASSOS", "━"*66,
        "  1. SFB: análise das sobreposições identificadas",
        "  2. IBAMA: cruzar redes com alertas DETER para priorizar campo",
        "  3. MPF: solicitar à PF acesso ao SERPRO para identificar titulares",
        "  4. TCU: auditar registros do CAR nos municípios identificados",
        "",
        "╔══════════════════════════════════════════════════════════════════╗",
        "║  GAIA · Análise de Grafo CAR · TheTRIBE                         ║",
        "╚══════════════════════════════════════════════════════════════════╝",
    ]
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def _car_inputs(estado: str, municipio: str, sandbox: bool) -> tuple[List[Imovel], str]:
    if sandbox:
        return _synthetic_car_data(estado=estado), "CAR/SINTETICO"
    cached = _load_car_cache(estado, municipio)
    if cached:
        return cached, "CAR/SICAR-CACHE"
    return _fetch_car_wfs(estado, municipio), CAR_WFS_SOURCE


def register_endpoints(app) -> None:
    try:
        from fastapi import Query as FQuery, HTTPException
        from fastapi.responses import PlainTextResponse

        @app.get("/api/car/imovel")
        def car_imovel(codigo: str = FQuery(..., pattern=r"^[A-Za-z]{2}-[0-9]{7}-[A-Fa-f0-9]{32}$")):
            codigo = codigo.upper()
            try:
                imoveis = _fetch_car_wfs(codigo[:2], max_features=1, car_codigo=codigo)
            except CARUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc
            if not imoveis:
                raise HTTPException(404, "Código não encontrado na camada pública do SICAR.")
            imovel = imoveis[0]
            return {
                "origem": CAR_WFS_SOURCE,
                "car_codigo": imovel.car_codigo,
                "estado": imovel.estado,
                "municipio": imovel.municipio,
                "area_ha": imovel.area_ha,
                "status": imovel.status,
            }

        @app.get("/api/car/analise")
        def car_analise(estado: str = FQuery("PA", pattern=r"^[A-Za-z]{2}$"),
                        municipio: str = FQuery("", max_length=120),
                        sandbox: bool = FQuery(True)):
            try:
                estado = estado.upper()
                imoveis, origem = _car_inputs(estado, municipio, sandbox)
                engine = CARGraphEngine()
                redes  = engine.analisar(imoveis)
                return {
                    "fonte_dados": "sintetico" if sandbox else "real",
                    "origem": origem,
                    "sandbox": sandbox,
                    "tipo_resultado": "indicios_heuristicos",
                    "estado": estado,
                    "imoveis_analisados": len(imoveis),
                    "redes_detectadas": len(redes),
                    "criticos": sum(1 for r in redes if r.nivel() == "CRÍTICO"),
                    "altos":    sum(1 for r in redes if r.nivel() == "ALTO"),
                    "area_total_ha": sum(r.area_total_ha for r in redes),
                    "redes": [r.to_dict() for r in redes[:10]],
                }
            except CARUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc

        @app.get("/api/car/report", response_class=PlainTextResponse)
        def car_report(estado: str = FQuery("PA", pattern=r"^[A-Za-z]{2}$"),
                       sandbox: bool = FQuery(True)):
            try:
                imoveis, origem = _car_inputs(estado.upper(), "", sandbox)
                engine = CARGraphEngine()
                redes  = engine.analisar(imoveis)
                fonte = "sintetico" if sandbox else "real"
                return gerar_relatorio_car(redes, len(imoveis), fonte_dados=fonte, origem=origem)
            except CARUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc

        @app.post("/api/car/refresh")
        def car_refresh(estado: str = FQuery("PA", pattern=r"^[A-Za-z]{2}$")):
            try:
                estado = estado.upper()
                imoveis = _fetch_car_wfs(estado, max_features=1000)
            except CARUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc
            return {"status": "completed", "estado": estado, "imoveis_recebidos": len(imoveis)}

        logger.info("CARGraph: endpoints em /api/car/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Análise de grafo dos imóveis no CAR")
    parser.add_argument("--sandbox", action="store_true", help="Use imóveis simulados")
    args = parser.parse_args()
    os.environ.setdefault("ENV", "local")
    os.environ.setdefault("SQLITE_PATH", ":memory:")

    print("="*66)
    print("GAIA · Análise de Grafo CAR (v2 — thresholds calibrados)")
    print("="*66)

    try:
        imoveis, origem = _car_inputs("PA", "", args.sandbox)
    except CARUnavailable as exc:
        sys.exit(str(exc))
    fonte = "sintetico" if args.sandbox else "real"

    print(f"\n[2] Analisando {len(imoveis)} imóveis...")
    engine = CARGraphEngine()
    redes  = engine.analisar(imoveis)

    print(f"\n[3] Relatório:\n")
    print(gerar_relatorio_car(redes, len(imoveis), fonte_dados=fonte, origem=origem))

    out = {
        "timestamp": datetime.now().isoformat(),
        "fonte_dados": fonte,
        "origem": origem,
        "n_imoveis": len(imoveis),
        "n_redes": len(redes),
        "redes": [r.to_dict() for r in redes],
    }
    with open("/tmp/car_graph_output.json", "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, default=str, ensure_ascii=False)
    print(f"\nJSON salvo: /tmp/car_graph_output.json")
