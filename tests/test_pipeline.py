import copy
import io
import json
import logging
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from PIL import Image

from shaking_poster.__main__ import (
    Health,
    make_handler,
    post_text,
    process_job,
    process_reply,
    reply_text,
    worker,
)
from shaking_poster.report import report_signature, validate_report, verify_snapshot
from shaking_poster.store import Store
from shaking_poster.x_api import XClient


@pytest.fixture
def report():
    return {
        "items": [
            {
                "jma_eid": "20261226164428",
                "prefecture_name": "Niigata",
                "prefecture_code": "15",
                "prefecture_maxi": 1,
                "max_intensity": 1,
                "jma_mag": "2.3",
                "jma_at": "2026-12-26T16:44:00+09:00",
                "mqtt_uuid": "first",
            }
        ],
        "latitude": 37.8,
        "longitude": 139.3,
    }


@pytest.fixture
def snapshot():
    return {
        "demo": False,
        "intensity_ambiguous": True,
        "event": {
            "id": "20261226164428",
            "occurred_at": "2026-12-26T16:44:00+09:00",
            "location": "Kaetsu, Niigata Prefecture",
            "location_ja": "",
            "latitude": 37.8,
            "longitude": 139.3,
            "depth_km": None,
            "magnitude": 2.3,
            "max_intensity": 1,
            "observations": [{"prefecture": "新潟県", "intensity": 1}],
        },
    }


