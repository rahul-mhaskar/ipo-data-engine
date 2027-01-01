import json
import os
import re
import time
import urllib.parse
import requests
from datetime import datetime, timezone, timedelta
import firebase_admin
from firebase_admin import credentials, messaging

FILE_PATH = "ipos.json"
AUDIT_LOG_PATH = "data_health_audit.md"

UPSTOX_BASE_URL = "https://api.upstox.com/v2"
UPSTOX_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()

# Indian Standard Time (UTC+05:30)
IST = timezone(timedelta(hours=5, minutes=30))

# Optional manual overrides ONLY if auto-lookup misses a company
KNOWN_DOMAINS = {
    "parlepr": "parleproducts.com",
}

SEBI_REGISTRARS = [
    ("kfin", "KFin Technologies", "https://ipostatus.kfintech.com/"),
    ("link intime", "Link Intime / MUFG", "https://in.mpms.mufg.com/Initial_Offer/public-issues.html"),
    ("mufg", "Link Intime / MUFG", "https://in.mpms.mufg.com/Initial_Offer/public-issues.html"),
    ("bigshare", "Bigshare Services", "https://www.bigshareonline.com/ipo_allotment.html"),
    ("cameo", "Cameo Corporate Services", "https://ipo.cameoindia.com/"),
    ("maashitla", "Maashitla Securities", "https://maashitla.com/allotment-status/public-issues"),
    ("purva", "Purva Sharegistry", "https://www.purvashare.com/investor-service/ipo-query"),
    ("skyline", "Skyline Financial", "https://www.skylinerta.com/ipo.php"),
    ("integrated", "Integrated Registry", "https://ipostatus.integratedregistry.in/RegistrarsToSTAnew.aspx?OD=2"),
    ("mudra", "Mudra RTA Ventures", "https://www.mudrarta.com/ipo.php"),
    ("mas services", "MAS Services", "https://www.masserv.com/opt.asp"),
    ("accurate", "Accurate Securities", "https://accuratesecurities.com/ipo-details.html"),
    ("ankit", "Ankit Consultancy", "https://www.ankitonline.com/"),
    ("alankit", "Alankit Assignments", "https://www.alankit.com/"),
    ("abhipra", "Abhipra Capital", "https://www.abhipra.com/")
]

# ----------------- FIREBASE ADMIN INITIALIZATION -----------------
FIREBASE_CREDS_RAW = os.getenv("FIREBASE_SERVICE_ACCOUNT", "").strip()
FIREBASE_APP_INITIALIZED = False

if FIREBASE_CREDS_RAW:
    try:
        cred_dict = json.loads(FIREBASE_CREDS_RAW)
        cred = credentials.Certificate(cred_dict)
        firebase_admin.initialize_app(cred)
        FIREBASE_APP_INITIALIZED = True
        print(">>> [Firebase] Admin SDK initialized successfully.", flush=True)
    except Exception as e:
        print(f">>> [Firebase] Initialization notice: {e}", flush=True)


def send_push_notification(title: str, body: str, ipo_id: str, channel_type: str = "market_updates"):
    if not FIREBASE_APP_INITIALIZED:
        return
    try:
        message = messaging.Message(
            notification=messaging.Notification(
                title=title,
                body=body,
            ),
            data={
                "ipo_id": str(ipo_id),
                "channel_type": channel_type
            },
            topic="ipo_alerts"
        )
        response = messaging.send(message)
        print(f"      [FCM Push Sent] {title} -> Response: {response}", flush=True)
    except Exception as e:
        print(f"      [FCM Push Error] Failed to send '{title}': {e}", flush=True)


# ----------------- STRING, ID & DATE UTILITIES -----------------
def clean_num_or_none(val):
    if val is None or val == "":
        return None
    val_str = str(val).strip().replace(",", "")
    m = re.search(r"[-+]?\d*\.?\d+", val_str)
    return float(m.group(0)) if m else None


