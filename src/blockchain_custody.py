"""
Registra hashes de relatórios para verificação externa de custódia.

OpenTimestamps armazena uma prova pendente e permite atualizar o arquivo .ots
quando o calendário publica a atestação. A confirmação exige um nó Bitcoin
mainnet de confiança configurado em BITCOIN_RPC_URL.

Polygon registra o digest no contrato GAIACustody e comprova a operação pelo
evento Anchored. O processo requer SDK Web3, RPC Polygon PoS, contrato e conta
de envio configurados. A publicação direta em Bitcoin via OP_RETURN não está
implementada.
"""

import os
import sys
import json
import base64
import hashlib
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Dict, List, Literal, Optional, Tuple
from dataclasses import dataclass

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
    logger = logging.getLogger("blockchain_custody")

# SDK opcionais
try:
    from bitcoin.rpc import Proxy as BitcoinRPC
    from opentimestamps.calendar import RemoteCalendar
    from opentimestamps.core.notary import BitcoinBlockHeaderAttestation, PendingAttestation, VerificationError
    from opentimestamps.core.op import OpSHA256
    from opentimestamps.core.serialize import BytesDeserializationContext, BytesSerializationContext
    from opentimestamps.core.timestamp import DetachedTimestampFile, Timestamp
    HAS_OTS = True
except ImportError:
    HAS_OTS = False
    logger.warning("opentimestamps não instalado: pip install opentimestamps-client")

try:
    from web3 import Web3
    HAS_WEB3 = True
except ImportError:
    HAS_WEB3 = False
    logger.warning("web3 não instalado: pip install web3")

# ── Configuração ──────────────────────────────────────────────────────
DB_PATH          = os.getenv("CUSTODY_DB", "/tmp/gaia_custody.db")
OTS_POOLS        = [
    "https://a.pool.opentimestamps.org",
    "https://b.pool.opentimestamps.org",
    "https://a.pool.eternitywall.com",
    "https://finney.calendar.eternitywall.com",
]
POLYGON_RPC      = os.getenv("POLYGON_RPC", "https://polygon-rpc.com")
POLYGON_CONTRACT = os.getenv("POLYGON_CONTRACT", "")  # deploy uma vez
POLYGON_KEY      = os.getenv("POLYGON_PRIVATE_KEY", "")
BITCOIN_RPC_URL  = os.getenv("BITCOIN_RPC_URL", "")

# ABI mínimo do smart contract GAIA Custody (Solidity)
GAIA_CUSTODY_ABI = [
    {
        "inputs": [
            {"name": "reportId",   "type": "string"},
            {"name": "hash",       "type": "bytes32"},
        ],
        "name": "anchor",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"name": "hash","type": "bytes32"}],
        "name": "verify",
        "outputs": [
            {"name": "exists",    "type": "bool"},
            {"name": "timestamp", "type": "uint256"},
            {"name": "reportId",  "type": "string"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "name": "Anchored",
        "type": "event",
        "anonymous": False,
        "inputs": [
            {"name": "hash", "type": "bytes32", "indexed": True},
            {"name": "reportId", "type": "string", "indexed": False},
            {"name": "timestamp", "type": "uint256", "indexed": False},
            {"name": "submitter", "type": "address", "indexed": False},
        ],
    },
]

# Código Solidity do contrato (para deploy)
GAIA_CONTRACT_SOLIDITY = """
// SPDX-License-Identifier: MIT
pragma solidity ^0.8.0;

/// @title GAIA Custody Chain
/// @notice Armazena hashes SHA-256 de relatórios ambientais na blockchain
/// @dev Deployado pelo TheTRIBE na rede Polygon PoS
contract GAIACustody {

    struct Record {
        bool   exists;
        uint256 timestamp;
        string reportId;
        address submitter;
    }

    mapping(bytes32 => Record) public records;
    bytes32[] public allHashes;

    event Anchored(
        bytes32 indexed hash,
        string  reportId,
        uint256 timestamp,
        address submitter
    );

    function anchor(string calldata reportId, bytes32 hash) external {
        require(!records[hash].exists, "Hash ja registrado");
        records[hash] = Record({
            exists:    true,
            timestamp: block.timestamp,
            reportId:  reportId,
            submitter: msg.sender
        });
        allHashes.push(hash);
        emit Anchored(hash, reportId, block.timestamp, msg.sender);
    }

    function verify(bytes32 hash) external view returns (
        bool exists, uint256 timestamp, string memory reportId
    ) {
        Record memory r = records[hash];
        return (r.exists, r.timestamp, r.reportId);
    }

    function totalAnchored() external view returns (uint256) {
        return allHashes.length;
    }
}
"""


# ══════════════════════════════════════════════════════════════════════
# MODELOS DE DADOS
# ══════════════════════════════════════════════════════════════════════

