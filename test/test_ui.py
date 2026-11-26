import pytest

from wad_reference import get_ui_patches
from wad_loader import UI_PATCH_NAMES


@pytest.fixture(scope="session")
def ui_patches(wad_lumps):
    return get_ui_patches(wad_lumps, UI_PATCH_NAMES)




def test_ui_patch_count(con, ui_patches):
    expected = len(ui_patches)

    actual = con.execute(
        "SELECT COUNT(*) FROM ui_patches"
    ).fetchone()[0]

    assert actual == expected



def test_ui_patch_data(con, ui_patches):
    expected = sorted(ui_patches)

    actual = con.execute(
        """
        SELECT
            name,
            width,
            height,
            left_offset,
            top_offset,
            pixels,
            mask
        FROM ui_patches
        ORDER BY name
        """
    ).fetchall()

    assert actual == expected


def test_ui_pixel_count(con, ui_patches):
    expected = sum(
        sum(mask)
        for name, w, h, left, top, pixels, mask
        in ui_patches
    )

    actual = con.execute(
        "SELECT COUNT(*) FROM ui_patch_pixels"
    ).fetchone()[0]

    assert actual == expected 




def test_ui_pixel_data(con, ui_patches):
    expected = []

    for name, w, h, left, top, pixels, mask in ui_patches:
        for offset, opaque in enumerate(mask):
            if opaque:
                y, x = divmod(offset, w)

                expected.append((
                    name, x, y, pixels[offset]
                ))

    expected.sort()

    actual = con.execute(
        """
        SELECT
            name,
            dx,
            dy,
            palette_index
        FROM ui_patch_pixels
        ORDER BY name, dx, dy
        """
    ).fetchall()

    assert actual == expected
