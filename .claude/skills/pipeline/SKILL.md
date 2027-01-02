---
name: pipeline
description: Run one cycle of the job-search research pipeline — build the whole list of
  Bangalore startups, triage 10 a day against his skills (choose or skip), fully research
  and score the chosen ones, and export Tier A/B. Use when asked to run the pipeline or
  find new companies.
---

# Job search pipeline — one run

Read `config/criteria.md` before doing anything else. It is the authority on targets,
exclusions and scoring.

## Rules that must not be broken
1. NEVER write SQL directly. All state access goes through `scripts/db.py`.
2. EVERY company you look at gets an outcome — `record` or `reject`. No silent skips.
   A company examined and forgotten will be re-researched forever.
3. Never invent a fact. "unknown" is always acceptable; a plausible guess is not.
4. Respect the triage limit of 10 a day. Do not triage beyond it even if the budget feels
   available. Only shortlisted companies get deep research.

## Steps

The run has three stages. **Discover** builds a complete list of Bangalore startups,
**triage** quickly checks 10 of them a day against his skills and chooses or skips each one,
and **research** fully researches and scores every chosen company.

### 0. Sync from Notion (always first)

0. `python scripts/notion_sync.py pull`. Brings back the Status he set in Notion, so
   companies he marked Contacted/Replied/Interview/Closed drop out of the outreach queue.
   If it prints `{"skipped": ...}`, Notion isn't configured; carry on. Never let a Notion
   problem stop the run (a non-zero exit here is worth one line in the report, nothing more).

### A. Discover (only when the queue is low)

1. `python scripts/db.py queue`. If `untriaged_bangalore` is **20 or more**, skip to
   step 4. There is already enough to triage.
2. Otherwise run `python scripts/db.py stale-source --pool list`. It returns one Bangalore
   directory and its `cursor`, which says where the last scan stopped.
   - Resume from the cursor: the next page, the next issue date, the next letter of a
     portfolio. Do **not** restart at page 1. The point is to eventually cover the
     whole list.
   - Read through the directory in order and collect every Bangalore startup's name and
     website, aiming for 20-40. Don't pre-filter for "looks good". Leave obvious
     non-software companies (retail, D2C, logistics fleets) and dead links out of the
     list. Everything else goes to triage.
   - `python scripts/db.py filter-new <domains>`, then for each new one:
     `python scripts/db.py enqueue <domain> --name "<name>" --via <source id> --city bangalore`.
   - `python scripts/db.py set-cursor <source id> "<where you stopped>"`, e.g.
     `"page 5 of 31"` or `"through issue 2026-11-22"` or `"A-F done"`. If the directory
     is fully covered, write `"complete as of <date>"`.
3. Once a week, also scan one non-Bangalore source: run
   `python scripts/db.py stale-source --pool other --every-days 7`. If it returns `[]`,
   skip this step. Otherwise scan it as before. For `board:*` sources, use only
   `site:<board-domain>` scoped searches and never a generic "AI startup hiring" search.
   Enqueue the results **without** `--city bangalore` (or with their real city).

### B. Triage — choose or skip (10 a day)

4. `python scripts/db.py triage-batch --limit 10`. Bangalore companies come first.
5. For each company, do the quick check in `config/criteria.md` → **Triage**:
   - An obvious hard-filter failure → `python scripts/db.py reject <domain> --reason "..."`
     (permanent / TTL exactly as before).
   - Otherwise give a 0-100 skill match and either
     `python scripts/db.py triage <domain> --choose --match <n> --note "<specific overlap>"`
     or `python scripts/db.py triage <domain> --skip --match <n> --note "<why not>"`.
   - Pass `--name` (and `--city` if you learned it) so the row isn't left blank.
   - Every company in the batch gets one of reject / choose / skip. No silent skips.

### C. Research and score every chosen company

