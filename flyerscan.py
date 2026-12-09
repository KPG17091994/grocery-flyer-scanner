#!/usr/bin/env python3
"""flyerscan: collect this week's grocery flyer deals and push them to ntfy.

Data comes from Flipp's public flyer API (the backend used by flipp.com and the
Flipp app), which carries weekly flyers for most US and Canadian grocers.
No third-party packages needed: Python 3.11+ standard library only.

Commands:
  flyerscan.py stores            list flyer merchants available for your postal code
  flyerscan.py scan              print the deals summary (sends nothing)
  flyerscan.py scan --send       print and push the summary to ntfy
  flyerscan.py listen            wait for a message on the request topic, then scan and send
  flyerscan.py poll              one-shot check for a recent request (for GitHub Actions / cron)
  flyerscan.py test-ntfy         send one short test notification

Options: --config PATH (default: config.toml next to this script)
         --fixtures DIR (read saved JSON instead of calling Flipp, for testing)
"""
from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

FLIPP_BASE = "https://flyers-ng.flippback.com/api/flipp"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) flyerscan/1.0"
NTFY_MAX_BYTES = 3900  # ntfy.sh turns bodies over 4096 bytes into attachments


# ---------------------------------------------------------------- config

@dataclass
class Config:
    postal_code: str
    locale: str = "en"
    stores: list[str] = field(default_factory=list)
    watchlist: list[str] = field(default_factory=list)
    max_deals_per_store: int = 12
    only_watchlist: bool = False
    ntfy_server: str = "https://ntfy.sh"
    ntfy_topic: str = ""
    ntfy_token: str | None = None
    ntfy_priority: str = "default"
    request_topic: str = ""
    request_keyword: str = ""
    shops: list[dict] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    watch_exclude: list[str] = field(default_factory=list)
    max_watch_per_store: int = 20

    def on_list(self, name: str) -> bool:
        """Watchlist match at the start of a word ("egg" matches "eggs", not "veggie"),
        unless a watch_exclude word is present ("chicken soup", "orange juice")."""
        n = name.lower()
        if any(x in n for x in self.watch_exclude):
            return False
        return any(re.search(r"\b" + re.escape(w), n) for w in self.watchlist)


def load_config(path: Path) -> Config:
    if not path.exists():
        sys.exit(f"Config not found: {path}\nCopy config.example.toml to config.toml and edit it.")
    raw = tomllib.loads(path.read_text())
    flyers = raw.get("flyers", {})
    ntfy = raw.get("ntfy", {})
    listen = raw.get("listen", {})
    token = os.environ.get(ntfy.get("token_env", "NTFY_TOKEN")) or None
    if not token and ntfy.get("token_file"):
        tf = Path(os.path.expanduser(ntfy["token_file"]))
        if tf.exists():
            token = tf.read_text().strip() or None
    env = os.environ.get
    ntfy = {**ntfy, **{k: env(v) for k, v in (("server", "NTFY_SERVER"), ("topic", "NTFY_TOPIC")) if env(v)}}
    if env("NTFY_REQUEST_TOPIC"):
        listen = {**listen, "request_topic": env("NTFY_REQUEST_TOPIC")}
    return Config(
        postal_code=str(flyers.get("postal_code", "")).replace(" ", "").upper(),
        locale=flyers.get("locale", "en"),
        stores=list(flyers.get("stores", [])),
        watchlist=[w.lower() for w in flyers.get("watchlist", [])],
        max_deals_per_store=int(flyers.get("max_deals_per_store", 12)),
        only_watchlist=bool(flyers.get("only_watchlist", False)),
        ntfy_server=ntfy.get("server", "https://ntfy.sh").rstrip("/"),
        ntfy_topic=ntfy.get("topic", ""),
        ntfy_token=token,
        ntfy_priority=str(ntfy.get("priority", "default")),
        # one topic can carry both: only a message that is exactly the keyword triggers a scan
        request_topic=listen.get("request_topic") or ntfy.get("topic", ""),
        request_keyword=listen.get("keyword", "summary").lower().strip(),
        shops=list(raw.get("shops", [])),
        exclude=[w.lower() for w in flyers.get("exclude", [])],
        watch_exclude=[w.lower() for w in flyers.get("watch_exclude", [])],
        max_watch_per_store=int(flyers.get("max_watch_per_store", 20)),
    )


# ---------------------------------------------------------------- HTTP

