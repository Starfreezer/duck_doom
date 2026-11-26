import pytest
import duckdb
import subprocess
import sys

from pathlib import Path

from wad_reference import read_wad, get_map_lumps


ROOT = Path(__file__).resolve().parent

WAD_PATH = ROOT / "wad" / "DOOM1.WAD"
SCHEMA_PATH = ROOT / "sql" / "schema.sql"
GAME_DATA_PATH = ROOT / "sql" / "loader" / "game_data.sql"
LOADER_PATH = ROOT / "wad_loader.py"

DB_PATH = ROOT / "duck_doom_test.db"

def pytest_addoption(parser):
    parser.addoption(
        "--reuse-db",
        action="store_true",
        default=False,
        help="Reuse the existing test database if available",
    )


@pytest.fixture(scope="session")
def wad_path():
    assert WAD_PATH.is_file(), f"WAD not found: {WAD_PATH}"
    return WAD_PATH

@pytest.fixture(scope="session")
def db_path(request, wad_path):
    db = DB_PATH

    reuse_db = request.config.getoption("--reuse-db")

    if reuse_db and db.is_file():
        print(f"\nReusing existing database: {db}")
        return db

    if db.exists():
        db.unlink()

    print(f"\nBuilding test database: {db}")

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




@pytest.fixture(scope="session")
def wad_lumps(wad_path):
    return read_wad(wad_path)


@pytest.fixture(scope="session")
def map_lumps(wad_lumps):
    return get_map_lumps(wad_lumps, "E1M1")
