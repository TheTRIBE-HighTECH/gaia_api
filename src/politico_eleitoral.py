"""CNPJ por competência e doações finais do TSE. Identificadores PF não saem do leitor."""

import csv
import gzip
import io
import os
import re
import shutil
import tempfile
import time
import unicodedata
import zlib
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import requests

from src.politico_db import digest, record, rows
from src.tse_import import BASE, UFS, TSEArchive

RECEITA = "https://arquivos.receitafederal.gov.br/public.php/dav/files/YggdBLfdninEJX9/"
LIMITE_PJ = 2014  # ADI 4650, 17/09/2015. Ver legislação anotada pelo TSE no README.
LEGACY = {
    2010: "prestacao_contas_2010",
    2012: "prestacao_final_2012",
    2014: "prestacao_final_2014",
    2016: "prestacao_contas_final_2016",
}


def norm(name):
    return " ".join(
        "".join(
            c for c in unicodedata.normalize("NFD", name.casefold()) if not unicodedata.combining(c)
        ).split()
    )


def partner_key(name, cpf, *, qsa=False):
    doc = re.sub(r"[.\s-]", "", cpf)
    normalized = norm(name)
    if len(normalized.split()) < 2 or not re.fullmatch(
        r"\*{3}\d{6}\*{2}" if qsa else r"(?:\*{3}\d{6}\*{2}|\d{11})", doc
    ):
        return None
    # Compara somente as seis posições publicadas pela Receita. Nunca persiste nome ou CPF.
    return digest([normalized, doc[3:9]])


def cache():
    path = Path(os.getenv("POLITICO_CACHE", "/tmp/.politico-cache"))
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def cached(key, writer):
    path = cache() / digest(key)
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=cache(), delete=False) as tmp:
            try:
                writer(tmp)
                tmp.flush()
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    return path


RF_PARTS = {"Empresas": 7, "Estabelecimentos": 30, "Socios": 11}
RF_FILES = tuple(f"{part}{n}.zip" for part in RF_PARTS for n in range(10))
RANGE_SIZE = 16 * 1024 * 1024


class ReceitaError(ValueError):
    """Mensagens operacionais sem dados de linhas, DSN ou cabeçalhos."""


def dav(url):
    result = requests.request("PROPFIND", url, headers={"Depth": "1"}, timeout=45)
    if result.status_code != 207:
        raise ReceitaError("Catálogo da Receita indisponível")
    listing = {}
    for item in ElementTree.fromstring(result.content).findall("{DAV:}response"):
        name = item.findtext("{DAV:}href").rstrip("/").rsplit("/", 1)[-1]
        tag = item.findtext(".//{DAV:}getetag")
        size = item.findtext(".//{DAV:}getcontentlength")
        listing[name] = (tag, int(size)) if tag and size else None
    return listing


def file_version(url):
    meta = requests.head(url, timeout=45)
    meta.raise_for_status()
    return meta.headers["ETag"], int(meta.headers["Content-Length"])


def rf_manifest(month=None):
    if month:
        if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", month):
            raise ReceitaError("Competência inválida. Use AAAA-MM")
        months = [month]
    else:
        months = sorted((m for m in dav(RECEITA) if re.fullmatch(r"\d{4}-\d{2}", m)), reverse=True)
    for candidate in months:
        base = RECEITA + candidate + "/"
        listing = dav(base)
        found = {
            name for name in listing if re.fullmatch(r"(?:Empresas|Socios|Estabelecimentos)\d+\.zip", name)
        }
        if found - set(RF_FILES):
            raise ReceitaError("Partições desconhecidas no catálogo da Receita")
        if set(RF_FILES) != found:
            continue
        versions = {base + name: listing.get(name) or file_version(base + name) for name in RF_FILES}
        if all(tag and size > 0 for tag, size in versions.values()):
            return candidate, versions
    raise ReceitaError("Sem competência completa da Receita")


