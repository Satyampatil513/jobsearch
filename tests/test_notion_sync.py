import io
import json
import sys
import urllib.error
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import db  # noqa: E402
import notion_sync as ns  # noqa: E402


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(ns, "_sleep", lambda s: None)


@pytest.fixture
def conn(tmp_path):
    c = db.get_connection(tmp_path / "t.db")
    db.init_db(c, sources_path=tmp_path / "none.yaml")
    yield c
    c.close()


def enriched(conn, domain, **extra):
    db.enqueue(conn, domain, name=domain.upper())
    data = {"name": domain.upper(), "score": 70, "tier": "A", "outreach_flag": 1,
            "outreach_contact": "Jane", "outreach_angle": "angle", "total_funding": "$5M",
            "last_round": "Seed 2026-01", "hq_location": "Bangalore",
            "careers_url": "https://x.com/jobs"}
    data.update(extra)
    db.record(conn, domain, data)


class FakeApi:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [])
        self.n = 0

    def __call__(self, method, path, body, token):
        self.calls.append((method, path, body))
        if self.responses:
            return self.responses.pop(0)
        self.n += 1
        return {"id": f"page-{self.n}"}


def test_rich_text_chunks_and_caps():
    assert ns.rich_text(None) == [] and ns.rich_text("  ") == []
    out = ns.rich_text("a" * 4500)
    assert [len(o["text"]["content"]) for o in out] == [2000, 2000, 500]
    assert len(ns.rich_text("b" * (2000 * 150))) == 100


