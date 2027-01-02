#!/usr/bin/env python3
"""
scripts/db.py — the only place that talks SQL for the job-search pipeline.

All state access (dedup, enrichment, rejection, scheduling) goes through the
CLI defined here. See docs/design.md sections 2-3 for the schema and spec.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = REPO_ROOT / "jobsearch.db"
DEFAULT_SOURCES_PATH = REPO_ROOT / "config" / "sources.yaml"

PERMANENT = "9999-12-31"

# ---------------------------------------------------------------------------
# Domain normalization — the canonical key. One function, used everywhere.
# ---------------------------------------------------------------------------

# Registrable-domain suffixes that are themselves two labels long (public
# suffix list is much bigger than this; this covers the common cases the
# pipeline is likely to hit). Anything not in this set is assumed to have a
# single-label public suffix (.com, .ai, .io, .co, ...).
TWO_LABEL_SUFFIXES = {
    "co.uk", "co.in", "co.jp", "co.nz", "co.za", "co.id", "co.kr",
    "com.au", "com.br", "com.sg", "com.mx", "com.cn", "com.hk",
    "org.uk", "net.in", "ac.in", "gov.in",
}


def normalize_domain(raw: str) -> str:
    """
    lowercase -> strip scheme -> strip userinfo/port -> strip path/query/fragment
    -> strip trailing dot -> strip leading www. -> collapse to registrable domain.

    'https://WWW.Sarvam.ai/careers' -> 'sarvam.ai'
    'careers.sarvam.ai'             -> 'sarvam.ai'
    'example.co.uk/jobs'            -> 'example.co.uk'
    """
    if raw is None:
        return ""
    s = raw.strip().lower()
    if not s:
        return ""

    if "//" in s:
        s = s.split("//", 1)[1]

    s = s.split("/", 1)[0]
    s = s.split("?", 1)[0]
    s = s.split("#", 1)[0]

    if "@" in s:
        s = s.rsplit("@", 1)[1]

    s = s.split(":", 1)[0]  # strip port

    s = s.rstrip(".")

    if s.startswith("www."):
        s = s[4:]

    labels = [l for l in s.split(".") if l]
    if len(labels) <= 2:
        return ".".join(labels)

    last_two = ".".join(labels[-2:])
    if last_two in TWO_LABEL_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return last_two


# ---------------------------------------------------------------------------
# Connection / schema
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    domain          TEXT PRIMARY KEY,
    name            TEXT,
    status          TEXT DEFAULT 'candidate',
    reject_reason   TEXT,
    recheck_after   TEXT,
    discovered_via  TEXT,
    city            TEXT,
    skill_match     REAL,
    triage_note     TEXT,
    first_seen      TEXT DEFAULT CURRENT_TIMESTAMP,
    last_verified   TEXT,

    score           REAL,
    tier            TEXT,
    score_rationale TEXT,

    sector          TEXT,
    sub_sector      TEXT,
    founding_year   TEXT,
    funding_stage   TEXT,
    total_funding   TEXT,
    last_round      TEXT,
    investors       TEXT,
    founders        TEXT,
    founder_edu     TEXT,
    founder_bg      TEXT,
    headcount       TEXT,
    hq_location     TEXT,
    remote_policy   TEXT,
    remote_evidence TEXT,
    product_desc    TEXT,
    is_hiring       TEXT,
    open_roles      TEXT,
    min_experience  TEXT,
    careers_url     TEXT,
    job_links       TEXT,
    founder_li      TEXT,
    eng_lead_li     TEXT,
    recent_news     TEXT,
    risk_flags      TEXT,
    outreach_flag   INTEGER DEFAULT 0,
    outreach_contact TEXT,
    outreach_angle  TEXT,
    source_urls     TEXT,

    applied_at      TEXT,
    contact         TEXT,
    followup_due    TEXT,
    outcome         TEXT,
    notes           TEXT,

    notion_page_id  TEXT,
    outreach_status TEXT,
    outreach_draft  TEXT,
    drafted_at      TEXT
);

CREATE TABLE IF NOT EXISTS search_log (
    source      TEXT PRIMARY KEY,
    label       TEXT,
    last_run_at TEXT,
    runs        INTEGER DEFAULT 0,
    found_new   INTEGER DEFAULT 0,
    pool        TEXT DEFAULT 'other',
    active      INTEGER DEFAULT 1,
    cursor      TEXT
);

CREATE INDEX IF NOT EXISTS idx_status ON companies(status);
CREATE INDEX IF NOT EXISTS idx_tier ON companies(tier);
CREATE INDEX IF NOT EXISTS idx_recheck ON companies(recheck_after);
"""

