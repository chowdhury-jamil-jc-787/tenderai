"""Deployment configuration; secrets never appear in settings repr."""

from __future__ import annotations

import json
import math
import os
import re

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from sqlalchemy.engine import URL, make_url


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_GEMINI_MODEL = 'gemini-3.1-flash-lite'
WA_HOST = 'www.tenders.wa.gov.au'
WA_URL = ('https://' + WA_HOST + '/watenders/tender/search/tender-search.action'
          '?action=advanced-tender-search-new-tenders')


# =========================================================
# ENVIRONMENT VARIABLE HELPERS
# =========================================================

def env(name, default=None):
    value = os.getenv(name, default)

    if value is None:
        raise ValueError(f"Missing {name}; configure .env")

    return value


def number(name, default, low, high):
    try:
        value = int(env(name, str(default)))
    except ValueError:
        raise ValueError(
            f"{name} must be an integer"
        ) from None

    if not low <= value <= high:
        raise ValueError(
            f"{name} must be between {low} and {high}"
        )

    return value


def decimal(name, default, low, high):
    try:
        value = float(env(name, str(default)))
    except (ValueError, TypeError):
        raise ValueError(
            f"{name} must be a number"
        ) from None

    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(
            f"{name} must be between {low} and {high}"
        )

    return value


def optional_decimal(name, low, high):
    if not env(name, '').strip():
        return None

    return decimal(name, 0, low, high)


def flag(name, default=False):
    value = env(
        name,
        str(default)
    ).strip().lower()

    if value not in {'true', 'false', '1', '0'}:
        raise ValueError(
            f"{name} must be true or false"
        )

    return value in {'true', '1'}


def gemini_model_name() -> str:
    # Accept either the short model ID or the Google models/ resource prefix.
    name = env('GEMINI_MODEL', '').strip().removeprefix('models/')
    if not name:
        return DEFAULT_GEMINI_MODEL
    if not re.fullmatch(r'gemini-[A-Za-z0-9][A-Za-z0-9._-]{0,119}', name):
        raise ValueError('GEMINI_MODEL must be a Gemini model ID')
    return name


def csv(name):
    return tuple(
        dict.fromkeys(
            x.strip()
            for x in env(name, '').split(',')
            if x.strip()
        )
    )


# =========================================================
# COLLECTION CATEGORY CONFIGURATION
# =========================================================

def collection_categories():
    """
    JSON category configuration takes priority.

    VendorPanel category names contain commas, so splitting
    them using a normal CSV parser would produce incorrect
    category names.

    Legacy COLLECT_CATEGORIES remains supported.
    """

    raw = env(
        'COLLECT_CATEGORIES_JSON',
        ''
    ).strip()

    if not raw:
        return csv('COLLECT_CATEGORIES')

    try:
        values = json.loads(raw)

    except ValueError:
        raise ValueError(
            'COLLECT_CATEGORIES_JSON must be a JSON array of strings'
        ) from None

    if not isinstance(values, list) or any(
        not isinstance(x, str) or not x.strip()
        for x in values
    ):
        raise ValueError(
            'COLLECT_CATEGORIES_JSON must be a JSON array '
            'of nonempty strings'
        )

    # Remove duplicates without changing original category names.

    unique = {}

    for value in values:
        value = value.strip()

        unique.setdefault(
            value.casefold(),
            value
        )

    return tuple(unique.values())


# =========================================================
# HTTPS VALIDATION
# =========================================================

def https_host(url):
    try:
        p = urlsplit(url)

        if (
            p.scheme == 'https'
            and p.hostname
            and p.username is None
            and p.password is None
            and p.port in (None, 443)
        ):
            return p.hostname.lower()

    except (ValueError, TypeError):
        pass

    raise ValueError(
        'Source must use HTTPS without credentials or custom port'
    )


# =========================================================
# TENDER WEBSITE CONFIGURATION
# =========================================================

