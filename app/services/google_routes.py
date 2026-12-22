"""Google Routes API road distances for Australian tender worksites.

Use one service per sequential worker run or list request. Pass the current
opportunity settings' "cbd" mapping, including an empty mapping if all CBD
references have been removed. Omit cbd_refs only for the built-in defaults.

    with GoogleRoutesService(cfg, cbd_refs=settings["cbd"]) as service:
        results = service.compute_many(records, deadline=deadline)
        for record, route in zip(records, results):
            if route is not None:
                record.update(api_fields(route))  # presentation copy only

compute() and compute_many() accept dictionaries or loaded Tender/NTTender
instances. Supply an opportunity's overrides via compute(..., overrides=...)
or the record's "overrides" mapping. A manual distance takes precedence.
None means no usable driving route. Never substitute an office distance or
a straight-line estimate. A verified suburb point gives a route to that
representative point, so display the location precision with the result.

This module does not write to the database or maintain a route-result cache.
Observe the applicable Google Maps display and data retention requirements.
https://developers.google.com/maps/documentation/routes/policies
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import math
import re
import time
from typing import Any

import httpx

from app.config import Settings
from app.normalization import STATES, digest, iso

log = logging.getLogger(__name__)
_ENDPOINT = "https://routes.googleapis.com/directions/v2:computeRoutes"
_MASK = "routes.distanceMeters,routes.duration"
_OPTIONS = {
    "travelMode": "DRIVE",
    "routingPreference": "TRAFFIC_UNAWARE",
    "computeAlternativeRoutes": False,
    "units": "METRIC",
}
_STATES = frozenset(STATES.values())
_DURATION = re.compile(r"([0-9]{1,12}(?:\.[0-9]{1,9})?)s")
_ORIGIN_KEYS = {"cbd_name", "cbd_latitude", "cbd_longitude"}
_SITE_KEYS = {"state", "country", "location", "latitude", "longitude", "suburb", "postcode"}


def _get(obj, field, default=None):
    if isinstance(obj, Mapping):
        return obj.get(field, default)
    return getattr(obj, field, default)


def _state(value):
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return STATES.get(text.casefold(), text.upper())


def _point(lat, lon):
    # Use the same Australian coordinate envelope as the location resolver.
    if any(type(x) not in (float, int) for x in (lat, lon)):
        return None
    if not (-45 <= lat <= -9 and 110 <= lon <= 155):
        return None
    return float(lat), float(lon)


def _waypoint(point):
    return {"location": {"latLng": {"latitude": point[0], "longitude": point[1]}}}


@dataclass(frozen=True)
class _Journey:
    state: str
    cbd_name: str
    origin: tuple[float, float]
    destination: tuple[float, float]

    @property
    def key(self) -> str:
        # Identifies the actual routing inputs, independently of the tender ID.
        return digest(["google-routes-v2", self.state, self.cbd_name, self.origin,
                       self.destination, _OPTIONS])

    def request(self):
        return dict(_OPTIONS, origin=_waypoint(self.origin),
                    destination=_waypoint(self.destination))


def _journey(record, refs, overrides=None):
    ov = _get(record, "overrides") if overrides is None else overrides
    if ov is None:
        ov = {}
    if not isinstance(ov, Mapping):
        return None
    manual = _get(record, "manual_fields") or ()
    if not isinstance(manual, (list, tuple, set, frozenset)):
        return None
    if ("distance_from_cbd_km" in ov or "distance_from_cbd_km" in manual
            or _get(record, "distance_source") == "manual"
            or _get(record, "cbd_distance_origin") == "manual"):
        return None

    # Flattened mobile records expose the edited field names separately.
    # Reconstruct those edits so a renamed CBD or a moved site cannot route
    # using stale coordinates from an earlier version of the tender.
    edited = (_ORIGIN_KEYS | _SITE_KEYS).intersection(manual)
    if edited:
        ov = {**{k: _get(record, k) for k in edited}, **ov}

    country = ov.get("country", _get(record, "country") or "Australia")
    if not isinstance(country, str) or country.strip().upper() not in {"AU", "AUS", "AUSTRALIA"}:
        return None
    state = _state(ov.get("state", _get(record, "state")))
    if state not in _STATES:
        return None

    # A state or site edit without a fresh coordinate pair invalidates the old point.
    if _SITE_KEYS.intersection(ov):
        destination = _point(ov.get("latitude"), ov.get("longitude"))
    else:
        if _get(record, "location_verified") is not True:
            return None
        if _get(record, "location_precision") == "multiple":
            return None
        details = _get(record, "location_details")
        if details is not None:
            if not isinstance(details, Mapping) or details.get("verified") is False:
                return None
            if details.get("state") and _state(details["state"]) != state:
                return None
            sites = details.get("sites")
            if sites is not None and (not isinstance(sites, (list, tuple)) or len(sites) != 1):
                return None
        destination = _point(_get(record, "latitude"), _get(record, "longitude"))
    if destination is None:
        return None

    # A custom name without coordinates must never silently use the state capital.
    if _ORIGIN_KEYS.intersection(ov):
        origin = _point(ov.get("cbd_latitude"), ov.get("cbd_longitude"))
        name = ov.get("cbd_name", "Custom CBD reference")
    else:
        ref = refs.get(state)
        if not isinstance(ref, Mapping):
            return None
        origin = _point(ref.get("latitude"), ref.get("longitude"))
        name = ref.get("name")
    if origin is None or not isinstance(name, str) or not 1 <= len(name.strip()) <= 160:
        return None
    return _Journey(state, name.strip(), origin, destination)


def _parse(payload, journey):
    """Read one recommended driving route. Missing metrics are not zero."""
    if not isinstance(payload, dict) or "error" in payload:
        raise ValueError("Unexpected route response")
    routes = payload.get("routes", [])
    if not isinstance(routes, list):
        raise ValueError("Invalid routes")
    if not routes:
        return None
    first = routes[0]
    if not isinstance(first, dict):
        raise ValueError("Invalid route")
    metres = first.get("distanceMeters")
    duration = first.get("duration")
    if type(metres) is not int or not 0 <= metres <= 2_147_483_647:
        raise ValueError("Invalid route distance")
    match = _DURATION.fullmatch(duration) if isinstance(duration, str) else None
    if not match:
        raise ValueError("Invalid route duration")
    return {
        "cbd_name": journey.cbd_name,
        "distance_from_cbd_km": metres / 1000,
        "driving_duration_minutes": round(float(match[1]) / 60, 2),
        "distance_source": "google_routes",
        "route_input_hash": journey.key,
        "route_calculated_at": datetime.now(timezone.utc).replace(tzinfo=None),
    }


def api_fields(route: Mapping | None) -> dict[str, Any]:
    """JSON-safe response fields. Do not apply these over manual distances."""
    if route is None:
        return dict(distance_from_cbd_km=None, driving_duration_minutes=None,
                    distance_type=None, distance_source=None, route_calculated_at=None,
                    route_attribution=None)
    return dict(cbd_name=route["cbd_name"],
                distance_from_cbd_km=route["distance_from_cbd_km"],
                driving_duration_minutes=route["driving_duration_minutes"],
                distance_type="driving", distance_source=route["distance_source"],
                route_calculated_at=iso(route["route_calculated_at"]),
                route_attribution="Google Maps")


class GoogleRoutesService:
    """Bounded, sequential client. Instantiate once per run, never per row.

    No HTTP request is made until compute() or compute_many() is called.
    Use a context manager or call close() when done. The optional deadline is
    an absolute time.monotonic() value shared with the calling worker.
    """

    def __init__(self, cfg: Settings, *, cbd_refs=None, transport=None):
        if cbd_refs is None:
            from app.services.opportunities import CBD
            cbd_refs = CBD
        self.cfg = cfg
        self.cbd_refs = dict(cbd_refs)
        self.calls = 0
        self.failures = 0
        self.no_routes = 0
        self.skipped = 0
        self.duplicates = 0
        self._paused = False
        self._transport = transport
        self._client = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        if self._client is not None:
            self._client.close()
            self._client = None

    def route_key(self, record, *, overrides=None) -> str | None:
        """Input fingerprint for comparing two proposed journeys, without HTTP."""
        journey = _journey(record, self.cbd_refs, overrides)
        return journey.key if journey else None

    def _request(self, journey, timeout, deadline):
        if self._client is None:
            self._client = httpx.Client(transport=self._transport, trust_env=False,
                                        follow_redirects=False)
        headers = {"X-Goog-Api-Key": self.cfg.google_routes_api_key.strip(),
                   "X-Goog-FieldMask": _MASK}
        with self._client.stream("POST", _ENDPOINT, headers=headers,
                                 json=journey.request(), timeout=timeout) as response:
            # Avoid repeating credential, quota or service failures across a batch.
            if response.status_code in (401, 403, 404, 429) or response.status_code >= 500:
                self._paused = True
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes():
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("Route budget expired")
                if len(data) + len(chunk) > 65536:
                    raise ValueError("Oversized route response")
                data.extend(chunk)
        return _parse(json.loads(data), journey)

    def _compute(self, journey, deadline):
        if (journey is None or not self.cfg.google_routes_ready or self._paused
                or self.calls >= self.cfg.google_routes_max_calls_per_run):
            self.skipped += 1
            return None
        timeout = self.cfg.google_routes_timeout_seconds
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if not math.isfinite(remaining) or remaining < 1:
                self.skipped += 1
                return None
            timeout = min(timeout, remaining)
        self.calls += 1
        try:
            result = self._request(journey, timeout, deadline)
        except (httpx.HTTPError, ValueError, TypeError, TimeoutError, OSError, RecursionError) as exc:
            self.failures += 1
            if isinstance(exc, (httpx.TransportError, TimeoutError, OSError)):
                self._paused = True
            # Never log the key, coordinates, tender contents or response body.
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            log.warning("Driving route unavailable (%s, HTTP %s)", type(exc).__name__, status or "n/a")
            return None
        if result is None:
            self.no_routes += 1
        return result

    def compute(self, record, *, overrides=None, deadline: float | None = None) -> dict | None:
        """Return road distance and duration, or None. The input is never edited."""
        return self._compute(_journey(record, self.cbd_refs, overrides), deadline)

    def compute_many(self, records: Iterable, *, deadline: float | None = None) -> list:
        """One result per input in order. Coalesce identical journeys in this batch."""
        results = []
        first_index = {}
        for record in records:
            journey = _journey(record, self.cbd_refs)
            if journey is not None and journey in first_index:
                self.duplicates += 1
                first = results[first_index[journey]]
                results.append(first.copy() if first is not None else None)
                continue
            if journey is not None:
                first_index[journey] = len(results)
            results.append(self._compute(journey, deadline))
        return results
