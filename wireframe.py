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
        ROOT / "sql" / "debug" / "wireframe_tail.sql"
    ).read_text(encoding="utf-8")

    return load_renderer_prefix("heights") + tail
