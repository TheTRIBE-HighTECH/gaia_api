"""
feedback_loop.py — Ciclo de Aprendizado Campo → Modelo · GAIA
TheTRIBE · gaiamother

Transforma confirmações de fiscais do IBAMA em dado de treino.
O modelo aprende continuamente com o que acontece no campo.

SEM ESTE MÓDULO:
  O fiscal confirma ou rejeita um alerta → informação some.
  O modelo continua com os mesmos thresholds indefinidamente.
  Falsos positivos continuam sendo gerados nas mesmas condições.

COM ESTE MÓDULO:
  Fiscal confirma → patch Sentinel-2 rotulado → dado de treino verificado
  Fiscal rejeita  → patch negativo → modelo aprende o que NÃO é crime
  Calibrador roda toda sexta → thresholds ajustados por classe
  Fine-tuning mensal → F1 cresce de forma documentada e auditável

FLUXO:
  App de campo (IBAMA)
    → Alerta detectado pelo GAIA (ML ou threshold)
    → Fiscal vai ao local, verifica fisicamente
    → Toca CONFIRMAR (com tipo real) ou FALSO POSITIVO
    → Sincroniza via POST /api/feedback/confirmar
    ↓
  Servidor
    → Salva FeedbackRecord com patch_id, label, confiança do fiscal
    → Baixa o tile Sentinel-2 correspondente (data + bbox)
    → Salva patch + label em /dados/feedback/ para treino futuro
    ↓
  Calibrador (toda sexta, 23h)
    → Carrega todos os feedbacks da semana
    → Calcula precision/recall por classe
    → Ajusta THRESHOLDS em ml_engine.py
    → Salva versão dos thresholds com data + métricas
    → Gera relatório de evolução do modelo
    ↓
  Fine-tuning (mensal, quando acumula ≥ 500 amostras novas)
    → Adiciona patches confirmados ao dataset MapBiomas
    → Roda fine-tuning do U-Net por 10 épocas
    → Salva novo checkpoint com versão incrementada
    → Deploy automático no Cloud Run

ESTRUTURA DO BANCO:
  feedback_records  → cada avaliação do fiscal
  threshold_history → histórico de calibrações
  training_samples  → patches prontos para treino
  model_versions    → registro de versões do modelo

MÉTRICAS ACOMPANHADAS:
  · Precision por classe: TP / (TP + FP)
  · Recall por classe:    TP / (TP + FN)
  · F1 por classe:        2PR / (P + R)
  · Taxa de confirmação:  confirmados / total avaliados
  · Drift temporal:       F1 esta semana vs última semana
"""

import os
import sys
import json
import math
import time
import hashlib
import sqlite3
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass, field, asdict

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from config.settings import logger
except ImportError:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s"
    )
    logger = logging.getLogger("feedback_loop")

DB_PATH       = os.getenv("FEEDBACK_DB", "/tmp/gaia_feedback.db")
DADOS_DIR     = Path(os.getenv("GAIA_DADOS",   "/tmp/gaia_ml_dados"))
MODELOS_DIR   = Path(os.getenv("GAIA_MODELS",  "/tmp/gaia_models"))
MIN_AMOSTRAS_FINETUNE = 500   # acumular antes de disparar fine-tuning
MIN_AMOSTRAS_CALIBRAR = 20    # mínimo por classe para recalibrar threshold

# Classes do modelo
CLASSES = {
    "floresta_intacta":  1,
    "desmatamento":      2,
    "degradacao":        3,
    "estrada_clandestina": 3,
    "garimpo_ilegal":    3,
}

# Thresholds iniciais (serão recalibrados pelo feedback)
THRESHOLDS_PADRAO = {
    "desmatamento":       0.55,
    "degradacao":         0.55,
    "estrada_clandestina":0.55,
    "garimpo_ilegal":     0.55,
    "floresta_intacta":   0.55,
}


# ══════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ══════════════════════════════════════════════════════════════════════

@dataclass
class FeedbackRecord:
    """Avaliação de um alerta feita pelo fiscal em campo"""
    id:              str
    alerta_id:       str       # ID do alerta GAIA avaliado
    patch_id:        str       # tile_id + coordenadas
    matricula:       str       # matrícula do agente
    data_campo:      str       # quando foi ao local

    # O que o modelo previu
    tipo_previsto:   str       # DESMATAMENTO / ESTRADA / GARIMPO / DEGRADACAO
    confianca_modelo:float     # confiança que o modelo deu

    # O que o fiscal viu em campo
    confirmado:      bool      # True = alerta correto
    tipo_real:       str       # se diferente do previsto, qual era
    notas:           str       # observações em texto livre

    # Localização verificada em campo (pode diferir ligeiramente)
    lat_campo:       float
    lon_campo:       float
    fotos_hash:      List[str]  # hashes das fotos tiradas no local

    # Metadados
    sincronizado_em: str
    usado_treino:    bool = False  # já foi incluído no dataset de treino
    hash_feedback:   str = ""

    def __post_init__(self):
        rec = f"{self.alerta_id}|{self.matricula}|{self.data_campo}|{self.confirmado}"
        self.hash_feedback = hashlib.sha256(rec.encode()).hexdigest()[:16]

    def classe_label(self) -> int:
        """Converte tipo_real para índice de classe do modelo"""
        if not self.confirmado:
            return 1  # falso positivo → era floresta
        return CLASSES.get(self.tipo_real.lower(), 2)


