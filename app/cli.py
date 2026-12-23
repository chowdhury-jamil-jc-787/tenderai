"""One command set for independent probes, MySQL initialization and scheduling."""
import argparse
from dataclasses import replace
from datetime import timedelta, timezone
from importlib import import_module
import json
import logging
import re
from pathlib import Path
import sys
import time

from app.config import settings
from app.db import Database
from app.models import now
from app.errors import BusyError, FetchError, safe_error
from app.services import collector,queries,accounts,settings_service,lifecycle,post_fetch

log=logging.getLogger(__name__)

# Keep unrelated sources usable even when a browser dependency is missing.
DIRECT_SOURCES = frozenset(('austender', 'vic_tenders'))
# Keep the existing CLI and database assignment compatible with Windows installations.
BROWSER_SOURCES = DIRECT_SOURCES
OWNER_KEY = 'browser_collection_owner'
OWNERS = ('main', 'windows', 'paused')


def browser_owner(db):
    """An existing installation keeps its current scheduler until explicitly changed."""
    from app.models_v2 import AppSetting
    with db.transaction() as session:
        row = session.get(AppSetting, OWNER_KEY)
        if row is None:
            return 'main'
        if not isinstance(row.value, dict) or row.value.get('owner') not in OWNERS:
            raise ValueError('Invalid browser owner. Set it with the browser-owner command.')
        return row.value['owner']


def set_browser_owner(db, owner):
    """Move only the two scheduled tender sources. Do not reset provider wait times."""
    from app.models import SourceState
    from app.models_v2 import AppSetting
    from sqlalchemy import select
    if owner not in OWNERS:
        raise ValueError('Invalid browser owner')
    with db.transaction() as session:
        # Serialize the first creation of the setting as well as later changes.
        settings_service.setting_row(session, 'collection')
        row = session.get(AppSetting, OWNER_KEY)
        if row is not None and row.value == {'owner': owner}:
            return
        states = session.scalars(select(SourceState).where(
            SourceState.id.in_(BROWSER_SOURCES)).order_by(SourceState.id).with_for_update()).all()
        if any(s.active_run_id and s.lease_until and s.lease_until > now() for s in states):
            raise ValueError('A collection is in progress. Let it finish before switching.')
        if row is None:
            row = AppSetting(key=OWNER_KEY)
            session.add(row)
        row.value = {'owner': owner}
        accounts.audit(session, None, 'source.browser_owner_changed', owner=owner)


def scheduled_here(db, source_id, browser_only):
    if source_id not in BROWSER_SOURCES:
        return not browser_only
    return browser_owner(db) == ('windows' if browser_only else 'main')


def browser_adapter():
    """Load the platform-aware adapter only when one of its sources is needed."""
    name = 'app.adapters.local_brave'
    try:
        module = import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name == name:
            path = Path(__file__).resolve().parent / 'adapters' / 'local_brave.py'
            raise FetchError(f'Missing browser adapter. Check the exact filename and path: {path}') from None
        raise FetchError(f'Missing browser dependency: {exc.name}. Check requirements.txt.') from None
    except ImportError as exc:
        raise FetchError(f'Unable to import {exc.name or name}. Check the installed adapter files.') from None
    required = ('preflight', 'preview', 'print_schedule', 'BrowserSource')
    if not all(callable(getattr(module, key, None)) for key in required):
        raise FetchError('Update app/adapters/local_brave.py to the Windows and Linux version.')
    if not module.preflight():
        raise FetchError('Update app/adapters/local_brave.py and live_tenders.py together.')
    return module


def show_browser_schedule(db, cfg):
    """Read the effective settings before deciding whether a browser is required."""
    if not any(source.enabled and source.id in BROWSER_SOURCES for source in cfg.sources.values()):
        print('AusTender and Victoria are disabled or absent. No browser is required.', flush=True)
        return
    browser_adapter().print_schedule(db, cfg)


