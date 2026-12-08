import io
import os
import sys
import hmac
import json
import time
import hashlib
import zipfile
import types
import threading

import pytest
import web_to_any as w


@pytest.fixture
def api_client(tmp_path, monkeypatch):
    monkeypatch.setitem(w.app.config, "UPLOADED_FILES_DEST", str(tmp_path / "uploads"))
    monkeypatch.setitem(w.app.config, "CONVERTED_FILES_DEST", str(tmp_path / "converted"))
    monkeypatch.setitem(w.app.config, "API_KEYS", {"test-key"})
    with w.progress_lock:
        w.shared_progress_dict.clear()
        w._last_progress_cache.clear()
    with w._job_lock:
        w._job_records.clear()
        w._job_owners.clear()
    yield w.app.test_client(), tmp_path
    with w._job_lock:
        w._job_records.clear()
        w._job_owners.clear()
    with w.progress_lock:
        w.shared_progress_dict.clear()


def test_api_disabled_without_keys(api_client, monkeypatch):
    client, _ = api_client
    monkeypatch.setitem(w.app.config, "API_KEYS", set())
    assert client.post("/api/jobs").status_code == 503


def test_api_requires_key(api_client):
    client, _ = api_client
    assert client.post("/api/jobs").status_code == 401
    assert client.get("/api/jobs/" + "a" * 32).status_code == 401