def state(store, job_id):
    with store.connect() as db:
        return dict(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


def test_validate_and_snapshot_reject_wrong_event_or_invalid_data(report, snapshot):
    eid = validate_report(report)
    assert verify_snapshot(snapshot, eid)[1] == {"Niigata": 1}
    for update in ({"demo": True}, {"intensity_ambiguous": False}):
        with pytest.raises(ValueError):
            verify_snapshot({**snapshot, **update}, eid)
    wrong = copy.deepcopy(snapshot)
    wrong["event"]["id"] = "20261226164429"
    with pytest.raises(ValueError):
        verify_snapshot(wrong, eid)
    invalid = copy.deepcopy(report)
    invalid["items"][0]["prefecture_name"] = []
    with pytest.raises(ValueError):
        validate_report(invalid)


def test_queue_dedup_coalescing_and_crash_recovery(tmp_path, report):
    store = Store(tmp_path / "jobs.db")
    assert store.enqueue(report)
    retry = copy.deepcopy(report)
    retry["items"][0]["mqtt_uuid"] = "different"
    assert report_signature(retry) == report_signature(report)
    assert not store.enqueue(retry)
    job = store.claim()
    retry["items"][0]["prefecture_maxi"] = 2
    assert store.enqueue(retry)
    assert store.superseded(job)
    next_job = store.claim()
    assert store.mark_posting(next_job, "snapshot-hash", "https://yure.fyi/20261226164428")
    store.recover()
    assert state(store, next_job["id"])["state"] == "uncertain"
    retry["items"][0]["prefecture_maxi"] = 3
    assert store.enqueue(retry)
    assert store.claim() is None
    store.resolve(next_job["id"], "12345")
    assert store.is_published(next_job["eid"], "snapshot-hash")
    reply = store.claim_reply()
    assert reply["post_id"] == "12345"
    assert store.claim()["id"] > next_job["id"]


def test_http_accepts_sender_and_rejects_bad_requests(tmp_path, report):
    store = Store(tmp_path / "jobs.db")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/earthquakes"
        assert requests.post(url, json=report, timeout=5).status_code == 200
        assert requests.post(url, json=report, timeout=5).json()["message"] == "Duplicate report"
        assert requests.post(url, json={"items": []}, timeout=5).status_code == 400
        assert requests.post(url, data="{}", timeout=5).status_code == 400
        assert store.claim()["eid"] == "20261226164428"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_report_logs_correlate_jobs_and_omit_request_secrets(tmp_path, report, caplog):
    caplog.set_level(logging.INFO, logger="shaking_poster")
    store = Store(tmp_path / "jobs.db")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        assert requests.post(base + "/earthquakes", json=report, timeout=5).status_code == 200
        assert requests.post(base + "/earthquakes", json=report, timeout=5).status_code == 200
        assert requests.get(base + "/unknown?token=private-value", timeout=5).status_code == 404
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert "report_queued event_id=20261226164428 job_id=1" in caplog.text
    assert "report_duplicate event_id=20261226164428 job_id=1" in caplog.text
    assert "route=other status=404" in caplog.text
    assert "private-value" not in caplog.text


def test_retry_logs_stage_and_sanitizes_error_and_persisted_state(
    tmp_path, report, monkeypatch, caplog
):
    from shaking_poster import render

    caplog.set_level(logging.INFO, logger="shaking_poster")
    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    job = store.claim()

    def fail(*args):
        response = requests.Response()
        response.status_code = 429
        raise requests.HTTPError("sensitive-token", response=response)

    monkeypatch.setattr(render, "render", fail)
    process_job(store, job, "https://yure.fyi", tmp_path, None)
    result = state(store, job["id"])
    assert result["state"] == "pending"
    assert "job_retry event_id=20261226164428 job_id=1 stage=capture" in caplog.text
    assert "error_type=HTTPError" in caplog.text
    assert "http_status=429" in caplog.text
    assert "sensitive-token" not in caplog.text
    assert "sensitive-token" not in result["error"]
    assert "http_status=429" in result["error"]


def test_failed_job_is_not_retried_after_a_newer_report(tmp_path, report, monkeypatch):
    from shaking_poster import render

    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    job = store.claim()

    def fail(*args):
        newer = copy.deepcopy(report)
        newer["items"][0]["jma_mag"] = "9.9"
        store.enqueue(newer)
        raise ValueError("Yure map did not animate during capture")

    monkeypatch.setattr(render, "render", fail)
    process_job(store, job, "https://yure.fyi", tmp_path, None)
    assert state(store, job["id"])["state"] == "superseded"
    assert store.claim()["id"] != job["id"]


def test_retry_logs_safe_reason_for_yure_failure(tmp_path, report, monkeypatch, caplog):
    from shaking_poster import render

    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    job = store.claim()

    def fail(*args):
        raise ValueError("Yure map did not animate during capture")

    monkeypatch.setattr(render, "render", fail)
    process_job(store, job, "https://yure.fyi", tmp_path, None)
    assert "reason=yure_map_not_animated" in caplog.text
    assert "reason=yure_map_not_animated" in state(store, job["id"])["error"]


def test_recovery_logs_interrupted_and_existing_uncertain_work(tmp_path, report, caplog):
    caplog.set_level(logging.INFO, logger="shaking_poster")
    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    job = store.claim()
    store.mark_posting(job, "snapshot", "https://yure.fyi/20261226164428")
    store.recover()
    assert "interrupted_posts=1 interrupted_replies=0 uncertain_jobs=1" in caplog.text
    caplog.clear()
    store.recover()
    assert "interrupted_posts=0 interrupted_replies=0 uncertain_jobs=1" in caplog.text
    assert any(record.levelno == logging.WARNING for record in caplog.records)


@pytest.mark.parametrize("database_ready", [True, False])
def test_health_and_database_readiness(tmp_path, monkeypatch, database_ready):
    store = Store(tmp_path / "jobs.db")
    if not database_ready:

        def unavailable():
            raise sqlite3.OperationalError("private database failure")

        monkeypatch.setattr(store, "connect", unavailable)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        assert requests.get(base + "/health", timeout=5).json() == {
            "status": "ok",
            "service": "shaking-poster",
        }
        ready = requests.get(base + "/ready", timeout=5)
        assert ready.status_code == (200 if database_ready else 503)
        assert ready.json()["status"] == ("ok" if database_ready else "error")
        assert "private database failure" not in ready.text
        assert requests.get(base + "/unknown", timeout=5).status_code == 404
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_status_reports_failing_posting_until_a_post_succeeds(tmp_path, report, monkeypatch):
    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    client = XClient("client", "", "access", "refresh", tmp_path / "x_tokens.json")
    client.tokens["expires_at"] = 10**12
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store, client))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/status"
        assert requests.get(url, timeout=5).json() == {
            "posting": "ok",
            "last_error": None,
            "last_post_at": None,
            "jobs": {"pending": 1},
            "replies": {},
        }

        client.tokens.update(refresh_pending=True, refresh_error="http_status=400")
        with pytest.raises(RuntimeError):
            client.upload(b"GIF")
        failing = requests.get(url, timeout=5)
        assert failing.status_code == 503
        assert failing.json()["posting"] == "failing"
        assert "reason=x_reauthorization_required" in failing.json()["last_error"]

        client.tokens["refresh_pending"] = False
        monkeypatch.setattr(
            client.session, "request", lambda *a, **k: x_response(201, {"data": {"id": "1"}})
        )
        client.post("text", "media")
        recovered = requests.get(url, timeout=5)
        assert recovered.status_code == 200
        assert recovered.json()["last_error"] is None
        assert recovered.json()["last_post_at"]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_status_reports_capture_failure_until_the_job_recovers(tmp_path, report):
    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    job = store.claim()
    client = XClient("client", "", "access", "refresh", tmp_path / "x_tokens.json")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store, client))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/status"
        error = "stage=capture error_type=TimeoutError"
        for job_state in ("pending", "uncertain"):
            store.set_state(job["id"], job_state, error)
            failing = requests.get(url, timeout=5)
            assert failing.status_code == 503
            assert failing.json()["posting"] == "failing"
            assert failing.json()["last_error"] == error
        store.set_state(job["id"], "done")
        assert requests.get(url, timeout=5).json()["posting"] == "ok"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_status_flags_rejected_and_unsaved_reports(tmp_path, report, monkeypatch):
    store = Store(tmp_path / "jobs.db")
    client = XClient("client", "", "access", "refresh", tmp_path / "x_tokens.json")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store, client))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"

        def status():
            return requests.get(base + "/status", timeout=5).json()

        def send(body):
            return requests.post(base + "/earthquakes", json=body, timeout=5).status_code

        assert send({"items": []}) == 400
        assert status()["posting"] == "failing"
        assert status()["last_error"].startswith("stage=reception")
        assert send(report) == 200
        assert status()["posting"] == "ok"

        def full_disk(_):
            raise sqlite3.OperationalError("private database failure")

        with monkeypatch.context() as patch:
            patch.setattr(store, "enqueue", full_disk)
            assert send(report) == 500
        assert send(report) == 200  # A duplicate writes nothing, so the failure remains.
        assert status()["last_error"].startswith("stage=persist error_type=OperationalError")
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_worker_failure_is_flagged_until_recovery_succeeds(tmp_path, monkeypatch):
    class Stop(BaseException):
        pass

    store = Store(tmp_path / "jobs.db")
    health = Health()
    seen = []
    recoveries = iter([sqlite3.OperationalError(), None])

    def recover():
        seen.append(health.error())
        if error := next(recoveries):
            raise error

    claims = iter([sqlite3.OperationalError(), None, Stop()])

    def claim():
        if error := next(claims):
            raise error

    monkeypatch.setattr(store, "recover", recover)
    monkeypatch.setattr(store, "claim", claim)
    monkeypatch.setattr("shaking_poster.__main__.time.sleep", lambda _: None)
    with pytest.raises(Stop):
        worker(store, "https://yure.fyi", tmp_path, None, health)
    assert len(seen) == 2
    assert all(error.startswith("stage=worker error_type=OperationalError") for error in seen)
    assert health.error() is None


