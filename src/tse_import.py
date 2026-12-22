"""Importação das publicações eleitorais do TSE por ano e UF."""

import argparse
import csv
import io
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from zipfile import ZipFile

BASE = "https://cdn.tse.jus.br/estatistica/sead/odsele/"
UFS = "AC AL AP AM BA CE DF ES GO MA MT MS MG PA PB PR PE PI RJ RN RS RO RR SC SP SE TO".split()
MEMBERS = {
    "bens": ("bem_candidato", "SQ_CANDIDATO NR_ORDEM_BEM_CANDIDATO DS_TIPO_BEM_CANDIDATO DS_BEM_CANDIDATO VR_BEM_CANDIDATO"),
    "receitas": ("receitas_candidatos", "SQ_CANDIDATO SQ_PRESTADOR_CONTAS CD_ELEICAO ST_TURNO SQ_RECEITA NM_DOADOR DT_RECEITA DS_ORIGEM_RECEITA DS_FONTE_RECEITA VR_RECEITA"),
    "originarios": ("receitas_candidatos_doador_originario", "SQ_PRESTADOR_CONTAS CD_ELEICAO ST_TURNO SQ_RECEITA NM_DOADOR_ORIGINARIO VR_RECEITA"),
}
RECEIPT_KEY = ("SQ_PRESTADOR_CONTAS", "CD_ELEICAO", "ST_TURNO", "SQ_RECEITA")


class TSEArchive(io.RawIOBase):
    """Lê somente os intervalos necessários para os CSVs da UF."""

    def __init__(self, url):
        self.url = url
        self.position = 0
        with urlopen(Request(url, method="HEAD"), timeout=30) as response:
            self.size = int(response.headers["Content-Length"])
            self.etag = response.headers.get("ETag")

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        self.position = offset + {0: 0, 1: self.position, 2: self.size}[whence]
        if self.position < 0:
            raise ValueError("Posição inválida no arquivo TSE.")
        return self.position

    def readinto(self, buffer):
        start = self.position
        end = min(start + len(buffer), self.size) - 1
        if end < start:
            return 0
        headers = {"Range": f"bytes={start}-{end}"}
        if self.etag:
            headers["If-Range"] = self.etag
        with urlopen(Request(self.url, headers=headers), timeout=60) as response:
            if response.status != 206 or response.headers.get("Content-Range") != f"bytes {start}-{end}/{self.size}":
                raise OSError("O TSE não retornou o intervalo solicitado.")
            if self.etag and response.headers.get("ETag") != self.etag:
                raise OSError("O arquivo TSE mudou durante a leitura.")
            data = response.read(len(buffer) + 1)
        if len(data) != end - start + 1:
            raise OSError("Intervalo do TSE incompleto.")
        buffer[:len(data)] = data
        self.position += len(data)
        return len(data)


def db_path():
    return os.getenv("GAIA_TSE_DB", "/tmp/gaia_tse.db")


def csv_records(archive, member, fields, year, uf):
    with archive.open(member) as raw, io.TextIOWrapper(raw, encoding="latin-1", newline="") as source:
        reader = csv.DictReader(source, delimiter=";", strict=True)
        columns = set(reader.fieldnames or ())
        election_year = "ANO_ELEICAO" if "ANO_ELEICAO" in columns else "AA_ELEICAO"
        if not set(fields + [election_year, "SG_UF"]) <= columns:
            raise ValueError(f"Esquema TSE incompatível em {member.filename}.")
        for row in reader:
            if None in row or any(row[field] is None for field in fields):
                raise ValueError(f"Linha inválida em {member.filename}.")
            if row[election_year] != str(year) or row["SG_UF"] != uf:
                raise ValueError(f"Eleição ou UF divergente em {member.filename}.")
            yield {field: row[field] for field in fields}