@dataclass(frozen=True)
class Source:

    id: str
    name: str
    format: str
    website: str

    url: str = ''
    enabled: bool = False

    timezone: str = 'Australia/Sydney'

    interval_seconds: int = 3600

    allowed_hosts: tuple[str, ...] = ()

    attribution: str = ''

    default_status: str = 'unknown'

    options: dict = field(
        default_factory=dict,
        repr=False
    )

    @classmethod
    def parse(cls, item):

        if not isinstance(item, dict):
            raise ValueError(
                'Source entries must be JSON objects'
            )

        try:
            obj = cls(**item)

            if not re.fullmatch(
                r'[a-z][a-z0-9_-]{0,59}',
                obj.id
            ):
                raise ValueError('Invalid source ID')
            if obj.id == 'manual':
                raise ValueError('Source ID manual is reserved for user-created opportunities')

            if (
                not isinstance(obj.name, str)
                or not obj.name.strip()
                or len(obj.name) > 200
            ):
                raise ValueError('Invalid source name')

            if obj.format not in {
                'rss',
                'json',
                'nt_html',
                'wa_html', 'vic_html',
                'tas_html',
                'qld_json',
                'sa_html', 'sl360_public', 'tamworth_html',
                'deferred'
            }:
                raise ValueError(
                    'Unknown tender adapter format'
                )

            if obj.format in ('sa_html','sl360_public','tamworth_html'):
                from app.adapters.portal_notices import PORTALS
                if PORTALS.get(obj.id) != (obj.format,obj.url,obj.timezone):
                    raise ValueError('Unexpected portal endpoint, source or timezone')
                if tuple(obj.allowed_hosts) != (https_host(obj.url),):
                    raise ValueError('Unexpected portal allowlist')
            if obj.format == 'vic_html':
                from app.adapters.vic_html import SEARCH_URL, HOST
                if (obj.id != 'vic_tenders' or obj.url != SEARCH_URL
                        or obj.timezone != 'Australia/Melbourne' or obj.default_status != 'open'
                        or any(host != HOST for host in obj.allowed_hosts)):
                    raise ValueError('VIC requires the public electrical tender search')

            if obj.format == 'wa_html':
                if (obj.id != 'wa_tenders' or obj.url != WA_URL
                        or obj.timezone != 'Australia/Perth' or obj.default_status != 'open'
                        or any(host != WA_HOST for host in obj.allowed_hosts)):
                    raise ValueError('WA requires the public New This Week search')

            if obj.format == 'nt_html':
                if (obj.id != 'nt_tenders' or obj.url != 'https://tendersonline.nt.gov.au/Tender/SearchResults/Current?category=4&size=5&page=1'
                        or obj.timezone != 'Australia/Darwin' or obj.default_status != 'open'
                        or any(h != 'tendersonline.nt.gov.au' for h in obj.allowed_hosts)):
                    raise ValueError('NT HTML adapter requires the fixed category 4 public endpoint')

            if obj.format == 'tas_html':
                from app.adapters.tas_html import SEARCH_URL, HOST

                if (
                    obj.id != 'tas_tenders'
                    or obj.url != SEARCH_URL
                    or obj.timezone != 'Australia/Hobart'
                    or obj.default_status != 'open'
                    or any(host != HOST for host in obj.allowed_hosts)
                ):
                    raise ValueError(
                        'TAS requires the public Open for Bids endpoint'
                    )

            if obj.format == 'qld_json':

                from app.adapters.qld_json import SEARCH_URL, HOST

                if (
                    obj.id != 'qld_tenders'
                    or obj.url != SEARCH_URL
                    or obj.timezone != 'Australia/Brisbane'
                    or obj.default_status != 'open'
                    or any(
                        host != HOST
                        for host in obj.allowed_hosts
                    )
                ):
                    raise ValueError(
                        'QLD requires the public JSON search endpoint'
                    )

            if (
                type(obj.enabled) is not bool
                or type(obj.interval_seconds) is not int
                or not 60 <= obj.interval_seconds <= 2592000
            ):
                raise ValueError(
                    'Invalid enabled flag or collection interval'
                )

            if obj.enabled and obj.format == 'deferred':
                raise ValueError(
                    'Deferred source cannot be enabled'
                )

            if obj.format != 'deferred' and not obj.url:
                raise ValueError(
                    'Structured sources require a public endpoint'
                )

            if (
                not isinstance(obj.options, dict)
                or not isinstance(
                    obj.allowed_hosts,
                    (tuple, list)
                )
            ):
                raise ValueError(
                    'Invalid source options or hosts'
                )

            if obj.default_status not in {
                'open',
                'closed',
                'cancelled',
                'awarded',
                'unknown'
            }:
                raise ValueError(
                    'Invalid source default status'
                )

            ZoneInfo(obj.timezone)

            https_host(obj.website)

            hosts = (
                [https_host(obj.url)]
                if obj.url
                else []
            )

            for host in obj.allowed_hosts:

                if (
                    not isinstance(host, str)
                    or not re.fullmatch(
                        r'[a-zA-Z0-9.-]+',
                        host
                    )
                ):
                    raise ValueError(
                        'Allowed hosts must be exact DNS names'
                    )

                hosts.append(host.lower())

            return cls(
                **{
                    **item,
                    'allowed_hosts': tuple(
                        dict.fromkeys(hosts)
                    )
                }
            )

        except (TypeError, ValueError, KeyError):
            raise ValueError(
                'Invalid SOURCES_JSON entry; check ID, URL, '
                'format, timezone and options'
            ) from None


