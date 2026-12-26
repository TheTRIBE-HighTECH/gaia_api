"""Fontes geográficas públicas. O autuado não é prova de domínio."""

import hashlib
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from itertools import batched
from pathlib import Path
from urllib.parse import urlsplit

import requests
from shapely.geometry import shape

from src.politico_db import digest, record, rows

PAMGIA = "https://pamgia.ibama.gov.br/server/rest/services/01_Publicacoes_Bases/"
IBAMA = PAMGIA + "adm_embargos_ibama_a/FeatureServer/0"
SIGEF = PAMGIA + "lim_imovel_sigef_privado_a/FeatureServer/9"
CAR = "https://geoserver.car.gov.br/geoserver/sicar/wfs"
INPE = "https://terrabrasilis.dpi.inpe.br/geoserver/ows"
AMAZONIA = "AC,AM,AP,MA,MT,PA,RO,RR,TO"


def states():
    states = os.getenv("POLITICO_UFS", AMAZONIA).upper().split(",")
    if not set(states) <= set(AMAZONIA.split(",")):
        raise ValueError("UF fora do recorte amazônico")
    return sorted(set(states))


def get(url, **params):
    response = requests.get(url, params=params, headers={"Accept": "application/json"}, timeout=(10, 90))
    response.raise_for_status()
    data = response.json()
    if isinstance(data, dict) and ("error" in data or "exception" in data):
        raise ValueError("Erro na resposta oficial")
    return data, response.url


def arcgis(layer, fields, where="1=1", **params):
    offset = 0
    while True:
        data, url = get(
            layer + "/query",
            where=where,
            outFields=fields,
            outSR=4326,
            orderByFields="objectid",
            resultOffset=offset,
            resultRecordCount=250,
            f="geojson",
            **params,
        )
        if data["type"] != "FeatureCollection":
            raise ValueError("GeoJSON inválido")
        for feature in data["features"]:
            yield feature["properties"], feature["geometry"], url
        count = len(data["features"])
        if not data.get("exceededTransferLimit") and count < 250:
            return
        if not count:
            raise ValueError("Página ArcGIS incompleta")
        offset += count


def wfs(base, layer, **params):
    offset = 0
    while True:
        data, url = get(
            base,
            service="WFS",
            request="GetFeature",
            version="2.0.0",
            typeNames=layer,
            outputFormat="application/json",
            srsName="EPSG:4326",
            count=500,
            startIndex=offset,
            **params,
        )
        total = int(data["numberMatched"])
        if data["type"] != "FeatureCollection" or (not data["features"] and offset < total):
            raise ValueError("Resposta WFS incompleta")
        for item in data["features"]:
            yield item["properties"], item["geometry"], url
        offset += len(data["features"])
        if offset >= total:
            return


def public_documents(kind):
    """Índice local de transcrições revisadas. Revalidar o documento público por hash.

    Só fontes institucionais predefinidas, sem redirecionamento ou autenticação.
    Um índice vazio é válido e não autoriza inferir nenhum titular.
    """
    filename = os.getenv("POLITICO_DOCUMENTOS")
    if not filename:
        return
    with Path(filename).open(encoding="utf8") as fp:
        for line in fp:
            doc = json.loads(line)
            if doc["tipo"] != kind:
                continue
            ref = urlsplit(doc["url"])
            if (
                ref.scheme != "https"
                or ref.netloc
                not in {
                    "www.gov.br",
                    "sigef.incra.gov.br",
                    "www.car.gov.br",
                    "www.ibama.gov.br",
                    "servicos.ibama.gov.br",
                    "pamgia.ibama.gov.br",
                }
                or doc["revisado"] is not True
            ):
                raise ValueError("Documento sem revisão ou domínio institucional autorizado")
            sha = hashlib.sha256()
            with requests.get(doc["url"], allow_redirects=False, stream=True, timeout=45) as response:
                if response.status_code != 200:
                    raise ValueError("Documento público indisponível")
                for part in response.iter_content(65536):
                    sha.update(part)
            if sha.hexdigest() != doc["sha256"]:
                raise ValueError("Documento público mudou. Revisão necessária")
            if date.fromisoformat(doc["consulta"]) > date.today():
                raise ValueError("Data de consulta futura")
            yield doc


