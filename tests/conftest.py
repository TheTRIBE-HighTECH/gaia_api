import sys, os, pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC  = os.path.join(ROOT, "src")
for p in (ROOT, SRC):
    if p not in sys.path: sys.path.insert(0, p)

os.environ["ENV"] = "local"

@pytest.fixture(scope="session")
def test_db_path(tmp_path_factory):
    return str(tmp_path_factory.mktemp("db") / "test.db")

@pytest.fixture(scope="session", autouse=True)
def patch_db(test_db_path):
    os.environ["SQLITE_PATH"] = test_db_path
    import importlib
    import src.database as db_mod
    importlib.reload(db_mod)
    import src.ingestion as ing; ing.db = db_mod.db
    import src.analysis  as ana; ana.db = db_mod.db
    yield db_mod.db
