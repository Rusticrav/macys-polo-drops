#!/usr/bin/env python3
"""
Macy's Polo Ralph Lauren Markdown, Restock & Price-Drop Monitor
(Exact SKU S/M + Boys XL 18-20)
1. Fetches Macy's Polo Ralph Lauren Last Act, Clearance, Men's Sale, and Women's Sale
   via Macy's xAPI JSON endpoint with curl_cffi (Chrome TLS impersonation).
2. Strictly filters to Polo Ralph Lauren ONLY (excludes Lauren Ralph Lauren,
   Ralph Lauren Home, Girls, Baby, Toddler, and Little Boys).
3. Verifies REAL live inventory at the UPC/SKU level using Macy's
   /xapi/digital/v1/product/{pid}?clientId=PROS&currencyCode=USD&_regionCode=US:
   - Men's & Women's: strictly S and M only
   - Big Boys': strictly XL (18-20) only
4. Tracks individual products in `price_watchlist` (supports full Macy's URLs,
   mcys.co short links, or Web IDs) and sends urgent Pushover alerts on price drops.
5. Sends Pushover alerts on new markdowns (1%+ off, Last Act, Clearance,
   Limited-Time Special) and urgent Pushover alerts when watched sizes restock.
"""

import json
import os
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from curl_cffi import requests as cffi_requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
SEEN_PATH = BASE_DIR / "seen_deals.json"
DEALS_PATH = BASE_DIR / "deals.json"

ADULT_SIZES = ["S", "M"]
WOMENS_SIZES = ["XS", "S", "M"]
ADULT_SIZE_MAP = {
    "S": "S",
    "SMALL": "S",
    "S/P": "S",
    "M": "M",
    "MEDIUM": "M",
}
WOMENS_SIZE_MAP = {
    "XS": "XS",
    "X-SMALL": "XS",
    "XSMALL": "XS",
    "EXTRA SMALL": "XS",
    "XS/TP": "XS",
    "S": "S",
    "SMALL": "S",
    "S/P": "S",
    "M": "M",
    "MEDIUM": "M",
}
BOYS_XL_TOKENS = (
    "XL", "X-LARGE", "XLARGE", "18-20", "18/20",
    "XL (18-20)", "XL(18-20)", "XL 18-20", "XL (18/20)",
    "X-LARGE (18-20)", "EXTRA LARGE (18-20)",
)
MAX_PUSHES_PER_RUN = 5

