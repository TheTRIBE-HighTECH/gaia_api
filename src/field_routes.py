"""Persistência e consulta de evidências do aplicativo de campo."""

import hashlib
import hmac
import json
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from database import FieldConflict


router = APIRouter(prefix="/api/field", tags=["Campo"])
MAX_PHOTO_SIZE = 10 * 1024 * 1024
MAX_AUTO_PAYLOAD = 80_000
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
SHA256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class FieldPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PhotoReference(FieldPayload):
    id: Identifier
    hash: SHA256


class AutoPayload(FieldPayload):
    id: Identifier
    alerta_id: Identifier
    matricula: Identifier
    datetime: datetime
    coords: str = Field(default="", max_length=200)
    tipo: Identifier
    artigo: str = Field(default="", max_length=200)
    area_ha: float = Field(default=0, ge=0, allow_inf_nan=False)
    checklist: list[Annotated[str, StringConstraints(max_length=400)]] = Field(
        default_factory=list, max_length=100,
    )
    obs: str = Field(default="", max_length=10_000)
    fotos: list[PhotoReference] = Field(default_factory=list, max_length=100)
    criado_em: datetime | None = None


class SignedAuto(FieldPayload):
    payload: str = Field(min_length=2, max_length=MAX_AUTO_PAYLOAD)
    hash: SHA256


class PhotoPayload(FieldPayload):
    id: Identifier
    alert_id: Identifier
    timestamp: datetime
    lat: float | None = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    lon: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    hash: SHA256
    origem: Identifier


class FieldReceipt(BaseModel):
    status: Literal["ok"] = "ok"
    id: str
    hash: SHA256
    hash_valido: Literal[True] = True
    duplicado: bool


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Campos JSON duplicados.")
    return fields


def _parse_payload(payload, model):
    try:
        return model.model_validate(json.loads(payload, object_pairs_hook=_unique_fields))
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, "Metadados inválidos.") from exc


def _verify_hash(content: bytes, expected: str) -> None:
    digest = hashlib.sha256(content).hexdigest()
    if not hmac.compare_digest(digest, expected):
        raise HTTPException(422, "SHA-256 divergente.")


def _image_type(content: bytes) -> str:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    raise HTTPException(415, "Envie uma foto JPEG, PNG ou WebP.")


@router.post("/auto", response_model=FieldReceipt)
def save_auto(signed: SignedAuto, request: Request):
    """Grava o JSON original do auto e verifica os vínculos com fotos já recebidas."""
    try:
        payload_bytes = signed.payload.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HTTPException(422, "O auto deve conter JSON UTF-8 válido.") from exc
    if len(payload_bytes) > MAX_AUTO_PAYLOAD:
        raise HTTPException(413, "Auto excede o tamanho permitido.")
    _verify_hash(payload_bytes, signed.hash)
    auto = _parse_payload(signed.payload, AutoPayload)
    photos = {photo.id: photo.hash for photo in auto.fotos}
    if len(photos) != len(auto.fotos):
        raise HTTPException(422, "O auto contém referências de foto duplicadas.")
    try:
        inserted = request.app.state.db.save_field_auto(
            auto.id, signed.payload, signed.hash, photos=photos, alert_id=auto.alerta_id,
        )
    except FieldConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return FieldReceipt(id=auto.id, hash=signed.hash, duplicado=not inserted)


@router.post("/photo", response_model=FieldReceipt)
def save_photo(
    request: Request,
    payload: Annotated[str, Form(min_length=2, max_length=4096)],
    file: Annotated[UploadFile, File()],
):
    """Grava o arquivo original, seus metadados e o SHA-256 calculado sobre os bytes."""
    photo = _parse_payload(payload, PhotoPayload)
    if (photo.lat is None) != (photo.lon is None):
        raise HTTPException(422, "Informe latitude e longitude juntas.")
    content = file.file.read(MAX_PHOTO_SIZE + 1)
    if len(content) > MAX_PHOTO_SIZE:
        raise HTTPException(413, "Foto excede 10 MiB.")
    content_type = _image_type(content)
    _verify_hash(content, photo.hash)
    try:
        inserted = request.app.state.db.save_field_photo(
            photo.id, photo.model_dump_json(), photo.hash, content, content_type,
        )
    except FieldConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return FieldReceipt(id=photo.id, hash=photo.hash, duplicado=not inserted)


@router.get("/auto/{record_id}")
def get_auto(record_id: Identifier, request: Request, response: Response):
    """Retorna o JSON original do auto, com o hash conferido no recebimento."""
    record = request.app.state.db.get_field_auto(record_id)
    if record is None:
        raise HTTPException(404, "Auto não encontrado.")
    response.headers["Cache-Control"] = "no-store"
    return {
        "id": record["id"], "payload": record["payload_json"],
        "hash": record["sha256"], "recebido_em": record["received_at"],
    }


@router.get("/photo/{record_id}")
def get_photo(record_id: Identifier, request: Request):
    """Recupera os bytes originais de uma foto de campo."""
    record = request.app.state.db.get_field_photo(record_id)
    if record is None:
        raise HTTPException(404, "Foto não encontrada.")
    return Response(
        content=record["content"],
        media_type=record["content_type"],
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": "attachment",
            "ETag": f'"{record["sha256"]}"',
            "X-Content-Type-Options": "nosniff",
        },
    )