def test_status_flags_stopped_and_stalled_worker():
    health = Health()
    health.worker_thread = threading.current_thread()
    assert health.error() is None
    health.worker_beat -= Health.STALL_SECONDS + 1
    assert health.error() == "stage=worker reason=worker_stalled"
    health.worker_thread = threading.Thread(target=lambda: None)
    assert health.error() == "stage=worker reason=worker_stopped"


def test_status_reports_disabled_posting(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Store(tmp_path / "jobs.db")))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        result = requests.get(f"http://127.0.0.1:{server.server_port}/status", timeout=5)
        assert result.status_code == 503
        assert result.json()["posting"] == "disabled"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_uncertain_post_is_not_retried_and_can_be_resolved(
    tmp_path, report, snapshot, monkeypatch, caplog
):
    from shaking_poster import render

    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    job = store.claim()
    monkeypatch.setattr(render, "render", lambda *args: (b"GIF", snapshot["event"], {"Niigata": 1}))

    class Client:
        def upload(self, gif):
            return "media"

        def post(self, text, media):
            raise TimeoutError("private post failure")

    process_job(store, job, "https://yure.fyi", tmp_path, Client())
    assert state(store, job["id"])["state"] == "uncertain"
    assert "post_uncertain event_id=20261226164428 job_id=1 action=manual_resolution" in caplog.text
    assert "private post failure" not in caplog.text
    assert "private post failure" not in state(store, job["id"])["error"]
    assert store.claim() is None
    store.resolve(job["id"])
    assert store.claim()["id"] == job["id"]