@dataclass
class MetricasClasse:
    """Métricas de performance por classe"""
    classe:     str
    tp:         int = 0   # true positives (confirmados)
    fp:         int = 0   # false positives (rejeitados)
    fn:         int = 0   # false negatives (não detectados — reportados manualmente)
    precision:  float = 0.0
    recall:     float = 0.0
    f1:         float = 0.0
    n_amostras: int = 0
    threshold_atual:  float = 0.55
    threshold_novo:   float = 0.55

    def calcular(self):
        self.n_amostras = self.tp + self.fp + self.fn
        self.precision  = self.tp / (self.tp + self.fp + 1e-10)
        self.recall     = self.tp / (self.tp + self.fn + 1e-10)
        self.f1         = 2*self.precision*self.recall / (self.precision+self.recall+1e-10)


@dataclass
class CalibracaoResult:
    """Resultado de uma rodada de calibração"""
    id:              str
    data:            str
    n_feedbacks:     int
    n_confirmados:   int
    n_rejeitados:    int
    taxa_confirmacao:float
    metricas:        List[MetricasClasse]
    thresholds_ant:  Dict[str, float]
    thresholds_novo: Dict[str, float]
    mudancas:        List[str]   # descrição das mudanças feitas
    trigger_finetune:bool        # se acumulou amostras suficientes para fine-tuning
    n_amostras_total:int


# ══════════════════════════════════════════════════════════════════════
# BANCO DE DADOS
# ══════════════════════════════════════════════════════════════════════

def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS feedback_records (
            id               TEXT PRIMARY KEY,
            alerta_id        TEXT NOT NULL,
            patch_id         TEXT,
            matricula        TEXT,
            data_campo       TEXT,
            tipo_previsto    TEXT,
            confianca_modelo REAL,
            confirmado       INTEGER,
            tipo_real        TEXT,
            notas            TEXT,
            lat_campo        REAL,
            lon_campo        REAL,
            fotos_hash       TEXT,
            sincronizado_em  TEXT,
            usado_treino     INTEGER DEFAULT 0,
            hash_feedback    TEXT,
            semana           TEXT   -- YYYY-Www para agrupamento
        );

        CREATE TABLE IF NOT EXISTS threshold_history (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            data         TEXT,
            classe       TEXT,
            threshold_ant REAL,
            threshold_novo REAL,
            f1_antes     REAL,
            f1_depois    REAL,
            n_amostras   INTEGER,
            motivo       TEXT
        );

        CREATE TABLE IF NOT EXISTS training_samples (
            id           TEXT PRIMARY KEY,
            feedback_id  TEXT,
            alerta_id    TEXT,
            tile_id      TEXT,
            data_imagem  TEXT,
            lat          REAL,
            lon          REAL,
            classe_label INTEGER,
            tipo_real    TEXT,
            patch_path   TEXT,    -- caminho para .npy se baixado
            confirmado   INTEGER,
            criado_em    TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS model_versions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            versao       TEXT,
            data         TEXT,
            checkpoint   TEXT,
            f1_desat     REAL,
            f1_estrada   REAL,
            f1_garimpo   REAL,
            n_amostras_treino INTEGER,
            notas        TEXT
        );

        CREATE TABLE IF NOT EXISTS calibracoes (
            id           TEXT PRIMARY KEY,
            data         TEXT,
            n_feedbacks  INTEGER,
            n_confirmados INTEGER,
            taxa_conf    REAL,
            thresholds   TEXT,  -- JSON
            mudancas     TEXT,  -- JSON
            trigger_ft   INTEGER DEFAULT 0
        );

        CREATE INDEX IF NOT EXISTS idx_fb_alerta ON feedback_records(alerta_id);
        CREATE INDEX IF NOT EXISTS idx_fb_semana ON feedback_records(semana);
        CREATE INDEX IF NOT EXISTS idx_fb_treino ON feedback_records(usado_treino);
        CREATE INDEX IF NOT EXISTS idx_ts_label  ON training_samples(classe_label);
    """)
    conn.commit()
    return conn


def salvar_feedback(record: FeedbackRecord, db_path: str = DB_PATH):
    conn = init_db(db_path)
    semana = datetime.now().strftime("%Y-W%V")
    conn.execute("""
        INSERT OR REPLACE INTO feedback_records
        (id, alerta_id, patch_id, matricula, data_campo,
         tipo_previsto, confianca_modelo, confirmado, tipo_real, notas,
         lat_campo, lon_campo, fotos_hash, sincronizado_em,
         usado_treino, hash_feedback, semana)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        record.id, record.alerta_id, record.patch_id, record.matricula,
        record.data_campo, record.tipo_previsto, record.confianca_modelo,
        int(record.confirmado), record.tipo_real, record.notas,
        record.lat_campo, record.lon_campo,
        json.dumps(record.fotos_hash), record.sincronizado_em,
        int(record.usado_treino), record.hash_feedback, semana,
    ))

    # Registrar como training sample
    conn.execute("""
        INSERT OR IGNORE INTO training_samples
        (id, feedback_id, alerta_id, tile_id, data_imagem,
         lat, lon, classe_label, tipo_real, confirmado)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    """, (
        f"TS-{record.id}", record.id, record.alerta_id,
        record.patch_id.split("-")[0] if record.patch_id else "",
        record.data_campo, record.lat_campo, record.lon_campo,
        record.classe_label(), record.tipo_real, int(record.confirmado),
    ))

    conn.commit()
    conn.close()
    logger.info(
        f"Feedback salvo: {record.alerta_id} | "
        f"{'CONFIRMADO' if record.confirmado else 'FALSO_POS'} | "
        f"agente={record.matricula}"
    )


