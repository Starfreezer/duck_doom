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
