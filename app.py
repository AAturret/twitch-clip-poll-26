"""Adaptive Least-Filled ranked tier list server with SQLite storage and CSV export."""

from __future__ import annotations

import base64
import csv
import hmac
import html
import io
import json
import math
import os
import random
import re
import secrets
import sqlite3
import string
import threading
import time
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from collections.abc import Iterator
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


TOKEN_CHARS = string.ascii_letters + string.digits
CLIP_SLUG_RE = re.compile(r"(?:/clip/|clips\.twitch\.tv/)([A-Za-z0-9_-]+)")
# Tiers that allow up to 2 clips in double mode (A through F)
DOUBLE_TIERS = {"A", "B", "C", "D", "E", "F"}


class Config:
    def __init__(self) -> None:
        self.host = os.environ.get("HOST", "0.0.0.0")
        self.port = int(os.environ.get("PORT", "8000"))
        self.clips_csv = Path(os.environ.get("CLIPS_CSV", "/config/clips.csv"))
        self.tiers_file = Path(os.environ.get("TIERS_FILE", "/config/tiers.json"))
        self.poll_html = Path(os.environ.get("POLL_HTML", "/app/poll.html"))
        self.poll_mode = os.environ.get("POLL_MODE", "single")
        if self.poll_mode not in ("single", "double_af"):
            raise ValueError("POLL_MODE must be single or double_af.")
        self.data_dir = Path(os.environ.get("DATA_DIR", "/data"))
        self.items_per_round = int(os.environ.get("ITEMS_PER_ROUND", "7"))
        self.allow_repeats = os.environ.get("ALLOW_REPEATS", "0") == "1"
        self.max_weight_tolerance = int(os.environ.get("MAX_WEIGHT_TOLERANCE", "2"))
        self.session_ttl_seconds = int(os.environ.get("SESSION_TTL_SECONDS", "1800"))
        self.poll_title = os.environ.get("POLL_TITLE", "Clips 2026 - Ranked Tier List")
        self.poll_description = os.environ.get("POLL_DESCRIPTION") or (
            "Obejrzyj klipy, ułóż własną tierlistę i zagłosuj!"
        )
        self.theme_color = os.environ.get("POLL_THEME_COLOR") or "#9146FF"
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", self.theme_color):
            raise ValueError("POLL_THEME_COLOR must be a #RRGGBB color.")
        self.public_url = os.environ.get("POLL_PUBLIC_URL", "").strip()
        if self.public_url:
            url = urlparse(self.public_url)
            if (url.scheme not in ("https", "http") or not url.hostname or url.username is not None
                    or url.path not in ("", "/") or url.params or url.query or url.fragment
                    or any(c.isspace() or c in "?#\\;" for c in self.public_url)):
                raise ValueError("POLL_PUBLIC_URL must be an HTTP(S) origin without a path.")
            _ = url.port  # Validate the optional port.
            self.public_url = self.public_url.rstrip("/")
        self.starts_per_minute = int(os.environ.get("STARTS_PER_MINUTE", "120"))
        if self.starts_per_minute < 0:
            raise ValueError("STARTS_PER_MINUTE cannot be negative.")
        self.admin_user = os.environ.get("ADMIN_USER", "admin")
        self.admin_password = os.environ.get("ADMIN_PASSWORD", "")


def extract_clip_slug(url: str, fallback_id: str) -> str:
    """Extract Twitch clip slug from clip URL or fallback ID."""
    match = CLIP_SLUG_RE.search(url or "")
    if match:
        return match.group(1)
    if fallback_id and re.fullmatch(r"[A-Za-z0-9_-]{8,}", fallback_id):
        return fallback_id
    return ""


def load_tiers(path: Path) -> list[dict[str, Any]]:
    """Load tier definitions from JSON."""
    if not path.is_file():
        raise FileNotFoundError(f"Tiers file not found: {path}")
    raw_tiers = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw_tiers, list) or not raw_tiers:
        raise ValueError(f"Tiers file must contain a non-empty JSON list: {path}")

    seen_codes: set[str] = set()
    tiers: list[dict[str, Any]] = []
    for entry in raw_tiers:
        code = str(entry["code"]).strip()
        if not code or code in seen_codes:
            raise ValueError(f"Duplicate or empty tier code: {code!r}")
        seen_codes.add(code)
        pts = float(entry["points"])
        if not math.isfinite(pts):
            raise ValueError("Tier points must be finite.")
        tiers.append(
            {
                "code": code,
                "name": str(entry.get("name", code)).strip(),
                "description": str(entry.get("description", "")).strip(),
                "points": int(pts) if pts % 1 == 0 else pts,
                "color": str(entry.get("color", "#6366f1")).strip(),
            }
        )
    return tiers


