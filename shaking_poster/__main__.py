import argparse
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .diagnostics import describe_error
from .report import LABELS, event_url, fingerprint
from .store import Store
from .x_api import XClient

log = logging.getLogger("shaking_poster")
MAX_BODY = 1024 * 1024


def snapshot_signature(event: dict[str, Any], observed: dict[str, int]) -> str:
    return fingerprint(
        {
            "occurred_at": event["occurred_at"],
            "location": event.get("location"),
            "location_ja": event.get("location_ja"),
            "magnitude": event.get("magnitude"),
            "depth_km": event.get("depth_km"),
            "latitude": event.get("latitude"),
            "longitude": event.get("longitude"),
            "observations": observed,
        }
    )


def earthquake_timestamp(event: dict[str, Any]) -> str:
    occurred = event.get("occurred_at")
    if not isinstance(occurred, str):
        return "timestamp unknown"
    try:
        date = datetime.fromisoformat(occurred.replace("Z", "+00:00"))
        if date.tzinfo is None:
            return "timestamp unknown"
        jst = date.astimezone(timezone(timedelta(hours=9)))
        return jst.strftime("%Y-%m-%d %H:%M JST")
    except ValueError:
        return "timestamp unknown"


def prefecture_summary(observed: dict[str, int]) -> str:
    if not observed:
        return "none reported"
    entries = []
    for prefecture in sorted(observed):
        intensity = observed[prefecture]
        entries.append(f"{prefecture} {LABELS.get(intensity, 'unknown')}")
    return ", ".join(entries)


def earthquake_details(event: dict[str, Any], observed: dict[str, int]) -> tuple[str, str, str]:
    magnitude = event.get("magnitude")
    magnitude_text = str(magnitude) if magnitude is not None else "unknown"
    maximum = LABELS.get(max(observed.values(), default=0), "unknown")
    return magnitude_text, maximum, prefecture_summary(observed)


def post_text(event: dict[str, Any], observed: dict[str, int]) -> str:
    location = " ".join(
        str(event.get("location") or event.get("location_ja") or "Unknown location").split()
    )[:65]
    if re.search(r"https?://|www\.|\b[\w-]+(?:\.[\w-]+)+\b", location, re.IGNORECASE):
        location = "Unknown location"
    magnitude, maximum, prefectures = earthquake_details(event, observed)
    timestamp = earthquake_timestamp(event)
    note = (
        " JMA 5/6 levels are approximate."
        if any(intensity in (5, 7) for intensity in observed.values())
        else ""
    )
    return (
        f"JAPAN EARTHQUAKE\n"
        f"{location}\n"
        f"Timestamp: {timestamp}\n"
        f"Magnitude {magnitude} | Max JMA intensity {maximum}\n"
        f"Affected prefectures: {prefectures}\n"
        f"Animated shaking map.{note}"
    )


def reply_text(event: dict[str, Any], observed: dict[str, int], deeplink: str) -> str:
    magnitude, maximum, prefectures = earthquake_details(event, observed)
    timestamp = earthquake_timestamp(event)
    note = (
        "\nJMA 5/6 levels are approximate."
        if any(intensity in (5, 7) for intensity in observed.values())
        else ""
    )
    return (
        f"JAPAN EARTHQUAKE\n"
        f"Timestamp: {timestamp}\n"
        f"Affected prefectures: {prefectures}\n"
        f"Magnitude {magnitude}\n"
        f"Max JMA intensity {maximum}{note}\n"
        f"Earthquake Visualization: {deeplink}"
    )