def test_preview_does_not_count_as_post(tmp_path, report, snapshot, monkeypatch):
    from shaking_poster import render

    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    job = store.claim()
    monkeypatch.setattr(render, "render", lambda *args: (b"GIF", snapshot["event"], {"Niigata": 1}))
    process_job(store, job, "https://yure.fyi", tmp_path, None)
    assert state(store, job["id"])["state"] == "previewed"
    assert (tmp_path / f"{job['eid']}-{job['id']}.gif").read_bytes() == b"GIF"
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM published").fetchone()[0] == 0
    store.resolve(job["id"])
    assert store.claim()["id"] == job["id"]


def test_success_and_unchanged_snapshot_do_not_repost(tmp_path, report, snapshot, monkeypatch):
    from shaking_poster import render

    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    monkeypatch.setattr(render, "render", lambda *args: (b"GIF", snapshot["event"], {"Niigata": 1}))

    class Client:
        def __init__(self):
            self.posts = 0
            self.texts = []

        def upload(self, gif):
            return "media"

        def post(self, text, media):
            self.posts += 1
            self.texts.append(text)
            return "posted"

    client = Client()
    job = store.claim()
    process_job(store, job, "https://yure.fyi", tmp_path, client)
    assert state(store, job["id"])["state"] == "done"
    assert "https://" not in client.texts[0]
    report["items"][0]["jma_en_anm"] = "New sender metadata"
    store.enqueue(report)
    job = store.claim()
    process_job(store, job, "https://yure.fyi", tmp_path, client)
    assert state(store, job["id"])["state"] == "duplicate"
    assert client.posts == 1


def test_link_reply_targets_parent_and_survives_restart(tmp_path, report, snapshot, monkeypatch):
    from shaking_poster import render

    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    monkeypatch.setattr(render, "render", lambda *args: (b"GIF", snapshot["event"], {"Niigata": 1}))

    class Client:
        def upload(self, gif):
            return "media"

        def post(self, text, media):
            assert "https://" not in text
            return "parent"

        def reply(self, text, post_id):
            assert "JAPAN EARTHQUAKE" in text
            assert "Timestamp: 2026-12-26 16:44 JST" in text
            assert "Affected prefectures: Niigata 1" in text
            assert "Magnitude 2.3" in text
            assert "Max JMA intensity 1" in text
            assert "Earthquake Visualization: https://yure.fyi/20261226164428" in text
            assert post_id == "parent"
            return "reply"

    client = Client()
    job = store.claim()
    process_job(store, job, "https://yure.fyi", tmp_path, client)
    store = Store(tmp_path / "jobs.db")
    store.recover()
    reply = store.claim_reply()
    process_reply(store, reply, client)
    with store.connect() as db:
        row = db.execute(
            "SELECT state, post_id, reply_id FROM replies WHERE job_id=?", (job["id"],)
        ).fetchone()
    assert tuple(row) == ("done", "parent", "reply")
    assert store.claim_reply() is None


def test_uncertain_reply_recovery_does_not_repeat_main_post(tmp_path, report, caplog):
    store = Store(tmp_path / "jobs.db")
    store.enqueue(report)
    job = store.claim()
    store.mark_posting(job, "snapshot", "https://yure.fyi/20261226164428")
    store.complete(job, "snapshot", "parent")
    reply = store.claim_reply()

    class Client:
        def reply(self, text, post_id):
            raise TimeoutError("private reply failure")

    process_reply(store, reply, Client())
    assert (
        "reply_uncertain event_id=20261226164428 job_id=1 action=manual_resolution" in caplog.text
    )
    assert "private reply failure" not in caplog.text
    assert store.claim_reply() is None
    assert state(store, job["id"])["state"] == "done"
    store.resolve_reply(job["id"])
    assert store.claim_reply()["post_id"] == "parent"
    store.recover()
    assert store.claim_reply() is None
    store.resolve_reply(job["id"], "reply")
    with store.connect() as db:
        result = db.execute(
            "SELECT state, reply_id FROM replies WHERE job_id=?", (job["id"],)
        ).fetchone()
    assert tuple(result) == ("done", "reply")


