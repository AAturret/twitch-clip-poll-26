#!/usr/bin/env python3
"""Fetch Twitch clip links for a channel from 2026-01-01 00:00:00 to 2026-12-31 08:00:00."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


TOKEN_URL = "https://id.twitch.tv/oauth2/token"
API_BASE = "https://api.twitch.tv/helix"

# Default range: start of 2026 up to 2026-12-31 08:00:00 (CET, UTC+1)
DEFAULT_START = "2026-01-01T00:00:00+01:00"
DEFAULT_END = "2026-12-31T08:00:00+01:00"

# Split time window when approaching Twitch's ~1000 clips per query cap
WINDOW_SPLIT_THRESHOLD = 900
MIN_WINDOW_SECONDS = 3600


def load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from .env without overriding existing env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def parse_iso_utc(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp (supports Z or numeric offset) into UTC."""
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_channel(raw: str) -> str:
    """Extract lowercase Twitch login from name, @name, or channel URL."""
    value = raw.strip()
    if "twitch.tv" in value.lower():
        parsed = urllib.parse.urlparse(value if "://" in value else f"https://{value}")
        parts = [p for p in parsed.path.split("/") if p]
        if parts:
            value = parts[0]
    value = value.lstrip("@").strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{1,25}", value):
        raise ValueError(f"Invalid Twitch channel name: {raw!r}")
    return value


def http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    max_retries: int = 4,
) -> dict[str, Any]:
    """Perform HTTP JSON request with rate-limit and transient error retries."""
    req_headers = {"Accept": "application/json", "User-Agent": "ClipPollFetcher/1.0"}
    if headers:
        req_headers.update(headers)

    for attempt in range(1, max_retries + 1):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                remaining = resp.headers.get("Ratelimit-Remaining")
                reset = resp.headers.get("Ratelimit-Reset")
                body = json.loads(resp.read().decode("utf-8"))
                if remaining is not None and reset is not None:
                    try:
                        if int(remaining) <= 2:
                            wait_s = max(1.0, float(reset) - time.time() + 0.5)
                            time.sleep(min(wait_s, 60.0))
                    except ValueError:
                        pass
                return body
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429:
                reset_hdr = exc.headers.get("Ratelimit-Reset")
                wait_s = 5.0
                if reset_hdr:
                    try:
                        wait_s = max(1.0, float(reset_hdr) - time.time() + 1.0)
                    except ValueError:
                        pass
                print(f"  [Rate limit] Waiting {wait_s:.1f}s...", file=sys.stderr)
                time.sleep(min(wait_s, 65.0))
                continue
            if exc.code in (500, 502, 503, 504) and attempt < max_retries:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"Twitch API error (HTTP {exc.code}): {err_body}") from exc
        except urllib.error.URLError as exc:
            if attempt < max_retries:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"Network error: {exc.reason}") from exc

    raise RuntimeError("Exceeded max retries for Twitch API.")


def get_access_token(client_id: str, client_secret: str) -> str:
    """Request an OAuth2 app access token."""
    payload = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
        }
    ).encode("utf-8")
    result = http_json(
        TOKEN_URL,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=payload,
    )
    token = result.get("access_token")
    if not token:
        raise RuntimeError(f"Failed to get OAuth token: {result}")
    return str(token)


def get_broadcaster(channel_login: str, client_id: str, token: str) -> dict[str, Any]:
    """Resolve channel login to Twitch broadcaster object."""
    query = urllib.parse.urlencode({"login": channel_login})
    result = http_json(
        f"{API_BASE}/users?{query}",
        headers={"Client-Id": client_id, "Authorization": f"Bearer {token}"},
    )
    users = result.get("data", [])
    if not users:
        raise RuntimeError(f"Channel not found: {channel_login}")
    return users[0]


