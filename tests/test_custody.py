import base64
import hashlib
from unittest.mock import Mock

import pytest

from src import blockchain_custody as custody


def test_anchoring_keeps_original_digest_and_skips_repeated_submission(tmp_path, monkeypatch):
    submit = Mock(return_value=(True, "pending-proof", "pendente"))
    monkeypatch.setattr(custody, "submeter_ots", submit)
    engine = custody.CustodyEngine(str(tmp_path / "custody.db"))

    original = engine.ancorar("case-1", "original evidence")
    replay = engine.ancorar("case-1", "original evidence")
    with pytest.raises(custody.CustodyConflict):
        engine.ancorar("case-1", "modified evidence")

    submit.assert_called_once_with(original.report_hash)
    assert replay == original
    assert engine.verificar("case-1", "original evidence")["hash_valido"]


def test_legacy_false_confirmation_is_displayed_as_pending(tmp_path):
    engine = custody.CustodyEngine(str(tmp_path / "custody.db"))
    record = custody.CustodyRecord(
        "case-1", hashlib.sha256(b"evidence").hexdigest(), "2026-01-01T00:00:00Z",
        ots_submetido=True, ots_proof_b64="old-proof", ots_confirmado=True, status="CONFIRMADO",
    )
    custody.salvar_record(record, engine.db_path)

    assert engine.verificar("case-1")["status"] == "OTS_SUBMETIDO"
    assert engine.verificar("case-1")["ots"]["confirmado"] is False
    assert engine.listar()[0]["status"] == "OTS_SUBMETIDO"


def test_bitcoin_direct_is_reported_unavailable(tmp_path):
    engine = custody.CustodyEngine(str(tmp_path / "custody.db"))

    record = engine.ancorar("case-1", "evidence", "bitcoin")

    assert record.status == "INDISPONIVEL"
    assert not record.bitcoin_tx


def test_ots_pending_is_upgraded_without_resubmitting(monkeypatch):
    pytest.importorskip("opentimestamps")
    digest = hashlib.sha256(b"evidence").digest()
    timestamp = custody.Timestamp(digest)
    uri = custody.OTS_POOLS[0]
    timestamp.attestations.add(custody.PendingAttestation(uri))
    proof = base64.b64encode(custody._encode_ots_proof(timestamp)).decode("ascii")
    calendar = Mock()
    calendar.get_timestamp.return_value = timestamp
    monkeypatch.setattr(custody, "RemoteCalendar", Mock(return_value=calendar))

    result = custody.verificar_ots(proof, digest.hex(), atualizar=True)

    calendar.get_timestamp.assert_called_once_with(digest, timeout=10)
    calendar.submit.assert_not_called()
    assert result["valido"] is False
    assert result["status"] == "PENDENTE"


@pytest.mark.parametrize("matches_block", [True, False])
def test_ots_attestation_matches_the_bitcoin_header(monkeypatch, matches_block):
    pytest.importorskip("opentimestamps")
    from bitcoin.core import CBlockHeader

    digest = hashlib.sha256(b"evidence").digest()
    timestamp = custody.Timestamp(digest)
    timestamp.attestations.add(custody.BitcoinBlockHeaderAttestation(40))
    proof = base64.b64encode(custody._encode_ots_proof(timestamp)).decode("ascii")
    root = digest if matches_block else b"x" * 32
    header = CBlockHeader(hashMerkleRoot=root, nTime=1_750_000_000)
    rpc = Mock()
    rpc.call.return_value = {"chain": "main", "initialblockdownload": False, "blocks": 41}
    rpc.getblockhash.return_value = header.GetHash()
    rpc.getblockheader.return_value = header
    monkeypatch.setattr(custody, "BITCOIN_RPC_URL", "configured-for-test")
    monkeypatch.setattr(custody, "BitcoinRPC", Mock(return_value=rpc))

    result = custody.verificar_ots(proof, digest.hex())

    assert result["valido"] is matches_block
    assert result.get("bitcoin_bloco") == (40 if matches_block else None)
    rpc.close.assert_called_once()


def test_polygon_uses_the_contract_event_to_confirm(monkeypatch):
    digest = hashlib.sha256(b"evidence").digest()
    web3 = Mock()
    web3.eth.get_transaction_receipt.return_value = {"status": 1, "blockNumber": 42}
    contract = Mock(address="0xabc")
    log = {
        "address": "0xabc",
        "args": {"reportId": "case-1", "hash": digest, "timestamp": 1_750_000_000},
    }
    contract.events.Anchored.return_value.process_receipt.return_value = [log]
    monkeypatch.setattr(custody, "HAS_WEB3", True)
    monkeypatch.setattr(custody, "POLYGON_CONTRACT", "0xabc")
    monkeypatch.setattr(custody, "_polygon_client", Mock(return_value=web3))
    monkeypatch.setattr(custody, "_polygon_contract", Mock(return_value=contract))

    assert custody.verificar_polygon("0x1", report_id="case-1", hash_hex=digest.hex())["bloco"] == 42
    assert custody.verificar_polygon("0x1", report_id="case-2", hash_hex=digest.hex())["valido"] is False
