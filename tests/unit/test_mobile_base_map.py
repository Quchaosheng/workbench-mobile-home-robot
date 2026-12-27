"""Issue #547: bounded loading, revision citation and staleness of the committed map.

The map artifact and sidecar were committed by #542. This module's tests cover
what the loader adds: size ceilings, digest verification, revision mismatch and
unknown-revision refusal, and staleness reported against an explicit instant.

Run-artifact citation (``tools/scripts``) and verifier refusal of an unknown
pose map revision (``services/world_model``) are outside #547's allowed paths
and remain recorded blockers, not claimed here.
"""

from __future__ import annotations

import hashlib
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MAPS = ROOT / "robot" / "mobile_base" / "maps"
sys.path.insert(0, str(MAPS))

from map_loader import (
    MAX_MAP_PGM_BYTES,
    MapLoadError,
    MapRefusal,
    load_committed_household_map,
    load_occupancy_map,
)

SIDECAR = MAPS / "workbench_household_v0.2.yaml"
PGM = MAPS / "workbench_household_v0.2.pgm"
GENERATED_AT = datetime(2026, 11, 13, 18, 32, 33, tzinfo=UTC)
REVISION = "workbench-household-v0.2-map-1"


def copy_map(tmp_path: Path) -> tuple[Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    sidecar = tmp_path / SIDECAR.name
    image = tmp_path / PGM.name
    shutil.copy2(SIDECAR, sidecar)
    shutil.copy2(PGM, image)
    return sidecar, image


def rewrite_digest(sidecar: Path, image: Path) -> None:
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    lines = []
    for line in sidecar.read_text(encoding="utf-8").splitlines():
        if line.startswith("sha256:"):
            line = f"sha256: {digest}"
        lines.append(line)
    sidecar.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestCommittedHouseholdMap:
    def test_map_loads_with_revision_resolution_origin_and_bounded_size(self) -> None:
        occupancy_map = load_committed_household_map()

        assert occupancy_map.revision == REVISION
        assert occupancy_map.width == 120
        assert occupancy_map.height == 100
        assert occupancy_map.size_bytes == 12000
        assert occupancy_map.size_bytes <= MAX_MAP_PGM_BYTES
        assert occupancy_map.resolution_m == pytest.approx(0.05)
        assert occupancy_map.origin == pytest.approx((-3.0, -2.5, 0.0))
        assert occupancy_map.sha256 == hashlib.sha256(PGM.read_bytes()).hexdigest()
        assert occupancy_map.as_dict()["claims_dynamic_obstacles"] is False
        assert occupancy_map.as_dict()["image"] == "workbench_household_v0.2.pgm"

    def test_staleness_is_reported_against_a_supplied_instant(self) -> None:
        occupancy_map = load_committed_household_map()

        assert occupancy_map.freshness(as_of=None) == "unknown"
        assert occupancy_map.freshness(as_of=GENERATED_AT + timedelta(hours=1)) == "fresh"
        assert occupancy_map.freshness(as_of="2026-11-13T18:32:33Z") == "fresh"
        assert occupancy_map.freshness(as_of=GENERATED_AT + timedelta(seconds=86400)) == "stale"
        assert occupancy_map.freshness(as_of=GENERATED_AT + timedelta(days=3)) == "stale"
        assert occupancy_map.freshness(as_of=GENERATED_AT - timedelta(hours=1)) == "unknown"
        assert load_committed_household_map().as_dict(as_of=GENERATED_AT + timedelta(days=2))["freshness"] == "stale"

    def test_revision_citation_is_required_to_match_or_the_map_is_refused(self) -> None:
        assert load_committed_household_map(required_revision=REVISION).revision == REVISION
        with pytest.raises(MapLoadError) as raised:
            load_committed_household_map(required_revision="workbench-household-v9-map-1")
        assert raised.value.reason is MapRefusal.REVISION_MISMATCH
        assert "workbench-household-v9-map-1" in str(raised.value)
        with pytest.raises(ValueError):
            load_committed_household_map(required_revision="")


class TestMapLoaderBoundaries:
    def test_oversized_map_and_sidecar_are_refused_before_parsing(self, tmp_path: Path) -> None:
        sidecar, _image = copy_map(tmp_path)
        with pytest.raises(MapLoadError) as raised:
            load_occupancy_map(sidecar, max_pgm_bytes=100)
        assert raised.value.reason is MapRefusal.OVERSIZED_MAP
        assert str(len(PGM.read_bytes())) in str(raised.value)
        with pytest.raises(MapLoadError) as raised:
            load_occupancy_map(sidecar, max_sidecar_bytes=10)
        assert raised.value.reason is MapRefusal.OVERSIZED_SIDECAR

    def test_rewritten_map_fails_the_digest_check(self, tmp_path: Path) -> None:
        sidecar, image = copy_map(tmp_path)
        raw = bytearray(image.read_bytes())
        raw[20] ^= 0x01
        image.write_bytes(bytes(raw))

        with pytest.raises(MapLoadError) as raised:
            load_occupancy_map(sidecar)

        assert raised.value.reason is MapRefusal.DIGEST_MISMATCH

    def test_malformed_pgm_images_are_refused(self, tmp_path: Path) -> None:
        sidecar, image = copy_map(tmp_path)
        valid = PGM.read_bytes()
        cases = {
            "ascii": b"P2\n2 2\n255\n0 0 0 0\n",
            "bad_maxval": valid.replace(b"\n255\n", b"\n65535\n", 1),
            "truncated": valid[:-5],
            "zero_dimension": b"P5\n0 100\n255\n",
        }
        for name, payload in cases.items():
            image.write_bytes(payload)
            rewrite_digest(sidecar, image)
            with pytest.raises(MapLoadError) as raised:
                load_occupancy_map(sidecar)
            assert raised.value.reason is MapRefusal.MALFORMED_IMAGE, name

    def test_malformed_sidecars_are_refused(self, tmp_path: Path) -> None:
        base = SIDECAR.read_text(encoding="utf-8")
        mutations = {
            "traversal": ("image: workbench_household_v0.2.pgm", "image: ../workbench_household_v0.2.pgm"),
            "unknown_key": ("revision: workbench-household-v0.2-map-1", "revision: x\nsurprise: 1"),
            "missing_key": ("resolution: 0.05", "# resolution removed"),
            "duplicate_key": ("resolution: 0.05", "resolution: 0.05\nresolution: 0.05"),
            "free_above_occupied": ("free_thresh: 0.196", "free_thresh: 0.9"),
            "bad_negate": ("negate: 0", "negate: 2"),
            "naive_generated": ("generated_at: 2026-11-13T18:32:33Z", "generated_at: 2026-11-13T18:32:33"),
            "half_staleness": ("stale_after_s: 86400", "# stale_after_s removed"),
            "bad_json_line": ("resolution: 0.05", "resolution 0.05"),
        }
        for name, (old, new) in mutations.items():
            sidecar = tmp_path / f"{name}.yaml"
            sidecar.write_text(base.replace(old, new), encoding="utf-8")
            shutil.copy2(PGM, tmp_path / PGM.name)
            with pytest.raises(MapLoadError) as raised:
                load_occupancy_map(sidecar)
            assert raised.value.reason is MapRefusal.MALFORMED_SIDECAR, name

    def test_missing_image_and_nonpositive_resolution_are_refused(self, tmp_path: Path) -> None:
        sidecar, image = copy_map(tmp_path)
        image.unlink()
        with pytest.raises(MapLoadError) as raised:
            load_occupancy_map(sidecar)
        assert raised.value.reason is MapRefusal.MALFORMED_IMAGE

        sidecar, image = copy_map(tmp_path / "second")
        sidecar.write_text(
            sidecar.read_text(encoding="utf-8").replace("resolution: 0.05", "resolution: 0.0"),
            encoding="utf-8",
        )
        with pytest.raises(MapLoadError) as raised:
            load_occupancy_map(sidecar)
        assert raised.value.reason is MapRefusal.MALFORMED_SIDECAR

    def test_loader_configuration_is_validated(self) -> None:
        with pytest.raises(ValueError):
            load_occupancy_map(SIDECAR, max_pgm_bytes=0)
        with pytest.raises(ValueError):
            load_occupancy_map(SIDECAR, max_sidecar_bytes=0)