def clean_company_name(name: str) -> str:
    if not name:
        return ""
    s = name.replace("’", "").replace("'", "")
    s = re.sub(
        r"\b(IPO|SME|BSE|NSE|Ltd\.?|Limited|Pvt\.?|Private|Industries|Industry|Enterprises|Services|Home)\b",
        "",
        s,
        flags=re.IGNORECASE,
    )
    return re.sub(r"[^a-z0-9]", "", s.lower())


def make_stable_id(name: str, symbol: str = "") -> str:
    """Deterministic, order-independent ID so Android watchlists never shift."""
    sym = re.sub(r"[^a-z0-9]", "", str(symbol or "").lower())
    if sym:
        return sym
    norm = clean_company_name(name)
    return norm if norm else re.sub(r"[^a-z0-9]", "", name.lower())


# ----------------- AUTOMATIC LOGO RESOLVER -----------------
def auto_find_domain_and_logo(company_name: str) -> str | None:
    """Automatically looks up company domain & logo via Clearbit Autocomplete (no API key needed)."""
    if not company_name:
        return None
    query = urllib.parse.quote(company_name.strip())
    url = f"https://autocomplete.clearbit.com/v1/companies/suggest?query={query}"
    try:
        res = requests.get(url, timeout=5)
        if res.status_code == 200:
            data = res.json()
            if data and isinstance(data, list):
                first = data[0]
                if first.get("logo"):
                    return first["logo"]
                if first.get("domain"):
                    return f"https://www.google.com/s2/favicons?domain={first['domain']}&sz=128"
    except Exception:
        pass
    return None


def resolve_logo_url(item: dict, prev: dict, stable_id: str, company_name: str) -> str | None:
    """Resolves logoUrl via: cache -> Upstox field -> website -> KNOWN_DOMAINS -> auto lookup."""
    existing = prev.get("logoUrl")
    if existing and isinstance(existing, str) and existing.startswith("http"):
        return existing

    for key in ("logo_url", "logo", "company_logo", "icon_url"):
        val = item.get(key)
        if val and isinstance(val, str) and val.startswith("http"):
            return val

    website = item.get("website") or prev.get("website") or KNOWN_DOMAINS.get(stable_id, "")
    if website and isinstance(website, str):
        domain = re.sub(r"^https?://(www\.)?", "", website.strip()).split("/")[0].strip()
        if domain and "." in domain:
            return f"https://www.google.com/s2/favicons?domain={domain}&sz=128"

    # Automatic fallback lookup by company name
    return auto_find_domain_and_logo(company_name)


def calculate_demand_rating(sub_total: float, status: str) -> int:
    """Rules-based 1-5 star demand rating derived strictly from exchange subscription."""
    if status not in ("OPEN", "CLOSED") or sub_total <= 0:
        return 0
    if sub_total > 50:
        return 5
    if sub_total > 20:
        return 4
    if sub_total > 5:
        return 3
    if sub_total >= 1:
        return 2
    return 1


def match_registrar(raw_name: str, raw_url: str):
    """Fills missing registrar URL from known SEBI registrar directory."""
    if raw_url and raw_url.startswith("http"):
        return raw_name or "To Be Updated", raw_url
    lower_name = str(raw_name or "").lower()
    for key, display_name, url in SEBI_REGISTRARS:
        if key in lower_name:
            return raw_name or display_name, url
    return raw_name or "To Be Updated", raw_url or "https://www.sebi.gov.in"