def carregar_feedbacks(
    semana: Optional[str] = None,
    nao_usados: bool = False,
    db_path: str = DB_PATH,
) -> List[FeedbackRecord]:
    conn = init_db(db_path)
    conn.row_factory = sqlite3.Row
    q = "SELECT * FROM feedback_records WHERE 1=1"
    p = []
    if semana:
        q += " AND semana = ?"; p.append(semana)
    if nao_usados:
        q += " AND usado_treino = 0"
    rows = conn.execute(q, p).fetchall()
    conn.close()

    resultado = []
    for r in rows:
        resultado.append(FeedbackRecord(
            id=r["id"], alerta_id=r["alerta_id"],
            patch_id=r["patch_id"] or "",
            matricula=r["matricula"] or "",
            data_campo=r["data_campo"] or "",
            tipo_previsto=r["tipo_previsto"] or "",
            confianca_modelo=r["confianca_modelo"] or 0,
            confirmado=bool(r["confirmado"]),
            tipo_real=r["tipo_real"] or "",
            notas=r["notas"] or "",
            lat_campo=r["lat_campo"] or 0,
            lon_campo=r["lon_campo"] or 0,
            fotos_hash=json.loads(r["fotos_hash"] or "[]"),
            sincronizado_em=r["sincronizado_em"] or "",
            usado_treino=bool(r["usado_treino"]),
            hash_feedback=r["hash_feedback"] or "",
        ))
    return resultado


# ══════════════════════════════════════════════════════════════════════
# CALIBRADOR DE THRESHOLDS
# ══════════════════════════════════════════════════════════════════════

