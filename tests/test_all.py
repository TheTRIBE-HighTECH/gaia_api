"""tests/test_all.py — Suite de testes"""
import pytest, numpy as np

class TestFractalEngine:
    def test_generate(self):
        from src.fractal_engine import generate_prodes_series
        s = generate_prodes_series(60, H_target=0.7)
        assert len(s) == 60 and s.min() > 0

    def test_hurst_range(self):
        from src.fractal_engine import hurst_rs
        H = hurst_rs(np.random.default_rng(42).standard_normal(200).cumsum())
        assert 0 < H < 1

    def test_gaussianity_bool(self):
        from src.fractal_engine import test_gaussianity
        r = test_gaussianity(np.random.default_rng(1).standard_normal(200))
        assert type(r["is_gaussian"]) is bool

    def test_arfima_no_nan(self):
        from src.fractal_engine import arfima_predict, generate_prodes_series
        p = arfima_predict(generate_prodes_series(80).values, 6, 0.65)
        assert not np.any(np.isnan(p) | np.isinf(p))

class TestIngestion:
    def test_count(self):
        from src.ingestion import generate_sandbox_alerts
        assert len(generate_sandbox_alerts(n=50)) == 50

    def test_fields(self):
        from src.ingestion import generate_sandbox_alerts
        req = {"id","alert_date","lon","lat","area_ha","risk_score","nivel_risco","hash_integridade"}
        for a in generate_sandbox_alerts(n=5):
            assert req.issubset(a.keys())

    def test_coords_bbox(self):
        from src.ingestion import generate_sandbox_alerts
        for a in generate_sandbox_alerts(n=50):
            assert -75 <= a["lon"] <= -44
            assert -18 <= a["lat"] <= 5

    def test_check_ti(self):
        from src.ingestion import _check_ti
        assert _check_ti(-53.0, -6.0) == "Kayapó"
        assert _check_ti(-35.0, -10.0) is None

class TestAnalysis:
    def test_keys(self):
        from src.ingestion import generate_sandbox_alerts
        from src.analysis import analyze
        r = analyze(generate_sandbox_alerts(n=100))
        for k in ("resumo","ti_violations","uc_violations","criticos","sazonalidade"):
            assert k in r

    def test_empty(self):
        from src.analysis import analyze
        assert "error" in analyze([])

    def test_hash_deterministic(self):
        from src.ingestion import generate_sandbox_alerts
        from src.analysis import analyze
        a = generate_sandbox_alerts(n=50)
        assert analyze(a)["resumo"]["dataset_hash"] == analyze(a)["resumo"]["dataset_hash"]

class TestDatabase:
    def test_init(self, patch_db): assert patch_db is not None

    def test_insert(self, patch_db):
        from src.ingestion import generate_sandbox_alerts
        n = patch_db.bulk_insert_alerts(generate_sandbox_alerts(n=10, seed=1))
        assert n == 10

    def test_summary(self, patch_db):
        assert isinstance(patch_db.get_alerts_summary(days=365), dict)

class TestGaiaFusion:
    def test_fallback_fires(self):
        from src.gaia_fusion import FIRMSDataSource
        imgs = FIRMSDataSource()._fallback_fires(
            {"name":"Amazônia","bounds":{"north":5,"south":-12,"east":-50,"west":-75}})
        assert len(imgs) > 0
        assert all(i.fire_detected for i in imgs)

    def test_fused_alert_json_safe(self):
        from src.gaia_fusion import FusedAlert
        a = FusedAlert(id="t1",timestamp="2024-01-01",alert_type="fire",
                       region="amazon",lat=-3.5,lon=-62.5,area_km2=10,
                       confidence=0.9,satellites_involved=["firms_viirs"])
        import json
        j = json.dumps(a.to_dict())
        assert "fire" in j

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
