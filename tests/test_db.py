import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import db  # noqa: E402


@pytest.fixture
def conn(tmp_path):
    db_path = tmp_path / "test.db"
    c = db.get_connection(db_path)
    db.init_db(c, sources_path=tmp_path / "nonexistent-sources.yaml")
    yield c
    c.close()


@pytest.fixture
def db_path(tmp_path):
    p = tmp_path / "test.db"
    c = db.get_connection(p)
    db.init_db(c, sources_path=tmp_path / "nonexistent-sources.yaml")
    c.close()
    return p


# ---------------------------------------------------------------------------
# Domain normalization
# ---------------------------------------------------------------------------

def test_normalize_domain_strips_scheme_www_and_path():
    assert db.normalize_domain("https://WWW.Sarvam.ai/careers") == "sarvam.ai"


def test_normalize_domain_bare_domain_unchanged():
    assert db.normalize_domain("sarvam.ai") == "sarvam.ai"


def test_normalize_domain_subdomain_collapses():
    assert db.normalize_domain("careers.sarvam.ai") == "sarvam.ai"


def test_normalize_domain_two_label_suffix():
    assert db.normalize_domain("https://www.example.co.uk/jobs") == "example.co.uk"


# ---------------------------------------------------------------------------
# Required Phase 1 behaviors
# ---------------------------------------------------------------------------

def test_inserting_same_domain_twice_is_a_noop(conn):
    first = db.enqueue(conn, "https://sarvam.ai", name="Sarvam", via="yc:W26")
    second = db.enqueue(conn, "https://sarvam.ai", name="Sarvam AI", via="yc:W26")

    assert first is True
    assert second is False

    rows = conn.execute("SELECT * FROM companies WHERE domain = 'sarvam.ai'").fetchall()
    assert len(rows) == 1
    assert rows[0]["name"] == "Sarvam"  # first write wins, second was ignored


def test_www_and_bare_variants_collapse_to_one_row(conn):
    db.enqueue(conn, "https://WWW.Example.com/careers", name="Example")
    db.enqueue(conn, "example.com", name="Example Inc")

    rows = conn.execute("SELECT * FROM companies").fetchall()
    assert len(rows) == 1
    assert rows[0]["domain"] == "example.com"


def test_filter_new_returns_only_unseen_domains(conn):
    db.enqueue(conn, "sarvam.ai", name="Sarvam")

    result = db.filter_new(conn, ["sarvam.ai", "https://www.newco.dev/", "newco.dev"])

    assert result == ["newco.dev"]


def test_rejected_with_ttl_excluded_today_included_after_expiry(conn):
    db.enqueue(conn, "temp-reject.com", name="TempReject")
    db.reject(conn, "temp-reject.com", reason="no open roles right now", recheck_in="45d")

    batch_today = db.next_batch(conn, limit=50)
    assert "temp-reject.com" not in [r["domain"] for r in batch_today]

    # simulate the recheck date having passed
    past = (date.today() - timedelta(days=1)).isoformat()
    conn.execute(
        "UPDATE companies SET recheck_after = ? WHERE domain = 'temp-reject.com'", (past,)
    )
    conn.commit()

    batch_later = db.next_batch(conn, limit=50)
    assert "temp-reject.com" in [r["domain"] for r in batch_later]


def test_permanently_rejected_never_appears_in_next_batch(conn):
    db.enqueue(conn, "services-co.com", name="Services Co")
    db.reject(conn, "services-co.com", reason="services business", recheck_in="permanent")

    row = conn.execute(
        "SELECT recheck_after FROM companies WHERE domain = 'services-co.com'"
    ).fetchone()
    assert row["recheck_after"] == db.PERMANENT

    batch = db.next_batch(conn, limit=50)
    assert "services-co.com" not in [r["domain"] for r in batch]