def test_main_post_does_not_leak_a_link_from_location(snapshot):
    snapshot["event"]["location"] = "Example https://example.com/place"
    assert "example.com" not in post_text(snapshot["event"], {"Niigata": 1})


def test_post_describes_map_and_notes_approximate_intensities(snapshot):
    text = post_text(snapshot["event"], {"Niigata": 1, "Tokyo": 5})
    assert text.startswith("JAPAN EARTHQUAKE")
    assert "Timestamp: 2026-12-26 16:44 JST" in text
    assert "Affected prefectures: Niigata 1, Tokyo 5" in text
    assert "Magnitude 2.3" in text
    assert "Animated shaking map." in text
    assert "JMA 5/6 levels are approximate." in text
    assert "approximate" not in post_text(snapshot["event"], {"Niigata": 1})


def test_reply_text_restates_event_details_and_visualization_link(snapshot):
    text = reply_text(
        snapshot["event"],
        {"Niigata": 1, "Tokyo": 5},
        "https://yure.fyi/20261226164428",
    )
    assert "JAPAN EARTHQUAKE" in text
    assert "Timestamp: 2026-12-26 16:44 JST" in text
    assert "Affected prefectures: Niigata 1, Tokyo 5" in text
    assert "Magnitude 2.3" in text
    assert "Max JMA intensity 5" in text
    assert "JMA 5/6 levels are approximate." in text
    assert "Earthquake Visualization: https://yure.fyi/20261226164428" in text


def test_gif_rejects_frame_size_changes():
    from shaking_poster.render import create_gif

    frames = [Image.new("RGB", (20, 20)), Image.new("RGB", (21, 20))]
    with pytest.raises(ValueError, match="dimensions changed"):
        create_gif(frames)


def test_existing_database_does_not_retroactively_reply(tmp_path, report):
    path = tmp_path / "jobs.db"
    store = Store(path)
    store.enqueue(report)
    job = store.claim()
    store.mark_posting(job, "snapshot", "https://yure.fyi/20261226164428")
    store.complete(job, "snapshot", "parent")
    with store.connect() as db:
        db.execute("DROP TABLE replies")
    upgraded = Store(path)
    assert upgraded.claim_reply() is None
    assert state(upgraded, job["id"])["state"] == "done"


def test_x_chunked_upload_and_processing(tmp_path, monkeypatch):
    client = XClient("client", "secret", "token", "refresh", tmp_path / "x_tokens.json")
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path.endswith("initialize"):
            return {"data": {"id": "10"}}
        if path.endswith("finalize"):
            return {"data": {"processing_info": {"state": "pending", "check_after_secs": 1}}}
        if method == "GET":
            return {"data": {"processing_info": {"state": "succeeded"}}}
        if path == "/2/tweets":
            return {"data": {"id": "99"}}
        return {}

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr("shaking_poster.x_api.time.sleep", lambda _: None)
    assert client.upload(b"gif") == "10"
    assert client.post("hello", "10") == "99"
    assert client.reply("https://yure.fyi/20261226164428", "99") == "99"
    assert [call[1] for call in calls] == [
        "/2/media/upload/initialize",
        "/2/media/upload/10/append",
        "/2/media/upload/10/finalize",
        "/2/media/upload",
        "/2/tweets",
        "/2/tweets",
    ]
    assert calls[0][2]["json"]["media_category"] == "tweet_gif"
    assert calls[-2][2]["json"]["media"]["media_ids"] == ["10"]
    assert calls[-1][2]["json"] == {
        "text": "https://yure.fyi/20261226164428",
        "reply": {"in_reply_to_tweet_id": "99"},
    }