def rf_download(url, version, *, directory=None):
    """Baixa uma parte com retomada HTTP condicionada à mesma versão da fonte."""
    etag, size = version
    directory = directory or cache()
    path = directory / digest([url, etag, size])
    partial = path.with_suffix(".part")
    if path.exists() and path.stat().st_size == size:
        return path
    if partial.exists() and partial.stat().st_size > size:
        partial.unlink()
    remaining = size - (partial.stat().st_size if partial.exists() else 0)
    if shutil.disk_usage(directory).free < remaining:
        raise ReceitaError("Espaço insuficiente no POLITICO_CACHE para o ZIP solicitado")
    failures = 0
    # Mesmo se o operador escolher um cache compartilhado, proteja o ZIP bruto.
    with os.fdopen(os.open(partial, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600), "ab") as fp:
        while fp.tell() < size:
            start = fp.tell()
            end = min(size, start + RANGE_SIZE) - 1
            headers = {"If-Match": etag, "Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
            try:
                with requests.get(url, headers=headers, stream=True, timeout=(15, 180)) as r:
                    r.raise_for_status()
                    if r.headers.get("ETag") != etag:
                        raise ReceitaError("Versão da Receita mudou durante o download")
                    wanted = f"bytes {start}-{end}/{size}"
                    if r.status_code != 206 or r.headers.get("Content-Range") != wanted:
                        raise ReceitaError("Intervalo incorreto na transferência da Receita")
                    for part in r.iter_content(1024 * 1024):
                        if fp.tell() + len(part) > end + 1:
                            raise ReceitaError("Resposta excede o intervalo solicitado")
                        fp.write(part)
                    if fp.tell() != end + 1:
                        raise requests.ConnectionError("Intervalo incompleto")
                failures = 0
            except requests.RequestException as exc:
                code = exc.response.status_code if exc.response is not None else None
                if failures >= 3 or code is not None and code < 500 and code not in {408, 429}:
                    raise
                time.sleep(2**failures)
                failures += 1
    os.replace(partial, path)
    return path


def rf_records(path, length):
    try:
        with ZipFile(path) as archive:
            members = [m for m in archive.infolist() if not m.is_dir()]
            if len(members) != 1 or not members[0].file_size:
                raise ReceitaError("O ZIP da Receita deve conter um único arquivo com dados")
            with (
                archive.open(members[0]) as raw,
                io.TextIOWrapper(raw, encoding="latin1", newline="") as source,
            ):
                for row in csv.reader(source, delimiter=";", strict=True):
                    if len(row) != length or not re.fullmatch("[0-9A-Z]{8}", row[0]):
                        raise ReceitaError("Esquema da Receita incompatível")
                    yield row
    except (BadZipFile, EOFError, zlib.error):
        path.unlink(missing_ok=True)
        raise ReceitaError("ZIP ou CRC da Receita inválido") from None


def rf_file(url, length, version):
    yield from rf_records(rf_download(url, version), length)


def company_name(row):
    # Naturezas.zip da Receita. O nome de empresário individual ou de natureza
    # do grupo 4 pode ser o nome civil. Também descartar nomes que tragam CPF.
    name = row[1].strip()
    if row[2] == "2135" or row[2].startswith("4") or re.search(r"\d{3}\.?\d{3}\.?\d{3}-?\d{2}", name):
        return None
    return name or None


def companies(db):
    if os.getenv("POLITICO_CNPJ_SOMENTE_TITULARES") == "1":
        return {r["cnpj"] for r in rows(db, "titularidades") if r["cnpj"]}
    return {
        row["cnpj"]
        for row in db.execute(
            """SELECT cnpj FROM embargos WHERE ativo=1 AND cnpj IS NOT NULL UNION
           SELECT cnpj FROM titularidades WHERE ativo=1 AND cnpj IS NOT NULL"""
        )
    }


def cnpj(db, batch, last):
    targets = companies(db)
    if not targets:
        batch.snapshot("proprietarios_pj", "socios_pj")
        batch.version = "Sem CNPJs"
        return
    by_root = defaultdict(set)
    for key in targets:
        by_root[key[:8]].add(key)
    month, versions = rf_manifest()
    base = RECEITA + month + "/"
    batch.version = month + "|" + digest([sorted(targets), versions])
    if (
        last
        and db.execute(
            "SELECT versao FROM fontes_sincronizacao WHERE fonte='cnpj' AND fim=:last", {"last": last}
        )[0]["versao"]
        == batch.version
    ):
        return
    batch.snapshot("proprietarios_pj", "socios_pj")
    names = {}
    for part, length in RF_PARTS.items():
        for idx in range(10):
            url = base + f"{part}{idx}.zip"
            for r in rf_file(url, length, versions[url]):
                batch.read += 1
                if r[0] not in by_root:
                    continue
                if part == "Empresas":
                    names[r[0]] = (company_name(r), url)
                elif part == "Estabelecimentos":
                    doc = "".join(r[:3])
                    if doc in targets and r[0] in names and names[r[0]][0]:
                        name, name_url = names[r[0]]
                        opening = (
                            datetime.strptime(r[10], "%Y%m%d").date().isoformat()
                            if r[10] and r[10] != "00000000"
                            else None
                        )
                        yield record(
                            "proprietarios_pj",
                            doc,
                            "Receita Federal · CNPJ",
                            url,
                            cnpj=doc,
                            razao_social=name or None,
                            razao_social_url=name_url,
                            situacao=r[5] or None,
                            data_abertura=opening,
                            competencia=month,
                        )
                elif part == "Socios" and r[0] in names and names[r[0]][0]:
                    key = partner_key(r[2], r[3], qsa=True) if r[1] == "2" else None
                    for doc in sorted(by_root[r[0]]):
                        yield record(
                            "socios_pj",
                            digest([doc, r[1:6]]),
                            "Receita Federal · QSA",
                            url,
                            cnpj=doc,
                            chave_socio=key,
                            tipo=r[1],
                            qualificacao=r[4],
                            entrada=r[5] or None,
                            competencia=month,
                        )


def receipts_url(year):
    if year not in LEGACY and (year < 2018 or year % 2 or year > date.today().year):
        raise ValueError("Eleição fora dos leiautes verificados")
    file = LEGACY.get(year, f"prestacao_de_contas_eleitorais_candidatos_{year}")
    return BASE + "prestacao_contas/" + file + ".zip"


def receipt_file(year, uf):
    if year == 2010:
        return f"candidato/{uf}/ReceitasCandidatos.txt"
    if year == 2016:
        return f"receitas_candidatos_prestacao_contas_final_2016_{uf}.txt"
    return f"receitas_candidatos_{year}_{uf}." + ("txt" if year <= 2014 else "csv")


def tse_file(url, member, version, fields):
    def download(fp):
        with io.BufferedReader(TSEArchive(url), buffer_size=2**20) as remote, ZipFile(remote) as archive:
            if remote.raw.etag != version:
                raise ValueError("Versão do TSE mudou durante a consulta")
            with archive.open(member) as src, gzip.GzipFile(fileobj=fp, mode="wb") as dest:
                shutil.copyfileobj(src, dest, length=2**20)

    path = cached([url, member, version], download)
    with gzip.open(path, "rt", encoding="latin1", newline="") as fp:
        # Em 2010 o TSE completava as linhas com espaços depois das aspas finais.
        lines = (line.rstrip() + "\n" for line in fp) if member.endswith("ReceitasCandidatos.txt") else fp
        reader = csv.DictReader(lines, delimiter=";", strict=True)
        if not set(fields).issubset(reader.fieldnames or ()):
            raise ValueError(f"Leiaute TSE incompatível em {member}")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"Linha incompleta em {member}")
            yield row