def process_job(
    store: Store, job: dict[str, Any], base: str, data_dir: Path, client: XClient | None
) -> None:
    from .render import render

    started = time.monotonic()
    stage = "capture"
    log.info("job_started event_id=%s job_id=%s stage=%s", job["eid"], job["id"], stage)
    try:
        gif, event, observed = render(base, job["eid"])
        log.info(
            "capture_completed event_id=%s job_id=%s duration_ms=%d gif_bytes=%d prefectures=%d",
            job["eid"],
            job["id"],
            (time.monotonic() - started) * 1000,
            len(gif),
            len(observed),
        )
        stage = "prepare_post"
        signature = snapshot_signature(event, observed)
        if store.superseded(job):
            log.info("job_superseded event_id=%s job_id=%s", job["eid"], job["id"])
            return
        if store.is_published(job["eid"], signature):
            store.set_state(job["id"], "duplicate")
            log.info("job_unchanged event_id=%s job_id=%s", job["eid"], job["id"])
            return
        if client is None:
            stage = "save_preview"
            preview = data_dir / f"{job['eid']}-{job['id']}.gif"
            preview.write_bytes(gif)
            store.set_state(job["id"], "previewed")
            log.info("preview_saved event_id=%s job_id=%s", job["eid"], job["id"])
            return
        stage = "media_upload"
        upload_started = time.monotonic()
        log.info("media_upload_started event_id=%s job_id=%s", job["eid"], job["id"])
        media_id = client.upload(gif)
        log.info(
            "media_upload_completed event_id=%s job_id=%s duration_ms=%d",
            job["eid"],
            job["id"],
            (time.monotonic() - upload_started) * 1000,
        )
        stage = "prepare_post"
        deeplink = event_url(base, job["eid"])
        if not store.mark_posting(
            job,
            signature,
            deeplink,
            reply_text(event, observed, deeplink),
        ):
            log.info(
                "job_superseded event_id=%s job_id=%s stage=media_upload", job["eid"], job["id"]
            )
            return
    except Exception as exc:
        if store.superseded(job):
            log.info("job_superseded event_id=%s job_id=%s", job["eid"], job["id"])
            return
        error = describe_error(exc)
        log.error(
            "job_retry event_id=%s job_id=%s stage=%s retry_seconds=60 %s",
            job["eid"],
            job["id"],
            stage,
            error,
        )
        store.set_state(job["id"], "pending", f"stage={stage} {error}", delay=60)
        return
    log.info("post_started event_id=%s job_id=%s", job["eid"], job["id"])
    try:
        post_id = client.post(post_text(event, observed), media_id)
        store.complete(job, signature, post_id)
        safe_post_id = post_id if re.fullmatch(r"[0-9]{1,32}", post_id) else "unavailable"
        log.info(
            "post_completed event_id=%s job_id=%s post_id=%s", job["eid"], job["id"], safe_post_id
        )
    except Exception as exc:
        # A timeout, malformed response or database error can follow a successful post.
        error = describe_error(exc)
        log.error(
            "post_uncertain event_id=%s job_id=%s action=manual_resolution %s",
            job["eid"],
            job["id"],
            error,
        )
        store.set_state(job["id"], "uncertain", error)


def process_reply(store: Store, reply: dict[str, Any], client: XClient) -> None:
    log.info("reply_started event_id=%s job_id=%s", reply["eid"], reply["job_id"])
    try:
        text = reply.get("text") or reply["url"]
        reply_id = client.reply(text, reply["post_id"])
        store.finish_reply(reply["job_id"], reply_id)
        safe_reply_id = reply_id if re.fullmatch(r"[0-9]{1,32}", reply_id) else "unavailable"
        log.info(
            "reply_completed event_id=%s job_id=%s reply_id=%s",
            reply["eid"],
            reply["job_id"],
            safe_reply_id,
        )
    except Exception as exc:
        error = describe_error(exc)
        log.error(
            "reply_uncertain event_id=%s job_id=%s action=manual_resolution %s",
            reply["eid"],
            reply["job_id"],
            error,
        )
        store.uncertain_reply(reply["job_id"], error)


class Health:
    """In-memory failures outside job processing, reported by GET /status."""

    # Longer than any healthy job, including five minutes of X media processing.
    STALL_SECONDS = 600

    def __init__(self) -> None:
        self.reception_error: str | None = None
        self.worker_error: str | None = None
        self.worker_thread: threading.Thread | None = None
        self.worker_beat = time.monotonic()

    def error(self) -> str | None:
        if self.worker_thread is not None:
            if not self.worker_thread.is_alive():
                return "stage=worker reason=worker_stopped"
            if time.monotonic() - self.worker_beat > self.STALL_SECONDS:
                return "stage=worker reason=worker_stalled"
        return self.worker_error or self.reception_error


def worker(store: Store, base: str, data_dir: Path, client: XClient | None, health: Health) -> None:
    recovery_needed = False
    while True:
        health.worker_beat = time.monotonic()
        try:
            if recovery_needed:
                store.recover()
                recovery_needed = False
            reply = store.claim_reply() if client is not None else None
            if reply and client is not None:
                process_reply(store, reply, client)
            else:
                job = store.claim()
                if job:
                    process_job(store, job, base, data_dir, client)
                else:
                    time.sleep(2)
            health.worker_error = None
        except Exception as exc:
            error = describe_error(exc)
            log.error("worker_failed retry_seconds=2 %s", error)
            health.worker_error = f"stage=worker {error}"
            recovery_needed = True
            time.sleep(2)


def posting_status(client: XClient | None, problem: str | None) -> dict[str, str | None]:
    if client is None:
        return {"posting": "disabled", "last_error": problem, "last_post_at": None}
    error = client.last_error or problem
    posted = client.last_post_at
    return {
        "posting": "failing" if error else "ok",
        "last_error": error,
        "last_post_at": (
            datetime.fromtimestamp(posted, UTC).isoformat(timespec="seconds")
            if posted is not None
            else None
        ),
    }


