import struct
import re

## This is just a very simplified version of the actual wad reader 
# Stores wad in memory instead of db.

def read_wad(wad_path):
    """Read the WAD header and extract all lumps."""

    data = wad_path.read_bytes()

    ident, num_lumps, dir_offset = struct.unpack_from(
        "<4sii", data, 0
    )

    if ident not in (b"IWAD", b"PWAD"):
        raise ValueError(f"Invalid WAD identifier: {ident}")

    lumps = []

    for i in range(num_lumps):
        offset, size, raw_name = struct.unpack_from(
            "<ii8s", data, dir_offset + i * 16
        )

        name = raw_name.rstrip(b"\x00").decode("ascii").upper()

        lumps.append({
            "name": name,
            "size": size,
            "data": data[offset:offset + size],
        })

    return lumps


def is_map_marker(name):
    """Check whether a lump marks the beginning of a map."""
    return bool(re.fullmatch(r"E[1-4]M[1-9]|MAP[0-9]{2}", name))


def get_map_lumps(lumps, map_name):
    """Return all lumps belonging to a specific map."""

    for i, lump in enumerate(lumps):
        if lump["name"] == map_name:
            break
    else:
        raise ValueError(f"Map not found: {map_name}")

    result = {}

    for lump in lumps[i + 1:]:
        if is_map_marker(lump["name"]):
            break

        result[lump["name"]] = lump["data"]

    return result


def decode_rows(data, fmt):
    """Decode fixed-size binary records from a lump."""
    return list(struct.iter_unpack("<" + fmt, data))

def decode_texture(raw8):
    """Decode an 8-byte WAD texture name."""
    name = raw8.replace(b"\x00", b"").decode(
        "ascii", errors="ignore"
    ).strip().upper()

    return name if name != "" else None



# If highest bit is 1 the node is a leaf else it another node
def decode_child(u16):
    if (u16 & 0x8000) != 0:
        return ("SSECTOR", None, u16 & 0x7FFF)
    else:
        return ("NODE", u16, None)


def get_flats(wad_lumps):
    names = [l["name"] for l in wad_lumps]

    flat_rows = []

    if "F_START" in names and "F_END" in names:
        i = names.index("F_START")
        j = names.index("F_END")

        for l in wad_lumps[i + 1:j]:
            if l["size"] != 4096:
                continue

            flat_rows.append((
                l["name"], l["data"]
            ))

    return flat_rows

def get_lump(wad_lumps, name):
    for lump in wad_lumps:
        if lump["name"] == name:
            return lump["data"]
    raise ValueError(f"Lump not found: {name}")

def get_palettes(wad_lumps):
    raw = get_lump(wad_lumps, "PLAYPAL")

    count = len(raw) // 768

    assert len(raw) % 768 == 0
    assert count > 0

    return [
        decode_rows(raw[p * 768:(p + 1) * 768], "BBB")
        for p in range(count)
    ]