# Columns on `companies` that record()/mark() are allowed to write via the
# generic field-update path (excludes domain/status/first_seen which are
# managed explicitly).
RECORD_FIELDS = {
    "name", "score", "tier", "score_rationale",
    "sector", "sub_sector", "founding_year", "funding_stage", "total_funding",
    "last_round", "investors", "founders", "founder_edu", "founder_bg",
    "headcount", "hq_location", "remote_policy", "remote_evidence",
    "product_desc", "is_hiring", "open_roles", "min_experience",
    "careers_url", "job_links", "founder_li", "eng_lead_li", "recent_news",
    "risk_flags", "outreach_flag", "outreach_contact", "outreach_angle", "source_urls",
    "city",
}

# Columns added after the initial schema shipped. `CREATE TABLE IF NOT EXISTS` will not
# add them to an existing jobsearch.db, so init runs these as an idempotent migration.
MIGRATIONS = [
    ("companies", "outreach_contact", "TEXT"),
    ("companies", "risk_flags", "TEXT"),
    ("companies", "city", "TEXT"),
    ("companies", "skill_match", "REAL"),
    ("companies", "triage_note", "TEXT"),
    ("companies", "notion_page_id", "TEXT"),
    ("companies", "outreach_status", "TEXT"),
    ("companies", "outreach_draft", "TEXT"),
    ("companies", "drafted_at", "TEXT"),
    ("search_log", "pool", "TEXT DEFAULT 'other'"),
    ("search_log", "active", "INTEGER DEFAULT 1"),
    ("search_log", "cursor", "TEXT"),
]

# Discovery pools (config/sources.yaml `pool:`). `list` sources walk exhaustive
# Bangalore startup directories; `other` is the occasional non-Bangalore rotation.
POOLS = ("list", "other")

# Company lifecycle:
#   candidate --triage choose--> shortlisted --record--> enriched
#             --triage skip----> skipped  (not a skill fit; recheck_after TTL)
#             --reject---------> rejected (hard/soft filters, unchanged)
TRIAGE_SKIP_DEFAULT_TTL = "180d"

CITY_ALIASES = {"bengaluru": "bangalore", "blr": "bangalore", "bangalore": "bangalore"}