def parse_date_or_none(date_str):
    if not date_str or str(date_str).strip() in ["--", "-", "", "N/A", "TBD", "TBA", "null", "None"]:
        return None
    cleaned = str(date_str).strip()
    now_ist = datetime.now(IST)
    current_year = now_ist.year

    # Formats WITH explicit year
    for fmt in (
        "%d-%b-%y", "%d-%b-%Y",
        "%d-%m-%y", "%d-%m-%Y",
        "%d/%m/%y", "%d/%m/%Y",
        "%d %b %Y", "%d %b %y",
        "%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"
    ):
        try:
            date_part = cleaned.split("T")[0] if "T" in cleaned else cleaned
            fmt_part = fmt.split("T")[0]
            return datetime.strptime(date_part, fmt_part).strftime("%Y-%m-%d")
        except ValueError:
            pass

    # Formats WITHOUT year (guard against Jan rollover, e.g. "28 Dec" -> Dec of previous year)
    for fmt in ("%d-%b", "%d-%m", "%d %b"):
        try:
            dt = datetime.strptime(cleaned, fmt).replace(year=current_year)
            if (dt.date() - now_ist.date()).days > 180:
                dt = dt.replace(year=current_year - 1)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass

    match = re.search(r"(\d{1,2})[-/ ]([A-Za-z]{3}|\d{1,2})[-/ ]?(\d{2,4})?", cleaned)
    if match:
        day, month_raw, yr = match.groups()
        yr_int = int(yr) if yr else current_year
        if yr and len(yr) == 2:
            yr_int = 2000 + int(yr)
        try:
            if month_raw.isdigit():
                dt = datetime.strptime(f"{int(day):02d}-{int(month_raw):02d}-{yr_int}", "%d-%m-%Y")
            else:
                dt = datetime.strptime(f"{int(day):02d}-{month_raw.capitalize()}-{yr_int}", "%d-%b-%Y")
            if not yr and (dt.date() - now_ist.date()).days > 180:
                dt = dt.replace(year=yr_int - 1)
            return dt.strftime("%Y-%m-%d")
        except Exception:
            return None

    return None


def determine_status(open_d, close_d, list_d, raw_status=None, listing_price=0.0):
    now_ist = datetime.now(IST)
    today = now_ist.date()

    try:
        o = datetime.strptime(open_d, "%Y-%m-%d").date() if open_d and open_d != "To Be Updated" else None
        c = datetime.strptime(close_d, "%Y-%m-%d").date() if close_d and close_d != "To Be Updated" else None
        l = datetime.strptime(list_d, "%Y-%m-%d").date() if list_d and list_d != "To Be Updated" else None

        if o and today < o:
            return "UPCOMING"

        if o and c:
            if o <= today < c:
                return "OPEN"
            elif today == c:
                return "OPEN" if now_ist.hour < 17 else "CLOSED"

        if l:
            if today < l:
                return "CLOSED"
            elif today == l:
                is_after_10am = (now_ist.hour > 10) or (now_ist.hour == 10 and now_ist.minute >= 0)
                return "LISTED" if (is_after_10am and listing_price > 0.0) else "CLOSED"
            elif today > l:
                return "LISTED"

        if c and today > c:
            return "CLOSED"
    except Exception:
        pass

    if raw_status and raw_status.upper() in ["OPEN", "CLOSED", "LISTED", "UPCOMING"]:
        return raw_status.upper()

    return "UPCOMING"


def validate_record(item: dict) -> bool:
    if item["issuePriceMin"] < 0 or item["issuePriceMax"] < 0:
        return False
    if item["issuePriceMin"] > item["issuePriceMax"] and item["issuePriceMax"] > 0:
        return False
    if item["lotSize"] < 0:
        return False
    return True


