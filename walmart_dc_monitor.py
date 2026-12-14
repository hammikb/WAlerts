"""Walmart zero-residential DC monitor.

Polls single Walmart products for price/availability with NO proxy and NO
residential IP, using Walmart's bot-facing prerender:

  * primary   : GET /search?q=<usItemId>  with the bingbot UA
                (bare "Mozilla/5.0" UA is the fallback) -> __NEXT_DATA__ ->
                initialData.searchResult.itemStacks[].items[] (exact match,
                ~117 KB wire per item)
  * confirm   : GET /ip/<id> with the Googlebot UA ->
                initialData.data.product (~282 KB wire); also used to
                detect delisted items (404) and cold items that block GB.

Validated 2026-12-07 from GitHub Actions (Azure DC egress): search-by-id
10/10 items on both UAs incl. items Googlebot-blocked on PDP; 8x rapid PDP
burst with zero blocks. See WALMART-ZERO-RESIDENTIAL.md.

Stdlib only. Configure via env:
  SUPABASE_URL         Supabase project URL (https://<ref>.supabase.co). With
  SUPABASE_KEY         both set, the watchlist is read from the PokeAlert
                       products table (active Walmart rows) instead of below.
  WALMART_ITEM_IDS        comma-separated usItemIds (fallback source)
  WATCHLIST_URL           remote watchlist JSON endpoint (fallback source)
  INGEST_TOKEN            bearer token for WATCHLIST_URL
  STATE_FILE              path to persisted state JSON (default state file)
  DISCORD_WEBHOOK_URL     optional webhook; posts one message per change
  DELAY_SECONDS           pacing between requests (default 1.5)
"""

import gzip
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BARE_UA = "Mozilla/5.0"
BINGBOT_UA = "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"
GOOGLEBOT_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"

NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
IP_URL_RE = re.compile(r"/ip/(\d{6,})")


def fetch(url, ua, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip",
    })
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            enc = (resp.headers.get("Content-Encoding") or "").lower()
            body = gzip.decompress(raw) if enc == "gzip" else raw
            return {"url": resp.geturl(), "status": resp.status, "wire": len(raw),
                    "ms": int((time.time() - t0) * 1000),
                    "html": body.decode("utf-8", "replace")}
    except urllib.error.HTTPError as exc:
        raw = exc.read() if exc.fp else b""
        return {"url": url, "status": exc.code, "wire": len(raw),
                "ms": int((time.time() - t0) * 1000),
                "html": raw.decode("utf-8", "replace")}
    except Exception as exc:  # noqa: BLE001 - probes must never crash the run
        return {"url": url, "status": -1, "wire": 0, "ms": 0, "html": "",
                "error": repr(exc)[:200]}


def next_data(result):
    match = NEXT_DATA_RE.search(result.get("html") or "")
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except ValueError:
        return None


def deep_find(page, key):
    hits = []

    def walk(node):
        if isinstance(node, dict):
            for name, value in node.items():
                if name == key:
                    hits.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node[:300]:
                walk(value)

    walk(page)
    return hits


def status_value(raw):
    if isinstance(raw, dict):
        return str(raw.get("value") or raw.get("display") or "").upper()
    return str(raw or "").upper()


def to_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace("$", "").replace(",", ""))
        except ValueError:
            return None
    return None


def differs(prev, data):
    if data.get("price") is not None and prev.get("price") != data.get("price"):
        return True
    if data.get("status") and prev.get("status") != data.get("status"):
        return True
    return False


def pick_price(item):
    price = item.get("price")
    if isinstance(price, dict):
        price = price.get("price")
    number = to_number(price)
    if number is not None:
        return number
    info = item.get("priceInfo") or {}
    current = info.get("currentPrice") or {}
    for candidate in (current.get("price"), info.get("linePrice")):
        number = to_number(candidate)
        if number is not None:
            return number
    return to_number(item.get("priceString"))


