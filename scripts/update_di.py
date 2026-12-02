#!/usr/bin/env python3
"""Fetch DI1F32 and rewrite di.json only when a newer quote is found.

ADVFN is tried first. Juros Futuros and Taxas do Tesouro follow. The quote with
the latest market timestamp wins, and an older print never replaces a newer
one. If every source fails, or none is newer than the 30/11/2026 18:25 ADVFN
close, that close is kept.
"""

import json
import math
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

OUT = Path(__file__).resolve().parents[1] / "di.json"
TICKER = "DI1F32"
BRT = ZoneInfo("America/Sao_Paulo")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BROWSER = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "max-age=0",
    "Upgrade-Insecure-Requests": "1",
    "Sec-CH-UA": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    "Sec-CH-UA-Mobile": "?0",
    "Sec-CH-UA-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
MONTHS = {
    "janeiro": 1,
    "fevereiro": 2,
    "março": 3,
    "marco": 3,
    "abril": 4,
    "maio": 5,
    "junho": 6,
    "julho": 7,
    "agosto": 8,
    "setembro": 9,
    "outubro": 10,
    "novembro": 11,
    "dezembro": 12,
}

SOURCES = (
    ("https://br.advfn.com/bolsa-de-valores/bmf/DI1F32/cotacao", "ADVFN", "advfn"),
    ("https://jurosfuturos.com/", "Juros Futuros", "curve"),
    ("https://taxasdotesouro.com/juros-futuros", "Taxas do Tesouro", "curve"),
)


def fetch(url, extra=None):
    headers = dict(BROWSER)
    if extra:
        headers.update(extra)
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        return response.read().decode("utf-8", "replace")


def parse_rate(text):
    cleaned = text.replace("%", "").replace("\xa0", "").strip()
    if not cleaned or cleaned in {"—", "-", "–"}:
        raise ValueError(f"taxa ausente: {text!r}")
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    value = float(cleaned)
    if not math.isfinite(value) or not 0 < value < 100:
        raise ValueError(f"taxa inválida: {text!r}")
    return round(value, 6)


def parse_contracts(text):
    cleaned = text.replace("\xa0", "").strip()
    if not cleaned or cleaned in {"—", "-", "–"}:
        return None
    if "," in cleaned:
        value = float(cleaned.replace(".", "").replace(",", "."))
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", cleaned):
        value = float(cleaned.replace(".", ""))
    else:
        value = float(cleaned)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"contratos inválidos: {text!r}")
    return int(round(value))


def iso_date(br_date):
    day, month, year = br_date.split("/")
    return f"{year}-{month}-{day}"


def br_date(iso):
    year, month, day = iso.split("-")
    return f"{day}/{month}/{year}"


def curve_row(html):
    match = re.search(r'<tr id="di-DI1F32"[\s\S]*?</tr>', html)
    if not match:
        match = re.search(r'<tr>\s*<td class="title">DI1F32</td>[\s\S]*?</tr>', html)
    if not match:
        raise ValueError("linha DI1F32 ausente")
    return match.group(0)


def cell(row, label):
    match = re.search(r'data-label="' + re.escape(label) + r'">([^<]*)', row)
    if not match:
        raise ValueError(f"coluna {label} ausente")
    return match.group(1).strip()


def curve_series(html):
    marker = "const diCurves="
    start = html.find(marker)
    if start < 0:
        raise ValueError("curvas ausentes")
    curves, _ = json.JSONDecoder().raw_decode(html[start + len(marker) :])
    if not isinstance(curves, dict):
        raise ValueError("curvas inválidas")
    series = []
    for day, points in curves.items():
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(day)) or not isinstance(points, list):
            continue
        for point in points:
            if not isinstance(point, dict) or point.get("ticker") != TICKER:
                continue
            rate = point.get("rate")
            if isinstance(rate, (int, float)) and math.isfinite(rate) and 0 < rate < 100:
                series.append((day, round(float(rate), 6)))
    series.sort()
    if not series:
        raise ValueError("série DI1F32 ausente")
    return series