def fetch_window(
    broadcaster_id: str,
    start_dt: datetime,
    end_dt: datetime,
    client_id: str,
    token: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch paginated clips for a single time window."""
    headers = {"Client-Id": client_id, "Authorization": f"Bearer {token}"}
    clips: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None
    hit_cap = False

    while True:
        params: dict[str, str] = {
            "broadcaster_id": broadcaster_id,
            "started_at": format_rfc3339(start_dt),
            "ended_at": format_rfc3339(end_dt),
            "first": "100",
        }
        if cursor:
            params["after"] = cursor

        result = http_json(f"{API_BASE}/clips?{urllib.parse.urlencode(params)}", headers=headers)
        batch = result.get("data", [])
        if not batch:
            break
        clips.extend(batch)

        next_cursor = (result.get("pagination") or {}).get("cursor")
        if not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor

        if len(clips) >= WINDOW_SPLIT_THRESHOLD:
            hit_cap = True
            break

    return clips, hit_cap


def fetch_clips_range(
    broadcaster_id: str,
    start_dt: datetime,
    end_dt: datetime,
    client_id: str,
    token: str,
    window_days: int = 7,
) -> list[dict[str, Any]]:
    """Fetch all clips in [start_dt, end_dt] using adaptive window splitting."""
    now_utc = datetime.now(timezone.utc)
    query_end = min(end_dt, now_utc) if start_dt < now_utc < end_dt else end_dt

    windows: list[tuple[datetime, datetime]] = []
    cur = start_dt
    step = timedelta(days=max(1, window_days))
    while cur < query_end:
        nxt = min(cur + step, query_end)
        windows.append((cur, nxt))
        cur = nxt

    clips_by_id: dict[str, dict[str, Any]] = {}
    idx = 0

    while idx < len(windows):
        win_start, win_end = windows[idx]
        idx += 1

        span_s = (win_end - win_start).total_seconds()
        batch, hit_cap = fetch_window(broadcaster_id, win_start, win_end, client_id, token)

        if hit_cap and span_s > MIN_WINDOW_SECONDS:
            mid = win_start + timedelta(seconds=span_s / 2)
            print(f"  Splitting dense window {win_start:%Y-%m-%d %H:%M}..{win_end:%Y-%m-%d %H:%M}")
            windows.insert(idx, (mid, win_end))
            windows.insert(idx, (win_start, mid))
            continue

        added = 0
        for clip in batch:
            created_raw = clip.get("created_at", "")
            if not created_raw:
                continue
            created_dt = parse_iso_utc(created_raw)
            if not (start_dt <= created_dt <= end_dt):
                continue
            cid = clip["id"]
            if cid not in clips_by_id:
                clips_by_id[cid] = clip
                added += 1

        print(
            f"  Window {win_start:%Y-%m-%d} -> {win_end:%Y-%m-%d}: "
            f"+{added} clips (total: {len(clips_by_id)})"
        )

    return list(clips_by_id.values())


def save_files(clips: list[dict[str, Any]], out_dir: Path, base_name: str) -> tuple[Path, Path]:
    """Write clip metadata to CSV and plain URLs to TXT."""
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f"{base_name}.csv"
    txt_path = out_dir / f"{base_name}.txt"

    with txt_path.open("w", encoding="utf-8", newline="\n") as f:
        for clip in clips:
            f.write(f"{clip['url']}\n")

    fields = ["url", "title", "view_count", "created_at", "creator_name", "duration", "game_id", "id"]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for clip in clips:
            writer.writerow({field: clip.get(field, "") for field in fields})

    return csv_path, txt_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch Twitch clips from 2026-01-01 00:00:00 to 2026-12-31 08:00:00."
    )
    parser.add_argument("channel", nargs="?", help="Twitch channel login or URL.")
    parser.add_argument("--start", default=DEFAULT_START, help=f"Start ISO timestamp (default: {DEFAULT_START}).")
    parser.add_argument("--end", default=DEFAULT_END, help=f"End ISO timestamp (default: {DEFAULT_END}).")
    parser.add_argument("--min-views", type=int, default=0, help="Minimum clip views (default: 0).")
    parser.add_argument("--sort", choices=("views", "date_asc", "date_desc"), default="views")
    parser.add_argument("--limit", type=int, default=0, help="Max clips to save (0 = unlimited).")
    parser.add_argument("--window-days", type=int, default=7, help="Initial query window in days.")
    parser.add_argument("--out-name", default="clips", help="Base output filename (default: clips -> clips.csv/txt).")
    parser.add_argument("--out-dir", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--client-id", default=None)
    parser.add_argument("--client-secret", default=None)
    return parser.parse_args()


def main() -> int:
    script_dir = Path(__file__).resolve().parent
    load_dotenv(script_dir / ".env")
    args = parse_args()

    raw_channel = args.channel or input("Enter Twitch channel name or URL: ").strip()
    if not raw_channel:
        print("Error: channel name is required.", file=sys.stderr)
        return 1

    try:
        channel_login = normalize_channel(raw_channel)
        start_dt = parse_iso_utc(args.start)
        end_dt = parse_iso_utc(args.end)
        if end_dt <= start_dt:
            raise ValueError("End timestamp must be after start timestamp.")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    client_id = (args.client_id or os.environ.get("TWITCH_CLIENT_ID", "")).strip()
    client_secret = (args.client_secret or os.environ.get("TWITCH_CLIENT_SECRET", "")).strip()
    if not client_id or not client_secret:
        print("Error: set TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in .env or env vars.", file=sys.stderr)
        return 1

    try:
        print("1/3 Authenticating with Twitch API...")
        token = get_access_token(client_id, client_secret)

        print(f"2/3 Looking up channel '{channel_login}'...")
        broadcaster = get_broadcaster(channel_login, client_id, token)
        print(f"    Found: {broadcaster.get('display_name')} (ID: {broadcaster['id']})")

        print(f"3/3 Fetching clips from {format_rfc3339(start_dt)} to {format_rfc3339(end_dt)}...")
        clips = fetch_clips_range(
            broadcaster["id"], start_dt, end_dt, client_id, token, window_days=args.window_days
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.min_views > 0:
        clips = [c for c in clips if int(c.get("view_count", 0)) >= args.min_views]

    if args.sort == "views":
        clips.sort(key=lambda c: (-int(c.get("view_count", 0)), c.get("created_at", "")))
    elif args.sort == "date_asc":
        clips.sort(key=lambda c: c.get("created_at", ""))
    elif args.sort == "date_desc":
        clips.sort(key=lambda c: c.get("created_at", ""), reverse=True)

    if args.limit > 0:
        clips = clips[: args.limit]

    csv_path, txt_path = save_files(clips, args.out_dir, args.out_name)
    print(f"\nDone! Saved {len(clips)} clips.")
    print(f"  CSV: {csv_path}")
    print(f"  TXT: {txt_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
