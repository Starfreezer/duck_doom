import duckdb

from statistics import median
from time import perf_counter

from wall_preview import (
    ROOT,
    get_spawn,
    load_wall_preview_sql,
    FRAME_SIZE,
)


def main():
    con = duckdb.connect("duck_doom_test.db")

    try:
        con.execute(
            (
                ROOT / "sql" / "renderer_helpers.sql"
            ).read_text(encoding="utf-8")
        )

        sql = load_wall_preview_sql()

        map_id, player_id, _ = get_spawn(
            con, "E1M1", 2
        )

        # Reproduce the pose from our screenshot.
        params = (
            map_id,
            player_id,
            2,
            1104.4,
            -3323.2,
            41.0,
            84.0,
        )

        reference = None

        for threads in (1, 2, 4, 8):
            con.execute(f"SET threads = {threads}")

            # Warmup.
            for _ in range(10):
                con.execute(sql, params).fetchone()

            timings = []

            # Measure without profiling overhead.
            for _ in range(50):
                start = perf_counter()

                frame = con.execute(
                    sql, params
                ).fetchone()[0]

                timings.append(
                    (perf_counter() - start) * 1000
                )

                assert len(frame) == FRAME_SIZE

                if reference is None:
                    reference = frame
                else:
                    assert frame == reference

            print(
                f"Threads: {threads} | "
                f"Median: {median(timings):.2f} ms | "
                f"Min: {min(timings):.2f} ms | "
                f"Max: {max(timings):.2f} ms"
            )
            # Capture a separate execution profile.
            con.execute(
                "PRAGMA enable_profiling = 'json'"
            )

            con.execute(
                f"SET profiling_output = "
                f"'wall_preview_{threads}t.json'"
            )

            con.execute(sql, params).fetchone()

            con.execute(
                "PRAGMA disable_profiling"
            )

    finally:
        con.close()


if __name__ == "__main__":
    main()
