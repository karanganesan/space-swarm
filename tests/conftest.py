import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture
def catalog():
    return json.loads((ROOT / "spacerace-docs" / "catalog.json").read_text())


@pytest.fixture
def snapshot():
    s = json.loads((ROOT / "tests" / "fixture_telemetry_t0.json").read_text())
    s.pop("team", None)
    return s


@pytest.fixture
def db(tmp_path):
    from groundseg.db import GroundDB
    d = GroundDB(tmp_path / "t.sqlite3")
    yield d
    d.close()


@pytest.fixture
def cfg(tmp_path):
    from groundseg.config import Config
    return Config(token="sr-test", base_url="http://127.0.0.1:1", db_path=tmp_path / "t.sqlite3",
                  docs_dir=ROOT / "spacerace-docs")