def test_record_on_unknown_domain_raises(conn):
    with pytest.raises(db.UnknownDomainError):
        db.record(conn, "never-seen.com", {"score": 90, "tier": "A"})


def test_reject_on_unknown_domain_raises(conn):
    with pytest.raises(db.UnknownDomainError):
        db.reject(conn, "never-seen.com", reason="whatever")


def test_mark_on_unknown_domain_raises(conn):
    with pytest.raises(db.UnknownDomainError):
        db.mark(conn, "never-seen.com", status="applied")


def test_record_cli_on_unknown_domain_exits_nonzero(tmp_path, db_path):
    json_file = tmp_path / "payload.json"
    json_file.write_text('{"score": 90, "tier": "A"}', encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parent.parent / "scripts" / "db.py"),
         "--db", str(db_path), "record", "never-seen.com", "--json", str(json_file)],
        capture_output=True, text=True,
    )

    assert result.returncode != 0
    assert "never-seen.com" in result.stderr


# ---------------------------------------------------------------------------
# Additional coverage for the rest of the CLI surface
# ---------------------------------------------------------------------------

def test_record_sets_status_enriched_and_fields(conn):
    db.enqueue(conn, "goodco.ai", name="GoodCo")
    db.record(conn, "goodco.ai", {"score": 88, "tier": "A", "sector": "agent infra"})

    row = conn.execute("SELECT * FROM companies WHERE domain = 'goodco.ai'").fetchone()
    assert row["status"] == "enriched"
    assert row["score"] == 88
    assert row["tier"] == "A"
    assert row["sector"] == "agent infra"
    assert row["last_verified"] == db.today()


def test_next_batch_includes_fresh_candidates(conn):
    db.enqueue(conn, "a.com", name="A")
    db.enqueue(conn, "b.com", name="B")

    batch = db.next_batch(conn, limit=15)
    assert {r["domain"] for r in batch} == {"a.com", "b.com"}


def test_stale_source_prefers_never_run_then_least_recent(conn):
    conn.execute("INSERT INTO search_log (source, label) VALUES ('src:a', 'A')")
    conn.execute(
        "INSERT INTO search_log (source, label, last_run_at) VALUES ('src:b', 'B', '2020-01-01')"
    )
    conn.commit()

    picked = db.get_stale_sources(conn, n=1)
    assert picked[0]["source"] == "src:a"  # never run comes first

    picked2 = db.get_stale_sources(conn, n=1)
    assert picked2[0]["source"] == "src:b"  # now the least-recently-run


def test_enqueue_increments_found_new_for_source(conn):
    conn.execute("INSERT INTO search_log (source, label) VALUES ('yc:W26', 'YC W26')")
    conn.commit()

    db.enqueue(conn, "newco.ai", name="NewCo", via="yc:W26")

    row = conn.execute("SELECT found_new FROM search_log WHERE source = 'yc:W26'").fetchone()
    assert row["found_new"] == 1


def test_mark_applied_sets_applied_at_and_followup(conn):
    db.enqueue(conn, "applyco.com", name="ApplyCo")
    db.record(conn, "applyco.com", {"score": 82, "tier": "A"})
    db.mark(conn, "applyco.com", status="applied", contact="founder@applyco.com",
            followup_in="10d")

    row = conn.execute("SELECT * FROM companies WHERE domain = 'applyco.com'").fetchone()
    assert row["status"] == "applied"
    assert row["applied_at"] == db.today()
    assert row["contact"] == "founder@applyco.com"
    assert row["followup_due"] == (date.today() + timedelta(days=10)).isoformat()


def test_followups_due_only_returns_past_due_without_outcome(conn):
    db.enqueue(conn, "due.com", name="Due")
    db.record(conn, "due.com", {"score": 82, "tier": "A"})
    db.mark(conn, "due.com", status="applied", followup_in="0d")

    db.enqueue(conn, "notdue.com", name="NotDue")
    db.record(conn, "notdue.com", {"score": 82, "tier": "A"})
    db.mark(conn, "notdue.com", status="applied", followup_in="30d")

    due = db.followups_due(conn)
    assert [r["domain"] for r in due] == ["due.com"]


