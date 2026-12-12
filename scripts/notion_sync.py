#!/usr/bin/env python3
"""
scripts/notion_sync.py — two-way sync between jobsearch.db and a Notion database.

  pull   read Status from Notion and apply it to the db (run at the START of a run)
  push   upsert db rows into Notion (run after the report, before the commit)
  setup  create the Notion database (one-off)

Standard library only. All SQL stays in scripts/db.py. The user owns Status: push sets it
only when it creates a page, never on update. Pages are never deleted and all data is
written as properties (no body blocks), because the Notion free plan's block cap does not
recover on delete.

Env: NOTION_TOKEN, NOTION_DATA_SOURCE_ID. If either is missing the command prints a
"skipped" JSON and exits 0 so the daily run never fails on Notion config.
Never print the token.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402

API = "https://api.notion.com"
NOTION_VERSION = "2025-09-03"
RICH_TEXT_CHUNK = 2000
RICH_TEXT_MAX_OBJECTS = 100
REQUEST_GAP = 0.35
MAX_RETRIES = 3
STATUS_OPTIONS = list(db.OUTREACH_STATUSES)
SKIPPED = {"skipped": "NOTION_TOKEN/NOTION_DATA_SOURCE_ID not set"}


class NotionError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


# ---------------------------------------------------------------------------
# HTTP layer (tests replace `api` or `_urlopen`/`_sleep`)
# ---------------------------------------------------------------------------

_urlopen = urllib.request.urlopen
_sleep = time.sleep


def api(method: str, path: str, body: Optional[dict], token: str) -> dict:
    """One Notion API call with 429 retry. Raises NotionError on other HTTP errors."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    for attempt in range(MAX_RETRIES + 1):
        req = urllib.request.Request(
            API + path, data=data, method=method,
            headers={"Authorization": f"Bearer {token}",
                     "Notion-Version": NOTION_VERSION,
                     "Content-Type": "application/json"},
        )
        try:
            with _urlopen(req) as resp:
                return json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace") if e.fp else ""
            if e.code == 429 and attempt < MAX_RETRIES:
                try:
                    wait = float(e.headers.get("Retry-After", 1))
                except (TypeError, ValueError):
                    wait = 1.0
                _sleep(wait)
                continue
            raise NotionError(e.code, text) from None
    raise NotionError(429, "retries exhausted")  # pragma: no cover


# ---------------------------------------------------------------------------
# Property builders
# ---------------------------------------------------------------------------

def rich_text(value: Any) -> list[dict]:
    """Chunk text to <=2000 chars per object and <=100 objects (excess is dropped)."""
    s = "" if value is None else str(value)
    if not s.strip():
        return []
    chunks = [s[i:i + RICH_TEXT_CHUNK] for i in range(0, len(s), RICH_TEXT_CHUNK)]
    return [{"type": "text", "text": {"content": c}}
            for c in chunks[:RICH_TEXT_MAX_OBJECTS]]


def _date(value: Optional[str]) -> Optional[dict]:
    return {"start": value[:10]} if value else None


def build_properties(row: dict, include_status: bool) -> dict:
    props: dict[str, Any] = {
        "Company": {"title": rich_text(row.get("name") or row["domain"])},
        "Domain": {"rich_text": rich_text(row["domain"])},
        "Tier": {"select": {"name": row["tier"]} if row.get("tier") in ("A", "B", "C") else None},
        "Score": {"number": row.get("score")},
        "Skill match": {"number": row.get("skill_match")},
        "Who to contact": {"rich_text": rich_text(row.get("outreach_contact"))},
        "Angle": {"rich_text": rich_text(row.get("outreach_angle"))},
        "Draft": {"rich_text": rich_text(row.get("outreach_draft"))},
        "Funding": {"rich_text": rich_text(
            "; ".join(x for x in (row.get("total_funding"), row.get("last_round")) if x))},
        "Location": {"rich_text": rich_text(row.get("hq_location"))},
        "Session": {"date": _date(row.get("last_verified"))},
        "Follow-up due": {"date": _date(row.get("followup_due"))},
    }
    careers = (row.get("careers_url") or "").strip()
    if careers.startswith("http"):
        props["Careers"] = {"url": careers}
    if include_status:
        props["Status"] = {"select": {"name": "To contact"}}
    return props


def database_schema() -> dict:
    sel = lambda names: {"select": {"options": [{"name": n} for n in names]}}  # noqa: E731
    return {
        "Company": {"title": {}},
        "Domain": {"rich_text": {}},
        "Status": sel(STATUS_OPTIONS),
        "Tier": sel(["A", "B", "C"]),
        "Score": {"number": {}},
        "Skill match": {"number": {}},
        "Who to contact": {"rich_text": {}},
        "Angle": {"rich_text": {}},
        "Draft": {"rich_text": {}},
        "Funding": {"rich_text": {}},
        "Location": {"rich_text": {}},
        "Careers": {"url": {}},
        "Session": {"date": {}},
        "Follow-up due": {"date": {}},
    }


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def _plain(prop: Optional[dict], key: str) -> str:
    return "".join(t.get("plain_text") or t.get("text", {}).get("content", "")
                   for t in (prop or {}).get(key) or [])