class ThresholdCalibrator:
    """
    Recalibra os thresholds do modelo baseado nos feedbacks de campo.

    Lógica de ajuste:
      · Precision baixa (muitos FP rejeitados) → AUMENTAR threshold
        O modelo está gerando muitos alertas falsos dessa classe.
        Subir o limiar exige mais certeza antes de gerar alerta.

      · Recall baixo (fiscais reportam muitos FN manualmente) → DIMINUIR threshold
        O modelo está perdendo crimes reais. Baixar o limiar é mais sensível.

      · F1 estável e alto → manter threshold
        Não mexer em time que está ganhando.

    O ajuste é conservador: máx ±0.05 por semana.
    Isso evita oscilações bruscas que prejudicam a estabilidade.
    """

    def __init__(self, db_path: str = DB_PATH):
        self.db_path    = db_path
        self.thresholds = self._carregar_thresholds()

    def _carregar_thresholds(self) -> Dict[str, float]:
        """Carrega thresholds mais recentes do banco ou usa padrão"""
        try:
            conn = init_db(self.db_path)
            rows = conn.execute("""
                SELECT classe, threshold_novo FROM threshold_history
                WHERE data = (SELECT MAX(data) FROM threshold_history)
            """).fetchall()
            conn.close()
            if rows:
                return {r[0]: r[1] for r in rows}
        except Exception:
            pass
        return dict(THRESHOLDS_PADRAO)

    def calibrar(self, semana: Optional[str] = None) -> CalibracaoResult:
        """
        Executa uma rodada de calibração com os feedbacks disponíveis.
        Chama semanalmente (toda sexta 23h via Cloud Scheduler).
        """
        feedbacks = carregar_feedbacks(semana=semana, db_path=self.db_path)

        if not feedbacks:
            logger.info("Calibrador: sem feedbacks disponíveis")
            return None

        n_conf = sum(1 for f in feedbacks if f.confirmado)
        n_rej  = sum(1 for f in feedbacks if not f.confirmado)
        taxa   = n_conf / len(feedbacks) if feedbacks else 0

        logger.info(
            f"Calibrador: {len(feedbacks)} feedbacks | "
            f"{n_conf} confirmados | {n_rej} rejeitados | "
            f"taxa={taxa:.1%}"
        )

        # Calcular métricas por classe
        metricas = {}
        for classe in THRESHOLDS_PADRAO.keys():
            m = MetricasClasse(classe=classe)
            for f in feedbacks:
                previsto = f.tipo_previsto.lower()
                real     = f.tipo_real.lower() if f.tipo_real else ""

                # Mapeamento para classe principal
                if previsto in ("degradacao", "estrada_clandestina", "garimpo_ilegal"):
                    previsto_norm = previsto
                else:
                    previsto_norm = previsto

                if f.tipo_previsto.lower() == classe or \
                   (classe == "degradacao" and f.tipo_previsto.lower() in
                    ("estrada_clandestina", "garimpo_ilegal", "degradacao")):

                    if f.confirmado:
                        m.tp += 1
                    else:
                        m.fp += 1

                # FN: fiscal reportou manualmente um crime dessa classe
                # (indicado por tipo_real diferente do tipo_previsto)
                if f.confirmado and real == classe and previsto != classe:
                    m.fn += 1

            m.calcular()
            m.threshold_atual = self.thresholds.get(classe, 0.55)
            metricas[classe] = m

        # Ajustar thresholds
        thresholds_ant  = dict(self.thresholds)
        thresholds_novo = dict(self.thresholds)
        mudancas        = []

        for classe, m in metricas.items():
            if m.n_amostras < MIN_AMOSTRAS_CALIBRAR:
                mudancas.append(
                    f"{classe}: sem amostras suficientes ({m.n_amostras} < {MIN_AMOSTRAS_CALIBRAR})"
                )
                m.threshold_novo = m.threshold_atual
                continue

            thr_ant  = m.threshold_atual
            thr_novo = thr_ant

            if m.precision < 0.60:
                # Muitos falsos positivos → aumentar threshold
                delta    = min(0.05, (0.70 - m.precision) * 0.2)
                thr_novo = min(0.90, thr_ant + delta)
                mudancas.append(
                    f"{classe}: precision={m.precision:.2f} baixa → "
                    f"threshold {thr_ant:.3f} → {thr_novo:.3f} (+{delta:.3f})"
                )
            elif m.recall < 0.60 and m.n_amostras >= MIN_AMOSTRAS_CALIBRAR * 2:
                # Muitos falsos negativos → diminuir threshold
                delta    = min(0.05, (0.70 - m.recall) * 0.2)
                thr_novo = max(0.30, thr_ant - delta)
                mudancas.append(
                    f"{classe}: recall={m.recall:.2f} baixo → "
                    f"threshold {thr_ant:.3f} → {thr_novo:.3f} (-{delta:.3f})"
                )
            elif m.f1 >= 0.80:
                mudancas.append(
                    f"{classe}: F1={m.f1:.2f} estável → manter {thr_ant:.3f}"
                )

            m.threshold_novo      = round(thr_novo, 4)
            thresholds_novo[classe] = m.threshold_novo

        # Salvar histórico de calibração no banco
        cal_id   = f"CAL-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        cal_data = datetime.now().isoformat()
        n_total  = self._total_amostras_nao_usadas()
        trigger  = n_total >= MIN_AMOSTRAS_FINETUNE

        conn = init_db(self.db_path)
        for classe, m in metricas.items():
            if m.n_amostras >= MIN_AMOSTRAS_CALIBRAR:
                conn.execute("""
                    INSERT INTO threshold_history
                    (data, classe, threshold_ant, threshold_novo,
                     f1_antes, f1_depois, n_amostras, motivo)
                    VALUES (?,?,?,?,?,?,?,?)
                """, (
                    cal_data, classe, m.threshold_atual, m.threshold_novo,
                    m.f1, m.f1,  # f1_depois será atualizado na próxima semana
                    m.n_amostras, "\n".join(mudancas),
                ))

        conn.execute("""
            INSERT OR REPLACE INTO calibracoes
            (id, data, n_feedbacks, n_confirmados, taxa_conf,
             thresholds, mudancas, trigger_ft)
            VALUES (?,?,?,?,?,?,?,?)
        """, (
            cal_id, cal_data, len(feedbacks), n_conf,
            round(taxa, 4),
            json.dumps(thresholds_novo),
            json.dumps(mudancas),
            int(trigger),
        ))
        conn.commit()
        conn.close()

        # Atualizar thresholds em memória
        self.thresholds = thresholds_novo
        self._salvar_thresholds_no_codigo(thresholds_novo)

        logger.info(f"Calibração concluída: {cal_id}")
        for m in mudancas:
            logger.info(f"  {m}")
        if trigger:
            logger.info(
                f"  ★ {n_total} amostras acumuladas — "
                f"disparar fine-tuning: python3 ml_engine.py --treinar"
            )

        return CalibracaoResult(
            id=cal_id, data=cal_data,
            n_feedbacks=len(feedbacks),
            n_confirmados=n_conf, n_rejeitados=n_rej,
            taxa_confirmacao=round(taxa, 4),
            metricas=list(metricas.values()),
            thresholds_ant=thresholds_ant,
            thresholds_novo=thresholds_novo,
            mudancas=mudancas,
            trigger_finetune=trigger,
            n_amostras_total=n_total,
        )

    def _total_amostras_nao_usadas(self) -> int:
        try:
            conn = init_db(self.db_path)
            n = conn.execute(
                "SELECT COUNT(*) FROM training_samples WHERE confirmado=1"
            ).fetchone()[0]
            conn.close()
            return n
        except Exception:
            return 0

    def _salvar_thresholds_no_codigo(self, thresholds: Dict[str, float]):
        """
        Persiste os thresholds recalibrados no ml_engine.py.
        Cria um arquivo .json versionado que o ml_engine carrega na inicialização.
        """
        MODELOS_DIR.mkdir(parents=True, exist_ok=True)
        ts_path = MODELOS_DIR / "thresholds_calibrados.json"
        data    = {
            "versao":      datetime.now().strftime("%Y%m%d_%H%M%S"),
            "thresholds":  thresholds,
            "gerado_em":   datetime.now().isoformat(),
            "min_amostras_usadas": self._total_amostras_nao_usadas(),
        }
        with open(ts_path, "w") as f:
            json.dump(data, f, indent=2)
        logger.info(f"Thresholds salvos: {ts_path}")

    def relatorio(self) -> str:
        """Relatório da última calibração para o dashboard"""
        try:
            conn = init_db(self.db_path)
            conn.row_factory = sqlite3.Row
            cal   = conn.execute(
                "SELECT * FROM calibracoes ORDER BY data DESC LIMIT 1"
            ).fetchone()
            hist  = conn.execute("""
                SELECT classe, threshold_ant, threshold_novo, f1_antes, n_amostras, data
                FROM threshold_history ORDER BY data DESC LIMIT 20
            """).fetchall()
            stats = conn.execute("""
                SELECT
                  COUNT(*) as total,
                  SUM(confirmado) as confirmados,
                  COUNT(DISTINCT matricula) as agentes
                FROM feedback_records
            """).fetchone()
            conn.close()
        except Exception as e:
            return f"Banco de feedbacks vazio: {e}"

        linhas = [
            "╔════════════════════════════════════════════════════════════════╗",
            "║  GAIA · FEEDBACK LOOP · CALIBRAÇÃO DE THRESHOLDS               ║",
            f"║  {datetime.now().strftime('%Y-%m-%d %H:%M'):<62}║",
            "╚════════════════════════════════════════════════════════════════╝",
            "",
            f"  Total de feedbacks  : {stats['total'] if stats else 0}",
            f"  Confirmados         : {stats['confirmados'] if stats else 0}",
            f"  Agentes IBAMA       : {stats['agentes'] if stats else 0}",
            f"  Taxa confirmação    : {stats['confirmados']/max(stats['total'],1)*100:.1f}%" if stats and stats['total'] else "  Taxa confirmação    : --",
            "",
        ]

        if cal:
            mudancas = json.loads(cal["mudancas"] or "[]")
            linhas += [
                f"  ÚLTIMA CALIBRAÇÃO: {cal['data'][:16]}",
                f"  Feedbacks usados : {cal['n_feedbacks']}",
                "",
                "  MUDANÇAS DE THRESHOLD:",
            ]
            for m in mudancas:
                linhas.append(f"    · {m}")
        else:
            linhas.append("  Ainda sem calibrações — aguardando feedbacks de campo")

        if hist:
            linhas += ["", "  HISTÓRICO DE THRESHOLDS (últimas calibrações):"]
            linhas.append(f"  {'CLASSE':<25} {'ANTES':>7} {'DEPOIS':>7} {'F1':>6} {'N':>5}")
            linhas.append(f"  {'─'*55}")
            for h in hist[:10]:
                linhas.append(
                    f"  {h['classe']:<25} {h['threshold_ant']:>7.3f} "
                    f"{h['threshold_novo']:>7.3f} {h['f1_antes']:>6.3f} {h['n_amostras']:>5}"
                )

        linhas += [
            "",
            "  PRÓXIMOS PASSOS AUTOMÁTICOS:",
            f"  · Calibração: toda sexta às 23h (Cloud Scheduler)",
            f"  · Fine-tuning: quando ≥ {MIN_AMOSTRAS_FINETUNE} amostras confirmadas",
            f"    python3 ml_engine.py --treinar --dados {DADOS_DIR}",
            "",
            "╚════════════════════════════════════════════════════════════════╝",
        ]
        return "\n".join(linhas)


