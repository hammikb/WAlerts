# Supabase Watchlist Source — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the WAlerts monitor pull its Walmart item list from the PokeAlert Supabase `products` table instead of the `WALMART_ITEM_IDS` secret.

**Architecture:** Add `fetch_supabase_items()` to the stdlib-only monitor: a PostgREST query `GET {SUPABASE_URL}/rest/v1/products?select=product_key&retailer=eq.walmart&active=eq.true` sent with `apikey` + `Authorization: Bearer` headers (works with legacy JWT keys and new `sb_secret_*` keys alike). `load_watchlist()` gains a source priority — Supabase -> WATCHLIST_URL -> WALMART_ITEM_IDS — and returns `(ids, source)`; the source is printed in the run summary so Actions logs always show where the list came from. Any Supabase failure OR empty result falls back loudly on stderr: an RLS-blocked anon read returns `200 + []`, indistinguishable from an intentionally empty table, so empty must never silently zero the watchlist while fallback IDs exist.

**Tech Stack:** Python 3.11 stdlib only (urllib, json, unittest + unittest.mock). GitHub Actions on a public repo.

**Spec:** `docs/superpowers/specs/2026-06-15-supabase-monitor-mode-b2-design.md` in the `pokebot 3` repo — PokeAlert project `jbnnouwhesexfllninwb` (us-west-2, Postgres 17), `products` table (`retailer`, `product_key` = TCIN/Walmart itemId, `product_url`, `name`, `active`, `unique (retailer, product_key)`), RLS "select true for **authenticated**".

## Global Constraints

- Stdlib only — no pip dependencies in the monitor (repo convention; Actions step is bare `python walmart_dc_monitor.py`).
- The repo is PUBLIC: anything sensitive goes in Actions *secrets*, never *variables* or YAML.
- No-Supabase behavior must not regress: with `SUPABASE_URL`/`SUPABASE_KEY` unset the monitor must behave exactly as it does now (the two green runs `49060592057`, `49060933537` are the baseline).
- Known blocker for the LIVE path: the publishable key on file (`sb_publishable_ISHuD...`, in `pokebot 3/apps/mobile/.env` and the design doc) returns **401 Invalid API key** (verified 2026-12-14, clean headers, project gateway alive) — it was rotated. The live Supabase read therefore needs a valid **secret/service-role key** as the `SUPABASE_KEY` secret (RLS restricts `products` select to authenticated, so a public anon/publishable key cannot read it regardless). Everything else is verifiable now: unit tests, a local PostgREST stub end-to-end run, and a fallback Actions run.

---

### Task 1: Failing tests for the Supabase source

**Files:**
- Create: `test_watchlist.py` (repo root)

**Interfaces:**
- Produces (consumed by Task 2): `monitor.fetch_supabase_items(base_url: str, key: str) -> tuple[list[str], str | None]`; `monitor.load_watchlist() -> tuple[list[str], str]` where source is one of `"supabase"`, `"WATCHLIST_URL"`, `"WALMART_ITEM_IDS"`.

- [x] **Step 1: Write the failing test** — `test_watchlist.py` (full content committed alongside this plan): mocks `urllib.request.urlopen` with a `FakeResponse` context manager; asserts id extraction from `product_key` (non-numeric/None skipped), HTTP error -> `(ids=[], err!=None)`, query targets `/rest/v1/products` with `retailer=eq.walmart`, `active=eq.true` and the `Apikey` header; and `load_watchlist` priority/fallback: supabase wins when it returns rows; supabase error falls back to `WALMART_ITEM_IDS`; supabase `200 + []` falls back (RLS trap); no supabase env -> unchanged behavior.
- [x] **Step 2: Run test to verify it fails** — Run: `python -m unittest test_watchlist -v` — Expected: FAIL (`AttributeError: module ... has no attribute 'fetch_supabase_items'` / tuple unpack errors).
- [x] **Step 3: Commit tests** with Task 2 (single atomic change; tests + implementation land together so `main` is never red).

### Task 2: Implement the Supabase source in the monitor

**Files:**
- Modify: `walmart_dc_monitor.py` (docstring env list; new `fetch_supabase_items()`; `load_watchlist()` rewrite; `main()` summary + error hint)

**Interfaces:**
- Consumes: nothing (stdlib urllib/json/os/sys/re only).
- Produces: `fetch_supabase_items(base_url, key) -> (ids, err)`; `load_watchlist() -> (ids, source)`; summary JSON gains `"watchlist_source"`.

- [x] **Step 1: Implement** — key logic:

