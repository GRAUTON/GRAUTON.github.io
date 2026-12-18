#!/usr/bin/env python3
"""Fetch Focus Selic and IPCA medians and rewrite focus.json only when newer.

Reads ExpectativasMercadoAnuais (Olinda) for baseCalculo 0 and the years
2027, 2028 and 2029. The latest complete survey date wins. An older bulletin
never replaces a newer one. If the API fails, the current file stays. A
missing or broken file is restored to the 11/12/2026 Focus release.
"""

import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import quote, urlencode

OUT = Path(__file__).resolve().parents[1] / "focus.json"
ENDPOINT = (
    "https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/odata/"
    "ExpectativasMercadoAnuais"
)
YEARS = (2027, 2028, 2029)
DATE = re.compile(r"\d{4}-\d{2}-\d{2}$")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def seed():
    return {
        "fetchedAt": "2026-12-11T11:30:00Z",
        "date": "2026-12-11",
        "source": "BCB · Boletim Focus",
        "baseCalculo": 0,
        "years": [
            {"year": 2027, "selic": 13.0, "ipca": 5.3188},
            {"year": 2028, "selic": 11.0, "ipca": 4.02},
            {"year": 2029, "selic": 10.5, "ipca": 4.0},
        ],
    }


def median(value):
    try:
        number = Decimal(str(value))
    except Exception:
        return None
    if not number.is_finite() or number <= 0 or number >= 100:
        return None
    quantized = number.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return float(json.loads(format(quantized, "f")))


def normalize(data):
    if not isinstance(data, dict):
        return None
    try:
        date = data.get("date")
        if not isinstance(date, str) or not DATE.fullmatch(date):
            return None
        if int(data.get("baseCalculo", -1)) != 0:
            return None
        rows = data.get("years")
        if not isinstance(rows, list):
            return None
        found = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            year = int(row.get("year"))
            if year not in YEARS or year in found:
                continue
            selic = median(row.get("selic"))
            ipca = median(row.get("ipca"))
            if selic is None or ipca is None:
                continue
            found[year] = {"year": year, "selic": selic, "ipca": ipca}
        if set(found) != set(YEARS):
            return None
        fetched = data.get("fetchedAt")
        if not isinstance(fetched, str) or not fetched:
            fetched = date + "T12:00:00Z"
        return {
            "fetchedAt": fetched,
            "date": date,
            "source": "BCB · Boletim Focus",
            "baseCalculo": 0,
            "years": [found[year] for year in YEARS],
        }
    except (TypeError, ValueError, ArithmeticError):
        return None


def endpoint():
    filt = (
        "baseCalculo eq 0 and (Indicador eq 'Selic' or Indicador eq 'IPCA') and ("
        + " or ".join(f"DataReferencia eq '{year}'" for year in YEARS)
        + ")"
    )
    # Olinda rejects '+' for spaces. quote() keeps them as %20.
    query = urlencode(
        {
            "$filter": filt,
            "$orderby": "Data desc,DataReferencia asc",
            "$top": str(len(YEARS) * 2 * 6),
            "$format": "json",
        },
        quote_via=quote,
    )
    return ENDPOINT + "?" + query


def parse_payload(payload):
    rows = payload.get("value") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    by_date = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            if int(row.get("baseCalculo", -1)) != 0:
                continue
            year = int(row.get("DataReferencia"))
        except (TypeError, ValueError):
            continue
        if row.get("IndicadorDetalhe") not in (None, ""):
            continue
        indicator = row.get("Indicador")
        if indicator not in ("Selic", "IPCA") or year not in YEARS:
            continue
        date = row.get("Data")
        if not isinstance(date, str) or not DATE.fullmatch(date):
            continue
        rate = median(row.get("Mediana"))
        if rate is None:
            continue
        by_date.setdefault(date, {}).setdefault((year, indicator), rate)
    for date in sorted(by_date, reverse=True):
        bucket = by_date[date]
        years = []
        for year in YEARS:
            selic = bucket.get((year, "Selic"))
            ipca = bucket.get((year, "IPCA"))
            if selic is None or ipca is None:
                years = []
                break
            years.append({"year": year, "selic": selic, "ipca": ipca})
        if not years:
            continue
        return normalize(
            {
                "date": date,
                "fetchedAt": now_utc(),
                "source": "BCB · Boletim Focus",
                "baseCalculo": 0,
                "years": years,
            }
        )
    return None


def fetch_focus():
    request = urllib.request.Request(
        endpoint(),
        headers={"User-Agent": UA, "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        payload = json.loads(response.read().decode("utf-8"))
    return parse_payload(payload)


def read_focus():
    if not OUT.exists():
        return None
    try:
        return normalize(json.loads(OUT.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None


def focus_key(doc):
    return (
        doc["date"],
        tuple((row["year"], row["selic"], row["ipca"]) for row in doc["years"]),
    )


def newest(docs):
    valid = [doc for doc in docs if doc]
    if not valid:
        return None
    return max(valid, key=lambda doc: (doc["date"], doc.get("fetchedAt") or ""))


def main():
    current = read_focus()
    found = None
    try:
        found = fetch_focus()
        if found:
            detail = " ".join(
                f"{row['year']} {row['selic']} {row['ipca']}" for row in found["years"]
            )
            print(f"Olinda {found['date']} {detail}")
        else:
            print("Olinda sem mediana completa", file=sys.stderr)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError, RuntimeError) as error:
        print(f"Olinda falhou: {error}", file=sys.stderr)
    chosen = newest([found, current, normalize(seed())])
    if chosen is None:
        print("sem projeção; focus.json permanece como está", file=sys.stderr)
        return 0
    if current is not None and chosen["date"] < current["date"]:
        print("focus.json mantido; boletim mais antigo ignorado")
        return 0
    if current is not None and focus_key(current) == focus_key(chosen):
        print("focus.json unchanged")
        return 0
    document = dict(chosen)
    document["years"] = [dict(row) for row in chosen["years"]]
    if found and focus_key(found) == focus_key(chosen):
        document["fetchedAt"] = now_utc()
    OUT.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT} {document['date']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
