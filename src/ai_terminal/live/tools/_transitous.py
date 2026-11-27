"""Public transit routing via Transitous (MOTIS 2 public API).

Google Maps JS DirectionsService returns ZERO_RESULTS for TRANSIT in Japan
(and other regions without transit enabled on the browser key), which caused
train route cards to fall back to driving directions. Transitous provides
global GTFS/NeTEx rail, subway, tram, and bus routing with per-leg polylines
and line colors, requiring no API key — only a descriptive User-Agent header.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import Any

import requests

from ._lang import normalize

logger = logging.getLogger(__name__)

PLAN_URL = "https://api.transitous.org/api/v1/plan"
GEOCODE_URL = "https://api.transitous.org/api/v1/geocode"
TIMEOUT = 12

DEFAULT_USER_AGENT = (
    "adk-live-ai-concierge/0.1.0 "
    "(https://github.com/google/adk-live-ai-concierge)"
)

_COORD_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")
_NON_TRANSIT_MODES = frozenset({"WALK", "BIKE", "CAR", "RENTAL", "CAR_PARKING"})


def _user_agent() -> str:
    return os.getenv("TRANSITOUS_USER_AGENT", "").strip() or DEFAULT_USER_AGENT


def _headers() -> dict[str, str]:
    return {"User-Agent": _user_agent(), "Accept": "application/json"}


def _parse_coords(text: str) -> dict[str, float] | None:
    m = _COORD_RE.match(text or "")
    if not m:
        return None
    lat, lng = float(m.group(1)), float(m.group(2))
    if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
        return {"lat": lat, "lng": lng}
    return None


def _geocode_transitous(place: str, lang: str) -> dict[str, float] | None:
    """Fallback geocoder using Transitous /api/v1/geocode."""
    if not (place or "").strip():
        return None
    try:
        resp = requests.get(
            GEOCODE_URL,
            params={"text": place.strip(), "language": normalize(lang) or "en"},
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        hits = resp.json()
    except Exception as err:  # pylint: disable=broad-except
        logger.warning("transitous: geocode failed for %r: %s", place, err)
        return None
    if not isinstance(hits, list) or not hits:
        return None
    # Prefer transit stops when searching for stations/places.
    stops = [h for h in hits if isinstance(h, dict) and h.get("type") == "STOP"]
    best = stops[0] if stops else hits[0]
    lat, lon = best.get("lat"), best.get("lon")
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
        return {"lat": float(lat), "lng": float(lon)}
    return None


def resolve_coords(
    place: str,
    coords: dict[str, float] | None,
    lang: str,
) -> dict[str, float] | None:
    """Resolve a place name or existing coordinate dict to {lat, lng}."""
    if (
        isinstance(coords, dict)
        and isinstance(coords.get("lat"), (int, float))
        and isinstance(coords.get("lng"), (int, float))
    ):
        return {"lat": float(coords["lat"]), "lng": float(coords["lng"])}

    parsed = _parse_coords(place)
    if parsed:
        return parsed

    # Prefer the shared grounding-model geocoder (handles Japanese & English
    # addresses, landmarks, and stations reliably).
    try:
        from . import weather  # pylint: disable=import-outside-toplevel

        geo = weather._geocode(place, lang)
        if geo is not None:
            return {"lat": float(geo[0]), "lng": float(geo[1])}
    except Exception as err:  # pylint: disable=broad-except
        logger.warning("transitous: model geocode failed for %r: %s", place, err)

    return _geocode_transitous(place, lang)


def _has_transit_leg(itinerary: dict[str, Any]) -> bool:
    return any(
        (leg.get("mode") or "").upper() not in _NON_TRANSIT_MODES
        for leg in itinerary.get("legs") or []
    )


def _pick_itinerary(itineraries: list[dict[str, Any]]) -> dict[str, Any] | None:
    valid = [it for it in itineraries if isinstance(it, dict) and it.get("legs")]
    if not valid:
        return None
    transit_only = [it for it in valid if _has_transit_leg(it)]
    pool = transit_only or valid
    return min(pool, key=lambda it: it.get("duration", 10**9))


def _hex_color(value: Any) -> str:
    s = str(value or "").strip().lstrip("#")
    if len(s) in (3, 6) and all(c in "0123456789abcdefABCDEF" for c in s):
        return f"#{s}"
    return ""


def _local_hhmm(iso_ts: str) -> str:
    if not iso_ts:
        return ""
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%H:%M")
    except ValueError:
        return ""


def _format_duration(seconds: int, lang: str) -> str:
    mins = max(1, round(seconds / 60))
    hrs, rem = divmod(mins, 60)
    if normalize(lang).startswith("ja"):
        if hrs and rem:
            return f"{hrs}時間{rem}分"
        if hrs:
            return f"{hrs}時間"
        return f"{mins}分"
    if hrs and rem:
        return f"{hrs} hr {rem} min"
    if hrs:
        return f"{hrs} hr"
    return f"{mins} min"


def _shape_leg(leg: dict[str, Any]) -> dict[str, Any]:
    frm = leg.get("from") or {}
    to = leg.get("to") or {}
    geom = leg.get("legGeometry") or {}
    line = (
        leg.get("routeShortName")
        or leg.get("displayName")
        or leg.get("routeLongName")
        or ""
    )
    out: dict[str, Any] = {
        "mode": (leg.get("mode") or "WALK").upper(),
        "from_name": frm.get("name") or "",
        "from_lat": frm.get("lat"),
        "from_lng": frm.get("lon"),
        "to_name": to.get("name") or "",
        "to_lat": to.get("lat"),
        "to_lng": to.get("lon"),
        "start_time": leg.get("startTime") or "",
        "end_time": leg.get("endTime") or "",
        "duration_s": int(leg.get("duration") or 0),
        "line": str(line),
        "line_long": str(leg.get("routeLongName") or ""),
        "headsign": str(leg.get("headsign") or ""),
        "agency": str(leg.get("agencyName") or ""),
        "color": _hex_color(leg.get("routeColor")),
        "text_color": _hex_color(leg.get("routeTextColor")),
        "polyline": str(geom.get("points") or ""),
        "precision": int(geom.get("precision") or 7),
    }
    if isinstance(leg.get("distance"), (int, float)):
        out["distance_m"] = round(float(leg["distance"]))
    return out


def _format_summary(
    origin: str,
    destination: str,
    transit: dict[str, Any],
    lang: str,
) -> str:
    ja = normalize(lang).startswith("ja")
    dur = _format_duration(transit["duration_s"], lang)
    dep = _local_hhmm(transit["start_time"])
    arr = _local_hhmm(transit["end_time"])
    transfers = transit["transfers"]
    time_span = f"{dep}→{arr}" if dep and arr else ""

    if ja:
        xfer = "直通" if transfers == 0 else f"乗換{transfers}回"
        head = f"{origin}から{destination}まで約{dur}（{xfer}"
        if time_span:
            head += f"、{time_span}"
        head += "）。"
    else:
        xfer = "direct" if transfers == 0 else (
            "1 transfer" if transfers == 1 else f"{transfers} transfers"
        )
        head = f"About {dur} from {origin} to {destination} ({xfer}"
        if time_span:
            head += f", {time_span}"
        head += ")."

    lines = [head]
    for leg in transit["legs"]:
        mode = leg["mode"]
        if mode in _NON_TRANSIT_MODES:
            leg_dur = _format_duration(leg["duration_s"], lang)
            if ja:
                lines.append(f"- 徒歩 {leg_dur}")
            else:
                lines.append(f"- Walk {leg_dur}")
            continue
        label = leg["line_long"] or leg["line"] or mode
        if leg["line"] and leg["line_long"] and leg["line"] not in leg["line_long"]:
            label = f"{leg['line']} ({leg['line_long']})"
        t0 = _local_hhmm(leg["start_time"])
        t1 = _local_hhmm(leg["end_time"])
        tstr = f" ({t0}–{t1})" if t0 and t1 else ""
        lines.append(f"- **{label}**: {leg['from_name']} → {leg['to_name']}{tstr}")

    return "\n".join(lines)


def plan_route(
    origin: str,
    destination: str,
    lang: str,
    origin_coords: dict[str, float] | None = None,
    destination_coords: dict[str, float] | None = None,
) -> dict[str, Any] | None:
    """Query Transitous for a public transit route between origin and destination."""
    o_coords = resolve_coords(origin, origin_coords, lang)
    d_coords = resolve_coords(destination, destination_coords, lang)
    if not o_coords or not d_coords:
        logger.warning(
            "transitous: could not resolve coords (origin=%r -> %s, dest=%r -> %s)",
            origin, o_coords, destination, d_coords,
        )
        return None

    try:
        resp = requests.get(
            PLAN_URL,
            params={
                "fromPlace": f"{o_coords['lat']},{o_coords['lng']}",
                "toPlace": f"{d_coords['lat']},{d_coords['lng']}",
                "numItineraries": 3,
                "detailedTransfers": "true",
            },
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as err:  # pylint: disable=broad-except
        logger.warning("transitous: plan request failed: %s", err)
        return None

    itineraries = payload.get("itineraries") if isinstance(payload, dict) else None
    if not isinstance(itineraries, list):
        return None

    chosen = _pick_itinerary(itineraries)
    if not chosen:
        return None

    legs = [_shape_leg(leg) for leg in chosen.get("legs") or []]
    transit = {
        "provider": "Transitous",
        "duration_s": int(chosen.get("duration") or 0),
        "transfers": int(chosen.get("transfers") or 0),
        "start_time": str(chosen.get("startTime") or ""),
        "end_time": str(chosen.get("endTime") or ""),
        "legs": legs,
    }
    return {
        "summary": _format_summary(origin, destination, transit, lang),
        "transit": transit,
        "origin_coords": o_coords,
        "destination_coords": d_coords,
    }
