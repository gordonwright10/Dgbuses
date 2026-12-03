#!/usr/bin/env python3
"""
Dumfries & Galloway GTFS Exporter (Standalone)

Converts DfT NaPTAN stop data (ATCO area 680 + served cross-border stops) and
Traveline National Dataset (TNDS) Scottish TransXChange timetables (S.zip)
into a standard GTFS .zip feed compatible with LocalGov Drupal's
`localgov_bus_data` module and standard GTFS consumers.

Zero third-party dependencies — uses Python 3 standard library only so it can
be run directly inside this repository or copied onto any council/CI server.

Usage examples:
  # Live download (requires Traveline TNDS FTP credentials in env):
  export TNDS_FTP_USER="your-tnds-username"
  export TNDS_FTP_PASS="your-tnds-password"
  python3 scripts/export_gtfs.py --output dg-gtfs.zip

  # Offline / local files:
  python3 scripts/export_gtfs.py \\
      --local-naptan stops.csv \\
      --local-tnds S.zip \\
      --output dg-gtfs.zip
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import ftplib
import hashlib
import io
import math
import os
import re
import socket
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

NAPTAN_URL_TEMPLATE = (
    "https://naptan.api.dft.gov.uk/v1/access-nodes"
    "?atcoAreaCodes={codes}&dataFormat=csv"
)
DEFAULT_ATCO_PREFIX = "680"
TNDS_FTP_HOST = "ftp.tnds.basemap.co.uk"
TNDS_ZIP_NAME = "S.zip"

FEED_PUBLISHER_NAME = "Dumfries & Galloway Bus GTFS (TNDS + NaPTAN)"
FEED_PUBLISHER_URL = "https://www.travelinescotland.com/"
DEFAULT_AGENCY_URL = "https://www.travelinescotland.com/"
DEFAULT_AGENCY_TIMEZONE = "Europe/London"
DEFAULT_AGENCY_LANG = "en"

BUS_STOP_TYPES = {
    "",
    "BCT",  # Bus/Coach/Tram on-street stop
    "BCS",  # Bus/Coach bay
    "BCQ",  # Variable bay
    "BCE",  # Bus/Coach station entrance
    "BST",  # Bus/Coach station access area
    "BCP",  # Bus/Coach stop point
    "MKD",  # Marked bus stop
    "CUS",  # Customary stop
    "HAR",  # Hail and ride
    "FLX",  # Flexible zone
}

TXC_MODE_TO_GTFS_ROUTE_TYPE = {
    "tram": "0",
    "metro": "1",
    "underground": "1",
    "rail": "2",
    "bus": "3",
    "coach": "3",
    "ferry": "4",
}

DAY_ORDER = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAY_TO_WEEKDAY_INT = {d: i for i, d in enumerate(DAY_ORDER)}

DAY_TAG_MAP = {
    "Monday": ["Mon"],
    "Tuesday": ["Tue"],
    "Wednesday": ["Wed"],
    "Thursday": ["Thu"],
    "Friday": ["Fri"],
    "Saturday": ["Sat"],
    "Sunday": ["Sun"],
    "MondayToFriday": ["Mon", "Tue", "Wed", "Thu", "Fri"],
    "MondayToSaturday": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
    "MondayToSunday": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
    "Weekend": ["Sat", "Sun"],
}
NOT_DAY_TAG_MAP = {
    "NotMonday": "Mon",
    "NotTuesday": "Tue",
    "NotWednesday": "Wed",
    "NotThursday": "Thu",
    "NotFriday": "Fri",
    "NotSaturday": "Sat",
    "NotSunday": "Sun",
}

DURATION_RE = re.compile(
    r"^-?P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$"
)
GTFS_TIME_RE = re.compile(r"^\d{2,}:\d{2}:\d{2}$")


def log(msg: str) -> None:
    print(f"[gtfs] {msg}", flush=True)


def stable_hash(value: str, length: int = 12) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:length]


def clean_id(text: str, fallback: str = "ID") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", text.strip()).strip("_")
    return cleaned or fallback


def parse_iso_duration(value: str | None) -> int:
    """Parse an ISO-8601 duration string (e.g. PT4M, PT1H15M, PT30S) into seconds."""
    if not value:
        return 0
    text = value.strip()
    match = DURATION_RE.match(text)
    if not match:
        return 0
    days = int(match.group(1) or 0)
    hours = int(match.group(2) or 0)
    minutes = int(match.group(3) or 0)
    seconds = int(round(float(match.group(4) or 0)))
    total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    return -total if text.startswith("-") else total


def parse_time_to_seconds(value: str | None, day_shift: int = 0) -> int | None:
    """Parse HH:MM:SS or HH:MM into seconds since midnight (plus optional day shift)."""
    if not value:
        return None
    parts = value.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(round(float(parts[2]))) if len(parts) > 2 else 0
    except ValueError:
        return None
    return (hours * 3600 + minutes * 60 + seconds) + (day_shift * 86400)


def format_gtfs_time(total_seconds: int) -> str:
    """Format seconds since midnight as GTFS HH:MM:SS (hours may exceed 23 for post-midnight trips)."""
    sec = max(0, int(total_seconds))
    hours = sec // 3600
    minutes = (sec % 3600) // 60
    seconds = sec % 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def parse_iso_date(value: str | None) -> dt.date | None:
    if not value:
        return None
    text = value.strip()[:10]
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


def format_gtfs_date(d: dt.date) -> str:
    return d.strftime("%Y%m%d")


def strip_namespaces(root: ET.Element) -> None:
    """Strip XML namespace URIs in-place from every element tag."""
    for elem in root.iter():
        if isinstance(elem.tag, str) and "}" in elem.tag:
            elem.tag = elem.tag.rsplit("}", 1)[1]


def child_text(elem: ET.Element | None, path: str) -> str:
    if elem is None:
        return ""
    node = elem.find(path)
    if node is None or node.text is None:
        return ""
    return " ".join(node.text.split())


def osgb36_to_wgs84(easting: float, northing: float) -> tuple[float, float] | None:
    """
    Convert Ordnance Survey National Grid (OSGB36 / EPSG:27700) Easting/Northing
    to WGS84 (latitude, longitude) using Airy 1830 inverse Transverse Mercator
    and 7-parameter Helmert datum transformation (accurate to ~3-5m across GB).
    """
    if not (0.0 <= easting <= 700000.0 and 0.0 <= northing <= 1300000.0):
        return None

    # Airy 1830 ellipsoid constants
    a = 6377563.396
    b = 6356256.909
    f0 = 0.9996012717
    lat0 = math.radians(49.0)
    lon0 = math.radians(-2.0)
    n0 = -100000.0
    e0 = 400000.0
    e2 = 1.0 - (b * b) / (a * a)
    n = (a - b) / (a + b)
    n2 = n * n
    n3 = n2 * n

    lat = lat0
    m = 0.0
    for _ in range(20):
        lat = (northing - n0 - m) / (a * f0) + lat
        ma = (1.0 + n + (5.0 / 4.0) * n2 + (5.0 / 4.0) * n3) * (lat - lat0)
        mb = (3.0 * n + 3.0 * n2 + (21.0 / 8.0) * n3) * math.sin(lat - lat0) * math.cos(lat + lat0)
        mc = ((15.0 / 8.0) * n2 + (15.0 / 8.0) * n3) * math.sin(2.0 * (lat - lat0)) * math.cos(2.0 * (lat + lat0))
        md = (35.0 / 24.0) * n3 * math.sin(3.0 * (lat - lat0)) * math.cos(3.0 * (lat + lat0))
        m = b * f0 * (ma - mb + mc - md)
        if abs(northing - n0 - m) < 1e-5:
            break

    sin_lat = math.sin(lat)
    cos_lat = math.cos(lat)
    tan_lat = math.tan(lat)
    tan2 = tan_lat * tan_lat
    tan4 = tan2 * tan2
    tan6 = tan4 * tan2
    sec_lat = 1.0 / cos_lat

    nu = a * f0 / math.sqrt(1.0 - e2 * sin_lat * sin_lat)
    rho = a * f0 * (1.0 - e2) / ((1.0 - e2 * sin_lat * sin_lat) ** 1.5)
    eta2 = nu / rho - 1.0

    vii = tan_lat / (2.0 * rho * nu)
    viii = (tan_lat / (24.0 * rho * nu**3)) * (5.0 + 3.0 * tan2 + eta2 - 9.0 * tan2 * eta2)
    ix = (tan_lat / (720.0 * rho * nu**5)) * (61.0 + 90.0 * tan2 + 45.0 * tan4)
    x = sec_lat / nu
    xi = (sec_lat / (6.0 * nu**3)) * (nu / rho + 2.0 * tan2)
    xii = (sec_lat / (120.0 * nu**5)) * (5.0 + 28.0 * tan2 + 24.0 * tan4)
    xiia = (sec_lat / (5040.0 * nu**7)) * (61.0 + 662.0 * tan2 + 1320.0 * tan4 + 720.0 * tan6)

    de = easting - e0
    phi_1 = lat - vii * de**2 + viii * de**4 - ix * de**6
    lam_1 = lon0 + x * de - xi * de**3 + xii * de**5 - xiia * de**7

    # OSGB36 (Airy 1830) geodetic -> Cartesian
    sin_p1 = math.sin(phi_1)
    cos_p1 = math.cos(phi_1)
    v1 = a / math.sqrt(1.0 - e2 * sin_p1 * sin_p1)
    x1 = v1 * cos_p1 * math.cos(lam_1)
    y1 = v1 * cos_p1 * math.sin(lam_1)
    z1 = (1.0 - e2) * v1 * sin_p1

    # 7-parameter Helmert transform (OSGB36 -> WGS84)
    tx, ty, tz = 446.448, -125.157, 542.060
    s = -20.4894e-6
    rx = math.radians(0.1502 / 3600.0)
    ry = math.radians(0.2470 / 3600.0)
    rz = math.radians(0.8421 / 3600.0)

    x2 = tx + (1.0 + s) * x1 - rz * y1 + ry * z1
    y2 = ty + rz * x1 + (1.0 + s) * y1 - rx * z1
    z2 = tz - ry * x1 + rx * y1 + (1.0 + s) * z1

    # Cartesian -> WGS84 geodetic
    a2 = 6378137.0
    b2 = 6356752.3141
    e2_2 = 1.0 - (b2 * b2) / (a2 * a2)
    p = math.hypot(x2, y2)
    phi_2 = math.atan2(z2, p * (1.0 - e2_2))
    for _ in range(10):
        sin_p2 = math.sin(phi_2)
        v2 = a2 / math.sqrt(1.0 - e2_2 * sin_p2 * sin_p2)
        phi_next = math.atan2(z2 + e2_2 * v2 * sin_p2, p)
        if abs(phi_next - phi_2) < 1e-11:
            phi_2 = phi_next
            break
        phi_2 = phi_next
    lam_2 = math.atan2(y2, x2)

    lat_deg = round(math.degrees(phi_2), 6)
    lon_deg = round(math.degrees(lam_2), 6)
    if not (49.0 <= lat_deg <= 62.0 and -10.0 <= lon_deg <= 3.0):
        return None
    return lat_deg, lon_deg


def parse_location_coords(loc_elem: ET.Element | None) -> tuple[float, float] | None:
    """Extract (lat, lon) in WGS84 from a TransXChange Location element."""
    if loc_elem is None:
        return None

    lat_str = child_text(loc_elem, "Latitude") or child_text(loc_elem, "Translation/Latitude")
    lon_str = child_text(loc_elem, "Longitude") or child_text(loc_elem, "Translation/Longitude")
    if lat_str and lon_str:
        try:
            lat = round(float(lat_str), 6)
            lon = round(float(lon_str), 6)
            if 49.0 <= lat <= 62.0 and -10.0 <= lon <= 3.0:
                return lat, lon
        except ValueError:
            pass

    east_str = child_text(loc_elem, "Easting") or child_text(loc_elem, "Translation/Easting")
    north_str = child_text(loc_elem, "Northing") or child_text(loc_elem, "Translation/Northing")
    if east_str and north_str:
        try:
            return osgb36_to_wgs84(float(east_str), float(north_str))
        except ValueError:
            pass

    return None


# ---------------------------------------------------------------------------
# Scottish & UK Bank Holiday Calendar Calculation
# ---------------------------------------------------------------------------


def easter_sunday(year: int) -> dt.date:
    """Meeus/Jones/Butcher Gregorian Easter Sunday algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return dt.date(year, month, day)


