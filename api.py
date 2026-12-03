from __future__ import annotations

import asyncio
import json
import os
import secrets
import uuid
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
            result_paths = [
                path for path in sorted(OUTPUT_DIR.rglob("*.jsonl"))
                if path.is_file() and path.stat().st_mtime >= datetime.fromisoformat(jobs[job_id]["created_at"]).timestamp()
            ][:20]
            job_result_paths[job_id] = result_paths
            jobs[job_id]["files"] = [
                {"name": path.name, "size_bytes": path.stat().st_size}
                for path in result_paths
            ]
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
    records = []
    for path in job_result_paths.get(job_id, []):
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if len(records) >= 200:
                        break
                    if line.strip():
                        try:
                            records.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        except OSError:
            continue
        if len(records) >= 200:
            break
    return {"job_id": job_id, "count": len(records), "results": records}
