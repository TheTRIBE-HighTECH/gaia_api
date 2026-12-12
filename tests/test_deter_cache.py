import io
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from src import deter_real, ingestion


@pytest.mark.parametrize("truncated_day", [False, True])
def test_deter_history_caches_only_complete_disjoint_date_ranges(monkeypatch, tmp_path, truncated_day):
    monkeypatch.setattr(deter_real, "CACHE_PATH", str(tmp_path / "deter.db"))
    deter_real._init_cache()
    today = datetime.now(timezone.utc).date()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)
    filters = []
    windows = [
        f"view_date >= '{yesterday}' AND view_date < '{tomorrow}'",
        f"view_date >= '{yesterday}' AND view_date < '{today}'",
        f"view_date >= '{today}' AND view_date < '{tomorrow}'",
    ]

    def open_wfs(request, timeout):
        query = parse_qs(urlparse(request.full_url).query)["CQL_FILTER"][0]
        filters.append(query)
        day = today if query == windows[2] else yesterday
        partial = query == windows[0] or (truncated_day and day == today)
        feature = {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [-53.0, -6.0]},
            "properties": {"gid": str(day), "view_date": day.isoformat(), "area_ha": 5},
        }
        return io.BytesIO(json.dumps({
            "features": [feature], "totalFeatures": "2" if partial else "1",
        }).encode())

    monkeypatch.setattr(deter_real.urllib.request, "urlopen", open_wfs)
    cutoff = yesterday.isoformat()
    if truncated_day:
        with pytest.raises(ingestion.IngestionUnavailable, match="Consulta DETER incompleta"):
            deter_real._load_source(ingestion.DETER_SOURCE, cutoff, use_cache=True)
        assert deter_real._load_from_cache(ingestion.DETER_SOURCE, cutoff) is None
    else:
        alerts = deter_real._load_source(ingestion.DETER_SOURCE, cutoff, use_cache=True)
        assert [alert["alert_date"] for alert in alerts] == [str(yesterday), str(today)]
        cached = deter_real._load_source(ingestion.DETER_SOURCE, cutoff, use_cache=True)
        assert [alert["id"] for alert in cached] == [alert["id"] for alert in alerts]
    assert filters == windows


@pytest.mark.parametrize("failure", [None, "empty", "duplicate", "changed_total", "timeout"])
def test_prodes_paginates_by_uuid_and_only_caches_complete_years(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(deter_real, "CACHE_PATH", str(tmp_path / "deter.db"))
    monkeypatch.setattr(deter_real, "PRODES_PAGE_SIZE", 2)
    uuids = [f"00000000-0000-0000-0000-{value:012d}" for value in (1, 2, 3)]
    queries = []
    counts = []

    def feature(uuid, *, collapsed=False):
        ring = [[-53, -6], [-52.99, -6], [-52.99, -5.99], [-53, -6]]
        if collapsed:
            ring = [[-53, -6]] * 4
        return {
            "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": {"fid": 1, "uuid": uuid, "year": 2025, "area_km": 0.012345},
        }

    def open_wfs(request, timeout):
        params = parse_qs(urlparse(request.full_url).query)
        assert params["version"] == ["2.0.0"]
        assert params["startIndex"] == ["0"]
        queries.append(params["CQL_FILTER"][0])
        counts.append(int(params["count"][0]))
        if len(queries) == 1:
            features = [feature(uuids[0]), feature(uuids[1])]
            matched = 3
        elif failure == "timeout" and len(queries) == 2:
            raise TimeoutError("WFS demorou a responder")
        else:
            features = [feature(uuids[1] if failure == "duplicate" else uuids[2], collapsed=True)]
            if failure == "empty":
                features = []
            matched = 2 if failure == "changed_total" else 1
        return io.BytesIO(json.dumps({
            "features": features, "numberMatched": matched, "numberReturned": len(features),
        }).encode())

    monkeypatch.setattr(deter_real.urllib.request, "urlopen", open_wfs)
    if failure and failure != "timeout":
        with pytest.raises(ingestion.IngestionUnavailable, match="Consulta PRODES incompleta"):
            deter_real.load_prodes_history(2025, 2025)
        assert deter_real._load_from_cache(
            ingestion.PRODES_SOURCE, "2025-01-01", cache_key=f"{ingestion.PRODES_SOURCE}:2025",
        ) is None
    else:
        for records in (deter_real.load_prodes_history(2025, 2025), deter_real.load_prodes_history(2025, 2025)):
            assert [alert["id"] for alert in records] == uuids
            assert all(alert["area_ha"] == pytest.approx(1.2345) for alert in records)
            assert records[-1]["metodo_overlap"] == "indisponivel_sem_superficie"
            assert records[-1]["overlap_ti"] is None
        assert deter_real.status_cache()["total_alertas"] == 0
    first = "year = 2025 AND uuid >= '00000000-0000-0000-0000-000000000000'"
    second = f"year = 2025 AND uuid > '{uuids[1]}'"
    assert queries == ([first, second, second] if failure == "timeout" else [first, second])
    assert counts == ([2, 2, 1] if failure == "timeout" else [2, 2])
