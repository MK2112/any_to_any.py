import os
import time
import logging
import threading

from pathlib import Path
from typing import Callable, Optional
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler


class DirectoryWatcher:
    # Watches for file system events in a dir + subdirs
    def __init__(
        self, watch_path: str, event_handler: Callable, recursive: bool = True
    ):
        self.watch_path = Path(watch_path).resolve()
        self.event_handler = event_handler
        self.recursive = recursive
        self.observer: Optional[Observer] = None
        self._running = False
        self._should_stop = threading.Event()

    def start_watching(self) -> None:
        if self._running:
            return

        event_handler = self.event_handler
        watch_root = str(self.watch_path).rstrip(os.sep) + os.sep

        class Handler(FileSystemEventHandler):
            def _safe_callback(self, callback, *args):
                try:
                    callback(*args)
                except Exception as e:
                    logging.error(
                        f"Error in directory watcher callback: {e}", exc_info=True
                    )

            def on_created(self, event):
                if not event.is_directory:
                    self._safe_callback(event_handler, "created", event.src_path)

            def on_modified(self, event):
                if not event.is_directory:
                    self._safe_callback(event_handler, "modified", event.src_path)

            def on_moved(self, event):
                if event.is_directory:
                    return
                dest = getattr(event, "dest_path", None)
                if dest and os.path.realpath(dest).startswith(watch_root):
                    self._safe_callback(event_handler, "created", dest)

            def on_deleted(self, event):
                if not event.is_directory:
                    self._safe_callback(event_handler, "deleted", event.src_path)

        try:
            self.observer = Observer()
            self.observer.schedule(
                Handler(), str(self.watch_path), recursive=self.recursive
            )
            self.observer.start()
            self._running = True
        except Exception as e:
            if self.observer:
                self.observer.stop()
                self.observer = None
            raise RuntimeError(f"Failed to start directory watcher: {e}")

    def _stop_observer(self) -> None:
        if self.observer:
            self.observer.stop()
            self.observer.join()
            self.observer = None
        self._running = False

    def stop_watching(self) -> None:
        self._should_stop.set()
        self._stop_observer()

    def __enter__(self):
        self.start_watching()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop_watching()

    def is_running(self) -> bool:
        return self._running and self.observer is not None and self.observer.is_alive()

    def watch(self, interval: float = 1.0) -> None:
        self._should_stop.clear()
        while not self._should_stop.is_set():
            try:
                if self._running and not self.is_running():
                    self._stop_observer()
                if self._should_stop.is_set():
                    break
                self.start_watching()
                while self.is_running() and not self._should_stop.is_set():
                    time.sleep(interval)
                if self._should_stop.is_set():
                    break
                time.sleep(interval)
            except KeyboardInterrupt:
                break
            except Exception as e:
                logging.warning(f"Watcher error, restarting in {interval}s: {e}")
                if self._should_stop.is_set():
                    break
                time.sleep(interval)
        self.stop_watching()