@dataclass
class CustodyRecord:
    """Registro de custódia de um relatório GAIA"""
    report_id:      str
    report_hash:    str        # SHA-256 do relatório completo
    gerado_em:      str        # ISO timestamp local

    # OpenTimestamps
    ots_submetido:  bool = False
    ots_timestamp:  str  = ""
    ots_proof_b64:  str  = ""  # prova OTS em base64
    ots_bitcoin_tx: str  = ""  # tx Bitcoin que ancora
    ots_bloco:      int  = 0   # bloco Bitcoin
    ots_confirmado: bool = False

    # Polygon
    polygon_tx:     str  = ""
    polygon_bloco:  int  = 0
    polygon_timestamp: str = ""

    # Bitcoin OP_RETURN
    bitcoin_tx:     str  = ""
    bitcoin_bloco:  int  = 0
    bitcoin_timestamp: str = ""

    # Status geral
    status:         str  = "PENDENTE"
    metodo:         str  = ""          # OTS/POLYGON/BITCOIN

    def url_verificacao(self) -> str:
        if self.polygon_tx:
            return f"https://polygonscan.com/tx/{self.polygon_tx}"
        if self.bitcoin_tx:
            return f"https://blockstream.info/tx/{self.bitcoin_tx}"
        return f"https://opentimestamps.org/timestamp/{self.report_hash}"

    def certificado_texto(self) -> str:
        """Texto do certificado de custódia — para juntar ao processo"""
        return f"""
╔══════════════════════════════════════════════════════════════════════╗
║         CERTIFICADO DE CUSTÓDIA EM BLOCKCHAIN · GAIA                 ║
╚══════════════════════════════════════════════════════════════════════╝

RELATÓRIO ID   : {self.report_id}
HASH SHA-256   : {self.report_hash}
GERADO EM      : {self.gerado_em} UTC
STATUS         : {self.status}
MÉTODO         : {self.metodo}

ÂNCORA BLOCKCHAIN:
{"  Bitcoin TX : " + self.bitcoin_tx if self.bitcoin_tx else ""}
{"  Bloco BTC  : " + str(self.bitcoin_bloco) if self.bitcoin_bloco else ""}
{"  Polygon TX : " + self.polygon_tx if self.polygon_tx else ""}
{"  Bloco OTS  : " + str(self.ots_bloco) if self.ots_confirmado else ""}
{"  OTS Prova  : disponível em /api/custody/proof/" + self.report_id if self.ots_proof_b64 else ""}

VERIFICAÇÃO:
  Qualquer pessoa pode verificar este certificado em:
  {self.url_verificacao()}

  Verificação offline (Bitcoin):
  pip install opentimestamps-client
  ots verify arquivo.ots -f arquivo-original

SOBRE O GAIA:
  GAIA (Geospatial Amazon Intelligence Architecture) é um sistema
  de monitoramento ambiental open source desenvolvido pelo TheTRIBE.
  Os relatórios ancorados neste blockchain foram gerados por análise
  de dados públicos (DETER/INPE, FIRMS/NASA, CAR/SICAR, ANA/HidroWeb).

  Entidade responsável: TheTRIBE
  Contato: gaiamother@thetribe.io
╚══════════════════════════════════════════════════════════════════════╝
""".strip()


# ══════════════════════════════════════════════════════════════════════
# BANCO DE DADOS LOCAL
# ══════════════════════════════════════════════════════════════════════