def test_api_submit_status_and_signed_download(api_client, monkeypatch):
    client, _ = api_client
    monkeypatch.setattr(w, "send_to_backend", lambda *args, **kwargs: None)
    headers = {"X-API-Key": "test-key"}

    response = client.post(
        "/api/jobs",
        headers=headers,
        data={
            "files": [(io.BytesIO(b"pngdata"), "photo.png")],
            "conversionType": "jpeg",
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 202, response.get_data(as_text=True)
    data = response.get_json()
    job_id = data["job_id"]
    assert data["status_url"] == f"/api/jobs/{job_id}"

    status = client.get(f"/api/jobs/{job_id}", headers=headers)
    assert status.status_code == 200
    assert status.get_json()["job_id"] == job_id

    # A tampered token is rejected.
    assert client.get(data["download_url"] + "tampered").status_code == 403

    # Mark the job complete and provide output, then use the signed link.
    with w._job_lock:
        record = w._job_records[job_id]
        record["status"] = "done"
        with open(os.path.join(record["converted_dir"], "photo.jpeg"), "wb") as fh:
            fh.write(b"jpegdata")
    download = client.get(data["download_url"])
    assert download.status_code == 200
    with zipfile.ZipFile(io.BytesIO(download.data)) as archive:
        assert any(name.endswith("photo.jpeg") for name in archive.namelist())


def test_api_bearer_key_and_expired_token(api_client):
    client, _ = api_client
    assert (
        client.post("/api/jobs", headers={"Authorization": "Bearer nope"}).status_code
        == 401
    )
    assert (
        client.post("/api/jobs", headers={"Authorization": "Bearer test-key"}).status_code
        == 400
    )
    job_id = "a" * 32
    expired = w._sign_download_token(job_id, int(time.time()) - 1)
    assert client.get(f"/api/jobs/{job_id}/download?token={expired}").status_code == 403


def test_webhook_payload_is_signed(api_client, monkeypatch):
    _, _ = api_client
    job_id = "b" * 32
    with w._job_lock:
        w._job_records[job_id] = {
            "webhook_url": "https://example.com/hook",
            "status": "done",
            "error": None,
        }

    captured = {}

    class FakeRequests:
        @staticmethod
        def post(url, data=None, headers=None, timeout=None, allow_redirects=None):
            captured.update(url=url, data=data, headers=headers, timeout=timeout)

    monkeypatch.setitem(sys.modules, "requests", FakeRequests)
    w._send_webhook(job_id)

    expected = hmac.new(
        w.app.config["API_SECRET"], captured["data"], hashlib.sha256
    ).hexdigest()
    assert captured["headers"]["X-Any2Any-Signature"] == f"sha256={expected}"
    assert json.loads(captured["data"])["status"] == "done"


def test_failed_job_persists_error_for_webhook(api_client, monkeypatch):
    _, tmp_path = api_client
    job_id = "d" * 32
    up_dir = tmp_path / "uploads" / job_id
    cv_dir = tmp_path / "converted" / job_id
    up_dir.mkdir(parents=True)
    cv_dir.mkdir(parents=True)
    (up_dir / "photo.png").write_bytes(b"pngdata")

    with w._job_lock:
        w._job_records[job_id] = {
            "webhook_url": "https://example.com/hook",
            "upload_dir": str(up_dir),
            "converted_dir": str(cv_dir),
            "status": "queued",
            "cancel_event": threading.Event(),
        }

    class FailingController:
        def __init__(self):
            self.prog_logger = types.SimpleNamespace(
                job_id=job_id, shared_progress_dict=w.shared_progress_dict
            )
            self.file_handler = types.SimpleNamespace()

        def run(self, **kwargs):
            raise RuntimeError("conversion exploded")

    captured = {}

    class FakeRequests:
        @staticmethod
        def post(url, data=None, headers=None, timeout=None, allow_redirects=None):
            captured.update(url=url, data=data, headers=headers)
            captured["allow_redirects"] = allow_redirects

    monkeypatch.setitem(sys.modules, "requests", FakeRequests)

    with pytest.raises(RuntimeError, match="conversion exploded"):
        w.send_to_backend(
            FailingController(),
            [str(up_dir)],
            "jpeg",
            str(cv_dir),
            None,
            "high",
            None,
            False,
            False,
        )

    with w._job_lock:
        record = w._job_records[job_id]
        assert record["status"] == "error"
        assert record["error"] == "conversion exploded"

    w._send_webhook(job_id)
    payload = json.loads(captured["data"])
    assert payload["event"] == "job.error"
    assert payload["status"] == "error"
    assert payload["error"] == "conversion exploded"


def test_finalization_does_not_hold_job_lock_during_filesystem_work(
    api_client, monkeypatch
):
    _, tmp_path = api_client
    job_id = "e" * 32
    up_dir = tmp_path / "uploads" / job_id
    cv_dir = tmp_path / "converted" / job_id
    up_dir.mkdir(parents=True)
    cv_dir.mkdir(parents=True)
    (up_dir / "photo.jpeg").write_bytes(b"jpegdata")

    with w._job_lock:
        w._job_records[job_id] = {
            "upload_dir": str(up_dir),
            "converted_dir": str(cv_dir),
            "status": "queued",
            "cancel_event": threading.Event(),
            "cleanup_lock": threading.Lock(),
        }

    class NoopController:
        def __init__(self):
            self.prog_logger = types.SimpleNamespace(
                job_id=job_id, shared_progress_dict=w.shared_progress_dict
            )
            self.file_handler = types.SimpleNamespace()

        def run(self, **kwargs):
            pass

    real_has_output_files = w._has_output_files
    real_preserve = w._preserve_unconverted_inputs
    lock_states = []

    def spy_has_output_files(path):
        lock_states.append(("has_output_files", w._job_lock.locked()))
        return real_has_output_files(path)

    def spy_preserve_unconverted_inputs(input_dir, output_dir, allowed_names=None):
        lock_states.append(("preserve_unconverted_inputs", w._job_lock.locked()))
        return real_preserve(input_dir, output_dir, allowed_names)

    monkeypatch.setattr(w, "_has_output_files", spy_has_output_files)
    monkeypatch.setattr(w, "_preserve_unconverted_inputs", spy_preserve_unconverted_inputs)

    w.send_to_backend(
        NoopController(),
        [str(up_dir)],
        "jpeg",
        str(cv_dir),
        None,
        "high",
        None,
        False,
        False,
    )

    assert lock_states
    assert all(not held for _, held in lock_states), lock_states
    assert (cv_dir / "photo.jpeg").exists()  # unconverted input was preserved
    with w._job_lock:
        assert w._job_records[job_id]["status"] == "done"


def test_api_status_keeps_terminal_progress_after_cache_eviction(api_client, monkeypatch):
    client, _ = api_client
    headers = {"X-API-Key": "test-key"}
    from concurrent.futures import Future

    pending = Future()
    monkeypatch.setattr(w._job_executor, "submit", lambda *args, **kwargs: pending)

    response = client.post(
        "/api/jobs",
        headers=headers,
        data={
            "files": [
                (io.BytesIO(b"jpegdata"), "one.jpeg"),
                (io.BytesIO(b"jpegdata"), "two.jpeg"),
            ],
            "conversionType": "jpeg",
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 202, response.get_data(as_text=True)
    job_id = response.get_json()["job_id"]

    with w._job_lock:
        record = dict(w._job_records[job_id])

    class NoopController:
        def __init__(self):
            self.prog_logger = types.SimpleNamespace(
                job_id=job_id, shared_progress_dict=w.shared_progress_dict
            )
            self.file_handler = types.SimpleNamespace()

        def run(self, **kwargs):
            pass

    w.send_to_backend(
        NoopController(),
        [record["upload_dir"]],
        "jpeg",
        record["converted_dir"],
        None,
        "high",
        None,
        False,
        False,
    )
    pending.set_result(None)
    w._forget_progress(job_id)

    payload = client.get(f"/api/jobs/{job_id}", headers=headers).get_json()
    assert payload["status"] == "done"
    assert payload["progress_percent"] == 100
    assert payload["completed_files"] == 2
    assert payload["total_files"] == 2


def test_api_cancel_queued_job_reaches_terminal_state(api_client, monkeypatch):
    client, _ = api_client
    headers = {"X-API-Key": "test-key"}
    from concurrent.futures import Future

    pending = []

    def submit(*args, **kwargs):
        future = Future()
        pending.append(future)
        return future

    monkeypatch.setattr(w._job_executor, "submit", submit)

    captured = {}

    class FakeRequests:
        @staticmethod
        def post(url, data=None, headers=None, timeout=None, allow_redirects=None):
            captured.update(url=url, data=data, headers=headers, timeout=timeout)

    monkeypatch.setitem(sys.modules, "requests", FakeRequests)

    response = client.post(
        "/api/jobs",
        headers=headers,
        data={
            "files": [(io.BytesIO(b"pngdata"), "photo.png")],
            "conversionType": "jpeg",
            "webhook_url": "https://example.com/hook",
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 202, response.get_data(as_text=True)
    job_id = response.get_json()["job_id"]
    assert not pending[0].done()  # the job really was queued, not running

    cancel = client.post(f"/api/jobs/{job_id}/cancel", headers=headers)
    assert cancel.status_code == 202
    with w._job_lock:
        record = dict(w._job_records[job_id])
    assert record["status"] == "cancelled"
    assert record["completed_at"] > 0  # eligible for retention cleanup

    status = client.get(f"/api/jobs/{job_id}", headers=headers)
    assert status.get_json()["status"] == "cancelled"

    payload = json.loads(captured["data"])
    assert payload["event"] == "job.cancelled"
    assert payload["status"] == "cancelled"


def test_invalid_webhook_releases_slot_and_storage(api_client, monkeypatch):
    client, tmp_path = api_client
    monkeypatch.setattr(w, "_job_slots", threading.BoundedSemaphore(1))
    response = client.post(
        "/api/jobs",
        headers={"X-API-Key": "test-key"},
        data={
            "files": [(io.BytesIO(b"pngdata"), "photo.png")],
            "conversionType": "jpeg",
            "webhook_url": "ftp://example.com/hook",
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "webhook_url must be an http(s) URL"
    assert w._job_slots.acquire(blocking=False), "conversion slot was leaked"
    w._job_slots.release()
    with w._job_lock:
        assert w._job_records == {}
        assert w._job_owners == {}
    assert list((tmp_path / "uploads").iterdir()) == []
    assert list((tmp_path / "converted").iterdir()) == []


def test_api_webhook_rejects_loopback_and_private_hosts(api_client, monkeypatch):
    client, tmp_path = api_client
    monkeypatch.setattr(w, "_job_slots", threading.BoundedSemaphore(1))
    blocked = (
        "http://127.0.0.1/hook",
        "http://localhost/hook",
        "http://[::1]/hook",
        "http://169.254.169.254/latest/meta-data/",
    )
    for url in blocked:
        response = client.post(
            "/api/jobs",
            headers={"X-API-Key": "test-key"},
            data={
                "files": [(io.BytesIO(b"pngdata"), "photo.png")],
                "conversionType": "jpeg",
                "webhook_url": url,
            },
            content_type="multipart/form-data",
        )
        assert response.status_code == 400, url
        assert (
            response.get_json()["error"]
            == "webhook_url must be a public http(s) URL"
        ), url
    assert w._job_slots.acquire(blocking=False), "conversion slot was leaked"
    w._job_slots.release()
    with w._job_lock:
        assert w._job_records == {}
    assert list((tmp_path / "uploads").iterdir()) == []
    assert list((tmp_path / "converted").iterdir()) == []


def test_webhook_does_not_follow_redirects(api_client, monkeypatch):
    _, _ = api_client
    job_id = "f" * 32
    with w._job_lock:
        w._job_records[job_id] = {
            "webhook_url": "https://example.com/hook",
            "status": "done",
            "error": None,
        }
    captured = {}
    class FakeRequests:
        @staticmethod
        def post(url, data=None, headers=None, timeout=None, allow_redirects=None):
            captured.update(allow_redirects=allow_redirects)
    monkeypatch.setitem(sys.modules, "requests", FakeRequests)
    w._send_webhook(job_id)
    assert captured["allow_redirects"] is False


def test_api_download_failed_job_without_output_is_an_error(api_client, monkeypatch):
    client, _ = api_client
    monkeypatch.setattr(w, "send_to_backend", lambda *args, **kwargs: None)
    headers = {"X-API-Key": "test-key"}
    response = client.post(
        "/api/jobs",
        headers=headers,
        data={
            "files": [(io.BytesIO(b"pngdata"), "photo.png")],
            "conversionType": "jpeg",
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 202, response.get_data(as_text=True)
    data = response.get_json()
    with w._job_lock:
        w._job_records[data["job_id"]]["status"] = "error"
    failed = client.get(data["download_url"])
    assert failed.status_code == 404
    assert failed.get_json()["error"] == "No converted files found in output directory"


def test_api_secret_is_bytes(api_client):
    assert isinstance(w.app.config["API_SECRET"], bytes)


def test_openapi_spec_and_docs(api_client):
    client, _ = api_client
    spec = client.get("/api/openapi.json")
    assert spec.status_code == 200
    assert "/api/jobs" in spec.get_json()["paths"]
    assert "/api/jobs/{job_id}/download" in spec.get_json()["paths"]
    assert client.get("/api/docs").status_code == 200


def test_leftover_failed_input_is_an_error_even_with_other_outputs(api_client):
    _, tmp_path = api_client
    job_id = "7" * 32
    up_dir = tmp_path / "uploads" / job_id
    cv_dir = tmp_path / "converted" / job_id
    up_dir.mkdir(parents=True)
    cv_dir.mkdir(parents=True)
    (up_dir / "good.png").write_bytes(b"good")
    (up_dir / "bad.png").write_bytes(b"bad")

    with w._job_lock:
        w._job_records[job_id] = {
            "upload_dir": str(up_dir),
            "converted_dir": str(cv_dir),
            "status": "queued",
            "cancel_event": threading.Event(),
            "cleanup_lock": threading.Lock(),
        }

    class PartialController:
        def __init__(self):
            self.prog_logger = types.SimpleNamespace(
                job_id=job_id, shared_progress_dict=w.shared_progress_dict
            )
            self.file_handler = types.SimpleNamespace()

        def run(self, **kwargs):
            with open(os.path.join(kwargs["output"], "good.jpeg"), "wb") as handle:
                handle.write(b"converted")
            os.remove(os.path.join(kwargs["input_path_args"][0], "good.png"))

    with pytest.raises(RuntimeError, match="No output files were produced"):
        w.send_to_backend(
            PartialController(),
            [str(up_dir)],
            "jpeg",
            str(cv_dir),
            None,
            "high",
            None,
            False,
            False,
        )

    with w._job_lock:
        assert w._job_records[job_id]["status"] == "error"
    assert (cv_dir / "good.jpeg").exists()
    assert not (cv_dir / "bad.png").exists()
