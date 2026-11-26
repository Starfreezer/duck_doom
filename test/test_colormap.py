from wad_reference import get_palettes, get_colormap


def test_palette_count(con, wad_lumps):
    palettes = get_palettes(wad_lumps)

    expected = len(palettes)

    actual = con.execute(
        "SELECT COUNT(DISTINCT pal) FROM colormap_rgb"
    ).fetchone()[0]

    assert actual == expected

def test_colormap_level_count(con, wad_lumps):
    colormap = get_colormap(wad_lumps)

    expected = len(colormap)

    actual = con.execute(
        "SELECT COUNT(DISTINCT level) FROM colormap_rgb"
    ).fetchone()[0]

    assert actual == expected


def test_colormap_row_count(con, wad_lumps):
    palettes = get_palettes(wad_lumps)
    colormap = get_colormap(wad_lumps)

    expected = len(palettes) * len(colormap) * 256

    actual = con.execute(
        "SELECT COUNT(*) FROM colormap_rgb"
    ).fetchone()[0]

    assert actual == expected


def test_colormap_data(con, wad_lumps):
    palettes = get_palettes(wad_lumps)
    colormap = get_colormap(wad_lumps)

    expected = []

    for pal, palette in enumerate(palettes):
        for level, mapping in enumerate(colormap):
            for source in range(256):

                mapped = mapping[source]
                r, g, b = palette[mapped]

                expected.append((
                    pal, level, source, mapped,
                    r, g, b, bytes((r, g, b))
                ))

    actual = con.execute(
        """
        SELECT
            pal,
            level,
            palette_index,
            mapped_index,
            r,
            g,
            b,
            rgb
        FROM colormap_rgb
        ORDER BY pal, level, palette_index
        """
    ).fetchall()

    assert actual == expected
