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


def test_truncated_prodes_is_not_cached(monkeypatch, tmp_path):
    monkeypatch.setattr(deter_real, "CACHE_PATH", str(tmp_path / "deter.db"))
    payload = b'{"features": [], "numberMatched": "unknown", "totalFeatures": 10001}'
    monkeypatch.setattr(deter_real.urllib.request, "urlopen", lambda *_args, **_kwargs: io.BytesIO(payload))
    deter_real._init_cache()

    with pytest.raises(ingestion.IngestionUnavailable, match="Consulta WFS incompleta"):
        deter_real._load_source(ingestion.PRODES_SOURCE, "2024-12-01", use_cache=True)
    assert deter_real._load_from_cache(ingestion.PRODES_SOURCE, "2024-12-01") is None