def http_json(url: str, retries: int = 2) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == retries:
                raise RuntimeError(f"GET {url.split('?')[0]} failed: {e}") from e
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


# ---------------------------------------------------------------- Flipp source

class FlippSource:
    """Live Flipp API. Endpoints as used by open-source Flipp scrapers;
    Flipp does not publish or guarantee them, so they may change."""

    def __init__(self, locale: str):
        self.locale = locale
        self.sid = "".join(random.choice("0123456789") for _ in range(16))

    def flyers(self, postal_code: str) -> list[dict]:
        q = urllib.parse.urlencode({"locale": self.locale, "postal_code": postal_code, "sid": self.sid})
        data = http_json(f"{FLIPP_BASE}/data?{q}")
        return data.get("flyers", []) if isinstance(data, dict) else []

    def items(self, flyer_id: int | str) -> list[dict]:
        q = urllib.parse.urlencode({"locale": self.locale, "sid": self.sid})
        data = http_json(f"{FLIPP_BASE}/flyers/{flyer_id}/flyer_items?{q}")
        if isinstance(data, dict):  # tolerate either a bare list or a wrapped one
            data = data.get("items") or data.get("flyer_items") or []
        return data if isinstance(data, list) else []


class FixtureSource:
    """Reads flyers.json and items_<flyer_id>.json from a folder (for testing)."""

    def __init__(self, folder: Path):
        self.folder = folder

    def flyers(self, postal_code: str) -> list[dict]:
        data = json.loads((self.folder / "flyers.json").read_text())
        return data.get("flyers", data) if isinstance(data, dict) else data

    def items(self, flyer_id) -> list[dict]:
        p = self.folder / f"items_{flyer_id}.json"
        return json.loads(p.read_text()) if p.exists() else []


# ---------------------------------------------------------------- Shopify shops

def shopify_products(base: str, collection: str = "", max_pages: int = 8, fixtures: Path | None = None) -> list[dict]:
    """All products from a Shopify store's public products.json (paged, 250 per page)."""
    if fixtures:
        p = fixtures / f"shopify_{urllib.parse.urlparse(base).netloc}.json"
        return json.loads(p.read_text())["products"] if p.exists() else []
    path = f"/collections/{collection}/products.json" if collection else "/products.json"
    out = []
    for page in range(1, max_pages + 1):
        data = http_json(f"{base.rstrip('/')}{path}?limit=250&page={page}")
        batch = data.get("products", []) if isinstance(data, dict) else []
        out += batch
        if len(batch) < 250:
            break
    return out


def shopify_sales(products: list[dict]) -> list[tuple[str, str, float]]:
    """(name, price text, discount fraction) for in-stock variants priced below compare_at_price."""
    deals = []
    for prod in products:
        best = None
        for v in prod.get("variants", []):
            try:
                price, was = float(v.get("price") or 0), float(v.get("compare_at_price") or 0)
            except (TypeError, ValueError):
                continue
            if was > price > 0 and v.get("available", True):
                off = 1 - price / was
                if best is None or off > best[2]:
                    vt = v.get("title") or ""
                    name = prod.get("title", "") + ("" if vt in ("", "Default Title") else f" ({vt})")
                    best = (re.sub(r"\s+", " ", name.strip()), f"${price:.2f}, was ${was:.2f} ({off:.0%} off)", off)
        if best:
            deals.append(best)
    return sorted(deals, key=lambda d: d[2], reverse=True)


def woo_specials(base: str, category: str = "", fixtures: Path | None = None) -> list[tuple[str, str, float]]:
    """WooCommerce shops via the public Store API: items marked on sale, plus every
    in-stock item in a 'specials' category (which some shops use instead of sale prices)."""
    if fixtures:
        p = fixtures / f"woo_{urllib.parse.urlparse(base).netloc}.json"
        products = json.loads(p.read_text()) if p.exists() else []
    else:
        api = f"{base.rstrip('/')}/wp-json/wc/store/v1"
        products = list(http_json(f"{api}/products?on_sale=true&per_page=100") or [])
        if category:
            cats = http_json(f"{api}/products/categories?per_page=100") or []
            ids = [str(c["id"]) for c in cats if c.get("slug") == category]
            if ids:
                products += list(http_json(f"{api}/products?category={ids[0]}&per_page=100") or [])
    deals, seen = [], set()
    for prod in products:
        if prod.get("id") in seen or prod.get("is_in_stock") is False:
            continue
        seen.add(prod.get("id"))
        pr = prod.get("prices", {})
        unit = 10 ** int(pr.get("currency_minor_unit", 2))
        try:
            price, regular = int(pr.get("price") or 0) / unit, int(pr.get("regular_price") or 0) / unit
        except (TypeError, ValueError):
            continue
        name = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", prod.get("name", "")))).strip()
        if regular > price > 0:
            off = 1 - price / regular
            deals.append((name, f"${price:.2f}, was ${regular:.2f} ({off:.0%} off)", off))
        elif price > 0:
            deals.append((name, f"${price:.2f} (weekly special)", 0.0))
    return sorted(deals, key=lambda d: d[2], reverse=True)