def direct_reader():
    """Keep dependency errors local to the source instead of stopping the worker."""
    try:
        module = import_module('live_tenders')
        helpers = import_module('app.adapters.local_brave')
    except (ImportError, SystemExit) as exc:
        raise FetchError('Check live_tenders.py, local_tenders.py and the installed adapters.') from exc
    if (not all(callable(getattr(module, name, None)) for name in
                ('DirectSource', 'direct_preview', '_validate_source'))
            or not all(callable(getattr(helpers, name, None)) for name in
                       ('_detail', '_existing', '_fill_missing'))
            or set(getattr(module, 'URLS', {})) != DIRECT_SOURCES):
        raise FetchError('Install the direct HTTPS reader and matching public detail helpers.')
    return module


class PortalSource:
    """Load the reader after claiming the source so failures appear in job history."""

    def __init__(self, db, source_id, *, browser=False):
        self.db = db
        self.source_id = source_id
        self.browser = browser

    def collect(self, cfg, capture=None):
        source = collector.source_for(cfg, self.source_id)
        if self.browser:
            reader = browser_adapter().BrowserSource(source, self.db)
        else:
            reader = direct_reader().DirectSource(source, self.db)
        return reader.collect(cfg, capture=capture)


def vps_order(due, daily, local):
    if local or not daily:
        return due
    first = {'tenderlink_tamworth': 0, 'wa_tenders': 1}
    return sorted(due, key=lambda sid: first.get(sid, 2))


def collect_due_source(db, cfg, source_id, *, browser=False):
    if source_id not in DIRECT_SOURCES:
        return collector.collect(db, cfg, source_id, scheduled=True)
    return collector.collect(
        db, replace(cfg, electrical_ingest=True), source_id, scheduled=True,
        adapter=PortalSource(db, source_id, browser=browser),
    )


def collect_manual(db, cfg, source_id):
    if source_id not in DIRECT_SOURCES:
        return collector.collect(db, cfg, source_id)
    # With a custom adapter the collector checks the interval under its row
    # lock only for scheduled=True. Disable just the daily gate for this call.
    result = collect_due_source(db, replace(cfg, daily_collection=False), source_id)
    if result is None:
        raise BusyError('Source is waiting for its collection interval or retry delay.')
    return result


def _stamp(at):
    if at is None:
        return None
    return at.replace(tzinfo=timezone.utc).astimezone(lifecycle.DHAKA).isoformat(timespec='seconds')


def _next_due(cfg, source, state, at):
    due = max(at, state.next_fetch_at)
    if state.last_attempt_at:
        due = max(due, state.last_attempt_at + timedelta(seconds=source.interval_seconds))
    if state.active_run_id is not None and state.lease_until:
        due = max(due, state.lease_until)
    if cfg.daily_collection:
        start = lifecycle.daily_start(at)
        if state.last_success_at and state.last_success_at >= start:
            start += timedelta(days=1)
        due = max(due, start)
        due = max(due, lifecycle.daily_start(due))
    return due


def direct_status(db, cfg):
    """Return safe, read-only scheduling and history data. No portal requests."""
    from app.models import SourceState
    owner = browser_owner(db)
    at = now()
    report = {
        'owner': owner, 'timezone': 'Asia/Dhaka',
        'schedule': '14:00' if cfg.daily_collection else 'source intervals',
        'transport': {'main': 'direct HTTPS', 'windows': 'Windows browser', 'paused': 'paused'}[owner],
        'retention_days': cfg.retention_days, 'sources': {},
    }
    with db.transaction() as session:
        for sid in sorted(DIRECT_SOURCES):
            src = cfg.sources.get(sid)
            state = session.get(SourceState, sid)
            enabled = bool(src and src.enabled)
            entry = dict(enabled=enabled, registered=state is not None, eligible_from=None)
            if sid == 'austender' and owner == 'main':
                entry['provider'] = direct_reader().austender_provider()
            report['sources'][sid] = entry
            if state is not None:
                error = state.last_error or ''
                code = re.search(r'\bHTTP (\d{3})\b', error)
                entry.update(
                    last_attempt=_stamp(state.last_attempt_at),
                    last_success=_stamp(state.last_success_at),
                    last_error=('HTTP ' + code[1] if code else 'collection failed' if error else None),
                    active_run_id=state.active_run_id,
                    lease_until=_stamp(state.lease_until),
                )
            if not enabled:
                entry['state'] = 'disabled'
            elif state is None:
                entry['state'] = 'missing registration'
            elif owner == 'paused':
                entry['state'] = 'paused'
            else:
                due = _next_due(cfg, src, state, at)
                entry['eligible_from'] = _stamp(due)
                if state.active_run_id is not None:
                    active = state.lease_until and state.lease_until > at
                    entry['state'] = 'collecting' if active else 'expired lease'
                else:
                    entry['state'] = 'due' if due <= at else 'waiting'
    return report