def test_export_csv_writes_expected_rows(conn, tmp_path):
    db.enqueue(conn, "tiera.com", name="TierA")
    db.record(conn, "tiera.com", {"score": 90, "tier": "A"})
    db.enqueue(conn, "tierc.com", name="TierC")
    db.record(conn, "tierc.com", {"score": 40, "tier": "C"})

    out = tmp_path / "out.csv"
    n = db.export_csv(conn, ["A", "B"], out)

    assert n == 1
    content = out.read_text(encoding="utf-8")
    assert "tiera.com" in content
    assert "tierc.com" not in content


def test_export_and_stats_exclude_rejected_companies_even_with_stale_tier(conn, tmp_path):
    # a company that was enriched and scored, then later demoted back to
    # rejected, must not leak into tier exports/stats via its leftover
    # tier/score columns
    db.enqueue(conn, "flipflop.ai", name="FlipFlop")
    db.record(conn, "flipflop.ai", {"score": 70, "tier": "B"})
    db.reject(conn, "flipflop.ai", reason="no remote evidence", recheck_in="90d")

    out = tmp_path / "out.csv"
    n = db.export_csv(conn, ["A", "B"], out)
    assert n == 0
    assert "flipflop.ai" not in out.read_text(encoding="utf-8")

    stats = db.get_stats(conn)
    assert stats["by_tier"].get("B", 0) == 0


def test_report_includes_ranked_and_rejected(conn):
    db.enqueue(conn, "goodco.ai", name="GoodCo")
    db.record(conn, "goodco.ai", {"score": 91, "tier": "A", "sector": "agent infra"})
    db.enqueue(conn, "noco.com", name="NoCo")
    db.reject(conn, "noco.com", reason="no remote evidence", recheck_in="90d")

    md = db.generate_report(conn)
    assert "goodco.ai" in md
    assert "GoodCo" in md
    assert "no remote evidence" in md
    assert "1 |" in md  # rejection count


def test_migration_adds_missing_column_to_existing_db(tmp_path):
    # simulate a db created before outreach_contact existed
    p = tmp_path / "old.db"
    c = db.get_connection(p)
    legacy_schema = db.SCHEMA.replace("    outreach_contact TEXT,\n", "")
    c.executescript(legacy_schema)
    c.commit()
    assert "outreach_contact" not in {
        r["name"] for r in c.execute("PRAGMA table_info(companies)")
    }

    applied = db.apply_migrations(c)
    assert "companies.outreach_contact" in applied
    assert "outreach_contact" in {
        r["name"] for r in c.execute("PRAGMA table_info(companies)")
    }
    assert db.apply_migrations(c) == []  # idempotent
    c.close()


def test_report_surfaces_outreach_queue(conn):
    db.enqueue(conn, "reachme.ai", name="ReachMe")
    db.record(conn, "reachme.ai", {
        "score": 84, "tier": "A", "outreach_flag": 1,
        "outreach_contact": "Asha R, cofounder — asha@reachme.ai",
        "outreach_angle": "Just raised seed; lead with Rankit.",
    })
    db.enqueue(conn, "skipme.ai", name="SkipMe")
    db.record(conn, "skipme.ai", {"score": 40, "tier": "C", "outreach_flag": 0})

    md = db.generate_report(conn)
    assert "Outreach queue" in md
    assert "asha@reachme.ai" in md
    outreach_section = md.split("## Ranked candidates")[0]
    assert "SkipMe" not in outreach_section  # unflagged rows stay out of the queue


