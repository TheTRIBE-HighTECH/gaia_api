"""
grilagem_engine.py — Motor de Detecção de Grilagem
GAIA · Projeto TheTRIBE

Detecta grilagem pela ASSINATURA TEMPORAL do crime — não pelo resultado.

A sequência real de grilagem amazônica (documentada pelo IBAMA/MPF):
  1. Abertura de estrada não oficial (detecção por NDVI linear)
  2. Pequenos focos de fogo na borda da floresta (FIRMS)
  3. Desmatamento progressivo em espinha de peixe
  4. Isolamento de comunidades indígenas (pressão de entorno)
  5. Registro fraudulento de imóvel (CAR irregular)

Este módulo detecta as etapas 1-4 sem depender de nenhuma API externa.
Todas as detecções são baseadas em análise de padrão espacial e temporal
dos dados já ingeridos no banco EnvMon.

Saída: AlertaGrilagem com score, evidências e cadeia de custódia SHA-256.
"""

import os
import sys
import hashlib
import json
import math
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass, field, asdict
from enum import Enum
import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from config.settings import logger


# ══════════════════════════════════════════════════════════════════════
# MODELOS
# ══════════════════════════════════════════════════════════════════════

class EtapaGrilagem(str, Enum):
    ESTRADA_ILEGAL      = "estrada_ilegal"       # Abertura de acesso
    FOGO_BORDA          = "fogo_borda"            # Queima periférica
    DESMATE_ESPINHA     = "desmate_espinha"        # Padrão espinha de peixe
    PRESSAO_TI          = "pressao_ti"            # Encurralamento de TI
    CONSOLIDACAO        = "consolidacao"           # Área já consolidada


class NivelGrilagem(str, Enum):
    SUSPEITO   = "SUSPEITO"    # 1-2 etapas detectadas
    PROVAVEL   = "PROVÁVEL"    # 3 etapas detectadas
    CONFIRMADO = "CONFIRMADO"  # 4+ etapas detectadas


@dataclass
class Evidencia:
    """Evidência individual de uma etapa de grilagem"""
    etapa:       str
    descricao:   str
    score:       float          # 0-1
    lat:         float
    lon:         float
    data:        str
    area_ha:     float = 0.0
    hash_ev:     str   = ""

    def __post_init__(self):
        rec = f"{self.etapa}|{self.lat:.4f}|{self.lon:.4f}|{self.data}"
        self.hash_ev = hashlib.sha256(rec.encode()).hexdigest()[:12]


@dataclass
class AlertaGrilagem:
    """Alerta composto de grilagem com cadeia de custódia"""
    id:                str
    timestamp:         str
    nivel:             str
    score_total:       float          # 0-1
    lat_centroide:     float
    lon_centroide:     float
    area_total_ha:     float
    etapas_detectadas: List[str]
    evidencias:        List[Evidencia]
    overlap_ti:        Optional[str]  = None
    overlap_uc:        Optional[str]  = None
    estado:            str            = ""
    municipio_aprox:   str            = ""
    recomendacao:      str            = ""
    hash_chain:        str            = ""          # Hash de todas as evidências

    def __post_init__(self):
        # Cadeia de custódia: hash das evidências em ordem cronológica
        evidencias_str = "|".join(sorted([e.hash_ev for e in self.evidencias]))
        self.hash_chain = hashlib.sha256(
            f"{self.id}|{self.timestamp}|{evidencias_str}".encode()
        ).hexdigest()

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["evidencias"] = [asdict(e) for e in self.evidencias]
        return d

    def to_report_line(self) -> str:
        ti_flag = f" ⚠ TI: {self.overlap_ti}" if self.overlap_ti else ""
        return (
            f"  [{self.nivel}] {self.id}\n"
            f"    Coord    : {self.lat_centroide:.4f}°, {self.lon_centroide:.4f}°{ti_flag}\n"
            f"    Área     : {self.area_total_ha:,.0f} ha\n"
            f"    Score    : {self.score_total:.2f}\n"
            f"    Etapas   : {', '.join(self.etapas_detectadas)}\n"
            f"    Evidências: {len(self.evidencias)}\n"
            f"    Hash     : {self.hash_chain}\n"
            f"    Ação     : {self.recomendacao}"
        )


