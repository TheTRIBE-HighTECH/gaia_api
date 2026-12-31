"""Confere as referências vetoriais do manifesto Prithvi com o WFS ou cache local.

O Sentinel-2 é verificado separadamente por train_prithvi ao carregar os recortes.
A cache conserva só geometria, identificador e campos necessários à auditoria.
"""

import argparse
import json
from collections import Counter
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

import requests
from shapely import STRtree
from shapely.geometry import Point, shape

from src.train_prithvi import MANIFEST, split

INPE = "https://terrabrasilis.dpi.inpe.br/geoserver/ows"
SIPAM = "https://panorama.sipam.gov.br/geoserver/ows"
DETER = "deter-amz:deter_amz"
PRODES = "prodes-amazon-nb:yearly_deforestation_biome"
GARIMPO = "painel_do_garimpo:tb_alerta_garimpo"
FIELDS = {
    DETER: ("uf", "classname", "view_date", "areamunkm"),
    PRODES: ("state", "main_class", "year", "image_date", "area_km", "def_cloud"),
    GARIMPO: (
        "uf",
        "dt_dataimg",
        "area_ha",
        "id_st_validacao",
        "id_st_revisao",
        "dt_validacao",
        "dt_revisao",
    ),
}


def queries(year):
    """Reproduz os recortes originais, inclusive a seleção de qualidade local de 2024."""
    season = f">= '{year}-05-01' AND {{}} < '{year}-09-01'"
    annual = f">= '{year}-01-01' AND {{}} < '{year + 1}-01-01'"
    validation = " AND id_st_validacao=1 AND id_st_revisao=1" if year == 2023 else ""
    return {
        "desmatamento": (
            f"pro{year % 100}.json",
            PRODES,
            4800 if year == 2023 else 4500,
            f"year={year} AND area_km>0.35 AND def_cloud=0 AND image_date "
            + season.format("image_date"),
        ),
        "degradacao": (
            f"deg{year % 100}.json",
            DETER,
            3500,
            "classname='DEGRADACAO' AND areamunkm>0.35 AND view_date "
            + season.format("view_date"),
        ),
        "garimpo": (
            f"min{year % 100}.json",
            DETER,
            3000,
            "classname='MINERACAO' AND view_date " + annual.format("view_date"),
        ),
        "sipam": (
            f"gar{year % 100}full.json",
            GARIMPO,
            3000,
            "dt_dataimg "
            + annual.format("dt_dataimg")
            + " AND area_ha >= 1"
            + validation,
        ),
    }


def load(cache, query, offline):
    filename, layer, limit, cql = query
    path = cache / filename
    if offline:
        doc = json.loads(path.read_text(encoding="utf-8"))
    else:
        response = requests.get(
            SIPAM if layer == GARIMPO else INPE,
            params={
                "service": "WFS",
                "version": "2.0.0",
                "request": "GetFeature",
                "typeNames": layer,
                "outputFormat": "application/json",
                "count": limit,
                "CQL_FILTER": cql,
                "srsName": "EPSG:4326",
            },
            timeout=(10, 90),
        )
        response.raise_for_status()
        doc = response.json()
    features = doc["features"]
    if (
        doc["type"] != "FeatureCollection"
        or not features
        or doc["numberMatched"] != len(features)
        or doc["numberReturned"] != len(features)
        or doc["crs"]["properties"]["name"]
        not in ("urn:ogc:def:crs:EPSG::4326", "EPSG:4326")
    ):
        raise ValueError(f"{filename} com resposta incompleta ou CRS inválido.")

    # IDs DETER podem reaparecer em consultas de anos diferentes.
    index = {}
    clean = []
    for f in features:
        key = f["id"]
        if key in index or not key.startswith(layer.split(":")[1] + "."):
            raise ValueError(
                f"{filename} com identificador duplicado ou de outra camada."
            )
        props = {k: f["properties"][k] for k in FIELDS[layer]}
        geom = shape(f["geometry"])
        index[key] = (geom, props)
        if not offline:
            clean.append(
                {
                    "type": "Feature",
                    "id": key,
                    "geometry": f["geometry"],
                    "properties": props,
                }
            )
    if not offline:
        # Evita gravar observações, usuários e identificadores de revisores do WFS.
        cache.mkdir(parents=True, exist_ok=True)
        result = {k: doc[k] for k in ("type", "crs", "numberMatched", "numberReturned")}
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=cache, delete=False
        ) as tmp:
            json.dump({**result, "features": clean}, tmp, allow_nan=False)
        Path(tmp.name).replace(path)
    return index


