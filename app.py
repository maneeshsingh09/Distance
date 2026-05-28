import hashlib
import io
import os
import re
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import pandas as pd
import requests
import streamlit as st

APP_TITLE = "Dynamic Duo Cleaner Mileage Calculator"
APP_SUBTITLE = "Google API verified job-to-job miles only — no home-to-first or last-to-home miles."


# -----------------------------
# Helpers: app security/secrets
# -----------------------------
def get_secret(name: str, default: str = "") -> str:
    """Read Streamlit secrets first, then environment variables."""
    try:
        if name in st.secrets:
            return str(st.secrets[name])
    except Exception:
        pass
    return os.environ.get(name, default)


def require_password_if_configured() -> bool:
    """Optional lightweight password gate so the public app cannot run up Google API bills."""
    app_password = get_secret("APP_PASSWORD", "").strip()
    if not app_password:
        return True

    if st.session_state.get("authenticated") is True:
        return True

    st.title(APP_TITLE)
    st.info("This app is password protected.")
    entered = st.text_input("App password", type="password")
    if st.button("Enter"):
        if entered == app_password:
            st.session_state["authenticated"] = True
            st.rerun()
        else:
            st.error("Wrong password.")
    return False


# -----------------------------
# Helpers: CSV parsing
# -----------------------------
def normalize_col(col: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(col).lower())


def find_column(columns: List[str], candidates: List[str]) -> Optional[str]:
    normalized = {normalize_col(c): c for c in columns}
    for cand in candidates:
        key = normalize_col(cand)
        if key in normalized:
            return normalized[key]
    # Fallback: contains match
    for col in columns:
        ncol = normalize_col(col)
        for cand in candidates:
            if normalize_col(cand) in ncol:
                return col
    return None


def read_bookingkoala_csv(uploaded_file) -> pd.DataFrame:
    """Read normal CSVs and BookingKoala CSVs where the real header may not be row 1."""
    raw = uploaded_file.getvalue()

    # Try normal CSV first.
    try:
        df = pd.read_csv(io.BytesIO(raw))
        if "Provider/team" in df.columns or any("provider" in normalize_col(c) for c in df.columns):
            return df
    except Exception:
        pass

    # If header is broken, find the line containing Date + Provider/team + Address.
    text = raw.decode("utf-8-sig", errors="replace")
    lines = text.splitlines()
    header_row = 0
    for i, line in enumerate(lines[:25]):
        low = line.lower()
        if "provider" in low and "address" in low and "date" in low:
            header_row = i
            break

    return pd.read_csv(io.StringIO("\n".join(lines[header_row:])))


def parse_provider_names(value) -> List[str]:
    """Convert '6460: Billy Taylor, 6569: Eduardo Lopez' into ['Billy Taylor', 'Eduardo Lopez']."""
    if pd.isna(value):
        return []
    text = str(value).strip()
    if not text:
        return []
    names = []
    for part in re.split(r"\s*,\s*", text):
        part = re.sub(r"^\s*\d+\s*:\s*", "", part).strip()
        if part:
            names.append(part)
    return names


def clean_address(address, default_suffix: str) -> str:
    if pd.isna(address):
        return ""
    addr = re.sub(r"\s+", " ", str(address)).strip().strip(",")
    if not addr:
        return ""
    suffix = default_suffix.strip().strip(",")
    if suffix and suffix.lower() not in addr.lower():
        addr = f"{addr}, {suffix}"
    return addr


def parse_datetime_series(series: pd.Series) -> pd.Series:
    # utc=True makes sorting stable even when the CSV includes timezone offsets like -05:00.
    return pd.to_datetime(series, errors="coerce", utc=True)