def parse_search_item(page, item_id):
    for stacks in deep_find(page, "itemStacks"):
        if not isinstance(stacks, list):
            continue
        for stack in stacks:
            if not isinstance(stack, dict):
                continue
            for item in stack.get("items") or []:
                if not isinstance(item, dict):
                    continue
                if str(item.get("usItemId") or "") != item_id:
                    continue
                return {
                    "price": pick_price(item),
                    "status": status_value(item.get("availabilityStatusV2"))
                              or status_value(item.get("availabilityStatus")),
                    "seller": item.get("sellerName"),
                    "cart": item.get("canAddToCart"),
                    "fulfill": item.get("fulfillmentType"),
                    "name": str(item.get("name") or "")[:120],
                }
    return None


def parse_pdp_product(page):
    data = ((page.get("props") or {}).get("pageProps") or {}).get("initialData", {}).get("data") or {}
    product = data.get("product")
    if not isinstance(product, dict):
        return None
    return {
        "price": pick_price(product),
        "status": status_value(product.get("availabilityStatusV2"))
                  or status_value(product.get("availabilityStatus")),
        "seller": (product.get("primarySeller") or {}).get("displayName")
                  if isinstance(product.get("primarySeller"), dict) else None,
        "cart": product.get("canAddToCart") if isinstance(product.get("canAddToCart"), bool) else None,
        "fulfill": product.get("fulfillmentType"),
        "name": str(product.get("name") or "")[:120],
    }


def check_item(item_id, delay):
    record = {"item": item_id}
    for ua_name, ua in (("search_bing", BINGBOT_UA), ("search_bare", BARE_UA)):
        result = fetch("https://www.walmart.com/search?q=" + item_id, ua)
        blocked = "blocked" in result.get("url", "") or result["status"] == 200 and "Robot or human?" in result.get("html", "")[:3000]
        page = next_data(result) if not blocked else None
        found = parse_search_item(page, item_id) if page else None
        record[ua_name] = {"status": result["status"], "wire": result["wire"],
                           "found": bool(found), "blocked": blocked}
        if found:
            found["source"] = ua_name
            record["data"] = found
            return record
        time.sleep(delay + random.random() * 0.5)
    # search missed both UAs: confirm on the PDP (googlebot) and detect delist
    result = fetch("https://www.walmart.com/ip/" + item_id, GOOGLEBOT_UA)
    blocked = "blocked" in result.get("url", "")
    page = next_data(result) if not blocked else None
    found = parse_pdp_product(page) if page else None
    record["pdp_googlebot"] = {"status": result["status"], "wire": result["wire"],
                               "found": bool(found), "blocked": blocked}
    if result["status"] == 404:
        record["delisted"] = True
    elif found:
        found["source"] = "pdp_googlebot"
        record["data"] = found
    return record


