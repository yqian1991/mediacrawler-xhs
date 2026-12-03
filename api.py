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

jobs: dict[str, dict] = {}
job_result_paths: dict[str, list[Path]] = {}
background_tasks: set[asyncio.Task] = set()
active_job_id: str | None = None
job_lock = asyncio.Lock()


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


async def execute_search(job_id: str, keywords: str, max_notes: int) -> None:
    global active_job_id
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
    jobs[job_id]["status"] = "running"
    jobs[job_id]["started_at"] = datetime.now(timezone.utc).isoformat()

    try:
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

        jobs[job_id]["status"] = "succeeded" if return_code == 0 else "failed"
        if return_code != 0:
            jobs[job_id]["error"] = "Crawler exited unsuccessfully; inspect service logs privately"
        else:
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
        async with job_lock:
            if active_job_id == job_id:
                active_job_id = None


@app.post("/v1/xhs/search", status_code=202, dependencies=[Depends(require_token)])
async def start_search(request: SearchRequest):
    global active_job_id
    if not os.environ.get("XHS_COOKIES", "").strip():
        raise HTTPException(status_code=503, detail="XHS_COOKIES is not configured in the service environment")

    async with job_lock:
        if active_job_id is not None:
            raise HTTPException(status_code=409, detail="A crawl is already running")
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
        }
        active_job_id = job_id
        task = asyncio.create_task(execute_search(job_id, request.keywords, request.max_notes))
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

    return {"job_id": job_id, "status": "queued"}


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