def build_expanded_jobs(df: pd.DataFrame, default_suffix: str) -> Tuple[pd.DataFrame, Dict[str, str]]:
    cols = list(df.columns)
    detected = {
        "date": find_column(cols, ["Date"]),
        "start": find_column(cols, ["Booking start date time", "Start date time", "Start time"]),
        "end": find_column(cols, ["Booking end date time", "End date time", "End time"]),
        "customer": find_column(cols, ["Full name", "Customer", "Customer name", "Name"]),
        "address": find_column(cols, ["Address", "Service address"]),
        "provider": find_column(cols, ["Provider/team", "Provider", "Team", "Cleaner"]),
        "booking_id": find_column(cols, ["Booking id", "Booking ID", "ID"]),
        "apt": find_column(cols, ["Apt", "Apartment", "Unit", "Suite"]),
    }

    missing = [k for k in ["date", "start", "end", "customer", "address", "provider"] if not detected[k]]
    if missing:
        raise ValueError(f"Missing required columns: {', '.join(missing)}. Detected columns: {list(df.columns)}")

    work = df.copy()
    work["_start_dt"] = parse_datetime_series(work[detected["start"]])
    work["_end_dt"] = parse_datetime_series(work[detected["end"]])
    work["_service_date"] = pd.to_datetime(work[detected["date"]], errors="coerce").dt.date
    work["_address_clean"] = work[detected["address"]].apply(lambda x: clean_address(x, default_suffix))

    expanded_rows = []
    for _, row in work.iterrows():
        provider_names = parse_provider_names(row[detected["provider"]])
        for cleaner in provider_names:
            expanded_rows.append(
                {
                    "cleaner": cleaner,
                    "service_date": row["_service_date"],
                    "start_dt": row["_start_dt"],
                    "end_dt": row["_end_dt"],
                    "customer": row.get(detected["customer"], ""),
                    "address": row["_address_clean"],
                    "booking_id": row.get(detected["booking_id"], "") if detected.get("booking_id") else "",
                    "original_provider_team": row.get(detected["provider"], ""),
                }
            )

    expanded = pd.DataFrame(expanded_rows)
    if expanded.empty:
        return expanded, detected

    expanded = expanded.dropna(subset=["service_date", "start_dt"])
    expanded = expanded[expanded["address"].astype(str).str.len() > 0]
    expanded = expanded.sort_values(["cleaner", "service_date", "start_dt", "end_dt", "customer"]).reset_index(drop=True)
    return expanded, detected


def build_travel_legs(expanded_jobs: pd.DataFrame, exclude_same_address: bool = True) -> pd.DataFrame:
    legs = []
    if expanded_jobs.empty:
        return pd.DataFrame()

    for (cleaner, service_date), group in expanded_jobs.groupby(["cleaner", "service_date"], dropna=False):
        group = group.sort_values(["start_dt", "end_dt", "customer"]).reset_index(drop=True)
        if len(group) < 2:
            continue
        for i in range(len(group) - 1):
            prev = group.iloc[i]
            nxt = group.iloc[i + 1]
            same_address = str(prev["address"]).strip().lower() == str(nxt["address"]).strip().lower()
            if exclude_same_address and same_address:
                continue
            overlap = bool(pd.notna(prev["end_dt"]) and pd.notna(nxt["start_dt"]) and prev["end_dt"] > nxt["start_dt"])
            gap_min = None
            if pd.notna(prev["end_dt"]) and pd.notna(nxt["start_dt"]):
                gap_min = round((nxt["start_dt"] - prev["end_dt"]).total_seconds() / 60, 1)

            legs.append(
                {
                    "cleaner": cleaner,
                    "service_date": str(service_date),
                    "from_customer": prev["customer"],
                    "from_address": prev["address"],
                    "from_booking_id": prev.get("booking_id", ""),
                    "from_start": prev["start_dt"],
                    "from_end": prev["end_dt"],
                    "to_customer": nxt["customer"],
                    "to_address": nxt["address"],
                    "to_booking_id": nxt.get("booking_id", ""),
                    "to_start": nxt["start_dt"],
                    "to_end": nxt["end_dt"],
                    "minutes_between_jobs": gap_min,
                    "overlap_warning": overlap,
                    "same_address_warning": same_address,
                }
            )
    return pd.DataFrame(legs)


# -----------------------------
# Google API distance calls
# -----------------------------
def route_cache_key(method: str, origin: str, destination: str) -> str:
    joined = f"{method}|{origin.strip().lower()}|{destination.strip().lower()}"
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


