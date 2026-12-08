from pathlib import Path

from test_renderer_inputs import renderer_con


ROOT = Path(__file__).resolve().parents[1]

PREVIEW_SQL = (
    ROOT / "sql" / "wall_preview.sql"
).read_text(encoding="utf-8")



def test_wall_preview_framebuffer(renderer_con):
    setup = """
    WITH render_settings AS (
        SELECT
            3 AS screen_w,
            2 AS screen_h
    ),

    colored (
        x, y, depth, light_index,
        palette_index, stable_id
    ) AS (
        VALUES
            -- Nearest fragment wins.
            (0, 0, 9.0, 12, 1, 100),
            (0, 0, 4.0, 12, 2, 900),

            -- Equal depth: smaller stable ID wins.
            (1, 0, 4.0, 12, 1, 801),
            (1, 0, 4.0, 12, 2, 800),

            -- Palette index zero is a valid color.
            (2, 0, 8.0, 0, 0, 800),

            -- Invulnerability colormap.
            (0, 1, 5.0, 32, 1, 900),

            -- Missing colormap entry.
            (1, 1, 5.0, 12, 99, 900)

            -- No fragment at (2, 1).
    ),

    colormap_rgb (
        pal, level, palette_index, rgb
    ) AS (
        VALUES
            (0, 12, 1, unhex('AABBCC')),
            (0, 12, 2, unhex('0080FF')),
            (0,  0, 0, unhex('112233')),
            (0, 32, 1, unhex('FF0100')),

            -- A different palette should not be used.
            (1, 12, 2, unhex('FFFFFF'))
    )
    """

    actual = renderer_con.execute(
        setup + PREVIEW_SQL
    ).fetchone()[0]

    expected = bytes.fromhex(
        "0080FF 0080FF 112233 "
        "FF0100 000000 000000"
    )

    assert isinstance(actual, bytes)
    assert len(actual) == 3 * 2 * 3
    assert actual == expected

def test_wall_preview_empty(renderer_con):
    setup = """
    WITH render_settings AS (
        SELECT
            320 AS screen_w,
            168 AS screen_h
    ),

    colored AS (
        SELECT
            0 AS x,
            0 AS y,
            1.0::DOUBLE AS depth,
            0 AS light_index,
            0 AS palette_index,
            0::BIGINT AS stable_id
        WHERE FALSE
    ),

    colormap_rgb AS (
        SELECT
            0 AS pal,
            0 AS level,
            0 AS palette_index,
            unhex('000000') AS rgb
        WHERE FALSE
    )
    """

    actual = renderer_con.execute(
        setup + PREVIEW_SQL
    ).fetchone()[0]

    assert len(actual) == 320 * 168 * 3
    assert actual == bytes(320 * 168 * 3)
