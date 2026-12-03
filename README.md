# MediaCrawler — Xiaohongshu (XHS) Railway service

A small, authenticated API wrapper around [NanmiCoder/MediaCrawler](https://github.com/NanmiCoder/MediaCrawler), configured for Xiaohongshu only. The Docker image checks out the upstream project during build; this repository contains the deployment and security layer.

> **License notice:** The upstream MediaCrawler repository is distributed under NON-COMMERCIAL LEARNING LICENSE 1.1. This deployment is for permitted non-commercial learning/research only unless you have written permission for another use. Follow Xiaohongshu's terms, applicable law, and reasonable request limits. Do not use this service to evade access controls, CAPTCHA, or platform restrictions.

## API

All endpoints except `GET /health` require `Authorization: Bearer $API_TOKEN`.

- `GET /health` — public liveness check.
- `POST /v1/xhs/search` — enqueue a bounded XHS keyword search.
- `GET /v1/jobs/{job_id}` — read job state and generated file metadata.
- `GET /v1/jobs/{job_id}/results` — retrieve up to 200 parsed JSONL records from a completed job.

Example request:

```bash
curl -X POST "$SERVICE_URL/v1/xhs/search" \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"keywords":"coffee shops","max_notes":10}'
```

The API accepts keywords and a small result limit only. It does not accept shell commands, arbitrary URLs, platform names, or arbitrary crawler arguments. Only one crawl can run at a time, but up to 50 jobs can be accepted into the queue. Jobs are accepted immediately and remain visible as `queued`; the service runs them sequentially and enforces a one-hour minimum interval between actual crawl starts. The first job can start immediately when no recent crawl is recorded. Queued jobs are resumed after a Railway restart; a job that was already running at restart is marked `interrupted`. The scheduled start time is included in job metadata. Cooldown timestamps are stored in `/data/crawl_throttle.json`, so redeploys/restarts do not reset them. Set `MIN_CRAWL_INTERVAL_SECONDS` to `0` only if you intentionally want to disable this protection. If XHS returns a CAPTCHA/verification response (HTTP 461/471), the crawler stops immediately without retrying and the job reports `verification_required`. Job metadata is held in memory; crawler output, browser profile, and logs are stored under `/data`. After a successful crawl, up to 200 parsed notes are also inserted into the Supabase `xhs_crawl_results` table. The table and index are created automatically when the first successful job is saved. The same Supabase `DATABASE_URL` used by the main website must also be configured in Railway.

## Railway deployment

1. Create a Railway project and deploy this GitHub repository from Dockerfile.
2. Add a Railway Volume mounted at `/data` (recommend at least 2 GB to start).
3. Set the variables below in Railway. Generate a long random `API_TOKEN`; do not commit it.
4. Set the health check path to `/health`, expose the service on Railway's generated domain, and deploy.

Required variables:

| Variable | Description |
|---|---|
| `API_TOKEN` | Long random bearer token; required or the service refuses to start |
| `XHS_COOKIES` | Your own valid XHS session cookie, stored only as a Railway secret |
| `DATABASE_URL` | Supabase PostgreSQL connection string; used to persist completed crawl results |
| `ALLOWED_ORIGIN` | Exact Netlify origin, e.g. `https://super-simple-fun.netlify.app`; CORS is restricted to this origin |

Optional:

| Variable | Default | Description |
|---|---:|---|
| `PORT` | `8080` | Railway injects this automatically |
| `MAX_NOTES_HARD_LIMIT` | `20` | Upper bound enforced by the API |
| `JOB_TIMEOUT_SECONDS` | `1800` | Maximum run time per crawl |
| `MIN_CRAWL_INTERVAL_SECONDS` | `3600` (1 hour) | Minimum interval between actual crawl starts; jobs are accepted and queued during this interval, with timestamps persisted on the Railway volume |
| `UPSTREAM_REF` | `main` at build time | Git ref used by Docker to clone upstream |

### XHS login/session

This service uses cookie login in headless mode. Obtain and maintain your own session through the normal official website/app login flow. Store the cookie only in Railway's `XHS_COOKIES` variable. Never put it in GitHub, browser JavaScript, Netlify public variables, logs, or issue reports. Sessions expire and may need to be refreshed. Do not automate or bypass CAPTCHA or other verification.

### Persistent storage

Mount the Railway volume at exactly `/data`. The container writes:
- `/data/output` — crawler data files
- `/data/browser` — Playwright profile/session files
- `/data/logs` — per-job logs

## Calling it from Netlify / Next.js

Call this API only from a server-side route or server action. Keep the token in a server-only Netlify environment variable named `MEDIACRAWLER_API_TOKEN`; store the Railway URL in `MEDIACRAWLER_API_URL`. Never prefix the token with `NEXT_PUBLIC_`.

Example server-side request:

```ts
const response = await fetch(`${process.env.MEDIACRAWLER_API_URL}/v1/xhs/search`, {
  method: "POST",
  headers: {
    Authorization: `Bearer ${process.env.MEDIACRAWLER_API_TOKEN}`,
    "Content-Type": "application/json",
  },
  body: JSON.stringify({ keywords: "coffee shops", max_notes: 10 }),
  cache: "no-store",
});
if (!response.ok) throw new Error(`MediaCrawler API error: ${response.status}`);
const job = await response.json();
```

For a production integration, put this call behind your own authenticated Netlify route, validate the current user, and apply your own request quota. CORS is not an authentication mechanism; the bearer token is.

## Local Docker test

```bash
docker build -t mediacrawler-xhs .
docker run --rm -p 8080:8080 \
  -e API_TOKEN='replace-with-a-long-random-secret' \
  -e XHS_COOKIES='your-own-session-cookie' \
  -e ALLOWED_ORIGIN='http://localhost:3000' \
  -v "$PWD/data:/data" \
  mediacrawler-xhs
``

Then call `GET http://localhost:8080/health`.

## Upstream updates

The Docker build clones upstream MediaCrawler. For reproducible production builds, set Docker build arg `UPSTREAM_REF` to a reviewed upstream commit SHA rather than tracking `main`. Review upstream changes and this project's license before updating.