def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS custody_records (
            report_id        TEXT PRIMARY KEY,
            report_hash      TEXT NOT NULL,
            gerado_em        TEXT,
            ots_submetido    INTEGER DEFAULT 0,
            ots_timestamp    TEXT,
            ots_proof_b64    TEXT,
            ots_bitcoin_tx   TEXT,
            ots_bloco        INTEGER DEFAULT 0,
            ots_confirmado   INTEGER DEFAULT 0,
            polygon_tx       TEXT,
            polygon_bloco    INTEGER DEFAULT 0,
            polygon_timestamp TEXT,
            bitcoin_tx       TEXT,
            bitcoin_bloco    INTEGER DEFAULT 0,
            bitcoin_timestamp TEXT,
            status           TEXT DEFAULT 'PENDENTE',
            metodo           TEXT,
            criado_em        TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_custody_hash
        ON custody_records(report_hash);
        CREATE INDEX IF NOT EXISTS idx_custody_status
        ON custody_records(status);
        CREATE TABLE IF NOT EXISTS custody_processing (
            report_id TEXT PRIMARY KEY REFERENCES custody_records(report_id),
            iniciado_em INTEGER NOT NULL DEFAULT 0,
            consultado_em INTEGER NOT NULL DEFAULT 0
        );
    """)
    conn.commit()
    return conn


class CustodyConflict(ValueError):
    """O ID de custódia já está vinculado ao hash de outro conteúdo."""


def _salvar_record(conn: sqlite3.Connection, record: CustodyRecord):
    cursor = conn.execute("""
        INSERT INTO custody_records
        (report_id, report_hash, gerado_em,
         ots_submetido, ots_timestamp, ots_proof_b64,
         ots_bitcoin_tx, ots_bloco, ots_confirmado,
         polygon_tx, polygon_bloco, polygon_timestamp,
         bitcoin_tx, bitcoin_bloco, bitcoin_timestamp,
         status, metodo)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(report_id) DO UPDATE SET
            ots_submetido=excluded.ots_submetido,
            ots_timestamp=excluded.ots_timestamp,
            ots_proof_b64=CASE WHEN custody_records.ots_bloco > 0 THEN custody_records.ots_proof_b64
                               ELSE excluded.ots_proof_b64 END,
            ots_bitcoin_tx=excluded.ots_bitcoin_tx,
            ots_bloco=MAX(COALESCE(custody_records.ots_bloco, 0), excluded.ots_bloco),
            ots_confirmado=CASE WHEN custody_records.ots_bloco > 0 THEN custody_records.ots_confirmado
                                ELSE excluded.ots_confirmado END,
            polygon_tx=excluded.polygon_tx,
            polygon_bloco=MAX(COALESCE(custody_records.polygon_bloco, 0), excluded.polygon_bloco),
            polygon_timestamp=CASE WHEN custody_records.polygon_bloco > 0 THEN custody_records.polygon_timestamp
                                   ELSE excluded.polygon_timestamp END,
            bitcoin_tx=excluded.bitcoin_tx,
            bitcoin_bloco=excluded.bitcoin_bloco,
            bitcoin_timestamp=excluded.bitcoin_timestamp,
            status=CASE WHEN custody_records.ots_bloco > 0 OR custody_records.polygon_bloco > 0
                        THEN 'CONFIRMADO' ELSE excluded.status END,
            metodo=excluded.metodo
        WHERE custody_records.report_hash=excluded.report_hash
    """, (
        record.report_id, record.report_hash, record.gerado_em,
        int(record.ots_submetido), record.ots_timestamp, record.ots_proof_b64,
        record.ots_bitcoin_tx, record.ots_bloco, int(record.ots_confirmado),
        record.polygon_tx, record.polygon_bloco, record.polygon_timestamp,
        record.bitcoin_tx, record.bitcoin_bloco, record.bitcoin_timestamp,
        record.status, record.metodo,
    ))
    if cursor.rowcount == 0:
        raise CustodyConflict("Um relatório com esse ID já tem outro hash")


def salvar_record(record: CustodyRecord, db_path: str = DB_PATH):
    with closing(init_db(db_path)) as conn, conn:
        _salvar_record(conn, record)


def _carregar_record(conn: sqlite3.Connection, report_id: str) -> Optional[CustodyRecord]:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM custody_records WHERE report_id = ?", (report_id,)
    ).fetchone()
    if row is None:
        return None

    columns = CustodyRecord.__dataclass_fields__
    values = {name: row[name] for name in columns if row[name] is not None}
    values.setdefault("gerado_em", "")
    record = CustodyRecord(**values)
    record.ots_submetido = bool(record.ots_submetido)
    record.ots_confirmado = bool(record.ots_confirmado and record.ots_bloco > 0)
    if record.status == "CONFIRMADO" and not (record.ots_confirmado or record.polygon_bloco or record.bitcoin_bloco):
        if record.polygon_tx:
            record.status = "POLYGON_SUBMETIDO"
        elif record.ots_proof_b64:
            record.status = "OTS_SUBMETIDO"
        else:
            record.status = "PENDENTE"
    return record


def carregar_record(report_id: str, db_path: str = DB_PATH) -> Optional[CustodyRecord]:
    with closing(init_db(db_path)) as conn:
        return _carregar_record(conn, report_id)


def _reservar_ancoragem(record: CustodyRecord, db_path: str) -> Tuple[CustodyRecord, bool]:
    with closing(init_db(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = _carregar_record(conn, record.report_id)
        now = int(datetime.now(timezone.utc).timestamp())
        if existing:
            if existing.report_hash != record.report_hash:
                raise CustodyConflict("Um relatório com esse ID já tem outro hash")
            if existing.status == "PROCESSANDO":
                claim = conn.execute(
                    "SELECT iniciado_em FROM custody_processing WHERE report_id = ?", (record.report_id,),
                ).fetchone()
                if claim and claim[0] > now - 300:
                    return existing, False
            elif existing.status not in ("ERRO", "INDISPONIVEL", "PENDENTE"):
                return existing, False
            record = existing
        record.status = "PROCESSANDO"
        _salvar_record(conn, record)
        conn.execute("""
            INSERT INTO custody_processing (report_id, iniciado_em) VALUES (?, ?)
            ON CONFLICT(report_id) DO UPDATE SET iniciado_em=excluded.iniciado_em
        """, (record.report_id, now))
        return record, True


# ══════════════════════════════════════════════════════════════════════
# OPENTIMESTAMPS — ÂNCORA GRATUITA NO BITCOIN
# ══════════════════════════════════════════════════════════════════════

def _encode_ots_proof(timestamp) -> bytes:
    ctx = BytesSerializationContext()
    DetachedTimestampFile(OpSHA256(), timestamp).serialize(ctx)
    return ctx.getbytes()


def _decode_ots_proof(proof_b64: str, hash_hex: str):
    digest = bytes.fromhex(hash_hex)
    if len(digest) != 32:
        raise ValueError("O hash deve conter 32 bytes")
    proof = base64.b64decode(proof_b64, validate=True)
    if not proof or len(proof) > 10_000:
        raise ValueError("Tamanho de prova OTS inválido")
    ctx = BytesDeserializationContext(proof)
    if proof.startswith(DetachedTimestampFile.HEADER_MAGIC):
        detached = DetachedTimestampFile.deserialize(ctx)
        if detached.file_hash_op != OpSHA256() or detached.file_digest != digest:
            raise ValueError("A prova OTS é de outro conteúdo")
        return detached.timestamp
    # As primeiras versões armazenavam a resposta do calendário sem o cabeçalho .ots.
    timestamp = Timestamp.deserialize(ctx, digest)
    ctx.assert_eof()
    return timestamp


def submeter_ots(hash_hex: str) -> Tuple[bool, str, str]:
    """Submete o hash ao calendário e armazena uma prova .ots pendente."""
    if not HAS_OTS:
        return False, "", "SDK OpenTimestamps indisponível"
    digest = bytes.fromhex(hash_hex)
    if len(digest) != 32:
        return False, "", "O hash deve conter 32 bytes"

    for pool_url in OTS_POOLS:
        try:
            timestamp = RemoteCalendar(pool_url).submit(digest, timeout=10)
            proof = _encode_ots_proof(timestamp)
            return True, base64.b64encode(proof).decode("ascii"), "Aguardando âncora Bitcoin"
        except Exception as exc:
            logger.warning("Falha ao submeter ao calendário OTS (%s)", type(exc).__name__)
    return False, "", "Calendários OpenTimestamps indisponíveis"


def _atualizar_prova_ots(timestamp):
    # Compromissos registrados em calendários aprovados podem receber novas atestações.
    allowed = {
        *OTS_POOLS,
        "https://alice.btc.calendar.opentimestamps.org",
        "https://bob.btc.calendar.opentimestamps.org",
    }
    pending = {
        (digest, attestation.uri.rstrip("/"))
        for digest, attestation in timestamp.all_attestations()
        if isinstance(attestation, PendingAttestation) and attestation.uri.rstrip("/") in allowed
    }
    for commitment, calendar_url in sorted(pending)[:4]:
        try:
            upgrade = RemoteCalendar(calendar_url).get_timestamp(commitment, timeout=10)
            # Fazer merge no nó do compromisso conserva o vínculo criptográfico com o documento.
            nodes = [timestamp]
            matches = []
            while nodes:
                node = nodes.pop()
                if node.msg == commitment:
                    matches.append(node)
                nodes.extend(node.ops.values())
            for node in matches:
                node.merge(upgrade)
        except Exception as exc:
            logger.debug("Calendário OTS sem atualização (%s)", type(exc).__name__)
    return timestamp


def verificar_ots(proof_b64: str, hash_hex: str, *, atualizar: bool = False) -> Dict:
    """Verifica apenas atestações Bitcoin ligadas ao hash e ao cabeçalho do bloco."""
    if not HAS_OTS:
        return {"valido": False, "status": "INDISPONIVEL", "erro": "SDK OpenTimestamps indisponível"}
    try:
        timestamp = _decode_ots_proof(proof_b64, hash_hex)
    except Exception:
        return {"valido": False, "status": "INVALIDO", "erro": "Prova OpenTimestamps inválida"}

    if atualizar:
        timestamp = _atualizar_prova_ots(timestamp)
    result = {
        "valido": False,
        "status": "PENDENTE",
        "proof_b64": base64.b64encode(_encode_ots_proof(timestamp)).decode("ascii"),
    }
    attestations = sorted(
        (
            (digest, attestation) for digest, attestation in timestamp.all_attestations()
            if isinstance(attestation, BitcoinBlockHeaderAttestation)
        ),
        key=lambda item: item[1].height,
    )
    if not attestations:
        return result
    if not BITCOIN_RPC_URL:
        return {**result, "status": "INDISPONIVEL", "erro": "Nó Bitcoin de verificação não configurado"}

    try:
        with closing(BitcoinRPC(service_url=BITCOIN_RPC_URL, timeout=10)) as rpc:
            chain = rpc.call("getblockchaininfo")
            if chain["chain"] != "main" or chain["initialblockdownload"]:
                return {**result, "status": "INDISPONIVEL", "erro": "Nó Bitcoin mainnet fora de sincronia"}
            for digest, attestation in attestations[:8]:
                if attestation.height < 1 or attestation.height > chain["blocks"]:
                    continue
                block_hash = rpc.getblockhash(attestation.height)
                header = rpc.getblockheader(block_hash)
                if header.GetHash() != block_hash:
                    continue
                try:
                    verified_time = attestation.verify_against_blockheader(digest, header)
                except VerificationError:
                    continue
                return {
                    **result,
                    "valido": True,
                    "status": "CONFIRMADO",
                    "hash": hash_hex,
                    "bitcoin_bloco": attestation.height,
                    "bitcoin_timestamp": datetime.fromtimestamp(verified_time, timezone.utc).isoformat(),
                }
    except Exception as exc:
        logger.warning("Nó Bitcoin indisponível para verificação (%s)", type(exc).__name__)
        return {**result, "status": "INDISPONIVEL", "erro": "Nó Bitcoin indisponível"}
    return {**result, "erro": "Nenhuma atestação correspondeu a um bloco verificado"}


def atualizar_ots_bitcoin(record: CustodyRecord) -> CustodyRecord:
    """Tenta atualizar uma prova OTS e registrar uma confirmação verificável."""
    if not record.ots_proof_b64 or record.ots_confirmado:
        return record

    result = verificar_ots(record.ots_proof_b64, record.report_hash, atualizar=True)
    if "proof_b64" in result:
        record.ots_proof_b64 = result["proof_b64"]
    if result.get("valido") and result.get("bitcoin_bloco", 0) > 0:
        record.ots_confirmado = True
        record.ots_bloco = result["bitcoin_bloco"]
        record.ots_timestamp = result["bitcoin_timestamp"]
        record.status = "CONFIRMADO"
    return record


# ══════════════════════════════════════════════════════════════════════
# POLYGON — SMART CONTRACT (CONFIRMAÇÃO IMEDIATA ~$0.001/tx)
# ══════════════════════════════════════════════════════════════════════

def _polygon_client():
    w3 = Web3(Web3.HTTPProvider(POLYGON_RPC, request_kwargs={"timeout": 10}))
    if w3.eth.chain_id != 137:
        raise RuntimeError("O RPC configurado não é da rede Polygon PoS")
    return w3


def _polygon_contract(w3):
    return w3.eth.contract(
        address=Web3.to_checksum_address(POLYGON_CONTRACT),
        abi=GAIA_CUSTODY_ABI,
    )


def anchor_polygon(report_id: str, hash_hex: str, *, on_signed=None) -> Tuple[bool, str, str]:
    """Envia a transação Polygon e retorna o hash da tentativa de transmissão."""
    if not HAS_WEB3 or not POLYGON_KEY or not POLYGON_CONTRACT:
        return False, "", "SDK ou configuração Polygon indisponível"

    tx_hex = ""
    try:
        w3 = _polygon_client()
        account = w3.eth.account.from_key(POLYGON_KEY)
        contract = _polygon_contract(w3)
        call = contract.functions.anchor(report_id, bytes.fromhex(hash_hex))
        gas = call.estimate_gas({"from": account.address})
        tx = call.build_transaction({
            "from": account.address,
            "gas": gas + 10_000,
            "gasPrice": w3.eth.gas_price,
            "nonce": w3.eth.get_transaction_count(account.address, "pending"),
            "chainId": 137,
        })
        signed = account.sign_transaction(tx)
        tx_hex = Web3.to_hex(signed.hash)
        if on_signed is not None:
            on_signed(tx_hex)
        w3.eth.send_raw_transaction(signed.raw_transaction)
        if on_signed is None:
            w3.eth.wait_for_transaction_receipt(tx_hex, timeout=30)
            result = verificar_polygon(tx_hex, report_id=report_id, hash_hex=hash_hex)
            return result["valido"], tx_hex, result["status"]
        return True, tx_hex, "Transação enviada. Aguarda confirmação do contrato."
    except Exception as exc:
        logger.warning("Envio Polygon não confirmado (%s)", type(exc).__name__)
        return False, tx_hex, "Resposta de envio Polygon indisponível"


def verificar_polygon(tx_hash: str, *, report_id: Optional[str] = None, hash_hex: Optional[str] = None) -> Dict:
    """Confirma o evento emitido pelo contrato com o ID e o hash esperados."""
    result = {"valido": False, "status": "PENDENTE", "url": f"https://polygonscan.com/tx/{tx_hash}"}
    if not HAS_WEB3 or not POLYGON_CONTRACT:
        return {**result, "status": "INDISPONIVEL"}
    try:
        w3 = _polygon_client()
        receipt = w3.eth.get_transaction_receipt(tx_hash)
        if receipt["status"] != 1:
            return {**result, "status": "ERRO", "erro": "A transação Polygon foi revertida"}
        contract = _polygon_contract(w3)
        target_hash = bytes.fromhex(hash_hex) if hash_hex is not None else None
        for event in contract.events.Anchored().process_receipt(receipt):
            if (
                event["address"].lower() == contract.address.lower()
                and (report_id is None or event["args"]["reportId"] == report_id)
                and (target_hash is None or event["args"]["hash"] == target_hash)
            ):
                return {
                    **result, "valido": True, "status": "CONFIRMADO", "bloco": receipt["blockNumber"],
                    "timestamp": datetime.fromtimestamp(event["args"]["timestamp"], timezone.utc).isoformat(),
                }
        return {**result, "status": "ERRO", "erro": "Evento de ancoragem correspondente ausente"}
    except Exception as exc:
        logger.debug("Resultado de transação Polygon indisponível (%s)", type(exc).__name__)
        return result


def deploy_polygon_contract() -> str:
    """
    Deploya o contrato GAIACustody na rede Polygon.
    Executar UMA VEZ — salvar o endereço retornado.

    export POLYGON_CONTRACT=$(python3 -c "
    from blockchain_custody import deploy_polygon_contract
    print(deploy_polygon_contract())
    ")
    """
    if not HAS_WEB3:
        raise RuntimeError("web3 não instalado")
    if not POLYGON_KEY:
        raise RuntimeError("POLYGON_PRIVATE_KEY não configurada")

    try:
        from solcx import compile_source, install_solc
        install_solc("0.8.0")

        compiled = compile_source(
            GAIA_CONTRACT_SOLIDITY,
            output_values=["abi", "bin"],
            solc_version="0.8.0",
        )
        contract_iface = compiled["<stdin>:GAIACustody"]

        w3 = _polygon_client()
        account = w3.eth.account.from_key(POLYGON_KEY)
        contract = w3.eth.contract(
            abi=contract_iface["abi"],
            bytecode=contract_iface["bin"],
        )

        tx = contract.constructor().build_transaction({
            "from":     account.address,
            "gas":      2000000,
            "gasPrice": w3.eth.gas_price,
            "nonce":    w3.eth.get_transaction_count(account.address),
            "chainId":  137,
        })
        signed  = account.sign_transaction(tx)
        tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash)
        addr    = receipt.contractAddress

        logger.info(f"Contrato GAIACustody deployado: {addr}")
        return addr
    except Exception as e:
        raise RuntimeError(f"Deploy falhou: {e}")


# ══════════════════════════════════════════════════════════════════════
# BITCOIN OP_RETURN — MÁXIMA IMUTABILIDADE
# ══════════════════════════════════════════════════════════════════════

def anchor_bitcoin_opreturn(report_id: str, hash_hex: str) -> Tuple[bool, str, str]:
    """Informa a indisponibilidade do modo Bitcoin direto."""
    return False, "", "Bitcoin OP_RETURN não implementado. Use OpenTimestamps."


# ══════════════════════════════════════════════════════════════════════
# ENGINE PRINCIPAL
# ══════════════════════════════════════════════════════════════════════

class CustodyEngine:
    """Registra o digest do relatório e acompanha comprovações externas."""

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        with closing(init_db(db_path)):
            pass

    def ancorar(self, report_id: str, conteudo: str, metodo: str = "ots") -> CustodyRecord:
        if metodo not in ("ots", "polygon", "bitcoin", "todos"):
            raise ValueError("Método de custódia inválido")
        if not report_id.strip() or not conteudo:
            raise ValueError("Identificador e conteúdo do relatório são obrigatórios")

        hash_hex = hashlib.sha256(conteudo.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        record, reserved = _reservar_ancoragem(CustodyRecord(report_id, hash_hex, now), self.db_path)
        if not reserved:
            return record

        record.status = "INDISPONIVEL"
        record.metodo = metodo.upper()
        if metodo in ("ots", "todos"):
            ok, proof, message = submeter_ots(hash_hex)
            if ok:
                record.ots_submetido = True
                record.ots_timestamp = now
                record.ots_proof_b64 = proof
                record.status = "OTS_SUBMETIDO"
                record.metodo = "OTS"
            else:
                logger.info("Submissão OTS indisponível: %s", message)

        if metodo in ("polygon", "todos"):
            def guardar_tx(tx_hash):
                record.polygon_tx = tx_hash
                record.status = "POLYGON_SUBMETIDO"
                record.metodo = "OTS+POLYGON" if record.ots_submetido else "POLYGON"
                salvar_record(record, self.db_path)

            _, tx_hash, _ = anchor_polygon(report_id, hash_hex, on_signed=guardar_tx)
            if tx_hash:
                # Acompanhar o mesmo hash após timeout evita nova transmissão em uma repetição.
                record.polygon_tx = tx_hash
                record.status = "POLYGON_SUBMETIDO"
                record.metodo = "OTS+POLYGON" if record.ots_submetido else "POLYGON"

        salvar_record(record, self.db_path)
        return carregar_record(report_id, self.db_path) or record

    def verificar(self, report_id: str, conteudo: str = "") -> Dict:
        """Consulta as confirmações registradas, sem submeter transações."""
        record = carregar_record(report_id, self.db_path)
        if not record:
            return {"valido": False, "erro": f"Relatório {report_id} não encontrado"}

        resultado = {
            "report_id": record.report_id,
            "hash": record.report_hash,
            "gerado_em": record.gerado_em,
            "status": record.status,
            "metodo": record.metodo,
            "url": record.url_verificacao(),
        }
        if conteudo:
            hash_atual = hashlib.sha256(conteudo.encode("utf-8")).hexdigest()
            resultado["hash_valido"] = hash_atual == record.report_hash

        if record.polygon_tx:
            resultado["polygon"] = {
                "valido": bool(record.polygon_bloco),
                "bloco": record.polygon_bloco,
                "status": "CONFIRMADO" if record.polygon_bloco else "PENDENTE",
                "url": f"https://polygonscan.com/tx/{record.polygon_tx}",
            }
        if record.ots_proof_b64:
            resultado["ots"] = {
                "submetido": record.ots_submetido,
                "confirmado": record.ots_confirmado,
                "bitcoin_tx": record.ots_bitcoin_tx,
                "bloco": record.ots_bloco,
                "proof_url": f"/api/custody/proof/{record.report_id}",
            }
        return resultado

    def listar(self, limit: int = 50) -> List[Dict]:
        with closing(init_db(self.db_path)) as conn:
            report_ids = conn.execute(
                "SELECT report_id FROM custody_records ORDER BY criado_em DESC LIMIT ?", (limit,),
            ).fetchall()
            fields = ("report_id", "report_hash", "gerado_em", "status", "metodo", "ots_confirmado",
                      "polygon_tx", "bitcoin_tx")
            return [
                {field: getattr(record, field) for field in fields}
                for (report_id,) in report_ids
                if (record := _carregar_record(conn, report_id)) is not None
            ]

    def gerar_certificado(self, report_id: str) -> str:
        record = carregar_record(report_id, self.db_path)
        if not record:
            return f"Relatório {report_id} não encontrado no banco de custódia"
        return record.certificado_texto()

    def processar_fila_pendentes(self, limit: int = 5) -> Dict:
        """Atualiza provas pendentes em lotes limitados."""
        with closing(init_db(self.db_path)) as conn:
            report_ids = conn.execute("""
                SELECT r.report_id FROM custody_records AS r
                LEFT JOIN custody_processing AS p ON p.report_id = r.report_id
                WHERE status NOT IN ('PROCESSANDO', 'ERRO') AND (
                    (ots_proof_b64 != '' AND (ots_confirmado = 0 OR COALESCE(ots_bloco, 0) = 0))
                    OR (polygon_tx != '' AND COALESCE(polygon_bloco, 0) = 0)
                )
                ORDER BY COALESCE(p.consultado_em, 0), r.criado_em ASC LIMIT ?
            """, (limit,)).fetchall()
        confirmed = 0
        for (report_id,) in report_ids:
            record = carregar_record(report_id, self.db_path)
            if not record:
                continue
            record = atualizar_ots_bitcoin(record)
            if record.polygon_tx and not record.polygon_bloco:
                result = verificar_polygon(record.polygon_tx, report_id=record.report_id, hash_hex=record.report_hash)
                if result["valido"]:
                    record.polygon_bloco = result["bloco"]
                    record.polygon_timestamp = result["timestamp"]
                    record.status = "CONFIRMADO"
                elif result["status"] == "ERRO" and not record.ots_submetido:
                    record.status = "ERRO"
            with closing(init_db(self.db_path)) as conn, conn:
                _salvar_record(conn, record)
                conn.execute("""
                    INSERT INTO custody_processing (report_id, consultado_em) VALUES (?, ?)
                    ON CONFLICT(report_id) DO UPDATE SET consultado_em=excluded.consultado_em
                """, (record.report_id, int(datetime.now(timezone.utc).timestamp())))
            if record.status == "CONFIRMADO":
                confirmed += 1
        return {"processados": len(report_ids), "confirmados": confirmed}


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO COM RELATÓRIOS GAIA
# ══════════════════════════════════════════════════════════════════════

def ancorar_relatorio_gaia(
    report_id: str,
    conteudo:  str,
    metodo:    str = "ots",
) -> CustodyRecord:
    """
    Função de conveniência para ancorar qualquer relatório GAIA.
    Chamada automaticamente por analysis_ai, beneficiarios_engine, satellite_engine.
    """
    engine = CustodyEngine()
    return engine.ancorar(report_id, conteudo, metodo)


# ══════════════════════════════════════════════════════════════════════
# INTEGRAÇÃO API
# ══════════════════════════════════════════════════════════════════════

def register_endpoints(app) -> None:
    try:
        from fastapi import Query as FQ, HTTPException, Body
        from fastapi.responses import PlainTextResponse, Response

        engine = CustodyEngine()

        @app.post("/api/custody/ancorar")
        def custody_ancorar(
            report_id: str = FQ(..., min_length=1, max_length=200),
            conteudo: str = Body(..., embed=True, min_length=1, max_length=2_000_000),
            metodo: Literal["ots", "polygon", "bitcoin", "todos"] = FQ("ots"),
        ):
            """
            Ancora um relatório na blockchain.
            Métodos: ots (gratuito), polygon (~$0.001), bitcoin (~$1-5), todos
            """
            try:
                record = engine.ancorar(report_id, conteudo, metodo)
                return {
                    "report_id":   record.report_id,
                    "hash":        record.report_hash,
                    "status":      record.status,
                    "metodo":      record.metodo,
                    "ots":         record.ots_submetido,
                    "polygon_tx":  record.polygon_tx,
                    "bitcoin_tx":  record.bitcoin_tx,
                    "url_verificacao": record.url_verificacao(),
                }
            except CustodyConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

        @app.get("/api/custody/verificar/{report_id}")
        def custody_verificar(report_id: str):
            """Verifica a cadeia de custódia de um relatório"""
            result = engine.verificar(report_id)
            if "erro" in result:
                raise HTTPException(404, result["erro"])
            return result

        @app.get("/api/custody/certificado/{report_id}",
                 response_class=PlainTextResponse)
        def custody_certificado(report_id: str):
            """Certificado de custódia — formato para processo judicial"""
            record = carregar_record(report_id, engine.db_path)
            if not record:
                raise HTTPException(404, "Relatório não encontrado")
            return record.certificado_texto()

        @app.get("/api/custody/proof/{report_id}", response_class=Response)
        def custody_proof(report_id: str):
            record = carregar_record(report_id, engine.db_path)
            if not record or not record.ots_proof_b64:
                raise HTTPException(404, "Prova não encontrada")
            if not HAS_OTS:
                raise HTTPException(503, "SDK OpenTimestamps indisponível")
            try:
                proof = _encode_ots_proof(_decode_ots_proof(record.ots_proof_b64, record.report_hash))
            except Exception as exc:
                raise HTTPException(422, "Prova armazenada inválida") from exc
            return Response(proof, media_type="application/vnd.opentimestamps.v1",
                            headers={"Content-Disposition": 'attachment; filename="gaia.ots"'})

        @app.get("/api/custody/listar")
        def custody_listar(limit: int = FQ(50, ge=1, le=200)):
            """Lista registros de custódia"""
            return {"registros": engine.listar(limit)}

        @app.post("/api/custody/processar-fila")
        def custody_processar_fila(limit: int = FQ(5, ge=1, le=50)):
            """Processa transações e provas pendentes de confirmação."""
            return {"status": "ok", **engine.processar_fila_pendentes(limit)}

        logger.info("BlockchainCustody: endpoints em /api/custody/")
    except ImportError:
        logger.warning("FastAPI não disponível")


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    os.environ.setdefault("ENV", "local")

    parser = argparse.ArgumentParser()
    parser.add_argument("--modo",      default="ots",
                        choices=["ots","polygon","bitcoin","todos","verificar","listar"])
    parser.add_argument("--relatorio", default="GAIA-TEST-001")
    parser.add_argument("--conteudo",  default="")
    args = parser.parse_args()

    print("="*66)
    print("GAIA · Blockchain Custody Chain")
    print("="*66)
    print(f"  OTS disponível  : {HAS_OTS}")
    print(f"  Web3 disponível : {HAS_WEB3}")
    print(f"  Polygon key     : {'configurada' if POLYGON_KEY else 'não configurada'}")
    print(f"  Nó Bitcoin      : {'configurado' if BITCOIN_RPC_URL else 'não configurado'}")
    print()

    engine = CustodyEngine()

    if args.modo == "listar":
        registros = engine.listar()
        print(f"  {len(registros)} registros de custódia\n")
        for r in registros[:10]:
            print(f"  [{r['status']}] {r['report_id']}")
            print(f"    Hash: {r['report_hash'][:32]}...")
            print(f"    Método: {r['metodo']}")
            if r['polygon_tx']:
                print(f"    Polygon: polygonscan.com/tx/{r['polygon_tx'][:16]}...")

    elif args.modo == "verificar":
        r = engine.verificar(args.relatorio)
        print(json.dumps(r, indent=2, default=str))

    else:
        # Gerar relatório de teste se não fornecido
        conteudo = args.conteudo or json.dumps({
            "id":           args.relatorio,
            "gerado_em":    datetime.now().isoformat(),
            "hipotese":     "Teste de ancoragem blockchain — GAIA v11",
            "lat":          -8.0,
            "lon":          -53.0,
            "nivel_urgencia": "URGENTE",
            "hash_local":   hashlib.sha256(args.relatorio.encode()).hexdigest(),
        }, ensure_ascii=False)

        print(f"  Ancorando relatório: {args.relatorio}")
        print(f"  Modo: {args.modo}")
        print(f"  Hash local: {hashlib.sha256(conteudo.encode()).hexdigest()}")
        print()

        record = engine.ancorar(args.relatorio, conteudo, args.modo)

        print(f"  Status  : {record.status}")
        print(f"  Método  : {record.metodo}")
        print(f"  OTS     : {'submetido' if record.ots_submetido else 'não submetido'}")
        if record.polygon_tx:
            print(f"  Polygon : polygonscan.com/tx/{record.polygon_tx}")
        if record.bitcoin_tx:
            print(f"  Bitcoin : blockstream.info/tx/{record.bitcoin_tx}")

        print()
        print(record.certificado_texto())

        print("\n  Instruções para verificação independente:")
        print(f"  1. OTS: pip install opentimestamps-client")
        print(f"     ots verify relatorio.ots")
        print(f"  2. Polygon: polygonscan.com/tx/{record.polygon_tx or '[tx_hash]'}")
        print(f"  3. Bitcoin: blockstream.info/tx/{record.bitcoin_tx or '[tx_hash]'}")