def load_clips(csv_path: Path) -> list[dict[str, str]]:
    """Load clips from CSV (or plain URL list TXT)."""
    if not csv_path.is_file():
        raise FileNotFoundError(f"Clips file not found: {csv_path}")

    clips: list[dict[str, str]] = []
    if csv_path.suffix.lower() == ".txt":
        for idx, line in enumerate(csv_path.read_text(encoding="utf-8-sig").splitlines(), start=1):
            url = line.strip()
            if not url:
                continue
            slug = extract_clip_slug(url, "")
            clips.append(
                {
                    "id": slug or f"clip_{idx}",
                    "clip_slug": slug,
                    "title": f"Clip #{idx}",
                    "url": url,
                    "creator_name": "",
                    "view_count": "",
                    "duration": "",
                }
            )
        return clips

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader, start=1):
            url = (row.get("url") or "").strip()
            raw_id = (row.get("id") or "").strip()
            slug = extract_clip_slug(url, raw_id)
            clip_id = raw_id or slug or f"clip_{idx}"
            title = (row.get("title") or url or f"Clip #{idx}").strip()
            clips.append(
                {
                    "id": clip_id,
                    "clip_slug": slug,
                    "title": title,
                    "url": url,
                    "creator_name": (row.get("creator_name") or "").strip(),
                    "view_count": (row.get("view_count") or "").strip(),
                    "duration": (row.get("duration") or "").strip(),
                }
            )
    if not clips:
        raise ValueError(f"Clips file is empty: {csv_path}")
    return clips