def refresh(year, uf, path):
    if not 2022 <= year <= 9999 or uf not in UFS:
        raise ValueError("Informe uma eleição a partir de 2022 e uma UF válida.")
    assets_url = f"{BASE}bem_candidato/bem_candidato_{year}.zip"
    receipts_url = f"{BASE}prestacao_contas/prestacao_de_contas_eleitorais_candidatos_{year}.zip"
    with (
        io.BufferedReader(TSEArchive(assets_url), buffer_size=2**20) as assets_file,
        io.BufferedReader(TSEArchive(receipts_url), buffer_size=2**20) as receipts_file,
        ZipFile(assets_file) as assets,
        ZipFile(receipts_file) as receipts,
        closing(sqlite3.connect(path, timeout=60)) as db,
    ):
        sources = {}
        for kind, (prefix, fields) in MEMBERS.items():
            archive, url = (assets, assets_url) if kind == "bens" else (receipts, receipts_url)
            member = archive.getinfo(f"{prefix}_{year}_{uf}.csv")
            sources[kind] = (archive, url, member, fields.split())
        version = json.dumps({kind: [info.CRC, info.file_size] for kind, (_, _, info, _) in sources.items()})
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS tse_carga (
                ano INTEGER, uf TEXT, versao TEXT, importado_em TEXT, fontes TEXT, PRIMARY KEY (ano, uf))""")
            db.execute("""CREATE TABLE IF NOT EXISTS tse_registro (
                ano INTEGER, uf TEXT, tipo TEXT, candidato TEXT, receita TEXT, dados TEXT,
                PRIMARY KEY (ano, uf, tipo, candidato, receita, dados)) WITHOUT ROWID""")
            existing = db.execute("SELECT versao FROM tse_carga WHERE ano=? AND uf=?", (year, uf)).fetchone()
            if existing and existing[0] == version:
                return False
            db.execute("DELETE FROM tse_registro WHERE ano=? AND uf=?", (year, uf))
            for kind, (archive, _, member, fields) in sources.items():
                rows = csv_records(archive, member, fields, year, uf)
                records = (
                    (year, uf, kind, row.get("SQ_CANDIDATO", ""),
                     "|".join(row[key] for key in RECEIPT_KEY) if kind != "bens" else "",
                     json.dumps(row, ensure_ascii=False))
                    for row in rows
                )
                db.executemany("INSERT OR IGNORE INTO tse_registro VALUES (?,?,?,?,?,?)", records)
            metadata = {kind: {"url": url, "arquivo": info.filename}
                        for kind, (_, url, info, _) in sources.items()}
            db.execute("INSERT OR REPLACE INTO tse_carga VALUES (?,?,?,?,?)",
                       (year, uf, version, datetime.now(timezone.utc).isoformat(), json.dumps(metadata)))
    return True


def consultar(year, uf, candidate, kind, limit, offset):
    with closing(sqlite3.connect(f"file:{os.path.abspath(db_path())}?mode=ro", uri=True)) as db:
        load = db.execute("SELECT importado_em, fontes FROM tse_carga WHERE ano=? AND uf=?", (year, uf)).fetchone()
        if load is None:
            return None
        rows = db.execute("""SELECT receita, dados FROM tse_registro
            WHERE ano=? AND uf=? AND tipo=? AND candidato=? ORDER BY receita,dados LIMIT ? OFFSET ?""",
                          (year, uf, kind, candidate, limit + 1, offset)).fetchall()
        items = []
        for receipt, data in rows[:limit]:
            item = json.loads(data)
            if kind == "receitas":
                original = db.execute("""SELECT dados FROM tse_registro
                    WHERE ano=? AND uf=? AND tipo='originarios' AND candidato='' AND receita=? ORDER BY dados""",
                                      (year, uf, receipt))
                item["doadores_originarios"] = [json.loads(row[0]) for row in original]
            items.append(item)
    return {"importado_em": load[0], "fontes": json.loads(load[1]), "registros": items,
            "proximo_offset": offset + limit if len(rows) > limit else None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ano", type=int, required=True)
    parser.add_argument("--uf", choices=UFS, required=True)
    args = parser.parse_args()
    changed = refresh(args.ano, args.uf, db_path())
    print("Carga atualizada." if changed else "A versão publicada já está importada.")