def scan_shops(cfg: Config, fixtures: Path | None) -> list["StoreDeals"]:
    results = []
    for shop in cfg.shops:
        name, url = shop.get("name") or shop.get("url"), shop.get("url")
        if not url:
            continue
        try:
            if shop.get("type", "shopify") == "woocommerce":
                deals = woo_specials(url, shop.get("category", ""), fixtures=fixtures)
            else:
                deals = shopify_sales(shopify_products(url, shop.get("collection", ""), fixtures=fixtures))
        except Exception as e:
            print(f"{name}: could not read shop ({e})", file=sys.stderr)
            continue
        if not deals:
            continue
        hits = [(n, p) for n, p, _ in deals if cfg.on_list(n)][: cfg.max_watch_per_store]
        top = [] if cfg.only_watchlist else [
            (n, p) for n, p, _ in deals if not cfg.on_list(n)
        ][: cfg.max_deals_per_store]
        results.append(StoreDeals(name, "", hits, top, len(deals), header="Online specials, biggest discounts first"))
    return results


# ---------------------------------------------------------------- scanning

def is_grocery(flyer: dict) -> bool:
    cats = flyer.get("categories") or flyer.get("categories_csv") or ""
    if isinstance(cats, list):
        cats = ",".join(map(str, cats))
    return "grocer" in str(cats).lower()


def matches_store(merchant: str, wanted: list[str]) -> str | None:
    m = merchant.lower()
    for w in wanted:
        if w.lower() in m:
            return w
    return None


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_current(flyer: dict, now: datetime) -> bool:
    start, end = parse_date(flyer.get("valid_from")), parse_date(flyer.get("valid_to"))
    if end and end < now:
        return False
    if start and start > now:
        return False
    return True


def price_text(item: dict) -> str:
    pre = (item.get("pre_price_text") or "").strip()
    price = item.get("price") or item.get("current_price")
    post = (item.get("post_price_text") or "").strip()
    story = (item.get("sale_story") or "").strip()
    p = ""
    if price not in (None, "", 0, "0"):
        try:
            p = f"${float(price):.2f}"
        except (TypeError, ValueError):
            p = str(price)
    text = " ".join(x for x in (pre, p, post) if x)
    if story and story.lower() not in text.lower():
        text = f"{text} ({story})" if text else story
    return text


def item_name(item: dict) -> str:
    return re.sub(r"\s+", " ", (item.get("name") or item.get("display_name") or "").strip())


def deal_score(item: dict) -> float:
    """Rough ranking: items with a price and a sale story first."""
    s = 0.0
    if item.get("price") or item.get("current_price"):
        s += 1
    if item.get("sale_story"):
        s += 1
    return s


@dataclass
class StoreDeals:
    merchant: str
    valid_to: str
    watch_hits: list[tuple[str, str]]
    top: list[tuple[str, str]]
    total_items: int
    header: str = ""


def missing_stores(cfg: Config, results: list[StoreDeals]) -> list[str]:
    """Configured store names with no live flyer this run."""
    return [w for w in cfg.stores if not any(w.lower() in r.merchant.lower() for r in results)]


