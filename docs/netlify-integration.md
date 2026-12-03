# Netlify / Next.js server-side integration

Do not call the crawler from browser JavaScript. The API token must remain server-side.

## Netlify environment variables

Set these in Netlify (Functions / build environment):
- `MEDIACRAWLER_API_URL`: your Railway public URL, without a trailing slash.
- `MEDIACRAWLER_API_TOKEN`: same secret as Railway's `API_TOKEN`.

Do not use a `NEXT_PUBLIC_` prefix.

## Example Next.js route

Create `app/api/xhs-search/route.ts` in the Netlify-hosted Next.js app:

```ts
import { NextRequest, NextResponse } from "next/server";

// Add your app's real user/admin authentication check here before calling Railway.
export async function POST(request: NextRequest) {
  const { keywords, max_notes } = await request.json();

  if (typeof keywords !== "string" || keywords.trim().length < 1 || keywords.length > 200) {
    return NextResponse.json({ error: "Invalid keywords" }, { status: 400 });
  }

  const count = Number(max_notes ?? 10);
  if (!Number.isInteger(count) || count < 1 || count > 20) {
    return NextResponse.json({ error: "max_notes must be between 1 and 20" }, { status: 400 });
  }

  const baseUrl = process.env.MEDIACRAWLER_API_URL;
  const token = process.env.MEDIACRAWLER_API_TOKEN;
  if (!baseUrl || !token) {
    return NextResponse.json({ error: "Crawler service is not configured" }, { status: 503 });
  }

  const upstream = await fetch(`${baseUrl.replace(/\\/$/, "")}/v1/xhs/search`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ keywords: keywords.trim(), max_notes: count }),
    cache: "no-store",
  });

  const body = await upstream.json().catch(() => ({ error: "Invalid crawler response" }));
  return NextResponse.json(body, { status: upstream.status });
}
```

Also create status/results routes (or extend this route) that forward `GET /v1/jobs/{job_id}` and `GET /v1/jobs/{job_id}/results` with the same server-side bearer token. Authenticate the caller in your app before forwarding either request. Add per-user quotas; the Railway service itself allows only one active crawl at a time.

The Railway CORS allowlist is for browser-origin hygiene only. Server-to-server Netlify calls do not depend on CORS.
