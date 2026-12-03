from __future__ import annotations

import asyncio
import json
import os
import secrets
import uuid
import hashlib
import psycopg
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

API_TOKEN = os.environ.get("API_TOKEN", "")
if len(API_TOKEN) < 32:
    raise RuntimeError("API_TOKEN must be set to a random secret of at least 32 characters")

DATA_ROOT = Path(os.environ.get("DATA_ROOT", "/data"))
OUTPUT_DIR = DATA_ROOT / "output"
LOG_DIR = DATA_ROOT / "logs"
UPSTREAM_ROOT = Path(os.environ.get("MEDIACRAWLER_ROOT", "/opt/MediaCrawler"))
TIMEOUT_SECONDS = int(os.environ.get("JOB_TIMEOUT_SECONDS", "1800"))
HARD_LIMIT = max(1, min(int(os.environ.get("MAX_NOTES_HARD_LIMIT", "20")), 20))
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "").strip()
# Enforce a quiet period between crawls and a longer cooldown for repeated queries.
MIN_CRAWL_INTERVAL_SECONDS = max(0, int(os.environ.get("MIN_CRAWL_INTERVAL_SECONDS", "3600")))
THROTTLE_FILE = DATA_ROOT / "crawl_throttle.json"
JOBS_FILE = DATA_ROOT / "crawl_jobs.json"

for directory in (OUTPUT_DIR, LOG_DIR, DATA_ROOT / "browser"):
    directory.mkdir(parents=True, exist_ok=True)

app = FastAPI(
    title="XHS Crawler API",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

if ALLOWED_ORIGIN:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[ALLOWED_ORIGIN],
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )

def load_jobs() -> dict[str, dict]:
    try:
        value = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            return {}
        restored = {str(key): item for key, item in value.items() if isinstance(item, dict)}
        # A process restart cannot resume an in-flight subprocess. Preserve its history
        # but make the interruption explicit instead of showing a permanently running job.
        for job in restored.values():
            if job.get("status") == "running":
                job["status"] = "interrupted"
                job["error"] = "Railway restarted while this crawl was running."
                job["finished_at"] = datetime.now(timezone.utc).isoformat()
        return restored
    except (OSError, json.JSONDecodeError):
        return {}


def persist_jobs() -> None:
    temporary = JOBS_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
    temporary.replace(JOBS_FILE)

    # Keep a durable, queryable copy of every job in Supabase. The JSON file
    # remains a local fallback if the database is temporarily unavailable.
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        return
    try:
        with psycopg.connect(database_url, connect_timeout=10, prepare_threshold=None) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS xhs_crawl_jobs (
                        job_id UUID PRIMARY KEY,
                        keywords TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        job_data JSONB NOT NULL
                    )
                """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS xhs_crawl_jobs_created_at_idx
                    ON xhs_crawl_jobs (created_at DESC)
                """)
                for job in jobs.values():
                    created_at = job.get("created_at") or datetime.now(timezone.utc).isoformat()
                    cursor.execute("""
                        INSERT INTO xhs_crawl_jobs
                            (job_id, keywords, status, created_at, updated_at, job_data)
                        VALUES (%s, %s, %s, %s::timestamptz, NOW(), %s::jsonb)
                        ON CONFLICT (job_id) DO UPDATE SET
                            keywords = EXCLUDED.keywords,
                            status = EXCLUDED.status,
                            updated_at = NOW(),
                            job_data = EXCLUDED.job_data
                    """, (
                        job["job_id"],
                        str(job.get("keywords") or ""),
                        str(job.get("status") or "unknown"),
                        created_at,
                        json.dumps(job, ensure_ascii=False),
                    ))
    except Exception as error:
        # Never prevent a crawl from starting or finishing because history
        # persistence is temporarily unavailable; the local file is retained.
        print(f"[Supabase job history error] {type(error).__name__}: {str(error)[:300]}", flush=True)


jobs: dict[str, dict] = load_jobs()
# Migrate existing Railway JSON history into Supabase on service startup and
# persist any restart-induced "interrupted" status changes.
persist_jobs()
job_result_paths: dict[str, list[Path]] = {}
background_tasks: set[asyncio.Task] = set()
active_job_ids: set[str] = {job_id for job_id, job in jobs.items() if job.get("status") == "queued"}
job_lock = asyncio.Lock()
execution_lock = asyncio.Lock()
MAX_QUEUED_JOBS = 50