# ----------------- UPSTOX INGESTION -----------------
def try_fetch_upstox():
    if not UPSTOX_TOKEN:
        return None, "No token supplied in environment."

    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {UPSTOX_TOKEN}"
    }

    all_upstox_items = []
    queries = [{"status": "open"}, {"status": "upcoming"}, {"status": "closed"}, {"status": "listed"}]

    for q in queries:
        try:
            res = requests.get(f"{UPSTOX_BASE_URL}/ipos", headers=headers, params=q, timeout=6)
            if res.status_code == 200:
                all_upstox_items.extend(res.json().get("data", []))
            elif res.status_code in [401, 403]:
                return None, f"Upstox Auth Token Expired / Invalid (HTTP {res.status_code})."
        except Exception as e:
            print(f">>> Upstox query notice for {q}: {e}", flush=True)

    deduped = {}
    for it in all_upstox_items:
        iid = it.get("id") or it.get("symbol") or it.get("name")
        if iid and iid not in deduped:
            deduped[iid] = it

    upstox_list = list(deduped.values())
    print(f"      Enriching {len(upstox_list)} unique records via Upstox /ipos/{{id}}...", flush=True)

    for item in upstox_list:
        ipo_id = item.get("id")
        if not ipo_id:
            continue
        try:
            d_res = requests.get(f"{UPSTOX_BASE_URL}/ipos/{ipo_id}", headers=headers, timeout=5)
            if d_res.status_code == 200:
                details = d_res.json().get("data", {})
                if details:
                    item["lot_size"] = details.get("lot_size") or details.get("minimum_quantity") or item.get("lot_size")
                    item["issue_price_min"] = details.get("minimum_price") or item.get("minimum_price")
                    item["issue_price_max"] = details.get("maximum_price") or item.get("maximum_price")
                    item["rhp_url"] = details.get("rhp_url")
                    item["drhp_url"] = details.get("drhp_url")

                    # Capture logo / website fields if provided by Upstox
                    for lk in ("logo_url", "logo", "company_logo", "icon_url"):
                        if details.get(lk):
                            item[lk] = details.get(lk)
                    item["website"] = (
                        details.get("website")
                        or details.get("company_website")
                        or details.get("url")
                        or item.get("website")
                    )

                    raw_total_size = (
                        details.get("total_issue_size")
                        or details.get("issue_size")
                        or details.get("issue_size_in_crores")
                        or item.get("issue_size")
                    )
                    clean_size = clean_num_or_none(raw_total_size)
                    issue_size_cr = 0.0
                    if clean_size and clean_size > 0:
                        issue_size_cr = (
                            round(float(clean_size), 2)
                            if clean_size < 100000
                            else round(float(clean_size) / 10000000.0, 2)
                        )
                    item["issue_size_cr"] = issue_size_cr
                    item["listing_price"] = details.get("listing_price")

                    timeline = details.get("timeline") or {}
                    item["allotment_date"] = timeline.get("allotment_start_date") or timeline.get("allotment_date")
                    item["listing_date"] = timeline.get("listing_date")

                    raw_status_str = str(details.get("allotment_status") or timeline.get("allotment_status") or "").upper()
                    item["is_allotment_done"] = bool(
                        details.get("is_allotment_done") is True
                        or timeline.get("is_allotment_done") is True
                        or any(w in raw_status_str for w in ["ALLOTTED", "FINALIZED", "COMPLETED", "DECLARED", "SUCCESS"])
                    )

                    reg_info = details.get("registrar_info") or {}
                    item["registrar_name"] = reg_info.get("name")
                    item["registrar_url"] = reg_info.get("website")

                    # Subscription parsing
                    item["total_subscription"] = clean_num_or_none(details.get("total_subscription")) or 0.0
                    item["subscription_retail"] = clean_num_or_none(details.get("retail_subscription")) or 0.0
                    item["subscription_hni"] = clean_num_or_none(details.get("nii_subscription") or details.get("hni_subscription")) or 0.0
                    item["subscription_qib"] = clean_num_or_none(details.get("qib_subscription")) or 0.0

            time.sleep(0.05)
        except Exception as e:
            print(f"Error enriching item {ipo_id}: {e}", flush=True)

    return upstox_list, "OK"


