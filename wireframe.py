import argparse
import math
from pathlib import Path
from time import perf_counter

import duckdb
import pygame


ROOT = Path(__file__).resolve().parent

WIDTH = 320
HEIGHT = 168
WINDOW_SCALE = 3

MOVE_SPEED = 180.0
TURN_SPEED = 120.0
VERTICAL_SPEED = 80.0
EYE_OFFSET = 41.0


def load_renderer_prefix(stage):
    path = ROOT / "sql" / "renderer.sql"

    lines = path.read_text(
        encoding="utf-8"
    ).splitlines()

    marker = f"-- @test-cut: {stage}"

    matches = [
        i for i, line in enumerate(lines)
        if line.strip() == marker
    ]

    if len(matches) != 1:
        raise ValueError(
            f"Expected exactly one marker: {marker}"
        )

    return "\n".join(lines[:matches[0]]) + "\n"


def load_wireframe_sql():
    tail = (
        ROOT / "test" / "sql" / "debug" / "wireframe_ex.sql"
    ).read_text(encoding="utf-8")

    return load_renderer_prefix("heights") + tail


def get_spawn(con, map_name, skill):
    map_row = con.execute(
        """
        SELECT map_id
        FROM maps
        WHERE name = ?
        """,
        (map_name.upper(),),
    ).fetchone()

    if map_row is None:
        raise ValueError(f"Unknown map: {map_name}")

    map_id = map_row[0]

    player = con.execute(
        """
        SELECT
            id, spawn_x, spawn_y, spawn_angle
        FROM things
        WHERE map_id = ? AND type = 1
        ORDER BY id
        LIMIT 1
        """,
        (map_id,),
    ).fetchone()

    if player is None:
        raise ValueError("No player spawn found")

    player_id, x, y, angle = player

    # Find the floor beneath the spawn.
    sector_sql = (
        load_renderer_prefix("player_sector")
        + "SELECT floor_height FROM player_sector"
    )

    sector = con.execute(
        sector_sql,
        (map_id, player_id, skill, x, y, 0.0, angle),
    ).fetchone()

    if sector is None:
        raise ValueError("Could not resolve spawn sector")

    z = float(sector[0]) + EYE_OFFSET

    pose = (
        float(x),
        float(y),
        z,
        float(angle),
    )

    return map_id, player_id, pose


def draw_outline(
    surface, color,
    x1, x2,
    top1, bottom1,
    top2, bottom2,
):
    values = (
        x1, x2,
        top1, bottom1,
        top2, bottom2,
    )

    if any(v is None for v in values):
        return

    if not all(math.isfinite(v) for v in values):
        return

    corners = [
        (round(x1), round(top1)),
        (round(x2), round(top2)),
        (round(x2), round(bottom2)),
        (round(x1), round(bottom1)),
    ]

    pygame.draw.lines(
        surface,
        color,
        True,
        corners,
        1,
    )

def draw_frame(surface, rows):
    surface.fill((12, 16, 22))

    for row in rows:
        (
            seg_id,
            x1, x2,

            f_top1, f_bottom1,
            f_top2, f_bottom2,

            b_top1, b_bottom1,
            b_top2, b_bottom2,
        ) = row

        front = (
            f_top1, f_bottom1,
            f_top2, f_bottom2,
        )

        back = (
            b_top1, b_bottom1,
            b_top2, b_bottom2,
        )

        # Front-sector outline.
        draw_outline(
            surface,
            (225, 230, 240),
            x1, x2,
            *front,
        )

        # Highlight differences in back-sector heights.
        if back != front:
            draw_outline(
                surface,
                (230, 170, 80),
                x1, x2,
                *back,
            )



def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("db")
    parser.add_argument("--map", default="E1M1")
    parser.add_argument("--skill", type=int, default=2)

    args = parser.parse_args()

    con = duckdb.connect(
        args.db,
        read_only=True,
    )

    try:
        sql = load_wireframe_sql()

        map_id, player_id, spawn = get_spawn(
            con, args.map, args.skill
        )

        x, y, z, angle = spawn

        pygame.init()

        window = pygame.display.set_mode(
            (
                WIDTH * WINDOW_SCALE,
                HEIGHT * WINDOW_SCALE,
            )
        )

        surface = pygame.Surface((WIDTH, HEIGHT))

        clock = pygame.time.Clock()
        running = True

        while running:
            dt = min(clock.tick(60) / 1000.0, 0.05)

            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False

                elif event.type == pygame.KEYDOWN:
                    if event.key == pygame.K_ESCAPE:
                        running = False

                    elif event.key == pygame.K_r:
                        x, y, z, angle = spawn

            if not running:
                break

            keys = pygame.key.get_pressed()

            # Rotate the camera.
            turn = (
                int(keys[pygame.K_LEFT])
                - int(keys[pygame.K_RIGHT])
            )

            angle = (
                angle + turn * TURN_SPEED * dt
            ) % 360.0

            rad = math.radians(angle)

            # Forward and sideways movement.
            forward = (
                int(keys[pygame.K_w])
                - int(keys[pygame.K_s])
            )

            strafe = (
                int(keys[pygame.K_d])
                - int(keys[pygame.K_a])
            )

            magnitude = math.hypot(forward, strafe)

            if magnitude > 1:
                forward /= magnitude
                strafe /= magnitude

            x += MOVE_SPEED * dt * (
                forward * math.cos(rad)
                + strafe * math.sin(rad)
            )

            y += MOVE_SPEED * dt * (
                forward * math.sin(rad)
                - strafe * math.cos(rad)
            )

            # Free vertical movement.
            z += VERTICAL_SPEED * dt * (
                int(keys[pygame.K_e])
                - int(keys[pygame.K_q])
            )

            params = (
                map_id,
                player_id,
                args.skill,
                x, y, z, angle,
            )

            # Execute the SQL renderer.
            start = perf_counter()

            rows = con.execute(
                sql, params
            ).fetchall()

            query_ms = (
                perf_counter() - start
            ) * 1000.0

            # Draw and display the result.
            draw_frame(surface, rows)

            pygame.transform.scale(
                surface,
                window.get_size(),
                window,
            )

            pygame.display.flip()

            pygame.display.set_caption(
                f"DoomDB | {args.map.upper()} | "
                f"FPS: {clock.get_fps():.1f} | "
                f"SQL: {query_ms:.2f} ms | "
                f"Segs: {len(rows)} | "
                f"Pos: ({x:.1f}, {y:.1f}, {z:.1f}) | "
                f"Angle: {angle:.1f}"
            )

    finally:
        con.close()
        pygame.quit()


if __name__ == "__main__":
    main()