def _polygon(index, key, point):
    if key not in index:
        raise ValueError("ID ausente na consulta da classe e do ano.")
    geom, props = index[key]
    if (
        geom.geom_type not in ("Polygon", "MultiPolygon")
        or not geom.is_valid
        or geom.area <= 0
        or not geom.contains(point)
    ):
        raise ValueError("Geometria inválida ou ponto fora do polígono.")
    return geom, props


def check(row, sources, trees):
    label = row["classe"]
    day = date.fromisoformat(row["data"])
    point = Point(row["lon"], row["lat"])
    geom, p = _polygon(sources[label], row["id"], point)
    if (
        row["uf"] not in {"PA", "MT", "RO", "AM", "AP", "RR", "AC"}
        or not 3 <= day.month <= 9
    ):
        raise ValueError("UF ou mês fora da coleta.")
    if label == "desmatamento":
        valid = (
            p["main_class"] == "DESMATAMENTO"
            and p["year"] == day.year
            and p["image_date"] == row["data"]
            and p["state"] == row["uf"]
            and p["def_cloud"] == 0
            and p["area_km"] > 0.35
            and 5 <= day.month <= 8
        )
    else:
        valid = (
            p["view_date"] == row["data"]
            and p["uf"] == row["uf"]
            and (
                p["classname"] == "MINERACAO"
                if label == "garimpo"
                else p["classname"] == "DEGRADACAO"
                and p["areamunkm"] > 0.35
                and 5 <= day.month <= 8
            )
        )
    if not valid:
        raise ValueError("Classe, data, UF ou qualidade diverge do INPE.")
    if label != "garimpo":
        if any(row.get(k) is not None for k in ("sipam", "data_sipam", "intersecao")):
            raise ValueError("Referência Censipam em outra classe.")
        if any(
            tree.query(geom, predicate="intersects").size
            for name, tree in trees.items()
            if name != label
        ):
            raise ValueError("Interseção com outra classe da coleta.")
        return

    other, q = _polygon(sources["sipam"], row["sipam"], point)
    if not (
        q["dt_dataimg"][:10] == row["data_sipam"]
        and q["uf"] == row["uf"]
        and q["area_ha"] >= 1
        and q["id_st_validacao"] == q["id_st_revisao"] == 1
        and q["dt_validacao"]
        and q["dt_revisao"]
    ):
        raise ValueError("Data, UF ou qualidade diverge do Censipam.")
    # Mesma razão planar da seleção em EPSG:4326. Não representa área em hectares.
    overlap = geom.intersection(other).area / min(geom.area, other.area)
    if overlap < 0.25 or round(overlap, 5) != row["intersecao"]:
        raise ValueError("Sobreposição DETER/Censipam divergente.")


def audit(rows, cache, offline=False):
    # Datas das duas referências, janela de 90 dias, cena, classes e duplicatas.
    split(rows)
    summary = {}
    for year in (2023, 2024):
        sources = {
            name: load(cache, query, offline) for name, query in queries(year).items()
        }
        trees = {
            name: STRtree([geom for geom, _ in index.values() if geom.is_valid])
            for name, index in sources.items()
        }
        counts = Counter()
        for number, row in enumerate(rows, 1):
            if date.fromisoformat(row["data"]).year == year:
                try:
                    check(row, sources, trees)
                except ValueError as exc:
                    raise ValueError(f"Amostra {number} de {year}. {exc}") from exc
                counts[row["classe"]] += 1
        summary[year] = dict(counts)
    return {"amostras_verificadas": len(rows), "por_ano": summary}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--manifesto", type=Path, default=MANIFEST)
    cli.add_argument("--cache", type=Path, default=Path("data/referencias-prithvi"))
    cli.add_argument(
        "--offline", action="store_true", help="Ler somente os oito arquivos do cache."
    )
    args = cli.parse_args()
    try:
        manifest = json.loads(args.manifesto.read_text(encoding="utf-8"))
        print(json.dumps(audit(manifest, args.cache, args.offline), indent=2))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        cli.error(str(exc))
