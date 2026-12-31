#!/usr/bin/env python3
"""
Macy's Polo Ralph Lauren Markdown & Last Act Monitor
Checks Men's & Women's Polo Ralph Lauren pages on macys.com,
filters available sizes strictly to S, M, L, XL, writes deals.json
for the iPhone Home Screen web app, and sends instant iPhone push
notifications via ntfy.sh.
"""

import json
import os
import re
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
SEEN_PATH = BASE_DIR / "seen_deals.json"
DEALS_PATH = BASE_DIR / "deals.json"

ALLOWED_SIZES = {"S", "M", "L", "XL"}
SIZE_MAP = {
    "SMALL": "S", "S": "S",
    "MEDIUM": "M", "M": "M",
    "LARGE": "L", "L": "L",
    "X-LARGE": "XL", "XLARGE": "XL", "XL": "XL", "EXTRA LARGE": "XL"
}


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default


def parse_price(text: str):
    if not text:
        return None
    m = re.search(r"\$([0-9,]+(?:\.[0-9]{2})?)", text)
    if not m:
        return None
    return float(m.group(1).replace(",", ""))


def infer_department(title: str, fallback: str) -> str:
    low = title.lower()
    if "women" in low or "dress" in low or "skirt" in low or "bralette" in low:
        return "Women's"
    if "men's" in low or "mens" in low:
        return "Men's"
    if "boys'" in low or "girls'" in low or "baby" in low or "kids" in low:
        return "Kids"
    return fallback