@st.cache_data(show_spinner=False, ttl=60 * 60 * 24 * 30)
def google_distance_matrix_distance(api_key: str, origin: str, destination: str) -> Dict:
    url = "https://maps.googleapis.com/maps/api/distancematrix/json"
    params = {
        "origins": origin,
        "destinations": destination,
        "mode": "driving",
        "units": "imperial",
        "key": api_key,
    }
    resp = requests.get(url, params=params, timeout=30)
    try:
        data = resp.json()
    except Exception:
        return {
            "ok": False,
            "status": f"HTTP_{resp.status_code}",
            "error": resp.text[:500],
            "distance_miles": None,
            "duration_minutes": None,
        }

    if resp.status_code != 200:
        return {"ok": False, "status": f"HTTP_{resp.status_code}", "error": str(data)[:500], "distance_miles": None, "duration_minutes": None}

    top_status = data.get("status")
    if top_status != "OK":
        return {"ok": False, "status": top_status, "error": data.get("error_message", str(data)[:500]), "distance_miles": None, "duration_minutes": None}

    try:
        element = data["rows"][0]["elements"][0]
        element_status = element.get("status")
        if element_status != "OK":
            return {"ok": False, "status": element_status, "error": str(element)[:500], "distance_miles": None, "duration_minutes": None}
        meters = float(element["distance"]["value"])
        seconds = float(element["duration"]["value"])
        return {
            "ok": True,
            "status": "OK",
            "error": "",
            "distance_miles": round(meters / 1609.344, 2),
            "duration_minutes": round(seconds / 60, 1),
            "google_distance_text": element.get("distance", {}).get("text", ""),
            "google_duration_text": element.get("duration", {}).get("text", ""),
        }
    except Exception as exc:
        return {"ok": False, "status": "PARSE_ERROR", "error": str(exc), "distance_miles": None, "duration_minutes": None}


@st.cache_data(show_spinner=False, ttl=60 * 60 * 24 * 30)
def google_routes_matrix_distance(api_key: str, origin: str, destination: str) -> Dict:
    url = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "originIndex,destinationIndex,status,condition,distanceMeters,duration",
    }
    payload = {
        "origins": [{"waypoint": {"address": origin}}],
        "destinations": [{"waypoint": {"address": destination}}],
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_UNAWARE",
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=30)
    try:
        data = resp.json()
    except Exception:
        return {"ok": False, "status": f"HTTP_{resp.status_code}", "error": resp.text[:500], "distance_miles": None, "duration_minutes": None}

    if resp.status_code != 200:
        return {"ok": False, "status": f"HTTP_{resp.status_code}", "error": str(data)[:500], "distance_miles": None, "duration_minutes": None}

    try:
        # ComputeRouteMatrix normally returns a list of elements.
        element = data[0] if isinstance(data, list) and data else data
        status = element.get("status", {})
        if isinstance(status, dict) and status.get("code") not in (None, 0):
            return {"ok": False, "status": status.get("message", "ROUTE_ERROR"), "error": str(status)[:500], "distance_miles": None, "duration_minutes": None}
        if element.get("condition") and element.get("condition") != "ROUTE_EXISTS":
            return {"ok": False, "status": element.get("condition"), "error": str(element)[:500], "distance_miles": None, "duration_minutes": None}

        meters = float(element.get("distanceMeters"))
        duration_raw = str(element.get("duration", "0s")).replace("s", "")
        seconds = float(duration_raw or 0)
        return {
            "ok": True,
            "status": "OK",
            "error": "",
            "distance_miles": round(meters / 1609.344, 2),
            "duration_minutes": round(seconds / 60, 1),
            "google_distance_text": f"{round(meters / 1609.344, 1)} mi",
            "google_duration_text": f"{round(seconds / 60)} mins",
        }
    except Exception as exc:
        return {"ok": False, "status": "PARSE_ERROR", "error": f"{exc} | Response: {str(data)[:500]}", "distance_miles": None, "duration_minutes": None}


def get_distance(api_key: str, method: str, origin: str, destination: str) -> Dict:
    if method.startswith("Routes API"):
        return google_routes_matrix_distance(api_key, origin, destination)
    return google_distance_matrix_distance(api_key, origin, destination)