def trade_date(html):
    match = re.search(r"Pregão de\s*<strong>\s*(\d{2}/\d{2}/\d{4})\s*</strong>", html)
    if match:
        return match.group(1), iso_date(match.group(1))
    reference = re.search(r'const diReference="(\d{4}-\d{2}-\d{2})"', html)
    if reference:
        return br_date(reference.group(1)), reference.group(1)
    raise ValueError("data do pregão ausente")


def previous_settlement(series, trade_iso):
    prior = [item for item in series if item[0] < trade_iso]
    if prior:
        return prior[-1]
    if len(series) >= 2:
        return series[-2]
    raise ValueError("ajuste anterior ausente")


def optional_cell(row, label):
    try:
        return cell(row, label)
    except ValueError:
        return None


def parse_curve_page(html, source):
    shown, trade_iso = trade_date(html)
    row = curve_row(html)
    last_text = optional_cell(row, "Última taxa negociada")
    last = parse_rate(last_text) if last_text else None
    previous_text = optional_cell(row, "Ajuste anterior")
    previous = parse_rate(previous_text) if previous_text else None
    if previous is None:
        ajuste_text = optional_cell(row, "Taxa de ajuste")
        ajuste = parse_rate(ajuste_text) if ajuste_text else None
        if ajuste is not None and last is not None and abs(ajuste - last) > 1e-6:
            previous = ajuste
    previous_day = None
    if last is None or previous is None:
        series = curve_series(html)
        if previous is None:
            previous_day, previous = previous_settlement(series, trade_iso)
        if last is None:
            same_day = [item for item in series if item[0] == trade_iso]
            last = same_day[-1][1] if same_day else None
    if last is None or previous is None:
        raise ValueError("última taxa ausente")
    volume = None
    for label in ("Contratos negociados", "Negócios"):
        text = optional_cell(row, label)
        if text:
            volume = parse_contracts(text)
            break
    # A session settlement has no clock. Stamp it at 18:30 so it ranks after
    # the same day's intraday prints and before the next morning.
    clock = None
    quoted_at = trade_iso + "T18:30:00-03:00"
    consulted = re.search(r"consulta às\s+(\d{2}):(\d{2})", html)
    if consulted:
        clock = consulted.group(1) + ":" + consulted.group(2)
        quoted_at = trade_iso + "T" + clock + ":00-03:00"
    return document(source, shown, trade_iso, previous_day, last, previous, volume, quoted_at, clock)


def signed_number(text):
    cleaned = text.replace("%", "").replace("\xa0", "").strip()
    sign = -1 if cleaned.startswith("-") else 1
    cleaned = cleaned.lstrip("+-")
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    value = sign * float(cleaned)
    if not math.isfinite(value):
        raise ValueError(f"número inválido: {text!r}")
    return value


def advfn_clock(html):
    match = re.search(
        r"Fechado\s+(\d{1,2})\s+([A-Za-zÀ-ÿ]+)\s+(\d{1,2}):(\d{2})\s*(AM|PM)?",
        html,
        re.I,
    )
    if not match:
        raise ValueError("horário ADVFN ausente")
    day = int(match.group(1))
    month_name = match.group(2).lower().replace("ç", "c")
    month = MONTHS.get(month_name)
    if not month:
        raise ValueError(f"mês ADVFN desconhecido: {match.group(2)}")
    hour = int(match.group(3))
    minute = int(match.group(4))
    meridiem = (match.group(5) or "").upper()
    if meridiem == "PM" and hour < 12:
        hour += 12
    elif meridiem == "AM" and hour == 12:
        hour = 0
    year = datetime.now(BRT).year
    stamp = datetime(year, month, day, hour, minute, tzinfo=BRT)
    if stamp - datetime.now(BRT) > timedelta(days=2):
        stamp = stamp.replace(year=year - 1)
    return stamp