# =========================================================
# CENTRAL APPLICATION SETTINGS
# =========================================================

@dataclass(frozen=True)
class Settings:

    # Database and API authentication

    database_url: URL = field(repr=False)

    admin_key: str = field(repr=False)

    read_key: str = field(repr=False)

    sources: dict[str, Source]

    # Application

    host: str = '127.0.0.1'
    port: int = 8080
    log_level: str = 'INFO'

    cors_origins: tuple[str, ...] = ()

    # Database

    pool_size: int = 2
    max_overflow: int = 1
    pool_recycle: int = 300
    pool_timeout: int = 15

    db_connect_timeout: int = 10
    db_read_timeout: int = 90
    db_lock_timeout: int = 20

    # HTTP collection

    http_timeout: int = 25
    fetch_budget: int = 180

    max_bytes: int = 10_000_000
    max_pages: int = 30
    max_records: int = 10000

    delay_ms: int = 750

    user_agent: str = 'TenderAPI/1.0'

    # Scheduler and background jobs

    lease_seconds: int = 900
    retry_seconds: int = 300
    poll_seconds: int = 30

    # API and database processing

    page_size: int = 100
    batch_size: int = 250
    web_threads: int = 4

    # Existing collection filters

    keywords: tuple[str, ...] = ()
    states: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()

    include_unknown: bool = True

    # -----------------------------------------------------
    # NEW: Business and geographical filters
    # -----------------------------------------------------

    country: str = ''

    # Zero disables radius filtering.
    radius_km: float = 0.0

    base_address: str = ''

    electrical_only: bool = False

    # Optional verified coordinates.
    # Avoid geocoding the company address repeatedly.

    base_latitude: float | None = None
    base_longitude: float | None = None

    # Provider approval is required before one-minute external polling.
    vendorpanel_min_interval: int = 3600
    legacy_keys_enabled: bool = True
    geo_checks_per_run: int = 12
    # Explicit deployment policy. Bare Settings remains compatible with older integrations.
    electrical_ingest: bool = False
    daily_collection: bool = False
    retention_days: int = 0
    nt_workflow: bool = False

    # Optional worksite extraction and CBD-to-worksite driving routes.
    # Keep both providers independent so a known site can skip Gemini.
    gemini_api_key: str = field(default='', repr=False)
    ors_api_key: str = field(default='', repr=False)
    gemini_model: str = DEFAULT_GEMINI_MODEL
    gemini_location_enabled: bool = False
    ors_enabled: bool = False
    gemini_timeout_seconds: int = 15
    ors_timeout_seconds: int = 10
    gemini_max_calls_per_run: int = 20
    ors_max_calls_per_run: int = 20
    ors_max_calls_per_minute: int = 35
    ors_max_calls_per_day: int = 1800
    ors_cache_seconds: int = 3600
    # Settings.load enables the worker pipeline. Explicit in-process configurations
    # without a worker retain the synchronous API for backwards compatibility.
    enrich_after_fetch: bool = False
    vendorpanel_marketplace: bool = False

    @property
    def gemini_location_ready(self) -> bool:
        return (self.gemini_location_enabled and bool(self.gemini_api_key.strip())
                and self.gemini_max_calls_per_run > 0)

    @property
    def ors_ready(self) -> bool:
        key = self.ors_api_key.strip()
        return (self.ors_enabled and bool(key) and key.isascii() and key.isprintable()
                and not any(c.isspace() for c in key) and not key.upper().startswith('YOUR_')
                and self.ors_max_calls_per_run > 0 and self.ors_max_calls_per_minute > 0
                and self.ors_max_calls_per_day > 0)

    # =====================================================
    # LOAD CONFIGURATION
    # =====================================================

    @classmethod
    def load(cls):

        load_dotenv(
            os.getenv(
                'ENV_FILE',
                str(ROOT / '.env')
            ),
            override=False
        )

        # -------------------------------------------------
        # Database connection
        # -------------------------------------------------

        override = env(
            'DATABASE_URL',
            ''
        ).strip()

        if override:

            try:
                url = make_url(override)

            except Exception:
                raise ValueError(
                    'Invalid DATABASE_URL'
                ) from None

            if (
                url.get_backend_name()
                not in {'sqlite', 'mysql'}

                or (
                    url.get_backend_name() == 'mysql'
                    and url.drivername != 'mysql+pymysql'
                )
            ):
                raise ValueError(
                    'Use mysql+pymysql or SQLite for tests'
                )

        else:

            url = URL.create(
                'mysql+pymysql',

                username=env('DB_USER'),

                password=env('DB_PASSWORD'),

                host=env(
                    'DB_HOST',
                    '127.0.0.1'
                ),

                port=number(
                    'DB_PORT',
                    3306,
                    1,
                    65535
                ),

                database=env('DB_NAME'),

                query={
                    'charset': 'utf8mb4'
                }
            )

        # -------------------------------------------------
        # API authentication
        # -------------------------------------------------

        admin = env('API_ADMIN_KEY')
        read = env('API_READ_KEY')

        if (
            min(len(admin), len(read)) < 24
            or admin == read
            or any(
                c.isspace()
                for c in admin + read
            )
        ):
            raise ValueError(
                'Use two distinct API keys of at least '
                '24 non-whitespace characters; run setup_env.py'
            )

        # -------------------------------------------------
        # Website sources
        # -------------------------------------------------

        try:
            raw = json.loads(
                env('SOURCES_JSON')
            )

            if not isinstance(raw, list):
                raise ValueError()

        except ValueError:
            raise ValueError(
                'SOURCES_JSON must be a JSON array'
            ) from None

        sources = {}

        for item in raw:

            # Upgrade the old WA placeholder without enabling it behind the
            # operator's back. configure-source can then enable it in the DB.
            if (isinstance(item, dict) and item.get('id') == 'wa_tenders'
                    and item.get('format') == 'deferred' and not item.get('url')):
                item = dict(item, format='wa_html', url=WA_URL, timezone='Australia/Perth',
                            default_status='open', allowed_hosts=[WA_HOST])
            # Upgrade only endpoint-free placeholders from the original catalogue.
            # Never turn on an explicitly disabled adapter or override DB settings.
            if (isinstance(item, dict) and item.get('format') == 'deferred'
                    and not item.get('url') and item.get('enabled', False) is False
                    and item.get('id') in ('qld_tenders', 'tas_tenders')):
                if item['id'] == 'qld_tenders':
                    from app.adapters import qld_json as adapter
                    fmt, zone = 'qld_json', 'Australia/Brisbane'
                else:
                    from app.adapters import tas_html as adapter
                    fmt, zone = 'tas_html', adapter.TIMEZONE
                item = dict(item, format=fmt, enabled=True, timezone=zone,
                            website='https://' + adapter.HOST + '/',
                            url=adapter.SEARCH_URL, allowed_hosts=[adapter.HOST],
                            default_status='open')
            if isinstance(item, dict) and item.get('format') == 'deferred':
                if item.get('id') == 'sa_tenders' and 'timezone' not in item:
                    item = dict(item, timezone='Australia/Adelaide')
                if item.get('id') == 'sl360' and item.get('website') == 'https://public.sl360.au/request/open':
                    item = dict(item, website='https://public.sl360.au/request/all')
            if (isinstance(item,dict) and item.get('format')=='deferred' and not item.get('url')
                    and item.get('enabled',False) is False and item.get('id') in ('sl360','sa_tenders','tenderlink_tamworth')):
                from app.adapters.portal_notices import PORTALS
                fmt,portal_url,zone=PORTALS[item['id']]
                # Migrate only the known original catalogue placeholders.
                if https_host(item['website']) in {https_host(portal_url),
                        'www.contracts.sa.gov.au' if item['id']=='sa_tenders' else https_host(portal_url)}:
                    item=dict(item,format=fmt,url=portal_url,timezone=zone,enabled=True,
                              allowed_hosts=[https_host(portal_url)],default_status='open')
            spec = Source.parse(item)

            if spec.id in sources:
                raise ValueError(
                    'Duplicate source ID'
                )

            sources[spec.id] = spec

        # The older VPS catalogue has an NT placeholder with no endpoint.
        # Match the category 4 adapter used on Windows. Leave configured
        # sources untouched, including an explicitly disabled nt_html entry.
        nt = sources.get('nt_tenders')
        if nt is not None and nt.format == 'deferred' and not nt.url:
            from app.adapters import nt_html

            sources[nt.id] = Source.parse({
                'id': nt.id,
                'name': nt.name,
                'website': nt_html.BASE + '/Tender/Search/Current',
                'format': 'nt_html',
                'url': nt_html.page_url(1),
                'allowed_hosts': [nt_html.HOST],
                'timezone': 'Australia/Darwin',
                'default_status': 'open',
                'interval_seconds': nt.interval_seconds,
                'attribution': nt.attribution or 'NT Government public tender listings',
                'enabled': True,
            })

        # Older TenderMate deployments either omitted Victoria from the
        # AusTender catalogue or carried a disabled, endpoint-free placeholder.
        # Resolve that legacy state in memory. Keep configured sources (even
        # when disabled) and let the database apply its usual overrides.
        vic = sources.get('vic_tenders')
        if ((vic is None and 'austender' in sources) or
                (vic is not None and vic.format == 'deferred' and not vic.url)):
            from app.adapters.vic_html import BASE, HOST, SEARCH_URL, TIMEZONE

            sources['vic_tenders'] = Source.parse({
                'id': 'vic_tenders',
                'name': vic.name if vic else 'Buying for Victoria',
                'website': BASE + '/',
                'format': 'vic_html',
                'url': SEARCH_URL,
                'allowed_hosts': [HOST],
                'timezone': TIMEZONE,
                'default_status': 'open',
                'interval_seconds': vic.interval_seconds if vic else 3600,
                'enabled': True,
            })

        # -------------------------------------------------
        # Collection execution limits
        # -------------------------------------------------

        timeout = number(
            'HTTP_TIMEOUT_SECONDS',
            25,
            1,
            120
        )

        budget = number(
            'FETCH_BUDGET_SECONDS',
            180,
            10,
            3600
        )

        lease = number(
            'JOB_LEASE_SECONDS',
            900,
            90,
            86400
        )

        if lease <= budget + timeout + 120:

            raise ValueError(
                'JOB_LEASE_SECONDS must exceed '
                'FETCH_BUDGET_SECONDS + HTTP_TIMEOUT_SECONDS + 120'
            )

        # -------------------------------------------------
        # Logging
        # -------------------------------------------------

        level = env(
            'LOG_LEVEL',
            'INFO'
        ).upper()

        if level not in {
            'DEBUG',
            'INFO',
            'WARNING',
            'ERROR',
            'CRITICAL'
        }:
            raise ValueError(
                'Invalid LOG_LEVEL'
            )

        # -------------------------------------------------
        # Australian state filters
        # -------------------------------------------------

        states = tuple(
            x.upper()
            for x in csv('COLLECT_STATES')
        )

        if any(
            x not in {
                'ACT',
                'NSW',
                'NT',
                'QLD',
                'SA',
                'TAS',
                'VIC',
                'WA'
            }
            for x in states
        ):
            raise ValueError(
                'COLLECT_STATES must contain Australian state codes'
            )

        # -------------------------------------------------
        # Tender status filters
        # -------------------------------------------------

        statuses = tuple(
            x.lower()
            for x in csv('COLLECT_STATUSES')
        )

        if any(
            x not in {
                'open',
                'closed',
                'cancelled',
                'awarded',
                'unknown'
            }
            for x in statuses
        ):
            raise ValueError(
                'Invalid COLLECT_STATUSES'
            )

        # -------------------------------------------------
        # Country filter
        # -------------------------------------------------

        country = env(
            'COLLECT_COUNTRY',
            ''
        ).strip()

        # -------------------------------------------------
        # Geographic radius filter
        # -------------------------------------------------

        radius_km = decimal(
            'COLLECT_RADIUS_KM',
            0,
            0,
            20000
        )

        base_address = env(
            'COLLECT_BASE_ADDRESS',
            ''
        ).strip()

        base_latitude = optional_decimal(
            'COLLECT_BASE_LATITUDE',
            -90,
            90
        )

        base_longitude = optional_decimal(
            'COLLECT_BASE_LONGITUDE',
            -180,
            180
        )

        # Both coordinates must be supplied together.

        if (
            (base_latitude is None)
            != (base_longitude is None)
        ):
            raise ValueError(
                'Configure both COLLECT_BASE_LATITUDE '
                'and COLLECT_BASE_LONGITUDE, or neither'
            )

        # Radius filtering requires a reference location.

        if (
            radius_km > 0
            and not base_address
            and base_latitude is None
        ):
            raise ValueError(
                'COLLECT_RADIUS_KM requires COLLECT_BASE_ADDRESS '
                'or both base coordinates'
            )

        # =================================================
        # BUILD SETTINGS
        # =================================================

        return cls(

            database_url=url,

            admin_key=admin,
            read_key=read,

            sources=sources,

            # Application

            host=env(
                'APP_HOST',
                '127.0.0.1'
            ),

            port=number(
                'APP_PORT',
                8080,
                1,
                65535
            ),

            log_level=level,

            cors_origins=csv('CORS_ORIGINS'),

            # Database

            pool_size=number(
                'DB_POOL_SIZE',
                2,
                1,
                20
            ),

            max_overflow=number(
                'DB_MAX_OVERFLOW',
                1,
                0,
                20
            ),

            pool_recycle=number(
                'DB_POOL_RECYCLE_SECONDS',
                300,
                1,
                86400
            ),

            pool_timeout=number(
                'DB_POOL_TIMEOUT_SECONDS',
                15,
                1,
                600
            ),

            db_connect_timeout=number(
                'DB_CONNECT_TIMEOUT_SECONDS',
                10,
                1,
                120
            ),

            db_read_timeout=number(
                'DB_READ_TIMEOUT_SECONDS',
                90,
                1,
                3600
            ),

            db_lock_timeout=number(
                'DB_LOCK_WAIT_TIMEOUT_SECONDS',
                20,
                1,
                600
            ),

            # HTTP and collection

            http_timeout=timeout,

            fetch_budget=budget,

            max_bytes=number(
                'HTTP_MAX_BYTES',
                10000000,
                1024,
                50000000
            ),

            max_pages=number(
                'FETCH_MAX_PAGES',
                30,
                1,
                1000
            ),

            max_records=number(
                'FETCH_MAX_RECORDS',
                10000,
                1,
                100000
            ),

            delay_ms=number(
                'HTTP_DELAY_MS',
                750,
                0,
                60000
            ),

            user_agent=env(
                'HTTP_USER_AGENT',
                'TenderAPI/1.0'
            ),

            # Scheduler

            lease_seconds=lease,

            retry_seconds=number(
                'RETRY_SECONDS',
                300,
                30,
                86400
            ),

            poll_seconds=number(
                'SCHEDULER_POLL_SECONDS',
                30,
                1,
                3600
            ),

            # API and database batches

            page_size=number(
                'API_MAX_PAGE_SIZE',
                100,
                1,
                500
            ),

            batch_size=number(
                'DB_BATCH_SIZE',
                250,
                1,
                1000
            ),

            web_threads=number(
                'WEB_THREADS',
                4,
                1,
                64
            ),

            # Business filters

            keywords=csv('COLLECT_KEYWORDS'),

            states=states,

            categories=collection_categories(),

            statuses=statuses,

            include_unknown=flag(
                'COLLECT_INCLUDE_UNKNOWN',
                True
            ),

            country=country,

            radius_km=radius_km,

            base_address=base_address,

            electrical_only=flag(
                'COLLECT_ELECTRICAL_ONLY'
            ),

            base_latitude=base_latitude,

            base_longitude=base_longitude,
            vendorpanel_min_interval=number('VENDORPANEL_MIN_INTERVAL_SECONDS', 3600, 60, 86400),
            legacy_keys_enabled=flag('LEGACY_API_KEYS_ENABLED', True),
            electrical_ingest=flag('ELECTRICAL_INGEST_ONLY', True),
            vendorpanel_marketplace=True,
            daily_collection=flag('DAILY_COLLECTION', True),
            retention_days=number('TENDER_RETENTION_DAYS', 0, 0, 3650),
            nt_workflow=flag('NT_SHARED_WORKFLOW', True),
            geo_checks_per_run=number('GEO_CHECKS_PER_RUN', 12, 0, 1000),

            # Missing provider keys leave existing collection available.
            gemini_api_key=env('GEMINI_API_KEY', '').strip(),
            ors_api_key=env('ORS_API_KEY', '').strip(),
            gemini_model=gemini_model_name(),
            gemini_location_enabled=flag('GEMINI_LOCATION_ENABLED', False),
            ors_enabled=flag('ORS_ENABLED', False),
            gemini_timeout_seconds=number('GEMINI_TIMEOUT_SECONDS', 15, 1, 120),
            ors_timeout_seconds=number('ORS_TIMEOUT_SECONDS', 10, 1, 120),
            gemini_max_calls_per_run=number('GEMINI_MAX_CALLS_PER_RUN', 20, 0, 1000),
            ors_max_calls_per_run=number('ORS_MAX_CALLS_PER_RUN', 20, 0, 40),
            ors_max_calls_per_minute=number('ORS_MAX_CALLS_PER_MINUTE', 35, 0, 40),
            ors_max_calls_per_day=number('ORS_MAX_CALLS_PER_DAY', 1800, 0, 2000),
            enrich_after_fetch=flag('ENRICH_AFTER_FETCH', True),
            ors_cache_seconds=number('ORS_CACHE_SECONDS', 86400 if flag('ENRICH_AFTER_FETCH', True) else 3600, 0, 86400),
        )


# =========================================================
# CACHED SETTINGS
# =========================================================

@lru_cache(maxsize=1)
def settings():
    return Settings.load()