def test_requeue_returns_rows_to_the_batch(conn):
    db.enqueue(conn, "wrongly-rejected.ai", name="WronglyRejected")
    db.reject(conn, "wrongly-rejected.ai", reason="no remote evidence", recheck_in="90d")
    assert "wrongly-rejected.ai" not in [r["domain"] for r in db.next_batch(conn, 50)]

    db.requeue(conn, ["wrongly-rejected.ai"])

    row = conn.execute(
        "SELECT * FROM companies WHERE domain = 'wrongly-rejected.ai'"
    ).fetchone()
    assert row["status"] == "candidate"
    assert row["reject_reason"] is None
    assert "wrongly-rejected.ai" in [r["domain"] for r in db.next_batch(conn, 50)]


def test_requeue_unknown_domain_raises(conn):
    with pytest.raises(db.UnknownDomainError):
        db.requeue(conn, ["never-seen.com"])


def test_init_is_idempotent(tmp_path):
    p = tmp_path / "reinit.db"
    c = db.get_connection(p)
    db.init_db(c, sources_path=tmp_path / "missing.yaml")
    db.enqueue(c, "x.com", name="X")
    db.init_db(c, sources_path=tmp_path / "missing.yaml")  # must not wipe data

    row = c.execute("SELECT * FROM companies WHERE domain = 'x.com'").fetchone()
    assert row is not None
    c.close()


# ---------------------------------------------------------------------------
# Bangalore list + triage framework
# ---------------------------------------------------------------------------

def _write_sources(path, rows):
    import yaml
    path.write_text(yaml.safe_dump({"sources": rows}), encoding="utf-8")


def test_city_is_normalized_on_enqueue(conn):
    db.enqueue(conn, "a.ai", city="Bengaluru")
    assert conn.execute("SELECT city FROM companies").fetchone()["city"] == "bangalore"


def test_triage_batch_puts_bangalore_first_and_limits(conn):
    db.enqueue(conn, "remote.ai")
    db.enqueue(conn, "blr1.ai", city="bangalore")
    db.enqueue(conn, "blr2.ai", city="Bengaluru")
    batch = [r["domain"] for r in db.triage_batch(conn, limit=2)]
    assert batch == ["blr1.ai", "blr2.ai"]


def test_triage_choose_and_skip(conn):
    db.enqueue(conn, "good.ai", city="bangalore")
    db.enqueue(conn, "meh.ai", city="bangalore")
    assert db.triage(conn, "good.ai", choose=True, match=72, note="FastAPI + RAG") == "shortlisted"
    assert db.triage(conn, "meh.ai", choose=False, match=30, note="Java-only infra") == "skipped"

    good = conn.execute("SELECT * FROM companies WHERE domain='good.ai'").fetchone()
    meh = conn.execute("SELECT * FROM companies WHERE domain='meh.ai'").fetchone()
    assert good["skill_match"] == 72 and good["recheck_after"] is None
    assert meh["reject_reason"] == "Java-only infra"
    assert meh["recheck_after"] == (date.today() + timedelta(days=180)).isoformat()

    assert [r["domain"] for r in db.research_batch(conn)] == ["good.ai"]
    assert db.triage_batch(conn) == []  # both triaged, skip not yet due


def test_triage_requires_note_and_valid_match(conn):
    db.enqueue(conn, "x.ai")
    with pytest.raises(ValueError):
        db.triage(conn, "x.ai", choose=True, match=150, note="ok")
    with pytest.raises(ValueError):
        db.triage(conn, "x.ai", choose=True, match=60, note="  ")


def test_skipped_company_returns_to_triage_after_recheck(conn):
    db.enqueue(conn, "later.ai")
    db.triage(conn, "later.ai", choose=False, match=40, note="thin overlap", recheck_in="0d")
    assert [r["domain"] for r in db.triage_batch(conn)] == ["later.ai"]