EXCLUDED_KIDS_KEYWORDS = (
    "girls'", "girls ", "big girls", "little girls", "baby girls",
    "baby boys", "little boys", "toddler", "infant", "newborn",
    "baby ", "2t", "3t", "4t", "5t", "6x",
)
BIG_BOYS_KEYWORDS = (
    "big boys", "boys'", "boys ", "youth", "8-20", "7-16",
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
    if any(k in low for k in EXCLUDED_KIDS_KEYWORDS):
        return "Excluded"
    if any(k in low for k in BIG_BOYS_KEYWORDS):
        return "Boys'"
    if "women" in low or "dress" in low or "skirt" in low or "bralette" in low:
        return "Women's"
    if "men's" in low or "mens " in low:
        return "Men's"
    return fallback


def is_boys_xl_size(raw_name: str) -> bool:
    u = re.sub(r"\s+", " ", raw_name.strip().upper())
    if u in BOYS_XL_TOKENS:
        return True
    if "18-20" in u or "18/20" in u:
        return True
    if u == "XL" or u.startswith("XL ") or u.startswith("XL("):
        return True
    return False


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


def resolve_web_id(url: str, explicit_id: str = "") -> tuple:
    """Resolve a Macy's Web ID and canonical URL from a Web ID, full URL, or mcys.co short link."""
    clean_id = str(explicit_id or "").strip()
    clean_url = str(url or "").strip()

    if clean_id.isdigit():
        if not clean_url:
            clean_url = f"https://www.macys.com/shop/product/?ID={clean_id}"
        return clean_id, clean_url

    if clean_url.isdigit():
        return clean_url, f"https://www.macys.com/shop/product/?ID={clean_url}"

    id_m = re.search(r"[?&]ID=(\d+)", clean_url, re.IGNORECASE)
    if id_m:
        return id_m.group(1), clean_url

    if "mcys.co/" in clean_url.lower():
        try:
            resp = cffi_requests.get(
                clean_url,
                impersonate="chrome124",
                allow_redirects=True,
                timeout=15,
            )
            final_url = str(resp.url or clean_url)
            id_m = re.search(r"[?&]ID=(\d+)", final_url, re.IGNORECASE)
            if id_m:
                return id_m.group(1), final_url
        except Exception as exc:
            print(f"  [resolve_web_id] Failed to expand short link {clean_url}: {exc}")

    return "", clean_url


def fetch_xapi_page(page_url: str):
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
    """Return {prod_id: deal_dict} strictly for Polo Ralph Lauren Men's, Women's, and Big Boys' items."""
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
        rel_url = str(ident.get("productUrl") or f"/shop/product/?ID={pid}")
        rel_url_low = rel_url.lower()

        # Strictly Polo Ralph Lauren ONLY — block Lauren Ralph Lauren, Ralph Lauren Home, etc.
        if (
            "lauren ralph lauren" in brand
            or "lauren ralph lauren" in title_low
            or "lauren-ralph-lauren" in rel_url_low
            or "ralph lauren home" in brand
            or "ralph-lauren-home" in rel_url_low
        ):
            continue
        if brand and "polo ralph lauren" not in brand:
            continue
        if not brand and "polo-ralph-lauren" not in rel_url_low and "polo" not in title_low:
            continue

        dept = infer_department(title, dept_default)
        if dept == "Excluded":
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


def map_size_for_dept(raw_name: str, dept: str):
    if not raw_name:
        return None
    if dept == "Boys'":
        return "Boys XL" if is_boys_xl_size(raw_name) else None
    u = raw_name.strip().upper()
    if dept == "Women's":
        return WOMENS_SIZE_MAP.get(u)
    return ADULT_SIZE_MAP.get(u)


def parse_product_details_from_json(data: dict, dept: str) -> tuple:
    """
    Extract verified in-stock target sizes, lowest price, highest (orig) price, and title
    from Macy's /xapi/digital/v1/product/{pid} JSON:
    - Men's / Women's: S, M
    - Boys': Boys XL (18-20)
    """
    if not data:
        return [], None, None, ""

    prod = None
    if isinstance(data.get("product"), list) and data["product"]:
        prod = data["product"][0]
    elif isinstance(data.get("product"), dict):
        prod = data["product"]
    else:
        prod = data

    detail = prod.get("detail", {}) if isinstance(prod, dict) else {}
    live_title = str(detail.get("name") or "").strip() if isinstance(detail, dict) else ""

    size_id_to_target = {}
    traits = prod.get("traits", {}) if isinstance(prod, dict) else {}
    sizes_obj = traits.get("sizes", {}) if isinstance(traits, dict) else {}
    size_map = sizes_obj.get("sizeMap", {}) if isinstance(sizes_obj, dict) else {}

    direct_avail = set()
    if isinstance(size_map, dict):
        for sid, sinfo in size_map.items():
            if not isinstance(sinfo, dict):
                continue
            raw_name = str(sinfo.get("displayName") or sinfo.get("name") or "")
            mapped = map_size_for_dept(raw_name, dept)
            if mapped:
                size_id_to_target[str(sid)] = mapped
                if sinfo.get("available") is True:
                    direct_avail.add(mapped)

    upc_avail = set()
    saw_upcs = False
    rels = prod.get("relationships", {}) if isinstance(prod, dict) else {}
    upcs = rels.get("upcs", {}) if isinstance(rels, dict) else {}
    if isinstance(upcs, dict) and upcs:
        saw_upcs = True
        for _, uinfo in upcs.items():
            if not isinstance(uinfo, dict):
                continue
            avail_obj = uinfo.get("availability", {})
            is_avail = isinstance(avail_obj, dict) and (
                avail_obj.get("available") is True or avail_obj.get("inStock") is True
            )
            if not is_avail:
                continue

            utraits = uinfo.get("traits", {})
            usizes = utraits.get("sizes", {}) if isinstance(utraits, dict) else {}
            sel_sid = str(usizes.get("selectedSize") or "").strip()
            if sel_sid in size_id_to_target:
                upc_avail.add(size_id_to_target[sel_sid])
            else:
                uname = str(usizes.get("sizeName") or usizes.get("displayName") or "")
                mapped = map_size_for_dept(uname, dept)
                if mapped:
                    upc_avail.add(mapped)

    prices = []
    pricing_str = json.dumps(prod.get("pricing", {})) if isinstance(prod, dict) else ""
    for m in re.findall(r"\$([0-9,]+(?:\.[0-9]{2})?)", pricing_str):
        prices.append(float(m.replace(",", "")))
    lowest_price = min(prices) if prices else None
    highest_price = max(prices) if prices else None

    final_set = upc_avail if saw_upcs else direct_avail
    order = ["Boys XL"] if dept == "Boys'" else (WOMENS_SIZES if dept == "Women's" else ADULT_SIZES)
    ordered = [s for s in order if s in final_set]
    return ordered, lowest_price, highest_price, live_title


def check_product_live_details(prod_id: str, dept: str, url: str = "") -> tuple:
    """Fetch exact live UPC stock, current/orig price, and title via Macy's digital product xAPI."""
    if not prod_id or not prod_id.isdigit():
        return [], None, None, "", 0
    api_url = f"https://www.macys.com/xapi/digital/v1/product/{prod_id}?clientId=PROS&currencyCode=USD&_regionCode=US"
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": url or f"https://www.macys.com/shop/product/?ID={prod_id}",
        "Origin": "https://www.macys.com",
    }
    try:
        resp = cffi_requests.get(api_url, headers=headers, impersonate="chrome124", timeout=20)
        if resp.status_code != 200 or not resp.text.strip().startswith("{"):
            return [], None, None, "", resp.status_code
        sizes, low_p, high_p, live_title = parse_product_details_from_json(resp.json(), dept)
        return sizes, low_p, high_p, live_title, resp.status_code
    except Exception:
        return [], None, None, "", -1