OLD = [
    "UF",
    "Sequencial Candidato",
    "Tipo receita",
    "CPF/CNPJ do doador",
    "Nome do doador",
    "Data da receita",
    "Valor receita",
    "Numero Recibo Eleitoral",
    "Cargo",
]
NEW = [
    "SG_UF",
    "SQ_CANDIDATO",
    "DS_ORIGEM_RECEITA",
    "NR_CPF_CNPJ_DOADOR",
    "NM_DOADOR",
    "DT_RECEITA",
    "VR_RECEITA",
    "NR_RECIBO_DOACAO",
    "DS_CARGO",
    "SQ_RECEITA",
    "SQ_PRESTADOR_CONTAS",
    "CD_ELEICAO",
    "ST_TURNO",
    "TP_PRESTACAO_CONTAS",
]


def payments(year, uf, url, version, owners, partners, batch):
    fields = NEW if year >= 2018 else OLD
    if year == 2010:
        fields = ["Número Recibo Eleitoral" if f == "Numero Recibo Eleitoral" else f for f in OLD]
    for r in tse_file(url, receipt_file(year, uf), version, fields):
        batch.read += 1
        state, sq, origin, document, name, day, value, receipt, office = [r[k].strip() for k in fields[:9]]
        if state != uf or (year >= 2018 and r.get("AA_ELEICAO", r.get("ANO_ELEICAO")) != str(year)):
            raise ValueError("Recorte do TSE divergente")
        if year >= 2018 and norm(r["TP_PRESTACAO_CONTAS"]) != "final":
            continue
        if not sq.isdecimal():
            continue
        partner = None
        if year <= LIMITE_PJ:
            if norm(origin) != "recursos de pessoas juridicas" or document not in owners:
                continue
            links = [document]
        else:
            if year < 2016 or norm(origin) != "recursos de pessoas fisicas":
                continue
            partner = partner_key(name, document)
            if not partner or partner not in partners:
                continue
            links = partners[partner]
        if receipt in {"#NULO", "-1", "-3", ""}:
            receipt = None
        if year >= 2018:
            if not r["SQ_RECEITA"].isdecimal() or not r["SQ_PRESTADOR_CONTAS"].isdecimal():
                continue
            key = "|".join(r[k] for k in ("CD_ELEICAO", "SQ_PRESTADOR_CONTAS", "ST_TURNO", "SQ_RECEITA"))
            receipt = receipt or r["SQ_RECEITA"]
        elif receipt:
            key = receipt
        else:
            continue
        money = Decimal(value.replace(",", ".")) * 100
        if not money.is_finite() or money != int(money):
            raise ValueError("Valor não expresso em centavos")
        if money <= 0:
            continue
        fmt = "%d/%m/%y" if re.fullmatch(r"\d{2}/\d{2}/\d{2}", day) else "%d/%m/%Y"
        day = datetime.strptime(day[:10], fmt).date().isoformat()
        for doc in sorted(set(links)):
            candidate = f"{year}:{sq}"
            attrs = dict(
                cnpj=doc,
                candidato_id=candidate,
                ano=year,
                cargo=office,
                recibo=receipt,
                data_doacao=day,
                valor_centavos=int(money),
                uf=uf,
                id_receita=key,
            )
            if partner:
                attrs.update(chave_socio=partner, confianca="revisao_humana" if len(links) > 1 else "indicio")
            table = "doacoes_pf_socio" if partner else "doacoes_pj_candidato"
            yield record(table, digest([candidate, key, doc]), "TSE · receitas finais", url, **attrs)


