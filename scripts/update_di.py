#!/usr/bin/env python3
"""Fetch DI1F32 and rewrite di.json only when the quote changes.

Primary source is jurosfuturos.com. ADVFN and Taxas do Tesouro are fallbacks.
If every source fails, di.json is left untouched and the process exits 0.
"""

import json
import math
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "di.json"
TICKER = "DI1F32"
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SOURCES = (
    ("https://jurosfuturos.com/", "Juros Futuros", "curve"),
    ("https://br.advfn.com/bolsa-de-valores/bmf/DI1F32/cotacao", "ADVFN", "advfn"),
    ("https://taxasdotesouro.com/juros-futuros", "Taxas do Tesouro", "curve"),
)


def fetch(url):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
        },
    )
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


def parse_curve_page(html, source):
    shown, trade_iso = trade_date(html)
    row = curve_row(html)
    series = curve_series(html)
    last = None
    try:
        last = parse_rate(cell(row, "Última taxa negociada"))
    except ValueError:
        last = None
    ajuste = None
    try:
        ajuste = parse_rate(cell(row, "Taxa de ajuste"))
    except ValueError:
        ajuste = None
    if last is None:
        last = ajuste
    if last is None:
        same_day = [item for item in series if item[0] == trade_iso]
        last = same_day[-1][1] if same_day else None
    if last is None:
        raise ValueError("última taxa ausente")
    previous_day, previous = previous_settlement(series, trade_iso)
    volume = parse_contracts(cell(row, "Negócios"))
    return document(source, shown, trade_iso, previous_day, last, previous, volume)


def parse_advfn(html):
    if "Just a moment" in html or "cf-challenge" in html or TICKER not in html:
        raise ValueError("página sem cotação")

    def labeled(*labels):
        for label in labels:
            match = re.search(
                label + r"(?:(?!</t[dr]>).){0,80}?(\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d+,\d+|\d+\.\d+|\d+)",
                html,
                re.I | re.S,
            )
            if match:
                return match.group(1)
        return None

    last_text = labeled(r"Último", r"Ultimo", r"Last price", r"Last")
    previous_text = labeled(r"Ajuste anterior", r"Fechamento anterior", r"Previous close", r"Settlement")
    volume_text = labeled(r"Contratos", r"Volume", r"Negócios", r"Negocios")
    date_match = re.search(r"(\d{2}/\d{2}/\d{4})", html)
    if not last_text or not previous_text or not date_match:
        raise ValueError("cotação ADVFN incompleta")
    last = parse_rate(last_text)
    previous = parse_rate(previous_text)
    volume = parse_contracts(volume_text) if volume_text else None
    shown = date_match.group(1)
    return document("ADVFN", shown, iso_date(shown), None, last, previous, volume)


def document(source, shown, trade_iso, previous_day, last, previous, volume):
    return {
        "fetchedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source": source,
        "tradeDate": trade_iso,
        "date": shown,
        "previousDate": previous_day,
        "previousLabel": "Ajuste anterior",
        "fixed": False,
        "rows": [
            {
                "ticker": TICKER,
                "rate": last,
                "previous_rate": previous,
                "change_bp": round((last - previous) * 100, 4),
                "volume": volume,
            }
        ],
    }


def quote_key(doc):
    row = doc["rows"][0]
    volume = row.get("volume")
    return (
        doc.get("source"),
        doc.get("tradeDate") or doc.get("date"),
        round(float(row["rate"]), 6),
        round(float(row["previous_rate"]), 6),
        None if volume is None else int(volume),
    )


def read_quote():
    if not OUT.exists():
        return None
    return json.loads(OUT.read_text(encoding="utf-8"))


def collect():
    errors = []
    for url, name, kind in SOURCES:
        try:
            html = fetch(url)
            quote = parse_advfn(html) if kind == "advfn" else parse_curve_page(html, name)
            print(f"{name}: DI1F32 {quote['rows'][0]['rate']} pregão {quote['date']}")
            return quote
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, RuntimeError) as error:
            errors.append(f"{name}: {error}")
            print(f"{name} falhou: {error}", file=sys.stderr)
    print("todas as fontes falharam; di.json permanece como está", file=sys.stderr)
    for line in errors:
        print(line, file=sys.stderr)
    return None


def main():
    quote = collect()
    if quote is None:
        return 0
    current = None
    try:
        current = read_quote()
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        current = None
    if current is not None:
        try:
            if quote_key(current) == quote_key(quote):
                print("di.json unchanged")
                return 0
        except (KeyError, TypeError, ValueError):
            pass
    OUT.write_text(json.dumps(quote, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