class PollStore:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.cfg.data_dir / "poll.db"
        self.lock = threading.Lock()
        self.clips = load_clips(cfg.clips_csv)
        self.clips_by_id = {c["id"]: c for c in self.clips}
        self.base_tiers = load_tiers(cfg.tiers_file)
        self.tiers_by_code = {t["code"]: t for t in self.base_tiers}
        if not self.clips or len(self.clips_by_id) != len(self.clips):
            raise ValueError("Provide a non-empty pool with unique clip IDs.")
        for clip in self.clips:
            url = urlparse(clip["url"])
            if url.scheme not in ("http", "https") or not url.hostname:
                raise ValueError(f"Invalid clip URL for {clip['id']}")
        if cfg.items_per_round < 1 or cfg.session_ttl_seconds < 1:
            raise ValueError("Round size and session TTL must be positive.")
        self._init_db()

    def get_mode_and_tiers(self) -> tuple[str, list[dict[str, Any]]]:
        """Return active poll mode and tiers enriched with max_clips capacity."""
        mode = self.cfg.poll_mode
        enriched: list[dict[str, Any]] = []
        for tier in self.base_tiers:
            max_clips = 2 if (mode == "double_af" and tier["code"] in DOUBLE_TIERS) else 1
            enriched.append({**tier, "max_clips": max_clips})
        if sum(t["max_clips"] for t in enriched) < min(self.cfg.items_per_round, len(self.clips)):
            raise ValueError("Round exceeds tier capacity.")
        return mode, enriched

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            with conn:
                yield conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    voter_id TEXT NOT NULL,
                    clip_ids_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    completed_at REAL,
                    status TEXT NOT NULL DEFAULT 'pending'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS votes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token TEXT NOT NULL,
                    voter_id TEXT NOT NULL,
                    clip_id TEXT NOT NULL,
                    tier_code TEXT NOT NULL,
                    points REAL NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions (status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_votes_clip ON votes (clip_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_votes_voter ON votes (voter_id)")

            conn.execute("CREATE INDEX IF NOT EXISTS idx_pending ON sessions(status, created_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_owner ON sessions(voter_id, status)")
            conn.execute("CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER)")
            conn.execute("INSERT OR IGNORE INTO counters VALUES ('expired', 0)")

            # Rebuild derived counts on startup, including databases from older versions.
            # A pending clip counts once; submitting replaces it with one vote, so only
            # allocation and expiry change its effective exposure.
            conn.execute(
                "CREATE TABLE IF NOT EXISTS exposure (clip_id TEXT PRIMARY KEY, n INTEGER NOT NULL)"
            )
            conn.execute("DELETE FROM exposure")
            conn.execute("INSERT INTO exposure SELECT clip_id, COUNT(*) FROM votes GROUP BY clip_id")
            pending = Counter()
            for row in conn.execute("SELECT clip_ids_json FROM sessions WHERE status='pending'"):
                pending.update(json.loads(row[0]))
            self._add_exposure(conn, pending)

    @staticmethod
    def _add_exposure(conn: sqlite3.Connection, counts: Counter[str]) -> None:
        conn.executemany(
            "INSERT INTO exposure(clip_id, n) VALUES (?, ?) "
            "ON CONFLICT(clip_id) DO UPDATE SET n=n+excluded.n",
            counts.items(),
        )

    def _expire_sessions(self, conn: sqlite3.Connection) -> None:
        cutoff = time.time() - self.cfg.session_ttl_seconds
        expired = Counter()
        for row in conn.execute(
            "SELECT clip_ids_json FROM sessions WHERE status='pending' AND created_at <= ?",
            (cutoff,),
        ):
            expired.update(json.loads(row[0]))
        if expired:
            removed = conn.execute(
                "DELETE FROM sessions WHERE status='pending' AND created_at <= ?", (cutoff,)
            ).rowcount
            conn.executemany(
                "UPDATE exposure SET n=n-? WHERE clip_id=?",
                ((n, cid) for cid, n in expired.items()),
            )
            conn.execute("UPDATE counters SET value=value+? WHERE name='expired'", (removed,))

    def _exposure(self, conn: sqlite3.Connection) -> Counter[str]:
        return Counter(dict(conn.execute("SELECT clip_id, n FROM exposure")))

    def allocate_session(self, voter_id: str) -> dict[str, Any]:
        """Resume a pending round or select the least exposed unrated clips."""
        k = self.cfg.items_per_round
        mode, tiers = self.get_mode_and_tiers()
        with self.lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_sessions(conn)
            voter_rows = conn.execute(
                "SELECT clip_id, COUNT(*) AS cnt FROM votes WHERE voter_id = ? GROUP BY clip_id",
                (voter_id,),
            ).fetchall()
            voter_counts: Counter[str] = Counter({r["clip_id"]: int(r["cnt"]) for r in voter_rows})

            eligible = [c for c in self.clips if self.cfg.allow_repeats or c["id"] not in voter_counts]
            eligible_ids = {c["id"] for c in eligible}
            if not eligible:
                return {"finished": True}

            pending = conn.execute(
                "SELECT token, clip_ids_json, created_at FROM sessions WHERE voter_id=? AND status='pending' "
                "ORDER BY created_at DESC LIMIT 1", (voter_id,)
            ).fetchone()
            if pending:
                ids = json.loads(pending["clip_ids_json"])
                if len(ids) == min(k, len(eligible)) and all(
                    cid in eligible_ids for cid in ids
                ):
                    return {
                        "expires_at": pending["created_at"] + self.cfg.session_ttl_seconds,
                        "token": pending["token"], "mode": mode, "tiers": tiers,
                        "clips": [self.clips_by_id[cid] for cid in ids],
                    }

            weights = self._exposure(conn)
            min_weight = min(weights[c["id"]] for c in eligible)
            max_allowed = min_weight + max(0, self.cfg.max_weight_tolerance)

            # Priority:
            # 1) Within global balance tolerance (weight <= min_weight + tolerance)
            # 2) Fewest prior ratings by this voter (unseen clips first)
            # 3) Lowest global exposure weight (Adaptive Least-Filled)
            buckets: dict[tuple[int, int, int], list[dict[str, str]]] = defaultdict(list)
            for clip in eligible:
                cid = clip["id"]
                w = weights[cid]
                vc = voter_counts[cid]
                over_tol = 0 if w <= max_allowed else 1
                buckets[(over_tol, vc, w)].append(clip)

            selected: list[dict[str, str]] = []
            for key in sorted(buckets.keys()):
                group = buckets[key]
                random.shuffle(group)
                need = k - len(selected)
                selected.extend(group[:need])
                if len(selected) >= k:
                    break

            random.shuffle(selected)

            token = "".join(secrets.choice(TOKEN_CHARS) for _ in range(18))
            now = time.time()
            conn.execute(
                "INSERT INTO sessions (token, voter_id, clip_ids_json, created_at, status) "
                "VALUES (?, ?, ?, ?, 'pending')",
                (token, voter_id, json.dumps([c["id"] for c in selected]), now),
            )
            self._add_exposure(conn, Counter(c["id"] for c in selected))

            return {
                "expires_at": now + self.cfg.session_ttl_seconds,
                "token": token,
                "mode": mode,
                "clips": selected,
                "tiers": tiers,
            }

    def submit_vote(self, voter_id: str, token: str, assignments: dict[str, str]) -> dict[str, Any]:
        """Validate tier capacity rules and store votes atomically."""
        if not isinstance(token, str) or not token or not isinstance(assignments, dict):
            raise ValueError("Nieprawidłowe dane głosu.")

        _, tiers = self.get_mode_and_tiers()
        max_by_tier = {t["code"]: t["max_clips"] for t in tiers}

        with self.lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM sessions WHERE token=? AND voter_id=?", (token, voter_id),
            ).fetchone()
            if not row:
                raise ValueError("Brak aktywnej rundy. Włącz cookies i odśwież stronę.")
            if row["created_at"] <= time.time() - self.cfg.session_ttl_seconds:
                raise ValueError("Runda wygasła. Odśwież stronę, aby rozpocząć nową.")
            if row["status"] != "pending":
                raise ValueError("Głos w tej rundzie został już zapisany.")

            expected_ids = json.loads(row["clip_ids_json"])
            if set(assignments.keys()) != set(expected_ids):
                raise ValueError("Przypisz wszystkie klipy przed zapisaniem głosu.")

            seen = conn.execute(
                "SELECT clip_id FROM votes WHERE voter_id=? AND created_at>=?",
                (voter_id, row["created_at"] if self.cfg.allow_repeats else 0),
            )
            if any(r[0] in assignments for r in seen):
                raise ValueError("Klip został już oceniony. Odśwież stronę.")
            if not all(cid in self.clips_by_id and isinstance(assignments[cid], str)
                       for cid in expected_ids):
                raise ValueError("Nieprawidłowy klip lub tier.")

            tier_counts: Counter[str] = Counter()
            for clip_id in expected_ids:
                tier_code = str(assignments[clip_id]).strip()
                if tier_code not in max_by_tier:
                    raise ValueError("Nieznany tier.")
                tier_counts[tier_code] += 1

            for tier_code, count in tier_counts.items():
                limit = max_by_tier[tier_code]
                if count > limit:
                    raise ValueError(f"Przekroczono limit klipów w tierze {tier_code} (maks. {limit}).")

            now = time.time()
            vote_rows = []
            for clip_id in expected_ids:
                tier_code = str(assignments[clip_id]).strip()
                pts = float(self.tiers_by_code[tier_code]["points"])
                vote_rows.append((token, row["voter_id"], clip_id, tier_code, pts, now))

            conn.executemany(
                "INSERT INTO votes (token, voter_id, clip_id, tier_code, points, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                vote_rows,
            )
            conn.execute(
                "UPDATE sessions SET status = 'completed', completed_at = ? WHERE token = ?",
                (now, token),
            )
            return {"status": "ok", "saved": len(vote_rows)}

    def get_dashboard_data(self) -> dict[str, Any]:
        """Compute leaderboard and Adaptive Least-Filled exposure balance stats."""
        mode, tiers = self.get_mode_and_tiers()
        with self.lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_sessions(conn)
            active_counts = Counter()
            active = 0
            for row in conn.execute("SELECT clip_ids_json FROM sessions WHERE status='pending'"):
                active_counts.update(json.loads(row[0]))
                active += 1
            completed = conn.execute("SELECT COUNT(*) FROM sessions WHERE status='completed'").fetchone()[0]
            expired = conn.execute("SELECT value FROM counters WHERE name='expired'").fetchone()[0]
            sessions = dict(active=active, completed=completed, expired=expired,
                            total=active + completed + expired)
            vote_rows = conn.execute("SELECT clip_id, tier_code, points FROM votes").fetchall()

        points_sum: dict[str, float] = defaultdict(float)
        votes_cnt: Counter[str] = Counter()
        tier_breakdown: dict[str, Counter[str]] = defaultdict(Counter)

        for vr in vote_rows:
            cid = vr["clip_id"]
            points_sum[cid] += float(vr["points"])
            votes_cnt[cid] += 1
            tier_breakdown[cid][vr["tier_code"]] += 1

        ranking: list[dict[str, Any]] = []
        comp_vals: list[int] = []
        eff_vals: list[int] = []

        for clip in self.clips:
            cid = clip["id"]
            c = votes_cnt[cid]
            a = active_counts[cid]
            eff = c + a
            comp_vals.append(c)
            eff_vals.append(eff)

            v_cnt = votes_cnt[cid]
            total_pts = points_sum[cid]
            avg_pts = round(total_pts / v_cnt, 3) if v_cnt > 0 else None

            ranking.append(
                {
                    "id": cid,
                    "title": clip["title"],
                    "url": clip["url"],
                    "creator_name": clip["creator_name"],
                    "votes": v_cnt,
                    "avg_points": avg_pts,
                    "total_points": int(total_pts) if total_pts % 1 == 0 else round(total_pts, 2),
                    "completed": c,
                    "active": a,
                    "effective": eff,
                    "tiers": dict(tier_breakdown[cid]),
                }
            )

        ranking.sort(
            key=lambda r: (
                r["avg_points"] is None,
                -(r["avg_points"] if r["avg_points"] is not None else -9999),
                -r["votes"],
                r["title"],
            )
        )

        return {
            "title": self.cfg.poll_title,
            "mode": mode,
            "pool_size": len(self.clips),
            "items_per_round": self.cfg.items_per_round,
            "tiers": tiers,
            "session_ttl_minutes": self.cfg.session_ttl_seconds // 60,
            "sessions": sessions,
            "completed_min": min(comp_vals) if comp_vals else 0,
            "completed_max": max(comp_vals) if comp_vals else 0,
            "completed_avg": round(sum(comp_vals) / len(comp_vals), 2) if comp_vals else 0.0,
            "effective_min": min(eff_vals) if eff_vals else 0,
            "effective_max": max(eff_vals) if eff_vals else 0,
            "effective_avg": round(sum(eff_vals) / len(eff_vals), 2) if eff_vals else 0.0,
            "completed_hist": dict(sorted(Counter(comp_vals).items())),
            "effective_hist": dict(sorted(Counter(eff_vals).items())),
            "ranking": ranking,
        }

    def export_ranking_csv(self) -> str:
        """Export aggregated clip leaderboard as UTF-8 BOM CSV."""
        data = self.get_dashboard_data()
        buf = io.StringIO()
        writer = csv.writer(buf)
        tier_codes = [t["code"] for t in self.base_tiers]
        writer.writerow(
            ["rank", "clip_id", "title", "url", "creator_name", "votes", "avg_points", "total_points"]
            + [f"{t['name']} ({t['points']})" for t in self.base_tiers]
        )
        for idx, row in enumerate(data["ranking"], start=1):
            writer.writerow(
                [
                    idx,
                    spreadsheet_text(row["id"]),
                    spreadsheet_text(row["title"]),
                    row["url"],
                    spreadsheet_text(row["creator_name"]),
                    row["votes"],
                    "" if row["avg_points"] is None else row["avg_points"],
                    row["total_points"],
                ]
                + [row["tiers"].get(code, 0) for code in tier_codes]
            )
        return "\ufeff" + buf.getvalue()

    def export_votes_csv(self) -> str:
        """Export all individual votes as UTF-8 BOM CSV."""
        with self.lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT token, voter_id, clip_id, tier_code, points, created_at FROM votes ORDER BY id ASC"
            ).fetchall()

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            ["token", "voter_id", "timestamp_utc", "clip_id", "title", "url", "tier_code", "tier_name", "points"]
        )
        for r in rows:
            clip = self.clips_by_id.get(r["clip_id"], {"title": r["clip_id"], "url": ""})
            tier = self.tiers_by_code.get(r["tier_code"], {"name": r["tier_code"]})
            ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(r["created_at"])))
            writer.writerow(
                [
                    r["token"],
                    r["voter_id"],
                    ts,
                    spreadsheet_text(r["clip_id"]),
                    spreadsheet_text(clip["title"]),
                    clip["url"],
                    r["tier_code"],
                    tier["name"],
                    r["points"],
                ]
            )
        return "\ufeff" + buf.getvalue()


