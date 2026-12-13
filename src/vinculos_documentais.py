"""Consulta um acervo documental conferido pelo operador do GAIA."""

import os
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, TypeAdapter, ValidationError, model_validator

Texto = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
ParlamentarID = Annotated[str, StringConstraints(pattern=r"^(DEP|SEN)-[1-9][0-9]*$")]


class AcervoIndisponivel(RuntimeError):
    """O acervo não pode ser consultado."""


class Vinculo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rede_id: Texto
    tipo: Literal["titularidade", "doacao", "imovel", "voto", "comissao"]
    fonte: Texto
    referencia: Texto
    revisado_em: date
    descricao: Texto
    parlamentar_id: ParlamentarID | None = None
    car_codigo: Texto | None = None
    titular_ref: Texto | None = None
    titular_exibicao: Texto | None = None

    @model_validator(mode="after")
    def validar_chaves(self):
        if self.tipo == "titularidade":
            if not (self.car_codigo and self.titular_ref and self.titular_exibicao):
                raise ValueError("Titularidade exige código CAR, referência e identificação de exibição do titular.")
        elif not self.parlamentar_id:
            raise ValueError("A evidência política exige um identificador parlamentar oficial.")
        if self.tipo in {"doacao", "imovel"} and not (self.car_codigo and self.titular_ref):
            raise ValueError("Doação e imóvel exigem chave de vínculo com a titularidade.")
        return self


ACERVO = TypeAdapter(list[Vinculo])


def consultar_rede(rede_id: str) -> list[Vinculo]:
    path = os.getenv("GAIA_VINCULOS_ARQUIVO", "").strip()
    if not path:
        raise AcervoIndisponivel("Configure o acervo de vínculos documentais da rede.")
    try:
        rows = ACERVO.validate_json(Path(path).read_bytes())
    except (OSError, ValidationError) as exc:
        raise AcervoIndisponivel("O acervo de vínculos está ilegível ou inválido.") from exc
    return [row for row in rows if row.rede_id == rede_id]


def evidencias_politicas(rows: list[Vinculo]) -> list[Vinculo]:
    titulares = {(row.car_codigo, row.titular_ref) for row in rows if row.tipo == "titularidade"}
    imoveis = {(row.car_codigo, row.titular_ref, row.parlamentar_id)
               for row in rows if row.tipo == "titularidade" and row.parlamentar_id}
    result = []
    for row in rows:
        if row.tipo == "doacao" and (row.car_codigo, row.titular_ref) in titulares:
            result.append(row)
        elif row.tipo == "imovel" and (row.car_codigo, row.titular_ref, row.parlamentar_id) in imoveis:
            result.append(row)
    parliamentarians = {row.parlamentar_id for row in result}
    result.extend(row for row in rows if row.tipo in {"voto", "comissao"} and row.parlamentar_id in parliamentarians)
    return result
