"""Free-camera preview of the 8-bit SQL wall renderer."""
import argparse
import math
from pathlib import Path
from time import perf_counter

import duckdb
import pygame

ROOT = Path(__file__).resolve().parent
WIDTH, HEIGHT = 320, 168
WINDOW_SCALE = 3
FRAME_SIZE = WIDTH * HEIGHT
MOVE_SPEED, TURN_SPEED, VERTICAL_SPEED = 180.0, 120.0, 80.0
EYE_OFFSET = 41.0


def get_spawn(con, renderer, map_name, skill):
    row = con.execute("SELECT map_id FROM maps WHERE name = ?",
                      [map_name.upper()]).fetchone()
    if row is None:
        raise ValueError(f"Unknown map: {map_name}")
    map_id, = row
    player = con.execute("""
        SELECT id, spawn_x, spawn_y, spawn_angle
        FROM things WHERE map_id = ? AND type = 1
        ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    if player is None:
        raise ValueError("No player spawn found")
    player_id, x, y, angle = player
    world = (map_id, player_id, skill)
    x, y, angle = map(float, (x, y, angle))
    marker = "-- @test-cut: player_sector"
    lines = renderer.splitlines()
    cuts = [i for i, line in enumerate(lines) if line.strip() == marker]
    if len(cuts) != 1:
        raise ValueError(f"Expected exactly one {marker} marker")
    prefix = "\n".join(lines[:cuts[0]])
    floor = con.execute(prefix + "\nSELECT floor_height FROM player_sector",
                        (*world, x, y, 0.0, angle)).fetchone()
    if floor is None or floor[0] is None:
        raise ValueError("Could not resolve spawn floor")
    return world, (x, y, float(floor[0]) + EYE_OFFSET, angle)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path, nargs="?", default=ROOT / "duck_doom_test.db")
    parser.add_argument("--map", default="E1M1")
    parser.add_argument("--skill", type=int, choices=range(5), default=2)
    parser.add_argument("--threads", type=int, default=1)
    args = parser.parse_args()
    if args.threads < 1:
        parser.error("--threads must be positive")

    renderer = (ROOT / "sql/renderer_flat_late.sql").read_text(encoding="utf-8-sig")
    setup = (ROOT / "sql/renderer_flat_setup.sql").read_text(encoding="utf-8-sig")
    setup_sprites = (ROOT / "sql/renderer_flat_sprite_setup.sql").read_text(encoding="utf-8-sig")
    setup_sprite_runs = (ROOT / "sql/renderer_flat_sprite_runs_setup.sql").read_text(encoding="utf-8-sig")
    with duckdb.connect(str(args.db), read_only=True) as con:
        con.execute(f"SET threads = {args.threads}")
        con.execute(setup)
        con.execute(setup_sprites)
        con.execute(setup_sprite_runs)
        world, spawn = get_spawn(con, renderer, args.map, args.skill)
        x, y, z, angle = spawn

        pygame.init()
        try:
            window_size = (WIDTH * WINDOW_SCALE, HEIGHT * WINDOW_SCALE)
            window = pygame.display.set_mode(window_size)
            clock = pygame.time.Clock()

            # Keep the indexed buffer and its palette alive across frames.
            pixels = bytearray(FRAME_SIZE)
            indexed = pygame.image.frombuffer(pixels, (WIDTH, HEIGHT), "P")
            palette = [(i, i, i) for i in range(256)]
            indexed.set_palette(palette)
            scaled = pygame.transform.scale(indexed, window_size)
            scaled.set_palette(palette)

            running = True
            last_caption = 0.0
            while running:
                dt = min(clock.tick() / 1000.0, 0.05)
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
                angle = (angle + (keys[pygame.K_LEFT] - keys[pygame.K_RIGHT])
                         * TURN_SPEED * dt) % 360.0
                rad = math.radians(angle)
                forward = (keys[pygame.K_w] or keys[pygame.K_UP]) - (keys[pygame.K_s] or keys[pygame.K_DOWN])
                strafe = keys[pygame.K_d] - keys[pygame.K_a]
                x += (forward * math.cos(rad) + strafe * math.sin(rad)) * MOVE_SPEED * dt
                y += (forward * math.sin(rad) - strafe * math.cos(rad)) * MOVE_SPEED * dt
                z += (keys[pygame.K_e] - keys[pygame.K_q]) * VERTICAL_SPEED * dt

                start = perf_counter()
                row = con.execute(renderer, (*world, x, y, z, angle)).fetchone()
                sql_ms = (perf_counter() - start) * 1000.0
                if row is None or not isinstance(row[0], bytes) or len(row[0]) != FRAME_SIZE:
                    raise RuntimeError(f"Expected a {FRAME_SIZE}-byte grayscale BLOB")

                # One bulk copy; no Python pixel loop or RGB expansion.
                pixels[:] = row[0]
                pygame.transform.scale(indexed, window_size, scaled)
                window.blit(scaled, (0, 0))
                pygame.display.flip()

                now = perf_counter()
                if now - last_caption >= 0.25:
                    pygame.display.set_caption(
                        f"DoomDB flat | {clock.get_fps():.1f} FPS | SQL {sql_ms:.2f} ms | "
                        f"({x:.1f}, {y:.1f}, {z:.1f}) {angle:.1f} deg"
                    )
                    last_caption = now
        finally:
            pygame.quit()


if __name__ == "__main__":
    main()