def send_ntfy_alert(topic: str, deal: dict):
    if not topic or topic.startswith("CHANGE-ME"):
        print("Skipping push: set ntfy_topic in config.json (or NTFY_TOPIC secret).")
        return

    sizes_text = ", ".join(deal["sizes"]) if deal.get("sizes") else "Check Macy's (S-XL filter)"
    savings = max(0.0, deal["origPrice"] - deal["salePrice"])
    body = (
        f"{deal['department']} | {deal['saleTag']}\n"
        f"Now ${deal['salePrice']:.2f} (was ${deal['origPrice']:.2f} — {deal['discountPct']}% off, save ${savings:.2f})\n"
        f"Sizes (S-XL): {sizes_text}\n"
        f"Tap notification to open on Macy's."
    )
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=body.encode("utf-8"),
        method="POST",
        headers={
            "Title": f"Macy's Polo Drop: {deal['title'][:90]}",
            "Priority": "high",
            "Tags": "shopping_bags,fire",
            "Click": deal["url"],
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        print(f"Push sent ({resp.status}): {deal['title']}")


def fetch_product_sizes(page, url: str) -> list:
    """Visit a product page and extract ONLY actually in-stock sizes within S, M, L, XL."""
    found = []
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(1800)
        body_text = page.locator("body").inner_text().lower()
        if "this item is unavailable" in body_text or "currently unavailable" in body_text:
            print(f"  Skipping unavailable item: {url}")
            return []
        swatches = page.locator("li[data-auto='size-tile'], button[data-auto='size-tile'], .size-swatch")
        count = swatches.count()
        for i in range(min(count, 25)):
            el = swatches.nth(i)
            cls = (el.get_attribute("class") or "").lower()
            aria = (el.get_attribute("aria-disabled") or "").lower()
            disabled = el.get_attribute("disabled")
            if "unavailable" in cls or "disabled" in cls or "strike" in cls or aria == "true" or disabled is not None:
                continue
            raw = el.inner_text().strip().upper()
            mapped = SIZE_MAP.get(raw)
            if mapped and mapped in ALLOWED_SIZES and mapped not in found:
                found.append(mapped)
    except Exception as exc:
        print(f"Size check failed for {url}: {exc}")
        return []
    return found


def scrape_category(page, entry: dict, allowed_sizes: set) -> list:
    deals = []
    url = entry["url"]
    dept_default = entry.get("department", "Men's")
    label_default = entry.get("label", "Clearance")
    print(f"Scanning {dept_default} ({label_default}): {url}")
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(3000)
        cards = page.locator("li.cell.productThumbnailItem, div.productThumbnail")
        count = cards.count()
        print(f"  Found {count} candidate items")
        for i in range(min(count, 40)):
            card = cards.nth(i)
            text = card.inner_text()
            link_el = card.locator("a[href*='/shop/product/']").first
            if link_el.count() == 0:
                continue
            href = link_el.get_attribute("href") or ""
            full_url = href if href.startswith("http") else f"https://www.macys.com{href}"
            title = (link_el.get_attribute("title") or link_el.inner_text() or "").strip()
            if not title:
                continue

            dept = infer_department(title, dept_default)
            if dept == "Kids":
                continue

            prices = re.findall(r"\$[0-9,]+(?:\.[0-9]{2})?", text)
            if not prices:
                continue
            nums = [parse_price(p) for p in prices if parse_price(p) is not None]
            if not nums:
                continue
            sale_price = min(nums)
            orig_price = max(nums)
            discount_pct = int(round(((orig_price - sale_price) / orig_price) * 100)) if orig_price > sale_price else 0

            low_text = text.lower()
            if "last act" in low_text or "last-act" in url.lower():
                sale_tag = "Last Act"
            elif "clearance" in low_text:
                sale_tag = "Clearance"
            elif "limited-time" in low_text:
                sale_tag = "Limited-Time Special"
            else:
                sale_tag = label_default

            id_match = re.search(r"ID=(\d+)", full_url, re.IGNORECASE)
            prod_id = id_match.group(1) if id_match else str(abs(hash(title)))

            deals.append({
                "id": prod_id,
                "title": title,
                "department": dept,
                "saleTag": sale_tag,
                "salePrice": sale_price,
                "origPrice": orig_price,
                "discountPct": discount_pct,
                "reviews": 0,
                "sizes": list(sorted(allowed_sizes, key=lambda x: ["S", "M", "L", "XL"].index(x))),
                "url": full_url,
            })
    except Exception as exc:
        print(f"Error scanning {url}: {exc}")
    return deals


def main():
    cfg = load_json(CONFIG_PATH, {})
    seen = load_json(SEEN_PATH, {})

    topic = os.environ.get("NTFY_TOPIC") or cfg.get("ntfy_topic", "")
    allowed_sizes = set(cfg.get("allowed_sizes", ["S", "M", "L", "XL"])) & ALLOWED_SIZES
    min_discount = int(cfg.get("min_discount_pct", 40))
    alert_tags = set(cfg.get("alert_on_tags", ["Last Act", "Clearance"]))

    all_deals = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
            ),
            viewport={"width": 390, "height": 844},
        )
        page = context.new_page()

        for entry in cfg.get("urls", []):
            for deal in scrape_category(page, entry, allowed_sizes):
                all_deals[deal["id"]] = deal

        # Filter qualifying markdowns and notify on new / deeper drops
        qualifying = []
        for pid, deal in all_deals.items():
            is_big_sale = deal["discountPct"] >= min_discount or deal["saleTag"] in alert_tags
            if not is_big_sale:
                continue

            prev_price = seen.get(pid)
            is_new_or_lower = prev_price is None or deal["salePrice"] < float(prev_price)

            # Strictly verify live S-XL sizes on the product page before alerting or saving
            live_sizes = [s for s in fetch_product_sizes(page, deal["url"]) if s in allowed_sizes]
            if not live_sizes:
                print(f"  Skipping (no S-XL sizes in stock): {deal['title']}")
                continue
            deal["sizes"] = live_sizes
            deal["webId"] = pid

            if is_new_or_lower:
                try:
                    send_ntfy_alert(topic, deal)
                    seen[pid] = deal["salePrice"]
                    time.sleep(1.0)
                except Exception as exc:
                    print(f"Notification error for {deal['title']}: {exc}")

            qualifying.append(deal)

        # Check Out-of-Stock Restock Watchlist
        restock_alerts = []
        restock_state = seen.get("_restock_sizes", {})
        for watch in cfg.get("restock_watchlist", []):
            w_url = watch.get("url", "")
            if not w_url:
                continue
            w_id = str(watch.get("webId") or watch.get("id") or abs(hash(w_url)))
            w_title = watch.get("title") or f"Macy's Item #{w_id}"
            target_sizes = [s for s in watch.get("target_sizes", ["S", "M", "L", "XL"]) if s in ALLOWED_SIZES]
            max_price = watch.get("max_price")

            print(f"Checking restock watch: {w_title} ({target_sizes})")
            live_sizes = fetch_product_sizes(page, w_url)
            matched_sizes = [s for s in live_sizes if s in target_sizes]

            # Extract current price on product page if available
            current_price = None
            try:
                price_el = page.locator("[data-auto='sale-price'], [data-auto='main-price'], .price").first
                if price_el.count() > 0:
                    current_price = parse_price(price_el.inner_text())
            except Exception:
                pass

            prev_sizes = set(restock_state.get(w_id, []))
            newly_restocked = [s for s in matched_sizes if s not in prev_sizes]

            price_ok = (max_price is None) or (current_price is None) or (current_price <= float(max_price))
            if newly_restocked and price_ok:
                price_str = f"${current_price:.2f}" if current_price is not None else "Check Macy's"
                body = (
                    f"BACK IN STOCK! (Web ID: {w_id})
"
                    f"Restocked sizes (S-XL): {', '.join(newly_restocked)}
"
                    f"All available target sizes: {', '.join(matched_sizes)}
"
                    f"Current price: {price_str}
"
                    f"Tap notification to open directly on Macy's."
                )
                if topic and not topic.startswith("CHANGE-ME"):
                    req = urllib.request.Request(
                        f"https://ntfy.sh/{topic}",
                        data=body.encode("utf-8"),
                        method="POST",
                        headers={
                            "Title": f"RESTOCK ALERT: {w_title[:85]}",
                            "Priority": "urgent",
                            "Tags": "rotating_light,shopping_bags",
                            "Click": w_url,
                        },
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=15) as resp:
                            print(f"Restock push sent ({resp.status}): {w_title} ({newly_restocked})")
                    except Exception as exc:
                        print(f"Restock push error for {w_title}: {exc}")

            if matched_sizes:
                restock_alerts.append({
                    "webId": w_id,
                    "title": w_title,
                    "url": w_url,
                    "sizes": matched_sizes,
                    "price": current_price,
                })
            # Update tracked in-stock sizes so if a size sells out again and later restocks, it alerts again!
            restock_state[w_id] = matched_sizes

        seen["_restock_sizes"] = restock_state
        browser.close()

    if qualifying or restock_alerts:
        DEALS_PATH.write_text(
            json.dumps(
                {
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "deals": sorted(qualifying, key=lambda d: (-d["discountPct"], d["salePrice"])),
                    "restock_alerts": restock_alerts,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        SEEN_PATH.write_text(json.dumps(seen, indent=2), encoding="utf-8")
        print(f"Saved {len(qualifying)} deals and {len(restock_alerts)} restock updates to deals.json")
    else:
        SEEN_PATH.write_text(json.dumps(seen, indent=2), encoding="utf-8")
        print("No new qualifying deals or restocks written.")


if __name__ == "__main__":
    main()