import sys
import time
import threading
from tqdm import tqdm
from proglog import ProgressBarLogger


class ProgLogger(ProgressBarLogger):
    # Custom logger extracting progress info from moviepy video processing operations.
    # Optionally writes progress to a shared dict for web reporting
    def __init__(
        self,
        job_id=None,
        shared_progress_dict=None,
        is_web: bool = False,
        progress_lock=None,
    ):
        super().__init__()
        self.start_time, self.last_print_time = None, None
        self.print_interval = 0.1  # Frequency of progress updates [s]
        self.tqdm_bar = None
        self.current_bar = None
        self.job_id = job_id
        self.shared_progress_dict = shared_progress_dict
        self.is_web = is_web
        self.completed_files = 0
        self._completed_sources = set()
        self._file_progress = 0
        self._lock = progress_lock if progress_lock is not None else threading.RLock()
        if self.job_id and self.shared_progress_dict is not None:
            with self._lock:
                total_files = 1
                existing = self.shared_progress_dict.get(self.job_id)
                if isinstance(existing, dict):
                    try:
                        total_files = max(1, int(existing.get("total_files", 1)))
                    except (TypeError, ValueError):
                        total_files = 1
                self.shared_progress_dict[self.job_id] = {
                    "progress": 0,
                    "total": total_files * 100,
                    "total_files": total_files,
                    "completed_files": 0,
                    "status": "starting",
                    "error": None,
                    "eta_seconds": None,
                    "time_remaining": None,
                }

    def _format_time(self, seconds):
        # Converting seconds to more readable format (e.g., '2 min 30s')
        if seconds is None or seconds < 0:
            return None
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)

        if hours > 0:
            return f"{hours}h {minutes}m {secs}s"
        elif minutes > 0:
            return f"{minutes}m {secs}s"
        else:
            return f"{secs}s"

    def bars_callback(self, bar, attr, value, old_value=None):
        with self._lock:
            self._bars_callback_locked(bar, attr, value, old_value)

    def _bars_callback_locked(self, bar, attr, value, old_value=None):
        current_time = time.time()

        if bar not in self.bars:
            return

        if attr != "index":
            return

        # Reset per new bar to ensure progress shows across multiple conversions
        if self.current_bar != bar:
            if self.tqdm_bar is not None:
                self.tqdm_bar.close()
            self.tqdm_bar = None
            self.start_time = None
            self.last_print_time = None
            self.current_bar = bar
            self._file_progress = 0

        if self.is_web:
            self._update_web_progress(bar, value, current_time)

        # Init progress tracking if this is a first update
        if self.start_time is None:
            self.start_time = current_time
            self.last_print_time = self.start_time
            total = self.bars[bar].get("total") or 0

            self.tqdm_bar = tqdm(
                total=total,
                unit="chunks",
                dynamic_ncols=True,
                leave=False,
                disable=True if sys.stderr is None else None,
            )

            if (
                not self.is_web
                and self.job_id
                and self.shared_progress_dict is not None
            ):
                with self._lock:
                    self.shared_progress_dict[self.job_id] = {
                        "progress": 0,
                        "total": total,
                        "status": "processing",
                        "error": None,
                        "started_at": current_time,
                        "last_updated": current_time,
                        "current_bar": bar,
                    }

        # Calculate progress percentage
        total = self.bars[bar].get("total") or 0
        if isinstance(total, (int, float)) and total > 0:
            progress_percent = int((value / total) * 100)
        else:
            progress_percent = 0

        # Calculate ETA
        eta_seconds = None
        time_remaining = None
        if value > 0 and total > 0 and self.start_time is not None:
            elapsed = current_time - self.start_time
            progress_ratio = value / total
            if progress_ratio > 0:
                total_time_estimate = elapsed / progress_ratio
                eta_seconds = total_time_estimate - elapsed
                if eta_seconds > 0:
                    time_remaining = self._format_time(eta_seconds)

        # Update tqdm progress bar
        if value > (old_value or 0):
            if self.tqdm_bar:
                self.tqdm_bar.update(value - (old_value or 0))

            # Update web progress, but not too frequently to reduce overhead
            if (
                not self.is_web and current_time - self.last_print_time >= 0.1
            ):  # Update at most 10 times per second
                self.last_print_time = current_time
                if self.job_id and self.shared_progress_dict is not None:
                    with self._lock:
                        if self.job_id in self.shared_progress_dict:
                            self.shared_progress_dict[self.job_id].update(
                                {
                                    "progress": value,
                                    "total": total,
                                    "status": "processing",
                                    "last_updated": current_time,
                                    "current_bar": bar,
                                    "progress_percent": progress_percent,
                                    "eta_seconds": eta_seconds,
                                    "time_remaining": time_remaining,
                                }
                            )
                            self.shared_progress_dict[self.job_id] = dict(
                                self.shared_progress_dict[self.job_id]
                            )

        if value >= total and self.tqdm_bar:
            self.tqdm_bar.close()
            elapsed_snapshot = self.start_time
            self.tqdm_bar, self.start_time, self.last_print_time = None, None, None
            if (
                not self.is_web
                and self.job_id
                and self.shared_progress_dict is not None
            ):
                with self._lock:
                    if self.job_id in self.shared_progress_dict:
                        total_elapsed = None
                        if elapsed_snapshot is not None:
                            total_elapsed = current_time - elapsed_snapshot

                        self.shared_progress_dict[self.job_id].update(
                            {
                                "progress": value,
                                "total": total,
                                "status": "done",
                                "completed_at": current_time,
                                "last_updated": current_time,
                                "progress_percent": 100,
                                "eta_seconds": 0,
                                "time_remaining": None,
                                "total_elapsed": total_elapsed,
                                "total_elapsed_formatted": self._format_time(
                                    total_elapsed
                                )
                                if total_elapsed
                                else None,
                            }
                        )

    def update_shared(self, status: str, progress=None, total=None) -> None:
        if self.job_id is None or self.shared_progress_dict is None:
            return
        update = {"status": status, "last_updated": time.time()}
        with self._lock:
            record = self.shared_progress_dict.get(self.job_id)
            if record is None:
                return
            if progress is not None:
                if total and total > 0:
                    try:
                        total_files = max(1, int(record.get("total_files", 1)))
                    except (TypeError, ValueError):
                        total_files = 1
                    total_units = total_files * 100
                    file_percent = max(0, min(int(progress / total * 100), 100))
                    cumulative = min(
                        self.completed_files * 100 + file_percent, total_units
                    )
                    update["progress"] = cumulative
                    update["total"] = total_units
                    update["completed_files"] = self.completed_files
                    update["progress_percent"] = min(
                        int(cumulative / total_units * 100), 99
                    )
                else:
                    update["progress"] = progress
            record.update(update)

    def set_error(self, error_msg):
        if self.job_id and self.shared_progress_dict is not None:
            with self._lock:
                if self.job_id in self.shared_progress_dict:
                    self.shared_progress_dict[self.job_id].update(
                        {"status": "error", "error": error_msg}
                    )

    def file_completed(self, file_path_set) -> None:
        if self.job_id is None or self.shared_progress_dict is None:
            return

        source = tuple(file_path_set)
        with self._lock:
            if source in self._completed_sources:
                return
            self._completed_sources.add(source)
            record = self.shared_progress_dict.get(self.job_id, {})
            try:
                total_files = max(1, int(record.get("total_files", 1)))
            except (TypeError, ValueError):
                total_files = 1
            self.completed_files = min(self.completed_files + 1, total_files)
            self._file_progress = 0
            total_units = total_files * 100
            progress = self.completed_files * 100
            if self.job_id in self.shared_progress_dict:
                self.shared_progress_dict[self.job_id].update(
                    {
                        "progress": progress,
                        "total": total_units,
                        "completed_files": self.completed_files,
                        "status": "processing",
                        "last_updated": time.time(),
                        "progress_percent": min(
                            int(progress / total_units * 100), 99
                        ),
                    }
                )

    def _update_web_progress(self, bar, value, current_time):
        if self.job_id is None or self.shared_progress_dict is None:
            return

        total = self.bars.get(bar, {}).get("total") or 0
        progress_percent = (
            int((value / total) * 100)
            if isinstance(total, (int, float)) and total > 0
            else 0
        )
        self._file_progress = max(self._file_progress, progress_percent)
        total_files = self.shared_progress_dict.get(self.job_id, {}).get(
            "total_files", 1
        )
        total_units = max(total_files, 1) * 100
        cumulative_progress = min(
            self.completed_files * 100 + self._file_progress, total_units
        )
        overall_percent = min(int((cumulative_progress / total_units) * 100), 99)

        with self._lock:
            if self.job_id in self.shared_progress_dict:
                self.shared_progress_dict[self.job_id].update(
                    {
                        "progress": cumulative_progress,
                        "total": total_units,
                        "completed_files": self.completed_files,
                        "status": "processing",
                        "last_updated": current_time,
                        "progress_percent": overall_percent,
                        "current_bar": bar,
                        "aggregate_progress": True,
                    }
                )