def test_invalid_x_post_id_is_not_treated_as_success(tmp_path, monkeypatch):
    client = XClient("client", "secret", "token", "refresh", tmp_path / "x_tokens.json")
    monkeypatch.setattr(client, "_request", lambda *args, **kwargs: {"data": {"id": None}})
    with pytest.raises(ValueError):
        client.post("text", "media")
    with pytest.raises(ValueError):
        client.reply("https://yure.fyi/20261226164428", "parent")


def test_x_rejects_non_object_response(tmp_path, monkeypatch):
    client = XClient("client", "", "access", "refresh", tmp_path / "x_tokens.json")
    client.tokens["expires_at"] = 10000
    monkeypatch.setattr("shaking_poster.x_api.time.time", lambda: 1000)
    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: x_response(200, []))
    with pytest.raises(ValueError, match="invalid response object"):
        client.post("text", "media")


@pytest.mark.parametrize("media_id", [None, ""])
def test_x_rejects_invalid_upload_id(tmp_path, monkeypatch, media_id):
    client = XClient("client", "", "access", "refresh", tmp_path / "x_tokens.json")
    monkeypatch.setattr(client, "_request", lambda *args, **kwargs: {"data": {"id": media_id}})
    with pytest.raises(ValueError, match="invalid media ID"):
        client.upload(b"GIF")