def scan(cfg: Config, source) -> list[StoreDeals]:
    now = datetime.now(timezone.utc)
    flyers = [f for f in source.flyers(cfg.postal_code) if is_current(f, now)]
    chosen: dict[str, dict] = {}  # one flyer per merchant: the grocery one, latest start
    for f in flyers:
        merchant = f.get("merchant") or f.get("merchant_name") or ""
        if cfg.stores and not matches_store(merchant, cfg.stores):
            continue
        if not cfg.stores and not is_grocery(f):
            continue
        prev = chosen.get(merchant)
        if prev is None or (is_grocery(f), f.get("valid_from", "")) > (is_grocery(prev), prev.get("valid_from", "")):
            chosen[merchant] = f

    results = []
    for merchant, f in sorted(chosen.items()):
        # keep only items whose own dates (when given) cover right now
        items = [i for i in source.items(f["id"]) if item_name(i) and is_current(i, now)
                 and (cfg.on_list(item_name(i)) or not any(x in item_name(i).lower() for x in cfg.exclude))]
        seen, deduped = set(), []
        for i in items:
            key = item_name(i).lower()
            if key not in seen:
                seen.add(key)
                deduped.append(i)
        hits = [(item_name(i), price_text(i)) for i in deduped
                if cfg.on_list(item_name(i))][: cfg.max_watch_per_store]
        top = [] if cfg.only_watchlist else [
            (item_name(i), price_text(i))
            for i in sorted(deduped, key=deal_score, reverse=True)
            if not cfg.on_list(item_name(i))
        ][: cfg.max_deals_per_store]
        end = parse_date(f.get("valid_to"))
        results.append(StoreDeals(merchant, end.strftime("%a %b %-d") if end else "?", hits, top, len(deduped)))
    return results + scan_shops(cfg, getattr(source, "folder", None))


def format_store(sd: StoreDeals) -> str:
    lines = [f"{sd.header}, {sd.total_items} on sale" if sd.header else f"Flyer valid until {sd.valid_to}, {sd.total_items} items"]
    if sd.watch_hits:
        lines.append("")
        lines.append("**On your list:**")
        lines += [f"- {n}: {p}" if p else f"- {n}" for n, p in sd.watch_hits]
    if sd.top:
        lines.append("")
        lines.append("**Top deals:**")
        lines += [f"- {n}: {p}" if p else f"- {n}" for n, p in sd.top]
    body = "\n".join(lines)
    if len(body.encode()) > NTFY_MAX_BYTES:
        body = body.encode()[: NTFY_MAX_BYTES - 20].decode(errors="ignore").rsplit("\n", 1)[0] + "\n…(trimmed)"
    return body


# ---------------------------------------------------------------- ntfy

