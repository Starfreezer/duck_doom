from wad_reference import get_flats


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