async def require_token(authorization: str | None = Header(default=None)) -> None:
    expected = f"Bearer {API_TOKEN}"
    if not authorization or not secrets.compare_digest(authorization, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


class SearchRequest(BaseModel):
    model_config = {"extra": "forbid"}

    keywords: str = Field(min_length=1, max_length=200)
    max_notes: int = Field(default=10, ge=1, le=HARD_LIMIT)

    @field_validator("keywords")
    @classmethod
    def validate_keywords(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("keywords must be plain, non-empty text")
        return value


def load_throttle_state() -> dict:
    try:
        value = json.loads(THROTTLE_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def parse_throttle_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def record_crawl_start(keywords: str, now: datetime) -> None:
    state = load_throttle_state()
    keyword_hash = hashlib.sha256(keywords.casefold().strip().encode("utf-8")).hexdigest()
    keyword_times = state.get("keyword_last_started_at")
    if not isinstance(keyword_times, dict):
        keyword_times = {}
    keyword_times[keyword_hash] = now.isoformat()
    # Keep only the most recent 500 keyword timestamps.
    if len(keyword_times) > 500:
        ordered = sorted(
            keyword_times.items(),
            key=lambda item: parse_throttle_time(item[1]) or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        keyword_times = dict(ordered[:500])
    state["last_started_at"] = now.isoformat()
    state["keyword_last_started_at"] = keyword_times
    temporary = THROTTLE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    temporary.replace(THROTTLE_FILE)


def read_result_records(paths: list[Path], limit: int = 200) -> list[dict]:
    records: list[dict] = []
    for path in paths:
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if len(records) >= limit:
                        return records
                    if not line.strip():
                        continue
                    try:
                        value = json.loads(line)
                        if isinstance(value, dict):
                            records.append(value)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            continue
    return records


def persist_result_records(job_id: str, keywords: str, records: list[dict]) -> int:
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise RuntimeError("DATABASE_URL is not configured")

    with psycopg.connect(database_url, connect_timeout=15, prepare_threshold=None) as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS xhs_crawl_results (
                    id BIGSERIAL PRIMARY KEY,
                    job_id UUID NOT NULL,
                    keywords TEXT NOT NULL,
                    note_key TEXT NOT NULL,
                    note_data JSONB NOT NULL,
                    crawled_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (job_id, note_key)
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS xhs_crawl_results_crawled_at_idx
                ON xhs_crawl_results (crawled_at DESC, id DESC)
            """)
            saved = 0
            for record in records:
                serialized = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                source_id = next((str(record[key]) for key in ("note_id", "id", "noteId", "noteId") if record.get(key) not in (None, "")), None)
                note_key = source_id or hashlib.sha256(serialized.encode("utf-8")).hexdigest()
                # Prefer the source keyword attached to each note; fall back to
                # the job query only when the crawler record has no source_keyword.
                note_keyword = str(record.get("source_keyword") or keywords).strip()
                cursor.execute("""
                    INSERT INTO xhs_crawl_results (job_id, keywords, note_key, note_data)
                    VALUES (%s, %s, %s, %s::jsonb)
                    ON CONFLICT (job_id, note_key) DO NOTHING
                """, (job_id, note_keyword, note_key, serialized))
                saved += cursor.rowcount
    return saved


@app.get("/health")
async def health():
    return {"status": "ok", "platform": "xhs"}


async def _execute_search_locked(job_id: str, keywords: str, max_notes: int, scheduled_at: datetime) -> None:
    log_path = LOG_DIR / f"{job_id}.log"
    env = os.environ.copy()
    env.update(
        {
            "XHS_KEYWORDS": keywords,
            "XHS_MAX_NOTES": str(max_notes),
            "XHS_JOB_OUTPUT_DIR": str(OUTPUT_DIR / "jobs" / job_id),
            "PYTHONUNBUFFERED": "1",
        }
    )
    command = [
        "uv", "run", "--project", str(UPSTREAM_ROOT), "main.py",
        "--platform", "xhs",
        "--lt", "cookie",
        "--type", "search",
        "--save_data_option", "jsonl",
    ]
    try:
        # Keep the job visible as queued while the service enforces the minimum
        # interval. The API request succeeds immediately; only execution waits.
        delay = (scheduled_at - datetime.now(timezone.utc)).total_seconds()
        if delay > 0:
            jobs[job_id]["next_run_at"] = scheduled_at.isoformat()
            persist_jobs()
            await asyncio.sleep(delay)
        started_at = datetime.now(timezone.utc)
        record_crawl_start(keywords, started_at)
        jobs[job_id]["status"] = "running"
        jobs[job_id]["started_at"] = started_at.isoformat()
        jobs[job_id].pop("next_run_at", None)
        persist_jobs()

        with log_path.open("ab") as log_file:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(UPSTREAM_ROOT),
                env=env,
                stdout=log_file,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                return_code = await asyncio.wait_for(process.wait(), timeout=TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                jobs[job_id]["status"] = "timed_out"
                jobs[job_id]["error"] = "Crawl exceeded the configured time limit"
                return

        if return_code != 0:
            try:
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                log_text = ""
            if "[XHS verification required]" in log_text:
                jobs[job_id]["status"] = "verification_required"
                jobs[job_id]["error"] = (
                    "Xiaohongshu requires interactive verification. The crawl was stopped "
                    "without retrying. Complete any verification in the official app or website "
                    "and wait before starting another crawl."
                )
            else:
                jobs[job_id]["status"] = "failed"
                jobs[job_id]["error"] = "Crawler exited unsuccessfully; inspect service logs privately"
        else:
            jobs[job_id]["status"] = "succeeded"
            # Each job writes to its own directory. Never scan shared daily
            # JSONL files: upstream appends to those files across separate searches.
            job_output_dir = OUTPUT_DIR / "jobs" / job_id
            result_paths = sorted(job_output_dir.rglob("*.jsonl")) if job_output_dir.exists() else []
            job_result_paths[job_id] = result_paths
            jobs[job_id]["files"] = [
                {"name": path.name, "size_bytes": path.stat().st_size}
                for path in result_paths
            ]
            records = read_result_records(result_paths)
            jobs[job_id]["result_count"] = len(records)
            try:
                saved_count = await asyncio.to_thread(persist_result_records, job_id, keywords, records)
                jobs[job_id]["storage_status"] = "saved"
                jobs[job_id]["saved_count"] = saved_count
            except Exception as storage_error:
                jobs[job_id]["storage_status"] = "failed"
                jobs[job_id]["storage_error"] = type(storage_error).__name__
                # Keep actionable diagnostics in the private Railway job log without exposing credentials.
                database_url = os.environ.get("DATABASE_URL", "").strip()
                safe_detail = str(storage_error).replace(database_url, "[DATABASE_URL REDACTED]") if database_url else str(storage_error)
                safe_detail = safe_detail[:600]
                with log_path.open("a", encoding="utf-8") as diagnostic_log:
                    diagnostic_log.write(
                        f"\\n[Supabase persistence error] {type(storage_error).__name__}: {safe_detail}\\n"
                    )
                jobs[job_id]["error"] = "Crawl completed, but saving results to the database failed"
    except Exception:
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["error"] = "Crawler could not be started; inspect service logs privately"
    finally:
        jobs[job_id]["finished_at"] = datetime.now(timezone.utc).isoformat()
        persist_jobs()
        active_job_ids.discard(job_id)


async def execute_search(job_id: str, keywords: str, max_notes: int, scheduled_at: datetime) -> None:
    # Serialize actual crawls. Each queued task rechecks the persisted start time
    # after acquiring the lock, so long-running crawls cannot overlap.
    async with execution_lock:
        state = load_throttle_state()
        last_started = parse_throttle_time(state.get("last_started_at"))
        now = datetime.now(timezone.utc)
        next_start = now
        if last_started and MIN_CRAWL_INTERVAL_SECONDS:
            next_start = max(next_start, datetime.fromtimestamp(
                last_started.timestamp() + MIN_CRAWL_INTERVAL_SECONDS, tz=timezone.utc
            ))
        scheduled_at = max(scheduled_at, next_start)
        jobs[job_id]["scheduled_at"] = scheduled_at.isoformat()
        if scheduled_at > now:
            jobs[job_id]["next_run_at"] = scheduled_at.isoformat()
        persist_jobs()
        await _execute_search_locked(job_id, keywords, max_notes, scheduled_at)


@app.on_event("startup")
async def resume_queued_jobs() -> None:
    # Queued jobs survive a Railway restart; only an interrupted running job
    # is marked interrupted by load_jobs(). Resume the remaining queue in order.
    queued = sorted(
        (job for job in jobs.values() if job.get("status") == "queued"),
        key=lambda job: str(job.get("created_at") or ""),
    )
    for job in queued:
        job_id = str(job["job_id"])
        task = asyncio.create_task(execute_search(
            job_id,
            str(job.get("keywords") or ""),
            int(job.get("max_notes") or 10),
            parse_throttle_time(job.get("scheduled_at")) or datetime.now(timezone.utc),
        ))
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)


@app.post("/v1/xhs/search", status_code=202, dependencies=[Depends(require_token)])
async def start_search(request: SearchRequest):
    if not os.environ.get("XHS_COOKIES", "").strip():
        raise HTTPException(status_code=503, detail="XHS_COOKIES is not configured in the service environment")

    async with job_lock:
        if len(active_job_ids) >= MAX_QUEUED_JOBS:
            raise HTTPException(status_code=429, detail=f"The queue is full ({MAX_QUEUED_JOBS} jobs maximum). Try again after a job finishes.")

        now = datetime.now(timezone.utc)
        throttle_state = load_throttle_state()
        last_any = parse_throttle_time(throttle_state.get("last_started_at"))
        scheduled_at = now
        if last_any and MIN_CRAWL_INTERVAL_SECONDS:
            scheduled_at = max(scheduled_at, datetime.fromtimestamp(
                last_any.timestamp() + MIN_CRAWL_INTERVAL_SECONDS, tz=timezone.utc
            ))
        # Place this job after every job already waiting in the queue.
        for queued_job in jobs.values():
            if queued_job.get("status") in ("queued", "running"):
                queued_at = parse_throttle_time(queued_job.get("scheduled_at")) or parse_throttle_time(queued_job.get("started_at"))
                if queued_at and MIN_CRAWL_INTERVAL_SECONDS:
                    scheduled_at = max(scheduled_at, queued_at + __import__("datetime").timedelta(seconds=MIN_CRAWL_INTERVAL_SECONDS))

        job_id = str(uuid.uuid4())
        created_at = datetime.now(timezone.utc).isoformat()
        jobs[job_id] = {
            "job_id": job_id,
            "platform": "xhs",
            "type": "search",
            "status": "queued",
            "created_at": created_at,
            "keywords": request.keywords,
            "max_notes": request.max_notes,
            "scheduled_at": scheduled_at.isoformat(),
        }
        persist_jobs()
        active_job_ids.add(job_id)
        task = asyncio.create_task(execute_search(job_id, request.keywords, request.max_notes, scheduled_at))
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

    return {"job_id": job_id, "status": "queued", "scheduled_at": scheduled_at.isoformat()}


@app.get("/v1/jobs", dependencies=[Depends(require_token)])
async def list_jobs(limit: int = 100):
    bounded_limit = max(1, min(limit, 200))
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if database_url:
        try:
            def read_database_jobs():
                with psycopg.connect(database_url, connect_timeout=10, prepare_threshold=None) as connection:
                    with connection.cursor() as cursor:
                        cursor.execute("""
                            CREATE TABLE IF NOT EXISTS xhs_crawl_jobs (
                                job_id UUID PRIMARY KEY,
                                keywords TEXT NOT NULL,
                                status TEXT NOT NULL,
                                created_at TIMESTAMPTZ NOT NULL,
                                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                                job_data JSONB NOT NULL
                            )
                        """)
                        cursor.execute("""
                            CREATE INDEX IF NOT EXISTS xhs_crawl_jobs_created_at_idx
                            ON xhs_crawl_jobs (created_at DESC)
                        """)
                        cursor.execute("""
                            SELECT job_data FROM xhs_crawl_jobs
                            ORDER BY created_at DESC LIMIT %s
                        """, (bounded_limit,))
                        return [row[0] for row in cursor.fetchall()]
            stored = await asyncio.to_thread(read_database_jobs)
            return {"count": len(stored), "jobs": stored, "source": "supabase"}
        except Exception as error:
            print(f"[Supabase job history read error] {type(error).__name__}: {str(error)[:300]}", flush=True)

    ordered = sorted(jobs.values(), key=lambda job: str(job.get("created_at") or ""), reverse=True)
    return {"count": len(ordered), "jobs": ordered[:bounded_limit], "source": "railway_fallback"}


@app.get("/v1/jobs/{job_id}", dependencies=[Depends(require_token)])
async def get_job(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found (job state is not persisted across restarts)")
    return job


@app.get("/v1/jobs/{job_id}/results", dependencies=[Depends(require_token)])
async def get_job_results(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") != "succeeded":
        raise HTTPException(status_code=409, detail="Results are available after a successful crawl")
    records = read_result_records(job_result_paths.get(job_id, []))
    return {"job_id": job_id, "count": len(records), "results": records}