def show_direct_schedule(db, cfg):
    report = direct_status(db, cfg)
    provider = 'Stipple' if direct_reader().austender_provider() == 'stipple' else 'RSS'
    print(f'Main worker | direct HTTPS | AusTender via {provider} and Victoria open search', flush=True)
    print('Daily collection from 14:00 Asia/Dhaka' if cfg.daily_collection else
          'Daily collection disabled. Source intervals apply.', flush=True)
    if report['owner'] != 'main':
        print('These two sources are not assigned to the main worker.', flush=True)
    if not cfg.retention_days:
        print('Retention disabled (0 days).', flush=True)
    else:
        print(f'Retention: {cfg.retention_days} days after closing', flush=True)
    for sid, entry in report['sources'].items():
        parts = [sid, entry['state']]
        if entry.get('eligible_from'):
            parts.append('eligible from ' + entry['eligible_from'])
        parts.append('last success ' + (entry.get('last_success') or 'never'))
        if entry.get('last_error'):
            parts.append('last error ' + entry['last_error'])
        print(' | '.join(parts), flush=True)
    for sid, entry in report['sources'].items():
        if entry['enabled']:
            if not entry['registered']:
                raise FetchError(f'{sid} is missing from the database. Check sync-sources.')
            direct_reader()._validate_source(cfg.sources[sid])
    print('Schedule check complete. No live requests.', flush=True)


def probe_portal(cfg, sid, *, browser=False, capture=None):
    cfg = replace(cfg, electrical_ingest=True, geo_checks_per_run=0)
    if browser:
        return browser_adapter().preview(cfg, sid)
    reader = direct_reader()
    if capture is None:
        return reader.direct_preview(cfg, sid)
    source = collector.source_for(cfg, sid)
    return collector.probe(cfg, sid, capture=capture, adapter=reader.DirectSource(source))


def print_json(data):
    print(json.dumps(data,indent=2,ensure_ascii=False,default=str),flush=True)


def parser():
    p=argparse.ArgumentParser(description='TEC Tender API V2')
    sub=p.add_subparsers(dest='command',required=True)
    for name in ['init','sync-sources','sources','fetch-all','serve','stats']:
        sub.add_parser(name)
    imp = sub.add_parser('import-notices', help='Import authorised CSV notices from SA, SL360 or Tamworth')
    imp.add_argument('file', type=Path)
    imp.add_argument('--check', action='store_true', help='Validate without database writes or network calls')
    sub.add_parser('direct-status', help='Read scheduling and recent portal results without making live requests')
    route = sub.add_parser('browser-owner', help='Show or assign scheduled AusTender and Victoria collection')
    route.add_argument('owner', nargs='?', choices=OWNERS)
    worker = sub.add_parser('worker', help='Schedule enabled sources assigned to this worker')
    worker.add_argument('--browser-only', action='store_true',
                        help='Windows only. Collect AusTender and Victoria without running VPS maintenance.')
    worker.add_argument('--brave', action='store_true', help='Use the existing browser locally. Linux main workers always use direct HTTPS.')
    worker.add_argument('--check', action='store_true', help='Check the reader and schedule without starting a worker')
    retention = sub.add_parser('retention', help='Preview expired non-favourites')
    retention.add_argument('--apply', action='store_true', help='Delete listed eligible records')
    sub.add_parser('schema-status',help='Read-only database table, column and index check')
    probe=sub.add_parser('probe',help='Test public feed without connecting to MySQL')
    probe.add_argument('source_id')
    reader = probe.add_mutually_exclusive_group()
    reader.add_argument('--direct', action='store_true', help='Direct HTTPS (default for AusTender and Victoria)')
    reader.add_argument('--brave', '--browser', action='store_true', help='Explicit browser preview for AusTender or Victoria')
    probe.add_argument('--save',action='store_true',help='Use the direct HTTP probe and save raw public feed pages to probe-output/')
    fetch=sub.add_parser('fetch',help='Fetch and save one source immediately')
    fetch.add_argument('source_id')
    jobs=sub.add_parser('jobs')
    jobs.add_argument('--source')
    jobs.add_argument('--limit',type=int,default=10)
    job=sub.add_parser('job')
    job.add_argument('id',type=int)
    user=sub.add_parser('create-user',help='Create an internal user; password is entered privately')
    user.add_argument('--email',required=True)
    user.add_argument('--username',help='Optional username for username login')
    user.add_argument('--name',required=True)
    user.add_argument('--role',choices=tuple(accounts.ROLES),default='super_admin')
    username=sub.add_parser('set-username',help='Assign or change an existing user username by email')
    username.add_argument('--email',required=True,help='Existing account email')
    username.add_argument('--username',required=True,help='New unique username')
    reset=sub.add_parser('reset-user-password',help='Offline administrator password recovery')
    reset_identity=reset.add_mutually_exclusive_group(required=True)
    reset_identity.add_argument('--email',help='Registered email address')
    reset_identity.add_argument('--username',help='Registered username')
    source=sub.add_parser('configure-source',help='Change interval/enable without restarting the worker')
    source.add_argument('source_id')
    source.add_argument('--interval',type=int)
    source.add_argument('--enabled',choices=['true','false'])
    return p


