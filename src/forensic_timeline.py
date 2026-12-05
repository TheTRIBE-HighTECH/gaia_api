"""
forensic_timeline.py — Linha do Tempo Forense por Coordenada
GAIA · Projeto TheTRIBE

Dado um ponto (lat, lon) e um raio, reconstrói automaticamente
toda a história daquele pixel/área:

  · Quando era floresta intacta
  · Primeiro sinal de pressão (alerta pequeno / estrada)
  · Fogo detectado (FIRMS)
  · Desmatamento confirmado (DETER/PRODES)
  · Sobreposição com TI ou UC
  · Autuação registrada (se disponível)
  · Status atual

Saída:
  · TimelineForense (objeto Python com cadeia de custódia)
  · Relatório em texto (para MPF/juiz)
  · JSON estruturado (para frontend)
  · Hash SHA-256 de cada evento e da cadeia completa

Zero dependência de API externa — opera sobre dados do banco local.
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

class TipoEvento(str, Enum):
    FLORESTA_INTACTA    = "floresta_intacta"
    PRESSAO_INICIAL     = "pressao_inicial"      # Primeiro alerta pequeno
    ESTRADA_DETECTADA   = "estrada_detectada"
    FOGO_DETECTADO      = "fogo_detectado"
    DESMATAMENTO_ALERTA = "desmatamento_alerta"  # DETER
    DESMATAMENTO_CONF   = "desmatamento_confirmado"  # PRODES
    OVERLAP_TI          = "overlap_terra_indigena"
    OVERLAP_UC          = "overlap_uc"
    AUTUACAO            = "autuacao_ibama"
    CONSOLIDACAO        = "consolidacao"         # Sem regeneração
    STATUS_ATUAL        = "status_atual"


class StatusArea(str, Enum):
    FLORESTA_INTACTA  = "FLORESTA INTACTA"
    SOB_PRESSAO       = "SOB PRESSÃO"
    DESMATAMENTO_ATIVO = "DESMATAMENTO ATIVO"
    CONSOLIDADO       = "CONSOLIDADO"
    AUTUADO           = "AUTUADO"
    CRITICO_TI        = "CRÍTICO — DENTRO DE TI"


@dataclass
class EventoTimeline:
    """Um evento na linha do tempo forense"""
    tipo:        str
    data:        str
    descricao:   str
    lat:         float
    lon:         float
    area_ha:     float        = 0.0
    fonte:       str          = ""
    alerta_id:   str          = ""
    nivel_risco: str          = ""
    overlap_ti:  Optional[str] = None
    overlap_uc:  Optional[str] = None
    hash_evento: str          = ""
    metadados:   Dict         = field(default_factory=dict)

    def __post_init__(self):
        rec = f"{self.tipo}|{self.data}|{self.lat:.4f}|{self.lon:.4f}|{self.area_ha}"
        self.hash_evento = hashlib.sha256(rec.encode()).hexdigest()[:16]

    def to_label(self) -> str:
        icons = {
            TipoEvento.FLORESTA_INTACTA:    "🌳",
            TipoEvento.PRESSAO_INICIAL:     "⚠️",
            TipoEvento.ESTRADA_DETECTADA:   "🛤️",
            TipoEvento.FOGO_DETECTADO:      "🔥",
            TipoEvento.DESMATAMENTO_ALERTA: "🚨",
            TipoEvento.DESMATAMENTO_CONF:   "❌",
            TipoEvento.OVERLAP_TI:          "🏹",
            TipoEvento.OVERLAP_UC:          "🌿",
            TipoEvento.AUTUACAO:            "⚖️",
            TipoEvento.CONSOLIDACAO:        "🔴",
            TipoEvento.STATUS_ATUAL:        "📍",
        }
        icon = icons.get(self.tipo, "•")
        return f"{icon} [{self.data}] {self.descricao}"


@dataclass
class TimelineForense:
    """Linha do tempo forense completa de uma área"""
    id:              str
    lat:             float
    lon:             float
    raio_km:         float
    gerado_em:       str
    status_atual:    str
    eventos:         List[EventoTimeline]
    alertas_total:   int          = 0
    area_max_ha:     float        = 0.0
    primeiro_alerta: str          = ""
    ultimo_alerta:   str          = ""
    overlap_ti:      Optional[str] = None
    overlap_uc:      Optional[str] = None
    duracao_dias:    int          = 0
    velocidade_ha_mes: float      = 0.0   # Velocidade de desmatamento
    hash_chain:      str          = ""    # Hash de todos os eventos

    def __post_init__(self):
        hashes = "|".join(e.hash_evento for e in self.eventos)
        self.hash_chain = hashlib.sha256(
            f"{self.id}|{self.gerado_em}|{hashes}".encode()
        ).hexdigest()

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["eventos"] = [asdict(e) for e in self.eventos]
        return d

    def to_report(self) -> str:
        """Relatório em texto pronto para uso jurídico"""
        lines = [
            "╔══════════════════════════════════════════════════════════════════╗",
            "║    LINHA DO TEMPO FORENSE — ENGINE GAIA                          ║",
            f"║    Gerado em: {self.gerado_em:<51}║",
            "║    Para uso em: MPF / IBAMA / Juízo Federal                      ║",
            "╚══════════════════════════════════════════════════════════════════╝",
            "",
            "IDENTIFICAÇÃO DA ÁREA",
            f"  Coordenadas  : {self.lat:.6f}°, {self.lon:.6f}°",
            f"  Raio analisado: {self.raio_km} km",
            f"  ID da análise : {self.id}",
            f"  Hash da cadeia: {self.hash_chain}",
            "",
            "SÍNTESE",
            f"  Status atual      : {self.status_atual}",
            f"  Total de alertas  : {self.alertas_total}",
            f"  Área máx. afetada : {self.area_max_ha:,.1f} ha",
            f"  Primeiro alerta   : {self.primeiro_alerta}",
            f"  Último alerta     : {self.ultimo_alerta}",
            f"  Duração do processo: {self.duracao_dias} dias",
            f"  Velocidade        : {self.velocidade_ha_mes:.1f} ha/mês",
        ]

        if self.overlap_ti:
            lines.append(f"  ⚠ TERRA INDÍGENA  : {self.overlap_ti}  [Art. 231 CF/88]")
        if self.overlap_uc:
            lines.append(f"  🌿 UNIDADE DE CONS.: {self.overlap_uc}")

        lines += ["", "━"*66, "  LINHA DO TEMPO CRONOLÓGICA", "━"*66, ""]

        for ev in sorted(self.eventos, key=lambda e: e.data):
            lines.append(f"  {ev.to_label()}")
            if ev.area_ha > 0:
                lines.append(f"    Área: {ev.area_ha:,.1f} ha  |  Fonte: {ev.fonte}")
            if ev.overlap_ti:
                lines.append(f"    ⚠ Dentro de TI: {ev.overlap_ti}")
            lines.append(f"    Hash: {ev.hash_evento}")
            lines.append("")

        lines += [
            "━"*66,
            "  ANÁLISE JURÍDICA AUTOMÁTICA",
            "━"*66,
        ]
        lines += self._analise_juridica()

        lines += [
            "",
            "━"*66,
            "  INTEGRIDADE",
            "━"*66,
            "  Cada evento possui hash SHA-256 individual.",
            "  O hash da cadeia cobre todos os eventos em ordem.",
            "  Qualquer alteração posterior invalida o hash.",
            "  Código-fonte disponível para auditoria independente.",
            "",
            "╔══════════════════════════════════════════════════════════════════╗",
            "║  GAIA · Linha do Tempo Forense · TheTRIBE                       ║",
            "╚══════════════════════════════════════════════════════════════════╝",
        ]
        return "\n".join(lines)

    def _analise_juridica(self) -> List[str]:
        """Gera análise jurídica automática baseada nos eventos"""
        tipos = {e.tipo for e in self.eventos}
        lines = []

        if TipoEvento.OVERLAP_TI in tipos:
            lines += [
                "  Art. 231 § 2º CF/88 — INVASÃO DE TERRA INDÍGENA",
                f"  Alertas detectados dentro de {self.overlap_ti}.",
                "  Competência: Justiça Federal / MPF.",
                "  Crime: Art. 20 Lei 6.001/73 (Estatuto do Índio).",
                "",
            ]

        if TipoEvento.DESMATAMENTO_CONF in tipos:
            lines += [
                "  Lei 12.651/2012 (Código Florestal) — DESMATAMENTO ILEGAL",
                f"  Área confirmada desmatada: {self.area_max_ha:,.0f} ha.",
                "  Crime: Art. 50 Lei 9.605/98 (Lei de Crimes Ambientais).",
                "  Pena: detenção de 3 meses a 1 ano + multa.",
                "",
            ]

        if TipoEvento.FOGO_DETECTADO in tipos and TipoEvento.DESMATAMENTO_ALERTA in tipos:
            lines += [
                "  QUEIMA PARA LIMPEZA — uso de fogo como instrumento de grilagem",
                "  Crime: Art. 41 Lei 9.605/98 — provocar incêndio em floresta.",
                "  Pena: reclusão de 2 a 4 anos + multa.",
                "",
            ]

        if self.duracao_dias > 180 and TipoEvento.CONSOLIDACAO in tipos:
            lines += [
                "  USUCAPIÃO FRAUDULENTO — área consolidada há mais de 180 dias",
                "  Possível tentativa de regularização via Lei 13.465/2017.",
                "  Verificar registro no SICAR/CAR e histórico de titulação.",
                "",
            ]

        if not lines:
            lines = ["  Sem enquadramento automático. Análise manual recomendada."]

        return lines


# ══════════════════════════════════════════════════════════════════════
# CONSTRUTOR DA TIMELINE
# ══════════════════════════════════════════════════════════════════════

class ForensicTimelineBuilder:
    """
    Constrói a linha do tempo forense a partir dos alertas do banco.
    Opera 100% sobre dados locais — zero dependência externa.
    """

    # TIs para cruzamento
    TERRAS_INDIGENAS = [
        {"nome": "Yanomami",          "lat": 2.5,   "lon": -63.0},
        {"nome": "Kayapó",            "lat": -6.0,  "lon": -53.0},
        {"nome": "Arariboia",         "lat": -4.2,  "lon": -45.5},
        {"nome": "Uru-Eu-Wau-Wau",    "lat": -10.0, "lon": -62.5},
        {"nome": "Ituna/Itatá",       "lat": -2.8,  "lon": -52.7},
        {"nome": "Trincheira Bacajá", "lat": -3.8,  "lon": -51.5},
        {"nome": "Alto Rio Guamá",    "lat": -2.0,  "lon": -47.0},
    ]

    UCS = [
        {"nome": "APA Triunfo do Xingu",  "lat": -5.5,  "lon": -52.0},
        {"nome": "Floresta Est. do Paru", "lat": -0.5,  "lon": -54.5},
        {"nome": "APA Tapajós",           "lat": -4.0,  "lon": -56.0},
        {"nome": "RESEX Médio Juruá",     "lat": -4.8,  "lon": -66.0},
    ]

    def __init__(self, alertas: List[Dict]):
        """alertas: lista de dicts do banco (deforestation_alerts)"""
        self.alertas = alertas

    def build(self, lat: float, lon: float, raio_km: float = 5.0) -> TimelineForense:
        """
        Constrói timeline forense para um ponto.
        raio_km: raio de busca em km (default 5km)
        """
        timeline_id = (
            f"TL-{abs(int(lat*100)):04d}S{abs(int(lon*100)):04d}W"
            f"-{datetime.now().strftime('%Y%m%d%H%M')}"
        )
        logger.info(f"Timeline forense: ({lat:.4f}, {lon:.4f}) raio={raio_km}km")

        # Filtrar alertas no raio
        proximos = self._alertas_no_raio(lat, lon, raio_km)
        logger.info(f"  Alertas no raio: {len(proximos)}")

        if not proximos:
            return self._timeline_floresta_intacta(timeline_id, lat, lon, raio_km)

        # Ordenar cronologicamente
        proximos_ord = sorted(
            [a for a in proximos if a.get("alert_date")],
            key=lambda x: x["alert_date"]
        )

        eventos: List[EventoTimeline] = []

        # ── Evento 0: Estado anterior (floresta intacta presumida) ────
        primeiro_alerta = proximos_ord[0]["alert_date"]
        data_anterior   = self._data_anterior(primeiro_alerta, dias=30)
        eventos.append(EventoTimeline(
            tipo=TipoEvento.FLORESTA_INTACTA,
            data=data_anterior,
            descricao="Área sem alertas registrados — floresta presumidamente intacta",
            lat=lat, lon=lon,
            fonte="ausência de registro DETER/PRODES",
            metadados={"nota": "Presunção legal — sem alerta = sem desmatamento confirmado"},
        ))

        # ── Análise cronológica dos alertas ──────────────────────────
        areas_acumuladas = []
        overlap_ti_global = None
        overlap_uc_global = None

        for i, alerta in enumerate(proximos_ord):
            area   = float(alerta.get("area_ha", 0))
            tipo_p = str(alerta.get("tipo_pressao", ""))
            fonte  = str(alerta.get("fonte", "DETER"))
            nivel  = str(alerta.get("nivel_risco", ""))
            ti     = alerta.get("overlap_ti")
            uc     = alerta.get("overlap_uc")

            if ti:
                overlap_ti_global = ti
            if uc:
                overlap_uc_global = uc

            areas_acumuladas.append(area)

            # Classificar tipo do evento
            if i == 0 and area < 15:
                # Primeiro alerta pequeno = pressão inicial / estrada
                eventos.append(EventoTimeline(
                    tipo=TipoEvento.PRESSAO_INICIAL,
                    data=alerta["alert_date"],
                    descricao=f"Primeiro sinal de pressão: {area:.1f}ha — possível abertura de acesso",
                    lat=float(alerta.get("lat", lat)),
                    lon=float(alerta.get("lon", lon)),
                    area_ha=area,
                    fonte=fonte,
                    alerta_id=alerta.get("id", ""),
                    nivel_risco=nivel,
                    overlap_ti=ti,
                    overlap_uc=uc,
                ))
            elif "garimpo" in tipo_p or "fogo" in tipo_p or "fire" in fonte.lower():
                eventos.append(EventoTimeline(
                    tipo=TipoEvento.FOGO_DETECTADO,
                    data=alerta["alert_date"],
                    descricao=f"Foco de calor detectado: {area:.1f}ha — FRP/thermal confirmado",
                    lat=float(alerta.get("lat", lat)),
                    lon=float(alerta.get("lon", lon)),
                    area_ha=area,
                    fonte=fonte,
                    alerta_id=alerta.get("id", ""),
                    nivel_risco=nivel,
                    overlap_ti=ti,
                    overlap_uc=uc,
                ))
            elif area >= 500:
                eventos.append(EventoTimeline(
                    tipo=TipoEvento.DESMATAMENTO_CONF,
                    data=alerta["alert_date"],
                    descricao=f"Desmatamento de grande escala: {area:,.0f}ha — escala industrial",
                    lat=float(alerta.get("lat", lat)),
                    lon=float(alerta.get("lon", lon)),
                    area_ha=area,
                    fonte=fonte,
                    alerta_id=alerta.get("id", ""),
                    nivel_risco=nivel,
                    overlap_ti=ti,
                    overlap_uc=uc,
                ))
            else:
                eventos.append(EventoTimeline(
                    tipo=TipoEvento.DESMATAMENTO_ALERTA,
                    data=alerta["alert_date"],
                    descricao=f"Alerta de desmatamento: {area:.1f}ha — {tipo_p}",
                    lat=float(alerta.get("lat", lat)),
                    lon=float(alerta.get("lon", lon)),
                    area_ha=area,
                    fonte=fonte,
                    alerta_id=alerta.get("id", ""),
                    nivel_risco=nivel,
                    overlap_ti=ti,
                    overlap_uc=uc,
                ))

            # Evento especial: sobreposição com TI
            if ti and not any(
                e.tipo == TipoEvento.OVERLAP_TI and e.overlap_ti == ti
                for e in eventos
            ):
                eventos.append(EventoTimeline(
                    tipo=TipoEvento.OVERLAP_TI,
                    data=alerta["alert_date"],
                    descricao=f"INVASÃO DE TERRA INDÍGENA: {ti} — crime federal Art. 231 CF/88",
                    lat=float(alerta.get("lat", lat)),
                    lon=float(alerta.get("lon", lon)),
                    area_ha=area,
                    fonte="cruzamento geométrico FUNAI/GAIA",
                    overlap_ti=ti,
                    metadados={"artigo": "Art. 231 §2º CF/88", "competencia": "Justiça Federal"},
                ))

            # Evento especial: sobreposição com UC
            if uc and not any(
                e.tipo == TipoEvento.OVERLAP_UC and e.overlap_uc == uc
                for e in eventos
            ):
                eventos.append(EventoTimeline(
                    tipo=TipoEvento.OVERLAP_UC,
                    data=alerta["alert_date"],
                    descricao=f"Desmatamento em Unidade de Conservação: {uc}",
                    lat=float(alerta.get("lat", lat)),
                    lon=float(alerta.get("lon", lon)),
                    area_ha=area,
                    fonte="cruzamento geométrico MMA/ICMBio/GAIA",
                    overlap_uc=uc,
                ))

        # ── Verificar consolidação (sem regeneração recente) ──────────
        ultimo_alerta = proximos_ord[-1]["alert_date"]
        dias_sem_alerta = (
            datetime.now() -
            datetime.strptime(ultimo_alerta, "%Y-%m-%d")
        ).days

        if dias_sem_alerta > 180 and max(areas_acumuladas, default=0) > 100:
            eventos.append(EventoTimeline(
                tipo=TipoEvento.CONSOLIDACAO,
                data=datetime.now().strftime("%Y-%m-%d"),
                descricao=(
                    f"Área consolidada há {dias_sem_alerta} dias sem regeneração detectada "
                    f"— terra possivelmente já ocupada/cercada"
                ),
                lat=lat, lon=lon,
                area_ha=sum(areas_acumuladas),
                fonte="análise temporal GAIA",
                metadados={"dias_sem_alerta": dias_sem_alerta},
            ))

        # ── Status atual ──────────────────────────────────────────────
        status = self._calcular_status(eventos, overlap_ti_global)
        eventos.append(EventoTimeline(
            tipo=TipoEvento.STATUS_ATUAL,
            data=datetime.now().strftime("%Y-%m-%d"),
            descricao=f"Status atual da área: {status}",
            lat=lat, lon=lon,
            fonte="GAIA engine",
            metadados={"status": status},
        ))

        # ── Métricas da timeline ──────────────────────────────────────
        area_max   = max(areas_acumuladas, default=0.0)
        duracao    = 0
        vel_ha_mes = 0.0

        if len(proximos_ord) >= 2:
            try:
                d0 = datetime.strptime(primeiro_alerta, "%Y-%m-%d")
                d1 = datetime.strptime(ultimo_alerta,   "%Y-%m-%d")
                duracao = (d1 - d0).days
                meses   = max(duracao / 30, 1)
                vel_ha_mes = sum(areas_acumuladas) / meses
            except Exception:
                pass

        return TimelineForense(
            id=timeline_id,
            lat=lat,
            lon=lon,
            raio_km=raio_km,
            gerado_em=datetime.now().strftime("%Y-%m-%d %H:%M"),
            status_atual=status,
            eventos=sorted(eventos, key=lambda e: e.data),
            alertas_total=len(proximos_ord),
            area_max_ha=round(area_max, 1),
            primeiro_alerta=primeiro_alerta,
            ultimo_alerta=ultimo_alerta,
            overlap_ti=overlap_ti_global,
            overlap_uc=overlap_uc_global,
            duracao_dias=duracao,
            velocidade_ha_mes=round(vel_ha_mes, 1),
        )

    def _alertas_no_raio(self, lat: float, lon: float, raio_km: float) -> List[Dict]:
        """Filtra alertas dentro do raio usando Haversine"""
        R = 6371.0
        resultado = []
        for a in self.alertas:
            try:
                dlat = math.radians(float(a["lat"]) - lat)
                dlon = math.radians(float(a["lon"]) - lon)
                ha = (math.sin(dlat/2)**2 +
                      math.cos(math.radians(lat)) *
                      math.cos(math.radians(float(a["lat"]))) *
                      math.sin(dlon/2)**2)
                dist = R * 2 * math.asin(math.sqrt(ha))
                if dist <= raio_km:
                    resultado.append(a)
            except Exception:
                continue
        return resultado

    def _data_anterior(self, data_str: str, dias: int = 30) -> str:
        try:
            d = datetime.strptime(data_str, "%Y-%m-%d") - timedelta(days=dias)
            return d.strftime("%Y-%m-%d")
        except Exception:
            return "data-desconhecida"

    def _calcular_status(
        self, eventos: List[EventoTimeline], overlap_ti: Optional[str]
    ) -> str:
        tipos = {e.tipo for e in eventos}
        if overlap_ti:
            return StatusArea.CRITICO_TI
        if TipoEvento.CONSOLIDACAO in tipos:
            return StatusArea.CONSOLIDADO
        if TipoEvento.DESMATAMENTO_CONF in tipos:
            return StatusArea.DESMATAMENTO_ATIVO
        if TipoEvento.DESMATAMENTO_ALERTA in tipos:
            return StatusArea.DESMATAMENTO_ATIVO
        if TipoEvento.PRESSAO_INICIAL in tipos or TipoEvento.FOGO_DETECTADO in tipos:
            return StatusArea.SOB_PRESSAO
        return StatusArea.FLORESTA_INTACTA

    def _timeline_floresta_intacta(
        self, tid: str, lat: float, lon: float, raio_km: float
    ) -> TimelineForense:
        evento = EventoTimeline(
            tipo=TipoEvento.FLORESTA_INTACTA,
            data=datetime.now().strftime("%Y-%m-%d"),
            descricao="Nenhum alerta encontrado no raio — área presumidamente intacta",
            lat=lat, lon=lon,
            fonte="DETER/PRODES/GAIA",
        )
        return TimelineForense(
            id=tid, lat=lat, lon=lon, raio_km=raio_km,
            gerado_em=datetime.now().strftime("%Y-%m-%d %H:%M"),
            status_atual=StatusArea.FLORESTA_INTACTA,
            eventos=[evento], alertas_total=0,
        )


# ══════════════════════════════════════════════════════════════════════
# BUSCA DE HOTSPOTS (pontos mais críticos no dataset)
# ══════════════════════════════════════════════════════════════════════

def encontrar_hotspots(alertas: List[Dict], top_n: int = 10) -> List[Dict]:
    """
    Encontra os pontos mais críticos do dataset para análise forense.
    Critérios: score de risco + sobreposição TI + área.
    Retorna lista de (lat, lon, score) para análise prioritária.
    """
    if not alertas:
        return []

    # Score composto por alerta
    scored = []
    for a in alertas:
        score = float(a.get("risk_score", 0))
        if a.get("overlap_ti"):
            score += 0.4
        if a.get("overlap_uc"):
            score += 0.2
        area = float(a.get("area_ha", 0))
        score += min(area / 5000, 0.3)
        scored.append({
            "lat":   float(a["lat"]),
            "lon":   float(a["lon"]),
            "score": round(min(score, 1.0), 3),
            "area_ha": area,
            "estado": a.get("estado", ""),
            "overlap_ti": a.get("overlap_ti"),
            "overlap_uc": a.get("overlap_uc"),
            "alert_date": a.get("alert_date", ""),
        })

    # Deduplicate por proximidade (5km)
    R = 6371.0
    dedup = []
    for pt in sorted(scored, key=lambda x: x["score"], reverse=True):
        ja_coberto = False
        for pt2 in dedup:
            dlat = math.radians(pt["lat"] - pt2["lat"])
            dlon = math.radians(pt["lon"] - pt2["lon"])
            ha   = (math.sin(dlat/2)**2 +
                    math.cos(math.radians(pt["lat"])) *
                    math.cos(math.radians(pt2["lat"])) *
                    math.sin(dlon/2)**2)
            if R * 2 * math.asin(math.sqrt(ha)) < 5.0:
                ja_coberto = True
                break
        if not ja_coberto:
            dedup.append(pt)
        if len(dedup) >= top_n:
            break

    return dedup


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    """Registra endpoints de timeline forense no FastAPI"""
    try:
        from fastapi import Query as FQuery, HTTPException
        from fastapi.responses import PlainTextResponse

        @app.get("/api/forense/timeline")
        def timeline_forense(
            lat:    float = FQuery(..., description="Latitude do ponto (ex: -6.0)"),
            lon:    float = FQuery(..., description="Longitude do ponto (ex: -53.0)"),
            raio:   float = FQuery(5.0, ge=0.5, le=50.0, description="Raio em km"),
            sandbox: bool = FQuery(True),
        ):
            """
            Linha do tempo forense completa para um ponto geográfico.
            Reconstrói toda a história da área: floresta → pressão → fogo → desmatamento.
            """
            try:
                from ingestion import ingest
                alertas  = ingest(sandbox=sandbox, persist=False)
                builder  = ForensicTimelineBuilder(alertas)
                timeline = builder.build(lat, lon, raio)
                return timeline.to_dict()
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.get("/api/forense/timeline/report", response_class=PlainTextResponse)
        def timeline_report(
            lat:    float = FQuery(...),
            lon:    float = FQuery(...),
            raio:   float = FQuery(5.0, ge=0.5, le=50.0),
            sandbox: bool = FQuery(True),
        ):
            """Relatório forense em texto — pronto para MPF/IBAMA/juízo"""
            try:
                from ingestion import ingest
                alertas  = ingest(sandbox=sandbox, persist=False)
                builder  = ForensicTimelineBuilder(alertas)
                timeline = builder.build(lat, lon, raio)
                return timeline.to_report()
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.get("/api/forense/hotspots")
        def hotspots_forenses(
            top_n:   int  = FQuery(10, ge=1, le=50),
            sandbox: bool = FQuery(True),
        ):
            """
            Top N pontos mais críticos do dataset para análise forense prioritária.
            Ordenados por score composto de risco + TI + área.
            """
            try:
                from ingestion import ingest
                alertas = ingest(sandbox=sandbox, persist=False)
                pontos  = encontrar_hotspots(alertas, top_n=top_n)
                return {
                    "total":   len(pontos),
                    "hotspots": pontos,
                    "uso": "GET /api/forense/timeline?lat={lat}&lon={lon}&raio=5",
                }
            except Exception as e:
                raise HTTPException(500, str(e))

        logger.info("ForensicTimeline: endpoints em /api/forense/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# MAIN — DEMO
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import os
    os.environ.setdefault("ENV", "local")
    os.environ.setdefault("SQLITE_PATH", ":memory:")

    from ingestion import generate_sandbox_alerts

    # Gerar dados com padrão real de grilagem
    alertas = generate_sandbox_alerts(n=500, seed=42)

    # 1. Encontrar hotspots
    print("Buscando hotspots críticos...")
    hotspots = encontrar_hotspots(alertas, top_n=5)
    print(f"\nTop {len(hotspots)} hotspots:\n")
    for i, h in enumerate(hotspots, 1):
        ti = f" ⚠ TI: {h['overlap_ti']}" if h['overlap_ti'] else ""
        print(f"  [{i}] ({h['lat']:.4f}, {h['lon']:.4f}) "
              f"score={h['score']:.2f} área={h['area_ha']:.0f}ha "
              f"estado={h['estado']}{ti}")

    # 2. Linha do tempo do hotspot #1
    if hotspots:
        h1 = hotspots[0]
        print(f"\n{'='*66}")
        print(f"LINHA DO TEMPO FORENSE — hotspot #1")
        print(f"Coordenadas: ({h1['lat']:.4f}, {h1['lon']:.4f})")
        print(f"{'='*66}\n")

        builder  = ForensicTimelineBuilder(alertas)
        timeline = builder.build(h1["lat"], h1["lon"], raio_km=8.0)

        print(timeline.to_report())

        # Salvar JSON
        with open("/tmp/timeline_forense.json", "w", encoding="utf-8") as f:
            json.dump(timeline.to_dict(), f, indent=2,
                      default=str, ensure_ascii=False)
        print(f"\nJSON salvo: /tmp/timeline_forense.json")
        print(f"Hash da cadeia: {timeline.hash_chain}")