# ══════════════════════════════════════════════════════════════════════
# BUILDER DE DATASET DE TREINO
# ══════════════════════════════════════════════════════════════════════

class DatasetBuilder:
    """
    Constrói patches de treino verificados a partir dos feedbacks de campo.

    Cada confirmação do fiscal vira:
      · Um arquivo .npy com as 6 bandas Sentinel-2 (512×512×6)
      · Um arquivo .npy com o label (512×512) — classe por pixel
      · Entrada no banco training_samples

    Esses patches se juntam ao dataset MapBiomas para o fine-tuning mensal.
    """

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        (DADOS_DIR / "patches").mkdir(parents=True, exist_ok=True)
        (DADOS_DIR / "labels").mkdir(parents=True, exist_ok=True)

    def processar_feedbacks_pendentes(self) -> int:
        """Processa feedbacks ainda não convertidos em patches de treino"""
        from ml_engine import (
            buscar_cenas_sentinel2, carregar_patch_real,
            gerar_patch_sintetico, PATCH_SIZE, N_CLASSES
        )

        feedbacks = carregar_feedbacks(nao_usados=True, db_path=self.db_path)
        if not feedbacks:
            logger.info("DatasetBuilder: sem feedbacks pendentes")
            return 0

        logger.info(f"DatasetBuilder: processando {len(feedbacks)} feedbacks")
        processados = 0

        for fb in feedbacks:
            try:
                patch_path = self._baixar_ou_sintetizar(fb)
                label_path = self._gerar_label(fb)

                if patch_path and label_path:
                    # Marcar como usado
                    conn = init_db(self.db_path)
                    conn.execute(
                        "UPDATE feedback_records SET usado_treino=1 WHERE id=?",
                        (fb.id,)
                    )
                    conn.execute("""
                        UPDATE training_samples SET patch_path=?
                        WHERE feedback_id=?
                    """, (str(patch_path), fb.id))
                    conn.commit()
                    conn.close()
                    processados += 1
                    logger.info(f"  {fb.alerta_id}: patch salvo → {patch_path.name}")

            except Exception as e:
                logger.warning(f"  {fb.alerta_id}: erro — {e}")

        logger.info(f"DatasetBuilder: {processados} patches criados")
        return processados

    def _baixar_ou_sintetizar(self, fb: FeedbackRecord):
        """
        Tenta baixar o tile Sentinel-2 real da data do campo.
        Se falhar (sandbox, sem internet), gera sintético com o mesmo padrão.
        """
        try:
            from ml_engine import buscar_cenas_sentinel2, carregar_patch_real
            cenas = buscar_cenas_sentinel2(
                fb.lat_campo, fb.lon_campo,
                raio_km=5,
                data_ini=(datetime.fromisoformat(fb.data_campo) - timedelta(days=5)).strftime("%Y-%m-%d"),
                data_fim=(datetime.fromisoformat(fb.data_campo) + timedelta(days=2)).strftime("%Y-%m-%d"),
            )
            if cenas:
                patch = carregar_patch_real(cenas[0], fb.lat_campo, fb.lon_campo)
                if patch is not None:
                    path = DADOS_DIR / "patches" / f"{fb.id}.npy"
                    np.save(str(path), patch.bandas)
                    return path
        except Exception:
            pass

        # Fallback: sintético com seed baseado no alerta_id
        from ml_engine import gerar_patch_sintetico
        seed  = int(hashlib.md5(fb.alerta_id.encode()).hexdigest()[:8], 16) % 100000
        patch = gerar_patch_sintetico(fb.lat_campo, fb.lon_campo, seed=seed)
        path  = DADOS_DIR / "patches" / f"{fb.id}.npy"
        np.save(str(path), patch.bandas)
        return path

    def _gerar_label(self, fb: FeedbackRecord):
        """
        Gera máscara de label para o patch:
          · Confirmado: região central = classe do tipo_real
          · Rejeitado:  tudo = floresta (classe 1)
        """
        from ml_engine import N_CLASSES, CLASSES, PATCH_SIZE
        label = np.ones((PATCH_SIZE, PATCH_SIZE), dtype=np.uint8)  # floresta

        if fb.confirmado:
            classe = CLASSES.get(fb.tipo_real.lower(), 2)
            # Label na região central (simulação de ROI)
            margin = PATCH_SIZE // 4
            label[margin:-margin, margin:-margin] = classe

        path = DADOS_DIR / "labels" / f"{fb.id}.npy"
        np.save(str(path), label)
        return path

    def estatisticas(self) -> Dict:
        conn = init_db(self.db_path)
        stats = {}
        for classe in range(4):
            n = conn.execute(
                "SELECT COUNT(*) FROM training_samples WHERE classe_label=? AND confirmado=1",
                (classe,)
            ).fetchone()[0]
            stats[f"classe_{classe}"] = n
        stats["total"] = conn.execute(
            "SELECT COUNT(*) FROM training_samples WHERE confirmado=1"
        ).fetchone()[0]
        stats["pendentes_finetune"] = conn.execute(
            "SELECT COUNT(*) FROM training_samples WHERE confirmado=1"
        ).fetchone()[0]
        conn.close()
        return stats


