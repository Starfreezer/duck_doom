
from wad_reference import decode_rows, decode_texture

# MAP 
def test_map_imported(con):
    result = con.execute(
        "SELECT name FROM maps"
    ).fetchall()

    assert result == [("E1M1",)]



# VERTEXES
def test_vertexes_exist(con):
    count = con.execute(
        "SELECT COUNT(*) FROM vertexes"
    ).fetchone()[0]

    assert count > 0




def test_vertex_count(con, map_lumps):
    expected = len(map_lumps["VERTEXES"]) // 4

    actual = con.execute(
        "SELECT COUNT(*) FROM vertexes"
    ).fetchone()[0]

    assert actual == expected


def test_vertex_data(con, map_lumps):
    expected = decode_rows(map_lumps["VERTEXES"], "hh")

    actual = con.execute(
        """
        SELECT x, y
        FROM vertexes
        ORDER BY id
        """
    ).fetchall()

    assert actual == expected



# SECTORS

def test_sector_count(con, map_lumps):
    expected = len(map_lumps["SECTORS"]) // 26

    actual = con.execute(
        "SELECT COUNT(*) FROM sectors"
    ).fetchone()[0]

    assert actual == expected

def test_sector_data(con, map_lumps):
    rows = decode_rows(
        map_lumps["SECTORS"], "hh8s8shhh"
    )

    expected = []

    for idx, (floor_h, ceil_h, floor_tex, ceil_tex,
              light, special, tag) in enumerate(rows):

        floor_tex = decode_texture(floor_tex)
        ceil_tex = decode_texture(ceil_tex)

        expected.append((
            idx, floor_h, ceil_h, floor_h, ceil_h,
            floor_tex, floor_tex, ceil_tex, light, light,
            special, tag
        ))

    actual = con.execute(
        """
        SELECT
            id,
            floor_height,
            ceil_height,
            spawn_floor_height,
            spawn_ceil_height,
            spawn_floor_tex,
            floor_tex,
            ceil_tex,
            light_level,
            spawn_light_level,
            special,
            tag
        FROM sectors
        ORDER BY id
        """
    ).fetchall()

    assert actual == expected


# SIDEDEFS

def test_sidedef_count(con, map_lumps):
    expected = len(map_lumps["SIDEDEFS"]) // 30

    actual = con.execute(
        "SELECT COUNT(*) FROM sidedefs"
    ).fetchone()[0]

    assert actual == expected


def test_sidedef_data(con, map_lumps):
    rows = decode_rows(
        map_lumps["SIDEDEFS"], "hh8s8s8sh"
    )

    expected = []

    for idx, (x_off, y_off, up, low, mid,
              sector_id) in enumerate(rows):

        up = decode_texture(up)
        low = decode_texture(low)
        mid = decode_texture(mid)

        expected.append((
            idx, x_off, y_off, up, low, mid, sector_id
        ))

    actual = con.execute(
        """
        SELECT
            id,
            x_offset,
            y_offset,
            upper_tex,
            lower_tex,
            mid_tex,
            sector_id
        FROM sidedefs
        ORDER BY id
        """
    ).fetchall()

    assert actual == expected

# LINEDEFS 
def test_linedef_count(con, map_lumps):
    expected = len(map_lumps["LINEDEFS"]) // 14

    actual = con.execute(
        "SELECT COUNT(*) FROM linedefs"
    ).fetchone()[0]

    assert actual == expected 


def test_linedef_data(con, map_lumps):
    rows = decode_rows(
        map_lumps["LINEDEFS"], "HHHHHHH"
    )

    expected = []

    for idx, (v1, v2, flags, special, tag,
              right_sd, left_sd) in enumerate(rows):

        right_sd = -1 if right_sd == 0xFFFF else right_sd
        left_sd = -1 if left_sd == 0xFFFF else left_sd

        expected.append((
            idx, v1, v2, flags, special, tag,
            right_sd, left_sd
        ))

    actual = con.execute(
        """
        SELECT
            id,
            v1_id,
            v2_id,
            flags,
            special,
            tag,
            right_sd_id,
            left_sd_id
        FROM linedefs
        ORDER BY id
        """
    ).fetchall()

    assert actual == expected


# THINGS 
def test_thing_count(con, map_lumps):
    expected = len(map_lumps["THINGS"]) // 10

    actual = con.execute(
        "SELECT COUNT(*) FROM things"
    ).fetchone()[0]

    assert actual == expected


def test_thing_data(con, map_lumps):
    rows = decode_rows(
        map_lumps["THINGS"], "hhhhH"
    )

    expected = [
        (idx, x, y, angle, typ, flags, x, y, angle)
        for idx, (x, y, angle, typ, flags) in enumerate(rows)
    ]

    actual = con.execute(
        """
        SELECT
            id,
            x,
            y,
            angle,
            type,
            flags,
            spawn_x,
            spawn_y,
            spawn_angle
        FROM things
        ORDER BY id
        """
    ).fetchall()

    assert actual == expected


# SEGS 

def test_seg_count(con, map_lumps):
    expected = len(map_lumps["SEGS"]) // 12

    actual = con.execute(
        "SELECT COUNT(*) FROM segs"
    ).fetchone()[0]

    assert actual == expected


def test_seg_data(con, map_lumps):
    rows = decode_rows(
        map_lumps["SEGS"], "HHhHhh"
    )

    expected = [
        (idx, v1, v2, angle, ld, dir_, off_)
        for idx, (v1, v2, angle, ld, dir_, off_) in enumerate(rows)
    ]

    actual = con.execute(
        """
        SELECT
            id,
            v1_id,
            v2_id,
            angle,
            linedef_id,
            direction,
            offs
        FROM segs
        ORDER BY id
        """
    ).fetchall()

    assert actual == expected

# SSECTORS 

def test_ssector_count(con, map_lumps):
    expected = len(map_lumps["SSECTORS"]) // 4

    actual = con.execute(
        "SELECT COUNT(*) FROM ssectors"
    ).fetchone()[0]

    assert actual == expected


def test_ssector_data(con, map_lumps):
    rows = decode_rows(
        map_lumps["SSECTORS"], "HH"
    )

    expected = [
        (idx, cnt, first)
        for idx, (cnt, first) in enumerate(rows)
    ]

    actual = con.execute(
        """
        SELECT
            id,
            seg_count,
            first_seg_id
        FROM ssectors
        ORDER BY id
        """
    ).fetchall()

    assert actual == expected


# NODES
def test_node_count(con, map_lumps):
    expected = len(map_lumps["NODES"]) // 28

    actual = con.execute(
        "SELECT COUNT(*) FROM nodes"
    ).fetchone()[0]

    assert actual == expected


def test_node_data(con, map_lumps):
    rows = decode_rows(
        map_lumps["NODES"], "hhhhhhhhhhhhHH"
    )

    expected = []

    for idx, row in enumerate(rows):
        x, y, dx, dy = row[:4]

        expected.append((idx, x, y, dx, dy))

    actual = con.execute(
        """
        SELECT id, x, y, dx, dy
        FROM nodes
        ORDER BY id
        """
    ).fetchall()

    assert actual == expected