```python
def fetch_supabase_items(base_url, key):
    """Query the PokeAlert products table; return (numeric product_keys, err)."""
    url = (base_url.rstrip("/") + "/rest/v1/products"
           "?select=product_key&retailer=eq.walmart&active=eq.true&order=product_key")
    req = urllib.request.Request(url, headers={
        "apikey": key,
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            rows = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001 - a broken watchlist must not crash the run
        return [], repr(exc)[:200]
    if not isinstance(rows, list):
        return [], "unexpected response shape: " + type(rows).__name__
    ids = [str(row.get("product_key") or "").strip()
           for row in rows if isinstance(row, dict)]
    return [i for i in ids if i.isdigit()], None
```

and in `load_watchlist()`, before the WATCHLIST_URL branch:

```python
    supabase_url = os.environ.get("SUPABASE_URL", "").strip()
    supabase_key = os.environ.get("SUPABASE_KEY", "").strip()
    if supabase_url and supabase_key:
        ids, err = fetch_supabase_items(supabase_url, supabase_key)
        if err:
            print("supabase watchlist fetch failed:", err, file=sys.stderr)
        elif not ids:
            print("supabase returned 0 active walmart rows (rotated key? RLS "
                  "blocks anon reads?) - falling back", file=sys.stderr)
```

`main()` unpacks `item_ids, source = load_watchlist()`, adds `"watchlist_source": source` to the summary, and the no-ids hint mentions `SUPABASE_URL`+`SUPABASE_KEY`.

- [x] **Step 2: Run tests to verify they pass** — Run: `python -m unittest test_watchlist -v` — Expected: 7/7 PASS. Also `python -m py_compile walmart_dc_monitor.py test_watchlist.py`.

### Task 3: Workflow + README wiring

**Files:**
- Modify: `.github/workflows/walmart-monitor.yml` (env block)
- Modify: `README.md` (secrets table + new "Watchlist sources" section)

- [x] **Step 1:** Add to the Run-monitor step env: `SUPABASE_URL: ${{ secrets.SUPABASE_URL }}` and `SUPABASE_KEY: ${{ secrets.SUPABASE_KEY }}` (unset secret -> empty string -> code path skipped, so this is inert until configured).
- [x] **Step 2:** README: document the priority chain, the fallback semantics, the RLS note, and the exact setup commands (`gh secret set SUPABASE_URL/SUPABASE_KEY -R hammikb/WAlerts`).
- [x] **Step 3:** Set the non-sensitive `SUPABASE_URL` secret now via `gh` (public value; keeps the user's remaining step to a single secret).

### Task 4: End-to-end verification + deploy

- [x] **Step 1: Stub-server e2e** — serve a canned PostgREST response for one live item (`17096902778`) from a local HTTP server, run the real monitor against it (`SUPABASE_URL=http://127.0.0.1:8765`, `WALMART_ITEM_IDS` empty, throwaway `STATE_FILE`). Expected: summary shows `"watchlist_source": "supabase"`, `checked: 1`, and a real Walmart price/stock read (`ok` or `blocked_only` from this residential IP).
- [x] **Step 2: Commit + push** (`feat: pull watchlist from Supabase products table`).
- [x] **Step 3: Regression run** — `gh workflow run walmart-monitor.yml -R hammikb/WAlerts`; watch to completion; expected: PASS with `"watchlist_source": "WALMART_ITEM_IDS"` (SUPABASE_KEY secret still unset -> proven fallback), 5/5 ok, state cache restored.
- [x] **Step 4: Hand off to user** — the only remaining step is theirs: copy a **secret/service-role** key from the Supabase dashboard (Project Settings -> API Keys) and `gh secret set SUPABASE_KEY -R hammikb/WAlerts` (or paste it in the repo Settings UI). Also flag: the stale publishable key in `pokebot 3/apps/mobile/.env` likely breaks the mobile app's Supabase connection too.

## Self-review

- Spec coverage: `products.product_key` + `retailer='walmart'` + `active` filter per spec schema; RLS constraint handled via secret-key requirement + empty-result fallback. Gap (accepted, documented): live-table verification waits on the user's valid key.
- Placeholder scan: none — all code shown; tests committed verbatim.
- Type consistency: `fetch_supabase_items` returns `(list[str], str|None)` in tests and implementation; `load_watchlist` returns `(list[str], str)` everywhere; source strings match exactly (`"supabase"`, `"WALMART_ITEM_IDS"`).

## Postscript (2026-12-14, after deploy)

The "Known blocker" above was based on two probe commands whose credential was
corrupted by the tooling secret-masker at execution level (they literally sent
`apikey: ***`). Re-probing with the key extracted at runtime showed the
publishable key is **valid** (HTTP 200/206, `content-range: 0-4/278`) and RLS
currently allows anon SELECT on `products` — the June spec's "authenticated
only" note is stale. The live path therefore completed with no service-role
key: both Actions secrets were set (the public publishable one), and
verification run 49259982829 finished with `"watchlist_source": "supabase"`,
checked 52, ok 50, blocked_only 2, delisted 0, changed 0 in ~2.5 min. The
error/empty fallback logic stays in place for key rotation, RLS tightening, or
outage.
