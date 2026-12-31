#!/usr/bin/env python3
"""
Macy's Polo Ralph Lauren Markdown & Last Act Monitor
Checks Men's & Women's Polo Ralph Lauren pages on macys.com,
filters markdowns to S, M, L, XL and restock alerts strictly to S and M,
writes deals.json for the iPhone Home Screen web app, and sends instant
iPhone push notifications via Pushover (with optional ntfy.sh fallback).
"""

import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
SEEN_PATH = BASE_DIR / "seen_deals.json"
DEALS_PATH = BASE_DIR / "deals.json"

ALLOWED_SIZES = {"S", "M", "L", "XL"}
RESTOCK_SIZES = {"S", "M"}  # Restock alerts fire strictly for Small and Medium only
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


def send_pushover(token: str, user: str, title: str, message: str, url: str, priority: int = 0):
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
        print(f"Pushover sent ({resp.status}): {title}")


def send_push_notification(
    pushover_token: str,
    pushover_user: str,
    ntfy_topic: str,
    title: str,
    message: str,
    url: str,
    urgent: bool = False,
):
    sent = False
    if pushover_token and pushover_user:
        send_pushover(
            pushover_token,
            pushover_user,
            title=title,
            message=message,
            url=url,
            priority=1 if urgent else 0,
        )
        sent = True

    if not sent and ntfy_topic and not ntfy_topic.startswith("CHANGE-ME"):
        req = urllib.request.Request(
            f"https://ntfy.sh/{ntfy_topic}",
            data=message.encode("utf-8"),
            method="POST",
            headers={
                "Title": title[:95],
                "Priority": "urgent" if urgent else "high",
                "Tags": "rotating_light,shopping_bags" if urgent else "shopping_bags,fire",
                "Click": url,
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"ntfy push sent ({resp.status}): {title}")
        sent = True

    if not sent:
        print("Skipping push: set PUSHOVER_TOKEN + PUSHOVER_USER (or NTFY_TOPIC) in GitHub Secrets.")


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

    pushover_token = os.environ.get("PUSHOVER_TOKEN", "").strip()
    pushover_user = os.environ.get("PUSHOVER_USER", "").strip()
    ntfy_topic = (os.environ.get("NTFY_TOPIC") or cfg.get("ntfy_topic", "")).strip()

    allowed_sizes = set(cfg.get("allowed_sizes", ["S", "M", "L", "XL"])) & ALLOWED_SIZES
    min_discount = int(cfg.get("min_discount_pct", 40))
    alert_tags = set(cfg.get("alert_on_tags", ["Last Act", "Clearance"]))

    sale_sizes_state = seen.get("_sale_sizes", {})
    restock_alerts = []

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

        qualifying = []
        for pid, deal in all_deals.items():
            is_big_sale = deal["discountPct"] >= min_discount or deal["saleTag"] in alert_tags
            if not is_big_sale:
                continue

            prev_price = seen.get(pid)
            is_new_or_lower = prev_price is None or deal["salePrice"] < float(prev_price)

            live_sizes = [s for s in fetch_product_sizes(page, deal["url"]) if s in allowed_sizes]
            had_size_history = pid in sale_sizes_state
            prev_sale_sizes = set(sale_sizes_state.get(pid, []))
            # Strictly alert on S and M restocks only (never L or XL)
            newly_restocked_sm = [
                s for s in live_sizes
                if s in RESTOCK_SIZES and s not in prev_sale_sizes
            ] if had_size_history else []

            # Always record current S-XL stock (even if [] = sold out) so future S/M restocks trigger an alert
            sale_sizes_state[pid] = live_sizes

            if not live_sizes:
                print(f"  Out of stock in S-XL (watching for S/M restock): {deal['title']}")
                continue

            deal["sizes"] = live_sizes
            deal["webId"] = pid

            sizes_text = ", ".join(deal["sizes"])
            savings = max(0.0, deal["origPrice"] - deal["salePrice"])

            if is_new_or_lower:
                body = (
                    f"{deal['department']} | {deal['saleTag']} | Web ID: {pid}\n"
                    f"Now ${deal['salePrice']:.2f} (was ${deal['origPrice']:.2f} — {deal['discountPct']}% off, save ${savings:.2f})\n"
                    f"Sizes (S-XL): {sizes_text}"
                )
                try:
                    send_push_notification(
                        pushover_token,
                        pushover_user,
                        ntfy_topic,
                        title=f"Macy's Polo Drop: {deal['title'][:90]}",
                        message=body,
                        url=deal["url"],
                        urgent=False,
                    )
                    seen[pid] = deal["salePrice"]
                    time.sleep(1.0)
                except Exception as exc:
                    print(f"Notification error for {deal['title']}: {exc}")
            elif newly_restocked_sm:
                # Same sale price, and S or M just came back in stock!
                body = (
                    f"SALE ITEM RESTOCKED (S/M)! | {deal['department']} | {deal['saleTag']} | Web ID: {pid}\n"
                    f"Restocked sizes: {', '.join(newly_restocked_sm)}\n"
                    f"All in-stock (S-XL): {sizes_text}\n"
                    f"Sale price: ${deal['salePrice']:.2f} (was ${deal['origPrice']:.2f} — {deal['discountPct']}% off)"
                )
                try:
                    send_push_notification(
                        pushover_token,
                        pushover_user,
                        ntfy_topic,
                        title=f"SALE RESTOCK ({'/'.join(newly_restocked_sm)}): {deal['title'][:80]}",
                        message=body,
                        url=deal["url"],
                        urgent=True,
                    )
                    restock_alerts.append({
                        "webId": pid,
                        "title": deal["title"],
                        "url": deal["url"],
                        "sizes": live_sizes,
                        "restocked_sizes": newly_restocked_sm,
                        "price": deal["salePrice"],
                    })
                    time.sleep(1.0)
                except Exception as exc:
                    print(f"Sale restock push error for {deal['title']}: {exc}")

            qualifying.append(deal)

        # Check Manual Restock Watchlist (strictly S and M only)
        restock_state = seen.get("_restock_sizes", {})
        for watch in cfg.get("restock_watchlist", []):
            w_url = watch.get("url", "")
            if not w_url:
                continue
            w_id = str(watch.get("webId") or watch.get("id") or abs(hash(w_url)))
            w_title = watch.get("title") or f"Macy's Item #{w_id}"
            target_sizes = [s for s in watch.get("target_sizes", ["S", "M"]) if s in RESTOCK_SIZES]
            if not target_sizes:
                target_sizes = ["S", "M"]
            max_price = watch.get("max_price")

            print(f"Checking restock watch: {w_title} ({target_sizes})")
            live_sizes = fetch_product_sizes(page, w_url)
            matched_sizes = [s for s in live_sizes if s in target_sizes]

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
                    f"BACK IN STOCK (S/M)! (Web ID: {w_id})\n"
                    f"Restocked sizes: {', '.join(newly_restocked)}\n"
                    f"Available S/M sizes: {', '.join(matched_sizes)}\n"
                    f"Current price: {price_str}"
                )
                try:
                    send_push_notification(
                        pushover_token,
                        pushover_user,
                        ntfy_topic,
                        title=f"RESTOCK ALERT ({'/'.join(newly_restocked)}): {w_title[:80]}",
                        message=body,
                        url=w_url,
                        urgent=True,
                    )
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
            restock_state[w_id] = matched_sizes

        seen["_sale_sizes"] = sale_sizes_state
        seen["_restock_sizes"] = restock_state
        browser.close()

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


if __name__ == "__main__":
    main()