def main():
    args=parser().parse_args()
    try:
        cfg=settings()
        logging.basicConfig(level=cfg.log_level,format='%(asctime)s %(levelname)s %(name)s %(message)s')
        logging.getLogger('httpx').setLevel(logging.WARNING)
        if args.command=='import-notices' and args.check:
            from app.services.notice_import import parse_export
            print_json({sid:len(rows) for sid, rows in parse_export(cfg, args.file).items()})
            return 0
        if args.command=='probe':
            def capture(page,body):
                directory=Path('probe-output')/args.source_id
                directory.mkdir(parents=True,exist_ok=True)
                ext={'rss':'xml','nt_html':'html','vic_html':'html','wa_html': 'html','tas_html': 'html'}.get(cfg.sources[args.source_id].format,'json')
                if args.source_id == 'austender' and direct_reader().austender_provider() == 'stipple':
                    ext = 'json'
                path=directory/f'page-{page:03d}.{ext}'
                path.write_bytes(body)
                print(f'Saved {path}',flush=True)
            if (args.brave or args.direct) and args.source_id not in DIRECT_SOURCES:
                raise ValueError('Reader selection is available only for austender and vic_tenders.')
            if args.brave and args.save:
                raise ValueError('The browser preview does not save raw pages.')
            if args.source_id in DIRECT_SOURCES:
                print_json(probe_portal(cfg, args.source_id, browser=args.brave,
                                        capture=capture if args.save else None))
            else:
                print_json(collector.probe(cfg,args.source_id,capture=capture if args.save else None))
            return 0
        db=Database(cfg)
        if args.command not in ('init', 'sync-sources', 'schema-status'):
            cfg=settings_service.effective_config(db,cfg)
        if args.command=='import-notices':
            from app.services.notice_import import import_file
            print_json(import_file(db, cfg, args.file))
        elif args.command=='direct-status':
            print_json(direct_status(db, cfg))
        elif args.command=='browser-owner':
            if args.owner:
                if args.owner == 'windows':
                    if sys.platform != 'win32':
                        raise ValueError('Assign Windows collection from the Windows PC.')
                    import live_tenders
                    browser_adapter()
                    live_tenders.check_browser()
                set_browser_owner(db, args.owner)
            print_json({'browser_owner': browser_owner(db), 'sources': sorted(BROWSER_SOURCES)})
        elif args.command=='init':
            db.initialize()
            collector.sync_sources(db,cfg)
            print_json({'nt_workflow_links_created': lifecycle.link_nt(db,cfg)})
            print(f'Database ready; {len(cfg.sources)} sources registered.',flush=True)
        elif args.command=='retention':
            print_json(lifecycle.clean(db,cfg,apply=args.apply))
        elif args.command=='schema-status':
            result=db.schema_status()
            print_json(result)
            return int(result['schema']!='ready')
        elif args.command=='sync-sources':
            print(f'Synced {collector.sync_sources(db,cfg)} sources.',flush=True)
        elif args.command=='set-username':
            from sqlalchemy import select
            from app.models_v2 import User, email_identity
            email=accounts.email_value(args.email)
            with db.transaction() as s:
                user=s.scalar(select(User).where(User.email_hash==email_identity(email)).with_for_update())
                if user is None:
                    raise ValueError('User not found')
                previous_username=user.username
                accounts.change_username(s,user,args.username)
                if user.username != previous_username:
                    accounts.audit(s,None,'user.offline_username_changed',user_id=user.id)
                result=accounts.user_dict(user)
            print_json(result)
        elif args.command in ('create-user','reset-user-password'):
            import getpass
            from sqlalchemy import select
            from app.models_v2 import User, email_identity
            password=getpass.getpass('Password (15-128 characters): ')
            if password!=getpass.getpass('Confirm password: '):
                raise ValueError('Passwords do not match')
            accounts.password_value(password)
            with db.transaction() as s:
                if args.command=='create-user':
                    result=accounts.new_user(s,args.email,args.name,password,args.role,
                                             username=args.username)
                else:
                    if args.email is not None:
                        user=s.scalar(select(User).where(
                            User.email_hash==email_identity(accounts.email_value(args.email))).with_for_update())
                    else:
                        username=accounts.username_value(args.username)
                        matches=list(s.scalars(select(User).where(accounts._username_matches(username))
                                               .order_by(User.id).limit(2).with_for_update()))
                        if len(matches)>1:
                            raise ValueError('Username is ambiguous; use the registered email')
                        user=matches[0] if matches and accounts._same_username(matches[0].username,username) else None
                    if user is None: raise ValueError('User not found')
                    user.password_hash=accounts.PH.hash(password)
                    accounts.revoke_all(s,user.id)
                    accounts.audit(s,None,'auth.offline_password_reset',user_id=user.id)
                    result=accounts.user_dict(user)
            print_json(result)
        elif args.command=='configure-source':
            changes={}
            if args.interval is not None: changes['interval_seconds']=args.interval
            if args.enabled is not None: changes['enabled']=args.enabled
            with db.transaction() as s:
                values=settings_service.set_source(s,cfg,args.source_id,changes)
                accounts.audit(s,None,'source.cli_configured',source_id=args.source_id,fields=list(changes))
            print_json(values)
        elif args.command=='serve':
            from waitress import serve
            from app.main import create_app
            print(f'API documentation: http://{cfg.host}:{cfg.port}/docs/',flush=True)
            serve(create_app(settings(),db),host=cfg.host,port=cfg.port,threads=cfg.web_threads)
        elif args.command=='sources':
            print_json(queries.list_sources(db,cfg))
        elif args.command=='stats':
            print_json(queries.stats(db))
        elif args.command=='jobs':
            print_json(queries.list_runs(db,cfg,{'source_id':args.source,'limit':args.limit}))
        elif args.command=='job':
            print_json(queries.get_run(db,args.id))
        elif args.command=='fetch':
            result=collect_manual(db,cfg,args.source_id)
            print_json(result)
            return int(result['status']!='succeeded')
        elif args.command=='fetch-all':
            results=[]
            with post_fetch.stage(db,cfg):
                for source in cfg.sources.values():
                    if source.enabled:
                        try:
                            result=collect_manual(db,cfg,source.id)
                        except BusyError as exc:
                            result={'source_id':source.id,'status':'busy','error':str(exc)}
                        except Exception as exc:
                            result={'source_id':source.id,'status':'failed','error':safe_error(exc)}
                        results.append(result)
                        print_json(result)
            if cfg.enrich_after_fetch:
                print('Fetch attempts finished. The main worker processes saved open notices. Check /api/worker/status for site_refresh.',file=sys.stderr)
            return int(any(r['status']!='succeeded' for r in results))
        elif args.command=='worker':
            local = args.browser_only
            if local and sys.platform != 'win32':
                raise ValueError('--browser-only requires a Windows desktop with Brave.')
            owner = browser_owner(db)
            print(f'AusTender and Victoria scheduled owner: {owner}', flush=True)
            use_browser = local or (args.brave and sys.platform in ('win32', 'darwin'))
            if local and owner != 'windows' and not args.check:
                raise ValueError('First assign these sources with python -m app.cli browser-owner windows')
            try:
                if args.check or local or owner == 'main':
                    if use_browser:
                        show_browser_schedule(db, cfg)
                    else:
                        show_direct_schedule(db, cfg)
            except FetchError as exc:
                if args.check or local:
                    raise
                # Report the problem now. Each due job also records its failure
                # with the normal retry delay, without blocking the other sources.
                log.error('Portal setup: %s. Other collectors will continue.', safe_error(exc))
            if args.check:
                return 0
            base_cfg=settings()
            poll=60 if local else min(base_cfg.poll_seconds,10)
            log.info('%s started; poll=%ds. Ctrl+C stops it.',
                     'Windows browser-only scheduler' if local else 'Main scheduler', poll)
            next_cleanup=next_retention=next_inbox=next_sites=0
            while True:
                try:
                    cfg=settings_service.effective_config(db,base_cfg)
                    if local:
                        if browser_owner(db) != 'windows':
                            log.info('Browser assignment changed. Windows scheduler stopped.')
                            return 0
                    else:
                        settings_service.heartbeat(db,'idle')
                    if not local and time.monotonic() >= next_cleanup:
                        accounts.cleanup(db)
                        from app.services.settings_service import cleanup_history
                        cleanup_history(db)
                        next_cleanup=time.monotonic()+3600
                    due=collector.due_sources(db,cfg)
                    if due:
                        with post_fetch.stage(db,cfg):
                            for source_id in vps_order(due, cfg.daily_collection, local):
                                if local and source_id not in BROWSER_SOURCES:
                                    continue
                                # Reload settings for each source before claiming a lease.
                                cfg=settings_service.effective_config(db,base_cfg)
                                if not cfg.sources[source_id].enabled or not scheduled_here(db, source_id, local):
                                    continue
                                try:
                                    if not local:
                                        settings_service.heartbeat(db,'collecting',source_id)
                                    collect_due_source(db, cfg, source_id, browser=use_browser)
                                except BusyError:
                                    log.info('Source %s already running',source_id)
                                except Exception as exc:
                                    log.error('Source %s: %s',source_id,safe_error(exc))
                                finally:
                                    if not local:
                                        settings_service.heartbeat(db,'idle')
                        # Give the saved batch priority on the next worker slice.
                        next_sites=0
                    if not local and time.monotonic() >= next_inbox:
                        next_inbox = time.monotonic()+60
                        try:
                            from app.services.notice_import import poll_inbox
                            poll_inbox(db, cfg)
                        except Exception as exc:
                            log.error('Import inbox unavailable (%s)', safe_error(exc))
                    if not local and time.monotonic() >= next_sites:
                        try:
                            from app.services.route_worker import tick
                            progress = tick(db,cfg)
                            next_sites = time.monotonic() + (10 if progress else 60)
                        except Exception as exc:
                            next_sites = time.monotonic()+60
                            log.error('Site refresh deferred (%s)', type(exc).__name__)
                        settings_service.heartbeat(db,'idle')
                    if not local and time.monotonic() >= next_retention:
                        next_retention=time.monotonic()+60
                        report=lifecycle.daily_cleanup(db,cfg)
                        if report is not None:
                            log.info('Retention: %s',report)
                except BusyError:
                    log.info('Another collection batch is active. Rechecking on next poll.')
                except Exception as exc:
                    log.error('Scheduler failed: %s',safe_error(exc))
                    if not local:
                        try: settings_service.heartbeat(db,'error',error=safe_error(exc))
                        except Exception: pass
                time.sleep(poll)
        return 0
    except KeyboardInterrupt:
        log.info('Stopped; an interrupted collection can recover after its lease expires')
        return 130
    except accounts.AccountError as exc:
        print(f'Account error: {exc}',flush=True)
        return 1
    except ValueError as exc:
        print(f'Configuration or input error: {exc}',flush=True)
        return 1
    except Exception as exc:
        print(f'Error: {safe_error(exc)}',flush=True)
        return 1

if __name__=='__main__':
    raise SystemExit(main())