def day(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat() if ms is not None else None


def term_id(p):
    return str(int(p["seq_tad"])) if p["seq_tad"] else "obj-" + str(int(p["objectid"]))


def revision(p):
    return digest([p["dat_ult_alteracao"], p.get("dat_ult_alter_geom"), p["origem_geom"]])


def embargo_pages(db, fields, where, last):
    if not last:
        yield from arcgis(IBAMA, fields, where)
        return
    # A lista leve permite reconciliar exclusões. Só baixar a geometria alterada.
    metadata = arcgis(IBAMA, fields, where, returnGeometry="false")
    for chunk in batched(metadata, 200):
        params = {f"k{n}": "IBAMA:" + term_id(p) for n, (p, _, _) in enumerate(chunk)}
        bound = ",".join(":" + k for k in params)
        previous = {r["id"]: r for r in rows(db, "embargos", f"id IN ({bound})", **params)}
        changed = []
        for p, _, url in chunk:
            old = previous.get("IBAMA:" + term_id(p))
            if p["origem_geom"] != "Polígono":
                yield p, None, url
            elif old and old.get("revisao") == revision(p) and p.get("dat_ult_alter_geom"):
                yield p, old["geometria"], url
            else:
                changed.append(str(int(p["objectid"])))
        if changed:
            yield from arcgis(IBAMA, fields, where + " AND objectid IN (" + ",".join(changed) + ")")


def embargos(db, batch, last):
    batch.snapshot("embargos")
    fields = (
        "objectid,seq_tad,num_tad,serie_tad,uf,municipio,dat_embargo,dat_ult_alteracao,dat_ult_alter_geom,"
        "cpf_cnpj_embargado,qtd_area_embargada,origem_geom,num_longitude_tad,num_latitude_tad"
    )
    where = "uf IN (" + ",".join("'" + uf + "'" for uf in states()) + ")"
    town = os.getenv("POLITICO_MUNICIPIO")
    if town:
        if not re.fullmatch(r"[A-Za-zÀ-ÿ -]+", town):
            raise ValueError("Município inválido")
        where += f" AND municipio='{town}'"
    # A fonte não inclui um histórico de retiradas. Conferir a lista inteira para detectar saídas.
    total, _ = get(IBAMA + "/query", where=where, returnCountOnly="true", f="json")
    status = {}
    for proof in public_documents("situacao_embargo"):
        key = str(proof["seq_tad"])
        if key in status:
            raise ValueError("Situação de termo ambígua")
        status[key] = proof
    batch.version = "PAMGIA " + str(total["count"])
    seen = set()
    for p, geometry, _ in embargo_pages(db, fields, where, last):
        batch.read += 1
        seq = term_id(p)
        seen.add(seq)
        doc = str(p["cpf_cnpj_embargado"] or "").strip()
        company = doc if re.fullmatch(r"[A-Z0-9]{12}\d{2}", doc) and doc != "0" * 14 else None
        typ = "CNPJ" if company else "CPF" if re.fullmatch(r"[\d*]{11}", doc) else None
        proof = status.get(seq, {}) if seq.isdigit() else {}
        situation = proof.get("situacao")
        if situation not in {None, "ativo", "desembargado"}:
            raise ValueError("Situação de termo inválida")
        # sit_desmatamento classifica o fato ambiental, não a vigência do embargo.
        where_id = "seq_tad%3D" + seq if seq.isdigit() else "objectid%3D" + seq[4:]
        url = IBAMA + "/query?where=" + where_id + "&outFields=seq_tad,num_tad,uf,dat_embargo&f=geojson"
        yield record(
            "embargos",
            "IBAMA:" + seq,
            "IBAMA · PAMGIA",
            url,
            revisao=revision(p),
            termo=p["num_tad"],
            serie=p["serie_tad"],
            situacao=situation,
            situacao_url=proof.get("url"),
            situacao_consulta=proof.get("consulta"),
            ativo=int(situation != "desembargado"),
            data_evento=day(p["dat_embargo"]),
            uf=p["uf"],
            municipio=p["municipio"],
            area_ha=p["qtd_area_embargada"],
            tipo_documento=typ,
            cnpj=company,
            geometria=geometry if p["origem_geom"] == "Polígono" else None,
            longitude=p["num_longitude_tad"],
            latitude=p["num_latitude_tad"],
            alterado_na_fonte=day(p["dat_ult_alteracao"]),
        )
    if len(seen) != total["count"]:
        raise ValueError("Contagem divergente na camada de embargos")


def deter(db, batch, last):
    days = int(os.getenv("POLITICO_DETER_DIAS", "90"))
    since = date.today() - timedelta(days=days)
    if last and date.today().day != 1:
        since = min(date.today(), datetime.fromisoformat(last).date()) - timedelta(days=14)
    batch.snapshot("alertas_deter", since=since.isoformat())
    batch.version = "DETER-AMZ desde " + str(since)
    where = "uf IN (" + ",".join("'" + uf + "'" for uf in states()) + ")"
    town = os.getenv("POLITICO_MUNICIPIO")
    if town:
        if not re.fullmatch(r"[A-Za-zÀ-ÿ -]+", town):
            raise ValueError("Município inválido")
        where += f" AND municipality ILIKE '{town}'"
    for p, geometry, _ in wfs(
        INPE, "deter-amz:deter_amz", sortBy="gid", CQL_FILTER=f"{where} AND view_date >= '{since}'"
    ):
        batch.read += 1
        gid = p["gid"]
        if not re.fullmatch(r"[\w.-]+", gid):
            raise ValueError("Identificador DETER inválido")
        url = (
            INPE
            + "?service=WFS&version=2.0.0&request=GetFeature&typeNames=deter-amz:deter_amz&outputFormat=application/json&featureID=deter_amz."
            + gid
        )
        yield record(
            "alertas_deter",
            "DETER:" + gid,
            "INPE · DETER-AMZ",
            url,
            classe=p["classname"],
            data_evento=date.fromisoformat(p["view_date"]).isoformat(),
            uf=p["uf"],
            municipio=p["municipality"],
            geometria=geometry,
            area_ha=None if p["areamunkm"] is None else float(p["areamunkm"]) * 100,
        )


def parcels(uf, bounds):
    envelope = ",".join(map(str, bounds))
    layer = "sicar:sicar_imoveis_" + uf.lower()
    for p, g, _ in wfs(CAR, layer, sortBy="cod_imovel", bbox=envelope + ",EPSG:4326"):
        if p["status_imovel"] != "AT":
            continue
        code = p["cod_imovel"]
        if not re.fullmatch(r"[A-Z]{2}-\d{7}-[A-Fa-f0-9]{32}", code):
            raise ValueError("Código CAR inválido")
        url = (
            CAR
            + "?service=WFS&version=2.0.0&request=GetFeature&typeNames="
            + layer
            + "&CQL_FILTER=cod_imovel%3D%27"
            + code
            + "%27&outputFormat=application/json"
        )
        yield record(
            "imoveis", "CAR:" + code, "SICAR", url, codigo=code, uf=p["uf"], area_ha=p["area"], geometria=g
        )
    for p, g, _ in arcgis(
        SIGEF,
        "parcela_co,status,situacao_i",
        geometry=envelope,
        inSR=4326,
        geometryType="esriGeometryEnvelope",
        spatialRel="esriSpatialRelIntersects",
    ):
        if p["status"] == "CERTIFICADA" and p["situacao_i"] == "REGISTRADA":
            code = p["parcela_co"]
            if not re.fullmatch(r"[0-9a-fA-F-]{36}", code):
                raise ValueError("Parcela SIGEF inválida")
            url = SIGEF + "/query?where=parcela_co%3D%27" + code + "%27&outFields=parcela_co,status&f=geojson"
            yield record(
                "imoveis",
                "SIGEF:" + code,
                "INCRA · SIGEF via IBAMA",
                url,
                codigo=code,
                uf=None,
                area_ha=None,
                geometria=g,
            )


def cached_parcels(uf, geometry):
    # Reutiliza páginas completas durante uma semana civil, inclusive após interrupções.
    # Uma consulta incompleta nunca substitui a versão gravada.
    from src.politico_eleitoral import cached

    week = date.today().isocalendar()[:2]
    key = ["cadastros-v1", week, uf, geometry.bounds, CAR, SIGEF]

    def download(fp):
        for table, row in parcels(uf, geometry.bounds):
            fp.write((json.dumps([table, row], ensure_ascii=False) + "\n").encode())

    with cached(key, download).open(encoding="utf8") as fp:
        for line in fp:
            yield json.loads(line)


def imoveis(db, batch, last):
    batch.snapshot("imoveis", "cruzamentos", "titularidades")
    matched, emitted = set(), set()
    for table in ("embargos", "alertas_deter"):
        for event in rows(db, table, "tipo_documento='CNPJ'" if table == "embargos" else "1=1"):
            if not event["geometria"]:
                continue
            geometry = shape(event["geometria"])
            if geometry.is_empty or not geometry.is_valid or geometry.area <= 0:
                continue
            options = {}
            for _, parcel in cached_parcels(event["uf"], geometry):
                batch.read += 1
                if not parcel["geometria"]:
                    continue
                polygon = shape(parcel["geometria"])
                if not polygon.is_valid or not polygon.intersects(geometry):
                    continue
                if parcel["id"] not in emitted:
                    emitted.add(parcel["id"])
                    yield "imoveis", parcel
                if polygon.intersection(geometry).area > 0:
                    options.setdefault(parcel["fonte"], []).append((parcel, polygon.covers(geometry)))
            for candidates in options.values():
                # Só uma parcela por cadastro, cobrindo o polígono inteiro. Sem tolerância.
                if len(candidates) != 1 or not candidates[0][1]:
                    continue
                parcel = candidates[0][0]
                matched.add(parcel["id"])
                yield record(
                    "cruzamentos",
                    event["id"] + "|" + parcel["id"],
                    parcel["fonte"],
                    parcel["fonte_url"],
                    evento_id=event["id"],
                    imovel_id=parcel["id"],
                    metodo="covers_unico",
                    sobreposicao=1.0,
                    evento_hash=digest_geometry(event),
                    imovel_hash=digest_geometry(parcel),
                )
    owners = set()
    for doc in public_documents("proprietario_atual"):
        key = doc["imovel_id"]
        if key not in matched:
            continue
        if key in owners:
            raise ValueError("Titularidade ambígua")
        owners.add(key)
        cnpj = doc.get("cnpj")
        if doc["natureza"] == "PF":
            cnpj = None
        elif doc["natureza"] != "PJ" or not re.fullmatch(r"[A-Z0-9]{12}\d{2}", cnpj or ""):
            raise ValueError("Documento de titular inválido")
        acquired = doc.get("data_aquisicao")
        if acquired and date.fromisoformat(acquired) > date.fromisoformat(doc["consulta"]):
            raise ValueError("Aquisição posterior à consulta")
        yield record(
            "titularidades",
            key + "|" + (cnpj or "PF"),
            "Titularidade · documento público",
            doc["url"],
            imovel_id=key,
            cnpj=cnpj,
            tipo="PJ" if cnpj else "titular PF",
            data_aquisicao=acquired,
            consulta_documental=doc["consulta"],
            sha256=doc["sha256"],
            data_consulta=doc["consulta"],
        )


def digest_geometry(row):
    return digest(row["geometria"])


def prodes(db, batch, last):
    """Contexto anual, separado dos alertas. Não produz vínculos nem soma hectares."""
    year = int(os.environ["POLITICO_PRODES_ANO"])
    batch.version = f"PRODES Amazônia · {year}"
    batch.snapshot("prodes_anual")
    where = "state IN (" + ",".join("'" + uf + "'" for uf in states()) + f") AND year = {year}"
    layer = "prodes-amazon-nb:yearly_deforestation_biome"
    for p, g, _ in wfs(INPE, layer, sortBy="fid", CQL_FILTER=where):
        batch.read += 1
        if int(p["year"]) != year or not re.fullmatch(r"[0-9a-f-]{36}", p["uuid"]):
            raise ValueError("Recorte PRODES divergente")
        url = (
            INPE
            + "?service=WFS&version=2.0.0&request=GetFeature&typeNames="
            + layer
            + "&outputFormat=application/json&featureID=yearly_deforestation_biome."
            + p["uuid"]
        )
        yield record(
            "prodes_anual",
            p["uuid"],
            "INPE · PRODES",
            url,
            ano=year,
            uf=p["state"],
            classe=p["main_class"],
            data_evento=p["image_date"],
            geometria=g,
            area_ha=float(p["area_km"]) * 100 if p["area_km"] is not None else None,
        )