def check_product_live_sizes(prod_id: str, dept: str, url: str = "") -> tuple:
    """Backward-compatible wrapper returning (sizes, lowest_price, status)."""
    sizes, low_p, _, _, status = check_product_live_details(prod_id, dept, url)
    return sizes, low_p, status


def main():
    cfg = load_json(CONFIG_PATH, {})
    seen = load_json(SEEN_PATH, {})

    pushover_token = os.environ.get("PUSHOVER_TOKEN", "").strip()
    pushover_user = os.environ.get("PUSHOVER_USER", "").strip()

    min_discount = int(cfg.get("min_discount_pct", 1))
    alert_tags = set(cfg.get("alert_on_tags", ["Last Act", "Clearance", "Limited-Time Special"]))

    sale_sizes_state = seen.get("_sale_sizes", {})
    all_deals = {}

    for entry in cfg.get("urls", []):
        base_url = entry["url"]
        dept_default = entry.get("department", "Men's")
        label_default = entry.get("label", "Clearance")
        print(f"Scanning {dept_default} ({label_default})...")
        data = fetch_xapi_page(base_url)
        prods = extract_products_from_xapi(data, base_url, dept_default, label_default)
        print(f"  Extracted {len(prods)} strict Polo Ralph Lauren candidates (Men's/Women's/Big Boys)")
        for pid, deal in prods.items():
            if pid not in all_deals:
                all_deals[pid] = deal
            elif deal["saleTag"] == "Last Act":
                all_deals[pid]["saleTag"] = "Last Act"
        time.sleep(0.4)

    candidates = [
        d for d in all_deals.values()
        if d["discountPct"] >= min_discount or d["saleTag"] in alert_tags
    ]
    print(f"Verifying exact UPC stock (S/M for Adults, XL 18-20 for Boys) on {len(candidates)} Polo items...")

    stock_results = {}
    status_counts = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(check_product_live_sizes, d["id"], d["department"], d["url"]): d["id"] for d in candidates}
        for fut in as_completed(futs):
            pid = futs[fut]
            sizes, live_price, status = fut.result()
            stock_results[pid] = (sizes, live_price, status)
            status_counts[status] = status_counts.get(status, 0) + 1

    print(f"  Product xAPI HTTP status summary: {status_counts}")

    qualifying = []
    restock_alerts = []
    pending_pushes = []

    for deal in candidates:
        pid = deal["id"]
        live_sizes, live_price, status = stock_results.get(pid, ([], None, 0))
        if live_price and live_price < deal["salePrice"]:
            deal["salePrice"] = live_price
            if deal["origPrice"] > live_price:
                deal["discountPct"] = int(round(((deal["origPrice"] - live_price) / deal["origPrice"]) * 100))

        had_history = pid in sale_sizes_state
        prev_sizes = set(sale_sizes_state.get(pid, []))
        newly_restocked = [s for s in live_sizes if s not in prev_sizes] if had_history else []
        if status == 200:
            sale_sizes_state[pid] = live_sizes

        if not live_sizes:
            continue

        deal["sizes"] = live_sizes
        qualifying.append(deal)

        prev_price = seen.get(pid)
        is_new_or_lower = prev_price is None or deal["salePrice"] < float(prev_price)
        sizes_text = ", ".join("Boys XL (18-20)" if s == "Boys XL" else s for s in live_sizes)
        savings = max(0.0, deal["origPrice"] - deal["salePrice"])

        if is_new_or_lower:
            tag_boost = 0 if deal["saleTag"] == "Last Act" else (1 if deal["saleTag"] == "Clearance" else 2)
            body = (
                f"{deal['department']} | {deal['saleTag']} | Web ID: {pid}\n"
                f"Now ${deal['salePrice']:.2f} (was ${deal['origPrice']:.2f} — {deal['discountPct']}% off, save ${savings:.2f})\n"
                f"Verified In-Stock: {sizes_text}"
            )
            pending_pushes.append((
                (tag_boost, -deal["discountPct"], deal["salePrice"]),
                False,
                f"Macy's Polo Drop: {deal['title'][:90]}",
                body,
                deal["url"],
            ))
            seen[pid] = deal["salePrice"]
        elif newly_restocked:
            restocked_text = ", ".join("Boys XL (18-20)" if s == "Boys XL" else s for s in newly_restocked)
            body = (
                f"SALE ITEM RESTOCKED! | {deal['department']} | {deal['saleTag']} | Web ID: {pid}\n"
                f"Restocked sizes: {restocked_text}\n"
                f"Verified In-Stock: {sizes_text}\n"
                f"Sale price: ${deal['salePrice']:.2f} (was ${deal['origPrice']:.2f} — {deal['discountPct']}% off)"
            )
            pending_pushes.append((
                (-1, -deal["discountPct"], deal["salePrice"]),
                True,
                f"SALE RESTOCK ({restocked_text}): {deal['title'][:75]}",
                body,
                deal["url"],
            ))
            restock_alerts.append({
                "webId": pid,
                "title": deal["title"],
                "url": deal["url"],
                "sizes": live_sizes,
                "restocked_sizes": newly_restocked,
                "price": deal["salePrice"],
            })

    pending_pushes.sort(key=lambda x: x[0])
    for _, urgent, title, body, url in pending_pushes[:MAX_PUSHES_PER_RUN]:
        try:
            send_pushover(pushover_token, pushover_user, title, body, url, priority=1 if urgent else 0)
            time.sleep(0.8)
        except Exception as exc:
            print(f"Pushover error for {title}: {exc}")
    if len(pending_pushes) > MAX_PUSHES_PER_RUN:
        print(f"Capped Pushover at {MAX_PUSHES_PER_RUN} alerts this run ({len(pending_pushes)} total new deals saved).")

    # Check Individual Price-Drop Watchlist
    price_watch_state = seen.get("_price_watch", {})
    price_watch_status = []
    for watch in cfg.get("price_watchlist", []):
        w_id, w_url = resolve_web_id(watch.get("url", ""), watch.get("webId") or watch.get("id") or "")
        if not w_id:
            print(f"Skipping price watch without resolvable Web ID: {watch}")
            continue
        w_title = watch.get("title") or f"Macy's Item #{w_id}"
        w_dept = infer_department(w_title, "Men's")
        default_target = ["Boys XL"] if w_dept == "Boys'" else (["XS", "S", "M"] if w_dept == "Women's" else ["S", "M"])
        target_sizes = [s for s in watch.get("target_sizes", default_target) if s in ("XS", "S", "M", "Boys XL")] or default_target
        max_price = watch.get("max_price")
        baseline_price = watch.get("baseline_price")

        print(f"Checking price drop watch: {w_title} (Web ID {w_id}, sizes {target_sizes})")
        live_sizes, current_price, orig_price, live_title, status = check_product_live_details(w_id, w_dept, w_url)
        if live_title and w_title.startswith("Macy's Item #"):
            w_title = live_title
        matched_sizes = [s for s in live_sizes if s in target_sizes]

        if status == 200 and current_price is not None:
            prev_lowest = price_watch_state.get(w_id)
            if prev_lowest is None:
                ref_price = float(baseline_price) if baseline_price is not None else current_price
            else:
                ref_price = float(prev_lowest)

            dropped = False
            if matched_sizes:
                if max_price is not None:
                    if current_price <= float(max_price) and (prev_lowest is None or current_price < float(prev_lowest)):
                        dropped = True
                else:
                    if current_price < ref_price:
                        dropped = True

            if dropped:
                drop_amt = max(0.0, ref_price - current_price)
                sizes_text = ", ".join("Boys XL (18-20)" if s == "Boys XL" else s for s in matched_sizes)
                orig_note = ""
                if orig_price and orig_price > current_price:
                    pct = int(round(((orig_price - current_price) / orig_price) * 100))
                    orig_note = f" (orig ${orig_price:.2f} — {pct}% off)"
                body = (
                    f"PRICE DROP! | Web ID: {w_id}\n"
                    f"Now ${current_price:.2f} (down from ${ref_price:.2f}, save ${drop_amt:.2f}){orig_note}\n"
                    f"Verified In-Stock: {sizes_text}"
                )
                try:
                    send_pushover(
                        pushover_token,
                        pushover_user,
                        f"PRICE DROP (${current_price:.2f}): {w_title[:80]}",
                        body,
                        w_url,
                        priority=1,
                    )
                    time.sleep(0.8)
                except Exception as exc:
                    print(f"Price drop push error for {w_title}: {exc}")
                price_watch_state[w_id] = current_price
            elif prev_lowest is None:
                price_watch_state[w_id] = min(current_price, ref_price)

            price_watch_status.append({
                "webId": w_id,
                "title": w_title,
                "url": w_url,
                "current_price": current_price,
                "orig_price": orig_price,
                "baseline_price": ref_price,
                "max_price": max_price,
                "sizes": matched_sizes,
                "dropped": dropped,
            })

    # Check Manual Restock Watchlist
    restock_state = seen.get("_restock_sizes", {})
    for watch in cfg.get("restock_watchlist", []):
        w_id, w_url = resolve_web_id(watch.get("url", ""), watch.get("webId") or watch.get("id") or "")
        if not w_id:
            continue
        w_title = watch.get("title") or f"Macy's Item #{w_id}"
        w_dept = infer_department(w_title, "Men's")
        default_target = ["Boys XL"] if w_dept == "Boys'" else (["XS", "S", "M"] if w_dept == "Women's" else ["S", "M"])
        target_sizes = [s for s in watch.get("target_sizes", default_target) if s in ("XS", "S", "M", "Boys XL")] or default_target
        max_price = watch.get("max_price")

        print(f"Checking restock watch via UPC API: {w_title} ({target_sizes})")
        live_sizes, current_price, status = check_product_live_sizes(w_id, w_dept, w_url)
        matched_sizes = [s for s in live_sizes if s in target_sizes]

        prev_sizes = set(restock_state.get(w_id, []))
        newly_restocked = [s for s in matched_sizes if s not in prev_sizes]
        price_ok = (max_price is None) or (current_price is None) or (current_price <= float(max_price))

        if status == 200:
            if newly_restocked and price_ok:
                price_str = f"${current_price:.2f}" if current_price is not None else "Check Macy's"
                body = (
                    f"BACK IN STOCK! (Web ID: {w_id})\n"
                    f"Restocked sizes: {', '.join(newly_restocked)}\n"
                    f"Available sizes: {', '.join(matched_sizes)}\n"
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
    seen["_price_watch"] = price_watch_state

    qualifying.sort(key=lambda d: (0 if d["saleTag"] == "Last Act" else 1, -d["discountPct"], d["salePrice"]))
    DEALS_PATH.write_text(
        json.dumps(
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "deals": qualifying,
                "restock_alerts": restock_alerts,
                "price_watch_status": price_watch_status,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    SEEN_PATH.write_text(json.dumps(seen, indent=2), encoding="utf-8")
    print(
        f"Saved {len(qualifying)} verified Polo Ralph Lauren deals, "
        f"{len(price_watch_status)} price watches, and {len(restock_alerts)} restock updates to deals.json"
    )


if __name__ == "__main__":
    main()