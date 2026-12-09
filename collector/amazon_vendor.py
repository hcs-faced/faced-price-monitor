"""Stock Amazon Vendor per ASIN (Amazon.it) tramite SP-API Reports.

Report GET_VENDOR_INVENTORY_REPORT (ruolo Brand Analytics, solo account Vendor):
unità vendibili e non vendibili nei magazzini Amazon e unità in ordini d'acquisto aperti,
per ASIN e per settimana (domenica–sabato).

Si attiva solo se c'è il refresh token dell'account Vendor (SPAPI_VENDOR_REFRESH_TOKEN):
è diverso da quello dell'account Seller usato per i prezzi.
"""
import gzip
import json
import os
import time
from datetime import date, datetime, timedelta, timezone

import requests

import db

ENDPOINT = "https://sellingpartnerapi-eu.amazon.com"
MARKETPLACE_IT = "APJ6JRA9NG5V4"
REPORT_TYPE = "GET_VENDOR_INVENTORY_REPORT"
_token = {"value": None, "exp": 0.0}


def enabled() -> bool:
    return all(os.environ.get(k) for k in ("SPAPI_CLIENT_ID", "SPAPI_CLIENT_SECRET", "SPAPI_VENDOR_REFRESH_TOKEN"))


def _access_token() -> str:
    if _token["value"] and time.time() < _token["exp"] - 60:
        return _token["value"]
    r = requests.post(
        "https://api.amazon.com/auth/o2/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": os.environ["SPAPI_VENDOR_REFRESH_TOKEN"],
            "client_id": os.environ["SPAPI_CLIENT_ID"],
            "client_secret": os.environ["SPAPI_CLIENT_SECRET"],
        },
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    _token.update(value=data["access_token"], exp=time.time() + int(data.get("expires_in", 3600)))
    return _token["value"]


def _call(method: str, path: str, **kw) -> dict:
    for attempt in range(5):
        r = requests.request(
            method, ENDPOINT + path,
            headers={"x-amz-access-token": _access_token(), "accept": "application/json",
                     "content-type": "application/json"},
            timeout=60, **kw,
        )
        if r.status_code == 429:  # troppe richieste: aspetta e riprova
            time.sleep(30 * (attempt + 1))
            continue
        if r.status_code >= 300:
            raise RuntimeError(f"SP-API {path}: {r.status_code} {r.text[:300]}")
        return r.json()
    raise RuntimeError(f"SP-API {path}: troppi tentativi (429)")


def last_full_week(today: date | None = None) -> tuple[date, date]:
    """Ultima settimana Amazon completa: da domenica a sabato."""
    today = today or datetime.now(timezone.utc).date()
    # sabato più recente strettamente prima di oggi
    days_since_sat = (today.weekday() - 5) % 7 or 7
    end = today - timedelta(days=days_since_sat)
    return end - timedelta(days=6), end


def _request_report(start: date, end: date, view: str) -> dict:
    body = {
        "reportType": REPORT_TYPE,
        "marketplaceIds": [MARKETPLACE_IT],
        "dataStartTime": f"{start.isoformat()}T00:00:00Z",
        "dataEndTime": f"{end.isoformat()}T23:59:59Z",
        "reportOptions": {"reportPeriod": "WEEK", "distributorView": view, "sellingProgram": "RETAIL"},
    }
    rep = _call("POST", "/reports/2021-06-30/reports", data=json.dumps(body))
    report_id = rep["reportId"]
    for _ in range(36):  # fino a ~12 minuti
        time.sleep(20)
        st = _call("GET", f"/reports/2021-06-30/reports/{report_id}")
        status = st.get("processingStatus")
        if status == "DONE":
            doc = _call("GET", f"/reports/2021-06-30/documents/{st['reportDocumentId']}")
            raw = requests.get(doc["url"], timeout=120).content
            if doc.get("compressionAlgorithm") == "GZIP":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))
        if status in ("CANCELLED", "FATAL"):
            # CANCELLED: nessun dato per il periodo (es. settimana non ancora pubblicata)
            raise RuntimeError(f"report {status}")
    raise RuntimeError("report non pronto dopo 12 minuti")


def _asin_rows(data: dict) -> list[dict]:
    """Le righe per ASIN stanno in una lista i cui elementi hanno il campo 'asin'."""
    for v in data.values():
        if isinstance(v, list) and v and isinstance(v[0], dict) and "asin" in v[0]:
            return v
    return []


def _int(v):
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


def collect(log: list) -> dict:
    account = os.environ.get("VENDOR_ACCOUNT", "HCS")
    start, end = last_full_week()
    done = db.select(
        "vendor_inventory",
        f"select=id&vendor_account=eq.{account}&period_end=eq.{end.isoformat()}&source=eq.api&limit=1",
    )
    if done:
        return {"vendor_week": end.isoformat(), "vendor_rows": 0, "vendor_note": "settimana già salvata"}
    asin_to_pid = {p["asin"]: p["id"] for p in db.select("products", "select=id,asin&asin=not.is.null")}
    total = 0
    for view in ("MANUFACTURING", "SOURCING"):
        try:
            data = _request_report(start, end, view)
        except Exception as e:  # noqa: BLE001
            log.append(f"Stock Vendor {view} {end}: {e}")
            continue
        rows = []
        for r in _asin_rows(data):
            asin = r.get("asin")
            if not asin:
                continue
            rows.append({
                "vendor_account": account,
                "distributor_view": view,
                "asin": asin,
                "product_id": asin_to_pid.get(asin),
                "period_start": (r.get("startDate") or start.isoformat())[:10],
                "period_end": (r.get("endDate") or end.isoformat())[:10],
                "sellable_units": _int(r.get("sellableOnHandInventoryUnits")),
                "unsellable_units": _int(r.get("unsellableOnHandInventoryUnits")),
                "open_po_units": _int(r.get("openPurchaseOrderUnits")),
                "source": "api",
                "imported_by": "raccolta automatica",
            })
        for i in range(0, len(rows), 200):
            db.insert("vendor_inventory", rows[i:i + 200],
                      upsert_on="vendor_account,distributor_view,asin,period_end")
        total += len(rows)
        log.append(f"Stock Vendor {view} settimana {start}–{end}: {len(rows)} ASIN")
    return {"vendor_week": end.isoformat(), "vendor_rows": total}
