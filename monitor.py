#!/usr/bin/env python3
"""
Macy's Polo Ralph Lauren Markdown & Restock Monitor (Fast xAPI Edition)
Uses Macy's xAPI JSON endpoint via curl_cffi (Chrome TLS impersonation),
which returns HTTP 200 cleanly from GitHub Actions without Playwright blocks.
- Queries Macy's Men's & Women's Polo Ralph Lauren Last Act, Clearance, and Sale
  pages filtered specifically by Size S and Size M.
- Strictly excludes Kids/Boys/Girls/Baby/Toddler items.
- Sends Pushover alerts on new markdowns (1%+ off, Last Act, Clearance,
  Limited-Time Special) and urgent Pushover alerts when any S or M size restocks.
"""

import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from curl_cffi import requests as cffi_requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
SEEN_PATH = BASE_DIR / "seen_deals.json"
DEALS_PATH = BASE_DIR / "deals.json"

ALLOWED_SIZES = ["S", "M"]
MAX_PUSHES_PER_RUN = 5  # Prevent flood on initial seed run; all items still save to deals.json

KIDS_KEYWORDS = (
    "boys'", "boys ", "big boys", "little boys", "baby boys",
    "girls'", "girls ", "big girls", "little girls", "baby girls",
    "toddler", "infant", "newborn", "kids", "youth", "7-16", "2t", "3t", "4t",
)


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default


def infer_department(title: str, fallback: str) -> str:
    low = " " + title.lower() + " "
    if any(k in low for k in KIDS_KEYWORDS):
        return "Kids"
    if "women" in low or "dress" in low or "skirt" in low or "bralette" in low:
        return "Women's"
    if "men's" in low or "mens " in low:
        return "Men's"
    return fallback


