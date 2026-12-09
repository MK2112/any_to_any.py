import threading
import utils.prog_logger as prog_mod

from utils.prog_logger import ProgLogger

# ProgLogger tests for bars_callback
# without invoking the actual tqdm bars or time delays


class MockTqdm:
    def __init__(
        self, total=None, unit=None, dynamic_ncols=None, leave=None, disable=None
    ):
        self.total = total
        self.unit = unit
        self.dynamic_ncols = dynamic_ncols
        self.leave = leave
        self.disable = disable
        self.updated = []
        self.closed = False

    def update(self, delta):
        self.updated.append(delta)

    def close(self):
        self.closed = True


def test_init_without_job_does_not_touch_shared_dict():
    shared = {}
    logger = ProgLogger(job_id=None, shared_progress_dict=shared)
    assert logger.job_id is None
    assert shared == {}


def test_init_with_job_initializes_shared_state():
    shared = {}
    logger = ProgLogger(job_id="job-1", shared_progress_dict=shared)
    assert logger.job_id == "job-1"
    assert shared["job-1"]["status"] == "starting"
    assert shared["job-1"]["progress"] == 0


def test_format_time_handles_none_and_negative():
    logger = ProgLogger()
    assert logger._format_time(None) is None
    assert logger._format_time(-1) is None


def test_format_time_formats_seconds_minutes_hours():
    logger = ProgLogger()
    assert logger._format_time(8) == "8s"
    assert logger._format_time(75) == "1m 15s"
    assert logger._format_time(3661) == "1h 1m 1s"