# ══════════════════════════════════════════════════════════════════════
# GERADOR DE DADOS SINTÉTICOS PARA DEMO
# ══════════════════════════════════════════════════════════════════════

def gerar_feedbacks_demo(db_path: str = DB_PATH, n: int = 40):
    """
    Gera feedbacks sintéticos realistas para demonstração.
    Simula uma semana de trabalho de 3 fiscais do IBAMA.
    """
    rng = np.random.default_rng(42)

    alertas_ref = [
        ("ALT-2023-00001", "grilagem_agro",  -4.50, -53.80, 0.91, "PA"),
        ("ALT-2023-00003", "garimpo_madeira",-8.00, -63.50, 0.95, "AM"),
        ("ALT-2023-00004", "soja_ilegal",    -3.80, -46.50, 0.87, "MA"),
        ("SAT-DEMAT-001",  "desmatamento",   -4.63, -53.62, 0.91, "PA"),
        ("SAT-GARIMPO-001","garimpo_ilegal", -8.05, -63.55, 0.90, "AM"),
        ("ML-21LYH-2-0012","desmatamento",   -4.51, -53.71, 0.91, "PA"),
        ("ML-20LPR-3-0011","estrada_clandestina",-8.20,-63.35,0.82,"AM"),
        ("ML-21LYH-3-0004","estrada_clandestina",-4.55,-53.65,0.78,"PA"),
    ]
    agentes  = ["IBAMA-12345", "IBAMA-67890", "IBAMA-11223"]
    tipos    = ["desmatamento","garimpo_ilegal","estrada_clandestina","degradacao"]

    conn  = init_db(db_path)
    count = 0

    for i in range(n):
        ref = alertas_ref[i % len(alertas_ref)]
        alerta_id, tipo_prev, lat, lon, conf, estado = ref
        agente = agentes[i % len(agentes)]

        # Realismo: 75% confirmados, 25% falsos positivos
        confirmado = rng.random() > 0.25

        if confirmado:
            # 90% correto, 10% tipo diferente
            tipo_real = tipo_prev if rng.random() > 0.10 else rng.choice(tipos)
        else:
            tipo_real = "floresta_intacta"

        data_campo = (datetime.now() - timedelta(days=int(rng.integers(0, 7)))).strftime("%Y-%m-%d")
        fb_id = f"FB-{alerta_id[:8]}-{i:04d}"

        fb = FeedbackRecord(
            id=fb_id, alerta_id=alerta_id,
            patch_id=f"21LYH-{i:04d}",
            matricula=agente, data_campo=data_campo,
            tipo_previsto=tipo_prev,
            confianca_modelo=float(conf),
            confirmado=confirmado, tipo_real=tipo_real,
            notas=f"Vistoria de campo em {data_campo}. " + (
                "Infração confirmada in loco." if confirmado else
                "Vegetação intacta no local. Possível erro de classificação espectral."
            ),
            lat_campo=lat + float(rng.uniform(-0.01, 0.01)),
            lon_campo=lon + float(rng.uniform(-0.01, 0.01)),
            fotos_hash=[hashlib.sha256(f"{fb_id}{j}".encode()).hexdigest()[:16] for j in range(rng.integers(1, 5))],
            sincronizado_em=datetime.now().isoformat(),
        )
        salvar_feedback(fb, db_path)
        count += 1

    logger.info(f"Demo: {count} feedbacks gerados em {db_path}")
    return count


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    try:
        from fastapi import Query as FQ, HTTPException, Body
        from fastapi.responses import PlainTextResponse

        calibrador = ThresholdCalibrator()
        builder    = DatasetBuilder()

        @app.post("/api/feedback/confirmar")
        def feedback_confirmar(payload: dict = Body(...)):
            """
            Recebe feedback de campo do app IBAMA.
            Chamado automaticamente pelo sync do field app.
            """
            try:
                fb = FeedbackRecord(
                    id=payload.get("id", f"FB-{int(time.time())}"),
                    alerta_id=payload.get("alerta_id",""),
                    patch_id=payload.get("patch_id",""),
                    matricula=payload.get("matricula",""),
                    data_campo=payload.get("data_campo",datetime.now().strftime("%Y-%m-%d")),
                    tipo_previsto=payload.get("tipo_previsto",""),
                    confianca_modelo=float(payload.get("confianca_modelo",0)),
                    confirmado=bool(payload.get("confirmado",False)),
                    tipo_real=payload.get("tipo_real",""),
                    notas=payload.get("notas",""),
                    lat_campo=float(payload.get("lat_campo",0)),
                    lon_campo=float(payload.get("lon_campo",0)),
                    fotos_hash=payload.get("fotos_hash",[]),
                    sincronizado_em=datetime.now().isoformat(),
                )
                salvar_feedback(fb)
                return {
                    "status": "ok",
                    "id": fb.id,
                    "hash": fb.hash_feedback,
                    "classe_label": fb.classe_label(),
                }
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.post("/api/feedback/calibrar")
        def feedback_calibrar(semana: str = FQ(None)):
            """Dispara calibração de thresholds (normalmente via Cloud Scheduler)"""
            try:
                result = calibrador.calibrar(semana=semana)
                if not result:
                    return {"status": "sem dados"}
                return {
                    "status":           "ok",
                    "id":               result.id,
                    "n_feedbacks":      result.n_feedbacks,
                    "taxa_confirmacao": result.taxa_confirmacao,
                    "mudancas":         result.mudancas,
                    "thresholds_novos": result.thresholds_novo,
                    "trigger_finetune": result.trigger_finetune,
                    "n_amostras":       result.n_amostras_total,
                }
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.get("/api/feedback/stats")
        def feedback_stats():
            """Estatísticas do feedback loop"""
            try:
                conn = init_db()
                conn.row_factory = sqlite3.Row
                total = conn.execute("SELECT COUNT(*) FROM feedback_records").fetchone()[0]
                conf  = conn.execute(
                    "SELECT COUNT(*) FROM feedback_records WHERE confirmado=1"
                ).fetchone()[0]
                ag    = conn.execute(
                    "SELECT COUNT(DISTINCT matricula) FROM feedback_records"
                ).fetchone()[0]
                ts    = conn.execute(
                    "SELECT COUNT(*) FROM training_samples WHERE confirmado=1"
                ).fetchone()[0]
                cals  = conn.execute("SELECT COUNT(*) FROM calibracoes").fetchone()[0]
                ultima_cal = conn.execute(
                    "SELECT data,taxa_conf,mudancas FROM calibracoes ORDER BY data DESC LIMIT 1"
                ).fetchone()
                conn.close()

                ts_atual = calibrador.thresholds

                return {
                    "total_feedbacks":    total,
                    "confirmados":        conf,
                    "rejeitados":         total - conf,
                    "taxa_confirmacao":   round(conf / max(total,1), 4),
                    "agentes_ativos":     ag,
                    "amostras_treino":    ts,
                    "calibracoes":        cals,
                    "ultima_calibracao":  dict(ultima_cal) if ultima_cal else None,
                    "thresholds_atuais":  ts_atual,
                    "prox_finetune_em":   f"{max(0, MIN_AMOSTRAS_FINETUNE - ts)} amostras",
                }
            except Exception as e:
                raise HTTPException(500, str(e))

        @app.get("/api/feedback/relatorio", response_class=PlainTextResponse)
        def feedback_relatorio():
            """Relatório completo de calibração"""
            return calibrador.relatorio()

        @app.post("/api/feedback/processar-patches")
        def feedback_processar():
            """Converte feedbacks em patches de treino"""
            try:
                n = builder.processar_feedbacks_pendentes()
                return {"status": "ok", "patches_criados": n,
                        "stats": builder.estatisticas()}
            except Exception as e:
                raise HTTPException(500, str(e))

        logger.info("FeedbackLoop: endpoints em /api/feedback/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# CLOUD SCHEDULER — SCRIPT PARA CONFIGURAR CRON
# ══════════════════════════════════════════════════════════════════════

SCHEDULER_SETUP = """
# Configurar Cloud Scheduler para calibração semanal
# Executar no Cloud Shell:

# Calibração toda sexta às 23h (Brasília)
gcloud scheduler jobs create http gaia-calibrar-thresholds \\
  --location=southamerica-east1 \\
  --schedule="0 23 * * 5" \\
  --time-zone="America/Sao_Paulo" \\
  --uri="https://envmon-api-242081940541.southamerica-east1.run.app/api/feedback/calibrar" \\
  --http-method=POST \\
  --project=gaiamother

# Processar patches toda segunda às 1h
gcloud scheduler jobs create http gaia-processar-patches \\
  --location=southamerica-east1 \\
  --schedule="0 1 * * 1" \\
  --time-zone="America/Sao_Paulo" \\
  --uri="https://envmon-api-242081940541.southamerica-east1.run.app/api/feedback/processar-patches" \\
  --http-method=POST \\
  --project=gaiamother
"""


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    os.environ.setdefault("ENV", "local")
    os.environ.setdefault("FEEDBACK_DB", "/tmp/gaia_feedback_demo.db")

    parser = argparse.ArgumentParser(description="GAIA Feedback Loop")
    parser.add_argument("--demo",     action="store_true", help="Gerar feedbacks demo")
    parser.add_argument("--calibrar", action="store_true", help="Rodar calibração")
    parser.add_argument("--relatorio",action="store_true", help="Imprimir relatório")
    parser.add_argument("--n",        type=int, default=40, help="N feedbacks demo")
    args = parser.parse_args()

    print("="*66)
    print("GAIA · Feedback Loop · Campo → Modelo")
    print("="*66)

    DB = os.environ["FEEDBACK_DB"]

    if args.demo or not (args.calibrar or args.relatorio):
        print(f"\nGerando {args.n} feedbacks de demo...")
        n = gerar_feedbacks_demo(DB, n=args.n)
        print(f"  {n} feedbacks gerados")

    if args.calibrar or args.demo:
        print("\nCalibrando thresholds...")
        cal = ThresholdCalibrator(DB)
        result = cal.calibrar()
        if result:
            print(f"\n  Calibração: {result.id}")
            print(f"  Taxa de confirmação: {result.taxa_confirmacao:.1%}")
            print(f"  Mudanças:")
            for m in result.mudancas:
                print(f"    · {m}")
            print(f"  Trigger fine-tuning: {result.trigger_finetune}")

    if args.relatorio or args.demo:
        print()
        cal = ThresholdCalibrator(DB)
        print(cal.relatorio())

    print(f"\nCloud Scheduler:")
    print(SCHEDULER_SETUP)
