"""Auditoria WFS sem rede. Coordenadas e atributos sintéticos."""

import json
from unittest.mock import Mock

import pytest
from shapely.geometry import box, mapping

from src import prithvi_referencias as refs


@pytest.fixture
def mining():
    row = {
        "classe": "garimpo",
        "id": "deter_amz.1",
        "sipam": "tb_alerta_garimpo.2",
        "data": "2024-06-01",
        "data_sipam": "2024-06-03",
        "intersecao": 0.5,
        "uf": "PA",
        "lat": -6.5,
        "lon": -54.25,
    }
    p = {
        "view_date": row["data"],
        "uf": "PA",
        "classname": "MINERACAO",
        "areamunkm": 0.02,
    }
    q = {
        "dt_dataimg": "2024-06-03Z",
        "uf": "PA",
        "area_ha": 2,
        "id_st_validacao": 1,
        "id_st_revisao": 1,
        "dt_validacao": "2024-06-04",
        "dt_revisao": "2024-06-06",
    }
    return row, {
        "garimpo": {row["id"]: (box(-55, -7, -54, -6), p)},
        "sipam": {row["sipam"]: (box(-54.5, -7, -53.5, -6), q)},
    }


def test_wfs_cache_omits_unneeded_attributes_and_rejects_incomplete_pages(
    tmp_path, monkeypatch, mining
):
    row, sources = mining
    geom, props = sources["sipam"][row["sipam"]]
    doc = {
        "type": "FeatureCollection",
        "crs": {"properties": {"name": "EPSG:4326"}},
        "numberMatched": 1,
        "numberReturned": 1,
        "features": [
            {
                "id": row["sipam"],
                "geometry": mapping(geom),
                "properties": {**props, "obs": "privado", "user_insert": "privado"},
            }
        ],
    }
    get = Mock()
    get.return_value.json.return_value = doc
    monkeypatch.setattr(refs.requests, "get", get)
    query = refs.queries(2024)["sipam"]
    sources["sipam"] = refs.load(tmp_path, query, offline=False)
    assert get.call_args.args == (refs.SIPAM,)
    assert "2024-01-01" in get.call_args.kwargs["params"]["CQL_FILTER"]
    path = tmp_path / query[0]
    assert "privado" not in path.read_text()
    sources["sipam"] = refs.load(tmp_path, query, offline=True)
    refs.check(row, sources, {})
    assert get.call_count == 1
    path.write_text(json.dumps({**doc, "numberMatched": 2}))
    with pytest.raises(ValueError, match="incompleta"):
        refs.load(tmp_path, query, offline=True)


@pytest.mark.parametrize(
    "change",
    [
        {"lon": -54.75},
        {"intersecao": 0.75},
        {"id": "deter_amz.2"},
        {"data": "2023-06-01"},
        {"data_sipam": "2024-06-02"},
        {"uf": "AM"},
    ],
)
def test_mining_requires_both_references(mining, change):
    row, sources = mining
    with pytest.raises(ValueError):
        refs.check({**row, **change}, sources, {})


def test_mining_requires_reviewed_geometry(mining):
    row, sources = mining
    sources["sipam"][row["sipam"]][1]["id_st_revisao"] = 2
    with pytest.raises(ValueError, match="Censipam"):
        refs.check(row, sources, {})


@pytest.mark.parametrize(
    "change",
    [{"def_cloud": 1}, {"year": 2024}, {"main_class": "RESIDUO"}, {"area_km": 0.35}],
)
def test_prodes_rejects_divergent_metadata(change):
    row = {
        "classe": "desmatamento",
        "id": "yearly_deforestation_biome.1",
        "data": "2023-07-01",
        "uf": "PA",
        "lat": -6.5,
        "lon": -54.25,
    }
    props = {
        "image_date": row["data"],
        "year": 2023,
        "state": "PA",
        "main_class": "DESMATAMENTO",
        "area_km": 0.5,
        "def_cloud": 0,
    }
    sources = {"desmatamento": {row["id"]: (box(-55, -7, -54, -6), props)}}
    refs.check(row, sources, {})
    props.update(change)
    with pytest.raises(ValueError, match="INPE"):
        refs.check(row, sources, {})