def x_response(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode("utf-8")
    response.url = "https://api.x.com/2/oauth2/token"
    return response


@pytest.mark.parametrize("secret", ["client-secret", ""])
def test_oauth_refresh_persists_rotation_and_uses_bearer(tmp_path, monkeypatch, secret):
    path = tmp_path / "x_tokens.json"
    client = XClient("client", secret, "initial-access", "initial-refresh", path)
    calls = []
    monkeypatch.setattr("shaking_poster.x_api.time.time", lambda: 1000)

    def refresh(url, **kwargs):
        calls.append(kwargs)
        assert url == "https://api.x.com/2/oauth2/token"
        assert kwargs["data"]["grant_type"] == "refresh_token"
        assert kwargs["data"]["refresh_token"] == "initial-refresh"
        if secret:
            assert kwargs["auth"] == ("client", secret)
            assert "client_id" not in kwargs["data"]
        else:
            assert kwargs["auth"] is None
            assert kwargs["data"]["client_id"] == "client"
        return x_response(
            200,
            {
                "access_token": "rotated-access",
                "refresh_token": "rotated-refresh",
                "token_type": "bearer",
                "expires_in": 7200,
                "scope": "tweet.read tweet.write users.read media offline.access",
            },
        )

    def request(method, url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer rotated-access"
        return x_response(201, {"data": {"id": "post"}})

    closed_before_refresh = []
    monkeypatch.setattr(client.session, "close", lambda: closed_before_refresh.append(not calls))
    monkeypatch.setattr(client.session, "post", refresh)
    monkeypatch.setattr(client.session, "request", request)
    assert client.post("text", "media") == "post"
    assert client.reply("https://yure.fyi/20261226164428", "post") == "post"
    assert len(calls) == 1
    assert closed_before_refresh == [True]
    restored = XClient("client", secret, "stale-access", "stale-refresh", path)
    assert restored.tokens["refresh_token"] == "rotated-refresh"
    assert restored.tokens["expires_at"] == 8200
    assert restored.tokens["refresh_pending"] is False
    from_file_only = XClient("client", secret, "", "", path)
    assert from_file_only.tokens["access_token"] == "rotated-access"
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


def test_running_client_reloads_tokens_replaced_by_authorization_helper(tmp_path, monkeypatch):
    path = tmp_path / "x_tokens.json"
    path.write_text(
        json.dumps(
            {
                "client_id": "client",
                "access_token": "old-access",
                "refresh_token": "old-refresh",
                "expires_at": 10000,
                "refresh_pending": False,
            }
        ),
        encoding="utf-8",
    )
    client = XClient("client", "", "", "", path)

    replacement = {
        "client_id": "client",
        "access_token": "reauthorized-access",
        "refresh_token": "reauthorized-refresh",
        "expires_at": 8200,
        "refresh_pending": False,
    }
    path.write_text(json.dumps(replacement), encoding="utf-8")
    monkeypatch.setattr("shaking_poster.x_api.time.time", lambda: 1000)

    def request(method, url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer reauthorized-access"
        return x_response(201, {"data": {"id": "post"}})

    monkeypatch.setattr(client.session, "request", request)
    assert client.post("text", "media") == "post"
    assert client.tokens["access_token"] == "reauthorized-access"


def test_oauth_explicit_401_refreshes_once_without_repeating_other_errors(tmp_path, monkeypatch):
    client = XClient("client", "", "access", "refresh", tmp_path / "x_tokens.json")
    client.tokens["expires_at"] = 10000
    monkeypatch.setattr("shaking_poster.x_api.time.time", lambda: 1000)
    refreshes = []
    requests_made = []

    def refresh():
        refreshes.append(True)
        client.tokens["access_token"] = "new-access"

    def request(method, url, **kwargs):
        requests_made.append(kwargs["headers"]["Authorization"])
        return x_response(401 if len(requests_made) == 1 else 201, {"data": {"id": "post"}})

    monkeypatch.setattr(client, "_refresh", refresh)
    monkeypatch.setattr(client.session, "request", request)
    assert client.post("text", "media") == "post"
    assert requests_made == ["Bearer access", "Bearer new-access"]
    assert len(refreshes) == 1
    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: x_response(401, {}))
    with pytest.raises(requests.HTTPError):
        client.reply("url", "post")
    assert len(refreshes) == 2


def test_oauth_timeout_does_not_replay_post(tmp_path, monkeypatch):
    client = XClient("client", "", "access", "refresh", tmp_path / "x_tokens.json")
    client.tokens["expires_at"] = 10000
    monkeypatch.setattr("shaking_poster.x_api.time.time", lambda: 1000)
    calls = []

    def request(*args, **kwargs):
        calls.append(True)
        raise requests.Timeout("response lost")

    monkeypatch.setattr(client.session, "request", request)
    with pytest.raises(requests.Timeout):
        client.post("text", "media")
    assert len(calls) == 1


def token_body():
    return {
        "access_token": "new-access",
        "refresh_token": "new-refresh",
        "token_type": "bearer",
        "expires_in": 7200,
    }


def test_oauth_rejected_refresh_stays_locked_with_its_cause_after_restart(
    tmp_path, monkeypatch, caplog
):
    path = tmp_path / "x_tokens.json"
    client = XClient("client", "secret-value", "access-value", "refresh-value", path)
    calls = []

    def refresh(*args, **kwargs):
        calls.append(True)
        return x_response(
            400,
            {
                "error": "invalid_request",
                "error_description": "bad token refresh-value secret-value access-value",
                "unlisted": "private",
            },
        )

    monkeypatch.setattr(client.session, "post", refresh)
    with pytest.raises(requests.HTTPError):
        client.post("text", "media")
    with pytest.raises(RuntimeError, match="manual recovery"):
        client.post("text", "media")
    assert len(calls) == 1
    assert "action=reauthorize" in caplog.text
    assert 'x_error="invalid_request"' in caplog.text

    caplog.clear()
    restarted = XClient("client", "secret-value", "", "", path)
    assert restarted.last_error == "stage=startup reason=x_reauthorization_required"
    assert "x_token_locked action=reauthorize cause=[error_type=HTTPError" in caplog.text
    assert "http_status=400" in caplog.text
    for private in ("secret-value", "access-value", "refresh-value", "private"):
        assert private not in caplog.text


@pytest.mark.parametrize("failure", [None, 401, 429, 503])
def test_oauth_transient_refresh_failure_is_retried(tmp_path, monkeypatch, caplog, failure):
    path = tmp_path / "x_tokens.json"
    client = XClient("client", "", "access", "refresh", path)

    def fail(*args, **kwargs):
        if failure is None:
            raise requests.ConnectionError("unreachable")
        return x_response(failure, {})

    monkeypatch.setattr(client.session, "post", fail)
    with pytest.raises(requests.RequestException):
        client.post("text", "media")
    assert "action=retry_on_next_request" in caplog.text

    restarted = XClient("client", "", "", "", path)
    monkeypatch.setattr(restarted.session, "post", lambda *a, **k: x_response(200, token_body()))
    monkeypatch.setattr(
        restarted.session, "request", lambda *a, **k: x_response(201, {"data": {"id": "1"}})
    )
    assert restarted.post("text", "media") == "1"
    assert restarted.tokens["refresh_token"] == "new-refresh"
    assert restarted.tokens["refresh_pending"] is False


def test_x_api_error_details_are_logged(tmp_path, monkeypatch, caplog):
    client = XClient("client", "", "access", "refresh", tmp_path / "x_tokens.json")
    client.tokens["expires_at"] = 10**12
    monkeypatch.setattr(
        client.session,
        "request",
        lambda *a, **k: x_response(403, {"title": "Forbidden", "detail": "Not\npermitted"}),
    )
    with pytest.raises(requests.HTTPError):
        client.post("text", "media")
    assert (
        "x_api_request_failed method=POST endpoint=/2/tweets http_status=403 "
        'x_title="Forbidden" x_detail="Not permitted"'
    ) in caplog.text


def test_oauth_missing_media_scope_blocks_requests(tmp_path, monkeypatch):
    client = XClient("client", "", "access", "refresh", tmp_path / "x_tokens.json")
    monkeypatch.setattr(
        client.session,
        "post",
        lambda *args, **kwargs: x_response(
            200,
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "token_type": "bearer",
                "expires_in": 7200,
                "scope": "tweet.read tweet.write users.read offline.access",
            },
        ),
    )
    with pytest.raises(ValueError, match="lack required"):
        client.post("text", "media")
    assert client.tokens["refresh_pending"] is True


def test_oauth_rotation_save_failure_prevents_reusing_consumed_refresh_token(tmp_path, monkeypatch):
    path = tmp_path / "x_tokens.json"
    client = XClient("client", "", "access", "refresh", path)
    save = client._save_tokens

    def fail_rotated_save(tokens):
        if not tokens["refresh_pending"]:
            raise OSError("disk full")
        save(tokens)

    monkeypatch.setattr(client, "_save_tokens", fail_rotated_save)
    monkeypatch.setattr(
        client.session,
        "post",
        lambda *args, **kwargs: x_response(
            200,
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "token_type": "bearer",
                "expires_in": 7200,
            },
        ),
    )
    with pytest.raises(OSError, match="disk full"):
        client._refresh()
    with pytest.raises(RuntimeError, match="manual recovery"):
        client._refresh()
    with pytest.raises(RuntimeError, match="manual recovery"):
        XClient("client", "", "access", "refresh", path)._refresh()


