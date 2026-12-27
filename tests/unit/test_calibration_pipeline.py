"""Issue #554: calibration pipeline producing signed-evidence revisions.

The producer turns one recorded capture into the unchanged ``CalibrationRecord``
shape plus an evidence document with capture digest, intrinsics, residuals,
sample count and expiry. Every test here drives the simulated capture; no
physical camera, target or instrument is claimed.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "libs/contracts"), str(ROOT / "services/perception")]

from workbench_contracts import ClockId
from workbench_perception import CalibrationRecord, ObservationIngestionAdapter, ObservationRejected
from workbench_perception.calibration import (
    ApprovedCalibration,
    CalibrationBundleError,
    CalibrationCaptureError,
    CalibrationError,
    CalibrationProcedureError,
    CalibrationPromotionError,
    CalibrationRegister,
    CalibrationResidualExceeded,
    CalibrationRevisionCollision,
    load_bundle,
    load_procedure,
    produce_calibration,
)

CAPTURE = ROOT / "hardware/calibration/captures/simulated_camera_01_v1.json"
PROCEDURE = ROOT / "hardware/calibration/procedures/pinhole-eye-in-hand-v1.json"
COMMITTED_BUNDLE = ROOT / "hardware/calibration/produced/simulated_camera_01_v1"
GENERATOR = ROOT / "hardware/calibration/tools/generate_simulated_capture.py"

# Expected inverse of the first simulated view (target->camera), rounded from
# the generator's documented ground truth. The fitted record is compared with it.
EXPECTED_TRANSLATION_M = (0.086192789, -0.291476231, -0.652696261)
EXPECTED_ROTATION_XYZW = (-0.208084785, -0.058646652, 0.012500091, 0.976270987)
TRUE_INTRINSICS = {"fx": 610.5, "fy": 612.25, "cx": 318.75, "cy": 242.5}


def copy_bundle(tmp_path: Path) -> Path:
    destination = tmp_path / "bundle"
    shutil.copytree(COMMITTED_BUNDLE, destination)
    return destination


def write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def capture_payload() -> dict[str, object]:
    return json.loads(CAPTURE.read_text(encoding="utf-8"))


class TestCalibrationProducer:
    def test_calibration_recovers_intrinsics_transform_and_reproduces_record_bytes(self, tmp_path: Path) -> None:
        first = produce_calibration(capture_path=CAPTURE, procedure_path=PROCEDURE, output_dir=tmp_path / "a")
        second = produce_calibration(capture_path=CAPTURE, procedure_path=PROCEDURE, output_dir=tmp_path / "b")

        for name in ("record.json", "evidence.json", "raw_capture.json"):
            assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes(), name
        assert first.record_bytes == second.record_bytes
        assert first.evidence == second.evidence
        assert first.record.revision == second.record.revision
        assert first.record.revision.startswith("cal-camera-01-pinhole-eye-in-hand-v1-")
        assert first.record.source_frame == "camera_optical"
        assert first.record.target_frame == "workbench"
        assert first.record.clock_id is ClockId.WALL

        for actual, expected in zip(first.record.translation_m, EXPECTED_TRANSLATION_M, strict=True):
            assert actual == pytest.approx(expected, abs=1e-3)
        for actual, expected in zip(first.record.rotation_xyzw, EXPECTED_ROTATION_XYZW, strict=True):
            assert actual == pytest.approx(expected, abs=1e-3)

        evidence = first.evidence
        assert evidence.capture_class == "simulated"
        assert evidence.instrument_id is None
        assert evidence.raw_capture_ref == "hardware/calibration/captures/simulated_camera_01_v1.json"
        assert evidence.raw_capture_sha256 == hashlib.sha256(CAPTURE.read_bytes()).hexdigest()
        assert evidence.record_sha256 == hashlib.sha256(first.record_bytes).hexdigest()
        assert evidence.sample_count == 240
        assert evidence.extrinsic_sample_count == 40
        assert evidence.view_count == 6
        assert evidence.captured_at == "2026-12-01T00:00:00Z"
        assert evidence.expires_at == "2026-12-31T00:00:00Z"
        for key, expected in TRUE_INTRINSICS.items():
            assert evidence.intrinsics[key] == pytest.approx(expected, abs=1.0)
        assert 0.0 < evidence.reprojection_residual_px < 1.0
        assert 0.0 < evidence.transform_residual_m < 0.005
        assert evidence.pose_coverage_m["x_span_m"] >= 0.25
        assert evidence.pose_coverage_m["y_span_m"] >= 0.14
        assert evidence.pose_coverage_m["z_span_m"] >= 0.08

    def test_calibration_committed_bundle_and_generator_reproduce_bytes(self, tmp_path: Path) -> None:
        produced = produce_calibration(capture_path=CAPTURE, procedure_path=PROCEDURE, output_dir=tmp_path / "run")
        assert produced.record_bytes == (COMMITTED_BUNDLE / "record.json").read_bytes()
        assert produced.evidence.as_dict() == json.loads((COMMITTED_BUNDLE / "evidence.json").read_text())
        assert (tmp_path / "run" / "raw_capture.json").read_bytes() == (
            COMMITTED_BUNDLE / "raw_capture.json"
        ).read_bytes()

        spec = importlib.util.spec_from_file_location("generate_simulated_capture", GENERATOR)
        module = importlib.util.module_from_spec(spec)
        assert spec is not None and spec.loader is not None
        spec.loader.exec_module(module)
        assert module.render_capture() == CAPTURE.read_bytes()

    def test_calibration_residual_above_threshold_is_refused_with_the_measured_value(self, tmp_path: Path) -> None:
        payload = capture_payload()
        for index, sample in enumerate(payload["samples"]):
            sample["pixel"] = [sample["pixel"][0] + (4.0 if index % 2 else -4.0), sample["pixel"][1]]
        noisy_capture = tmp_path / "noisy_capture.json"
        write_json(noisy_capture, payload)

        with pytest.raises(CalibrationResidualExceeded) as raised:
            produce_calibration(
                capture_path=noisy_capture,
                procedure_path=PROCEDURE,
                output_dir=tmp_path / "out",
            )

        assert raised.value.reprojection_residual_px > 1.0
        assert "reprojection" in str(raised.value)
        assert f"{raised.value.reprojection_residual_px:.6f}" in str(raised.value)
        assert not (tmp_path / "out").exists(), "a refused calibration writes no partial bundle"

    def test_calibration_coverage_target_and_extrinsic_view_are_enforced(self, tmp_path: Path) -> None:
        base = capture_payload()

        too_few_views = {**base, "samples": [s for s in base["samples"] if s["view_id"] in {"view-0", "view-1"}]}
        path = tmp_path / "two_views.json"
        write_json(path, too_few_views)
        with pytest.raises(CalibrationCaptureError, match="views"):
            produce_calibration(capture_path=path, procedure_path=PROCEDURE, output_dir=tmp_path / "o1")

        wrong_target = {**base, "target_type": "aruco-single-marker"}
        path = tmp_path / "wrong_target.json"
        write_json(path, wrong_target)
        with pytest.raises(CalibrationCaptureError, match="target_type"):
            produce_calibration(capture_path=path, procedure_path=PROCEDURE, output_dir=tmp_path / "o2")

        missing_extrinsic = {**base, "samples": [s for s in base["samples"] if s["view_id"] != "view-0"]}
        path = tmp_path / "missing_extrinsic.json"
        write_json(path, missing_extrinsic)
        with pytest.raises(CalibrationCaptureError, match="extrinsic_view_id"):
            produce_calibration(capture_path=path, procedure_path=PROCEDURE, output_dir=tmp_path / "o3")

        few_extrinsic = {
            **base,
            "samples": [s for s in base["samples"] if s["view_id"] != "view-0" or s["target_id"].endswith(("-0",))]
            + [s for s in base["samples"] if s["view_id"] == "view-0"][:4],
        }
        path = tmp_path / "few_extrinsic.json"
        write_json(path, few_extrinsic)
        with pytest.raises(CalibrationCaptureError, match="extrinsic view"):
            produce_calibration(capture_path=path, procedure_path=PROCEDURE, output_dir=tmp_path / "o4")

        flat_board = json.loads(json.dumps(base))
        for sample in flat_board["samples"]:
            if sample["view_id"] == "view-0":
                sample["camera_point_m"] = [sample["camera_point_m"][0], sample["camera_point_m"][1], 0.72]
        path = tmp_path / "flat_board.json"
        write_json(path, flat_board)
        with pytest.raises(CalibrationCaptureError, match="coverage"):
            produce_calibration(capture_path=path, procedure_path=PROCEDURE, output_dir=tmp_path / "o5")

    def test_calibration_revision_collision_is_refused_not_overwritten(self, tmp_path: Path) -> None:
        output = tmp_path / "bundle"
        produce_calibration(capture_path=CAPTURE, procedure_path=PROCEDURE, output_dir=output)
        tampered = b'{"tampered":true}\n'
        (output / "record.json").write_bytes(tampered)

        with pytest.raises(CalibrationRevisionCollision, match="different bytes"):
            produce_calibration(capture_path=CAPTURE, procedure_path=PROCEDURE, output_dir=output)

        assert (output / "record.json").read_bytes() == tampered, "the existing revision was overwritten"

        partial = tmp_path / "partial"
        partial.mkdir()
        (partial / "record.json").write_bytes(b"{}")
        with pytest.raises(CalibrationRevisionCollision, match="partial"):
            produce_calibration(capture_path=CAPTURE, procedure_path=PROCEDURE, output_dir=partial)

    def test_calibration_procedure_must_state_coverage_residual_and_target_before_data(self, tmp_path: Path) -> None:
        procedure, _raw = load_procedure(PROCEDURE)
        payload = procedure.as_dict()
        candidates = (
            {**payload, "required_target_type": ""},
            {**payload, "acceptance_residual_px": 0},
            {**payload, "acceptance_residual_m": -1},
            {**payload, "minimum_view_count": 2},
            {**payload, "minimum_extrinsic_sample_count": 2},
            {**payload, "expiry_days": 0},
            {**payload, "clock_id": "monotonic"},
            {**payload, "unexpected": 1},
            {key: value for key, value in payload.items() if key != "acceptance_residual_m"},
        )
        for index, candidate in enumerate(candidates):
            path = tmp_path / f"procedure-{index}.json"
            write_json(path, candidate)
            with pytest.raises(CalibrationProcedureError):
                load_procedure(path)


class TestCalibrationBundleIntegrity:
    def test_calibration_bundle_tampering_and_corruption_are_detected(self, tmp_path: Path) -> None:
        directory = copy_bundle(tmp_path)
        raw = (directory / "raw_capture.json").read_bytes()
        (directory / "raw_capture.json").write_bytes(raw[:-2] + b"}]")
        with pytest.raises(CalibrationBundleError):
            load_bundle(directory)

        directory = tmp_path / "edited_evidence"
        shutil.copytree(COMMITTED_BUNDLE, directory)
        evidence = json.loads((directory / "evidence.json").read_text())
        evidence["reprojection_residual_px"] = 0.000001
        write_json(directory / "evidence.json", evidence)
        with pytest.raises(CalibrationBundleError, match="residual"):
            load_bundle(directory)

        directory = tmp_path / "edited_record"
        shutil.copytree(COMMITTED_BUNDLE, directory)
        record = json.loads((directory / "record.json").read_text())
        record["translation_m"][0] += 0.1
        (directory / "record.json").write_text(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
        with pytest.raises(CalibrationBundleError):
            load_bundle(directory)

        directory = tmp_path / "missing"
        with pytest.raises(CalibrationError):
            load_bundle(directory)

    def test_calibration_simulated_bundle_cannot_be_promoted_or_relabelled_physical(self, tmp_path: Path) -> None:
        bundle = load_bundle(COMMITTED_BUNDLE)
        assert bundle.evidence.capture_class == "simulated"
        with pytest.raises(CalibrationPromotionError, match="cannot be promoted"):
            bundle.promote_to_physical()

        directory = copy_bundle(tmp_path)
        evidence = json.loads((directory / "evidence.json").read_text())
        evidence["capture_class"] = "physical"
        evidence["instrument_id"] = "fixture-instrument-01"
        write_json(directory / "evidence.json", evidence)
        with pytest.raises(CalibrationPromotionError, match="raw capture"):
            load_bundle(directory)

        capture = capture_payload()
        capture["capture_class"] = "physical"
        capture["instrument"] = None
        path = tmp_path / "fake_physical_capture.json"
        write_json(path, capture)
        with pytest.raises(CalibrationCaptureError, match="instrument"):
            produce_calibration(capture_path=path, procedure_path=PROCEDURE, output_dir=tmp_path / "out")

    def test_calibration_register_is_idempotent_and_refuses_a_conflicting_revision(self) -> None:
        bundle = load_bundle(COMMITTED_BUNDLE)
        register = CalibrationRegister()
        register.register(bundle)
        register.register(bundle)  # identical bytes are idempotent
        assert register.bundles == (bundle,)

        conflicting_record = CalibrationRecord(
            camera_id=bundle.record.camera_id,
            revision=bundle.record.revision,
            source_frame=bundle.record.source_frame,
            target_frame=bundle.record.target_frame,
            clock_id=bundle.record.clock_id,
            translation_m=(
                bundle.record.translation_m[0] + 0.5,
                bundle.record.translation_m[1],
                bundle.record.translation_m[2],
            ),
            rotation_xyzw=bundle.record.rotation_xyzw,
        )
        conflicting_record_bytes = (
            json.dumps(
                {
                    "camera_id": conflicting_record.camera_id,
                    "revision": conflicting_record.revision,
                    "source_frame": conflicting_record.source_frame,
                    "target_frame": conflicting_record.target_frame,
                    "clock_id": conflicting_record.clock_id.value,
                    "translation_m": list(conflicting_record.translation_m),
                    "rotation_xyzw": list(conflicting_record.rotation_xyzw),
                    "pose_units": conflicting_record.pose_units,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        conflicting_evidence = replace(
            bundle.evidence,
            record_sha256=hashlib.sha256(conflicting_record_bytes).hexdigest(),
            content_digest=hashlib.sha256(conflicting_record_bytes + b"\n" + bundle.raw_capture_bytes).hexdigest(),
        )
        conflicting = ApprovedCalibration(
            record=conflicting_record,
            evidence=conflicting_evidence,
            record_bytes=conflicting_record_bytes,
            raw_capture_bytes=bundle.raw_capture_bytes,
            raw_capture=bundle.raw_capture,
        )
        with pytest.raises(CalibrationRevisionCollision, match="already exists"):
            register.register(conflicting)
        assert register.bundles == (bundle,), "the existing revision was not replaced"


class TestCalibrationIngestion:
    @staticmethod
    def observation_record(*, observed_at: str, evidence_ref: str = "frame://camera-01/cal-001") -> dict[str, object]:
        return {
            "observation_id": "obs-cal-001",
            "run_id": "run-calibration",
            "entity_id": "red_block",
            "entity_type": "block",
            "pose": {
                "frame_id": "camera_optical",
                "position": {"x": 0.2, "y": 0.1, "z": 0.5},
                "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
            },
            "confidence": 0.95,
            "detector": "apriltag",
            "observed_at": observed_at,
            "clock_id": "wall",
            "source": "camera-01",
            "evidence_refs": [evidence_ref],
        }

    def test_calibration_expired_absent_and_wrong_camera_revisions_are_refused(self) -> None:
        register = CalibrationRegister.load([COMMITTED_BUNDLE])
        bundle = register.bundles[0]
        revision = bundle.record.revision
        fresh_now = datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)
        expired_now = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)

        delivered = []
        fresh_adapter = ObservationIngestionAdapter(
            now=lambda _clock_id: fresh_now,
            sink=delivered.append,
            maximum_age=timedelta(seconds=2),
            **register.adapter_kwargs(),  # type: ignore[arg-type]
        )
        event = fresh_adapter.ingest(
            self.observation_record(observed_at="2026-12-20T00:00:00Z"),
            camera_id="camera-01",
            calibration_revision=revision,
            pose_units="m",
            sequence_no=0,
        )
        assert event.payload["calibration_revision"] == revision
        assert delivered == [event]
        assert event.payload["pose"]["frame_id"] == "workbench"

        expired_adapter = ObservationIngestionAdapter(
            now=lambda _clock_id: expired_now,
            maximum_age=timedelta(seconds=2),
            **register.adapter_kwargs(),  # type: ignore[arg-type]
        )
        with pytest.raises(ObservationRejected, match="expired"):
            expired_adapter.ingest(
                self.observation_record(observed_at="2027-01-01T00:00:00Z"),
                camera_id="camera-01",
                calibration_revision=revision,
                pose_units="m",
                sequence_no=0,
            )
        with pytest.raises(ObservationRejected, match="unknown calibration revision"):
            fresh_adapter.ingest(
                self.observation_record(observed_at="2026-12-20T00:00:00Z", evidence_ref="frame://camera-01/cal-002"),
                camera_id="camera-01",
                calibration_revision="cal-absent",
                pose_units="m",
                sequence_no=1,
            )
        with pytest.raises(ObservationRejected, match="unknown calibration revision"):
            fresh_adapter.ingest(
                self.observation_record(observed_at="2026-12-20T00:00:00Z", evidence_ref="frame://camera-01/cal-003"),
                camera_id="camera-02",
                calibration_revision=revision,
                pose_units="m",
                sequence_no=2,
            )

    def test_calibration_expiry_configuration_rejects_unknown_or_naive_values(self) -> None:
        register = CalibrationRegister.load([COMMITTED_BUNDLE])
        calibrations = list(register.calibrations)
        revision = calibrations[0].revision
        now = lambda _clock_id: datetime(2026, 12, 20, tzinfo=UTC)  # noqa: E731

        with pytest.raises(ValueError, match="unknown calibration"):
            ObservationIngestionAdapter(
                calibrations,
                now=now,
                calibration_expiries={("camera-99", revision): datetime(2027, 1, 1, tzinfo=UTC)},
            )
        with pytest.raises(ValueError, match="timezone"):
            ObservationIngestionAdapter(
                calibrations,
                now=now,
                calibration_expiries={("camera-01", revision): datetime(2027, 1, 1)},
            )
        with pytest.raises(ValueError, match="ISO-8601"):
            ObservationIngestionAdapter(
                calibrations,
                now=now,
                calibration_expiries={("camera-01", revision): "not-a-date"},
            )
        with pytest.raises(ValueError, match="datetime or ISO-8601"):
            ObservationIngestionAdapter(
                calibrations,
                now=now,
                calibration_expiries={("camera-01", revision): 123},  # type: ignore[dict-item]
            )