6. Run `python scripts/db.py research-batch`, which returns every shortlisted company,
   best match first. This includes ones chosen today and any left from an earlier run.
   Research all of them. For each company, run `config/criteria.md`'s **four gates in
   order** and stop at the first failure — each gate is cheaper than the research that follows it:
   - **Gate 1 — AI-native software product?** Hardware, devices, manufacturing, launch
     vehicles, satellites, and non-AI software are permanent rejections no matter how good
     the team or funding look. Litmus test: *would they hire a Python/FastAPI/LLM backend
     engineer to build the core product?* If no, reject and move on.
   - **Gate 2 — Location (soft).** Does not reject. Bangalore, remote-within-India, or
     remote-international with India eligibility score best; anything else (onsite
     elsewhere in India, onsite abroad, or remote with no India-specific evidence) still
     gets scored, just with a -20 or -35 modifier per `config/criteria.md`.
   - **Gate 3 — Can they pay 25-30+ LPA?** Needs ~$2M+ raised or verifiable revenue.
     Unfunded or bootstrapped with no revenue evidence → reject, recheck 180d.
   - **Gate 4 — Health and data freshness.** Actively search for layoffs, down rounds,
     failed raises, founder departures — do not just confirm the good news. Verify the
     funding round's **date**, not only that it happened. Put anything found in
     `risk_flags` with a source. Negative signals → reject, recheck 180d.
   - **"No open roles right now" is NOT a rejection.** Cold outreach is the primary
     channel — a promising 5-25 person company with no posting is a normal target.
   - Only now research the remaining fields. Score using the rubric. Set tier.
   - Identify the best human to email and fill `outreach_contact` and `outreach_angle`.
     Set `outreach_flag=1` for anything worth writing to.
   - **Try for a real email**: run `python scripts/find_contacts.py --domain <domain>`.
     It mines public GitHub commit metadata for addresses and returns each with a
     confidence rating. Only use ones rated **high** (address domain matches the company)
     without further checks; treat medium/low as leads to verify, and heed the `warning`
     field — a guessed org slug can belong to an unrelated project (searching `redacto`
     for redacto.ai returns a different company's @redact.dev addresses).
     Record the address AND where it came from, e.g.
     `shubham@collinear.ai (public commit in collinear-ai/<repo>)`.
   - **Never invent an email address.** No `firstname@company.com` guesses. If nothing is
     findable, give the LinkedIn and say so explicitly — a bounced cold email is worse
     than a DM.
   - Always set `name`. A row with a null name renders blank in the report and gets
     overlooked even when it scores well.
   - Write a JSON file per company and call `record`, or call `reject` with a reason
     and TTL.
7. **Draft messages.** `python scripts/db.py draft-batch --limit 5` returns the top outreach
   targets that have no draft yet. For each, write one message following `config/criteria.md`
   → **Drafting the message**, save it to a temp file, and store it with
   `python scripts/db.py set-draft <domain> --file <path>`. Use only facts in the row or the
   candidate profile. Drafts are never sent; he sends them.
8. `python scripts/db.py export --tier A,B --out exports/tier-ab.csv`
9. `python scripts/db.py report --out README.md` — human-readable ranked-candidates table,
   rejection-reason breakdown, and source-rotation status. This is the primary way anyone
   (including you, next run) sees results without querying the db directly.
10. `python scripts/notion_sync.py push` — mirrors outreach targets and drafts into Notion
    (creates pages, updates in place, never touches his Status). Skips silently if not
    configured. If it exits non-zero, note the `failed` count in the report and continue.
11. `python scripts/db.py stats` and report: list scanned and where its cursor now is, new
   discovered, triaged (chosen / skipped / rejected), enriched, new Tier A companies by
   name, outreach flags raised.
12. `git add -A && git commit -m "pipeline run <date>"`, then `git push`. In a cloud
    Routine session the checkout is often a **detached HEAD**, not `master` — plain
    `git push` fails with "You are not currently on a branch" in that case. Check
    `git status`/`git branch` first, and if detached, push explicitly with
    `git push origin HEAD:master` instead. If the push still fails after that, do not
    retry in a loop and do not fall back to pushing a different branch — that just hides
    work nobody will see. Stop, and say so explicitly and first thing in your report: the
    commit exists locally, the push failed, and why (paste the actual git error). This
    matters more than anything else in the report, because unpushed work vanishes when
    this session ends and every subsequent run re-researches it from scratch.
    `NOTION_TOKEN` is a secret in the cloud environment: never print it, echo it, write it
    to a file, or commit it. Check `git diff --cached` for it before committing if in doubt.

## Report format
Keep the summary under 15 lines. Lead with the **new outreach targets** — name, who to
contact, and the one-line angle — since those are what he acts on. Then new Tier A
companies. If the push failed, that goes first, before anything else.