# -----------------------------
# Reporting helpers
# -----------------------------
def calculate_distances_for_legs(
    legs: pd.DataFrame,
    api_key: str,
    method: str,
    api_pause_seconds: float,
) -> pd.DataFrame:
    if legs.empty:
        return legs

    out = legs.copy()
    for col in ["google_status", "google_error", "google_distance_miles", "google_duration_minutes", "google_distance_text", "google_duration_text"]:
        out[col] = None

    progress = st.progress(0)
    status_box = st.empty()
    total = len(out)

    for idx, row in out.iterrows():
        status_box.write(f"Checking Google distance {idx + 1} of {total}: {row['cleaner']} — {row['from_customer']} → {row['to_customer']}")
        result = get_distance(api_key, method, row["from_address"], row["to_address"])
        out.at[idx, "google_status"] = result.get("status")
        out.at[idx, "google_error"] = result.get("error")
        out.at[idx, "google_distance_miles"] = result.get("distance_miles")
        out.at[idx, "google_duration_minutes"] = result.get("duration_minutes")
        out.at[idx, "google_distance_text"] = result.get("google_distance_text", "")
        out.at[idx, "google_duration_text"] = result.get("google_duration_text", "")
        progress.progress((idx + 1) / total)
        if api_pause_seconds:
            time.sleep(api_pause_seconds)

    status_box.empty()
    return out


def build_totals(legs: pd.DataFrame, exclude_overlaps_from_payroll: bool) -> pd.DataFrame:
    if legs.empty:
        return pd.DataFrame(columns=["cleaner", "all_verified_miles", "payroll_safe_miles", "verified_legs", "failed_legs", "overlap_legs"])

    work = legs.copy()
    work["google_distance_miles"] = pd.to_numeric(work["google_distance_miles"], errors="coerce")
    work["verified"] = work["google_status"].eq("OK") & work["google_distance_miles"].notna()
    work["counted_in_payroll_total"] = work["verified"]
    if exclude_overlaps_from_payroll:
        work.loc[work["overlap_warning"].fillna(False), "counted_in_payroll_total"] = False

    grouped = []
    for cleaner, group in work.groupby("cleaner"):
        grouped.append(
            {
                "cleaner": cleaner,
                "all_verified_miles": round(group.loc[group["verified"], "google_distance_miles"].sum(), 2),
                "payroll_safe_miles": round(group.loc[group["counted_in_payroll_total"], "google_distance_miles"].sum(), 2),
                "verified_legs": int(group["verified"].sum()),
                "failed_legs": int((~group["verified"]).sum()),
                "overlap_legs": int(group["overlap_warning"].fillna(False).sum()),
            }
        )
    totals = pd.DataFrame(grouped).sort_values("payroll_safe_miles", ascending=False).reset_index(drop=True)
    return totals


