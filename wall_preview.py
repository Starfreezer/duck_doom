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

FRAME_SIZE = WIDTH * HEIGHT * 3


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


def load_wall_preview_sql():
    prefix = load_renderer_prefix("colored")

    tail = (
        ROOT / "sql" / "wall_preview.sql"
    ).read_text(encoding="utf-8")

    return prefix + "\n" + tail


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
        # Register our renderer macros once per connection.
        con.execute(
            (
                ROOT / "sql" / "renderer_helpers.sql"
            ).read_text(encoding="utf-8")
        )

        con.execute("SET threads = 1")

        sql = load_wall_preview_sql()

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

            result = con.execute(
                sql, params
            ).fetchone()

            query_ms = (
                perf_counter() - start
            ) * 1000.0

            # SQL returns one complete RGB framebuffer.
            if result is None or result[0] is None:
                raise RuntimeError(
                    "Renderer returned no framebuffer"
                )

            frame_rgb = result[0]

            if len(frame_rgb) != FRAME_SIZE:
                raise ValueError(
                    f"Invalid framebuffer size: "
                    f"expected {FRAME_SIZE} bytes, "
                    f"got {len(frame_rgb)}"
                )

            # Interpret the raw RGB bytes as a Pygame surface.
            surface = pygame.image.frombuffer(
                frame_rgb,
                (WIDTH, HEIGHT),
                "RGB",
            ).convert()

            # Scale without smoothing to retain Doom's pixels.
            pygame.transform.scale(
                surface,
                window.get_size(),
                window,
            )

            pygame.display.flip()

            pygame.display.set_caption(
                f"DoomDB | Wall Preview | "
                f"{args.map.upper()} | "
                f"FPS: {clock.get_fps():.1f} | "
                f"SQL: {query_ms:.2f} ms | "
                f"Pos: ({x:.1f}, {y:.1f}, {z:.1f}) | "
                f"Angle: {angle:.1f}"
            )

    finally:
        con.close()
        pygame.quit()


if __name__ == "__main__":
    main()