def normalize_city(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    s = raw.strip().lower()
    if not s:
        return None
    return CITY_ALIASES.get(s, s)

EXPORT_COLUMNS = [
    "domain", "name", "tier", "score", "score_rationale",
    "sector", "sub_sector", "funding_stage", "total_funding", "last_round",
    "headcount", "hq_location", "remote_policy", "remote_evidence",
    "product_desc", "is_hiring", "open_roles", "min_experience",
    "careers_url", "job_links", "founder_li", "eng_lead_li", "recent_news",
    "risk_flags", "outreach_flag", "outreach_contact", "outreach_angle", "source_urls",
    "discovered_via", "last_verified",
]


def get_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


def today() -> str:
    return date.today().isoformat()


def parse_ttl(spec: Optional[str], default_permanent: bool = True) -> str:
    """'45d' -> today+45 days (ISO). 'permanent' or None -> PERMANENT."""
    if spec is None:
        return PERMANENT if default_permanent else None
    s = spec.strip().lower()
    if s == "permanent":
        return PERMANENT
    m = re.match(r"^(\d+)d$", s)
    if not m:
        raise ValueError(f"invalid TTL {spec!r}; expected '<N>d' or 'permanent'")
    days = int(m.group(1))
    return (date.today() + timedelta(days=days)).isoformat()


# ---------------------------------------------------------------------------
# Library functions — one per CLI command, testable without argparse/subprocess.
# ---------------------------------------------------------------------------

def apply_migrations(conn: sqlite3.Connection) -> list[str]:
    """Add columns introduced after the initial schema. Idempotent."""
    applied = []
    for table, column, coltype in MIGRATIONS:
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if existing and column not in existing:  # empty = table not created yet
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")
            applied.append(f"{table}.{column}")
    if applied:
        conn.commit()
    return applied


def init_db(conn: sqlite3.Connection, sources_path: Optional[Path] = None) -> dict:
    conn.executescript(SCHEMA)
    conn.commit()
    migrated = apply_migrations(conn)

    sources_path = sources_path or DEFAULT_SOURCES_PATH
    synced = sync_sources(conn, sources_path)

    return {"schema": "created", "migrations_applied": migrated,
            "sources_seeded": synced["added"], "sources_retired": synced["retired"],
            "sources_file_found": sources_path.exists()}


def sync_sources(conn: sqlite3.Connection, sources_path: Path) -> dict:
    """
    Make search_log match sources.yaml: add new ids, refresh label/pool, and mark
    ids no longer in the file inactive. Inactive sources keep their history but are
    never picked by stale-source — removing a row from the YAML retires it.
    No-op if the file is missing (keeps tests and ad-hoc dbs working).
    """
    if not sources_path.exists():
        return {"added": 0, "retired": []}
    import yaml  # local import: only needed when syncing
    with open(sources_path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    wanted = {}
    for src in data.get("sources", []):
        pool = src.get("pool", "other")
        if pool not in POOLS:
            raise ValueError(f"source {src['id']!r}: pool must be one of {POOLS}, got {pool!r}")
        wanted[src["id"]] = (src.get("label", ""), pool)
    added = 0
    for sid, (label, pool) in wanted.items():
        cur = conn.execute(
            "INSERT OR IGNORE INTO search_log (source, label, pool) VALUES (?, ?, ?)",
            (sid, label, pool),
        )
        added += cur.rowcount
        conn.execute(
            "UPDATE search_log SET label = ?, pool = ?, active = 1 WHERE source = ?",
            (label, pool, sid),
        )
    retired = [
        r["source"] for r in conn.execute("SELECT source FROM search_log WHERE active = 1")
        if r["source"] not in wanted
    ]
    for sid in retired:
        conn.execute("UPDATE search_log SET active = 0 WHERE source = ?", (sid,))
    conn.commit()
    return {"added": added, "retired": retired}


def get_stale_sources(conn: sqlite3.Connection, n: int = 1, touch: bool = True,
                      pool: Optional[str] = None, every_days: Optional[int] = None) -> list[dict]:
    """
    Least-recently-scanned active sources, optionally within one pool.
    every_days: return [] if any source in the pool ran within the last N days —
    used to scan the `other` pool only occasionally.
    """
    where = "active = 1"
    params: list[Any] = []
    if pool:
        where += " AND pool = ?"
        params.append(pool)
    if every_days:
        latest = conn.execute(
            f"SELECT MAX(last_run_at) AS m FROM search_log WHERE {where}", params
        ).fetchone()["m"]
        cutoff = (date.today() - timedelta(days=every_days)).isoformat()
        if latest is not None and latest > cutoff:
            return []
    rows = conn.execute(
        f"""
        SELECT * FROM search_log WHERE {where}
        ORDER BY (last_run_at IS NOT NULL), last_run_at ASC, source ASC
        LIMIT ?
        """,
        params + [n],
    ).fetchall()
    result = [dict(r) for r in rows]
    if touch:
        for r in result:
            conn.execute(
                "UPDATE search_log SET last_run_at = ?, runs = runs + 1 WHERE source = ?",
                (today(), r["source"]),
            )
        conn.commit()
    return result


def filter_new(conn: sqlite3.Connection, domains: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in domains:
        d = normalize_domain(raw)
        if not d or d in seen:
            continue
        seen.add(d)
        ordered.append(d)
    if not ordered:
        return []
    placeholders = ",".join("?" * len(ordered))
    existing = {
        row["domain"]
        for row in conn.execute(
            f"SELECT domain FROM companies WHERE domain IN ({placeholders})", ordered
        )
    }
    return [d for d in ordered if d not in existing]


def set_cursor(conn: sqlite3.Connection, source: str, cursor: str) -> None:
    """Remember where a list scan stopped (page, letter, date) so the next scan resumes."""
    cur = conn.execute("UPDATE search_log SET cursor = ? WHERE source = ?", (cursor, source))
    if cur.rowcount == 0:
        raise ValueError(f"unknown source: {source}")
    conn.commit()


def enqueue(conn: sqlite3.Connection, domain: str, name: Optional[str] = None,
            via: Optional[str] = None, city: Optional[str] = None) -> bool:
    d = normalize_domain(domain)
    if not d:
        raise ValueError(f"cannot normalize domain from {domain!r}")
    cur = conn.execute(
        "INSERT OR IGNORE INTO companies (domain, name, status, discovered_via, city) "
        "VALUES (?, ?, 'candidate', ?, ?)",
        (d, name, via, normalize_city(city)),
    )
    inserted = cur.rowcount > 0
    if inserted and via:
        conn.execute(
            "UPDATE search_log SET found_new = found_new + 1 WHERE source = ?", (via,)
        )
    conn.commit()
    return inserted


def next_batch(conn: sqlite3.Connection, limit: int = 15) -> list[dict]:
    """Legacy pre-triage queue. The pipeline now uses triage_batch + research_batch."""
    rows = conn.execute(
        """
        SELECT * FROM companies
        WHERE status = 'candidate'
           OR (status = 'rejected' AND recheck_after IS NOT NULL AND recheck_after <= ?)
        ORDER BY first_seen ASC
        LIMIT ?
        """,
        (today(), limit),
    ).fetchall()
    return [dict(r) for r in rows]


def triage_batch(conn: sqlite3.Connection, limit: int = 10) -> list[dict]:
    """
    Companies waiting for the quick skill-match check: untriaged candidates (Bangalore
    first, then oldest), plus skipped/rejected rows whose recheck date has passed.
    """
    rows = conn.execute(
        """
        SELECT * FROM companies
        WHERE status = 'candidate'
           OR (status IN ('rejected', 'skipped')
               AND recheck_after IS NOT NULL AND recheck_after <= ?)
        ORDER BY (status = 'candidate') DESC,
                 (COALESCE(city, '') = 'bangalore') DESC,
                 first_seen ASC
        LIMIT ?
        """,
        (today(), limit),
    ).fetchall()
    return [dict(r) for r in rows]


def triage(conn: sqlite3.Connection, domain: str, choose: bool, match: float,
           note: str, recheck_in: Optional[str] = None, name: Optional[str] = None,
           city: Optional[str] = None) -> str:
    """Choose (-> shortlisted, gets full research) or skip (-> skipped, with TTL)."""
    d = _require_exists(conn, domain)
    if not 0 <= match <= 100:
        raise ValueError(f"skill match must be 0-100, got {match}")
    if not note or not note.strip():
        raise ValueError("triage needs a note saying why")
    status = "shortlisted" if choose else "skipped"
    recheck_after = None if choose else parse_ttl(recheck_in or TRIAGE_SKIP_DEFAULT_TTL)
    conn.execute(
        "UPDATE companies SET status = ?, skill_match = ?, triage_note = ?, "
        "reject_reason = ?, recheck_after = ?, "
        "name = COALESCE(?, name), city = COALESCE(?, city) WHERE domain = ?",
        (status, match, note.strip(), None if choose else note.strip(), recheck_after,
         name, normalize_city(city), d),
    )
    conn.commit()
    return status


def research_batch(conn: sqlite3.Connection, limit: Optional[int] = None) -> list[dict]:
    """Shortlisted companies awaiting full research, best skill match first."""
    sql = ("SELECT * FROM companies WHERE status = 'shortlisted' "
           "ORDER BY skill_match DESC, first_seen ASC")
    params: list[Any] = []
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def queue_status(conn: sqlite3.Connection) -> dict:
    """How much work is waiting — the skill uses this to decide whether to scan a list."""
    q = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    return {
        "untriaged_bangalore": q("SELECT COUNT(*) FROM companies WHERE status = 'candidate' "
                                 "AND city = 'bangalore'"),
        "untriaged_other": q("SELECT COUNT(*) FROM companies WHERE status = 'candidate' "
                             "AND COALESCE(city, '') != 'bangalore'"),
        "shortlisted": q("SELECT COUNT(*) FROM companies WHERE status = 'shortlisted'"),
    }


class UnknownDomainError(LookupError):
    pass


def _require_exists(conn: sqlite3.Connection, domain: str) -> str:
    d = normalize_domain(domain)
    row = conn.execute("SELECT domain FROM companies WHERE domain = ?", (d,)).fetchone()
    if row is None:
        raise UnknownDomainError(f"unknown domain: {d}")
    return d


def record(conn: sqlite3.Connection, domain: str, data: dict) -> None:
    d = _require_exists(conn, domain)
    fields = {k: v for k, v in data.items() if k in RECORD_FIELDS}
    fields["status"] = "enriched"
    fields["last_verified"] = today()
    set_clause = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [d]
    conn.execute(f"UPDATE companies SET {set_clause} WHERE domain = ?", values)
    conn.commit()


def reject(conn: sqlite3.Connection, domain: str, reason: str,
           recheck_in: Optional[str] = None) -> None:
    d = _require_exists(conn, domain)
    recheck_after = parse_ttl(recheck_in, default_permanent=True)
    conn.execute(
        "UPDATE companies SET status = 'rejected', reject_reason = ?, "
        "recheck_after = ?, last_verified = ? WHERE domain = ?",
        (reason, recheck_after, today(), d),
    )
    conn.commit()


def mark(conn: sqlite3.Connection, domain: str, status: Optional[str] = None,
         contact: Optional[str] = None, followup_in: Optional[str] = None) -> None:
    d = _require_exists(conn, domain)
    updates: dict[str, Any] = {}
    if status:
        updates["status"] = status
        if status == "applied":
            updates["applied_at"] = today()
    if contact:
        updates["contact"] = contact
    if followup_in:
        updates["followup_due"] = parse_ttl(followup_in, default_permanent=False)
    if not updates:
        return
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [d]
    conn.execute(f"UPDATE companies SET {set_clause} WHERE domain = ?", values)
    conn.commit()


def requeue(conn: sqlite3.Connection, domains: Iterable[str]) -> list[str]:
    """
    Put rows back to 'candidate' so a later run re-evaluates them. For when the
    criteria change underneath already-processed companies — a rejection reason
    that is no longer valid, or an enrichment scored under an older rubric.
    Research fields are left in place; the next run overwrites them.
    """
    done = []
    for raw in domains:
        d = _require_exists(conn, raw)
        conn.execute(
            "UPDATE companies SET status = 'candidate', reject_reason = NULL, "
            "recheck_after = NULL WHERE domain = ?",
            (d,),
        )
        done.append(d)
    conn.commit()
    return done


def followups_due(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """
        SELECT * FROM companies
        WHERE followup_due IS NOT NULL AND followup_due <= ? AND outcome IS NULL
        ORDER BY followup_due ASC
        """,
        (today(),),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Outreach tracking (Notion sync + drafts)
# ---------------------------------------------------------------------------

OUTREACH_STATUSES = ("To contact", "Contacted", "Replied", "Interview", "Closed")
# Statuses that mean the user has acted on the company.
OUTREACH_ACTIVE = OUTREACH_STATUSES[1:]
FOLLOWUP_DAYS = 7


def draft_batch(conn: sqlite3.Connection, limit: int = 5) -> list[dict]:
    """Enriched outreach targets with no draft yet and not yet contacted, best score first."""
    rows = conn.execute(
        """
        SELECT * FROM companies
        WHERE status = 'enriched' AND outreach_flag = 1
          AND (outreach_draft IS NULL OR TRIM(outreach_draft) = '')
          AND (outreach_status IS NULL OR outreach_status = 'To contact')
        ORDER BY score DESC, first_seen ASC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def set_draft(conn: sqlite3.Connection, domain: str, text: str) -> str:
    d = _require_exists(conn, domain)
    if text is None or not text.strip():
        raise ValueError("draft text is empty")
    conn.execute(
        "UPDATE companies SET outreach_draft = ?, drafted_at = ? WHERE domain = ?",
        (text.strip(), today(), d),
    )
    conn.commit()
    return d


def notion_push_rows(conn: sqlite3.Connection) -> list[dict]:
    """Rows to mirror into Notion: enriched outreach targets, plus anything already synced."""
    rows = conn.execute(
        """
        SELECT * FROM companies
        WHERE (status IN ('enriched', 'applied') AND outreach_flag = 1)
           OR notion_page_id IS NOT NULL
        ORDER BY score DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def set_notion_page_id(conn: sqlite3.Connection, domain: str, page_id: str) -> None:
    d = _require_exists(conn, domain)
    conn.execute("UPDATE companies SET notion_page_id = ? WHERE domain = ?", (page_id, d))
    conn.commit()


def domain_for_notion_page(conn: sqlite3.Connection, page_id: str) -> Optional[str]:
    row = conn.execute(
        "SELECT domain FROM companies WHERE notion_page_id = ?", (page_id,)).fetchone()
    return row["domain"] if row else None


def apply_outreach_status(conn: sqlite3.Connection, domain: str, status: str) -> dict:
    """
    Apply a status read back from Notion. The user owns Status, so it is stored as given.
    First move to Contacted or later sets applied_at (if null) and followup_due (+7d, if
    null). Replied/Interview/Closed also write outcome. Moving back to To contact or
    Contacted never erases applied_at/followup_due; it only clears an outcome that this
    function wrote earlier.
    """
    d = _require_exists(conn, domain)
    if status not in OUTREACH_STATUSES:
        raise ValueError(f"unknown outreach status {status!r}; expected one of {OUTREACH_STATUSES}")
    row = conn.execute("SELECT * FROM companies WHERE domain = ?", (d,)).fetchone()
    updates: dict[str, Any] = {"outreach_status": status}
    if status in OUTREACH_ACTIVE:
        if not row["applied_at"]:
            updates["applied_at"] = today()
        if not row["followup_due"]:
            updates["followup_due"] = (date.today() + timedelta(days=FOLLOWUP_DAYS)).isoformat()
    if status in ("Replied", "Interview", "Closed"):
        updates["outcome"] = status
    elif row["outcome"] in OUTREACH_STATUSES:
        updates["outcome"] = None
    changed = row["outreach_status"] != status
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(f"UPDATE companies SET {set_clause} WHERE domain = ?",
                 list(updates.values()) + [d])
    conn.commit()
    return {"domain": d, "status": status, "changed": changed}


def export_csv(conn: sqlite3.Connection, tiers: list[str], out_path: Path) -> int:
    placeholders = ",".join("?" * len(tiers))
    rows = conn.execute(
        f"SELECT * FROM companies WHERE tier IN ({placeholders}) "
        f"AND status IN ('enriched', 'applied') ORDER BY score DESC",
        tiers,
    ).fetchall()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=EXPORT_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row[k] for k in EXPORT_COLUMNS})
    return len(rows)


def get_stats(conn: sqlite3.Connection) -> dict:
    by_status = {
        r["status"]: r["n"]
        for r in conn.execute("SELECT status, COUNT(*) AS n FROM companies GROUP BY status")
    }
    by_tier = {
        r["tier"]: r["n"]
        for r in conn.execute(
            "SELECT tier, COUNT(*) AS n FROM companies "
            "WHERE tier IS NOT NULL AND status IN ('enriched', 'applied') GROUP BY tier"
        )
    }
    sources = [dict(r) for r in conn.execute(
        "SELECT * FROM search_log WHERE active = 1 ORDER BY pool ASC, source ASC")]
    return {"by_status": by_status, "by_tier": by_tier, "sources": sources}


def _md_escape(val: Any) -> str:
    s = "" if val is None else str(val)
    s = s.replace("|", "\\|").replace("\n", " ")
    return s[:140] + "…" if len(s) > 140 else s


def _session_of(row: Any) -> str:
    return row["last_verified"] or "unknown"


def _group_by_session(rows: list) -> list[tuple[str, list]]:
    """Group already session-sorted rows into (session, rows) buckets, most-recent first."""
    groups: list[tuple[str, list]] = []
    for r in rows:
        session = _session_of(r)
        if groups and groups[-1][0] == session:
            groups[-1][1].append(r)
        else:
            groups.append((session, [r]))
    return groups


def generate_report(conn: sqlite3.Connection) -> str:
    ranked = conn.execute(
        "SELECT * FROM companies WHERE status IN ('enriched', 'applied') "
        "ORDER BY last_verified DESC, score DESC"
    ).fetchall()
    reasons = conn.execute(
        "SELECT reject_reason, COUNT(*) AS n FROM companies WHERE status = 'rejected' "
        "GROUP BY reject_reason ORDER BY n DESC"
    ).fetchall()
    stats = get_stats(conn)

    lines = [
        "# Job search pipeline — results",
        "",
        f"_Last updated {today()}._",
        "",
        f"**{sum(stats['by_status'].values())}** companies seen total — "
        f"**{stats['by_status'].get('enriched', 0) + stats['by_status'].get('applied', 0)}** enriched, "
        f"**{stats['by_status'].get('rejected', 0)}** rejected, "
        f"**{stats['by_status'].get('skipped', 0)}** skipped at triage (not a skill fit), "
        f"**{stats['by_status'].get('shortlisted', 0)}** shortlisted for research, "
        f"**{stats['by_status'].get('candidate', 0)}** still to triage.",
        "",
        "## Outreach queue — email these",
        "",
    ]
    in_progress = [r for r in ranked if r["outreach_status"] in OUTREACH_ACTIVE]
    outreach = [r for r in ranked
                if r["outreach_flag"] and r["outreach_status"] not in OUTREACH_ACTIVE]
    if outreach:
        for session, rows in _group_by_session(outreach):
            lines.append(f"### Session: {session}")
            lines.append("")
            lines.append("| Session | Score | Company | Who to contact | Angle |")
            lines.append("|---|---|---|---|---|")
            for r in rows:
                lines.append(
                    f"| {_md_escape(session)} | {_md_escape(r['score'])} | "
                    f"{_md_escape(r['name'] or r['domain'])} "
                    f"({_md_escape(r['domain'])}) | {_md_escape(r['outreach_contact'])} | "
                    f"{_md_escape(r['outreach_angle'])} |"
                )
            lines.append("")
    else:
        lines.append("_No outreach targets flagged yet._")
    if in_progress:
        lines += ["", "## In progress", "", "| Company | Status | Follow-up due |", "|---|---|---|"]
        for r in sorted(in_progress, key=lambda r: (r["followup_due"] or "9999", r["domain"])):
            lines.append(
                f"| {_md_escape(r['name'] or r['domain'])} | {_md_escape(r['outreach_status'])} | "
                f"{_md_escape(r['followup_due']) or '—'} |"
            )
        lines.append("")
    lines += [
        "## Ranked candidates",
        "",
    ]
    if ranked:
        for session, rows in _group_by_session(ranked):
            lines.append(f"### Session: {session}")
            lines.append("")
            lines.append(
                "| Session | Tier | Score | Company | Domain | Location | Funding | Last round | "
                "Headcount | Sector | Risk flags | Careers |"
            )
            lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
            for r in rows:
                careers = (r["careers_url"] or "").strip()
                careers_cell = (
                    f"[link]({careers})"
                    if careers.startswith("http") else _md_escape(careers) or "unknown"
                )
                lines.append(
                    f"| {_md_escape(session)} | {_md_escape(r['tier'])} | {_md_escape(r['score'])} | "
                    f"{_md_escape(r['name'] or r['domain'])} | {_md_escape(r['domain'])} | "
                    f"{_md_escape(r['hq_location'])} | {_md_escape(r['total_funding'])} | "
                    f"{_md_escape(r['last_round'])} | {_md_escape(r['headcount'])} | "
                    f"{_md_escape(r['sector'])} | {_md_escape(r['risk_flags'])} | {careers_cell} |"
                )
            lines.append("")
    else:
        lines.append("_No companies enriched yet._")
    lines += ["", "## Rejections by reason", ""]
    if reasons:
        lines.append("| Reason | Count |")
        lines.append("|---|---|")
        for r in reasons:
            lines.append(f"| {_md_escape(r['reject_reason'])} | {r['n']} |")
    else:
        lines.append("_No rejections yet._")
    lines += ["", "## Sources scanned", ""]
    lines.append("| Pool | Source | Label | Last scanned | Runs | New found | Resume from |")
    lines.append("|---|---|---|---|---|---|---|")
    for s in stats["sources"]:
        lines.append(
            f"| {_md_escape(s['pool'])} | {_md_escape(s['source'])} | {_md_escape(s['label'])} | "
            f"{_md_escape(s['last_run_at']) or 'never'} | {s['runs']} | {s['found_new']} | "
            f"{_md_escape(s['cursor']) or '—'} |"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _read_domains_arg(domains: list[str]) -> list[str]:
    if domains:
        return domains
    return [line.strip() for line in sys.stdin if line.strip()]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="db.py", description="Job search pipeline state store")
    p.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="path to sqlite db")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("init")
    sp.add_argument("--sources", type=Path, default=DEFAULT_SOURCES_PATH)

    sp = sub.add_parser("stale-source")
    sp.add_argument("--n", type=int, default=1)
    sp.add_argument("--pool", choices=POOLS)
    sp.add_argument("--every-days", type=int,
                    help="return nothing if any source in the pool ran within N days")
    sp.add_argument("--sources", type=Path, default=DEFAULT_SOURCES_PATH)
    sp.add_argument("--no-touch", action="store_true",
                     help="don't update last_run_at/runs (for inspection only)")

    sp = sub.add_parser("filter-new")
    sp.add_argument("domains", nargs="*")

    sp = sub.add_parser("enqueue")
    sp.add_argument("domain")
    sp.add_argument("--name")
    sp.add_argument("--via")
    sp.add_argument("--city", help="e.g. bangalore (bengaluru is normalized)")

    sp = sub.add_parser("set-cursor")
    sp.add_argument("source")
    sp.add_argument("cursor", help="where the scan stopped, e.g. 'page 4' or 'issue 2026-11-15'")

    sub.add_parser("queue")

    sp = sub.add_parser("triage-batch")
    sp.add_argument("--limit", type=int, default=10)

    sp = sub.add_parser("triage")
    sp.add_argument("domain")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--choose", action="store_true")
    g.add_argument("--skip", action="store_true")
    sp.add_argument("--match", type=float, required=True, help="skill match 0-100")
    sp.add_argument("--note", required=True)
    sp.add_argument("--recheck-in", help=f"skip TTL, default {TRIAGE_SKIP_DEFAULT_TTL}")
    sp.add_argument("--name")
    sp.add_argument("--city")

    sp = sub.add_parser("draft-batch")
    sp.add_argument("--limit", type=int, default=5)

    sp = sub.add_parser("set-draft")
    sp.add_argument("domain")
    sp.add_argument("--file", required=True, type=Path, dest="draft_file")

    sp = sub.add_parser("research-batch")
    sp.add_argument("--limit", type=int)

    sp = sub.add_parser("next-batch")
    sp.add_argument("--limit", type=int, default=15)

    sp = sub.add_parser("record")
    sp.add_argument("domain")
    sp.add_argument("--json", required=True, dest="json_file", type=Path)

    sp = sub.add_parser("reject")
    sp.add_argument("domain")
    sp.add_argument("--reason", required=True)
    sp.add_argument("--recheck-in")

    sp = sub.add_parser("mark")
    sp.add_argument("domain")
    sp.add_argument("--status")
    sp.add_argument("--contact")
    sp.add_argument("--followup-in")

    sp = sub.add_parser("requeue")
    sp.add_argument("domains", nargs="*")

    sub.add_parser("followups-due")

    sp = sub.add_parser("export")
    sp.add_argument("--tier", required=True, help="comma-separated, e.g. A,B")
    sp.add_argument("--out", required=True, type=Path)

    sub.add_parser("stats")

    sp = sub.add_parser("report")
    sp.add_argument("--out", type=Path, help="write Markdown here instead of stdout")

    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    conn = get_connection(args.db)
    apply_migrations(conn)  # idempotent; keeps an older committed db usable by every command
    try:
        if args.command == "init":
            print(json.dumps(init_db(conn, args.sources)))

        elif args.command == "stale-source":
            sync_sources(conn, args.sources)
            print(json.dumps(get_stale_sources(conn, args.n, touch=not args.no_touch,
                                               pool=args.pool, every_days=args.every_days)))

        elif args.command == "set-cursor":
            set_cursor(conn, args.source, args.cursor)
            print(json.dumps({"source": args.source, "cursor": args.cursor}))

        elif args.command == "queue":
            print(json.dumps(queue_status(conn)))

        elif args.command == "triage-batch":
            print(json.dumps(triage_batch(conn, args.limit)))

        elif args.command == "triage":
            status = triage(conn, args.domain, choose=args.choose, match=args.match,
                            note=args.note, recheck_in=args.recheck_in, name=args.name,
                            city=args.city)
            print(json.dumps({"domain": normalize_domain(args.domain), "status": status}))

        elif args.command == "draft-batch":
            print(json.dumps(draft_batch(conn, args.limit)))

        elif args.command == "set-draft":
            text = args.draft_file.read_text(encoding="utf-8")
            d = set_draft(conn, args.domain, text)
            print(json.dumps({"domain": d, "drafted_at": today()}))

        elif args.command == "research-batch":
            print(json.dumps(research_batch(conn, args.limit)))

        elif args.command == "filter-new":
            domains = _read_domains_arg(args.domains)
            for d in filter_new(conn, domains):
                print(d)

        elif args.command == "enqueue":
            inserted = enqueue(conn, args.domain, name=args.name, via=args.via, city=args.city)
            print(json.dumps({"domain": normalize_domain(args.domain), "inserted": inserted}))

        elif args.command == "next-batch":
            print(json.dumps(next_batch(conn, args.limit)))

        elif args.command == "record":
            with open(args.json_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            record(conn, args.domain, data)
            print(json.dumps({"domain": normalize_domain(args.domain), "status": "enriched"}))

        elif args.command == "reject":
            reject(conn, args.domain, args.reason, args.recheck_in)
            print(json.dumps({"domain": normalize_domain(args.domain), "status": "rejected"}))

        elif args.command == "mark":
            mark(conn, args.domain, status=args.status, contact=args.contact,
                 followup_in=args.followup_in)
            print(json.dumps({"domain": normalize_domain(args.domain), "status": "marked"}))

        elif args.command == "requeue":
            done = requeue(conn, _read_domains_arg(args.domains))
            print(json.dumps({"requeued": done, "count": len(done)}))

        elif args.command == "followups-due":
            print(json.dumps(followups_due(conn)))

        elif args.command == "export":
            tiers = [t.strip() for t in args.tier.split(",") if t.strip()]
            n = export_csv(conn, tiers, args.out)
            print(f"Wrote {n} rows to {args.out}")

        elif args.command == "stats":
            print(json.dumps(get_stats(conn)))

        elif args.command == "report":
            md = generate_report(conn)
            if args.out:
                args.out.write_text(md, encoding="utf-8")
                print(f"Wrote report to {args.out}")
            else:
                print(md)

        return 0

    except UnknownDomainError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except (ValueError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