def _nth_monday(year: int, month: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    offset = (0 - first.weekday()) % 7
    return first + dt.timedelta(days=offset + (n - 1) * 7)


def _last_monday(year: int, month: int) -> dt.date:
    if month == 12:
        last = dt.date(year, 12, 31)
    else:
        last = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
    offset = (last.weekday() - 0) % 7
    return last - dt.timedelta(days=offset)


def _scottish_bank_holidays_for_year(year: int) -> dict[str, set[dt.date]]:
    """Compute concrete Scottish/UK bank holiday dates keyed by TransXChange tag name."""
    easter = easter_sunday(year)
    good_friday = easter - dt.timedelta(days=2)
    easter_monday = easter + dt.timedelta(days=1)
    may_day = _nth_monday(year, 5, 1)
    spring_bank = _last_monday(year, 5)
    summer_scot = _nth_monday(year, 8, 1)
    summer_ew = _last_monday(year, 8)

    # New Year & 2nd January Scotland with substitute weekday logic
    nyd = dt.date(year, 1, 1)
    jan2 = dt.date(year, 1, 2)
    nyd_dates = {nyd}
    jan2_dates = {jan2}
    disp_dates: set[dt.date] = set()
    if nyd.weekday() == 5:  # Sat Jan 1, Sun Jan 2 -> Mon Jan 3, Tue Jan 4
        disp_dates.update({dt.date(year, 1, 3), dt.date(year, 1, 4)})
    elif nyd.weekday() == 6:  # Sun Jan 1, Mon Jan 2 -> Tue Jan 3
        disp_dates.add(dt.date(year, 1, 3))
    elif jan2.weekday() == 5:  # Fri Jan 1, Sat Jan 2 -> Mon Jan 4
        disp_dates.add(dt.date(year, 1, 4))

    # Christmas Day & Boxing Day with substitute weekday logic
    xmas = dt.date(year, 12, 25)
    boxing = dt.date(year, 12, 26)
    xmas_dates = {xmas}
    boxing_dates = {boxing}
    if xmas.weekday() == 5:  # Sat Dec 25, Sun Dec 26 -> Mon Dec 27, Tue Dec 28
        disp_dates.update({dt.date(year, 12, 27), dt.date(year, 12, 28)})
    elif xmas.weekday() == 6:  # Sun Dec 25, Mon Dec 26 -> Tue Dec 27
        disp_dates.add(dt.date(year, 12, 27))
    elif boxing.weekday() == 5:  # Fri Dec 25, Sat Dec 26 -> Mon Dec 28
        disp_dates.add(dt.date(year, 12, 28))

    # St Andrew's Day (Nov 30, substitute Monday if Sat/Sun)
    st_andrew = dt.date(year, 11, 30)
    if st_andrew.weekday() == 5:
        st_andrew_sub = dt.date(year, 12, 2)
    elif st_andrew.weekday() == 6:
        st_andrew_sub = dt.date(year, 12, 1)
    else:
        st_andrew_sub = st_andrew

    holiday_mondays = {may_day, spring_bank, summer_scot}
    scottish_all = (
        nyd_dates
        | jan2_dates
        | {good_friday}
        | holiday_mondays
        | xmas_dates
        | boxing_dates
        | disp_dates
    )

    return {
        "NewYearsDay": nyd_dates,
        "Jan2ndScotland": jan2_dates,
        "GoodFriday": {good_friday},
        "EasterMonday": {easter_monday},
        "MayDay": {may_day},
        "SpringBank": {spring_bank},
        "LateSummerBankHolidayScotland": {summer_scot},
        "LateSummerBankHolidayNotScotland": {summer_ew},
        "StAndrewsDay": {st_andrew, st_andrew_sub},
        "ChristmasEve": {dt.date(year, 12, 24)},
        "ChristmasDay": xmas_dates,
        "BoxingDay": boxing_dates,
        "NewYearsEve": {dt.date(year, 12, 31)},
        "Christmas": xmas_dates | boxing_dates,
        "NewYear": nyd_dates | jan2_dates,
        "DisplacementHolidays": disp_dates,
        "ChristmasDayHoliday": xmas_dates | (disp_dates & {dt.date(year, 12, 27), dt.date(year, 12, 28)}),
        "BoxingDayHoliday": boxing_dates | (disp_dates & {dt.date(year, 12, 27), dt.date(year, 12, 28)}),
        "NewYearsDayHoliday": nyd_dates | (disp_dates & {dt.date(year, 1, 3), dt.date(year, 1, 4)}),
        "Jan2ndScotlandHoliday": jan2_dates | (disp_dates & {dt.date(year, 1, 3), dt.date(year, 1, 4)}),
        "HolidayMondays": holiday_mondays,
        "ScottishBankHolidays": scottish_all,
        "AllBankHolidays": scottish_all,
        "AllHolidaysExceptChristmas": scottish_all - xmas_dates - boxing_dates,
    }


def resolve_bank_holiday_dates(
    tags: list[str],
    start_date: dt.date,
    end_date: dt.date,
) -> set[dt.date]:
    if not tags:
        return set()
    matched: set[dt.date] = set()
    for year in range(start_date.year, end_date.year + 1):
        table = _scottish_bank_holidays_for_year(year)
        for tag in tags:
            for d in table.get(tag, set()):
                if start_date <= d <= end_date:
                    matched.add(d)
    return matched


# ---------------------------------------------------------------------------
# NaPTAN & TNDS Acquisition
# ---------------------------------------------------------------------------


def fetch_naptan_csv_bytes(atco_prefix: str, local_naptan: Path | None = None) -> bytes:
    if local_naptan is not None:
        log(f"Reading local NaPTAN CSV from {local_naptan}")
        return local_naptan.read_bytes()

    url = NAPTAN_URL_TEMPLATE.format(codes=atco_prefix)
    log(f"Downloading NaPTAN stops from {url}")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Dgbuses-GTFS-Exporter/1.0"},
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = resp.read()
    log(f"Downloaded NaPTAN CSV ({len(data) / 1024:.1f} KB)")
    return data


def parse_naptan_stops(csv_bytes: bytes) -> dict[str, dict[str, Any]]:
    """Parse NaPTAN CSV bytes into atcoCode -> stop dict with WGS84 coordinates."""
    text = csv_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("NaPTAN CSV has no header row")

    col_map = {name.strip().lower(): name for name in reader.fieldnames if name}

    def get_col(row: dict[str, str], *candidates: str) -> str:
        for cand in candidates:
            actual = col_map.get(cand.lower())
            if actual is not None:
                val = row.get(actual)
                if val is not None and val.strip():
                    return " ".join(val.split())
        return ""

    stops: dict[str, dict[str, Any]] = {}
    total_rows = 0
    skipped_inactive = 0
    skipped_type = 0
    skipped_coords = 0

    for row in reader:
        total_rows += 1
        atco = get_col(row, "ATCOCode", "AtcoCode")
        if not atco:
            continue

        status = get_col(row, "Status").lower()
        if status and status != "active":
            skipped_inactive += 1
            continue

        stop_type = get_col(row, "StopType").upper()
        if stop_type and stop_type not in BUS_STOP_TYPES:
            skipped_type += 1
            continue

        lat: float | None = None
        lon: float | None = None
        lat_str = get_col(row, "Latitude")
        lon_str = get_col(row, "Longitude")
        if lat_str and lon_str:
            try:
                cand_lat = round(float(lat_str), 6)
                cand_lon = round(float(lon_str), 6)
                if 49.0 <= cand_lat <= 62.0 and -10.0 <= cand_lon <= 3.0:
                    lat, lon = cand_lat, cand_lon
            except ValueError:
                pass

        if lat is None or lon is None:
            east_str = get_col(row, "Easting")
            north_str = get_col(row, "Northing")
            if east_str and north_str:
                try:
                    converted = osgb36_to_wgs84(float(east_str), float(north_str))
                    if converted is not None:
                        lat, lon = converted
                except ValueError:
                    pass

        if lat is None or lon is None:
            skipped_coords += 1
            continue

        name = get_col(row, "CommonName") or atco
        naptan_code = get_col(row, "NaptanCode", "Naptan")
        locality = get_col(row, "LocalityName", "ParentLocalityName", "Town", "Suburb")

        stops[atco] = {
            "stop_id": atco,
            "stop_code": naptan_code,
            "stop_name": name,
            "stop_lat": lat,
            "stop_lon": lon,
            "locality": locality,
        }

    log(
        f"Parsed NaPTAN: {total_rows} rows -> {len(stops)} active bus stops "
        f"(skipped: {skipped_inactive} inactive, {skipped_type} non-bus, {skipped_coords} bad coords)"
    )
    return stops


def _enable_tcp_keepalive(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, "TCP_KEEPIDLE"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
        if hasattr(socket, "TCP_KEEPINTVL"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 15)
        if hasattr(socket, "TCP_KEEPCNT"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 4)
    except OSError:
        pass


def _is_valid_tnds_zip(path: Path) -> bool:
    if not path.exists() or path.stat().st_size < 1_000_000:
        return False
    try:
        with zipfile.ZipFile(path, "r") as zf:
            xml_count = sum(1 for n in zf.namelist() if n.lower().endswith(".xml"))
            return xml_count > 100
    except zipfile.BadZipFile:
        return False


def download_tnds_zip(dest_path: Path, user: str, password: str, max_attempts: int = 3) -> Path:
    """Download Traveline TNDS S.zip using passive FTP with TCP keepalives and retry."""
    last_error: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            log(
                f"Connecting to TNDS FTP ({TNDS_FTP_HOST}) in passive mode "
                f"(attempt {attempt}/{max_attempts})..."
            )
            ftp = ftplib.FTP(TNDS_FTP_HOST, timeout=180)
            try:
                _enable_tcp_keepalive(ftp.sock)
                ftp.login(user=user, passwd=password)
                ftp.set_pasv(True)
                log(f"Downloading {TNDS_ZIP_NAME} -> {dest_path}")
                with open(dest_path, "wb") as out_f:
                    try:
                        ftp.retrbinary(f"RETR {TNDS_ZIP_NAME}", out_f.write, blocksize=65536)
                    except (TimeoutError, OSError, EOFError, ftplib.error_temp) as exc:
                        out_f.flush()
                        if _is_valid_tnds_zip(dest_path):
                            log(
                                f"Notice: FTP control channel timed out after transfer ({exc}), "
                                "but downloaded S.zip verified intact — continuing."
                            )
                        else:
                            raise
            finally:
                try:
                    ftp.close()
                except Exception:
                    pass

            if not _is_valid_tnds_zip(dest_path):
                raise RuntimeError("Downloaded S.zip failed zip integrity verification")

            size_mb = dest_path.stat().st_size / (1024 * 1024)
            log(f"Downloaded {TNDS_ZIP_NAME} ({size_mb:.1f} MB)")
            return dest_path
        except Exception as exc:
            last_error = exc
            log(f"Warning: TNDS FTP download attempt {attempt}/{max_attempts} failed: {exc}")
            if dest_path.exists():
                dest_path.unlink(missing_ok=True)
            if attempt < max_attempts:
                time.sleep(5 * attempt)

    raise RuntimeError(f"Failed to download {TNDS_ZIP_NAME} after {max_attempts} attempts: {last_error}")


def enrich_cross_border_stops_from_naptan(
    stops_map: dict[str, dict[str, Any]],
    referenced_stop_ids: set[str],
    atco_prefix: str,
) -> int:
    """Fetch NaPTAN metadata for neighbouring ATCO areas for served cross-border stops."""
    missing_ids = {s for s in referenced_stop_ids if s not in stops_map}
    if not missing_ids:
        return 0

    area_codes = sorted(
        {
            s[:3]
            for s in missing_ids
            if len(s) >= 3 and s[:3].isdigit() and s[:3] != atco_prefix
        }
    )
    if not area_codes:
        return 0

    added = 0
    # Batch in chunks of 15 area codes to stay well within query-string limits
    for start in range(0, len(area_codes), 15):
        batch = area_codes[start : start + 15]
        codes_param = ",".join(batch)
        url = NAPTAN_URL_TEMPLATE.format(codes=codes_param)
        log(f"Enriching cross-border stops from NaPTAN (ATCO areas: {codes_param})...")
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Dgbuses-GTFS-Exporter/1.0"},
            )
            with urllib.request.urlopen(req, timeout=90) as resp:
                csv_bytes = resp.read()
            neighbour_stops = parse_naptan_stops(csv_bytes)
        except Exception as exc:
            log(f"Warning: cross-border NaPTAN enrichment skipped for {codes_param} ({exc})")
            continue

        for s_id in missing_ids:
            if s_id in neighbour_stops and s_id not in stops_map:
                stops_map[s_id] = neighbour_stops[s_id]
                added += 1

    log(f"Enriched {added} cross-border stops from NaPTAN")
    return added


# ---------------------------------------------------------------------------
# TransXChange Parsing for GTFS
# ---------------------------------------------------------------------------


def _parse_date_ranges(parent: ET.Element | None) -> list[tuple[dt.date, dt.date]]:
    if parent is None:
        return []
    ranges: list[tuple[dt.date, dt.date]] = []
    for dr in parent.findall("DateRange"):
        s = parse_iso_date(child_text(dr, "StartDate"))
        e = parse_iso_date(child_text(dr, "EndDate")) or s
        if s is not None and e is not None and e >= s:
            ranges.append((s, e))
    return ranges


def _expand_ranges(
    ranges: list[tuple[dt.date, dt.date]],
    win_start: dt.date,
    win_end: dt.date,
) -> set[dt.date]:
    dates: set[dt.date] = set()
    for s, e in ranges:
        cur = max(s, win_start)
        end = min(e, win_end)
        while cur <= end:
            dates.add(cur)
            cur += dt.timedelta(days=1)
    return dates


def _parse_serviced_organisations(root: ET.Element) -> dict[str, dict[str, list[tuple[dt.date, dt.date]]]]:
    orgs: dict[str, dict[str, list[tuple[dt.date, dt.date]]]] = {}
    for so in root.findall(".//ServicedOrganisations/ServicedOrganisation"):
        code = child_text(so, "OrganisationCode")
        if not code:
            continue
        working = _parse_date_ranges(so.find("WorkingDays"))
        holidays = _parse_date_ranges(so.find("Holidays"))
        orgs[code] = {"working": working, "holidays": holidays}
    return orgs


def _parse_txc_operating_profile(
    op_elem: ET.Element | None,
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse TransXChange OperatingProfile preserving full day/date exception details."""
    result: dict[str, Any] = (
        {
            "days": list(base["days"]),
            "so_op_working": list(base["so_op_working"]),
            "so_op_holidays": list(base["so_op_holidays"]),
            "so_non_op_working": list(base["so_non_op_working"]),
            "so_non_op_holidays": list(base["so_non_op_holidays"]),
            "special_op_ranges": list(base["special_op_ranges"]),
            "special_non_op_ranges": list(base["special_non_op_ranges"]),
            "bh_op_tags": list(base["bh_op_tags"]),
            "bh_non_op_tags": list(base["bh_non_op_tags"]),
        }
        if base is not None
        else {
            "days": [],
            "so_op_working": [],
            "so_op_holidays": [],
            "so_non_op_working": [],
            "so_non_op_holidays": [],
            "special_op_ranges": [],
            "special_non_op_ranges": [],
            "bh_op_tags": [],
            "bh_non_op_tags": [],
        }
    )

    if op_elem is None:
        return result

    # 1. RegularDayType / DaysOfWeek
    days_elem = op_elem.find("RegularDayType/DaysOfWeek")
    if days_elem is not None:
        active: set[str] = set()
        excluded: set[str] = set()
        for child in days_elem:
            if child.tag in DAY_TAG_MAP:
                active.update(DAY_TAG_MAP[child.tag])
            elif child.tag in NOT_DAY_TAG_MAP:
                excluded.add(NOT_DAY_TAG_MAP[child.tag])
        if excluded and not active:
            active = set(DAY_ORDER) - excluded
        else:
            active -= excluded
        result["days"] = [d for d in DAY_ORDER if d in active]

    # 2. ServicedOrganisationDayType
    so_elem = op_elem.find("ServicedOrganisationDayType")
    if so_elem is not None:
        # Override inherited serviced-organisation rules when explicitly declared on child
        result["so_op_working"] = [
            ref.text.strip()
            for ref in so_elem.findall("DaysOfOperation/WorkingDays/ServicedOrganisationRef")
            if ref.text and ref.text.strip()
        ]
        result["so_op_holidays"] = [
            ref.text.strip()
            for ref in so_elem.findall("DaysOfOperation/Holidays/ServicedOrganisationRef")
            if ref.text and ref.text.strip()
        ]
        result["so_non_op_working"] = [
            ref.text.strip()
            for ref in so_elem.findall("DaysOfNonOperation/WorkingDays/ServicedOrganisationRef")
            if ref.text and ref.text.strip()
        ]
        result["so_non_op_holidays"] = [
            ref.text.strip()
            for ref in so_elem.findall("DaysOfNonOperation/Holidays/ServicedOrganisationRef")
            if ref.text and ref.text.strip()
        ]

    # 3. SpecialDaysOperation
    sdo_elem = op_elem.find("SpecialDaysOperation")
    if sdo_elem is not None:
        op_ranges = _parse_date_ranges(sdo_elem.find("DaysOfOperation"))
        non_op_ranges = _parse_date_ranges(sdo_elem.find("DaysOfNonOperation"))
        if op_ranges:
            result["special_op_ranges"] = op_ranges
        if non_op_ranges:
            result["special_non_op_ranges"] = non_op_ranges

    # 4. BankHolidayOperation
    bh_elem = op_elem.find("BankHolidayOperation")
    if bh_elem is not None:
        non_op = bh_elem.find("DaysOfNonOperation")
        yes_op = bh_elem.find("DaysOfOperation")
        if non_op is not None:
            result["bh_non_op_tags"] = [c.tag for c in non_op if isinstance(c.tag, str)]
        if yes_op is not None:
            result["bh_op_tags"] = [c.tag for c in yes_op if isinstance(c.tag, str)]

    return result


def compute_calendar_spec(
    profile: dict[str, Any],
    serviced_orgs: dict[str, dict[str, list[tuple[dt.date, dt.date]]]],
    raw_start: dt.date | None,
    raw_end: dt.date | None,
    reference_date: dt.date,
    max_horizon_days: int,
    include_expired: bool,
) -> dict[str, Any] | None:
    """
    Resolve a TransXChange OperatingProfile + OperatingPeriod into a GTFS
    calendar.txt row plus concrete calendar_dates.txt exceptions.
    """
    horizon_end = reference_date + dt.timedelta(days=max_horizon_days)

    if raw_end is not None and not include_expired and raw_end < reference_date:
        return None

    # Determine effective [start_date, end_date]
    start_date = raw_start or reference_date
    if not include_expired and start_date < reference_date:
        start_date = reference_date

    if raw_end is not None:
        end_date = min(raw_end, max(horizon_end, start_date + dt.timedelta(days=max_horizon_days)))
    else:
        end_date = max(horizon_end, start_date + dt.timedelta(days=min(180, max_horizon_days)))

    if end_date < start_date:
        return None

    active_weekdays = {DAY_TO_WEEKDAY_INT[d] for d in profile["days"] if d in DAY_TO_WEEKDAY_INT}
    days_mask = tuple(1 if d in profile["days"] else 0 for d in DAY_ORDER)

    added_dates: set[dt.date] = set()
    removed_dates: set[dt.date] = set()

    # Helper: all dates in [start_date, end_date] that match active_weekdays
    def _all_active_dates() -> set[dt.date]:
        out: set[dt.date] = set()
        if not active_weekdays:
            return out
        cur = start_date
        while cur <= end_date:
            if cur.weekday() in active_weekdays:
                out.add(cur)
            cur += dt.timedelta(days=1)
        return out

    # ServicedOrganisationDayType exceptions (school terms / holidays)
    if profile["so_op_working"]:
        working_ranges: list[tuple[dt.date, dt.date]] = []
        holiday_ranges: list[tuple[dt.date, dt.date]] = []
        for ref in profile["so_op_working"]:
            org = serviced_orgs.get(ref)
            if org:
                working_ranges.extend(org["working"])
                holiday_ranges.extend(org["holidays"])
        if working_ranges:
            allowed = _expand_ranges(working_ranges, start_date, end_date)
            for d in _all_active_dates():
                if d not in allowed:
                    removed_dates.add(d)
        elif holiday_ranges:
            hols = _expand_ranges(holiday_ranges, start_date, end_date)
            removed_dates.update(d for d in hols if d.weekday() in active_weekdays)

    if profile["so_op_holidays"]:
        working_ranges = []
        holiday_ranges = []
        for ref in profile["so_op_holidays"]:
            org = serviced_orgs.get(ref)
            if org:
                working_ranges.extend(org["working"])
                holiday_ranges.extend(org["holidays"])
        if holiday_ranges:
            allowed = _expand_ranges(holiday_ranges, start_date, end_date)
            for d in _all_active_dates():
                if d not in allowed:
                    removed_dates.add(d)
        elif working_ranges:
            work = _expand_ranges(working_ranges, start_date, end_date)
            removed_dates.update(d for d in work if d.weekday() in active_weekdays)

    for ref in profile["so_non_op_working"]:
        org = serviced_orgs.get(ref)
        if org and org["working"]:
            work = _expand_ranges(org["working"], start_date, end_date)
            removed_dates.update(d for d in work if d.weekday() in active_weekdays)

    for ref in profile["so_non_op_holidays"]:
        org = serviced_orgs.get(ref)
        if org and org["holidays"]:
            hols = _expand_ranges(org["holidays"], start_date, end_date)
            removed_dates.update(d for d in hols if d.weekday() in active_weekdays)

    # BankHolidayOperation exceptions
    if profile["bh_non_op_tags"]:
        bh_non = resolve_bank_holiday_dates(profile["bh_non_op_tags"], start_date, end_date)
        removed_dates.update(d for d in bh_non if d.weekday() in active_weekdays)

    if profile["bh_op_tags"]:
        bh_yes = resolve_bank_holiday_dates(profile["bh_op_tags"], start_date, end_date)
        for d in bh_yes:
            removed_dates.discard(d)
            if d.weekday() not in active_weekdays:
                added_dates.add(d)

    # SpecialDaysOperation exceptions
    if profile["special_non_op_ranges"]:
        spec_non = _expand_ranges(profile["special_non_op_ranges"], start_date, end_date)
        for d in spec_non:
            added_dates.discard(d)
            if d.weekday() in active_weekdays:
                removed_dates.add(d)

    if profile["special_op_ranges"]:
        spec_yes = _expand_ranges(profile["special_op_ranges"], start_date, end_date)
        for d in spec_yes:
            removed_dates.discard(d)
            if d.weekday() not in active_weekdays:
                added_dates.add(d)

    # Skip schedules that neither run on any regular weekday nor have any added special dates
    if not active_weekdays and not added_dates:
        return None

    exceptions = sorted(
        [(format_gtfs_date(d), "1") for d in added_dates]
        + [(format_gtfs_date(d), "2") for d in removed_dates]
    )

    return {
        "days_mask": days_mask,
        "start_date": format_gtfs_date(start_date),
        "end_date": format_gtfs_date(end_date),
        "exceptions": tuple(exceptions),
    }


def _map_activity_to_gtfs(activity: str) -> tuple[str, str]:
    """Map TransXChange StopUsage Activity to GTFS (pickup_type, drop_off_type)."""
    act = activity.lower().strip()
    if act == "pickup":
        return "0", "1"
    if act == "setdown":
        return "1", "0"
    return "0", "0"


def _parse_route_link_tracks(root: ET.Element) -> dict[str, list[tuple[float, float]]]:
    """Extract optional road-following geometry from TXC RouteSections/RouteLink/Track."""
    tracks: dict[str, list[tuple[float, float]]] = {}
    for rlink in root.findall(".//RouteSections/RouteSection/RouteLink"):
        rl_id = rlink.attrib.get("id", "").strip()
        if not rl_id:
            continue
        pts: list[tuple[float, float]] = []
        for loc in rlink.findall(".//Track/Mapping/Location"):
            coords = parse_location_coords(loc)
            if coords is not None:
                if not pts or pts[-1] != coords:
                    pts.append(coords)
        if len(pts) >= 2:
            tracks[rl_id] = pts
    return tracks


def parse_txc_xml_for_gtfs(
    xml_bytes: bytes,
    atco_prefix: str,
    reference_date: dt.date,
    max_horizon_days: int = 365,
    include_expired: bool = False,
) -> dict[str, Any] | None:
    """
    Parse a single TransXChange XML document into GTFS-ready structures.
    Returns None if the document does not serve any stop starting with `atco_prefix`.
    """
    if atco_prefix.encode("ascii") not in xml_bytes:
        return None

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return None

    strip_namespaces(root)

    serves_area = any(
        ref.text and ref.text.strip().startswith(atco_prefix)
        for ref in root.iter("StopPointRef")
    )
    if not serves_area:
        return None

    # Fallback stop annotations (for cross-border stops not present in NaPTAN)
    xml_stops: dict[str, dict[str, Any]] = {}
    for asp in root.findall(".//StopPoints/AnnotatedStopPointRef"):
        atco = child_text(asp, "StopPointRef")
        if not atco:
            continue
        common_name = child_text(asp, "CommonName")
        locality = child_text(asp, "LocalityName")
        coords = parse_location_coords(asp.find("Location"))
        if common_name or coords is not None:
            xml_stops[atco] = {
                "stop_id": atco,
                "stop_code": "",
                "stop_name": common_name or atco,
                "stop_lat": coords[0] if coords else None,
                "stop_lon": coords[1] if coords else None,
                "locality": locality,
            }

    # Operators -> stable agency_id (prefer NationalOperatorCode over local XML id)
    operators: dict[str, dict[str, str]] = {}
    for op in root.findall(".//Operators/Operator"):
        xml_id = op.attrib.get("id", "").strip()
        noc = child_text(op, "NationalOperatorCode").upper()
        op_code = child_text(op, "OperatorCode").upper()
        op_name = (
            child_text(op, "TradingName")
            or child_text(op, "OperatorShortName")
            or child_text(op, "OperatorNameOnLicence")
            or noc
            or op_code
            or "Local Operator"
        )
        agency_id = clean_id(noc or op_code or op_name.upper(), fallback="OP")[:32]
        if xml_id:
            operators[xml_id] = {"agency_id": agency_id, "agency_name": op_name}
    default_operator = next(
        iter(operators.values()),
        {"agency_id": "LOCAL_OP", "agency_name": "Local Operator"},
    )

    serviced_orgs = _parse_serviced_organisations(root)
    route_link_tracks = _parse_route_link_tracks(root)

    # JourneyPatternSections -> timing links
    jps_map: dict[str, list[dict[str, Any]]] = {}
    for jps in root.findall(".//JourneyPatternSections/JourneyPatternSection"):
        jps_id = jps.attrib.get("id", "").strip()
        if not jps_id:
            continue
        links: list[dict[str, Any]] = []
        for link in jps.findall("JourneyPatternTimingLink"):
            link_id = link.attrib.get("id", "").strip()
            from_el = link.find("From")
            to_el = link.find("To")
            if from_el is None or to_el is None:
                continue
            from_stop = child_text(from_el, "StopPointRef")
            to_stop = child_text(to_el, "StopPointRef")
            if not from_stop or not to_stop:
                continue
            links.append(
                {
                    "id": link_id,
                    "from_stop": from_stop,
                    "to_stop": to_stop,
                    "run_sec": max(0, parse_iso_duration(child_text(link, "RunTime"))),
                    "from_wait_sec": max(0, parse_iso_duration(child_text(from_el, "WaitTime"))),
                    "to_wait_sec": max(0, parse_iso_duration(child_text(to_el, "WaitTime"))),
                    "from_activity": child_text(from_el, "Activity").lower(),
                    "to_activity": child_text(to_el, "Activity").lower(),
                    "route_link_ref": child_text(link, "RouteLinkRef"),
                }
            )
        if links:
            jps_map[jps_id] = links

    # Services & JourneyPatterns
    services: dict[str, dict[str, Any]] = {}
    journey_patterns: dict[str, dict[str, Any]] = {}

    for svc in root.findall(".//Services/Service"):
        raw_start = parse_iso_date(child_text(svc, "OperatingPeriod/StartDate"))
        raw_end = parse_iso_date(child_text(svc, "OperatingPeriod/EndDate"))
        if not include_expired and raw_end is not None and raw_end < reference_date:
            continue

        svc_code = child_text(svc, "ServiceCode") or "default"
        op_ref = child_text(svc, "RegisteredOperatorRef")
        operator_info = operators.get(op_ref, default_operator)

        mode_raw = child_text(svc, "Mode").lower()
        route_type = TXC_MODE_TO_GTFS_ROUTE_TYPE.get(mode_raw, "3")

        lines: dict[str, str] = {}
        for line in svc.findall("Lines/Line"):
            line_id = line.attrib.get("id", "").strip()
            line_name = child_text(line, "LineName")
            if line_name:
                lines[line_id or line_name] = line_name

        default_line = next(iter(lines.values()), svc_code)
        description = child_text(svc, "Description")
        origin = child_text(svc, "StandardService/Origin")
        destination = child_text(svc, "StandardService/Destination")
        svc_profile = _parse_txc_operating_profile(svc.find("OperatingProfile"))

        services[svc_code] = {
            "service_code": svc_code,
            "agency_id": operator_info["agency_id"],
            "agency_name": operator_info["agency_name"],
            "route_type": route_type,
            "lines": lines,
            "default_line": default_line,
            "description": description,
            "origin": origin,
            "destination": destination,
            "start_date": raw_start,
            "end_date": raw_end,
            "profile": svc_profile,
        }

        for jp in svc.findall("StandardService/JourneyPattern"):
            jp_id = jp.attrib.get("id", "").strip()
            if not jp_id:
                continue
            raw_dir = child_text(jp, "Direction").lower()
            direction_id = (
                "1"
                if raw_dir in {"inbound", "anticlockwise", "inboundandoutbound"}
                else "0"
            )
            dest_display = child_text(jp, "DestinationDisplay")
            section_refs = [
                ref.text.strip()
                for ref in jp.findall("JourneyPatternSectionRefs")
                if ref.text and ref.text.strip()
            ]
            journey_patterns[jp_id] = {
                "id": jp_id,
                "service_code": svc_code,
                "direction_id": direction_id,
                "destination_display": dest_display,
                "section_refs": section_refs,
            }

    if not services:
        return None

    # VehicleJourneys (two-pass for VehicleJourneyRef inheritance)
    raw_vjs: list[tuple[ET.Element, str]] = []
    vj_by_code: dict[str, ET.Element] = {}
    for vj in root.findall(".//VehicleJourneys/VehicleJourney"):
        vj_code = child_text(vj, "VehicleJourneyCode")
        if vj_code:
            vj_by_code[vj_code] = vj
        raw_vjs.append((vj, vj_code))

    def resolve_vj_field(vj: ET.Element, tag: str, depth: int = 0) -> str:
        val = child_text(vj, tag)
        if val or depth > 5:
            return val
        ref_code = child_text(vj, "VehicleJourneyRef")
        if ref_code and ref_code in vj_by_code:
            return resolve_vj_field(vj_by_code[ref_code], tag, depth + 1)
        return ""

    def resolve_vj_profile(
        vj: ET.Element,
        svc_profile: dict[str, Any],
        depth: int = 0,
    ) -> dict[str, Any]:
        ref_code = child_text(vj, "VehicleJourneyRef")
        base = svc_profile
        if ref_code and ref_code in vj_by_code and depth <= 5:
            base = resolve_vj_profile(vj_by_code[ref_code], svc_profile, depth + 1)
        return _parse_txc_operating_profile(vj.find("OperatingProfile"), base=base)

    extracted_trips: list[dict[str, Any]] = []

    for vj, vj_code in raw_vjs:
        jp_ref = resolve_vj_field(vj, "JourneyPatternRef")
        if not jp_ref or jp_ref not in journey_patterns:
            continue
        jp = journey_patterns[jp_ref]

        svc_ref = resolve_vj_field(vj, "ServiceRef") or jp["service_code"]
        svc = services.get(svc_ref)
        if svc is None:
            continue

        line_ref = resolve_vj_field(vj, "LineRef")
        line_name = svc["lines"].get(line_ref, svc["default_line"])
        if not line_name:
            continue

        day_shift_text = child_text(vj, "DepartureDayShift")
        try:
            day_shift = int(day_shift_text) if day_shift_text else 0
        except ValueError:
            day_shift = 0
        dep_sec = parse_time_to_seconds(child_text(vj, "DepartureTime"), day_shift)
        if dep_sec is None:
            continue

        profile = resolve_vj_profile(vj, svc["profile"])
        cal_spec = compute_calendar_spec(
            profile=profile,
            serviced_orgs=serviced_orgs,
            raw_start=svc["start_date"],
            raw_end=svc["end_date"],
            reference_date=reference_date,
            max_horizon_days=max_horizon_days,
            include_expired=include_expired,
        )
        if cal_spec is None:
            continue

        # Timing link overrides
        overrides: dict[str, dict[str, int | None]] = {}
        for vjtl in vj.findall("VehicleJourneyTimingLink"):
            tl_ref = child_text(vjtl, "JourneyPatternTimingLinkRef")
            if not tl_ref:
                continue
            run_text = child_text(vjtl, "RunTime")
            from_wait_text = child_text(vjtl, "From/WaitTime")
            to_wait_text = child_text(vjtl, "To/WaitTime")
            overrides[tl_ref] = {
                "run_sec": max(0, parse_iso_duration(run_text)) if run_text else None,
                "from_wait_sec": max(0, parse_iso_duration(from_wait_text)) if from_wait_text else None,
                "to_wait_sec": max(0, parse_iso_duration(to_wait_text)) if to_wait_text else None,
            }

        chain: list[dict[str, Any]] = []
        for sec_ref in jp["section_refs"]:
            chain.extend(jps_map.get(sec_ref, []))
        if not chain:
            continue

        # Optional road-following shape points for this journey pattern
        shape_pts: list[tuple[float, float]] = []
        for link in chain:
            rl_ref = link["route_link_ref"]
            if rl_ref and rl_ref in route_link_tracks:
                for pt in route_link_tracks[rl_ref]:
                    if not shape_pts or shape_pts[-1] != pt:
                        shape_pts.append(pt)
        if len(shape_pts) < 2:
            shape_pts = []

        # Single departure or Frequency-based expansion
        departure_times = [dep_sec]
        freq_el = vj.find("Frequency")
        if freq_el is not None:
            end_time_sec = parse_time_to_seconds(child_text(freq_el, "EndTime"), day_shift)
            interval_sec = parse_iso_duration(child_text(freq_el, "Interval/ScheduledFrequency"))
            if end_time_sec is not None and interval_sec >= 60:
                if end_time_sec < dep_sec:
                    end_time_sec += 86400
                t = dep_sec + interval_sec
                count = 0
                while t <= end_time_sec and count < 200:
                    departure_times.append(t)
                    t += interval_sec
                    count += 1

        headsign = (
            child_text(vj, "DestinationDisplay")
            or jp["destination_display"]
            or (svc["origin"] if jp["direction_id"] == "1" else svc["destination"])
        )

        # Resolve per-link run/wait durations once for all frequency departures
        resolved_links: list[dict[str, Any]] = []
        for link in chain:
            ov = overrides.get(link["id"], {})
            resolved_links.append(
                {
                    "from_stop": link["from_stop"],
                    "to_stop": link["to_stop"],
                    "run_sec": ov["run_sec"] if ov.get("run_sec") is not None else link["run_sec"],
                    "from_wait_sec": (
                        ov["from_wait_sec"]
                        if ov.get("from_wait_sec") is not None
                        else link["from_wait_sec"]
                    ),
                    "to_wait_sec": (
                        ov["to_wait_sec"]
                        if ov.get("to_wait_sec") is not None
                        else link["to_wait_sec"]
                    ),
                    "from_activity": link["from_activity"],
                    "to_activity": link["to_activity"],
                }
            )

        for trip_dep_sec in departure_times:
            current_sec = trip_dep_sec
            stop_times: list[dict[str, Any]] = []

            first = resolved_links[0]
            first_wait = first["from_wait_sec"]
            if first["from_activity"] != "pass":
                pu, do = _map_activity_to_gtfs(first["from_activity"])
                stop_times.append(
                    {
                        "stop_id": first["from_stop"],
                        "arr_sec": current_sec,
                        "dep_sec": current_sec + first_wait,
                        "pickup_type": pu,
                        "drop_off_type": do,
                    }
                )
            current_sec += first_wait

            n_links = len(resolved_links)
            for idx, link in enumerate(resolved_links):
                # If a section jump introduces an unchained From stop, record it
                if idx > 0 and link["from_stop"] != resolved_links[idx - 1]["to_stop"]:
                    if link["from_activity"] != "pass":
                        pu, do = _map_activity_to_gtfs(link["from_activity"])
                        stop_times.append(
                            {
                                "stop_id": link["from_stop"],
                                "arr_sec": current_sec,
                                "dep_sec": current_sec + link["from_wait_sec"],
                                "pickup_type": pu,
                                "drop_off_type": do,
                            }
                        )
                    current_sec += link["from_wait_sec"]

                current_sec += link["run_sec"]
                arr_sec = current_sec

                # Dwell at this stop: avoid double-counting To/WaitTime and next From/WaitTime
                dwell = link["to_wait_sec"]
                next_from_activity = ""
                if idx + 1 < n_links and resolved_links[idx + 1]["from_stop"] == link["to_stop"]:
                    next_link = resolved_links[idx + 1]
                    next_from_activity = next_link["from_activity"]
                    if dwell == 0 and next_link["from_wait_sec"] > 0:
                        dwell = next_link["from_wait_sec"]

                dep_at_stop = arr_sec + dwell
                current_sec = dep_at_stop

                if link["to_activity"] != "pass":
                    # Combine To activity + next From activity for intermediate stops
                    if link["to_activity"] == "setdown" and next_from_activity == "pickup":
                        pu, do = "0", "0"
                    else:
                        pu, do = _map_activity_to_gtfs(link["to_activity"])

                    if stop_times and stop_times[-1]["stop_id"] == link["to_stop"]:
                        stop_times[-1]["dep_sec"] = max(stop_times[-1]["dep_sec"], dep_at_stop)
                    else:
                        stop_times.append(
                            {
                                "stop_id": link["to_stop"],
                                "arr_sec": arr_sec,
                                "dep_sec": dep_at_stop,
                                "pickup_type": pu,
                                "drop_off_type": do,
                            }
                        )

            if len(stop_times) < 2:
                continue

            if not any(st["stop_id"].startswith(atco_prefix) for st in stop_times):
                continue

            extracted_trips.append(
                {
                    "agency_id": svc["agency_id"],
                    "agency_name": svc["agency_name"],
                    "service_code": svc["service_code"],
                    "line_name": line_name,
                    "route_type": svc["route_type"],
                    "origin": svc["origin"],
                    "destination": svc["destination"],
                    "description": svc["description"],
                    "direction_id": jp["direction_id"],
                    "headsign": headsign,
                    "vj_code": vj_code,
                    "calendar": cal_spec,
                    "stop_times": stop_times,
                    "shape_pts": tuple(shape_pts),
                }
            )

    if not extracted_trips:
        return None

    return {
        "trips": extracted_trips,
        "xml_stops": xml_stops,
    }


def ingest_tnds_zip_for_gtfs(
    zip_path: Path,
    atco_prefix: str,
    reference_date: dt.date,
    max_horizon_days: int = 365,
    include_expired: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, int]]:
    """Scan every .xml file in S.zip and extract area trips for GTFS export."""
    all_trips: list[dict[str, Any]] = []
    fallback_stops: dict[str, dict[str, Any]] = {}
    stats = {"files_scanned": 0, "matched_files": 0}

    with zipfile.ZipFile(zip_path, "r") as zf:
        xml_names = sorted(n for n in zf.namelist() if n.lower().endswith(".xml"))
        log(f"Scanning {len(xml_names)} XML files inside {zip_path.name}...")

        for name in xml_names:
            stats["files_scanned"] += 1
            try:
                xml_bytes = zf.read(name)
            except Exception as exc:
                log(f"Warning: could not read {name}: {exc}")
                continue

            parsed = parse_txc_xml_for_gtfs(
                xml_bytes,
                atco_prefix=atco_prefix,
                reference_date=reference_date,
                max_horizon_days=max_horizon_days,
                include_expired=include_expired,
            )
            if parsed is None:
                continue

            stats["matched_files"] += 1
            all_trips.extend(parsed["trips"])
            for atco, info in parsed["xml_stops"].items():
                existing = fallback_stops.get(atco)
                if existing is None:
                    fallback_stops[atco] = info
                elif existing["stop_lat"] is None and info["stop_lat"] is not None:
                    fallback_stops[atco] = info

            if stats["files_scanned"] % 500 == 0:
                log(
                    f"  ...scanned {stats['files_scanned']}/{len(xml_names)} files "
                    f"({stats['matched_files']} matched, {len(all_trips)} raw trips)"
                )

    log(
        f"TNDS scan complete: {stats['files_scanned']} XML files scanned, "
        f"{stats['matched_files']} matched, {len(all_trips)} raw trips"
    )
    return all_trips, fallback_stops, stats


# ---------------------------------------------------------------------------
# GTFS Compilation & Validation
# ---------------------------------------------------------------------------


def _write_csv_to_zip(
    zf: zipfile.ZipFile,
    filename: str,
    fieldnames: list[str],
    rows: list[dict[str, Any]],
) -> None:
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=fieldnames,
        lineterminator="\n",
        extrasaction="ignore",
    )
    writer.writeheader()
    writer.writerows(rows)
    zf.writestr(filename, buf.getvalue().encode("utf-8"))


def build_and_write_gtfs_zip(
    output_zip: Path,
    stops_map: dict[str, dict[str, Any]],
    all_trips: list[dict[str, Any]],
    fallback_stops: dict[str, dict[str, Any]],
    atco_prefix: str = DEFAULT_ATCO_PREFIX,
    allow_network_enrichment: bool = False,
    include_unserved_stops: bool = False,
) -> dict[str, Any]:
    """Compile extracted TransXChange trips + NaPTAN stops into a validated GTFS ZIP."""
    referenced_stop_ids: set[str] = {
        st["stop_id"] for trip in all_trips for st in trip["stop_times"]
    }

    if allow_network_enrichment:
        enrich_cross_border_stops_from_naptan(stops_map, referenced_stop_ids, atco_prefix)

    # Fill remaining cross-border stops from TXC annotations (only if coordinates exist)
    txc_fallback_added = 0
    for s_id in referenced_stop_ids:
        if s_id not in stops_map and s_id in fallback_stops:
            fb = fallback_stops[s_id]
            if fb["stop_lat"] is not None and fb["stop_lon"] is not None:
                stops_map[s_id] = fb
                txc_fallback_added += 1
    if txc_fallback_added:
        log(f"Added {txc_fallback_added} cross-border stops from TXC stop annotations")

    # 1. Agencies
    agencies: dict[str, dict[str, str]] = {}

    # 2. Routes (keyed by (agency_id, service_code, line_name))
    routes_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    used_route_ids: set[str] = set()

    def get_or_create_route(trip: dict[str, Any]) -> str:
        agency_id = trip["agency_id"]
        if agency_id not in agencies:
            agencies[agency_id] = {
                "agency_id": agency_id,
                "agency_name": trip["agency_name"],
                "agency_url": DEFAULT_AGENCY_URL,
                "agency_timezone": DEFAULT_AGENCY_TIMEZONE,
                "agency_lang": DEFAULT_AGENCY_LANG,
            }

        key = (agency_id, trip["service_code"], trip["line_name"])
        if key in routes_by_key:
            return routes_by_key[key]["route_id"]

        raw_id = f"{agency_id}_{clean_id(trip['service_code'], 'SVC')}_{clean_id(trip['line_name'], 'L')}"
        if len(raw_id) > 64:
            raw_id = f"{agency_id}_{clean_id(trip['line_name'], 'L')}_{stable_hash('|'.join(key), 10)}"
        route_id = raw_id
        suffix = 2
        while route_id in used_route_ids:
            route_id = f"{raw_id}_{suffix}"
            suffix += 1
        used_route_ids.add(route_id)

        long_name = trip["description"]
        if not long_name and trip["origin"] and trip["destination"]:
            long_name = f"{trip['origin']} - {trip['destination']}"
        if long_name.strip().lower() == trip["line_name"].strip().lower():
            long_name = ""

        routes_by_key[key] = {
            "route_id": route_id,
            "agency_id": agency_id,
            "route_short_name": trip["line_name"],
            "route_long_name": long_name,
            "route_type": trip["route_type"],
        }
        return route_id

    # 3. Calendars (deduplicated globally)
    calendars_by_sig: dict[tuple[Any, ...], str] = {}
    calendar_rows: list[dict[str, Any]] = []
    calendar_date_rows: list[dict[str, str]] = []

    def get_or_create_service_id(cal_spec: dict[str, Any]) -> str:
        sig = (
            cal_spec["days_mask"],
            cal_spec["start_date"],
            cal_spec["end_date"],
            cal_spec["exceptions"],
        )
        if sig in calendars_by_sig:
            return calendars_by_sig[sig]

        days_bits = "".join(str(b) for b in cal_spec["days_mask"])
        exc_key = "|".join(f"{d}:{t}" for d, t in cal_spec["exceptions"])
        service_id = f"CAL_{days_bits}_{cal_spec['start_date']}_{cal_spec['end_date']}"
        if exc_key:
            service_id = f"{service_id}_{stable_hash(exc_key, 8)}"

        # Guard against extremely unlikely hash collision
        while service_id in calendars_by_sig.values():
            service_id = f"{service_id}_{len(calendars_by_sig)}"

        calendars_by_sig[sig] = service_id
        mask = cal_spec["days_mask"]
        calendar_rows.append(
            {
                "service_id": service_id,
                "monday": mask[0],
                "tuesday": mask[1],
                "wednesday": mask[2],
                "thursday": mask[3],
                "friday": mask[4],
                "saturday": mask[5],
                "sunday": mask[6],
                "start_date": cal_spec["start_date"],
                "end_date": cal_spec["end_date"],
            }
        )
        for exc_date, exc_type in cal_spec["exceptions"]:
            calendar_date_rows.append(
                {
                    "service_id": service_id,
                    "date": exc_date,
                    "exception_type": exc_type,
                }
            )
        return service_id

    # 4. Shapes (deduplicated globally)
    shapes_by_pts: dict[tuple[tuple[float, float], ...], str] = {}
    shape_rows: list[dict[str, Any]] = []

    def get_or_create_shape_id(pts: tuple[tuple[float, float], ...]) -> str:
        if len(pts) < 2:
            return ""
        if pts in shapes_by_pts:
            return shapes_by_pts[pts]
        pts_repr = ";".join(f"{lat:.6f},{lon:.6f}" for lat, lon in pts)
        shape_id = f"SHP_{stable_hash(pts_repr, 12)}"
        while shape_id in shapes_by_pts.values():
            shape_id = f"{shape_id}_{len(shapes_by_pts)}"
        shapes_by_pts[pts] = shape_id
        for seq, (lat, lon) in enumerate(pts, start=1):
            shape_rows.append(
                {
                    "shape_id": shape_id,
                    "shape_pt_lat": f"{lat:.6f}",
                    "shape_pt_lon": f"{lon:.6f}",
                    "shape_pt_sequence": seq,
                }
            )
        return shape_id

    # 5. Trips & Stop Times (with strict stop coordinate & deduplication checks)
    trip_rows: list[dict[str, Any]] = []
    stop_time_rows: list[dict[str, Any]] = []
    used_stop_ids: set[str] = set()
    seen_trip_sigs: set[tuple[Any, ...]] = set()
    used_trip_ids: set[str] = set()
    dropped_unmapped_stops = 0
    dropped_short_trips = 0

    for trip in all_trips:
        # Filter stop_times to stops that have valid WGS84 coordinates in stops_map
        valid_stop_times: list[dict[str, Any]] = []
        for st in trip["stop_times"]:
            if st["stop_id"] in stops_map:
                valid_stop_times.append(st)
            else:
                dropped_unmapped_stops += 1

        if len(valid_stop_times) < 2:
            dropped_short_trips += 1
            continue

        if not any(st["stop_id"].startswith(atco_prefix) for st in valid_stop_times):
            dropped_short_trips += 1
            continue

        route_id = get_or_create_route(trip)
        service_id = get_or_create_service_id(trip["calendar"])

        # Deduplicate identical trips within the same (route, service, direction)
        st_sig = tuple(
            (st["stop_id"], st["arr_sec"], st["dep_sec"]) for st in valid_stop_times
        )
        trip_dedup_sig = (route_id, service_id, trip["direction_id"], st_sig)
        if trip_dedup_sig in seen_trip_sigs:
            continue
        seen_trip_sigs.add(trip_dedup_sig)

        shape_id = get_or_create_shape_id(trip["shape_pts"])

        # Deterministic trip_id for Drupal incremental migrations
        trip_key_str = (
            f"{route_id}|{service_id}|{trip['direction_id']}|"
            f"{valid_stop_times[0]['stop_id']}|{valid_stop_times[0]['dep_sec']}|"
            f"{valid_stop_times[-1]['stop_id']}|{valid_stop_times[-1]['arr_sec']}|"
            f"{len(valid_stop_times)}"
        )
        base_trip_id = f"TRP_{stable_hash(trip_key_str, 14)}"
        trip_id = base_trip_id
        suffix = 2
        while trip_id in used_trip_ids:
            trip_id = f"{base_trip_id}_{suffix}"
            suffix += 1
        used_trip_ids.add(trip_id)

        headsign = trip["headsign"]
        if not headsign:
            last_stop = stops_map.get(valid_stop_times[-1]["stop_id"])
            headsign = (last_stop["locality"] or last_stop["stop_name"]) if last_stop else ""

        trip_rows.append(
            {
                "route_id": route_id,
                "service_id": service_id,
                "trip_id": trip_id,
                "trip_headsign": headsign,
                "direction_id": trip["direction_id"],
                "shape_id": shape_id,
            }
        )

        prev_sec = 0
        for seq, st in enumerate(valid_stop_times, start=1):
            arr_sec = max(prev_sec, st["arr_sec"])
            dep_sec = max(arr_sec, st["dep_sec"])
            prev_sec = dep_sec
            used_stop_ids.add(st["stop_id"])
            stop_time_rows.append(
                {
                    "trip_id": trip_id,
                    "arrival_time": format_gtfs_time(arr_sec),
                    "departure_time": format_gtfs_time(dep_sec),
                    "stop_id": st["stop_id"],
                    "stop_sequence": seq,
                    "pickup_type": st["pickup_type"],
                    "drop_off_type": st["drop_off_type"],
                }
            )

    if dropped_unmapped_stops:
        log(
            f"Warning: omitted {dropped_unmapped_stops} stop-time calls referencing stops "
            "with no coordinates in NaPTAN or TXC"
        )
    if dropped_short_trips:
        log(f"Warning: skipped {dropped_short_trips} trips with fewer than 2 mappable stops")

    if not trip_rows:
        raise RuntimeError("Zero valid GTFS trips generated — aborting ZIP write.")

    # 6. Build stops.txt rows (served stops by default, or all active area stops if requested)
    if include_unserved_stops:
        exported_stop_ids = used_stop_ids | {
            s_id for s_id in stops_map if s_id.startswith(atco_prefix)
        }
    else:
        exported_stop_ids = used_stop_ids

    stop_rows: list[dict[str, Any]] = []
    for s_id in sorted(exported_stop_ids):
        s = stops_map[s_id]
        stop_rows.append(
            {
                "stop_id": s["stop_id"],
                "stop_code": s.get("stop_code", ""),
                "stop_name": s["stop_name"],
                "stop_lat": f"{s['stop_lat']:.6f}",
                "stop_lon": f"{s['stop_lon']:.6f}",
                "wheelchair_boarding": "0",
            }
        )

    # Sort deterministic outputs
    agency_rows = sorted(agencies.values(), key=lambda r: r["agency_id"])
    route_rows = sorted(
        routes_by_key.values(),
        key=lambda r: (r["agency_id"], r["route_short_name"], r["route_id"]),
    )
    calendar_rows.sort(key=lambda r: r["service_id"])
    calendar_date_rows.sort(key=lambda r: (r["service_id"], r["date"], r["exception_type"]))

    feed_start = min(r["start_date"] for r in calendar_rows)
    feed_end = max(r["end_date"] for r in calendar_rows)
    feed_info_rows = [
        {
            "feed_publisher_name": FEED_PUBLISHER_NAME,
            "feed_publisher_url": FEED_PUBLISHER_URL,
            "feed_lang": DEFAULT_AGENCY_LANG,
            "feed_start_date": feed_start,
            "feed_end_date": feed_end,
            "feed_version": dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        }
    ]

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        _write_csv_to_zip(
            zf,
            "agency.txt",
            ["agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang"],
            agency_rows,
        )
        _write_csv_to_zip(
            zf,
            "stops.txt",
            ["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon", "wheelchair_boarding"],
            stop_rows,
        )
        _write_csv_to_zip(
            zf,
            "routes.txt",
            ["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"],
            route_rows,
        )
        _write_csv_to_zip(
            zf,
            "calendar.txt",
            [
                "service_id",
                "monday",
                "tuesday",
                "wednesday",
                "thursday",
                "friday",
                "saturday",
                "sunday",
                "start_date",
                "end_date",
            ],
            calendar_rows,
        )
        if calendar_date_rows:
            _write_csv_to_zip(
                zf,
                "calendar_dates.txt",
                ["service_id", "date", "exception_type"],
                calendar_date_rows,
            )

        trip_fields = ["route_id", "service_id", "trip_id", "trip_headsign", "direction_id"]
        if shape_rows:
            trip_fields.append("shape_id")
        _write_csv_to_zip(zf, "trips.txt", trip_fields, trip_rows)

        _write_csv_to_zip(
            zf,
            "stop_times.txt",
            [
                "trip_id",
                "arrival_time",
                "departure_time",
                "stop_id",
                "stop_sequence",
                "pickup_type",
                "drop_off_type",
            ],
            stop_time_rows,
        )
        if shape_rows:
            _write_csv_to_zip(
                zf,
                "shapes.txt",
                ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
                shape_rows,
            )
        _write_csv_to_zip(
            zf,
            "feed_info.txt",
            [
                "feed_publisher_name",
                "feed_publisher_url",
                "feed_lang",
                "feed_start_date",
                "feed_end_date",
                "feed_version",
            ],
            feed_info_rows,
        )

    summary = {
        "output_zip": str(output_zip),
        "size_bytes": output_zip.stat().st_size,
        "agencies": len(agency_rows),
        "stops": len(stop_rows),
        "routes": len(route_rows),
        "calendars": len(calendar_rows),
        "calendar_dates": len(calendar_date_rows),
        "trips": len(trip_rows),
        "stop_times": len(stop_time_rows),
        "shapes": len(shapes_by_pts),
        "feed_start_date": feed_start,
        "feed_end_date": feed_end,
    }
    log(
        f"Wrote {output_zip} ({summary['size_bytes'] / 1024:.1f} KB): "
        f"{summary['agencies']} agencies, {summary['routes']} routes, "
        f"{summary['stops']} stops, {summary['calendars']} calendars "
        f"({summary['calendar_dates']} date exceptions), {summary['trips']} trips, "
        f"{summary['stop_times']} stop_times, {summary['shapes']} shapes"
    )
    return summary


def validate_gtfs_zip(zip_path: Path) -> list[str]:
    """
    Perform fast built-in GTFS referential and format validation on the generated ZIP.
    Returns a list of error strings (empty list means valid).
    """
    errors: list[str] = []
    required_files = [
        "agency.txt",
        "stops.txt",
        "routes.txt",
        "calendar.txt",
        "trips.txt",
        "stop_times.txt",
    ]

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        for req in required_files:
            if req not in names:
                errors.append(f"Missing required GTFS file: {req}")
        if errors:
            return errors

        def read_csv(name: str) -> list[dict[str, str]]:
            raw = zf.read(name).decode("utf-8")
            return list(csv.DictReader(io.StringIO(raw)))

        agencies = read_csv("agency.txt")
        stops = read_csv("stops.txt")
        routes = read_csv("routes.txt")
        calendars = read_csv("calendar.txt")
        trips = read_csv("trips.txt")
        stop_times = read_csv("stop_times.txt")

        agency_ids = {r["agency_id"] for r in agencies if r.get("agency_id")}
        if len(agency_ids) != len(agencies):
            errors.append("Duplicate or empty agency_id in agency.txt")

        stop_ids: set[str] = set()
        for r in stops:
            sid = r.get("stop_id", "")
            if not sid or sid in stop_ids:
                errors.append(f"Invalid or duplicate stop_id: {sid!r}")
                continue
            stop_ids.add(sid)
            try:
                lat = float(r["stop_lat"])
                lon = float(r["stop_lon"])
                if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                    errors.append(f"Out-of-range coordinates for stop {sid}")
            except (KeyError, ValueError):
                errors.append(f"Missing/invalid coordinates for stop {sid}")

        route_ids: set[str] = set()
        for r in routes:
            rid = r.get("route_id", "")
            if not rid or rid in route_ids:
                errors.append(f"Invalid or duplicate route_id: {rid!r}")
            route_ids.add(rid)
            if r.get("agency_id") not in agency_ids:
                errors.append(f"Route {rid} references unknown agency_id {r.get('agency_id')!r}")

        service_ids: set[str] = set()
        for r in calendars:
            sid = r.get("service_id", "")
            if not sid or sid in service_ids:
                errors.append(f"Invalid or duplicate service_id: {sid!r}")
            service_ids.add(sid)
            if r.get("start_date", "") > r.get("end_date", ""):
                errors.append(f"Calendar {sid} has start_date > end_date")

        if "calendar_dates.txt" in names:
            for r in read_csv("calendar_dates.txt"):
                if r.get("service_id") not in service_ids:
                    errors.append(f"calendar_dates.txt references unknown service_id {r.get('service_id')!r}")
                if r.get("exception_type") not in {"1", "2"}:
                    errors.append(f"Invalid exception_type {r.get('exception_type')!r}")

        shape_ids: set[str] = set()
        if "shapes.txt" in names:
            for r in read_csv("shapes.txt"):
                if r.get("shape_id"):
                    shape_ids.add(r["shape_id"])

        trip_ids: set[str] = set()
        for r in trips:
            tid = r.get("trip_id", "")
            if not tid or tid in trip_ids:
                errors.append(f"Invalid or duplicate trip_id: {tid!r}")
            trip_ids.add(tid)
            if r.get("route_id") not in route_ids:
                errors.append(f"Trip {tid} references unknown route_id {r.get('route_id')!r}")
            if r.get("service_id") not in service_ids:
                errors.append(f"Trip {tid} references unknown service_id {r.get('service_id')!r}")
            shp = r.get("shape_id", "")
            if shp and shp not in shape_ids:
                errors.append(f"Trip {tid} references unknown shape_id {shp!r}")

        prev_by_trip: dict[str, tuple[int, int]] = {}
        for r in stop_times:
            tid = r.get("trip_id", "")
            sid = r.get("stop_id", "")
            if tid not in trip_ids:
                errors.append(f"stop_times.txt references unknown trip_id {tid!r}")
                continue
            if sid not in stop_ids:
                errors.append(f"stop_times.txt references unknown stop_id {sid!r}")
                continue
            arr = r.get("arrival_time", "")
            dep = r.get("departure_time", "")
            if not GTFS_TIME_RE.match(arr) or not GTFS_TIME_RE.match(dep):
                errors.append(f"Invalid GTFS time format on trip {tid}: {arr!r} / {dep!r}")
                continue
            arr_sec = parse_time_to_seconds(arr)
            dep_sec = parse_time_to_seconds(dep)
            if arr_sec is None or dep_sec is None:
                errors.append(f"Unparseable GTFS time on trip {tid}: {arr!r} / {dep!r}")
                continue
            if dep_sec < arr_sec:
                errors.append(f"departure_time < arrival_time on trip {tid}: {arr} > {dep}")
            try:
                seq = int(r["stop_sequence"])
            except (KeyError, ValueError):
                errors.append(f"Invalid stop_sequence on trip {tid}")
                continue
            if tid in prev_by_trip:
                prev_seq, prev_dep_sec = prev_by_trip[tid]
                if seq <= prev_seq:
                    errors.append(f"Non-increasing stop_sequence on trip {tid}: {seq} <= {prev_seq}")
                if arr_sec < prev_dep_sec:
                    errors.append(f"Time moves backwards on trip {tid}: {arr} < {format_gtfs_time(prev_dep_sec)}")
            prev_by_trip[tid] = (seq, dep_sec)

    return errors


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export Dumfries & Galloway TNDS + NaPTAN bus timetables to a GTFS ZIP feed."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("dg-gtfs.zip"),
        help="Destination path for the GTFS .zip file (default: dg-gtfs.zip)",
    )
    parser.add_argument(
        "--atco-prefix",
        type=str,
        default=DEFAULT_ATCO_PREFIX,
        help="3-digit NaPTAN ATCO area code prefix to filter by (default: 680 for Dumfries & Galloway)",
    )
    parser.add_argument(
        "--local-naptan",
        type=Path,
        default=None,
        help="Path to local NaPTAN CSV file (skips HTTP download)",
    )
    parser.add_argument(
        "--local-tnds",
        type=Path,
        default=None,
        help="Path to local Traveline TNDS S.zip file (skips FTP download)",
    )
    parser.add_argument(
        "--reference-date",
        type=str,
        default=None,
        help="Reference ISO date YYYY-MM-DD for filtering expired services (default: today UTC)",
    )
    parser.add_argument(
        "--max-horizon-days",
        type=int,
        default=365,
        help="Maximum calendar horizon in days ahead of reference date (default: 365)",
    )
    parser.add_argument(
        "--include-expired",
        action="store_true",
        help="Do not filter out services whose OperatingPeriod EndDate has passed",
    )
    parser.add_argument(
        "--include-unserved-stops",
        action="store_true",
        help="Also include active area NaPTAN stops that have no scheduled trips",
    )
    parser.add_argument(
        "--skip-validation",
        action="store_true",
        help="Skip built-in GTFS referential integrity validation after writing ZIP",
    )
    args = parser.parse_args(argv)

    if args.reference_date:
        ref_date = parse_iso_date(args.reference_date)
        if ref_date is None:
            log(f"ERROR: Invalid --reference-date {args.reference_date!r} (expected YYYY-MM-DD)")
            return 1
    else:
        ref_date = dt.datetime.now(dt.timezone.utc).date()

    # Step 1: NaPTAN Stops
    csv_bytes = fetch_naptan_csv_bytes(args.atco_prefix, local_naptan=args.local_naptan)
    stops_map = parse_naptan_stops(csv_bytes)

    # Step 2: TNDS S.zip
    if args.local_tnds is not None:
        all_trips, fallback_stops, _ = ingest_tnds_zip_for_gtfs(
            args.local_tnds,
            atco_prefix=args.atco_prefix,
            reference_date=ref_date,
            max_horizon_days=args.max_horizon_days,
            include_expired=args.include_expired,
        )
    else:
        ftp_user = os.environ.get("TNDS_FTP_USER", "").strip()
        ftp_pass = os.environ.get("TNDS_FTP_PASS", "").strip()
        if not ftp_user or not ftp_pass:
            log(
                "ERROR: TNDS_FTP_USER and TNDS_FTP_PASS environment variables must be set "
                "(or pass --local-tnds for local files)."
            )
            return 1

        with tempfile.TemporaryDirectory(prefix="dgbuses_gtfs_") as tmp_dir:
            zip_path = Path(tmp_dir) / TNDS_ZIP_NAME
            download_tnds_zip(zip_path, ftp_user, ftp_pass)
            all_trips, fallback_stops, _ = ingest_tnds_zip_for_gtfs(
                zip_path,
                atco_prefix=args.atco_prefix,
                reference_date=ref_date,
                max_horizon_days=args.max_horizon_days,
                include_expired=args.include_expired,
            )

    if not all_trips:
        log(f"ERROR: Zero trips matched ATCO area {args.atco_prefix}. Aborting.")
        return 1

    # Step 3: Build & write GTFS ZIP
    build_and_write_gtfs_zip(
        output_zip=args.output,
        stops_map=stops_map,
        all_trips=all_trips,
        fallback_stops=fallback_stops,
        atco_prefix=args.atco_prefix,
        allow_network_enrichment=(args.local_naptan is None),
        include_unserved_stops=args.include_unserved_stops,
    )

    # Step 4: Self-validate
    if not args.skip_validation:
        errors = validate_gtfs_zip(args.output)
        if errors:
            log(f"ERROR: GTFS validation failed with {len(errors)} issue(s):")
            for err in errors[:20]:
                log(f"  - {err}")
            return 1
        log("GTFS validation passed (all required files, keys, coordinates, and times verified).")

    return 0


if __name__ == "__main__":
    sys.exit(main())