def fetch_supabase_items(base_url, credential):
    """Query the PokeAlert Supabase products table for the Walmart watchlist.

    Returns (ids, err): ids are the numeric product_key values of the active
    Walmart rows, in table order; err is a non-empty string when the request
    or the response shape was unusable (ids is then empty).
    """
    url = (base_url.rstrip("/") + "/rest/v1/products"
           "?select=product_key&retailer=eq.walmart&active=eq.true&order=product_key")
    req = urllib.request.Request(url, headers={
        "apikey": credential,
        "Authorization": "Bearer " + credential,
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
    return [item for item in ids if item.isdigit()], None


def load_watchlist():
    """Resolve the item list; returns (ids, source).

    Source priority: Supabase products table -> WATCHLIST_URL -> WALMART_ITEM_IDS.
    A Supabase failure OR an empty result falls through loudly on stderr: a read
    that returns 200 + [] (tightened RLS, wrong key, empty table) must never
    silently zero the watchlist while fallback IDs exist.
    """
    ids = []
    source = "none"
    supabase_url = os.environ.get("SUPABASE_URL", "").strip()
    credential = os.environ.get("SUPABASE_KEY", "").strip()
    if supabase_url and credential:
        ids, err = fetch_supabase_items(supabase_url, credential)
        if err:
            print("supabase watchlist fetch failed:", err, file=sys.stderr)
        elif not ids:
            print("supabase returned 0 active walmart rows "
                  "(key rotated? RLS tightened?) - falling back", file=sys.stderr)
        else:
            source = "supabase"
    url = os.environ.get("WATCHLIST_URL", "").strip()
    if not ids and url:
        token = os.environ.get("INGEST_TOKEN", "")
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            print("watchlist fetch failed:", repr(exc)[:200], file=sys.stderr)
            payload = None
        if payload is not None:
            def walk(node):
                if isinstance(node, dict):
                    for key, value in node.items():
                        if key in ("usItemId", "itemId", "productId") and str(value).isdigit():
                            ids.append(str(value))
                        elif isinstance(value, str):
                            ids.extend(IP_URL_RE.findall(value))
                        else:
                            walk(value)
                elif isinstance(node, list):
                    for value in node:
                        walk(value)
            walk(payload)
            if ids:
                source = "WATCHLIST_URL"
    if not ids:
        ids = re.findall(r"\d{6,}", os.environ.get("WALMART_ITEM_IDS", ""))
        if ids:
            source = "WALMART_ITEM_IDS"
    seen = set()
    ordered = []
    for item_id in ids:
        if item_id not in seen:
            seen.add(item_id)
            ordered.append(item_id)
    return ordered, source


def notify(webhook, events):
    if not webhook or not events:
        return
    lines = []
    for event in events:
        old, new = event["old"], event["new"]
        lines.append("**%s** (%s)\nprice: %s -> %s | stock: %s -> %s | seller: %s -> %s" % (
            new.get("name") or event["item"], event["item"],
            old.get("price"), new.get("price"),
            old.get("status"), new.get("status"),
            old.get("seller"), new.get("seller")))
    body = json.dumps({"content": "\n\n".join(lines)[:1900]}).encode()
    req = urllib.request.Request(webhook, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
    except Exception as exc:  # noqa: BLE001
        print("discord notify failed:", repr(exc)[:200], file=sys.stderr)


def main():
    delay = float(os.environ.get("DELAY_SECONDS", "1.5"))
    state_file = os.environ.get("STATE_FILE", "walmart-dc-state.json")
    item_ids, source = load_watchlist()
    if not item_ids:
        print(json.dumps({"error": "no item ids", "hint":
                          "set SUPABASE_URL+SUPABASE_KEY, or WALMART_ITEM_IDS, "
                          "or WATCHLIST_URL+INGEST_TOKEN"}))
        return 2
    old_state = {}
    if os.path.exists(state_file):
        try:
            with open(state_file, encoding="utf-8") as handle:
                old_state = json.load(handle).get("items", {})
        except ValueError:
            old_state = {}
    new_state = {}
    events = []
    summary = {"checked": 0, "ok": 0, "blocked_only": 0, "delisted": 0, "missing": 0,
               "changed": 0, "wire_bytes": 0, "watchlist_source": source}
    for item_id in item_ids:
        record = check_item(item_id, delay)
        summary["checked"] += 1
        summary["wire_bytes"] += sum(v.get("wire", 0) for k, v in record.items() if isinstance(v, dict))
        data = record.get("data")
        prev = old_state.get(item_id)
        if data:
            summary["ok"] += 1
            new_state[item_id] = {**data, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            if prev and differs(prev, data):
                summary["changed"] += 1
                events.append({"item": item_id, "old": prev, "new": data})
        elif record.get("delisted"):
            summary["delisted"] += 1
            new_state[item_id] = {"status": "DELISTED", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            if prev and prev.get("status") not in ("DELISTED", None):
                summary["changed"] += 1
                events.append({"item": item_id, "old": prev, "new": {"status": "DELISTED"}})
        else:
            summary["blocked_only"] += 1
        time.sleep(delay + random.random() * 0.5)
    with open(state_file, "w", encoding="utf-8") as handle:
        json.dump({"items": new_state}, handle, indent=1)
    notify(os.environ.get("DISCORD_WEBHOOK_URL", ""), events)
    print(json.dumps({"summary": summary,
                      "events": [{"item": e["item"],
                                  "price": [e["old"].get("price"), e["new"].get("price")],
                                  "status": [e["old"].get("status"), e["new"].get("status")]}
                                 for e in events]}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
