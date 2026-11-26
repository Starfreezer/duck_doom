import pytest
import duckdb
import subprocess
import sys

from pathlib import Path


ROOT = Path(__file__).resolve().parent

WAD_PATH = ROOT / "wad" / "DOOM1.WAD"
SCHEMA_PATH = ROOT / "sql" / "schema.sql"
GAME_DATA_PATH = ROOT / "sql" / "loader" / "game_data.sql"
LOADER_PATH = ROOT / "wad_loader.py"


@pytest.fixture(scope="session")
def wad_path():
    assert WAD_PATH.is_file(), f"WAD not found: {WAD_PATH}"
    return WAD_PATH


@pytest.fixture(scope="session")
def db_path(tmp_path_factory, wad_path):
    db = tmp_path_factory.mktemp("doomdb") / "test.db"

    # Initialize database
    con = duckdb.connect(str(db))

    try:
        con.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
        con.execute(GAME_DATA_PATH.read_text(encoding="utf-8"))
    finally:
        con.close()

    # Run WAD loader
    subprocess.run(
        [
            sys.executable,
            str(LOADER_PATH),
            str(wad_path),
            "E1M1",
            "--db",
            str(db),
        ],
        cwd=ROOT,
        check=True,
    )

    return db


@pytest.fixture
def con(db_path):
    connection = duckdb.connect(str(db_path), read_only=True)

    try:
        yield connection
    finally:
        connection.close()