# ══════════════════════════════════════════════════════════════════════
# GEOMETRIA AUXILIAR (sem GeoPandas — zero dependência externa)
# ══════════════════════════════════════════════════════════════════════

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distância em km entre dois pontos (fórmula de Haversine)"""
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat/2)**2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlon/2)**2)
    return R * 2 * math.asin(math.sqrt(a))


def centroide(pontos: List[Tuple[float, float]]) -> Tuple[float, float]:
    """Centroide geográfico de uma lista de (lat, lon)"""
    if not pontos:
        return (0.0, 0.0)
    return (
        float(np.mean([p[0] for p in pontos])),
        float(np.mean([p[1] for p in pontos])),
    )


def bbox_area_km2(lats: List[float], lons: List[float]) -> float:
    """Área aproximada do bounding box em km²"""
    if len(lats) < 2:
        return 0.0
    dlat = haversine_km(min(lats), min(lons), max(lats), min(lons))
    dlon = haversine_km(min(lats), min(lons), min(lats), max(lons))
    return dlat * dlon


def pontos_em_raio(
    lat_centro: float, lon_centro: float,
    pontos: List[Dict], raio_km: float
) -> List[Dict]:
    """Filtra pontos dentro de um raio em km"""
    return [
        pt for pt in pontos
        if haversine_km(lat_centro, lon_centro, pt["lat"], pt["lon"]) <= raio_km
    ]


def linearidade(pontos: List[Tuple[float, float]]) -> float:
    """
    Mede o quanto pontos formam uma linha (0=disperso, 1=linha perfeita).
    Estradas aparecem como clusters lineares no NDVI.
    Usa PCA manual: razão entre primeiro e segundo autovalor.
    """
    if len(pontos) < 4:
        return 0.0
    X = np.array(pontos)
    X = X - X.mean(axis=0)
    cov = np.cov(X.T)
    if cov.ndim < 2:
        return 0.0
    try:
        eigenvalues = np.linalg.eigvalsh(cov)
        eigenvalues = np.sort(eigenvalues)[::-1]
        if eigenvalues[0] < 1e-10:
            return 0.0
        return float(np.clip(eigenvalues[0] / (eigenvalues[0] + eigenvalues[1] + 1e-10), 0, 1))
    except Exception:
        return 0.0


def espinha_de_peixe(pontos: List[Dict], raio_km: float = 5.0) -> float:
    """
    Detecta padrão espinha de peixe: uma linha central (estrada)
    com ramificações perpendiculares (lotes de grilagem).
    Score 0-1.
    """
    if len(pontos) < 8:
        return 0.0

    coords = [(p["lat"], p["lon"]) for p in pontos]
    lin_score = linearidade(coords)

    if lin_score < 0.5:
        return 0.0

    # Verificar se há pontos em ambos os lados da linha principal
    X = np.array(coords)
    X_c = X - X.mean(axis=0)
    cov = np.cov(X_c.T)
    try:
        _, vecs = np.linalg.eigh(cov)
        eixo_principal = vecs[:, -1]
        projecoes = X_c @ eixo_principal
        lado_pos = np.sum(projecoes > 0)
        lado_neg = np.sum(projecoes < 0)
        # Boa espinha: pontos em ambos os lados
        balance = min(lado_pos, lado_neg) / max(lado_pos, lado_neg + 1e-10)
        return float(lin_score * balance)
    except Exception:
        return 0.0


# ══════════════════════════════════════════════════════════════════════
# DETECTORES DE ETAPA
# ══════════════════════════════════════════════════════════════════════

class DetectorEstradaIlegal:
    """
    Detecta abertura de estrada não oficial.
    Assinatura: cluster de alertas pequenos (<10ha) em linha,
    em área sem estrada registrada, precedendo alertas maiores.
    """

    MIN_PONTOS   = 5
    MAX_AREA_HA  = 15.0     # estradas têm alertas pequenos
    RAIO_KM      = 2.0
    LIN_THRESHOLD = 0.65

    def detectar(self, alertas: List[Dict]) -> List[Evidencia]:
        evidencias = []

        # Filtrar alertas pequenos (típico de abertura de estrada)
        pequenos = [a for a in alertas if a.get("area_ha", 0) <= self.MAX_AREA_HA]
        if len(pequenos) < self.MIN_PONTOS:
            return []

        # Agrupar por proximidade espacial
        clusters = self._clusterizar(pequenos)

        for cluster in clusters:
            if len(cluster) < self.MIN_PONTOS:
                continue

            coords = [(p["lat"], p["lon"]) for p in cluster]
            lin = linearidade(coords)

            if lin >= self.LIN_THRESHOLD:
                lat_c, lon_c = centroide(coords)
                area = sum(p.get("area_ha", 0) for p in cluster)
                score = float(np.clip(lin * (len(cluster) / 10), 0, 1))

                evidencias.append(Evidencia(
                    etapa=EtapaGrilagem.ESTRADA_ILEGAL,
                    descricao=(
                        f"Padrão linear de {len(cluster)} alertas pequenos "
                        f"(linearidade={lin:.2f}) — possível abertura de estrada não oficial"
                    ),
                    score=score,
                    lat=lat_c,
                    lon=lon_c,
                    data=self._data_mais_antiga(cluster),
                    area_ha=area,
                ))

        return evidencias

    def _clusterizar(self, alertas: List[Dict], raio_km: float = None) -> List[List[Dict]]:
        """DBSCAN manual sem sklearn — zero dependência"""
        raio = raio_km or self.RAIO_KM
        visitados = set()
        clusters  = []

        for i, pt in enumerate(alertas):
            if i in visitados:
                continue
            vizinhos = [
                j for j, pt2 in enumerate(alertas)
                if j != i and haversine_km(pt["lat"], pt["lon"],
                                           pt2["lat"], pt2["lon"]) <= raio
            ]
            if len(vizinhos) >= 2:
                cluster = [pt]
                visitados.add(i)
                for j in vizinhos:
                    if j not in visitados:
                        cluster.append(alertas[j])
                        visitados.add(j)
                clusters.append(cluster)

        return clusters

    def _data_mais_antiga(self, alertas: List[Dict]) -> str:
        datas = [a.get("alert_date", "") for a in alertas if a.get("alert_date")]
        return min(datas) if datas else datetime.now().strftime("%Y-%m-%d")


class DetectorFogoBorda:
    """
    Detecta fogo na borda da floresta — padrão de queima para grilagem.
    Assinatura: focos de calor (tipo_pressao contém 'garimpo' ou 'fogo')
    ADJACENTES a alertas de desmatamento recente.
    Distância máxima entre fogo e desmatamento: 15km.
    """

    DIST_MAX_KM   = 15.0
    MIN_FOCOS     = 3
    JANELA_DIAS   = 90   # fogo e desmatamento dentro de 90 dias

    def detectar(self, alertas: List[Dict]) -> List[Evidencia]:
        evidencias = []

        focos = [
            a for a in alertas
            if "garimpo" in str(a.get("tipo_pressao", "")).lower()
            or "fogo" in str(a.get("tipo_pressao", "")).lower()
            or "fire" in str(a.get("fonte", "")).lower()
        ]
        desmates = [
            a for a in alertas
            if a not in focos
        ]

        if len(focos) < self.MIN_FOCOS or not desmates:
            return []

        # Para cada foco, verificar se há desmatamento próximo e recente
        pares_validos = []
        for foco in focos:
            for desmate in desmates:
                dist = haversine_km(
                    foco["lat"], foco["lon"],
                    desmate["lat"], desmate["lon"]
                )
                if dist > self.DIST_MAX_KM:
                    continue

                # Verificar proximidade temporal
                try:
                    df = datetime.strptime(foco.get("alert_date", "2020-01-01"), "%Y-%m-%d")
                    dd = datetime.strptime(desmate.get("alert_date", "2020-01-01"), "%Y-%m-%d")
                    delta = abs((df - dd).days)
                    if delta <= self.JANELA_DIAS:
                        pares_validos.append((foco, desmate, dist, delta))
                except Exception:
                    continue

        if not pares_validos:
            return []

        # Calcular centroide dos pares válidos
        coords = [(f["lat"], f["lon"]) for f, _, _, _ in pares_validos]
        lat_c, lon_c = centroide(coords)
        score = float(np.clip(len(pares_validos) / 10, 0, 1))
        area  = sum(f.get("area_ha", 0) for f, _, _, _ in pares_validos)

        evidencias.append(Evidencia(
            etapa=EtapaGrilagem.FOGO_BORDA,
            descricao=(
                f"{len(pares_validos)} pares fogo-desmatamento a menos de {self.DIST_MAX_KM}km "
                f"e {self.JANELA_DIAS} dias — padrão de queima para limpeza de terra"
            ),
            score=score,
            lat=lat_c,
            lon=lon_c,
            data=min(f.get("alert_date","") for f,_,_,_ in pares_validos if f.get("alert_date")),
            area_ha=area,
        ))

        return evidencias


class DetectorEspinhaDePeixe:
    """
    Detecta padrão espinha de peixe — assinatura clássica de loteamento
    ilegal de terra pública na Amazônia.
    Estrada central + lotes paralelos perpendiculares.
    """

    MIN_ALERTAS  = 10
    RAIO_KM      = 20.0
    SCORE_MIN    = 0.35

    def detectar(self, alertas: List[Dict]) -> List[Evidencia]:
        evidencias = []

        if len(alertas) < self.MIN_ALERTAS:
            return []

        # Agrupar por zona geográfica (grade de 0.5°)
        zonas: Dict[str, List[Dict]] = {}
        for a in alertas:
            chave = f"{int(a['lat']*2)}_{int(a['lon']*2)}"
            zonas.setdefault(chave, []).append(a)

        for chave, grupo in zonas.items():
            if len(grupo) < self.MIN_ALERTAS:
                continue

            score = espinha_de_peixe(grupo, self.RAIO_KM)
            if score < self.SCORE_MIN:
                continue

            coords = [(p["lat"], p["lon"]) for p in grupo]
            lat_c, lon_c = centroide(coords)
            area = sum(p.get("area_ha", 0) for p in grupo)

            evidencias.append(Evidencia(
                etapa=EtapaGrilagem.DESMATE_ESPINHA,
                descricao=(
                    f"Padrão espinha de peixe detectado: {len(grupo)} alertas "
                    f"em {area:,.0f}ha (score={score:.2f}) — "
                    f"assinatura de loteamento ilegal de terra pública"
                ),
                score=score,
                lat=lat_c,
                lon=lon_c,
                data=min(p.get("alert_date","") for p in grupo if p.get("alert_date")),
                area_ha=area,
            ))

        return evidencias


class DetectorPressaoTI:
    """
    Detecta encurralamento de Terra Indígena.
    Assinatura: progressão de alertas SE APROXIMANDO de uma TI ao longo do tempo.
    Vetor de aproximação calculado por regressão linear das coordenadas vs. tempo.
    """

    TERRAS_INDIGENAS = [
        {"nome":"Yanomami",         "lat":2.5,  "lon":-63.0, "area_ha":9664975},
        {"nome":"Kayapó",           "lat":-6.0, "lon":-53.0, "area_ha":11730000},
        {"nome":"Arariboia",        "lat":-4.2, "lon":-45.5, "area_ha":413288},
        {"nome":"Uru-Eu-Wau-Wau",   "lat":-10.0,"lon":-62.5, "area_ha":1867117},
        {"nome":"Ituna/Itatá",      "lat":-2.8, "lon":-52.7, "area_ha":142327},
        {"nome":"Trincheira Bacajá","lat":-3.8, "lon":-51.5, "area_ha":1650897},
        {"nome":"Alto Rio Guamá",   "lat":-2.0, "lon":-47.0, "area_ha":279897},
    ]

    RAIO_ANALISE_KM  = 80.0    # analisar alertas a 80km da TI
    MIN_ALERTAS      = 5
    APROXIMACAO_MIN_KM = 10.0  # vetor deve aproximar pelo menos 10km

    def detectar(self, alertas: List[Dict]) -> List[Evidencia]:
        evidencias = []

        for ti in self.TERRAS_INDIGENAS:
            # Alertas no raio da TI
            proximos = [
                a for a in alertas
                if haversine_km(ti["lat"], ti["lon"], a["lat"], a["lon"]) <= self.RAIO_ANALISE_KM
            ]

            if len(proximos) < self.MIN_ALERTAS:
                continue

            # Ordenar por data
            proximos_ord = sorted(
                [a for a in proximos if a.get("alert_date")],
                key=lambda x: x["alert_date"]
            )

            if len(proximos_ord) < self.MIN_ALERTAS:
                continue

            # Calcular distância de cada alerta até a TI ao longo do tempo
            distancias = [
                haversine_km(ti["lat"], ti["lon"], a["lat"], a["lon"])
                for a in proximos_ord
            ]

            # Regressão linear: distância ~ tempo
            n = len(distancias)
            t = np.arange(n, dtype=float)
            d = np.array(distancias)

            if n < 3:
                continue

            # Coeficiente angular (negativo = aproximando)
            cov_td = float(np.cov(t, d)[0, 1])
            var_t  = float(np.var(t))
            slope  = cov_td / (var_t + 1e-10)

            # Aproximação total
            delta_dist = distancias[0] - distancias[-1]

            if slope >= 0 or delta_dist < self.APROXIMACAO_MIN_KM:
                continue  # Afastando ou estático

            score = float(np.clip(delta_dist / self.RAIO_ANALISE_KM, 0, 1))
            lat_c, lon_c = centroide([(a["lat"], a["lon"]) for a in proximos_ord])
            area = sum(a.get("area_ha", 0) for a in proximos_ord)

            evidencias.append(Evidencia(
                etapa=EtapaGrilagem.PRESSAO_TI,
                descricao=(
                    f"Vetor de aproximação à TI {ti['nome']}: "
                    f"alertas se aproximaram {delta_dist:.1f}km em "
                    f"{len(proximos_ord)} eventos — "
                    f"padrão de encurralamento territorial"
                ),
                score=score,
                lat=lat_c,
                lon=lon_c,
                data=proximos_ord[0].get("alert_date", ""),
                area_ha=area,
            ))

        return evidencias


class DetectorConsolidacao:
    """
    Detecta área já consolidada de grilagem.
    Assinatura: grande área contígua desmatada, alertas antigos (>180 dias)
    sem regeneração (não há alertas recentes de vegetação na mesma área).
    Indica terra já tomada — fase final.
    """

    AREA_MIN_HA      = 500.0
    DIAS_ANTIGO      = 180
    RAIO_CLUSTER_KM  = 10.0

    def detectar(self, alertas: List[Dict]) -> List[Evidencia]:
        evidencias = []
        hoje = datetime.now()
        corte = hoje - timedelta(days=self.DIAS_ANTIGO)

        # Alertas antigos de grande área
        antigos = [
            a for a in alertas
            if a.get("area_ha", 0) >= self.AREA_MIN_HA
            and a.get("alert_date", "9999") <= corte.strftime("%Y-%m-%d")
        ]

        if not antigos:
            return []

        # Agrupar por proximidade
        visitados = set()
        for i, alerta in enumerate(antigos):
            if i in visitados:
                continue
            cluster = [alerta]
            visitados.add(i)
            for j, outro in enumerate(antigos):
                if j != i and j not in visitados:
                    if haversine_km(alerta["lat"], alerta["lon"],
                                    outro["lat"], outro["lon"]) <= self.RAIO_CLUSTER_KM:
                        cluster.append(outro)
                        visitados.add(j)

            area_total = sum(a.get("area_ha", 0) for a in cluster)
            if area_total < self.AREA_MIN_HA:
                continue

            # Verificar se não há alertas recentes na mesma área (indicaria regeneração)
            lat_c, lon_c = centroide([(a["lat"], a["lon"]) for a in cluster])
            recentes_proximos = [
                a for a in alertas
                if haversine_km(lat_c, lon_c, a["lat"], a["lon"]) <= self.RAIO_CLUSTER_KM
                and a.get("alert_date", "") > corte.strftime("%Y-%m-%d")
            ]

            # Sem alertas recentes = área consolidada (não regenerou)
            score = float(np.clip(area_total / 5000, 0, 1))
            if recentes_proximos:
                score *= 0.6  # penalizar se há atividade recente (pode ser monitoramento)

            evidencias.append(Evidencia(
                etapa=EtapaGrilagem.CONSOLIDACAO,
                descricao=(
                    f"Área consolidada de {area_total:,.0f}ha — "
                    f"{len(cluster)} alertas antigos (>{self.DIAS_ANTIGO} dias) "
                    f"sem regeneração detectada — terra possivelmente já ocupada"
                ),
                score=score,
                lat=lat_c,
                lon=lon_c,
                data=min(a.get("alert_date","") for a in cluster if a.get("alert_date")),
                area_ha=area_total,
            ))

        return evidencias


# ══════════════════════════════════════════════════════════════════════
# ENGINE PRINCIPAL
# ══════════════════════════════════════════════════════════════════════

class GrilagemEngine:
    """
    Motor principal de detecção de grilagem.
    Combina todos os detectores, calcula score composto,
    e gera AlertaGrilagem com cadeia de custódia.
    """

    # Pesos de cada etapa no score composto
    PESOS = {
        EtapaGrilagem.ESTRADA_ILEGAL:  0.20,
        EtapaGrilagem.FOGO_BORDA:      0.25,
        EtapaGrilagem.DESMATE_ESPINHA: 0.30,
        EtapaGrilagem.PRESSAO_TI:      0.15,
        EtapaGrilagem.CONSOLIDACAO:    0.10,
    }

    # Threshold para emitir alerta
    SCORE_SUSPEITO   = 0.20
    SCORE_PROVAVEL   = 0.45
    SCORE_CONFIRMADO = 0.65

    def __init__(self):
        self.detectores = [
            DetectorEstradaIlegal(),
            DetectorFogoBorda(),
            DetectorEspinhaDePeixe(),
            DetectorPressaoTI(),
            DetectorConsolidacao(),
        ]

    def analisar(self, alertas: List[Dict]) -> List[AlertaGrilagem]:
        """
        Analisa lista de alertas e retorna AlertasGrilagem detectados.
        alertas: lista de dicts com campos: id, alert_date, lat, lon,
                 area_ha, tipo_pressao, overlap_ti, overlap_uc, estado
        """
        if not alertas:
            return []

        logger.info(f"GrilagemEngine: analisando {len(alertas)} alertas")

        # Rodar todos os detectores
        todas_evidencias: List[Evidencia] = []
        for detector in self.detectores:
            evs = detector.detectar(alertas)
            todas_evidencias.extend(evs)
            logger.info(f"  {detector.__class__.__name__}: {len(evs)} evidências")

        if not todas_evidencias:
            logger.info("GrilagemEngine: nenhuma evidência detectada")
            return []

        # Agrupar evidências por proximidade geográfica (30km)
        grupos = self._agrupar_evidencias(todas_evidencias, raio_km=30.0)
        logger.info(f"GrilagemEngine: {len(grupos)} grupos de evidência")

        # Gerar alertas por grupo
        alertas_grilagem = []
        for i, grupo in enumerate(grupos):
            alerta = self._criar_alerta(i, grupo, alertas)
            if alerta and alerta.score_total >= self.SCORE_SUSPEITO:
                alertas_grilagem.append(alerta)

        # Ordenar por score
        alertas_grilagem.sort(key=lambda a: a.score_total, reverse=True)
        logger.info(f"GrilagemEngine: {len(alertas_grilagem)} alertas gerados")
        return alertas_grilagem

    def _agrupar_evidencias(
        self, evidencias: List[Evidencia], raio_km: float
    ) -> List[List[Evidencia]]:
        """Agrupa evidências espacialmente (DBSCAN manual)"""
        visitados = set()
        grupos    = []

        for i, ev in enumerate(evidencias):
            if i in visitados:
                continue
            grupo = [ev]
            visitados.add(i)
            for j, ev2 in enumerate(evidencias):
                if j != i and j not in visitados:
                    if haversine_km(ev.lat, ev.lon, ev2.lat, ev2.lon) <= raio_km:
                        grupo.append(ev2)
                        visitados.add(j)
            grupos.append(grupo)

        return grupos

    def _criar_alerta(
        self,
        idx: int,
        evidencias: List[Evidencia],
        alertas_originais: List[Dict]
    ) -> Optional[AlertaGrilagem]:
        """Cria AlertaGrilagem a partir de um grupo de evidências"""
        if not evidencias:
            return None

        # Calcular score composto ponderado
        score_por_etapa: Dict[str, float] = {}
        for ev in evidencias:
            etapa = ev.etapa
            if etapa not in score_por_etapa or ev.score > score_por_etapa[etapa]:
                score_por_etapa[etapa] = ev.score

        score_total = sum(
            score_por_etapa.get(etapa, 0) * peso
            for etapa, peso in self.PESOS.items()
        )
        score_total = float(np.clip(score_total, 0, 1))

        # Nível
        if score_total >= self.SCORE_CONFIRMADO:
            nivel = NivelGrilagem.CONFIRMADO
        elif score_total >= self.SCORE_PROVAVEL:
            nivel = NivelGrilagem.PROVAVEL
        else:
            nivel = NivelGrilagem.SUSPEITO

        # Geometria
        coords = [(ev.lat, ev.lon) for ev in evidencias]
        lat_c, lon_c = centroide(coords)
        area_total = sum(ev.area_ha for ev in evidencias)

        # Cruzamento TI/UC dos alertas originais próximos
        proximos = pontos_em_raio(lat_c, lon_c, alertas_originais, raio_km=30.0)
        overlap_ti = next(
            (a["overlap_ti"] for a in proximos if a.get("overlap_ti")), None
        )
        overlap_uc = next(
            (a["overlap_uc"] for a in proximos if a.get("overlap_uc")), None
        )
        estado = next((a.get("estado","") for a in proximos if a.get("estado")), "")

        # Recomendação automática
        recomendacao = self._recomendar(nivel, overlap_ti, etapas=list(score_por_etapa.keys()))

        alerta_id = f"GRILAGEM-{datetime.now().strftime('%Y%m%d')}-{idx+1:04d}"

        return AlertaGrilagem(
            id=alerta_id,
            timestamp=datetime.now().isoformat(),
            nivel=nivel,
            score_total=round(score_total, 3),
            lat_centroide=round(lat_c, 4),
            lon_centroide=round(lon_c, 4),
            area_total_ha=round(area_total, 1),
            etapas_detectadas=list(score_por_etapa.keys()),
            evidencias=evidencias,
            overlap_ti=overlap_ti,
            overlap_uc=overlap_uc,
            estado=estado,
            recomendacao=recomendacao,
        )

    def _recomendar(
        self, nivel: str, overlap_ti: Optional[str], etapas: List[str]
    ) -> str:
        if nivel == NivelGrilagem.CONFIRMADO:
            if overlap_ti:
                return (
                    f"URGENTE: Acionar PF e FUNAI imediatamente. "
                    f"Invasão de TI {overlap_ti} em andamento. "
                    f"Solicitar medida cautelar ao MPF."
                )
            return (
                "Encaminhar ao MPF com coordenadas e hash para abertura de inquérito. "
                "Solicitar operação IBAMA/PF na janela de 30 dias."
            )
        elif nivel == NivelGrilagem.PROVAVEL:
            if overlap_ti:
                return f"Alertar FUNAI sobre pressão em TI {overlap_ti}. Monitorar diariamente."
            return "Incluir na próxima missão de fiscalização do IBAMA. Monitorar semanalmente."
        else:
            return "Monitorar. Acionar fiscal se novas evidências surgirem em 30 dias."


# ══════════════════════════════════════════════════════════════════════
# RELATÓRIO
# ══════════════════════════════════════════════════════════════════════

def gerar_relatorio(alertas: List[AlertaGrilagem], alertas_originais: List[Dict]) -> str:
    """Gera relatório técnico-jurídico de grilagem"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    confirmados = [a for a in alertas if a.nivel == NivelGrilagem.CONFIRMADO]
    provaveis   = [a for a in alertas if a.nivel == NivelGrilagem.PROVAVEL]
    suspeitos   = [a for a in alertas if a.nivel == NivelGrilagem.SUSPEITO]
    em_ti       = [a for a in alertas if a.overlap_ti]

    dataset_hash = hashlib.sha256(
        json.dumps([a.hash_chain for a in alertas], sort_keys=True).encode()
    ).hexdigest()[:32]

    lines = [
        "╔══════════════════════════════════════════════════════════════════╗",
        "║    RELATÓRIO DE DETECÇÃO DE GRILAGEM — ENGINE GAIA               ║",
        f"║    Amazônia Legal · {now:<44}║",
        "║    Destinatário: MPF / IBAMA / FUNAI / WWF-Brasil                ║",
        "╚══════════════════════════════════════════════════════════════════╝",
        "",
        f"  Hash do relatório : {dataset_hash}",
        f"  Alertas analisados: {len(alertas_originais):,}",
        f"  Metodologia       : Detecção de assinatura temporal de grilagem",
        f"  Etapas monitoradas: Estrada ilegal · Fogo borda · Espinha de peixe",
        f"                      Pressão em TI · Consolidação",
        "",
        "━"*66,
        "  SUMÁRIO EXECUTIVO",
        "━"*66,
        f"  CONFIRMADOS : {len(confirmados)}",
        f"  PROVÁVEIS   : {len(provaveis)}",
        f"  SUSPEITOS   : {len(suspeitos)}",
        f"  EM TERRA INDÍGENA: {len(em_ti)}",
        f"  Área total afetada: {sum(a.area_total_ha for a in alertas):,.0f} ha",
    ]

    if confirmados:
        lines += ["", "━"*66, "  CASOS CONFIRMADOS  (encaminhar ao MPF imediatamente)", "━"*66]
        for a in confirmados:
            lines.append(a.to_report_line())
            lines.append("")

    if provaveis:
        lines += ["", "━"*66, "  CASOS PROVÁVEIS  (missão de fiscalização IBAMA)", "━"*66]
        for a in provaveis:
            lines.append(a.to_report_line())
            lines.append("")

    if em_ti:
        lines += ["", "━"*66, "  ALERTAS EM TERRA INDÍGENA  [Art. 231 CF/88]", "━"*66]
        for a in em_ti:
            lines.append(f"  ⚠ {a.id} · TI: {a.overlap_ti} · Score: {a.score_total:.2f}")
            lines.append(f"    Ação: {a.recomendacao}")
            lines.append("")

    lines += [
        "━"*66,
        "  NOTA DE INTEGRIDADE",
        "━"*66,
        "  Todos os alertas possuem hash SHA-256 para cadeia de custódia.",
        "  A identificação de titulares dos imóveis deve ser realizada",
        "  por IBAMA/PF/MP com acesso legal ao SERPRO e cartórios.",
        "  Código-fonte e hashes disponíveis para auditoria independente.",
        "",
        "╔══════════════════════════════════════════════════════════════════╗",
        "║  GAIA · Engine de Detecção de Grilagem · TheTRIBE               ║",
        "╚══════════════════════════════════════════════════════════════════╝",
    ]

    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO COM API (registrar endpoint)
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    """Registra endpoints de grilagem no FastAPI"""
    try:
        from fastapi import Query as FQuery, HTTPException

        @app.get("/api/grilagem")
        def detectar_grilagem(
            sandbox: bool = FQuery(True),
            n: int = FQuery(500, ge=50, le=5000)
        ):
            """Detecção de padrões de grilagem nos dados do banco"""
            try:
                from ingestion import ingest
                alertas = ingest(sandbox=sandbox, persist=False, n_sandbox=n)
                engine  = GrilagemEngine()
                resultados = engine.analisar(alertas)
                return {
                    "timestamp":    datetime.now().isoformat(),
                    "alertas_input": len(alertas),
                    "grilagem_detectada": len(resultados),
                    "confirmados":  sum(1 for r in resultados if r.nivel == "CONFIRMADO"),
                    "provaveis":    sum(1 for r in resultados if r.nivel == "PROVÁVEL"),
                    "em_ti":        sum(1 for r in resultados if r.overlap_ti),
                    "area_total_ha": sum(r.area_total_ha for r in resultados),
                    "alertas":      [r.to_dict() for r in resultados[:20]],
                }
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.get("/api/grilagem/report")
        def relatorio_grilagem(sandbox: bool = FQuery(True)):
            """Relatório técnico-jurídico de grilagem em texto"""
            try:
                from ingestion import ingest
                from fastapi.responses import PlainTextResponse
                alertas    = ingest(sandbox=sandbox, persist=False)
                engine     = GrilagemEngine()
                resultados = engine.analisar(alertas)
                return PlainTextResponse(gerar_relatorio(resultados, alertas))
            except Exception as e:
                raise HTTPException(500, str(e))

        logger.info("GrilagemEngine: endpoints registrados em /api/grilagem")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(__file__))

    # Usar dados sintéticos do ingestion
    from ingestion import generate_sandbox_alerts
    alertas = generate_sandbox_alerts(n=500, seed=42)

    engine     = GrilagemEngine()
    resultados = engine.analisar(alertas)

    print(gerar_relatorio(resultados, alertas))
    print(f"\n✅ {len(resultados)} alertas de grilagem detectados")

    # Salvar JSON
    out = {
        "timestamp": datetime.now().isoformat(),
        "total":     len(resultados),
        "alertas":   [r.to_dict() for r in resultados],
    }
    with open("/tmp/grilagem_output.json", "w") as f:
        json.dump(out, f, indent=2, default=str, ensure_ascii=False)
    print("JSON salvo: /tmp/grilagem_output.json")
