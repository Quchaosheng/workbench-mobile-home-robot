#!/usr/bin/env python3
"""Generate the deterministic simulated calibration capture for camera-01.

This is *synthetic* data: a known pinhole camera and rigid camera-to-target
transform produce the correspondences, with a small deterministic perturbation
so the fitted residual is non-zero and measurable. It is labelled ``simulated``
and is not physical evidence. No hardware capture is produced here.

Run from the repository root:

    python3 hardware/calibration/tools/generate_simulated_capture.py
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT = REPO_ROOT / "hardware" / "calibration" / "captures" / "simulated_camera_01_v1.json"

CAMERA_ID = "camera-01"
PROCEDURE = "pinhole-eye-in-hand-v1"
TARGET_TYPE = "planar-checkerboard-8x5-40mm"
CAPTURED_AT = "2026-12-01T00:00:00Z"

# The ground truth the simulated capture was produced from. It is recorded here
# so the producer's fitted record can be compared with what generated the data;
# it is NOT stored in the capture the producer reads.
TRUE_FX = 610.5
TRUE_FY = 612.25
TRUE_CX = 318.75
TRUE_CY = 242.5
TRUE_AXIS = (0.30, -0.50, 0.80)
TRUE_ANGLE_RAD = 0.45
TRUE_TRANSLATION_M = (0.12, -0.05, 0.72)

BOARD_COLUMNS = 8
BOARD_ROWS = 5
BOARD_SPACING_M = 0.04

# (translation_m, tilt_x_rad, tilt_y_rad, tilt_z_rad) for each camera view,
# written as target->camera transforms.
VIEWS = (
    ((0.00, 0.00, 0.72), 0.42, 0.12, 0.00),
    ((0.11, 0.07, 0.66), -0.26, 0.22, 0.08),
    ((-0.13, -0.06, 0.79), 0.22, -0.31, -0.06),
    ((0.09, -0.11, 0.58), -0.17, 0.17, 0.14),
    ((-0.07, 0.12, 0.86), 0.36, 0.11, -0.10),
    ((0.14, 0.04, 0.75), -0.31, -0.21, 0.05),
)


def _rotation_xyzw_from_axis_angle(axis: tuple[float, float, float], angle: float) -> tuple[float, float, float, float]:
    norm = math.sqrt(sum(component * component for component in axis))
    if norm == 0.0:
        raise ValueError("rotation axis must be non-zero")
    unit = [component / norm for component in axis]
    half = angle / 2.0
    sine = math.sin(half)
    return (unit[0] * sine, unit[1] * sine, unit[2] * sine, math.cos(half))


def _rotation_matrix(quaternion_xyzw: tuple[float, float, float, float]) -> list[list[float]]:
    x, y, z, w = quaternion_xyzw
    return [
        [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
    ]


def _multiply(left: list[list[float]], right: list[list[float]]) -> list[list[float]]:
    return [[sum(left[row][k] * right[k][column] for k in range(3)) for column in range(3)] for row in range(3)]


def _rot_x(angle: float) -> list[list[float]]:
    c, s = math.cos(angle), math.sin(angle)
    return [[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]]


def _rot_y(angle: float) -> list[list[float]]:
    c, s = math.cos(angle), math.sin(angle)
    return [[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]]


def _rot_z(angle: float) -> list[list[float]]:
    c, s = math.cos(angle), math.sin(angle)
    return [[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]]


def _board_points() -> list[tuple[str, tuple[float, float, float]]]:
    points: list[tuple[str, tuple[float, float, float]]] = []
    half_x = (BOARD_COLUMNS - 1) * BOARD_SPACING_M / 2.0
    half_y = (BOARD_ROWS - 1) * BOARD_SPACING_M / 2.0
    for row in range(BOARD_ROWS):
        for column in range(BOARD_COLUMNS):
            x = -half_x + column * BOARD_SPACING_M
            y = -half_y + row * BOARD_SPACING_M
            points.append((f"corner-{row}-{column}", (x, y, 0.0)))
    return points


def build_capture() -> dict[str, object]:
    board = _board_points()
    samples: list[dict[str, object]] = []
    index = 0
    for view_index, (translation, tilt_x, tilt_y, tilt_z) in enumerate(VIEWS):
        target_to_camera = _multiply(_rot_z(tilt_z), _multiply(_rot_y(tilt_y), _rot_x(tilt_x)))
        for target_id, target_point in board:
            camera_point = tuple(
                sum(target_to_camera[row][column] * target_point[column] for column in range(3)) + translation[row]
                for row in range(3)
            )
            # Deterministic small measurement perturbation, not a random seed.
            jitter_x = 0.00030 * math.sin(0.7 * index + 0.1)
            jitter_y = 0.00025 * math.cos(1.1 * index + 0.4)
            jitter_z = 0.00020 * math.sin(1.9 * index + 0.9)
            observed_point = (
                camera_point[0] + jitter_x,
                camera_point[1] + jitter_y,
                camera_point[2] + jitter_z,
            )
            pixel_u = TRUE_FX * (camera_point[0] / camera_point[2]) + TRUE_CX + 0.18 * math.sin(1.3 * index + 0.2)
            pixel_v = TRUE_FY * (camera_point[1] / camera_point[2]) + TRUE_CY + 0.15 * math.cos(0.9 * index + 0.7)
            samples.append(
                {
                    "view_id": f"view-{view_index}",
                    "target_id": target_id,
                    "target_point_m": [round(value, 9) for value in target_point],
                    "camera_point_m": [round(value, 9) for value in observed_point],
                    "pixel": [round(pixel_u, 6), round(pixel_v, 6)],
                }
            )
            index += 1
    return {
        "schema_version": "calibration-capture-v1",
        "camera_id": CAMERA_ID,
        "procedure": PROCEDURE,
        "capture_class": "simulated",
        "captured_at": CAPTURED_AT,
        "target_type": TARGET_TYPE,
        "extrinsic_view_id": "view-0",
        "instrument": None,
        "notes": (
            "Synthetic capture generated by hardware/calibration/tools/generate_simulated_capture.py; "
            "simulated, not physical evidence."
        ),
        "samples": samples,
    }


def render_capture() -> bytes:
    return (json.dumps(build_capture(), indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT, help="capture output path")
    args = parser.parse_args(argv)
    payload = render_capture()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(payload)
    print(f"wrote simulated capture {args.out} ({len(payload)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