def make_handler(
    store: Store, client: XClient | None = None, health: Health | None = None
) -> type[BaseHTTPRequestHandler]:
    monitor = health or Health()

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(10)

        def respond(self, status: int, message: str | dict[str, Any]) -> None:
            payload = {"message": message} if isinstance(message, str) else message
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/health":
                self.respond(200, {"status": "ok", "service": "shaking-poster"})
                return
            if self.path == "/ready":
                try:
                    with store.connect() as db:
                        db.execute("SELECT id FROM jobs LIMIT 1").fetchone()
                except sqlite3.Error as exc:
                    log.error("readiness_failed %s", describe_error(exc))
                    self.respond(
                        503,
                        {
                            "status": "error",
                            "code": "not_ready",
                            "error": "Queue database unavailable",
                        },
                    )
                    return
                self.respond(200, {"status": "ok"})
                return
            if self.path == "/status":
                try:
                    counts = store.state_counts()
                    queue_error = monitor.error() or store.unresolved_error()
                except sqlite3.Error as exc:
                    log.error("status_failed %s", describe_error(exc))
                    self.respond(503, "Queue database unavailable")
                    return
                status = posting_status(client, queue_error)
                self.respond(200 if status["posting"] == "ok" else 503, {**status, **counts})
                return
            self.respond(404, "Unknown endpoint")

        def do_POST(self) -> None:
            if self.path != "/earthquakes":
                self.respond(404, "Unknown endpoint")
                return
            try:
                if self.headers.get_content_type() != "application/json" or self.headers.get(
                    "Transfer-Encoding"
                ):
                    raise ValueError("Expected a JSON body with Content-Length")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_BODY:
                    raise ValueError("Invalid content length")
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError("Incomplete request")
                report = json.loads(body)
                added = store.enqueue(report)
            except (ValueError, UnicodeDecodeError, OSError) as exc:
                error = describe_error(exc)
                log.warning("report_rejected %s", error)
                monitor.reception_error = f"stage=reception {error}"
                self.respond(400, "Invalid earthquake report")
                return
            except Exception as exc:
                error = describe_error(exc)
                log.error("report_persist_failed %s", error)
                monitor.reception_error = f"stage=persist {error}"
                self.respond(500, "Could not persist report")
                return
            if added:
                monitor.reception_error = None
            self.respond(200, "Report queued" if added else "Duplicate report")

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            path = getattr(self, "path", "")
            command = getattr(self, "command", "")
            routes = ("/health", "/ready", "/status", "/earthquakes")
            route = path if path in routes else "other"
            method = command if command in ("GET", "POST") else "other"
            probes = ("/health", "/ready", "/status")
            level = logging.DEBUG if route in probes and code == 200 else logging.INFO
            status = code if isinstance(code, int) and 100 <= code <= 599 else "unknown"
            log.log(level, "http_request method=%s route=%s status=%s", method, route, status)

        def log_message(self, format: str, *args: Any) -> None:
            log.warning("http_server_error")

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Receive earthquake reports and create Yure GIF posts"
    )
    resolution = parser.add_mutually_exclusive_group()
    resolution.add_argument(
        "--resolve", type=int, metavar="JOB_ID", help="Resolve an uncertain or previewed job"
    )
    resolution.add_argument(
        "--resolve-reply", type=int, metavar="JOB_ID", help="Resolve an uncertain link reply"
    )
    parser.add_argument(
        "--posted", metavar="POST_ID", help="Mark the post or reply as successfully sent"
    )
    parser.add_argument(
        "--retry", action="store_true", help="Explicitly retry the selected post or reply"
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s"
    )
    data_dir = Path(os.getenv("DATA_DIR", "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(data_dir / "jobs.sqlite3")
    if args.resolve is not None or args.resolve_reply is not None:
        if bool(args.posted) == args.retry:
            parser.error("Resolution requires exactly one of --posted or --retry")
        if args.resolve_reply is not None:
            store.resolve_reply(args.resolve_reply, args.posted)
            log.info(
                "reply_resolved job_id=%s outcome=%s",
                args.resolve_reply,
                "posted" if args.posted else "retry",
            )
        else:
            store.resolve(args.resolve, args.posted)
            log.info(
                "job_resolved job_id=%s outcome=%s",
                args.resolve,
                "posted" if args.posted else "retry",
            )
        return
    if args.posted or args.retry:
        parser.error("--posted and --retry require --resolve or --resolve-reply")
    store.recover()
    base = os.getenv("YURE_URL", "https://yure.fyi").rstrip("/")
    parsed = urlparse(base)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("YURE_URL must be an HTTP(S) origin without a path")
    enabled = os.getenv("POST_ENABLED", "false").lower()
    if enabled not in ("true", "false"):
        raise ValueError("POST_ENABLED must be true or false")
    client = None
    if enabled == "true":
        client = XClient(
            os.getenv("X_CLIENT_ID"),
            os.getenv("X_CLIENT_SECRET"),
            os.getenv("X_ACCESS_TOKEN"),
            os.getenv("X_REFRESH_TOKEN"),
            data_dir / "x_tokens.json",
        )
    port = int(os.getenv("PORT", "8081"))
    # Container peers require this bind; Compose publishes only to host loopback.
    health = Health()
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(store, client, health))  # nosec B104
    health.worker_thread = threading.Thread(
        target=worker, args=(store, base, data_dir, client, health), daemon=True
    )
    health.worker_thread.start()
    log.warning("Receiver has no authentication; expose it only on a trusted private network")
    log.info(
        "Listening on port %s; posting %s", port, "enabled" if client else "disabled (preview mode)"
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
