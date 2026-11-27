import subprocess
import sys
import duckdb

from conftest import (
    ROOT,
    SCHEMA_PATH,
    GAME_DATA_PATH,
    LOADER_PATH,
)


IMPORT_TABLES = (
    # Raw map data
    "vertexes",
    "sectors",
    "sidedefs",
    "linedefs",
    "things",
    "segs",
    "ssectors",
    "nodes",
    "node_children",
    "reject_lumps",
    "blockmaps",

    # Graphical assets
    "flat_texture_rows",
    "wall_texture_columns",
    "colormap_rgb",
    "sprite_frames",
    "sprite_pixels",
    "ui_patches",
    "ui_patch_pixels",

    # Audio assets
    "sound_assets",
    "music_assets",
    "map_music",

    # Materialized tables
    "render_segs",
    "render_things",
    "sector_sound_origins",
    "sector_adjacency",
    "linedef_geom",
    "node_path_steps",
    "ui_hud_pixels",
    "ui_static_pixels",
)


def initialize_database(db):
    con = duckdb.connect(str(db))

    try:
        con.execute(
            SCHEMA_PATH.read_text(encoding="utf-8")
        )

        con.execute(
            GAME_DATA_PATH.read_text(encoding="utf-8")
        )

    finally:
        con.close()


def run_loader(db, wad_path):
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


def snapshot_database(con):
    snapshot = {}

    for table in IMPORT_TABLES:
        snapshot[table] = con.execute(
            f"SELECT * FROM {table} ORDER BY ALL"
        ).fetchall()

    return snapshot


def test_reimport(tmp_path, wad_path):
    db = tmp_path / "reimport_test.db"

    initialize_database(db)

    # First import
    run_loader(db, wad_path)

    con = duckdb.connect(str(db))

    try:
        before = snapshot_database(con)

        maps_before = con.execute(
            """
            SELECT map_id, name, sky_texture
            FROM maps
            ORDER BY map_id
            """
        ).fetchall()

        assert len(maps_before) == 1
        assert maps_before[0][1] == "E1M1"

        wad_id_before = con.execute(
            "SELECT wad_id FROM maps"
        ).fetchone()[0]

        # Deliberately modify some imported data.
        assert before["things"]

        con.execute(
            "UPDATE things SET x = x + 1"
        )

    finally:
        con.close()

    # Second import
    run_loader(db, wad_path)

    con = duckdb.connect(str(db), read_only=True)

    try:
        # The map must retain its identity.
        maps_after = con.execute(
            """
            SELECT map_id, name, sky_texture
            FROM maps
            ORDER BY map_id
            """
        ).fetchall()

        assert maps_after == maps_before

        # The map must reference the new WAD record.
        wad_id_after = con.execute(
            "SELECT wad_id FROM maps"
        ).fetchone()[0]

        assert wad_id_after != wad_id_before

        wad_count = con.execute(
            "SELECT COUNT(*) FROM wads"
        ).fetchone()[0]

        assert wad_count == 2

        # All imported and derived data must be restored.
        for table in IMPORT_TABLES:
            actual = con.execute(
                f"SELECT * FROM {table} ORDER BY ALL"
            ).fetchall()

            expected = before[table]

            assert len(actual) == len(expected), (
                f"Row count changed in {table}"
            )

            assert actual == expected, (
                f"Data changed in {table}"
            )

    finally:
        con.close()
