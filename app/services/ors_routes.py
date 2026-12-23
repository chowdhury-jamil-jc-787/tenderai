"""OpenRouteService car routes for verified Australian tender worksites.

Only the ordered CBD and worksite coordinates leave the server. API workers
reserve calls in the existing settings table before HTTP. An unavailable
budget, missing key or failed route leaves the driving metrics unknown.
Route summaries can be reused briefly in process memory. No routes or provider
credentials are written to tender history or the shared quota record.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import logging
import math
import re
from collections import Counter
from collections import OrderedDict
from email.utils import parsedate_to_datetime
from threading import Lock
from weakref import WeakKeyDictionary
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from app.models_v2 import AppSetting
import time
from typing import Any

import httpx

from app.config import Settings
from app.normalization import STATES, digest, iso

log = logging.getLogger(__name__)
_ENDPOINT = "https://api.heigit.org/openrouteservice/v2/directions/driving-car"
_OPTIONS = {"units": "m", "geometry": False, "instructions": False}
ATTRIBUTION = "© openrouteservice.org by HeiGIT | Map data © OpenStreetMap contributors"
_QUOTA = "ors_directions_usage_v1"
_CACHE = WeakKeyDictionary()
_CACHE_LOCK = Lock()

_STATES = frozenset(STATES.values())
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


@dataclass(frozen=True)
class _Journey:
    state: str
    cbd_name: str
    origin: tuple[float, float]
    destination: tuple[float, float]
    locality: bool = False
    to_cbd: bool = False

    def inbound(self):
        return _Journey(self.state, self.cbd_name, self.destination, self.origin, self.locality, True)

    @property
    def key(self) -> str:
        # Identifies the actual routing inputs, independently of the tender ID.
        profile = "ors-driving-car-to-cbd-v1" if self.to_cbd else "ors-driving-car-v3"
        return digest([profile, self.locality, self.state, self.cbd_name, self.origin,
                       self.destination, _OPTIONS])

    def request(self):
        # ORS accepts [longitude, latitude] in travel order.
        return dict(_OPTIONS, coordinates=[list(self.origin[::-1]), list(self.destination[::-1])])


def _journey(record, refs, overrides=None, *, to_cbd=False):
    outbound = _outbound(record, refs, overrides)
    return outbound.inbound() if outbound and to_cbd else outbound


def _outbound(record, refs, overrides=None):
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
    representative = (
        _get(record, "location_precision") in ("suburb", "gazetteer_locality")
        and not _SITE_KEYS.intersection(ov)
        and _get(record, "location_source") != "manual"
        and not _get(_get(record, "location_details"), "manual", False)
    )
    return _Journey(state, name.strip(), origin, destination, representative)


def stored_route(row, cfg, refs, at, *, to_cbd=False):
    """Validate one direction even if the other direction has no route."""
    if not cfg.ors_ready or cfg.ors_cache_seconds <= 0:
        return None
    if to_cbd:
        distance, duration = "distance_to_cbd_km", "driving_duration_to_cbd_minutes"
        fingerprint, timestamp = "route_to_cbd_input_hash", "route_to_cbd_calculated_at"
    else:
        if _get(row, "distance_source") != "openrouteservice":
            return None
        distance, duration = "distance_from_cbd_km", "driving_duration_minutes"
        fingerprint, timestamp = "route_input_hash", "route_calculated_at"
    stamp = _get(row, timestamp)
    if not isinstance(stamp, datetime) or not 0 <= (at-stamp).total_seconds() < cfg.ors_cache_seconds:
        return None
    journey = _journey(row, refs, to_cbd=to_cbd)
    if not journey or journey.cbd_name != _get(row, "cbd_name"):
        return None
    if journey.key != _get(row, fingerprint):
        # Prior suburb measurements used the stricter road search. Reuse
        # them until normal expiry only when both endpoints still match.
        if not (journey.locality and _get(row, "location_precision") == "suburb"
                and replace(journey, locality=False).key == _get(row, fingerprint)):
            return None
    result = {f:_get(row, f) for f in (distance, duration, fingerprint, timestamp)}
    if any(type(v) not in (int,float) or not math.isfinite(v) or v < 0
           for v in (result[distance], result[duration])):
        return None
    if not to_cbd:
        result.update(cbd_name=journey.cbd_name, distance_source="openrouteservice")
    return result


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
    summary = first.get("summary")
    if not isinstance(summary, dict):
        raise ValueError("Missing route summary")
    metres, seconds = summary.get("distance"), summary.get("duration")
    if any(type(x) not in (float, int) or not 0 <= x <= 2_147_483_647
           for x in (metres, seconds)):
        raise ValueError("Invalid driving metrics")
    if journey.to_cbd:
        return {
            "distance_to_cbd_km": metres / 1000,
            "driving_duration_to_cbd_minutes": round(seconds / 60, 2),
            "route_to_cbd_input_hash": journey.key,
            "route_to_cbd_calculated_at": datetime.now(timezone.utc).replace(tzinfo=None),
        }
    return {
        "cbd_name": journey.cbd_name,
        "distance_from_cbd_km": metres / 1000,
        "driving_duration_minutes": round(seconds / 60, 2),
        "distance_source": "openrouteservice",
        "route_input_hash": journey.key,
        "route_calculated_at": datetime.now(timezone.utc).replace(tzinfo=None),
    }


def worksite_label(record):
    """Keep the supplied site label and add missing locality details once."""
    location = str(record.get('location') or '').strip()
    if not location and not record.get('suburb'):
        location = 'Worksite not specified'
    words = ' ' + ' '.join(location.casefold().replace(',', ' ').split()) + ' '
    locality = []
    for key in ('suburb', 'state', 'postcode'):
        part = str(record.get(key) or '').strip()
        if part and f' {part.casefold()} ' not in words:
            locality.append(part)
    if locality:
        location += (', ' if location else '') + ' '.join(locality)
    return location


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
                route_attribution=ATTRIBUTION)


def _retry_seconds(header):
    try:
        delay = int(header)
    except (TypeError, ValueError):
        try:
            delay = math.ceil(parsedate_to_datetime(header).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError, OSError, AttributeError):
            delay = 60
    return max(60, min(delay, 86400))


def _budget(db, cfg, *, pause=0):
    """Atomically reserve an attempt or extend a provider cooldown.

    One row per deployment. Rolling windows survive app restarts. No external
    calls occur in this transaction. Fail closed on a missing or busy database.
    """
    if db is None:
        return False
    try:
        with db.transaction() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = session.scalar(select(AppSetting).where(AppSetting.key == _QUOTA).with_for_update())
            if row is None:
                row = AppSetting(key=_QUOTA, value={})
                session.add(row)
            now = int(time.time() * 1000)
            until = row.value.get("until", 0)
            attempts = [ts for ts in row.value.get("ms", []) if ts > now - 86400000]
            if pause:
                until = max(until, now + pause * 1000)
            else:
                if (until > now or len(attempts) >= min(cfg.ors_max_calls_per_day, 2000)
                        or sum(ts > now - 60000 for ts in attempts) >= min(cfg.ors_max_calls_per_minute, 40)):
                    return False
                attempts.append(now)
            row.value = {"until": until, "ms": attempts}
        return True
    except (SQLAlchemyError, AttributeError, TypeError, ValueError) as exc:
        log.warning("ORS quota check failed (%s)", type(exc).__name__)
        return False


def renewal_age(cfg):
    # Start long-lived route renewals early. Public reads still enforce the original TTL.
    ttl=cfg.ors_cache_seconds
    return ttl-min(360,ttl//5) if ttl>=900 else ttl


def _cached(db, key, ttl, result=None):
    """Bounded cache per application database instance. Never cache failures."""
    if db is None or ttl <= 0:
        return None
    with _CACHE_LOCK:
        entries = _CACHE.setdefault(db, OrderedDict())
        now = time.monotonic()
        if result is not None:
            entries[key] = (now, result.copy())
            entries.move_to_end(key)
            if len(entries) > 512:
                entries.popitem(last=False)
        elif key in entries:
            saved_at, saved = entries[key]
            if now - saved_at < ttl:
                entries.move_to_end(key)
                return saved.copy()
            del entries[key]
    return None


def _road_error(data, journey):
    """Extract only recognised error codes and the problem endpoint."""
    try:
        body = json.loads(data)
    except (ValueError, RecursionError):
        return None, "unknown"
    error = _get(body, "error")
    code = _get(error, "code")
    if type(code) is not int or code not in (2009, 2010):
        return None, "unknown"
    if code == 2009:
        return code, "connection"
    text = _get(error, "message")
    indices = set(re.findall(r"\b(?:point|coordinate)\s+(\d+)\s*:", text, re.I)) if isinstance(text, str) else set()
    if indices == ({"0"} if journey.to_cbd else {"1"}):
        return code, "worksite"
    if indices == ({"1"} if journey.to_cbd else {"0"}):
        return code, "cbd"
    return code, "unknown"


class ORSRoutesService:
    """Bounded, sequential client. Instantiate once per run, never per row.

    No HTTP request is made until compute() or compute_many() is called.
    Use a context manager or call close() when done. The optional deadline is
    an absolute time.monotonic() value shared with the calling worker.
    """

    def __init__(self, cfg: Settings, *, cbd_refs=None, db=None, transport=None):
        if cbd_refs is None:
            from app.services.opportunities import CBD
            cbd_refs = CBD
        self.cfg = cfg
        self.db = db
        self.limited = set()
        self._quota_blocked = False
        self.cache_hits = 0
        self.cbd_refs = dict(cbd_refs)
        self.calls = 0
        self.failures = 0
        self.no_routes = 0
        self.diagnostics = Counter()
        self.last_miss = None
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

    def route_key(self, record, *, overrides=None, to_cbd=False) -> str | None:
        """Input fingerprint for comparing two proposed journeys, without HTTP."""
        journey = _journey(record, self.cbd_refs, overrides, to_cbd=to_cbd)
        return journey.key if journey else None

    def _request(self, journey, timeout, deadline, *, wider=False):
        if self._client is None:
            self._client = httpx.Client(transport=self._transport, trust_env=False,
                                        follow_redirects=False)
        headers = {"Authorization": self.cfg.ors_api_key.strip(), "Accept": "application/json"}
        payload = journey.request()
        if wider:
            payload["radiuses"] = [1000,350] if journey.to_cbd else [350,1000]
        with self._client.stream("POST", _ENDPOINT, headers=headers,
                                 json=payload, timeout=timeout) as response:
            # Avoid repeating credential, quota or service failures across a batch.
            if response.status_code in (401, 403, 429) or response.status_code >= 500:
                self._paused = True
                self._quota_blocked = response.status_code == 429
                _budget(self.db, self.cfg, pause=_retry_seconds(response.headers.get("Retry-After")))
            # Only ORS code 2010 (no nearby road) at the worksite may expand
            # a representative locality search. Never move a precise/manual site.
            inspect_error = response.status_code in (400, 404)
            if not inspect_error:
                response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes():
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("Route budget expired")
                if len(data) + len(chunk) > 65536:
                    raise ValueError("Oversized route response")
                data.extend(chunk)
            if inspect_error:
                code, side = _road_error(data, journey)
                if code is None:
                    if response.status_code == 404:
                        self.diagnostics["ors_unknown_404"] += 1
                    response.raise_for_status()
                if wider or not journey.locality or side != "worksite" or code != 2010:
                    self.last_miss = code
                    self.diagnostics[f"ors_{code}_{side}"] += 1
                    log.info("Driving route unavailable (HTTP %d, ORS %d, %s, %s, wider=%s)",
                             response.status_code, code, side,
                             "to_cbd" if journey.to_cbd else "from_cbd", wider)
                    return None
        if inspect_error:
            if (self.calls >= self.cfg.ors_max_calls_per_run
                    or (deadline is not None and deadline-time.monotonic()<1)
                    or not _budget(self.db,self.cfg)):
                self.limited.add(journey.key)
                return None
            self.calls += 1
            if deadline is not None:
                timeout = min(timeout, max(0.1, deadline-time.monotonic()))
            self.diagnostics["ors_wider_attempts"] += 1
            result = self._request(journey,timeout,deadline,wider=True)
            if result is not None:
                self.diagnostics["ors_wider_successes"] += 1
            return result
        return _parse(json.loads(data), journey)

    def _compute(self, journey, deadline):
        self.last_miss = None
        if journey is None or not self.cfg.ors_ready:
            self.skipped += 1
            return None
        key = journey.key
        cached = _cached(self.db, key, renewal_age(self.cfg))
        if cached is not None:
            self.cache_hits += 1
            return cached
        if self._paused or self.calls >= self.cfg.ors_max_calls_per_run:
            if self._quota_blocked or self.calls >= self.cfg.ors_max_calls_per_run:
                self.limited.add(key)
            self.skipped += 1
            return None
        if deadline is not None and (not math.isfinite(deadline) or deadline - time.monotonic() < 1):
            self.skipped += 1
            return None
        if not _budget(self.db, self.cfg):
            self._paused = self._quota_blocked = True
            self.limited.add(key)
            self.skipped += 1
            return None
        timeout = self.cfg.ors_timeout_seconds
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                self.skipped += 1
                return None
        self.calls += 1
        try:
            result = self._request(journey, timeout, deadline)
        except (httpx.HTTPError, ValueError, TypeError, TimeoutError, OSError, RecursionError) as exc:
            self.failures += 1
            if self._quota_blocked:
                self.limited.add(key)
            if isinstance(exc, (httpx.TransportError, TimeoutError, OSError)):
                self._paused = True
            # Never log the key, coordinates, tender contents or response body.
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            log.warning("Driving route unavailable (%s, HTTP %s)", type(exc).__name__, status or "n/a")
            return None
        if result is None:
            self.no_routes += 1
        else:
            _cached(self.db, key, self.cfg.ors_cache_seconds, result)
        return result

    def compute(self, record, *, overrides=None, to_cbd=False, deadline: float | None = None) -> dict | None:
        """Return road distance and duration, or None. The input is never edited."""
        return self._compute(_journey(record, self.cbd_refs, overrides, to_cbd=to_cbd), deadline)

    def compute_many(self, records: Iterable, *, to_cbd=False, deadline: float | None = None) -> list:
        """One result per input in order. Coalesce identical journeys in this batch."""
        results = []
        first_index = {}
        for record in records:
            journey = _journey(record, self.cbd_refs, to_cbd=to_cbd)
            if journey is not None and journey in first_index:
                self.duplicates += 1
                first = results[first_index[journey]]
                results.append(first.copy() if first is not None else None)
                continue
            if journey is not None:
                first_index[journey] = len(results)
            results.append(self._compute(journey, deadline))
        return results
