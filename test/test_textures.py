import pytest
from wad_reference import get_flats
from wad_reference import get_flats, get_wall_textures


# FLATS
def test_flat_count(con, wad_lumps):
    flat_rows = get_flats(wad_lumps)

    expected = len(flat_rows)

    actual = con.execute(
        """
        SELECT COUNT(DISTINCT name)
        FROM flat_texture_rows
        """
    ).fetchone()[0]

    assert actual == expected


def test_flat_row_count(con, wad_lumps):
    flat_rows = get_flats(wad_lumps)

    expected = len(flat_rows) * 64

    actual = con.execute(
        "SELECT COUNT(*) FROM flat_texture_rows"
    ).fetchone()[0]

    assert actual == expected



def test_flat_row_dimensions(con):
    actual = con.execute(
        """
        SELECT COUNT(*)
        FROM flat_texture_rows
        WHERE palette_indices IS NULL
           OR len(palette_indices) != 64
           OR row NOT BETWEEN 0 AND 63
        """
    ).fetchone()[0]

    assert actual == 0


def test_flat_data(con, wad_lumps):
    flat_rows = get_flats(wad_lumps)

    expected = dict(flat_rows)

    rows = con.execute(
        """
        SELECT name, row, palette_indices
        FROM flat_texture_rows
        ORDER BY name, row
        """
    ).fetchall()

    reconstructed = {}

    for name, row, palette_indices in rows:
        if name not in reconstructed:
            reconstructed[name] = bytearray()

        reconstructed[name].extend(palette_indices)

    actual = {
        name: bytes(data)
        for name, data in reconstructed.items()
    }

    assert actual == expected


# Walls
# Compute them only once each session to save on time
@pytest.fixture(scope="session")
def wall_textures(wad_lumps):
    return get_wall_textures(wad_lumps)



def test_wall_texture_count(con, wall_textures):
    expected = len(wall_textures)

    actual = con.execute(
        """
        SELECT COUNT(DISTINCT name)
        FROM wall_texture_columns
        """
    ).fetchone()[0]

    assert actual == expected



def test_wall_column_count(con, wall_textures):
    expected = sum(
        w for name, w, h, tex in wall_textures
    )

    actual = con.execute(
        "SELECT COUNT(*) FROM wall_texture_columns"
    ).fetchone()[0]

    assert actual == expected


def test_wall_column_dimensions(con):
    actual = con.execute(
        """
        SELECT COUNT(*)
        FROM wall_texture_columns
        WHERE palette_indices IS NULL
           OR len(palette_indices) != height
           OR col NOT BETWEEN 0 AND width - 1
        """
    ).fetchone()[0]

    assert actual == 0


def test_wall_texture_data(con, wall_textures):
    expected = {
        name: (w, h, tex)
        for name, w, h, tex in wall_textures
    }

    rows = con.execute(
        """
        SELECT name, width, height, col, palette_indices
        FROM wall_texture_columns
        ORDER BY name, col
        """
    ).fetchall()

    reconstructed = {}

    for name, w, h, col, palette_indices in rows:

        if name not in reconstructed:
            reconstructed[name] = (
                w, h, bytearray(w * h)
            )

        expected_w, expected_h, tex = reconstructed[name]

        assert w == expected_w
        assert h == expected_h
        assert len(palette_indices) == h

        for row, palette_index in enumerate(palette_indices):
            tex[row * w + col] = palette_index

    actual = {
        name: (w, h, bytes(tex))
        for name, (w, h, tex) in reconstructed.items()
    }

    assert actual == expected