def test_research_batch_orders_by_skill_match(conn):
    for d, m in [("a.ai", 55), ("b.ai", 90), ("c.ai", 70)]:
        db.enqueue(conn, d)
        db.triage(conn, d, choose=True, match=m, note="fit")
    assert [r["domain"] for r in db.research_batch(conn)] == ["b.ai", "c.ai", "a.ai"]
    db.record(conn, "b.ai", {"name": "B", "score": 70, "tier": "B"})
    assert [r["domain"] for r in db.research_batch(conn)] == ["c.ai", "a.ai"]


def test_queue_status_counts(conn):
    db.enqueue(conn, "blr.ai", city="bangalore")
    db.enqueue(conn, "eu.ai", city="berlin")
    db.enqueue(conn, "s.ai")
    db.triage(conn, "s.ai", choose=True, match=60, note="fit")
    assert db.queue_status(conn) == {
        "untriaged_bangalore": 1, "untriaged_other": 1, "shortlisted": 1}


def test_sources_removed_from_yaml_are_retired(conn, tmp_path):
    src = tmp_path / "sources.yaml"
    _write_sources(src, [{"id": "list:a", "pool": "list", "label": "A"},
                         {"id": "old:space", "pool": "other", "label": "S"}])
    db.sync_sources(conn, src)
    _write_sources(src, [{"id": "list:a", "pool": "list", "label": "A"}])
    result = db.sync_sources(conn, src)
    assert result["retired"] == ["old:space"]
    picked = db.get_stale_sources(conn, n=5, touch=False)
    assert [s["source"] for s in picked] == ["list:a"]


def test_stale_source_filters_by_pool(conn, tmp_path):
    src = tmp_path / "sources.yaml"
    _write_sources(src, [{"id": "list:a", "pool": "list"}, {"id": "theme:b", "pool": "other"}])
    db.sync_sources(conn, src)
    assert [s["source"] for s in db.get_stale_sources(conn, pool="other", touch=False)] == ["theme:b"]


def test_every_days_holds_back_pool_scanned_recently(conn, tmp_path):
    src = tmp_path / "sources.yaml"
    _write_sources(src, [{"id": "theme:a", "pool": "other"}, {"id": "theme:b", "pool": "other"}])
    db.sync_sources(conn, src)
    first = db.get_stale_sources(conn, pool="other", every_days=7)
    assert len(first) == 1
    assert db.get_stale_sources(conn, pool="other", every_days=7) == []


def test_invalid_pool_is_rejected(conn, tmp_path):
    src = tmp_path / "sources.yaml"
    _write_sources(src, [{"id": "x", "pool": "bogus"}])
    with pytest.raises(ValueError):
        db.sync_sources(conn, src)


def test_set_cursor(conn, tmp_path):
    src = tmp_path / "sources.yaml"
    _write_sources(src, [{"id": "list:a", "pool": "list"}])
    db.sync_sources(conn, src)
    db.set_cursor(conn, "list:a", "page 4 of 31")
    assert db.get_stale_sources(conn, touch=False)[0]["cursor"] == "page 4 of 31"
    with pytest.raises(ValueError):
        db.set_cursor(conn, "nope", "x")


def test_old_db_without_new_columns_is_migrated(tmp_path):
    import sqlite3
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE companies (domain TEXT PRIMARY KEY, name TEXT, status TEXT)")
    c.execute("CREATE TABLE search_log (source TEXT PRIMARY KEY, label TEXT, "
              "last_run_at TEXT, runs INTEGER DEFAULT 0, found_new INTEGER DEFAULT 0)")
    c.execute("INSERT INTO search_log (source) VALUES ('legacy')")
    c.commit(); c.close()
    assert db.main(["--db", str(p), "queue"]) == 0
    c = db.get_connection(p)
    row = c.execute("SELECT pool, active FROM search_log").fetchone()
    assert (row["pool"], row["active"]) == ("other", 1)


# ---------------------------------------------------------------------------
# Outreach tracking: drafts, Notion status, report
# ---------------------------------------------------------------------------

