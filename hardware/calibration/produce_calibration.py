#!/usr/bin/env python3
"""Produce one calibration bundle from a recorded capture and a written procedure.

One command turns captured correspondences into the ``CalibrationRecord`` the
ingestion boundary already accepts, plus its evidence document:

    python3 hardware/calibration/produce_calibration.py

By default it reads the committed simulated capture and procedure and writes the
committed bundle under ``hardware/calibration/produced/simulated_camera_01_v1``.
The same capture bytes reproduce the same record bytes; an existing bundle with
different bytes is refused rather than overwritten.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for entry in (REPO_ROOT / "libs" / "contracts", REPO_ROOT / "services" / "perception"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from workbench_perception.calibration import (
    CalibrationError,
    produce_calibration,
)

DEFAULT_CAPTURE = REPO_ROOT / "hardware" / "calibration" / "captures" / "simulated_camera_01_v1.json"
DEFAULT_PROCEDURE = REPO_ROOT / "hardware" / "calibration" / "procedures" / "pinhole-eye-in-hand-v1.json"
DEFAULT_OUTPUT = REPO_ROOT / "hardware" / "calibration" / "produced" / "simulated_camera_01_v1"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Produce one signed-evidence calibration bundle.")
    parser.add_argument("--capture", type=Path, default=DEFAULT_CAPTURE, help="recorded capture JSON")
    parser.add_argument("--procedure", type=Path, default=DEFAULT_PROCEDURE, help="written procedure JSON")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT, help="bundle output directory")
    parser.add_argument(
        "--raw-capture-ref",
        default=None,
        help="repository reference recorded for the raw capture (defaults to the capture path)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        bundle = produce_calibration(
            capture_path=args.capture,
            procedure_path=args.procedure,
            output_dir=args.out,
            raw_capture_ref=args.raw_capture_ref,
        )
    except CalibrationError as exc:
        print(f"calibration production refused: {exc}", file=sys.stderr)
        return 1
    summary = {
        "revision": bundle.evidence.revision,
        "camera_id": bundle.evidence.camera_id,
        "capture_class": bundle.evidence.capture_class,
        "reprojection_residual_px": bundle.evidence.reprojection_residual_px,
        "transform_residual_m": bundle.evidence.transform_residual_m,
        "raw_capture_sha256": bundle.evidence.raw_capture_sha256,
        "record_sha256": bundle.evidence.record_sha256,
        "expires_at": bundle.evidence.expires_at,
        "preview": str(args.out),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