# ----------------- MAIN PIPELINE ORCHESTRATOR -----------------
def run_pipeline():
    print(">>> [Phase 1/3] Initializing pipeline session...", flush=True)

    previous_cache = {}
    last_known_good = []
    if os.path.exists(FILE_PATH):
        try:
            with open(FILE_PATH, "r", encoding="utf-8") as f:
                last_known_good = json.load(f)
                for item in last_known_good:
                    k = clean_company_name(item.get("name", ""))
                    if k:
                        previous_cache[k] = item
        except Exception:
            pass

    print(">>> [Phase 2/3] Ingesting IPO pipeline data...", flush=True)
    final_dataset = []
    active_source = "CACHE_PRESERVED"
    upstox_data, status_msg = try_fetch_upstox()

    if upstox_data:
        active_source = "UPSTOX_OFFICIAL"
        seen_keys = set()

        for item in upstox_data:
            raw_name = item.get("name", "").strip()
            clean_name = re.sub(r"\b(IPO|SME|BSE|NSE|Ltd\.?|Limited)\b", "", raw_name, flags=re.IGNORECASE).strip()
            norm_key = clean_company_name(clean_name)
            if not norm_key or norm_key in seen_keys:
                continue
            seen_keys.add(norm_key)

            prev = previous_cache.get(norm_key, {})
            symbol = str(item.get("symbol") or prev.get("symbol") or re.sub(r"[^A-Za-z0-9]", "", clean_name)[:10].upper())
            stable_id = make_stable_id(clean_name, symbol)

            price_min = float(item.get("issue_price_min") or item.get("minimum_price") or prev.get("issuePriceMin", 0.0))
            price_max = float(item.get("issue_price_max") or item.get("maximum_price") or prev.get("issuePriceMax", 0.0))
            lot_size = int(clean_num_or_none(item.get("lot_size")) or prev.get("lotSize", 0))

            open_d = parse_date_or_none(item.get("bidding_start_date") or item.get("open_date")) or prev.get("openDate", "To Be Updated")
            close_d = parse_date_or_none(item.get("bidding_end_date") or item.get("close_date")) or prev.get("closeDate", "To Be Updated")
            allot_d = parse_date_or_none(item.get("allotment_date")) or prev.get("allotmentDate", "To Be Updated")
            list_d = parse_date_or_none(item.get("listing_date")) or prev.get("listingDate", "To Be Updated")
            listing_price = float(item.get("listing_price") or prev.get("listingPrice", 0.0))
            raw_status = (item.get("status") or prev.get("status") or "UPCOMING").upper()

            status = determine_status(
                open_d,
                close_d,
                list_d if list_d != "To Be Updated" else None,
                raw_status=raw_status,
                listing_price=listing_price,
            )

            sub_total = float(item.get("total_subscription") or prev.get("subscriptionTotal", 0.0))
            sub_retail = float(item.get("subscription_retail") or prev.get("subscriptionRetail", 0.0))
            sub_hni = float(item.get("subscription_hni") or prev.get("subscriptionHNI", 0.0))
            sub_qib = float(item.get("subscription_qib") or prev.get("subscriptionQIB", 0.0))

            reg_name, reg_url = match_registrar(
                item.get("registrar_name") or prev.get("registrarName", ""),
                item.get("registrar_url") or prev.get("registrarUrl", ""),
            )

            listing_gain_pct = (
                round(((listing_price - price_max) / price_max) * 100.0, 2)
                if (listing_price > 0.0 and price_max > 0.0)
                else float(prev.get("listingGainPercent", 0.0))
            )

            cand = {
                "id": stable_id,
                "name": clean_name,
                "symbol": symbol,
                "category": "SME" if str(item.get("issue_type", "")).lower() == "sme" else prev.get("category", "Mainboard"),
                "status": status,
                "logoUrl": resolve_logo_url(item, prev, stable_id, clean_name),
                "issueSizeCr": float(item.get("issue_size_cr") or prev.get("issueSizeCr", 0.0)),
                "issuePriceMin": price_min,
                "issuePriceMax": price_max,
                "lotSize": lot_size,
                "openDate": open_d,
                "closeDate": close_d,
                "allotmentDate": allot_d,
                "listingDate": list_d,
                # Backward-compatible empty GMP fields for older v1.0 clients
                "gmpAmount": 0.0,
                "gmpPercent": 0.0,
                "gmpHistory": [],
                # Rules-based demand rating from verified exchange subscription
                "demandRating": calculate_demand_rating(sub_total, status),
                "issueStructure": prev.get("issueStructure"),
                "leadManagers": prev.get("leadManagers", []),
                "anchorPortionCr": prev.get("anchorPortionCr", 0.0),
                "financials": prev.get("financials", []),
                "subscriptionTotal": sub_total,
                "subscriptionRetail": sub_retail,
                "subscriptionHNI": sub_hni,
                "subscriptionQIB": sub_qib,
                "listingPrice": listing_price,
                "listingGainPercent": listing_gain_pct,
                "registrarName": reg_name,
                "registrarUrl": reg_url,
                "isAllotmentDone": bool(item.get("is_allotment_done", False) or prev.get("isAllotmentDone", False)),
                "rhpPdfUrl": item.get("rhp_url") or prev.get("rhpPdfUrl", ""),
                "drhpPdfUrl": item.get("drhp_url") or prev.get("drhpPdfUrl", ""),
                "openNotified": bool(prev.get("openNotified", False)),
                "closeNotified": bool(prev.get("closeNotified", False))
            }
            if validate_record(cand):
                final_dataset.append(cand)

        # Preserve older records with stable IDs and refreshed statuses/ratings/logos
        for old in last_known_good:
            old_k = clean_company_name(old.get("name", ""))
            if old_k and old_k not in seen_keys:
                old_name = old.get("name", "")
                old_id = make_stable_id(old_name, old.get("symbol", ""))
                old["id"] = old_id
                old["logoUrl"] = resolve_logo_url(old, old, old_id, old_name)
                old["gmpAmount"] = 0.0
                old["gmpPercent"] = 0.0
                old["gmpHistory"] = []
                old["demandRating"] = calculate_demand_rating(
                    float(old.get("subscriptionTotal", 0.0)),
                    old.get("status", "UPCOMING"),
                )
                final_dataset.append(old)
    else:
        print(f"    Tier 1 Notice: {status_msg}. Preserving existing ipos.json with refreshed statuses/ratings.", flush=True)
        for old in last_known_good:
            old_name = old.get("name", "")
            old_id = make_stable_id(old_name, old.get("symbol", ""))
            old["id"] = old_id
            old["logoUrl"] = resolve_logo_url(old, old, old_id, old_name)
            old["status"] = determine_status(
                old.get("openDate"),
                old.get("closeDate"),
                old.get("listingDate") if old.get("listingDate") != "To Be Updated" else None,
                raw_status=old.get("status"),
                listing_price=float(old.get("listingPrice", 0.0)),
            )
            old["gmpAmount"] = 0.0
            old["gmpPercent"] = 0.0
            old["gmpHistory"] = []
            old["demandRating"] = calculate_demand_rating(
                float(old.get("subscriptionTotal", 0.0)),
                old.get("status", "UPCOMING"),
            )
            final_dataset.append(old)

    logos_count = sum(1 for r in final_dataset if r.get("logoUrl"))
    print(f">>> [Phase 3/3] Saving {len(final_dataset)} records ({logos_count} with logoUrl) to {FILE_PATH}...", flush=True)
    if not final_dataset:
        print("CRITICAL: Ingestion failed and no cache exists. Aborting write.", flush=True)
        return

    with open(FILE_PATH, "w", encoding="utf-8") as f:
        json.dump(final_dataset, f, indent=2, ensure_ascii=False)

    with open(AUDIT_LOG_PATH, "w", encoding="utf-8") as f:
        f.write("# IPO Pipeline Data Health Audit\n\n")
        f.write(f"**Last Sync (UTC):** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}\n\n")
        f.write(f"**Primary Active Source:** {active_source}\n")
        f.write(f"**Total Records Ingested:** {len(final_dataset)}\n")
        f.write(f"**Logos Resolved:** {logos_count}\n")
        f.write("**GMP Data:** Removed (SEBI advisory compliance)\n")

    print(f">>> Pipeline completed successfully via [{active_source}]. Processed {len(final_dataset)} records ({logos_count} with logos).", flush=True)


if __name__ == "__main__":
    run_pipeline()
