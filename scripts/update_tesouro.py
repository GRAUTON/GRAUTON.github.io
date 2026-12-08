#!/usr/bin/env python3
"""Fetch Prefixado 2032, IPCA+ 2040 and Selic into tesouro.json.

The two bonds come from the official Tesouro Direto list
(tesourodireto.com.br/o/c/rentabilidades/). Plain HTTP from a datacenter is
usually refused, so Chrome reads the same JSON when the direct request fails.
Tesouro em Foco and Tesouro Tracker fill a bond only when the official list
does not. An older quote never replaces a newer one already in tesouro.json.
If every source fails, the file is left untouched and the process exits 0.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

OUT = Path(__file__).resolve().parents[1] / "tesouro.json"
API = "https://api.tesouroemfoco.com/v1"
BRT = ZoneInfo("America/Sao_Paulo")
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BONDS = (
    ("prefixado", 2032, "https://tesourotracker.com/prefixado-2032/"),
    ("ipca-mais", 2040, "https://tesourotracker.com/ipca-2040/"),
)
OFFICIAL_NAMES = {
    ("prefixado", 2032): "Tesouro Prefixado 2032",
    ("ipca-mais", 2040): "Tesouro IPCA+ 2040",
}
OFFICIAL_URL = "https://www.tesourodireto.com.br/o/c/rentabilidades/?pageSize=100"
FETCHER = Path(__file__).resolve().parent / "fetch_tesouro_direto.mjs"


def fetch(url, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"User-Agent": UA, "Accept": "application/json,text/html"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        return response.read().decode("utf-8", "replace")


def br_number(text):
    cleaned = text.replace("R$", "").replace("\xa0", "").strip()
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    return round(float(cleaned), 4)


def rate_decimal(text):
    return round(br_number(text) / 100, 6)


def side(rate, price):
    return {"rate": rate, "price": price}


def quote(product_id, year, reference_date, fetched_at, buy_rate, buy_price, sell_rate, sell_price, source):
    return {
        "input": {"productId": product_id, "maturityYear": year},
        "found": True,
        "referenceDate": reference_date,
        "fetchedAt": fetched_at,
        "investorBuy": side(buy_rate, buy_price),
        "investorSell": side(sell_rate, sell_price),
        "source": source,
    }


def quote_time(item):
    stamp = item.get("fetchedAt") or ""
    if stamp:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return parsed.timestamp()
    day = item.get("referenceDate")
    if day:
        return datetime.fromisoformat(day + "T15:30:00-03:00").timestamp()
    return 0


def newer(current, candidate):
    if candidate is None:
        return current
    if current is None or quote_time(candidate) >= quote_time(current):
        return candidate
    return current


def em_foco_live():
    payload = {"queries": [{"productId": pid, "maturityYear": year} for pid, year, _ in BONDS]}
    body = json.loads(fetch(API + "/live-quotes/lookup", payload))
    found = {}
    now = datetime.now(BRT).isoformat(timespec="seconds")
    today = now[:10]
    for item in body.get("results") or []:
        if not item.get("found"):
            continue
        buy = item.get("investorBuy") or {}
        sell = item.get("investorSell") or {}
        product = item.get("input") or {}
        product_id = product.get("productId")
        year = product.get("maturityYear")
        if buy.get("rate") is None or buy.get("price") is None:
            continue
        found[(product_id, year)] = quote(
            product_id,
            year,
            item.get("referenceDate") or today,
            item.get("fetchedAt") or now,
            round(float(buy["rate"]), 6),
            round(float(buy["price"]), 2),
            round(float(sell["rate"]), 6) if sell.get("rate") is not None else None,
            round(float(sell["price"]), 2) if sell.get("price") is not None else None,
            "Tesouro em Foco",
        )
    return found


def em_foco_history():
    today = datetime.now(BRT).date()
    start = (today - timedelta(days=12)).isoformat()
    found = {}
    for product_id, year, _ in BONDS:
        body = json.loads(
            fetch(
                API + "/price-history/series",
                {"productId": product_id, "maturityYear": year, "from": start, "to": today.isoformat()},
            )
        )
        points = [point for point in body.get("points") or [] if point.get("referenceDate")]
        if not points:
            continue
        point = max(points, key=lambda item: item["referenceDate"])
        buy = point.get("investorBuy") or {}
        sell = point.get("investorSell") or {}
        if buy.get("rate") is None or buy.get("price") is None:
            continue
        day = point["referenceDate"]
        found[(product_id, year)] = quote(
            product_id,
            year,
            day,
            day + "T15:30:00-03:00",
            round(float(buy["rate"]), 6),
            round(float(buy["price"]), 2),
            round(float(sell["rate"]), 6) if sell.get("rate") is not None else None,
            round(float(sell["price"]), 2) if sell.get("price") is not None else None,
            "Tesouro em Foco",
        )
    return found


def strip_html(html):
    text = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "\n", text)
    return re.sub(r"[ \t\xa0]+", " ", text)


def tracker_quote(product_id, year, url):
    text = strip_html(fetch(url))
    buy = re.search(r"(\d+,\d+)%[\s\S]{0,120}?Taxa de resgate\s+(\d+,\d+)%", text)
    prices = re.search(
        r"Preço de compra\s+R\$\s*([\d.]+,\d+)[\s\S]{0,120}?Preço de resgate\s+R\$\s*([\d.]+,\d+)",
        text,
    )
    when = re.search(r"em (\d{2})/(\d{2})/(\d{4}) às (\d{2}):(\d{2})", text)
    if not buy or not prices or not when:
        raise ValueError("cotação sem taxa, preço ou horário")
    day, month, year_text, hour, minute = when.groups()
    reference = f"{year_text}-{month}-{day}"
    fetched = datetime(int(year_text), int(month), int(day), int(hour), int(minute), tzinfo=BRT).isoformat(
        timespec="seconds"
    )
    return quote(
        product_id,
        year,
        reference,
        fetched,
        rate_decimal(buy.group(1)),
        br_number(prices.group(1)),
        rate_decimal(buy.group(2)),
        br_number(prices.group(2)),
        "Tesouro Tracker",
    )


def load_selic():
    body = json.loads(fetch(API + "/indicators/selic-target"))
    today = datetime.now(BRT).date().isoformat()
    items = [
        item
        for item in body.get("items") or []
        if item.get("effectiveDate") and item["effectiveDate"] <= today and item.get("rate") is not None
    ]
    if not items:
        raise ValueError("Selic ausente")
    current = max(items, key=lambda item: item["effectiveDate"])
    return {
        "rate": str(current["rate"]),
        "decisionDate": current.get("decisionDate"),
        "effectiveDate": current["effectiveDate"],
    }


def read_current():
    if not OUT.exists():
        return None
    return json.loads(OUT.read_text(encoding="utf-8"))


def stored_quotes(document):
    found = {}
    for item in (document or {}).get("quotes") or []:
        product = item.get("input") or {}
        found[(product.get("productId"), product.get("maturityYear"))] = item
    return found


def market_key(document):
    rows = []
    for item in document.get("quotes") or []:
        product = item.get("input") or {}
        buy = item.get("investorBuy") or {}
        sell = item.get("investorSell") or {}
        rows.append(
            (
                product.get("productId"),
                product.get("maturityYear"),
                item.get("referenceDate"),
                item.get("fetchedAt"),
                item.get("source"),
                buy.get("rate"),
                buy.get("price"),
                sell.get("rate"),
                sell.get("price"),
            )
        )
    selic = document.get("selic") or {}
    return (tuple(rows), selic.get("effectiveDate"), selic.get("rate"))


def finite(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def normalize_stamp(stamp):
    if not isinstance(stamp, str) or not stamp:
        return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def reference_day(stamp):
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(BRT)
    return parsed.date().isoformat()


def parse_official(document):
    by_name = {}
    for item in document.get("items") or []:
        name = item.get("treasuryBondName")
        if isinstance(name, str) and name:
            by_name[name] = item
    found = {}
    for product_id, year, _url in BONDS:
        item = by_name.get(OFFICIAL_NAMES[(product_id, year)])
        if not item:
            continue
        buy_rate = finite(item.get("investmentProfitabilityFee"))
        sell_rate = finite(item.get("redemptionProfitabilityFee"))
        buy_price = finite(item.get("unitaryInvestmentValue"))
        sell_price = finite(item.get("unitaryRedemptionValue"))
        if None in (buy_rate, sell_rate, buy_price, sell_price):
            continue
        if not (0 < buy_rate < 100 and 0 < sell_rate < 100 and buy_price > 0 and sell_price > 0):
            continue
        fetched = normalize_stamp(item.get("dateModified") or item.get("dateCreated"))
        found[(product_id, year)] = quote(
            product_id,
            year,
            reference_day(fetched),
            fetched,
            round(buy_rate / 100, 6),
            round(buy_price, 2),
            round(sell_rate / 100, 6),
            round(sell_price, 2),
            "Tesouro Direto",
        )
    return found


def load_direct():
    request = urllib.request.Request(
        OFFICIAL_URL,
        headers={
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
            "Referer": "https://www.tesourodireto.com.br/",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status = response.status
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        print(f"oficial direto HTTP {error.code}")
        raise RuntimeError(f"HTTP {error.code}") from error
    print(f"oficial direto HTTP {status}")
    data = json.loads(body)
    if not isinstance(data, dict) or not data.get("items"):
        raise ValueError("resposta sem títulos")
    return data


def chrome_bin():
    for key in ("CHROME_BIN", "CHROME_PATH"):
        if os.environ.get(key):
            return os.environ[key]
    for name in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def load_chrome():
    binary = chrome_bin()
    if not binary:
        raise RuntimeError("Chrome ausente")
    env = os.environ.copy()
    env["CHROME_BIN"] = binary
    proc = subprocess.Popen(
        ["node", str(FETCHER)],
        cwd=str(FETCHER.parent),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env=env,
    )
    try:
        out, err = proc.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise TimeoutError("Chrome excedeu o tempo")
    if err.strip():
        print(err.strip(), file=sys.stderr)
    if proc.returncode != 0:
        detail = err.strip().splitlines()[-1] if err.strip() else "Chrome falhou"
        raise RuntimeError(detail)
    data = json.loads(out)
    if not isinstance(data, dict) or not data.get("items"):
        raise ValueError("Chrome sem títulos")
    print("oficial via Chrome")
    return data


def load_official():
    errors = []
    for name, loader in (("direto", load_direct), ("chrome", load_chrome)):
        try:
            return loader()
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, RuntimeError, OSError) as error:
            errors.append(f"{name}: {error}")
            print(f"oficial {name} falhou: {error}", file=sys.stderr)
    raise RuntimeError("; ".join(errors) or "oficial indisponível")


def main():
    errors = []
    official = {}
    try:
        official = parse_official(load_official())
        missing_names = [f"{pid} {year}" for pid, year, _url in BONDS if (pid, year) not in official]
        if missing_names:
            print("oficial incompleto: " + ", ".join(missing_names), file=sys.stderr)
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, RuntimeError, OSError) as error:
        errors.append(f"oficial: {error}")
        print(f"oficial falhou: {error}", file=sys.stderr)

    live = {}
    history = {}
    tracked = {}
    missing = [bond for bond in BONDS if (bond[0], bond[1]) not in official]
    if missing:
        try:
            live = em_foco_live()
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, RuntimeError) as error:
            errors.append(f"live: {error}")
            print(f"live falhou: {error}", file=sys.stderr)
        try:
            history = em_foco_history()
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, RuntimeError) as error:
            errors.append(f"histórico: {error}")
            print(f"histórico falhou: {error}", file=sys.stderr)
        for product_id, year, url in missing:
            try:
                tracked[(product_id, year)] = tracker_quote(product_id, year, url)
            except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, RuntimeError) as error:
                errors.append(f"{product_id}: {error}")
                print(f"{product_id} falhou: {error}", file=sys.stderr)

    current = None
    try:
        current = read_current()
    except (OSError, json.JSONDecodeError):
        current = None
    stored = stored_quotes(current)
    chosen = {}
    for product_id, year, _url in BONDS:
        key = (product_id, year)
        if key in official:
            previous = stored.get(key)
            if previous and previous.get("source") == "Tesouro Direto":
                chosen[key] = newer(previous, official[key])
            else:
                chosen[key] = official[key]
        else:
            chosen[key] = newer(newer(newer(stored.get(key), history.get(key)), tracked.get(key)), live.get(key))

    if any(chosen.get((pid, year)) is None for pid, year, _ in BONDS):
        print("fontes do Tesouro incompletas; tesouro.json permanece como está", file=sys.stderr)
        for line in errors:
            print(line, file=sys.stderr)
        return 0

    selic = None
    try:
        selic = load_selic()
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, RuntimeError) as error:
        print(f"Selic falhou: {error}", file=sys.stderr)
        selic = (current or {}).get("selic")
    if not selic:
        print("Selic ausente; tesouro.json permanece como está", file=sys.stderr)
        return 0

    document = {
        "fetchedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source": "Tesouro Direto",
        "selic": selic,
        "quotes": [chosen[(pid, year)] for pid, year, _ in BONDS],
    }
    if current is not None:
        try:
            if market_key(current) == market_key(document):
                print("tesouro.json unchanged")
                return 0
        except (KeyError, TypeError, ValueError):
            pass
    OUT.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for item in document["quotes"]:
        product = item["input"]
        print(
            f"{product['productId']} {product['maturityYear']} {item['investorBuy']['rate']} "
            f"{item['referenceDate']} {item['fetchedAt']} via {item['source']}"
        )
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
