import pytest

from wad_reference import get_sprites


@pytest.fixture(scope="session")
def sprites(wad_lumps):
    return get_sprites(wad_lumps)


def test_sprite_frame_count(con, sprites):
    frame_rows, sprite_lumps = sprites

    expected = len(frame_rows)

    actual = con.execute(
        "SELECT COUNT(*) FROM sprite_frames"
    ).fetchone()[0]

    assert actual == expected


def test_sprite_frame_data(con, sprites):
    frame_rows, sprite_lumps = sprites

    expected = sorted(frame_rows.values())

    actual = con.execute(
        """
        SELECT
            sprite,
            frame,
            rotation,
            lump_name,
            flipped,
            width,
            height,
            left_offset,
            top_offset
        FROM sprite_frames
        ORDER BY sprite, frame, rotation
        """
    ).fetchall()

    assert actual == expected




def test_sprite_pixel_count(con, sprites):
    frame_rows, sprite_lumps = sprites

    expected = sum(
        sum(mask)
        for width, height, pixels, mask
        in sprite_lumps.values()
    )

    actual = con.execute(
        "SELECT COUNT(*) FROM sprite_pixels"
    ).fetchone()[0]

    assert actual == expected





def test_sprite_pixel_data(con, sprites):
    frame_rows, sprite_lumps = sprites

    reconstructed = {}

    for name, (width, height, pixels, mask) in sprite_lumps.items():
        reconstructed[name] = (
            width,
            height,
            bytearray(width * height),
            bytearray(width * height),
        )

    rows = con.execute(
        """
        SELECT
            lump_name,
            x,
            y,
            palette_index
        FROM sprite_pixels
        """
    ).fetchall()

    for name, x, y, palette_index in rows:
        assert name in reconstructed

        width, height, pixels, mask = reconstructed[name]

        assert 0 <= x < width
        assert 0 <= y < height

        offset = y * width + x

        assert mask[offset] == 0

        pixels[offset] = palette_index
        mask[offset] = 1

    actual = {
        name: (width, height, bytes(pixels), bytes(mask))
        for name, (width, height, pixels, mask)
        in reconstructed.items()
    }

    assert actual == sprite_lumps
