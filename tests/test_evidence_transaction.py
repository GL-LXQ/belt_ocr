from pathlib import Path

import pytest

from src.evidence_storage import save_evidence_images
from src.models import CycleFrame
from src.repo.cycle_record_repo import CycleRecord
from src.runtime.machine_runtime import MachineRuntime


def create_cycle_frame(frame_id: str) -> CycleFrame:
    return CycleFrame(
        cycle_id="cycle-1",
        capture_id="capture-1",
        camera_serial="camera-1",
        frame_id=frame_id,
        captured_at="2026-10-11T00:00:00+00:00",
        captured_monotonic=1.0,
        camera_frame=object(),
    )


def create_cycle_record(evidence_directory: Path) -> CycleRecord:
    return CycleRecord(
        machine_id="machine-1",
        cycle_id="cycle-1",
        start_time="2026-10-11T00:00:00+00:00",
        finish_time="2026-10-11T00:00:01+00:00",
        recognized_lines=("ABC",),
        final_frequency_hz=1.0,
        measurement_frequencies=(),
        evidence_directory=evidence_directory,
        needs_review=False,
        review_reason=None,
    )


def test_database_failure_cleans_only_new_images_and_empty_directories(tmp_path: Path) -> None:
    evidence_root = tmp_path / "evidence"
    existing_directory = evidence_root / "2026-10-11" / "existing-cycle"
    existing_directory.mkdir(parents=True)
    existing_image = existing_directory / "existing.jpg"
    existing_image.write_bytes(b"existing")

    current_directory = evidence_root / "2026-10-11" / "new-cycle"
    frame = create_cycle_frame("new-frame")
    runtime = MachineRuntime.__new__(MachineRuntime)
    runtime.camera = type("CameraStub", (), {"encode_image": lambda _, frame: b"new"})()
    runtime.database = type(
        "DatabaseStub",
        (),
        {"write_cycle_record": lambda _, record: (_ for _ in ()).throw(RuntimeError("database locked"))},
    )()

    with pytest.raises(RuntimeError, match="database locked"):
        runtime.save_evidence_images_and_cycle_record(
            create_cycle_record(current_directory),
            (frame,),
        )

    assert not current_directory.exists()
    assert existing_image.read_bytes() == b"existing"


def test_existing_images_are_not_reported_as_new(tmp_path: Path) -> None:
    evidence_directory = tmp_path / "evidence" / "cycle"
    evidence_directory.mkdir(parents=True)
    existing_image = evidence_directory / "frame-1.jpg"
    existing_image.write_bytes(b"existing")

    result = save_evidence_images(
        evidence_directory,
        (create_cycle_frame("frame-1"),),
        lambda frame: b"replacement",
    )

    assert result.created_image_paths == ()
    assert result.created_directory_paths == ()
    assert existing_image.read_bytes() == b"existing"