def prepare_download_df(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in ["from_start", "from_end", "to_start", "to_end", "start_dt", "end_dt"]:
        if col in out.columns:
            out[col] = out[col].astype(str)
    return out


def csv_bytes(df: pd.DataFrame) -> bytes:
    return prepare_download_df(df).to_csv(index=False).encode("utf-8")


# -----------------------------
# Streamlit UI
# -----------------------------
st.set_page_config(page_title="Cleaner Mileage Calculator", page_icon="🚗", layout="wide")

if not require_password_if_configured():
    st.stop()

st.title(APP_TITLE)
st.caption(APP_SUBTITLE)

with st.sidebar:
    st.header("Settings")
    secret_key = get_secret("GOOGLE_MAPS_API_KEY", "").strip()
    api_key_input = st.text_input(
        "Google Maps API key",
        value="" if secret_key else "",
        type="password",
        help="Leave blank if you saved GOOGLE_MAPS_API_KEY in Streamlit secrets.",
    )
    api_key = api_key_input.strip() or secret_key

    method = st.selectbox(
        "Google distance source",
        [
            "Distance Matrix API (simple setup)",
            "Routes API Compute Route Matrix (newer)",
        ],
        index=0,
    )

    default_suffix = st.text_input("Address suffix if missing", value="USA")
    exclude_overlaps = st.checkbox("Exclude overlapping legs from payroll-safe totals", value=True)
    exclude_same_address = st.checkbox("Skip same-address consecutive jobs", value=True)
    api_pause_seconds = st.number_input("Pause between Google calls, seconds", min_value=0.0, max_value=3.0, value=0.05, step=0.05)

st.markdown(
    "Upload a BookingKoala CSV. The app expands team jobs into each cleaner, sorts each cleaner's jobs by day/time, then sends only consecutive same-day job-to-job legs to Google."
)

uploaded = st.file_uploader("Upload BookingKoala CSV", type=["csv"])

if uploaded is None:
    st.info("Upload your CSV to begin.")
    st.stop()

try:
    raw_df = read_bookingkoala_csv(uploaded)
    expanded_jobs, detected_cols = build_expanded_jobs(raw_df, default_suffix=default_suffix)
    legs = build_travel_legs(expanded_jobs, exclude_same_address=exclude_same_address)
except Exception as exc:
    st.error(f"Could not read this CSV: {exc}")
    st.stop()

col1, col2, col3 = st.columns(3)
col1.metric("Bookings in CSV", len(raw_df))
col2.metric("Expanded cleaner jobs", len(expanded_jobs))
col3.metric("Same-day job-to-job legs", len(legs))

with st.expander("Detected columns"):
    st.json(detected_cols)

with st.expander("Preview cleaner job order before Google calculation", expanded=False):
    st.dataframe(prepare_download_df(expanded_jobs), use_container_width=True)

if legs.empty:
    st.warning("No same-day job-to-job legs found. That means each cleaner had only one job per day, or consecutive jobs were at the same address and were skipped.")
    st.stop()

st.subheader("Legs that will be checked with Google")
st.dataframe(prepare_download_df(legs), use_container_width=True)

if not api_key:
    st.error("Add your Google Maps API key in the sidebar or Streamlit secrets before calculating.")
    st.stop()

if st.button("Calculate Google-verified miles", type="primary"):
    calculated_legs = calculate_distances_for_legs(legs, api_key, method, api_pause_seconds)
    totals = build_totals(calculated_legs, exclude_overlaps_from_payroll=exclude_overlaps)

    st.session_state["calculated_legs"] = calculated_legs
    st.session_state["totals"] = totals

if "calculated_legs" not in st.session_state:
    st.stop()

calculated_legs = st.session_state["calculated_legs"]
totals = st.session_state["totals"]

st.subheader("Cleaner totals")
st.dataframe(totals, use_container_width=True)

st.subheader("Leg-by-leg Google results")
st.dataframe(prepare_download_df(calculated_legs), use_container_width=True)

failed = calculated_legs[~calculated_legs["google_status"].eq("OK")]
overlaps = calculated_legs[calculated_legs["overlap_warning"].fillna(False)]

if not failed.empty:
    st.error("Some legs did not return OK from Google. They are not included in verified totals.")
    st.dataframe(prepare_download_df(failed[["cleaner", "service_date", "from_address", "to_address", "google_status", "google_error"]]), use_container_width=True)

if not overlaps.empty:
    st.warning("Some legs have overlapping BookingKoala times for the same cleaner. They are included in all verified miles but removed from payroll-safe miles if that sidebar option is checked.")
    st.dataframe(prepare_download_df(overlaps[["cleaner", "service_date", "from_customer", "to_customer", "from_end", "to_start", "google_distance_miles"]]), use_container_width=True)

c1, c2 = st.columns(2)
with c1:
    st.download_button(
        "Download cleaner totals CSV",
        data=csv_bytes(totals),
        file_name="cleaner_mileage_totals_google_verified.csv",
        mime="text/csv",
    )
with c2:
    st.download_button(
        "Download leg-by-leg CSV",
        data=csv_bytes(calculated_legs),
        file_name="cleaner_mileage_leg_by_leg_google_verified.csv",
        mime="text/csv",
    )

st.caption("Reminder: This app counts only consecutive same-day job-to-job legs for each cleaner. It does not count home-to-first-job or last-job-to-home miles.")