def ntfy_publish(cfg: Config, title: str, body: str, tags: str = "shopping_cart", click: str | None = None):
    if not cfg.ntfy_topic:
        sys.exit("ntfy.topic is not set in config.toml")
    headers = {
        "Title": title.encode("utf-8").decode("latin-1", errors="ignore"),
        "Tags": tags,
        "Priority": cfg.ntfy_priority,
        "Markdown": "yes",
        "User-Agent": USER_AGENT,
    }
    if click:
        headers["Click"] = click
    if cfg.ntfy_token:
        headers["Authorization"] = f"Bearer {cfg.ntfy_token}"
    req = urllib.request.Request(f"{cfg.ntfy_server}/{cfg.ntfy_topic}", data=body.encode("utf-8"),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def send_results(cfg: Config, results: list[StoreDeals]):
    if not results:
        ntfy_publish(cfg, "Grocery flyers: nothing found",
                     f"No current flyers matched your stores for {cfg.postal_code}.", tags="warning")
        return
    hit_count = sum(len(r.watch_hits) for r in results)
    summary = f"{len(results)} stores" + (f", {hit_count} items from your list on sale" if cfg.watchlist else "")
    missing = missing_stores(cfg, results)
    if missing:
        summary += "\nNo live flyer found for: " + ", ".join(missing)
    ntfy_publish(cfg, SUMMARY_TITLE, summary)
    for r in results:
        ntfy_publish(cfg, r.merchant, format_store(r), tags="shopping_cart")
        time.sleep(0.5)


# ---------------------------------------------------------------- listen

def listen(cfg: Config, source_factory):
    if not cfg.request_topic:
        sys.exit("listen.request_topic is not set in config.toml")
    headers = {"User-Agent": USER_AGENT}
    if cfg.ntfy_token:
        headers["Authorization"] = f"Bearer {cfg.ntfy_token}"
    url = f"{cfg.ntfy_server}/{cfg.request_topic}/json"
    print(f"Listening on {url} for '{cfg.request_keyword}' …", flush=True)
    last_id = None  # after a dropped connection, pick up messages sent meanwhile
    while True:
        try:
            req = urllib.request.Request(url + (f"?since={last_id}" if last_id else ""), headers=headers)
            with urllib.request.urlopen(req, timeout=120) as resp:
                for raw in resp:
                    ev = json.loads(raw)
                    if ev.get("event") != "message":
                        continue
                    last_id = ev.get("id") or last_id
                    text = (ev.get("message") or "").lower()
                    if cfg.request_keyword and text.strip() != cfg.request_keyword:
                        continue
                    print(f"{datetime.now():%F %T} request received: {text!r}", flush=True)
                    try:
                        send_results(cfg, scan(cfg, source_factory()))
                    except Exception as e:  # report failures to the phone too
                        print(f"scan failed: {e}", file=sys.stderr, flush=True)
                        ntfy_publish(cfg, "Grocery flyers: scan failed", str(e)[:500], tags="warning")
        except Exception as e:
            print(f"connection lost ({e}); reconnecting in 10s", file=sys.stderr, flush=True)
            time.sleep(10)


# ---------------------------------------------------------------- poll (stateless, for schedulers)

SUMMARY_TITLE = "This week's grocery flyers"


def ntfy_recent(cfg: Config, topic: str, since: str) -> list[dict]:
    headers = {"User-Agent": USER_AGENT}
    if cfg.ntfy_token:
        headers["Authorization"] = f"Bearer {cfg.ntfy_token}"
    req = urllib.request.Request(f"{cfg.ntfy_server}/{topic}/json?poll=1&since={since}", headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return [ev for ev in map(json.loads, resp.read().decode().splitlines()) if ev.get("event") == "message"]


def poll(cfg: Config, source, window: str = "2h"):
    """Answer a request sent within `window` unless a summary was already sent after it.
    Needs no saved state: the deals topic itself records what was answered."""
    if not cfg.request_topic:
        sys.exit("listen.request_topic is not set in config.toml")
    requests = [ev for ev in ntfy_recent(cfg, cfg.request_topic, window)
                if not cfg.request_keyword or (ev.get("message") or "").strip().lower() == cfg.request_keyword]
    if not requests:
        print("No pending request.")
        return
    latest = max(ev["time"] for ev in requests)
    answered = [ev for ev in ntfy_recent(cfg, cfg.ntfy_topic, window)
                if ev.get("title", "").startswith("Grocery flyers") or ev.get("title") == SUMMARY_TITLE]
    if any(ev["time"] >= latest for ev in answered):
        print("Latest request already answered.")
        return
    print("Request found; scanning.")
    try:
        send_results(cfg, scan(cfg, source))
    except Exception as e:
        ntfy_publish(cfg, "Grocery flyers: scan failed", str(e)[:500], tags="warning")
        raise


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["stores", "scan", "listen", "poll", "test-ntfy"])
    ap.add_argument("--send", action="store_true", help="with scan: push results to ntfy")
    ap.add_argument("--config", type=Path, default=Path(__file__).with_name("config.toml"))
    ap.add_argument("--fixtures", type=Path, help="read saved JSON instead of calling Flipp")
    args = ap.parse_args()
    cfg = load_config(args.config)

    def source():
        return FixtureSource(args.fixtures) if args.fixtures else FlippSource(cfg.locale)

    if args.command == "stores":
        fl = source().flyers(cfg.postal_code)
        names = sorted({(f.get("merchant") or "?", is_grocery(f)) for f in fl})
        print(f"Flyers for {cfg.postal_code} (* = grocery category):")
        for name, groc in names:
            print(f"  {'*' if groc else ' '} {name}")
    elif args.command == "scan":
        results = scan(cfg, source())
        for r in results:
            print(f"\n=== {r.merchant} ===\n{format_store(r)}")
        missing = missing_stores(cfg, results)
        if missing:
            print("\nNo live flyer found for: " + ", ".join(missing))
        if not results:
            print("No current flyers matched. Run `flyerscan.py stores` to see store names.")
        if args.send:
            send_results(cfg, results)
            print(f"\nSent to {cfg.ntfy_server}/{cfg.ntfy_topic}")
    elif args.command == "test-ntfy":
        ntfy_publish(cfg, "flyerscan test", "If you can read this, ntfy is set up.", tags="white_check_mark")
        print("Test notification sent.")
    elif args.command == "poll":
        poll(cfg, source())
    elif args.command == "listen":
        listen(cfg, source)


if __name__ == "__main__":
    main()