def tse_doacoes(db, batch, last):
    owners = {r["cnpj"] for r in rows(db, "titularidades") if r["cnpj"]}
    partners = defaultdict(list)
    for item in rows(db, "socios_pj"):
        if item["chave_socio"] and item["cnpj"] in owners:
            partners[item["chave_socio"]].append(item["cnpj"])
    years = sorted(
        set(
            int(s)
            for s in os.getenv(
                "POLITICO_ELEICOES", ",".join(str(y) for y in range(2010, date.today().year + 1, 2))
            ).split(",")
        )
    )
    ufs = sorted(set(os.getenv("POLITICO_TSE_UFS", ",".join(UFS)).upper().split(",")))
    if not set(ufs) <= set(UFS):
        raise ValueError("UF eleitoral inválida")
    sources = {}
    for year in years:
        if not (owners if year <= LIMITE_PJ else partners):
            continue
        for url in (receipts_url(year), BASE + f"consulta_cand/consulta_cand_{year}.zip"):
            with TSEArchive(url) as remote:
                if not remote.etag:
                    raise ValueError("Sem identificador de versão TSE")
                sources[url] = remote.etag
    batch.version = (
        "TSE "
        + ",".join(map(str, years))
        + "|"
        + digest([sources, ufs, sorted(owners), sorted(partners.items())])
    )
    if (
        last
        and db.execute(
            "SELECT versao FROM fontes_sincronizacao WHERE fonte='tse_doacoes' AND fim=:last", {"last": last}
        )[0]["versao"]
        == batch.version
    ):
        return
    batch.snapshot("doacoes_pj_candidato", "doacoes_pf_socio", "parlamentares")
    for year in years:
        if not (owners if year <= LIMITE_PJ else partners):
            continue
        url = receipts_url(year)
        candidates_url = BASE + f"consulta_cand/consulta_cand_{year}.zip"
        for uf in ufs:
            found = defaultdict(list)
            for entry in payments(year, uf, url, sources[url], owners, partners, batch):
                found[entry[1]["candidato_id"]].append(entry)
            if not found:
                continue
            fields = "ANO_ELEICAO SG_UF SQ_CANDIDATO NM_CANDIDATO DS_CARGO SG_PARTIDO DT_NASCIMENTO".split()
            for r in tse_file(
                candidates_url, f"consulta_cand_{year}_{uf}.csv", sources[candidates_url], fields
            ):
                batch.read += 1
                if r["ANO_ELEICAO"] != str(year) or r["SG_UF"] != uf:
                    raise ValueError("Candidatura de outro recorte")
                key = f"{year}:" + r["SQ_CANDIDATO"]
                entries = found.pop(key, [])
                # Recibos históricos podem se repetir. Não somar nem escolher uma linha ambígua.
                counts = Counter(v["id"] for _, v in entries)
                entries = [(table, v) for table, v in entries if counts[v["id"]] == 1]
                if not entries:
                    continue
                birthday = r["DT_NASCIMENTO"]
                birth = (
                    datetime.strptime(birthday, "%d/%m/%Y").date().isoformat()
                    if re.fullmatch(r"\d\d/\d\d/\d{4}", birthday)
                    else None
                )
                yield record(
                    "parlamentares",
                    key,
                    "TSE · candidaturas",
                    candidates_url,
                    sq_candidato=r["SQ_CANDIDATO"],
                    ano=year,
                    nome=r["NM_CANDIDATO"],
                    uf=uf,
                    cargo=r["DS_CARGO"],
                    partido_eleicao=r["SG_PARTIDO"],
                    nome_urna=r.get("NM_URNA_CANDIDATO"),
                    identidade=digest([norm(r["NM_CANDIDATO"]), birth]) if birth else None,
                )
                yield from entries