def get_colormap(wad_lumps):
    raw = get_lump(wad_lumps, "COLORMAP")

    levels = min(34, len(raw) // 256)

    return [
        raw[level * 256:(level + 1) * 256]
        for level in range(levels)
    ]


def get_pnames(wad_lumps):
    raw = get_lump(wad_lumps, "PNAMES")

    cnt = struct.unpack_from("<i", raw, 0)[0]

    names = []
    o = 4

    for _ in range(cnt):
        names.append(decode_texture(raw[o:o + 8]))
        o += 8

    return names


def decode_patch(data):
    """Decode a Doom patch into dimensions, offsets and column posts."""

    w, h, left_offset, top_offset = struct.unpack_from(
        "<hhhh", data, 0
    )

    if w <= 0 or h <= 0 or 8 + 4 * w > len(data):
        raise ValueError("Invalid Doom patch dimensions")

    colofs = struct.unpack_from(f"<{w}i", data, 8)

    cols = {}

    for x in range(w):
        o = colofs[x]
        posts = []

        while True:
            td = data[o]

            if td == 0xFF:
                break

            ln = data[o + 1]

            px = data[o + 3:o + 3 + ln]

            posts.append((td, px))

            o += ln + 4

        cols[x] = posts

    return w, h, left_offset, top_offset, cols


def get_patches(wad_lumps):
    names = [l["name"] for l in wad_lumps]

    if "P_START" not in names or "P_END" not in names:
        return {}

    i = names.index("P_START")
    j = names.index("P_END")

    cache = {}

    for l in wad_lumps[i + 1:j]:
        if l["size"] <= 0:
            continue

        cache[l["name"]] = decode_patch(l["data"])

    return cache



def parse_texture_lump(wad_lumps, lump_name):
    names = [l["name"] for l in wad_lumps]

    if lump_name not in names:
        return []

    data = get_lump(wad_lumps, lump_name)

    n = struct.unpack_from("<i", data, 0)[0]
    offs = struct.unpack_from(f"<{n}i", data, 4)

    out = []

    for o in offs:
        name = decode_texture(data[o:o + 8])

        _masked, width, height, _coldir, patchcount = \
            struct.unpack_from("<ihhih", data, o + 8)

        patches = []
        po = o + 22

        for _ in range(patchcount):
            ox, oy, pi, _sd, _cm = struct.unpack_from(
                "<hhhhh", data, po
            )

            patches.append((ox, oy, pi))
            po += 10

        out.append((name, width, height, patches))

    return out


def get_wall_textures(wad_lumps):
    pnames = get_pnames(wad_lumps)
    patch_cache = get_patches(wad_lumps)

    texdefs = (
        parse_texture_lump(wad_lumps, "TEXTURE1")
        + parse_texture_lump(wad_lumps, "TEXTURE2")
    )

    meta_rows = []

    for name, w, h, patches in texdefs:
        if w <= 0 or h <= 0:
            continue

        tex = bytearray(w * h)

        for ox, oy, pi in patches:
            if pi < 0 or pi >= len(pnames):
                continue

            pname = pnames[pi]
            patch = patch_cache.get(pname)

            if patch is None:
                continue

            pw, _ph, _left, _top, cols = patch

            for x in range(pw):
                tx = ox + x

                if tx < 0 or tx >= w:
                    continue

                for td, pxbytes in cols.get(x, []):
                    for row, palette_index in enumerate(pxbytes):
                        ty = oy + td + row

                        if 0 <= ty < h:
                            tex[ty * w + tx] = palette_index

        meta_rows.append((name, w, h, bytes(tex)))

    return meta_rows 

def get_sprites(wad_lumps):
    names = [l["name"] for l in wad_lumps]

    if "S_START" not in names or "S_END" not in names:
        return {}, {}

    start = names.index("S_START")
    end = names.index("S_END")

    frame_rows = {}
    sprite_lumps = {}

    for lump in wad_lumps[start + 1:end]:
        match = re.match(
            r"^([A-Z0-9]{4})([A-Z])([0-8])(?:([A-Z])([0-8]))?$",
            lump["name"],
        )

        if not match or lump["size"] < 12:
            continue

        width, height, left, top, cols = decode_patch(
            lump["data"]
        )

        sprite, frame1, rotation1, frame2, rotation2 = match.groups()

        frame_rows[(sprite, frame1, int(rotation1))] = (
            sprite, frame1, int(rotation1), lump["name"], False,
            width, height, left, top,
        )

        if frame2 is not None:
            frame_rows[(sprite, frame2, int(rotation2))] = (
                sprite, frame2, int(rotation2), lump["name"], True,
                width, height, left, top,
            )

        pixels = bytearray(width * height)
        mask = bytearray(width * height)

        for u, posts in cols.items():
            for top_delta, post_pixels in posts:
                for row, palette_index in enumerate(post_pixels):
                    v = top_delta + row

                    if 0 <= v < height:
                        offset = v * width + u

                        pixels[offset] = palette_index
                        mask[offset] = 1

        sprite_lumps[lump["name"]] = (
            width, height, bytes(pixels), bytes(mask)
        )

    return frame_rows, sprite_lumps








def get_ui_patches(wad_lumps, patch_names):
    lmap = {l["name"]: l for l in wad_lumps}

    rows = []

    for name in patch_names:
        lump = lmap.get(name)

        if lump is None or lump["size"] <= 0:
            continue

        width, height, left, top, cols = decode_patch(
            lump["data"]
        )

        pixels = bytearray(width * height)
        mask = bytearray(width * height)

        for u, posts in cols.items():
            for top_delta, post_pixels in posts:
                for row, palette_index in enumerate(post_pixels):
                    v = top_delta + row

                    if 0 <= v < height:
                        offset = v * width + u

                        pixels[offset] = palette_index
                        mask[offset] = 1

        rows.append((
            name, width, height, left, top,
            bytes(pixels), bytes(mask)
        ))

    return rows




def get_sounds(wad_lumps):
    rows = {}

    for lump in wad_lumps:
        name = lump["name"]

        if not name.startswith("DS") or lump["size"] < 8:
            continue

        raw = lump["data"]

        sample_format, sample_rate, sample_count = \
            struct.unpack_from("<HHI", raw, 0)

        if sample_format != 3 or sample_rate <= 0:
            continue

        sample_count = min(sample_count, len(raw) - 8)

        samples = raw[8:8 + sample_count]

        rows[name] = (
            sample_rate,
            sample_count,
            samples,
        )

    return rows



def get_music(wad_lumps):
    rows = {}

    for lump in wad_lumps:
        name = lump["name"]

        if not name.startswith("D_") or lump["size"] < 16:
            continue

        mus = lump["data"]

        if not mus.startswith(b"MUS\x1a"):
            continue

        rows[name] = mus

    return rows