def _enriched(conn, domain, score=50, flag=1, name=None):
    db.enqueue(conn, domain, name=name or domain)
    db.record(conn, domain, {"name": name or domain, "score": score, "tier": "B",
                             "outreach_flag": flag, "outreach_contact": "Jane, CEO"})


def test_new_columns_exist_and_migrate_on_old_db(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE companies (domain TEXT PRIMARY KEY, name TEXT)")
    raw.commit()
    raw.close()
    c = db.get_connection(path)
    applied = db.apply_migrations(c)
    cols = {r["name"] for r in c.execute("PRAGMA table_info(companies)")}
    c.close()
    assert {"notion_page_id", "outreach_status", "outreach_draft", "drafted_at"} <= cols
    assert "companies.notion_page_id" in applied


def test_draft_columns_not_writable_via_record(conn):
    _enriched(conn, "a.com")
    db.record(conn, "a.com", {"outreach_draft": "sneaky", "outreach_status": "Closed"})
    row = conn.execute("SELECT * FROM companies WHERE domain='a.com'").fetchone()
    assert row["outreach_draft"] is None and row["outreach_status"] is None


def test_draft_batch_filters_and_orders(conn):
    _enriched(conn, "low.com", score=40)
    _enriched(conn, "high.com", score=90)
    _enriched(conn, "noflag.com", score=95, flag=0)
    _enriched(conn, "drafted.com", score=80)
    _enriched(conn, "contacted.com", score=85)
    _enriched(conn, "tocontact.com", score=60)
    db.set_draft(conn, "drafted.com", "hi")
    db.apply_outreach_status(conn, "contacted.com", "Contacted")
    db.apply_outreach_status(conn, "tocontact.com", "To contact")
    db.enqueue(conn, "cand.com")  # not enriched
    got = [r["domain"] for r in db.draft_batch(conn, limit=10)]
    assert got == ["high.com", "tocontact.com", "low.com"]
    assert [r["domain"] for r in db.draft_batch(conn, limit=1)] == ["high.com"]


def test_set_draft_stores_text_and_date_and_rejects_empty(conn):
    _enriched(conn, "a.com")
    db.set_draft(conn, "a.com", "  Hello there  ")
    row = conn.execute("SELECT * FROM companies WHERE domain='a.com'").fetchone()
    assert row["outreach_draft"] == "Hello there"
    assert row["drafted_at"] == db.today()
    with pytest.raises(ValueError):
        db.set_draft(conn, "a.com", "   \n")
    with pytest.raises(db.UnknownDomainError):
        db.set_draft(conn, "nope.com", "x")


def test_cli_draft_batch_and_set_draft(db_path, tmp_path):
    c = db.get_connection(db_path)
    _enriched(c, "a.com")
    c.close()
    script = Path(db.__file__)
    f = tmp_path / "d.txt"
    f.write_text("message body")
    r = subprocess.run([sys.executable, str(script), "--db", str(db_path), "set-draft",
                        "a.com", "--file", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    f.write_text("")
    r = subprocess.run([sys.executable, str(script), "--db", str(db_path), "set-draft",
                        "a.com", "--file", str(f)], capture_output=True, text=True)
    assert r.returncode == 1
    r = subprocess.run([sys.executable, str(script), "--db", str(db_path), "draft-batch"],
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == "[]"


def test_notion_push_rows_and_page_id(conn):
    _enriched(conn, "flag.com")
    _enriched(conn, "noflag.com", flag=0)
    _enriched(conn, "synced.com", flag=0)
    db.enqueue(conn, "cand.com")
    db.set_notion_page_id(conn, "synced.com", "page-1")
    got = {r["domain"] for r in db.notion_push_rows(conn)}
    assert got == {"flag.com", "synced.com"}
    assert db.domain_for_notion_page(conn, "page-1") == "synced.com"
    assert db.domain_for_notion_page(conn, "zzz") is None


def test_apply_status_contacted_sets_dates_once(conn):
    _enriched(conn, "a.com")
    conn.execute("UPDATE companies SET applied_at='2026-01-01', followup_due=NULL "
                 "WHERE domain='a.com'")
    conn.commit()
    db.apply_outreach_status(conn, "a.com", "Contacted")
    row = conn.execute("SELECT * FROM companies WHERE domain='a.com'").fetchone()
    assert row["outreach_status"] == "Contacted"
    assert row["applied_at"] == "2026-01-01"  # not overwritten
    assert row["followup_due"] == (date.today() + timedelta(days=7)).isoformat()
    assert row["outcome"] is None


def test_apply_status_first_transition_sets_applied_at(conn):
    _enriched(conn, "a.com")
    res = db.apply_outreach_status(conn, "a.com", "Contacted")
    assert res["changed"] is True
    row = conn.execute("SELECT * FROM companies WHERE domain='a.com'").fetchone()
    assert row["applied_at"] == db.today()
    assert db.apply_outreach_status(conn, "a.com", "Contacted")["changed"] is False


@pytest.mark.parametrize("status", ["Replied", "Interview", "Closed"])
def test_apply_status_later_writes_outcome(conn, status):
    _enriched(conn, "a.com")
    db.apply_outreach_status(conn, "a.com", status)
    row = conn.execute("SELECT * FROM companies WHERE domain='a.com'").fetchone()
    assert row["outcome"] == status
    assert row["applied_at"] == db.today()
    assert row["followup_due"] is not None


def test_apply_status_backwards_keeps_applied_at(conn):
    _enriched(conn, "a.com")
    db.apply_outreach_status(conn, "a.com", "Replied")
    db.apply_outreach_status(conn, "a.com", "To contact")
    row = conn.execute("SELECT * FROM companies WHERE domain='a.com'").fetchone()
    assert row["outreach_status"] == "To contact"
    assert row["applied_at"] == db.today()
    assert row["outcome"] is None  # the outcome this function wrote is cleared


def test_apply_status_to_contact_does_not_set_dates_or_clobber_manual_outcome(conn):
    _enriched(conn, "a.com")
    db.apply_outreach_status(conn, "a.com", "To contact")
    row = conn.execute("SELECT * FROM companies WHERE domain='a.com'").fetchone()
    assert row["applied_at"] is None and row["followup_due"] is None
    conn.execute("UPDATE companies SET outcome='rejected by email' WHERE domain='a.com'")
    db.apply_outreach_status(conn, "a.com", "Contacted")
    row = conn.execute("SELECT * FROM companies WHERE domain='a.com'").fetchone()
    assert row["outcome"] == "rejected by email"


def test_apply_status_rejects_unknown_status_and_domain(conn):
    _enriched(conn, "a.com")
    with pytest.raises(ValueError):
        db.apply_outreach_status(conn, "a.com", "Ghosted")
    with pytest.raises(db.UnknownDomainError):
        db.apply_outreach_status(conn, "nope.com", "Contacted")


def test_report_splits_queue_and_in_progress(conn):
    _enriched(conn, "fresh.com", name="Fresh Co")
    _enriched(conn, "done.com", name="Done Co")
    _enriched(conn, "todo.com", name="Todo Co")
    db.apply_outreach_status(conn, "done.com", "Interview")
    db.apply_outreach_status(conn, "todo.com", "To contact")
    md = db.generate_report(conn)
    queue = md.split("## Outreach queue")[1].split("## In progress")[0]
    assert "Fresh Co" in queue and "Todo Co" in queue and "Done Co" not in queue
    progress = md.split("## In progress")[1].split("## Ranked candidates")[0]
    assert "Done Co" in progress and "Interview" in progress
    assert (date.today() + timedelta(days=7)).isoformat() in progress


def test_report_without_in_progress_has_no_section(conn):
    _enriched(conn, "fresh.com")
    assert "## In progress" not in db.generate_report(conn)