def test_bars_callback_returns_when_bar_missing(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    logger = ProgLogger()
    logger.bars.clear()
    logger.bars_callback("encode", "index", 1, old_value=0)
    assert logger.tqdm_bar is None


def test_bars_callback_ignores_non_index_updates(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    logger = ProgLogger()
    logger.bars.clear()
    logger.bars["encode"] = {"total": 10}
    logger.bars_callback("encode", "total", 10, old_value=0)
    assert logger.tqdm_bar is None


def test_bars_callback_initializes_tqdm_and_processing_status(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    shared = {}
    logger = ProgLogger(job_id="job-2", shared_progress_dict=shared)
    logger.bars.clear()
    logger.bars["encode"] = {"total": 8}

    times = iter([100.0, 100.0])
    monkeypatch.setattr(prog_mod.time, "time", lambda: next(times))
    logger.bars_callback("encode", "index", 1, old_value=0)

    assert logger.tqdm_bar is not None
    assert logger.tqdm_bar.total == 8
    assert shared["job-2"]["status"] == "processing"
    assert shared["job-2"]["total"] == 8


def test_bars_callback_updates_delta_progress(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    logger = ProgLogger()
    logger.bars.clear()
    logger.bars["encode"] = {"total": 20}

    times = iter([10.0, 10.0, 10.2])
    monkeypatch.setattr(prog_mod.time, "time", lambda: next(times))

    logger.bars_callback("encode", "index", 5, old_value=0)
    logger.bars_callback("encode", "index", 9, old_value=5)

    assert logger.tqdm_bar.updated == [5, 4]


def test_bars_callback_completion_marks_done(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    shared = {}
    logger = ProgLogger(job_id="job-3", shared_progress_dict=shared)
    logger.bars.clear()
    logger.bars["encode"] = {"total": 10}

    times = iter([200.0, 200.0, 201.0, 202.0])
    monkeypatch.setattr(prog_mod.time, "time", lambda: next(times))

    logger.bars_callback("encode", "index", 2, old_value=0)
    logger.bars_callback("encode", "index", 10, old_value=2)

    assert logger.tqdm_bar is None
    assert shared["job-3"]["status"] == "done"
    assert shared["job-3"]["progress_percent"] == 100
    assert shared["job-3"]["eta_seconds"] == 0


def test_bars_callback_zero_total_avoids_division_by_zero(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    logger = ProgLogger()
    logger.bars.clear()
    logger.bars["encode"] = {"total": 0}

    times = iter([50.0, 50.0])
    monkeypatch.setattr(prog_mod.time, "time", lambda: next(times))

    logger.bars_callback("encode", "index", 0, old_value=0)

    assert logger.tqdm_bar is None


def test_bars_callback_none_total_does_not_crash(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    shared = {}
    logger = ProgLogger(job_id="job-none-total", shared_progress_dict=shared)
    logger.bars.clear()
    logger.bars["encode"] = {"total": None}  # ProgLog stores the key as None

    logger.bars_callback("encode", "index", 3, old_value=0)

    assert shared["job-none-total"]["total"] == 0
    assert shared["job-none-total"]["status"] == "done"


def test_web_progress_none_total_does_not_crash(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    shared = {"job-none-web": {"total_files": 2}}
    logger = ProgLogger(
        job_id="job-none-web", shared_progress_dict=shared, is_web=True
    )
    logger.bars.clear()
    logger.bars["encode"] = {"total": None}

    logger.bars_callback("encode", "index", 3, old_value=0)

    assert shared["job-none-web"]["progress"] == 0
    assert shared["job-none-web"]["progress_percent"] == 0
    assert shared["job-none-web"]["status"] == "processing"


def test_set_error_sets_error_state():
    shared = {}
    logger = ProgLogger(job_id="job-4", shared_progress_dict=shared)
    logger.set_error("conversion failed")
    assert shared["job-4"]["status"] == "error"
    assert shared["job-4"]["error"] == "conversion failed"


def test_set_error_without_job_does_nothing():
    logger = ProgLogger(job_id=None, shared_progress_dict={})
    logger.set_error("irrelevant")  # Must not raise


class TrackingLock:
    def __init__(self):
        self._real = threading.RLock()
        self.entries = 0

    def __enter__(self):
        self.entries += 1
        return self._real.__enter__()

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self._real.__exit__(exc_type, exc_val, exc_tb)


class CountingLockFactory:
    def __init__(self):
        self.created = []

    def Lock(self):
        lock = TrackingLock()
        self.created.append(lock)
        return lock

    def RLock(self):
        return self.Lock()


def test_prog_logger_creates_one_lock_and_reuses_it(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    factory = CountingLockFactory()
    monkeypatch.setattr(prog_mod, "threading", factory)

    shared = {}
    logger = ProgLogger(job_id="job-lock", shared_progress_dict=shared)
    assert len(factory.created) == 1
    lock = factory.created[0]
    assert logger._lock is lock

    logger.bars.clear()
    logger.bars["encode"] = {"total": 10}
    times = iter([10.0, 10.2, 10.4])
    monkeypatch.setattr(prog_mod.time, "time", lambda: next(times))

    logger.bars_callback("encode", "index", 5, old_value=0)
    logger.bars_callback("encode", "index", 10, old_value=5)

    assert factory.created == [lock]
    assert shared["job-lock"]["status"] == "done"
    assert lock.entries >= 3

    entries_before = lock.entries
    logger.set_error("boom")
    assert lock.entries == entries_before + 1
    assert shared["job-lock"]["status"] == "error"
    assert shared["job-lock"]["error"] == "boom"


def test_prog_logger_web_mode_reuses_single_lock(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    factory = CountingLockFactory()
    monkeypatch.setattr(prog_mod, "threading", factory)

    shared = {"job-web": {"total_files": 2}}
    logger = ProgLogger(
        job_id="job-web", shared_progress_dict=shared, is_web=True
    )
    assert len(factory.created) == 1
    lock = factory.created[0]
    assert logger._lock is lock

    logger.bars.clear()
    logger.bars["bar"] = {"total": 10}

    logger.bars_callback("bar", "index", 5, old_value=0)
    logger.bars_callback("bar", "index", 10, old_value=5)

    assert factory.created == [lock]
    assert shared["job-web"]["completed_files"] == 0
    logger.file_completed(("src", "one", "mp4"))
    assert shared["job-web"]["completed_files"] == 1


def test_bars_callback_web_mode_shows_console_bar_without_done_write(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    shared = {}
    logger = ProgLogger(
        job_id="job-web-bar", shared_progress_dict=shared, is_web=True
    )
    logger.bars.clear()
    logger.bars["bar"] = {"total": 4}

    times = iter([10.0, 10.2])
    monkeypatch.setattr(prog_mod.time, "time", lambda: next(times))

    logger.bars_callback("bar", "index", 2, old_value=0)
    bar = logger.tqdm_bar
    assert bar is not None
    assert bar.total == 4
    assert bar.updated == [2]

    logger.bars_callback("bar", "index", 4, old_value=2)
    assert logger.tqdm_bar is None
    assert bar.closed is True
    assert bar.updated == [2, 2]
    assert shared["job-web-bar"]["completed_files"] == 0
    assert shared["job-web-bar"]["status"] == "processing"
    assert shared["job-web-bar"]["progress_percent"] == 99


def test_web_progress_counts_each_source_once(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    shared = {}
    logger = ProgLogger(
        job_id="job-web-files", shared_progress_dict=shared, is_web=True
    )
    shared["job-web-files"]["total_files"] = 2
    logger.bars.clear()
    logger.bars["bar"] = {"total": 10}

    logger.bars_callback("bar", "index", 5, old_value=0)
    assert shared["job-web-files"]["completed_files"] == 0
    assert shared["job-web-files"]["progress"] == 50
    assert shared["job-web-files"]["progress_percent"] == 25

    logger.file_completed(("src", "one", "mp4"))
    logger.file_completed(("src", "one", "mp4"))
    assert shared["job-web-files"]["completed_files"] == 1
    assert shared["job-web-files"]["progress"] == 100
    assert shared["job-web-files"]["progress_percent"] == 50

    logger.bars_callback("bar", "index", 10, old_value=5)
    assert shared["job-web-files"]["progress_percent"] == 99

    logger.file_completed(("src", "two", "mp4"))
    assert shared["job-web-files"]["completed_files"] == 2
    assert shared["job-web-files"]["progress_percent"] == 99


def test_web_progress_resets_when_a_new_bar_starts(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    shared = {}
    logger = ProgLogger(
        job_id="job-web-bars", shared_progress_dict=shared, is_web=True
    )
    shared["job-web-bars"]["total_files"] = 2
    logger.bars.clear()

    logger.bars["chunk"] = {"total": 10}
    logger.bars_callback("chunk", "index", 10, old_value=0)
    assert shared["job-web-bars"]["progress"] == 100
    assert shared["job-web-bars"]["progress_percent"] == 50

    logger.bars["frame_index"] = {"total": 10}
    logger.bars_callback("frame_index", "index", 0, old_value=0)
    assert shared["job-web-bars"]["progress"] == 0
    assert shared["job-web-bars"]["progress_percent"] == 0

    logger.bars_callback("frame_index", "index", 5, old_value=0)
    assert shared["job-web-bars"]["progress"] == 50
    assert shared["job-web-bars"]["progress_percent"] == 25


def test_web_progress_new_bar_first_update_does_not_inherit_old_bar(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    shared = {}
    logger = ProgLogger(
        job_id="job-web-reset", shared_progress_dict=shared, is_web=True
    )
    shared["job-web-reset"]["total_files"] = 2
    logger.bars.clear()

    logger.bars["chunk"] = {"total": 10}
    logger.bars_callback("chunk", "index", 10, old_value=0)
    assert shared["job-web-reset"]["progress"] == 100

    logger.bars["frame_index"] = {"total": 10}
    logger.bars_callback("frame_index", "index", 1, old_value=0)
    assert shared["job-web-reset"]["progress"] == 10
    assert shared["job-web-reset"]["progress_percent"] == 5


def test_update_shared_reports_aggregate_progress_across_files(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    shared = {}
    logger = ProgLogger(
        job_id="job-shared", shared_progress_dict=shared, is_web=True
    )
    shared["job-shared"]["total_files"] = 2

    logger.update_shared("one (1/5)", 1, 5)
    assert shared["job-shared"]["total"] == 200
    assert shared["job-shared"]["progress"] == 20
    assert shared["job-shared"]["progress_percent"] == 10

    logger.update_shared("one (5/5)", 5, 5)
    assert shared["job-shared"]["progress"] == 100

    logger.file_completed(("src", "one", "pdf"))
    logger.update_shared("two (1/5)", 1, 5)
    assert shared["job-shared"]["progress"] == 120
    assert shared["job-shared"]["progress_percent"] == 60


def test_bars_callback_guards_bar_state_even_for_ignored_updates(monkeypatch):
    factory = CountingLockFactory()
    monkeypatch.setattr(prog_mod, "threading", factory)
    logger = ProgLogger()
    lock = factory.created[0]
    logger.bars.clear()

    entries = lock.entries
    logger.bars_callback("missing", "index", 1, old_value=0)

    assert lock.entries == entries + 1


def test_web_progress_reads_shared_state_under_lock(monkeypatch):
    monkeypatch.setattr(prog_mod, "tqdm", MockTqdm)
    lock = threading.RLock()

    class GuardedDict(dict):
        def get(self, key, default=None):
            assert lock._is_owned(), "shared progress read without the lock"
            return super().get(key, default)

    logger = ProgLogger()
    logger._lock = lock
    logger.job_id = "job-guarded"
    logger.is_web = True
    logger.shared_progress_dict = GuardedDict(
        {"job-guarded": {"total_files": 2, "progress": 0, "status": "processing"}}
    )
    shared = logger.shared_progress_dict
    shared["job-guarded"]["total_files"] = 2
    logger.bars.clear()
    logger.bars["bar"] = {"total": 10}

    logger.bars_callback("bar", "index", 5, old_value=0)

    assert shared["job-guarded"]["progress"] == 50
    assert shared["job-guarded"]["progress_percent"] == 25