def test_skipped_when_unconfigured(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("NOTION_TOKEN", raising=False)
    monkeypatch.setenv("NOTION_DATA_SOURCE_ID", "ds")
    monkeypatch.setattr(ns, "api", lambda *a, **k: pytest.fail("HTTP called"))
    assert ns.main(["--db", str(tmp_path / "x.db"), "push"]) == 0
    assert json.loads(capsys.readouterr().out) == ns.SKIPPED
    monkeypatch.setenv("NOTION_TOKEN", "t")
    monkeypatch.delenv("NOTION_DATA_SOURCE_ID")
    assert ns.main(["--db", str(tmp_path / "x.db"), "pull"]) == 0
    assert json.loads(capsys.readouterr().out) == ns.SKIPPED


def test_push_create_sets_status_and_stores_page_id(conn):
    enriched(conn, "a.com")
    fake = FakeApi()
    res = ns.push(conn, "ds-1", "tok", call=fake)
    assert res == {"created": 1, "updated": 0, "pulled": 0, "failed": 0}
    method, path, body = fake.calls[0]
    assert (method, path) == ("POST", "/v1/pages")
    assert body["parent"] == {"type": "data_source_id", "data_source_id": "ds-1"}
    props = body["properties"]
    assert props["Status"] == {"select": {"name": "To contact"}}
    assert props["Careers"] == {"url": "https://x.com/jobs"}
    assert props["Score"] == {"number": 70}
    assert "children" not in body
    row = conn.execute("SELECT notion_page_id FROM companies").fetchone()
    assert row["notion_page_id"] == "page-1"


def test_push_update_never_touches_status(conn):
    enriched(conn, "a.com", careers_url="n/a")
    db.set_notion_page_id(conn, "a.com", "pg")
    fake = FakeApi()
    res = ns.push(conn, "ds", "tok", call=fake)
    assert res["updated"] == 1 and res["created"] == 0
    method, path, body = fake.calls[0]
    assert (method, path) == ("PATCH", "/v1/pages/pg")
    assert "Status" not in body["properties"]
    assert "Careers" not in body["properties"]  # non-http omitted
    assert "parent" not in body


def test_push_failure_continues_and_exits_nonzero(conn, monkeypatch, capsys, tmp_path):
    enriched(conn, "a.com", score=90)
    enriched(conn, "b.com", score=80)
    calls = []

    def flaky(method, path, body, token):
        calls.append(path)
        if len(calls) == 1:
            raise ns.NotionError(400, '{"message":"bad"}')
        return {"id": "ok"}

    res = ns.push(conn, "ds", "tok", call=flaky)
    assert res["failed"] == 1 and res["created"] == 1 and len(calls) == 2
    assert "bad" in capsys.readouterr().err
    # main exit code
    conn.close()
    monkeypatch.setenv("NOTION_TOKEN", "t")
    monkeypatch.setenv("NOTION_DATA_SOURCE_ID", "ds")
    monkeypatch.setattr(ns, "api", lambda *a, **k: (_ for _ in ()).throw(ns.NotionError(500, "x")))
    assert ns.main(["--db", str(tmp_path / "t.db"), "push"]) == 1


def test_pull_maps_by_page_id_then_domain_with_pagination(conn):
    enriched(conn, "a.com")
    enriched(conn, "b.com")
    enriched(conn, "c.com")
    db.set_notion_page_id(conn, "a.com", "pa")

    def page(pid, status, domain=""):
        return {"id": pid, "properties": {
            "Status": {"select": {"name": status}},
            "Domain": {"rich_text": [{"plain_text": domain}] if domain else []}}}

    fake = FakeApi([
        {"results": [page("pa", "Contacted", "wrong.com"), page("pb", "Replied", "https://B.com")],
         "has_more": True, "next_cursor": "cur1"},
        {"results": [page("pz", "Contacted", "ghost.com"), page("pc", "Closed", "c.com")],
         "has_more": False, "next_cursor": None},
    ])
    res = ns.pull(conn, "ds", "tok", call=fake)
    assert res["pulled"] == 3 and res["failed"] == 0 and res["unmatched"] == 1
    assert fake.calls[0][2] == {"page_size": 100}
    assert fake.calls[1][2]["start_cursor"] == "cur1"
    assert all(c[1] == "/v1/data_sources/ds/query" for c in fake.calls)
    st = {r["domain"]: r for r in conn.execute("SELECT * FROM companies")}
    assert st["a.com"]["outreach_status"] == "Contacted"
    assert st["b.com"]["outreach_status"] == "Replied" and st["b.com"]["outcome"] == "Replied"
    assert st["b.com"]["notion_page_id"] == "pb"  # learned via Domain fallback
    assert st["c.com"]["outcome"] == "Closed"
    assert st["a.com"]["followup_due"] == (date.today() + timedelta(days=7)).isoformat()


def test_dry_run_makes_no_calls_and_needs_no_token(conn, monkeypatch, capsys, tmp_path):
    enriched(conn, "a.com")
    monkeypatch.delenv("NOTION_TOKEN", raising=False)
    monkeypatch.delenv("NOTION_DATA_SOURCE_ID", raising=False)
    monkeypatch.setattr(ns, "api", lambda *a, **k: pytest.fail("HTTP called"))
    monkeypatch.setattr(ns, "_urlopen", lambda *a, **k: pytest.fail("HTTP called"))
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    assert ns.main(["--db", path, "push", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] and out["operations"][0]["method"] == "POST"
    assert conn.execute("SELECT notion_page_id FROM companies").fetchone()[0] is None
    assert ns.main(["--db", path, "pull", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True


class FakeResp:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, retry_after=None):
    from email.message import Message
    h = Message()
    if retry_after is not None:
        h["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("u", code, "err", h, io.BytesIO(b'{"message":"m"}'))


def test_429_retries_honoring_retry_after(monkeypatch):
    seq = [http_error(429, 2), http_error(429, 1), FakeResp({"ok": 1})]
    sleeps = []

    def fake_open(req):
        item = seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(ns, "_urlopen", fake_open)
    monkeypatch.setattr(ns, "_sleep", sleeps.append)
    assert ns.api("GET", "/v1/x", None, "t") == {"ok": 1}
    assert sleeps == [2.0, 1.0]


def test_429_gives_up_after_three_retries_and_other_errors_raise(monkeypatch):
    n = {"c": 0}

    def always429(req):
        n["c"] += 1
        raise http_error(429, 0)

    monkeypatch.setattr(ns, "_urlopen", always429)
    with pytest.raises(ns.NotionError):
        ns.api("GET", "/v1/x", None, "t")
    assert n["c"] == 4

    monkeypatch.setattr(ns, "_urlopen", lambda req: (_ for _ in ()).throw(http_error(400)))
    with pytest.raises(ns.NotionError) as ei:
        ns.api("GET", "/v1/x", None, "t")
    assert ei.value.status == 400 and "m" in ei.value.body


def test_request_headers(monkeypatch):
    seen = {}

    def fake_open(req):
        seen["h"] = dict(req.header_items())
        return FakeResp({})

    monkeypatch.setattr(ns, "_urlopen", fake_open)
    ns.api("POST", "/v1/x", {"a": 1}, "secret")
    assert seen["h"]["Notion-version"] == "2025-09-03"
    assert seen["h"]["Authorization"] == "Bearer secret"


def test_setup_builds_schema_and_returns_ids():
    fake = FakeApi([{"id": "db1", "url": "u", "data_sources": [{"id": "ds1", "name": "x"}]}])
    out = ns.setup("parent", "tok", call=fake)
    assert out == {"database_id": "db1", "data_source_id": "ds1", "url": "u"}
    body = fake.calls[0][2]
    props = body["initial_data_source"]["properties"]
    assert props["Company"] == {"title": {}}
    assert [o["name"] for o in props["Status"]["select"]["options"]] == list(db.OUTREACH_STATUSES)
    assert len(props) == 14


def test_push_skips_page_deleted_in_notion(tmp_path):
    conn = db.get_connection(tmp_path / "t.db")
    db.init_db(conn, sources_path=tmp_path / "none.yaml")
    db.enqueue(conn, "gone.ai")
    db.record(conn, "gone.ai", {"name": "Gone", "score": 70, "tier": "B", "outreach_flag": 1})
    db.set_notion_page_id(conn, "gone.ai", "page-1")

    def call(method, path, body, token):
        raise ns.NotionError(404, "object_not_found")

    summary = ns.push(conn, "ds", "tok", call=call)
    assert summary["failed"] == 0 and summary["missing"] == 1