def test_capture_real_animated_page(tmp_path, report, snapshot):
    snapshot_json = (
        json.dumps(snapshot, ensure_ascii=False).replace("&", "&amp;").replace("'", "&#39;")
    )
    paths = "<path class='prefecture shaking' d='M5 5h20v20H5z'/>" + "".join(
        "<path class='prefecture' d='M50 50h10v10H50z'/>" for _ in range(46)
    )
    html = f"""<!doctype html><style>
    .map-stage {{ width: 620px; height: 550px; background: white }}
    svg {{ width: 620px; height: 550px }}
    .shaking {{ animation: shake .33s infinite alternate; fill: red }}
    .map-zoom, .cookie-banner {{ position: fixed; inset: 0; background: magenta; z-index: 9999 }}
    @keyframes shake {{ from {{ transform: translateX(0px) }} to {{ transform: translateX(15px) }} }}
    </style><div class='map-stage is-previewing' data-event-id='{snapshot["event"]["id"]}'
      data-event-snapshot='{snapshot_json}'><div class='map-viewport'><svg>{paths}</svg>
      <div class='map-zoom'>Map controls</div></div></div>
      <div class='cookie-banner'>Analytics cookies</div>""".encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/" + snapshot["event"]["id"]:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        store = Store(tmp_path / "jobs.db")
        store.enqueue(report)
        job = store.claim()
        process_job(store, job, f"http://127.0.0.1:{server.server_port}", tmp_path, None)
        assert state(store, job["id"])["state"] == "previewed"
        gif = (tmp_path / f"{job['eid']}-{job['id']}.gif").read_bytes()
        image = Image.open(io.BytesIO(gif))
        assert image.size == (620, 550)
        assert image.n_frames > 1
        assert image.convert("RGB").getpixel((300, 300)) != (255, 0, 255)
        assert len(gif) < 15_000_000
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