def send_pushover(token: str, user: str, title: str, message: str, url: str, priority: int = 0):
    if not token or not user:
        print("Skipping push: set PUSHOVER_TOKEN + PUSHOVER_USER in GitHub Secrets.")
        return
    payload = urllib.parse.urlencode({
        "token": token,
        "user": user,
        "title": title[:250],
        "message": message[:1024],
        "url": url,
        "url_title": "Open on Macy's",
        "priority": str(priority),
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.pushover.net/1/messages.json",
        data=payload,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        print(f"  Pushover sent ({resp.status}): {title}")


def build_size_filtered_url(base_url: str, size_code: str) -> str:
    """Insert Macy's native Size facet into a Brand-filtered category URL."""
    # Example: .../Brand/Polo%20Ralph%20Lauren?id=139742
    #       -> .../Brand,Size/Polo%20Ralph%20Lauren,S?id=139742
    if "/Brand/" in base_url:
        return base_url.replace("/Brand/", "/Brand,Size/", 1).replace(
            "Polo%20Ralph%20Lauren", f"Polo%20Ralph%20Lauren,{size_code}", 1
        )
    return base_url


def fetch_xapi_json(page_url: str):
    parsed = urllib.parse.urlparse(page_url)
    xapi_url = f"https://www.macys.com/xapi/discover/v1/page?pathname={urllib.parse.quote(parsed.path)}"
    if parsed.query:
        xapi_url += f"&{parsed.query}"

    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": page_url,
        "Origin": "https://www.macys.com",
    }
    try:
        resp = cffi_requests.get(xapi_url, headers=headers, impersonate="chrome124", timeout=25)
        if resp.status_code != 200 or not resp.text.strip().startswith("{"):
            print(f"  [xAPI] HTTP {resp.status_code} ({len(resp.text)} bytes) for {page_url}")
            return None
        return resp.json()
    except Exception as exc:
        print(f"  [xAPI] Error on {page_url}: {exc}")
        return None


def extract_products_from_xapi(data: dict, url: str, dept_default: str, label_default: str) -> dict:
    """Return {prod_id: deal_dict} extracted from Macy's xAPI JSON."""
    if not data:
        return {}

    def walk(obj):
        if isinstance(obj, dict):
            if "id" in obj and isinstance(obj.get("detail"), dict) and isinstance(obj.get("pricing"), dict):
                yield obj
            for v in obj.values():
                yield from walk(v)
        elif isinstance(obj, list):
            for item in obj:
                yield from walk(item)

    results = {}
    for prod in walk(data):
        pid = str(prod.get("id", "")).strip()
        if not pid or pid in results:
            continue
        detail = prod.get("detail", {})
        title = str(detail.get("name") or "").strip()
        if not title:
            continue
        brand = str(detail.get("brand") or "").strip().lower()
        title_low = title.lower()
        ident = prod.get("identifier", {})
        rel_url_check = str(ident.get("productUrl") or "").lower()
        # Strictly Polo Ralph Lauren ONLY — block Lauren Ralph Lauren, Ralph Lauren Home, etc.
        if "lauren ralph lauren" in brand or "lauren ralph lauren" in title_low or "lauren-ralph-lauren" in rel_url_check:
            continue
        if brand and "polo ralph lauren" not in brand:
            continue
        if not brand and "polo-ralph-lauren" not in rel_url_check and "polo" not in title_low:
            continue

        dept = infer_department(title, dept_default)
        if dept == "Kids":
            continue

        pricing_blob = json.dumps(prod.get("pricing", {}))
        prices = re.findall(r"\$([0-9,]+(?:\.[0-9]{2})?)", pricing_blob)
        nums = [float(p.replace(",", "")) for p in prices]
        if not nums:
            continue
        sale_price = min(nums)
        orig_price = max(nums)
        discount_pct = int(round(((orig_price - sale_price) / orig_price) * 100)) if orig_price > sale_price else 0

        blob_low = (pricing_blob + " " + json.dumps(prod.get("badges", {}))).lower()
        if "last act" in blob_low or "last-act" in url.lower():
            sale_tag = "Last Act"
        elif "clearance" in blob_low:
            sale_tag = "Clearance"
        elif "limited-time" in blob_low:
            sale_tag = "Limited-Time Special"
        else:
            sale_tag = label_default

        ident = prod.get("identifier", {})
        rel_url = ident.get("productUrl") or f"/shop/product/?ID={pid}"
        full_url = rel_url if rel_url.startswith("http") else f"https://www.macys.com{rel_url}"

        results[pid] = {
            "id": pid,
            "webId": pid,
            "title": title,
            "department": dept,
            "saleTag": sale_tag,
            "salePrice": sale_price,
            "origPrice": orig_price,
            "discountPct": discount_pct,
            "reviews": int(detail.get("reviewStatistics", {}).get("aggregate", {}).get("count", 0) or 0),
            "sizes": [],
            "url": full_url,
        }
    return results


def check_product_xapi_sm(url: str) -> tuple:
    """Check a single product URL via xAPI for in-stock S/M sizes and current price."""
    data = fetch_xapi_json(url)
    if not data:
        return [], None

    found = []
    size_names = {"S": "S", "SMALL": "S", "M": "M", "MEDIUM": "M"}
    prices = []

    def walk(obj):
        if isinstance(obj, dict):
            name = str(obj.get("name") or obj.get("displayName") or "").strip().upper()
            if name in size_names and obj.get("available") is True:
                mapped = size_names[name]
                if mapped not in found:
                    found.append(mapped)
            for k, v in obj.items():
                if k in ("formattedValue", "value") and isinstance(v, str) and "$" in v:
                    for m in re.findall(r"\$([0-9,]+(?:\.[0-9]{2})?)", v):
                        prices.append(float(m.replace(",", "")))
                walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(data)
    ordered = [s for s in ALLOWED_SIZES if s in found]
    return ordered, (min(prices) if prices else None)


def main():
    cfg = load_json(CONFIG_PATH, {})
    seen = load_json(SEEN_PATH, {})

    pushover_token = os.environ.get("PUSHOVER_TOKEN", "").strip()
    pushover_user = os.environ.get("PUSHOVER_USER", "").strip()

    min_discount = int(cfg.get("min_discount_pct", 1))
    alert_tags = set(cfg.get("alert_on_tags", ["Last Act", "Clearance", "Limited-Time Special"]))

    sale_sizes_state = seen.get("_sale_sizes", {})
    all_deals = {}       # pid -> deal dict
    sm_stock_map = {}    # pid -> set of verified in-stock sizes from {"S", "M"}

    for entry in cfg.get("urls", []):
        base_url = entry["url"]
        dept_default = entry.get("department", "Men's")
        label_default = entry.get("label", "Clearance")
        print(f"Scanning {dept_default} ({label_default})...")

        # 1. Fetch Size S and Size M filtered pages directly via xAPI (HTTP 200)
        for sz in ALLOWED_SIZES:
            sz_url = build_size_filtered_url(base_url, sz)
            data = fetch_xapi_json(sz_url)
            prods = extract_products_from_xapi(data, base_url, dept_default, label_default)
            print(f"  Size {sz}: {len(prods)} Polo items in stock")
            for pid, deal in prods.items():
                if pid not in all_deals:
                    all_deals[pid] = deal
                elif deal["saleTag"] == "Last Act":
                    all_deals[pid]["saleTag"] = "Last Act"
                sm_stock_map.setdefault(pid, set()).add(sz)
            time.sleep(0.5)

        # 2. Also fetch unfiltered page so sold-out S/M sale items are tracked for future S/M restocks
        unfiltered_data = fetch_xapi_json(base_url)
        unfiltered_prods = extract_products_from_xapi(unfiltered_data, base_url, dept_default, label_default)
        for pid in unfiltered_prods:
            sm_stock_map.setdefault(pid, set())
        time.sleep(0.5)

    qualifying = []
    restock_alerts = []
    pending_pushes = []  # (priority_rank, urgent, title, body, url, pid, sale_price)

    for pid, live_set in sm_stock_map.items():
        live_sizes = [s for s in ALLOWED_SIZES if s in live_set]
        had_history = pid in sale_sizes_state
        prev_sizes = set(sale_sizes_state.get(pid, []))
        newly_restocked_sm = [s for s in live_sizes if s not in prev_sizes] if had_history else []
        sale_sizes_state[pid] = live_sizes

        if not live_sizes or pid not in all_deals:
            continue

        deal = all_deals[pid]
        is_markdown = deal["discountPct"] >= min_discount or deal["saleTag"] in alert_tags
        if not is_markdown:
            continue

        deal["sizes"] = live_sizes
        qualifying.append(deal)

        prev_price = seen.get(pid)
        is_new_or_lower = prev_price is None or deal["salePrice"] < float(prev_price)
        sizes_text = ", ".join(live_sizes)
        savings = max(0.0, deal["origPrice"] - deal["salePrice"])

        if is_new_or_lower:
            tag_boost = 0 if deal["saleTag"] == "Last Act" else (1 if deal["saleTag"] == "Clearance" else 2)
            body = (
                f"{deal['department']} | {deal['saleTag']} | Web ID: {pid}\n"
                f"Now ${deal['salePrice']:.2f} (was ${deal['origPrice']:.2f} — {deal['discountPct']}% off, save ${savings:.2f})\n"
                f"Sizes (S/M): {sizes_text}"
            )
            pending_pushes.append((
                (tag_boost, -deal["discountPct"], deal["salePrice"]),
                False,
                f"Macy's Polo Drop: {deal['title'][:90]}",
                body,
                deal["url"],
                pid,
                deal["salePrice"],
            ))
            # Mark all discovered deals as seen so initial run doesn't repeat them next cycle
            seen[pid] = deal["salePrice"]
        elif newly_restocked_sm:
            body = (
                f"SALE ITEM RESTOCKED (S/M)! | {deal['department']} | {deal['saleTag']} | Web ID: {pid}\n"
                f"Restocked sizes: {', '.join(newly_restocked_sm)}\n"
                f"In-stock (S/M): {sizes_text}\n"
                f"Sale price: ${deal['salePrice']:.2f} (was ${deal['origPrice']:.2f} — {deal['discountPct']}% off)"
            )
            pending_pushes.append((
                (-1, -deal["discountPct"], deal["salePrice"]),
                True,
                f"SALE RESTOCK ({'/'.join(newly_restocked_sm)}): {deal['title'][:80]}",
                body,
                deal["url"],
                pid,
                deal["salePrice"],
            ))
            restock_alerts.append({
                "webId": pid,
                "title": deal["title"],
                "url": deal["url"],
                "sizes": live_sizes,
                "restocked_sizes": newly_restocked_sm,
                "price": deal["salePrice"],
            })

    # Send top Pushover notifications (capped per run to avoid flood on first seed)
    pending_pushes.sort(key=lambda x: x[0])
    for _, urgent, title, body, url, _, _ in pending_pushes[:MAX_PUSHES_PER_RUN]:
        try:
            send_pushover(pushover_token, pushover_user, title, body, url, priority=1 if urgent else 0)
            time.sleep(0.8)
        except Exception as exc:
            print(f"Pushover error for {title}: {exc}")
    if len(pending_pushes) > MAX_PUSHES_PER_RUN:
        print(f"Capped Pushover at {MAX_PUSHES_PER_RUN} alerts this run ({len(pending_pushes)} total new deals saved to deals.json).")

    # Check Manual Restock Watchlist (S & M only via xAPI)
    restock_state = seen.get("_restock_sizes", {})
    for watch in cfg.get("restock_watchlist", []):
        w_url = watch.get("url", "")
        if not w_url:
            continue
        w_id = str(watch.get("webId") or watch.get("id") or abs(hash(w_url)))
        w_title = watch.get("title") or f"Macy's Item #{w_id}"
        target_sizes = [s for s in watch.get("target_sizes", ["S", "M"]) if s in ALLOWED_SIZES] or ["S", "M"]
        max_price = watch.get("max_price")

        print(f"Checking restock watch via xAPI: {w_title} ({target_sizes})")
        live_sizes, current_price = check_product_xapi_sm(w_url)
        matched_sizes = [s for s in live_sizes if s in target_sizes]

        prev_sizes = set(restock_state.get(w_id, []))
        newly_restocked = [s for s in matched_sizes if s not in prev_sizes]
        price_ok = (max_price is None) or (current_price is None) or (current_price <= float(max_price))

        if newly_restocked and price_ok:
            price_str = f"${current_price:.2f}" if current_price is not None else "Check Macy's"
            body = (
                f"BACK IN STOCK (S/M)! (Web ID: {w_id})\n"
                f"Restocked sizes: {', '.join(newly_restocked)}\n"
                f"Available S/M sizes: {', '.join(matched_sizes)}\n"
                f"Current price: {price_str}"
            )
            try:
                send_pushover(
                    pushover_token,
                    pushover_user,
                    f"RESTOCK ALERT ({'/'.join(newly_restocked)}): {w_title[:80]}",
                    body,
                    w_url,
                    priority=1,
                )
            except Exception as exc:
                print(f"Restock push error for {w_title}: {exc}")

        if matched_sizes:
            restock_alerts.append({
                "webId": w_id,
                "title": w_title,
                "url": w_url,
                "sizes": matched_sizes,
                "restocked_sizes": newly_restocked or matched_sizes,
                "price": current_price,
            })
        restock_state[w_id] = matched_sizes

    seen["_sale_sizes"] = sale_sizes_state
    seen["_restock_sizes"] = restock_state

    qualifying.sort(key=lambda d: (0 if d["saleTag"] == "Last Act" else 1, -d["discountPct"], d["salePrice"]))
    DEALS_PATH.write_text(
        json.dumps(
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "deals": qualifying,
                "restock_alerts": restock_alerts,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    SEEN_PATH.write_text(json.dumps(seen, indent=2), encoding="utf-8")
    print(f"Saved {len(qualifying)} live S/M Polo deals and {len(restock_alerts)} restock updates to deals.json")


if __name__ == "__main__":
    main()