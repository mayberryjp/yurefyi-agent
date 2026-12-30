# Shaking poster

A Dockerized HTTP receiver for [earthquake_mqtt_fetcher](https://github.com/mayberryjp/earthquake_mqtt_fetcher). It captures the selected [Yure](https://yure.fyi) map as a map-only animated GIF and can post it to X with a short earthquake summary. The original post has no link; a separate reply contains the Yure event URL. No AI or LLM is needed.

The reply is a second API write. [X's published pricing](https://docs.x.com/x-api/getting-started/pricing) lists separate rates for creating posts with and without URLs; it does not explicitly clarify this reply combination. Do not assume a reply reduces costs: check your Developer Console and set a spending limit.

**Prerequisite:** The Yure event page must expose the capture markers described in [YURE_INTEGRATION_SPEC.md](YURE_INTEGRATION_SPEC.md). If they are absent or inconsistent, jobs remain queued and retry; they are not posted.

## Setup

1. Copy `compose.example.yaml` to `compose.local.yaml` and edit its `environment` section. The local file is gitignored and excluded from the build context; keep it private and never commit credentials. Escape any literal `$` in a Compose value as `$$`. The default is `POST_ENABLED: "false"`: GIFs are saved to the persistent data volume, not posted. For actual posts, set it to `"true"` and supply OAuth 2.0 credentials as described below. API access and charges depend on your X plan. If you change `PORT` or `DATA_DIR`, also update the container port mapping or volume mount to match.
2. Run `docker compose -f compose.local.yaml pull`, then `docker compose -f compose.local.yaml up -d`. Inspect with `docker compose -f compose.local.yaml logs -f`.
3. Add the poster endpoint to the sender's comma-separated `RECEIVER_URLS`. If the sender runs on the same host with appropriate network access, use `http://HOST:8081/earthquakes`; for containers on the same Docker network use `http://shaking-poster:8081/earthquakes` and attach both services to that network. Compose publishes the port **only to host loopback** by default. Change networking deliberately if the sender is remote.
4. Send a test report and inspect the GIF in the named volume, for example `docker compose -f compose.local.yaml exec shaking-poster ls -l /data`. To copy it locally, use `docker compose -f compose.local.yaml cp shaking-poster:/data/EVENT-JOB.gif ./preview.gif`.
5. Once the preview and X credentials are verified, set `POST_ENABLED: "true"` in `compose.local.yaml` and recreate the service with `docker compose -f compose.local.yaml up -d`. Previewed jobs are not automatically posted; requeue a particular job as described below, or wait for a new update.

The default `compose.yaml` also runs without an env file and accepts the same settings from the shell or a Compose `.env` file. Use the private local copy above to put values directly in Compose.

### X OAuth 2.0

Obtain **user-context** tokens through [X's Authorization Code Flow with PKCE](https://docs.x.com/fundamentals/authentication/oauth-2-0/authorization-code), authorizing the account that will post. An app-only bearer token cannot post or upload this media. The included one-time helper requests `tweet.read`, `tweet.write`, `users.read`, `media`, and `offline.access`. X also accepts the deprecated `media.write` alias on existing tokens.

Set these values in your private Compose file:

| Variable | Value |
| --- | --- |
| `X_CLIENT_ID` | OAuth 2.0 Client ID, not an OAuth 1.0a API key |
| `X_CLIENT_SECRET` | Client secret for a confidential Web App / Automated App / bot; leave empty only for a registered public client |
| `X_ACCESS_TOKEN` | Initial OAuth 2.0 **user** access token; leave empty when using the helper |
| `X_REFRESH_TOKEN` | Initial refresh token issued with `offline.access`; leave empty when using the helper |

#### One-time authorization in Docker

1. Register this exact callback URL in your X app: `http://127.0.0.1:8787/callback`.
2. Put your Client ID and Client Secret in `compose.local.yaml`. Leave the access and refresh tokens empty and `POST_ENABLED: "false"`. Do not put secrets in chat, command-line arguments, or the tracked example file.
3. With Docker running, build the image and run the helper:

```sh
docker compose -f compose.local.yaml pull
docker compose -f compose.local.yaml run --rm -p 127.0.0.1:8787:8787 shaking-poster python -m shaking_poster.authorize --listen-host 0.0.0.0 --no-browser
```

4. Open the printed URL in a browser **on the Docker host**, sign in to the intended posting account, and approve access. The helper exchanges the code immediately, saves the user tokens in the shared data volume, and exits. No posts are created and tokens are not printed.
5. Once your GIF preview works, set `POST_ENABLED: "true"` and run `docker compose -f compose.local.yaml up -d`. The poster reads the saved tokens; you do not need to copy them into Compose.

If Docker runs on a remote server, forward its loopback callback port to your computer before opening the URL (for example, `ssh -L 8787:127.0.0.1:8787 YOUR_SERVER`). Never publish the callback port to the public Internet.

For a registered public client, leave `X_CLIENT_SECRET` empty and add `--public-client` to the helper command. The helper times out after 10 minutes; rerun it if authorization fails. To replace existing tokens, stop the receiver first and add `--replace`.

For **direct Python use instead of Docker**, run `python -m shaking_poster.authorize` from the project directory after installing `requirements.txt`. It prompts for the Client ID and hidden Client Secret, opens a browser, and saves `data/x_tokens.json` (or the directory selected by `DATA_DIR`). Set the same `X_CLIENT_ID` and `X_CLIENT_SECRET` in the receiver's environment. This local file is not automatically copied into a Docker volume.

When tokens are supplied through Compose, the app refreshes them before its first X request to establish their expiration time. Helper-created tokens already have an expiration time. The app then refreshes before expiry and retries authentication once on an explicit HTTP 401, never automatically replaying requests after a timeout.

Rotated access and refresh tokens are saved atomically in `DATA_DIR/x_tokens.json` (`/data/x_tokens.json` in Docker), with owner-only file permissions on Linux. That file takes precedence over the initial Compose tokens on restart. Keep the volume private, preserve it across deployments, and do not run multiple instances against the same volume. Volume backups now contain credentials and must be secured.

The app stops using a token pair only when X rejects the refresh with HTTP 400, or when X answered 200 (so the old refresh token is consumed) but the new tokens could not be validated or saved. The cause is recorded in the token file and repeated in `x_token_locked` log lines, including after a restart; the receiver keeps running and queueing reports. Every other failure (network error, timeout, 401, 429, 5xx) or an interrupted refresh is retried on the next X request; if X had in fact consumed the token, that retry gets a 400 and locks. A 401 usually means `X_CLIENT_ID` or `X_CLIENT_SECRET` is wrong, which needs a corrected setting rather than new tokens. To recover locked tokens, stop the service and rerun the authorization helper with `--replace`, then recreate the service. Do the same when changing the posting account or client, updating the Client ID and Secret as needed. If supplying external tokens instead, update your private Compose file and remove only `/data/x_tokens.json` before restarting. Resolve any uncertain posts/replies separately before retrying them.

The HTTP endpoint accepts the sender's `POST /earthquakes` JSON report, and responds successfully only after persisting it. It has **no authentication**: keep it on a trusted private network, never expose it publicly, and apply firewall rules. Run only one app instance per data volume. Back up the volume; it contains the durable queue and posting history.

### Logs and monitoring

```sh
docker compose -f compose.local.yaml logs --tail=100 -f shaking-poster
```

Logs include event and job IDs for queued reports, capture, previews, uploads, posts, replies, and retry or uncertain outcomes. Capture and upload completion include durations. `queue_recovery` reports interrupted work and existing uncertain jobs/replies at startup; uncertain outcomes require the manual checks below. To diagnose X authorization, search the logs for `x_client_ready` (where the tokens came from, whether a client secret is set, and their state), `x_token_refresh_needed`, `x_token_refresh_failed`, `x_token_locked`, `x_tokens_changed_on_disk` and `x_api_request_failed`. Failures from X include its `error`, `error_description`, `title`, `detail` and `errors` fields, truncated and with the client secret and tokens redacted. Token values are never logged. Failed jobs log a stage, exception type, application source location, a safe reason code for common known failures, and HTTP status where available rather than raw exception messages. Detailed errors are not retained, so these fields are the starting point for diagnosis.

Health-check requests are logged only at `DEBUG`. The example Compose files rotate Docker `json-file` logs at approximately 10 MB per file, keeping three files; add the same `logging` section to an existing private Compose file and recreate the container to apply it. Rotation discards older logs. Configure external collection and alerts if needed; this app does not send alerts or verify worker progress through `/ready`. Logs and queue data can contain event and post IDs; protect them and review before sharing. The application avoids intentionally logging secrets, request URLs, or raw exception messages on handled receiver paths, but cannot guarantee third-party/runtime output is free of sensitive data. The separate authorization helper intentionally prints an authorization URL; treat it as sensitive.

## Development and CI

Applicable guidance comes from [mayberryjp/coding_standards](https://github.com/mayberryjp/coding_standards/blob/main/BACKEND_CODING_STANDARDS.md), especially its Python quality gates, Docker/Compose rules, and single-workflow Docker publishing standard.

```sh
python -m pip install ".[dev]"
python -m playwright install chromium --only-shell
python -m ruff check .
python -m mypy shaking_poster
python -m bandit -r shaking_poster
python -m pytest --cov --cov-fail-under=80
```

On Linux, install Noto Sans CJK and use `python -m playwright install --with-deps chromium --only-shell`. `Makefile` provides equivalent `install`, `lint`, `typecheck`, `security`, `test`, `docker-build`, and `docker-run` targets.

The single `.github/workflows/docker-publish.yml` runs these checks and validates Compose on pull requests, pushes to `main`, and manual runs. It builds and smoke-tests the non-root container, including Chromium launch, writable storage, `/health`, and `/ready`. Tests use local fixtures and mocked X requests, never real posts or credentials.

Only successful runs on `main` publish to Docker Hub:

- `mayberry4477/yurefyi-agent:latest`
- `mayberry4477/yurefyi-agent:<full commit SHA>`

Publishing requires repository secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`, with write access to that Docker Hub namespace. If either secret is missing, publishing is skipped while quality checks and the container smoke test still run. Pull requests never log in or publish. Actions are pinned to commit SHAs, token permissions are read-only, and builds use `no-cache: true`.

Compose references the published image instead of a local build. For an unpublished local change, run `docker build -t mayberry4477/yurefyi-agent:dev .` and set the private Compose file's `image` to `mayberry4477/yurefyi-agent:dev` (or use `SHAKING_POSTER_IMAGE` with the default Compose file). Do not pull when using that local image.

`GET /health` reports that the HTTP process is alive; `GET /ready` checks the queue database and returns 503 when it is unavailable. Readiness intentionally does not call X or Yure or verify the worker's progress; it incurs no downstream API charges. There is no container healthcheck; the deployment platform should probe these endpoints.

`GET /status` shows whether posting is working, for example `curl -i http://127.0.0.1:8081/status`. `posting` is `ok` (HTTP 200), `failing` or `disabled` (both HTTP 503). `failing` means one of these: an X request failed and no post has succeeded since; a queued job failed (including map capture) and is waiting to retry; a post or reply is `uncertain`; a report was rejected or could not be saved and no new report has been saved since; or the background worker is erroring, has stopped, or has not progressed for 10 minutes. `last_error` holds the safe error codes, such as `stage=capture error_type=TimeoutError` or `reason=x_reauthorization_required`. `last_post_at` is the last successful post or reply in UTC, and `jobs` and `replies` count queue entries by state. An `uncertain` entry needs manual resolution. The endpoint does not call X: `ok` means no failure has been seen, not that the credentials were verified. Errors from X requests, reception and the worker, and the last post time, reset on restart; queue errors do not. If the container cannot start, for example with a missing or invalid token file, the endpoint is unreachable, so treat that as not posting too.

Scope adaptations: this app retains its existing package layout, standard-library HTTP server, and in-process worker. PostgreSQL, SQLAlchemy/Alembic, Bottle/Waitress, multi-process supervisord, and frontend tooling are not introduced. SQLite and JST earthquake display remain unchanged. Environment variables stay in Compose, not a separate example env file.

## Updates and recovery

Every materially changed report queues work. Duplicate deliveries are ignored; pending updates for the same event are coalesced, and identical Yure snapshots are not posted again. The GIF and text use the same verified Yure snapshot; the GIF contains the map without a separate summary panel or prefecture/intensity list. Source data discards the lower/upper suffix for JMA 5 and 6, so the post notes that those levels are approximate. This is not an early-warning or safety service.

Yure can lag the sender. Reports are matched to Yure by event ID only, and posts use Yure's data. An invalid snapshot, a missing event page, media-upload failure, or rendering failure is logged and retried every minute. A later report may supersede a pending one, so this is not an archive of every revision.

X post creation cannot be made exactly-once: a network timeout or crash may happen after X accepted the post. Such a job becomes `uncertain`, and further posts for that event are blocked. Check the X account before deciding. Job IDs and errors appear in logs; inspect states with `docker compose -f compose.local.yaml exec shaking-poster python -c "import sqlite3; print(*sqlite3.connect('/data/jobs.sqlite3').execute('select id,eid,state,error,post_id from jobs order by id'), sep='\\n')"`.

After confirming a post exists, record its X post ID:

```sh
docker compose -f compose.local.yaml exec shaking-poster python -m shaking_poster --resolve JOB_ID --posted POST_ID
```

Only if you confirmed it was **not** posted, or to explicitly requeue a preview after enabling posts:

```sh
docker compose -f compose.local.yaml exec shaking-poster python -m shaking_poster --resolve JOB_ID --retry
```

Link replies are queued separately and survive restarts. A reply is sent only after the parent post ID is recorded. If reply creation is interrupted or fails, its state becomes `uncertain` rather than risking a duplicate; the parent post is never retried just to send its reply. Inspect replies with `docker compose -f compose.local.yaml exec shaking-poster python -c "import sqlite3; print(*sqlite3.connect('/data/jobs.sqlite3').execute('select job_id,state,post_id,reply_id,error from replies order by job_id'), sep='\\n')"`.

After checking the parent thread on X, either record the existing reply ID or explicitly retry the reply:

```sh
docker compose -f compose.local.yaml exec shaking-poster python -m shaking_poster --resolve-reply JOB_ID --posted REPLY_ID
docker compose -f compose.local.yaml exec shaking-poster python -m shaking_poster --resolve-reply JOB_ID --retry
```

Choose **one** command, not both. When a previously uncertain parent is marked posted, its link reply is queued automatically. Posts from before this feature are not retroactively replied to. Pending replies are not sent while `POST_ENABLED=false`.

Jobs and previews have no automatic retention limit; monitor disk usage. GIF upload uses X API v2 chunked `tweet_gif` upload and waits for processing before creating the post. Credentials are never written to the job queue; refreshed tokens are stored separately in the private data volume.