def query_all(data_source_id: str, token: str, call=api, pace: bool = True) -> list[dict]:
    pages: list[dict] = []
    cursor = None
    while True:
        body: dict[str, Any] = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        res = call("POST", f"/v1/data_sources/{data_source_id}/query", body, token)
        pages.extend(res.get("results", []))
        if not res.get("has_more") or not res.get("next_cursor"):
            return pages
        cursor = res["next_cursor"]
        if pace:
            _sleep(REQUEST_GAP)


def pull(conn, data_source_id: str, token: str, dry_run: bool = False, call=api) -> dict:
    summary = {"created": 0, "updated": 0, "pulled": 0, "failed": 0}
    if dry_run:
        return {"dry_run": True, "operations": [
            {"method": "POST", "path": f"/v1/data_sources/{data_source_id}/query",
             "note": "paginated; apply each page's Status via db.apply_outreach_status"}],
            **summary}
    changed = 0
    for page in query_all(data_source_id, token, call):
        props = page.get("properties", {})
        status = ((props.get("Status") or {}).get("select") or {}).get("name")
        if not status:
            continue
        domain = db.domain_for_notion_page(conn, page.get("id", ""))
        if not domain:
            domain = db.normalize_domain(_plain(props.get("Domain"), "rich_text")) or None
        if not domain:
            continue
        try:
            res = db.apply_outreach_status(conn, domain, status)
            if page.get("id"):
                db.set_notion_page_id(conn, domain, page["id"])
            summary["pulled"] += 1
            changed += res["changed"]
        except (db.UnknownDomainError, ValueError) as e:
            print(f"pull: skipping {domain}: {e}", file=sys.stderr)
            summary["unmatched"] = summary.get("unmatched", 0) + 1
    summary["status_changes"] = changed
    return summary


def push(conn, data_source_id: str, token: str, dry_run: bool = False, call=api) -> dict:
    summary: dict[str, Any] = {"created": 0, "updated": 0, "pulled": 0, "failed": 0}
    rows = db.notion_push_rows(conn)
    ops = []
    first = True
    for row in rows:
        page_id = row.get("notion_page_id")
        if page_id:
            op = {"method": "PATCH", "path": f"/v1/pages/{page_id}",
                  "body": {"properties": build_properties(row, include_status=False)}}
        else:
            op = {"method": "POST", "path": "/v1/pages", "body": {
                "parent": {"type": "data_source_id", "data_source_id": data_source_id},
                "properties": build_properties(row, include_status=True)}}
        if dry_run:
            ops.append({"domain": row["domain"], **op})
            continue
        if not first:
            _sleep(REQUEST_GAP)
        first = False
        try:
            res = call(op["method"], op["path"], op["body"], token)
            if page_id:
                summary["updated"] += 1
            else:
                db.set_notion_page_id(conn, row["domain"], res["id"])
                summary["created"] += 1
        except NotionError as e:
            if page_id and e.status == 404:
                # The user deleted or un-shared this row in Notion. Their call: don't
                # recreate it and don't fail every future run over it.
                print(f"push {row['domain']}: page gone from Notion, skipping", file=sys.stderr)
                summary["missing"] = summary.get("missing", 0) + 1
                continue
            print(f"push {row['domain']}: {e}", file=sys.stderr)
            summary["failed"] += 1
        except (KeyError, ValueError) as e:
            print(f"push {row['domain']}: bad response: {e}", file=sys.stderr)
            summary["failed"] += 1
    if dry_run:
        return {"dry_run": True, "operations": ops}
    return summary


def setup(parent_page: str, token: str, call=api) -> dict:
    body = {
        "parent": {"type": "page_id", "page_id": parent_page},
        "title": [{"type": "text", "text": {"content": "Job outreach"}}],
        "initial_data_source": {"properties": database_schema()},
    }
    res = call("POST", "/v1/databases", body, token)
    sources = res.get("data_sources") or []
    return {"database_id": res.get("id"),
            "data_source_id": sources[0]["id"] if sources else None,
            "url": res.get("url")}


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="notion_sync.py")
    p.add_argument("--db", type=Path, default=db.DEFAULT_DB_PATH)
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("pull", "push"):
        sp = sub.add_parser(name)
        sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("setup")
    sp.add_argument("--parent-page", required=True)
    args = p.parse_args(argv)

    token = os.environ.get("NOTION_TOKEN", "").strip()
    ds = os.environ.get("NOTION_DATA_SOURCE_ID", "").strip()
    dry = getattr(args, "dry_run", False)

    if args.command == "setup":
        if not token:
            print("error: NOTION_TOKEN not set", file=sys.stderr)
            return 1
        try:
            print(json.dumps(setup(args.parent_page, token)))
        except NotionError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0

    if not dry and not (token and ds):
        print(json.dumps(SKIPPED))
        return 0

    conn = db.get_connection(args.db)
    db.apply_migrations(conn)
    try:
        fn = pull if args.command == "pull" else push
        result = fn(conn, ds or "<NOTION_DATA_SOURCE_ID>", token, dry_run=dry)
    except NotionError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(json.dumps(result))
    return 1 if result.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