def spreadsheet_text(value: str) -> str:
    """Keep untrusted clip metadata from being interpreted as a spreadsheet formula."""
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def render_stats_html(data: dict[str, Any]) -> bytes:
    """Render live leaderboard and exposure balance dashboard."""
    sess = data["sessions"]
    comp_spread = data["completed_max"] - data["completed_min"]
    eff_spread = data["effective_max"] - data["effective_min"]
    mode_label = (
        "Double A-F (max 2 in A..F, max 1 in others)"
        if data["mode"] == "double_af"
        else "Single (max 1 per tier)"
    )

    def render_hist(hist: dict[int, int]) -> str:
        if not hist:
            return "<p class='muted'>No data yet.</p>"
        max_cnt = max(hist.values()) or 1
        bars = []
        for exp, cnt in hist.items():
            pct = int(cnt / max_cnt * 100)
            bars.append(
                f"<div class='bar-row'><span>{exp}x</span>"
                f"<div class='bar-wrap'><div class='bar' style='width:{pct}%'></div></div>"
                f"<span>{cnt} clips</span></div>"
            )
        return "".join(bars)

    rows_html = []
    for idx, r in enumerate(data["ranking"], start=1):
        avg_str = f"{r['avg_points']:.2f}" if r["avg_points"] is not None else "-"
        link = (
            f"<a href='{html.escape(r['url'])}' target='_blank' rel='noopener'>{html.escape(r['title'])}</a>"
            if r["url"]
            else html.escape(r["title"])
        )
        rows_html.append(
            f"<tr><td>{idx}</td><td>{link}</td><td><strong>{avg_str}</strong></td>"
            f"<td>{r['total_points']}</td><td>{r['votes']}</td><td>{r['active']}</td></tr>"
        )

    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Stats - {html.escape(data['title'])}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #0b1020; color: #e2e8f0; margin: 0; padding: 24px; }}
    .wrap {{ max-width: 1180px; margin: 0 auto; }}
    h1 {{ margin: 0 0 6px; }}
    .sub {{ color: #94a3b8; font-size: .9rem; margin-bottom: 16px; }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 10px; margin: 16px 0; }}
    a.btn {{ background: #1b2440; color: #f8fafc; border: 1px solid #2a3558; border-radius: 8px;
             padding: 10px 14px; text-decoration: none; font-size: .9rem; font-weight: 600; }}
    a.btn.primary {{ background: #9146ff; border-color: #9146ff; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; margin: 16px 0; }}
    .card {{ background: #131a2e; border: 1px solid #2a3558; border-radius: 12px; padding: 16px; }}
    .kpi {{ font-size: 1.6rem; font-weight: 700; margin-top: 6px; }}
    .muted {{ color: #94a3b8; font-size: .85rem; }}
    .bar-row {{ display: grid; grid-template-columns: 46px 1fr 82px; gap: 10px; align-items: center; margin: 6px 0; font-size: .88rem; }}
    .bar-wrap {{ background: #0b1020; border-radius: 6px; height: 14px; overflow: hidden; }}
    .bar {{ background: #38bdf8; height: 100%; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 10px; font-size: .9rem; }}
    th, td {{ border-bottom: 1px solid #2a3558; padding: 8px 10px; text-align: left; }}
    a {{ color: #a78bfa; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Results &amp; Balance Dashboard</h1>
    <div class="sub">Active mode: <strong>{html.escape(mode_label)}</strong></div>
    <div class="actions">
      <a class="btn primary" href="/">Back to Poll</a>
      <a class="btn" href="/export/ranking.csv">Download Ranking CSV</a>
      <a class="btn" href="/export/votes.csv">Download Raw Votes CSV</a>
    </div>

    <div class="grid">
      <div class="card"><div class="muted">Clip Pool</div><div class="kpi">{data['pool_size']}</div><div class="muted">{data['items_per_round']} clips per round ({len(data['tiers'])} tiers)</div></div>
      <div class="card"><div class="muted">Rounds (done / active / expired)</div><div class="kpi">{sess['completed']} / {sess['active']} / {sess['expired']}</div><div class="muted">total started: {sess['total']} (TTL {data['session_ttl_minutes']} min)</div></div>
      <div class="card"><div class="muted">Completed Votes / Clip (Min-Max)</div><div class="kpi">{data['completed_min']} - {data['completed_max']}</div><div class="muted">avg: {data['completed_avg']}, spread: {comp_spread}</div></div>
      <div class="card"><div class="muted">Effective Weight (done + active)</div><div class="kpi">{data['effective_min']} - {data['effective_max']}</div><div class="muted">avg: {data['effective_avg']}, spread: {eff_spread}</div></div>
    </div>

    <div class="grid">
      <div class="card"><h3>Completed Exposure Histogram</h3>{render_hist(data['completed_hist'])}</div>
      <div class="card"><h3>Effective Weight Histogram</h3>{render_hist(data['effective_hist'])}</div>
    </div>

    <div class="card">
      <h3>Clip Ranking (sorted by average points)</h3>
      <table>
        <thead><tr><th>#</th><th>Clip</th><th>Avg Pts</th><th>Total Pts</th><th>Votes</th><th>Active</th></tr></thead>
        <tbody>{''.join(rows_html)}</tbody>
      </table>
    </div>
  </div>
</body>
</html>"""
    return page.encode("utf-8")


def render_poll(cfg: Config) -> bytes:
    """Render metadata for crawlers without trusting Host or proxy headers."""
    title = html.escape(cfg.poll_title)
    description = html.escape(cfg.poll_description)
    tags = f"""<title>{title}</title>
  <meta name="description" content="{description}">
  <meta name="theme-color" content="{cfg.theme_color}">
  <meta property="og:type" content="website">
  <meta property="og:locale" content="pl_PL">
  <meta property="og:title" content="{title}">
  <meta property="og:description" content="{description}">
  <meta name="twitter:title" content="{title}">
  <meta name="twitter:description" content="{description}">"""
    if cfg.public_url:
        origin = html.escape(cfg.public_url)
        tags += f"""
  <link rel="canonical" href="{origin}/">
  <meta property="og:url" content="{origin}/">
  <meta property="og:image" content="{origin}/preview.png">
  <meta property="og:image:type" content="image/png">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:image:alt" content="{title}">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:image" content="{origin}/preview.png">
  <meta name="twitter:image:alt" content="{title}">"""
    page = cfg.poll_html.read_text(encoding="utf-8")
    return page.replace("<!-- poll-metadata -->", tags, 1).encode("utf-8")


def make_handler(store: PollStore) -> type[BaseHTTPRequestHandler]:
    root = Path(__file__).parent
    assets = {
        "/drafts.js": (root / "drafts.js", "text/javascript; charset=utf-8"),
        "/preview.png": (root / "static/preview.png", "image/png"),
        "/favicon.jpg": (root / "static/favicon.jpg", "image/jpeg"),
    }

    # Count direct peers only. Forwarded headers are not trusted.
    starts = Counter()
    window = int(time.monotonic() // 60)
    rate_lock = threading.Lock()

    def allow_start(peer: str) -> bool:
        nonlocal window
        if not store.cfg.starts_per_minute:
            return True
        with rate_lock:
            minute = int(time.monotonic() // 60)
            if minute != window:
                starts.clear()
                window = minute
            starts[peer] += 1
            return starts[peer] <= store.cfg.starts_per_minute

    class Handler(BaseHTTPRequestHandler):
        def _get_or_create_voter_id(self) -> tuple[str, bool]:
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie", ""))
            except Exception:
                pass
            if "voter_id" in cookie and re.fullmatch(r"[A-Za-z0-9]{12,40}", cookie["voter_id"].value):
                return cookie["voter_id"].value, False
            return "".join(secrets.choice(TOKEN_CHARS) for _ in range(20)), True

        def _send(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for key, val in extra_headers.items():
                    self.send_header(key, val)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_json(
            self, status: int, data: Any, extra_headers: dict[str, str] | None = None
        ) -> None:
            payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send(status, payload, "application/json; charset=utf-8", extra_headers)

        def _check_admin_auth(self) -> bool:
            """Enforce HTTP Basic Auth on admin routes when ADMIN_PASSWORD is set."""
            expected_pass = store.cfg.admin_password
            if not expected_pass.strip():
                self.send_error(HTTPStatus.FORBIDDEN)
                return False
            expected_user = store.cfg.admin_user
            auth_hdr = self.headers.get("Authorization", "")
            if auth_hdr.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8")
                    user, password = decoded.split(":", 1)
                    if hmac.compare_digest(user.encode(), expected_user.encode()) and hmac.compare_digest(
                        password.encode(), expected_pass.encode()
                    ):
                        return True
                except Exception:
                    pass
            self._send(
                HTTPStatus.UNAUTHORIZED,
                b"Unauthorized",
                "text/plain; charset=utf-8",
                {"WWW-Authenticate": 'Basic realm="Clip Poll Admin", charset="UTF-8"'},
            )
            return False

        def do_HEAD(self) -> None:
            if urlparse(self.path).path in assets or urlparse(self.path).path == "/":
                self.do_GET()
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

        def do_GET(self) -> None:
            path = urlparse(self.path).path

            if path == "/health":
                try:
                    mode, tiers = store.get_mode_and_tiers()
                    for asset in (store.cfg.poll_html, *(file for file, _ in assets.values())):
                        with asset.open("rb") as stream:
                            if not stream.read(1):
                                raise ValueError("Empty asset")
                    with store._connect() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute("SELECT 1 FROM votes LIMIT 1")
                        conn.execute("SELECT 1 FROM exposure LIMIT 1")
                        conn.execute("SELECT 1 FROM sessions LIMIT 1")
                        conn.execute("UPDATE counters SET value=value WHERE 0")
                except (sqlite3.Error, OSError, ValueError):
                    self._send_json(503, {"status": "unavailable"})
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {"status": "ok", "mode": mode, "pool_size": len(store.clips), "tiers": len(tiers)},
                )
                return

            if path in assets:
                file, mime = assets[path]
                self._send(HTTPStatus.OK, file.read_bytes(), mime)
                return

            if path == "/":
                body = render_poll(store.cfg)
                self._send(HTTPStatus.OK, body, "text/html; charset=utf-8")
                return

            if path == "/api/config":
                mode, tiers = store.get_mode_and_tiers()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "title": store.cfg.poll_title,
                        "mode": mode,
                        "pool_size": len(store.clips),
                        "items_per_round": store.cfg.items_per_round,
                        "tiers": tiers,
                    },
                )
                return

            if path == "/stats":
                if not self._check_admin_auth():
                    return
                data = store.get_dashboard_data()
                self._send(HTTPStatus.OK, render_stats_html(data), "text/html; charset=utf-8")
                return

            if path == "/export/ranking.csv":
                if not self._check_admin_auth():
                    return
                content = store.export_ranking_csv().encode("utf-8")
                self._send(
                    HTTPStatus.OK,
                    content,
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="clip_ranking.csv"'},
                )
                return

            if path == "/export/votes.csv":
                if not self._check_admin_auth():
                    return
                content = store.export_votes_csv().encode("utf-8")
                self._send(
                    HTTPStatus.OK,
                    content,
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="raw_votes.csv"'},
                )
                return

            self._send(HTTPStatus.NOT_FOUND, b"Not Found", "text/plain; charset=utf-8")

        timeout = 15

        def do_POST(self) -> None:
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                self._send_json(403, {"error": "Żądanie z innej strony zostało odrzucone."})
                return
            path = urlparse(self.path).path

            if path == "/api/start":
                if not allow_start(self.client_address[0]):
                    self._send_json(429, {"error": "Zbyt wiele prób. Spróbuj za minutę."},
                                    {"Retry-After": "60"})
                    return
                voter_id, is_new = self._get_or_create_voter_id()
                try:
                    session = store.allocate_session(voter_id)
                    session["server_time"] = time.time()
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                headers = {}
                if is_new:
                    headers["Set-Cookie"] = (
                        f"voter_id={voter_id}; Path=/; Max-Age=31536000; SameSite=Lax; HttpOnly"
                    )
                self._send_json(HTTPStatus.OK, session, headers)
                return

            if path == "/api/submit":
                try:
                    size = self.headers.get("Content-Length", "")
                    if not re.fullmatch(r"[0-9]{1,6}", size):
                        raise ValueError("Nieprawidłowy rozmiar żądania.")
                    length = int(size)
                    if not 0 < length <= 200_000:
                        raise ValueError("Nieprawidłowy rozmiar żądania.")
                    raw = self.rfile.read(length).decode("utf-8")
                    body = json.loads(raw)
                    if not isinstance(body, dict):
                        raise ValueError("Nieprawidłowy format danych.")
                    voter_id, _ = self._get_or_create_voter_id()
                    result = store.submit_vote(
                        voter_id=voter_id,
                        token=body.get("token") or "",
                        assignments=body.get("assignments") or {},
                    )
                except (RecursionError, json.JSONDecodeError, UnicodeError):
                    self._send_json(400, {"error": "Nieprawidłowy format JSON."})
                    return
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, result)
                return

            self._send(HTTPStatus.NOT_FOUND, b"Not Found", "text/plain; charset=utf-8")

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[poll] {self.address_string()} - {fmt % args}", flush=True)

    return Handler


def main() -> None:
    cfg = Config()
    store = PollStore(cfg)
    mode, tiers = store.get_mode_and_tiers()
    server = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(store))
    print(
        f"Clip poll running on http://{cfg.host}:{cfg.port} "
        f"(mode={mode}, clips={len(store.clips)}, tiers={len(tiers)}, per_round={cfg.items_per_round})",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
