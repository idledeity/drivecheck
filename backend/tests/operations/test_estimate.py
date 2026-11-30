"""Operation time estimates (operations.estimate + each operation's hooks)."""

import pytest

from drives.drive_models import DriveContext, DriveDescriptor, DriveTraits, DriveType
from operations.catalog.badblocks_write_test import BadblocksWriteTestOperation
from operations.catalog.dd_read_test import DDReadTestOperation
from operations.catalog.dd_write_test import DDWriteTestOperation
from operations.catalog.debug.debug_sleep import DebugSleepOperation
from operations.catalog.secure_erase import SecureEraseOperation
from operations.catalog.smart_self_test_long import SmartSelfTestLongOperation
from operations.catalog.smart_self_test_short import SmartSelfTestShortOperation
from operations.estimate import DriveFacts, PastRun
from operations.operation import validate_params

TB = 10**12
CAPACITY = 6 * TB
ATA_REPORT = {"ata_smart_data": {"self_test": {"polling_minutes": {"short": 2, "extended": 600, "conveyance": 5}}}}
SCSI_REPORT = {"scsi_extended_self_test_seconds": 40000}


def _context(capacity=CAPACITY, drive_type=DriveType.HDD):
    return DriveContext(
        guid="g",
        descriptor=DriveDescriptor(device_name="/dev/sdx", access_type="sat", info_name="/dev/sdx"),
        traits=DriveTraits(capacity_bytes=capacity, drive_type=drive_type),
    )


def _estimate(op, params=None, smartctl=None, runs=(), context=None):
    merged = validate_params(op.params, params or {})
    return op.estimate(context or _context(), merged, DriveFacts(smartctl, list(runs)))


def _dd_read(bytes_read, seconds):
    return PastRun(DDReadTestOperation, {}, {"bytes_read": bytes_read}, seconds)


def test_self_test_uses_the_drives_stated_time():
    est = _estimate(SmartSelfTestLongOperation, smartctl=ATA_REPORT)
    assert est.seconds == 600 * 60
    assert "states" in est.basis
    assert _estimate(SmartSelfTestShortOperation, smartctl=ATA_REPORT).seconds == 120
    assert _estimate(SmartSelfTestLongOperation, smartctl=SCSI_REPORT).seconds == 40000


def test_self_test_prefers_its_last_run_on_the_drive():
    runs = [PastRun(SmartSelfTestShortOperation, {}, {}, 90),
            PastRun(SmartSelfTestLongOperation, {}, {}, 27627),
            PastRun(SmartSelfTestLongOperation, {}, {}, 1)]
    est = _estimate(SmartSelfTestLongOperation, smartctl=ATA_REPORT, runs=runs)
    assert est.seconds == 27627
    assert "last run" in est.basis


def test_self_test_without_anything_to_go_on():
    # SCSI states no Short time.
    assert _estimate(SmartSelfTestShortOperation, smartctl=SCSI_REPORT) is None
    assert _estimate(SmartSelfTestLongOperation) is None


def test_surface_rate_from_the_stated_long_time():
    # 6 TB over 40000 s = 150 MB/s; a full read takes the same 40000 s.
    est = _estimate(DDReadTestOperation, smartctl=SCSI_REPORT)
    assert est.seconds == pytest.approx(40000)
    assert "150 MB/s" in est.basis and "Long self-test" in est.basis


def test_dd_scales_with_the_bytes_it_will_copy():
    # 1 MiB blocks, 100000 of them, at 150 MB/s.
    est = _estimate(DDReadTestOperation, {"count": 100000}, smartctl=SCSI_REPORT)
    assert est.seconds == pytest.approx(100000 * 1048576 / 150e6)
    # Skipping into the drive leaves less to read.
    half = _estimate(DDReadTestOperation, {"skip": CAPACITY // 2 // 1048576}, smartctl=SCSI_REPORT)
    assert half.seconds == pytest.approx(20000, rel=0.001)


def test_passes_multiply_the_work():
    one = _estimate(BadblocksWriteTestOperation, smartctl=SCSI_REPORT).seconds
    assert one == pytest.approx(8 * 40000)
    assert _estimate(BadblocksWriteTestOperation, {"passes": 2}, smartctl=SCSI_REPORT).seconds == pytest.approx(2 * one)
    # Two random passes plus the zero fill: three full writes.
    assert _estimate(SecureEraseOperation, {"passes": 2}, smartctl=SCSI_REPORT).seconds == pytest.approx(3 * 40000)
    assert _estimate(SecureEraseOperation, {"passes": 2, "zero_fill": False}, smartctl=SCSI_REPORT).seconds == pytest.approx(2 * 40000)


def test_own_last_run_beats_other_runs_and_the_stated_time():
    runs = [PastRun(SmartSelfTestLongOperation, {}, {}, 30000),  # 200 MB/s, newest
            _dd_read(CAPACITY, 34787)]                           # 172.5 MB/s
    est = _estimate(DDReadTestOperation, smartctl=SCSI_REPORT, runs=runs)
    assert est.seconds == pytest.approx(34787)
    assert "its last run" in est.basis


def test_another_operations_run_gives_the_speed_when_this_one_never_ran():
    runs = [_dd_read(CAPACITY, 30000)]  # 200 MB/s
    est = _estimate(DDWriteTestOperation, smartctl=SCSI_REPORT, runs=runs)
    assert est.seconds == pytest.approx(30000)
    assert "Read Test (dd)" in est.basis
    # A finished Long self-test read the whole drive too.
    est = _estimate(BadblocksWriteTestOperation, runs=[PastRun(SmartSelfTestLongOperation, {}, {}, 37184)])
    assert est.seconds == pytest.approx(8 * 37184)
    # badblocks' own run: 8 surface passes a pass.
    bb = PastRun(BadblocksWriteTestOperation, {}, {"passes": 1}, 320000)
    assert _estimate(DDReadTestOperation, runs=[bb]).seconds == pytest.approx(40000)


def test_short_or_quick_runs_dont_count_as_speed_samples():
    # Under a tenth of the drive (cache, outer tracks), or too quick to time.
    runs = [_dd_read(9_445_572_608, 47), _dd_read(CAPACITY // 5, 30)]
    est = _estimate(DDReadTestOperation, smartctl=SCSI_REPORT, runs=runs)
    assert est.seconds == pytest.approx(40000)


def test_no_speed_or_capacity_means_no_estimate():
    assert _estimate(DDReadTestOperation) is None
    assert _estimate(BadblocksWriteTestOperation, smartctl=SCSI_REPORT, context=_context(capacity=None)) is None


def test_debug_sleep_takes_its_duration():
    assert _estimate(DebugSleepOperation, {"duration": 90}).seconds == 90


def test_to_dict_rounds():
    assert _estimate(DebugSleepOperation, {"duration": 90}).to_dict() == {"seconds": 90, "basis": "Its Duration setting."}
