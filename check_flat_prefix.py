
from pathlib import Path

import duckdb

from wall_preview import get_spawn


BASELINE = "sql/renderer_flat_stable.sql"
LATE = "sql/renderer_flat_late.sql"
EARLY = "sql/renderer_flat_early.sql"


def load_stage(path, stage, projection):
    lines = Path(path).read_text(
        encoding="utf-8"
    ).splitlines()

    marker = f"-- @test-cut: {stage}"

    matches = [
        i for i, line in enumerate(lines)
        if line.strip() == marker
    ]

    assert len(matches) == 1, (
        f"{path}: Expected one marker for {stage}, "
        f"found {len(matches)}"
    )

    return "\n".join(lines[:matches[0]]) + "\n" + projection


def execute(con, sql, params):
    result = con.execute(sql, params)

    schema = [
        (col[0], str(col[1]))
        for col in result.description
    ]

    return schema, result.fetchall()


def compare(expected, actual, context):
    if expected == actual:
        return

    expected_schema, expected_rows = expected
    actual_schema, actual_rows = actual

    print(f"\nContext: {context}")

    # Check column names and types.
    if expected_schema != actual_schema:
        print("\nSchema mismatch")
        print("Expected:", expected_schema)
        print("Actual:  ", actual_schema)
        raise AssertionError(context)

    # Compare tuples by segment ID.
    expected_by_seg = {
        row[0]: row for row in expected_rows
    }

    actual_by_seg = {
        row[0]: row for row in actual_rows
    }

    print("Expected rows:", len(expected_rows))
    print("Actual rows:  ", len(actual_rows))

    missing = expected_by_seg.keys() - actual_by_seg.keys()
    extra = actual_by_seg.keys() - expected_by_seg.keys()

    print("Missing segments:", sorted(missing))
    print("Extra segments:  ", sorted(extra))

    if len(expected_by_seg) != len(expected_rows):
        print("Duplicate segment IDs in expected rows")

    if len(actual_by_seg) != len(actual_rows):
        print("Duplicate segment IDs in actual rows")

    mismatches = 0

    for seg_id in sorted(
        expected_by_seg.keys() & actual_by_seg.keys()
    ):
        exp = expected_by_seg[seg_id]
        act = actual_by_seg[seg_id]

        if exp == act:
            continue

        print(f"\nSegment {seg_id}:")

        for (name, dtype), e, a in zip(
            expected_schema, exp, act
        ):
            if e != a:
                print(f"  {name} ({dtype})")
                print(f"    Expected: {e!r}")
                print(f"    Actual:   {a!r}")

                if isinstance(e, float) and isinstance(a, float):
                    print(f"    Delta:    {a - e:.17g}")

        mismatches += 1

        # Limit diagnostic output.
        if mismatches >= 5:
            break

    raise AssertionError(context)


# Transform the stable output into the new tuple format.
expected_sql = load_stage(
    BASELINE,
    "heights",
    """
    SELECT
        seg_id,
        map_id,
        bsp_seq,
        screen_x1,
        screen_x2,
        invx1,
        invx2,

        fsec,
        bsec,

        f_floor,
        f_ceil,
        f_light,
        COALESCE(f_ceil_tex = 'F_SKY1', FALSE) AS f_is_sky,

        b_floor,
        b_ceil,
        b_light,
        COALESCE(b_ceil_tex = 'F_SKY1', FALSE) AS b_is_sky,

        (
            bsec IS NOT NULL
            AND mid_tex IS NOT NULL
            AND mid_tex <> '-'
        ) AS has_midmask

    FROM heights
    ORDER BY seg_id;
    """,
)


late_sql = load_stage(
    LATE,
    "heights",
    "SELECT * FROM heights ORDER BY seg_id;",
)

early_sql = load_stage(
    EARLY,
    "heights",
    "SELECT * FROM heights ORDER BY seg_id;",
)


with duckdb.connect(
    "duck_doom_test.db",
    read_only=True,
) as con:

    map_id, player_id, spawn = get_spawn(
        con, "E1M1", 2
    )

    poses = {
        "spawn": spawn,
        "busy": (1104.4, -3323.2, 41.0, 84.0),
    }

    checks = 0

    for name, pose in poses.items():

        x, y, z, angle = pose

        for offset in range(0, 360, 10):

            params = [
                map_id,
                player_id,
                2,
                x,
                y,
                z,
                (angle + offset) % 360,
            ]

            expected = execute(
                con, expected_sql, params
            )

            late = execute(
                con, late_sql, params
            )

            early = execute(
                con, early_sql, params
            )

            context = f"{name}, angle {params[-1]}"

            assert len(expected[0]) == 18

            compare(
                expected,
                late,
                f"Late retrieval mismatch: {context}",
            )

            compare(
                expected,
                early,
                f"Early retrieval mismatch: {context}",
            )

            if offset == 0:
                assert expected[1]

            checks += 2

        print(f"PASS: {name} (36 angles)")

    print(f"\nAll {checks} equivalence checks passed.")