def parse_advfn(html):
    if "Just a moment" in html or "cf-challenge" in html or "challenge-platform" in html or TICKER not in html:
        raise ValueError("página sem cotação")
    price = re.search(r'class="price-block[^"]*"[^>]*>\s*<span>\s*([\d.]+,\d+)\s*</span>', html)
    previous = re.search(r"Preço Anterior</div>\s*<div[^>]*>\s*([\d.]+,\d+)\s*</div>", html)
    change = re.search(
        r'class="change-block[^"]*"[^>]*>[\s\S]*?<span>\s*(-?[\d.]+,\d+)\s*</span>',
        html,
    )
    if not price:
        raise ValueError("último ADVFN ausente")
    last = parse_rate(price.group(1))
    if previous:
        prior = parse_rate(previous.group(1))
    elif change:
        prior = round(last - signed_number(change.group(1)), 6)
    else:
        raise ValueError("preço anterior ADVFN ausente")
    if not 0 < prior < 100:
        raise ValueError("preço anterior ADVFN inválido")
    stamp = advfn_clock(html)
    return document(
        "ADVFN",
        stamp.strftime("%d/%m/%Y"),
        stamp.strftime("%Y-%m-%d"),
        None,
        last,
        prior,
        None,
        stamp.isoformat(timespec="minutes"),
        stamp.strftime("%H:%M"),
    )


def change_bp(last, previous):
    value = (Decimal(str(last)) - Decimal(str(previous))) * Decimal(100)
    return float(value.quantize(Decimal("0.0001")))


def document(source, shown, trade_iso, previous_day, last, previous, volume, quoted_at, clock):
    return {
        "fetchedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "quotedAt": quoted_at,
        "source": source,
        "tradeDate": trade_iso,
        "date": shown,
        "time": clock,
        "previousDate": previous_day,
        "previousLabel": "Ajuste anterior",
        "fixed": False,
        "rows": [
            {
                "ticker": TICKER,
                "rate": last,
                "previous_rate": previous,
                "change_bp": change_bp(last, previous),
                "volume": volume,
            }
        ],
    }


def seed_quote():
    return document(
        "ADVFN",
        "30/11/2026",
        "2026-11-30",
        None,
        13.925,
        14.03,
        None,
        "2026-11-30T18:25:00-03:00",
        "18:25",
    )


def quote_key(doc):
    row = doc["rows"][0]
    volume = row.get("volume")
    return (
        doc.get("source"),
        doc.get("quotedAt") or doc.get("tradeDate") or doc.get("date"),
        round(float(row["rate"]), 6),
        round(float(row["previous_rate"]), 6),
        None if volume is None else int(volume),
    )


def quote_instant(doc):
    stamp = doc.get("quotedAt")
    if stamp:
        return datetime.fromisoformat(stamp)
    day = doc.get("tradeDate")
    if day:
        return datetime.fromisoformat(day + "T00:00:00-03:00")
    shown = doc.get("date")
    if shown and re.fullmatch(r"\d{2}/\d{2}/\d{4}", shown):
        iso = iso_date(shown)
        return datetime.fromisoformat(iso + "T00:00:00-03:00")
    return datetime.min.replace(tzinfo=BRT)


def read_quote():
    if not OUT.exists():
        return None
    return json.loads(OUT.read_text(encoding="utf-8"))


def collect():
    found = []
    for url, name, kind in SOURCES:
        try:
            extra = {"Referer": "https://br.advfn.com/"} if kind == "advfn" else None
            html = fetch(url, extra)
            quote = parse_advfn(html) if kind == "advfn" else parse_curve_page(html, name)
            found.append(quote)
            print(f"{name}: DI1F32 {quote['rows'][0]['rate']} {quote.get('quotedAt')}")
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, RuntimeError) as error:
            print(f"{name} falhou: {error}", file=sys.stderr)
    return found


def newest(quotes):
    valid = [quote for quote in quotes if quote]
    if not valid:
        return None
    return max(valid, key=quote_instant)


def main():
    current = None
    try:
        current = read_quote()
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        current = None
    found = collect()
    quote = newest([*found, seed_quote(), current])
    if quote is None:
        print("sem cotação; di.json permanece como está", file=sys.stderr)
        return 0
    if current is not None:
        try:
            if quote_key(current) == quote_key(quote):
                print("di.json unchanged")
                return 0
        except (KeyError, TypeError, ValueError):
            pass
    chosen = dict(quote)
    chosen["fetchedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    OUT.write_text(json.dumps(chosen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT} {chosen['source']} {chosen['quotedAt']} {chosen['rows'][0]['rate']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
