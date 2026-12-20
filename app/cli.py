"""One command set for independent probes, MySQL initialization and scheduling."""
import argparse
from datetime import datetime, timedelta
from importlib import import_module
import json
import logging
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

from app.config import settings
from app.db import Database
from app.models import now
from app.errors import BusyError, FetchError, safe_error
from app.services import collector,queries,accounts,settings_service,lifecycle

log=logging.getLogger(__name__)

# Keep unrelated sources usable even when a browser dependency is missing.
BROWSER_SOURCES = frozenset(('austender', 'vic_tenders'))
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
    """Move only the two scheduled browser sources. Do not reset provider wait times."""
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
        for sid in ALERT_PREFIX:
            scan = session.get(AppSetting, _alert_key(sid))
            if scan and scan.value.get('status') == 'running' and _alert_waiting(scan.value, now()):
                raise ValueError('A supplier alert scan is running. Let it finish before switching.')
        states = session.scalars(select(SourceState).where(
            SourceState.id.in_(BROWSER_SOURCES)).order_by(SourceState.id).with_for_update()).all()
        if any(s.active_run_id and s.lease_until and s.lease_until > now() for s in states):
            raise ValueError('A browser collection is in progress. Let it finish before switching.')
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


class ScheduledBrowser:
    """Defer setup until the collector owns the source lease and can record failures."""
    def __init__(self, db, source_id):
        self.db = db
        self.source_id = source_id

    def collect(self, cfg, capture=None):
        source = collector.source_for(cfg, self.source_id)
        reader = browser_adapter().BrowserSource(source, self.db)
        return reader.collect(cfg, capture=capture)


def collect_due_source(db, cfg, source_id):
    if source_id in BROWSER_SOURCES:
        return collector.collect(db, cfg, source_id, scheduled=True,
                                 adapter=ScheduledBrowser(db, source_id))
    return collector.collect(db, cfg, source_id, scheduled=True)


# Email is an optional, incremental source. Its daily marker and retry time
# are independent of the public portal's success, lease and HTTP backoff.
ALERT_PREFIX = {'austender': 'TENDER_AUS_ALERT', 'vic_tenders': 'TENDER_VIC_ALERT'}
ALERT_COUNTS = ('messages', 'rejected_messages', 'conflicting_notices',
                'unique_notices', 'eligible', 'inserted', 'existing_skipped')
ALERT_RETRY = timedelta(minutes=15)


def _alert_config(sid):
    prefix = ALERT_PREFIX[sid]
    folder = os.getenv(prefix + '_DIR', '').strip()
    sender = os.getenv(prefix + '_FROM', '').strip()
    if not folder and not sender:
        return 'not configured'
    return 'settings present' if folder and sender else 'incomplete'


def _alert_key(sid):
    return 'supplier_alert_' + sid


def _alert_waiting(value, at):
    deadline = value.get('wait_until_utc')
    return bool(deadline and datetime.fromisoformat(deadline) > at)


def alert_status(db, cfg):
    """Report configuration and last scan. Do not open mail, launch a browser or write."""
    from app.models_v2 import AppSetting
    owner = browser_owner(db)
    report = {'owner': owner, 'schedule': '14:00 Asia/Dhaka', 'sources': {}}
    with db.transaction() as session:
        for sid in ALERT_PREFIX:
            source = cfg.sources.get(sid)
            row = session.get(AppSetting, _alert_key(sid))
            config = _alert_config(sid)
            if not source or not source.enabled:
                mode = 'source disabled'
            elif owner != 'main':
                mode = 'owner is ' + owner
            elif not sys.platform.startswith('linux'):
                mode = 'Linux main worker only'
            elif config != 'settings present':
                mode = config
            else:
                mode = 'scheduled'
            last = dict(row.value) if row else {}
            last.pop('claim', None)
            report['sources'][sid] = dict(configuration=config, mode=mode, last_scan=last or None)
    return report


def _claim_alert(db, cfg, sid):
    """Serialize only the scheduler decision. Never hold a lock while reading mail."""
    from app.models import SourceState
    from app.models_v2 import AppSetting
    with db.transaction() as session:
        # set_browser_owner and set_source acquire the same lock first.
        collection = settings_service.setting_row(session, 'collection')
        source = cfg.sources.get(sid)
        if (not source or not source.enabled
                or not collection.value.get(sid, {}).get('enabled', True)):
            return None
        owner = session.get(AppSetting, OWNER_KEY)
        if owner is not None and owner.value.get('owner') != 'main':
            return None
        at = now()
        start = lifecycle.daily_start(at)
        if at < start:
            return None
        row = session.get(AppSetting, _alert_key(sid), with_for_update=True)
        if row is not None:
            value = row.value
            if _alert_waiting(value, at):
                return None
            if value.get('day') == start.date().isoformat() and value.get('status') in (
                    'completed', 'empty', 'review'):
                return None
        state = session.get(SourceState, sid)
        if state is None:
            raise FetchError('Source missing from the database. Check sync-sources.')
        if state.active_run_id is not None:
            return None  # insert_only also checks under a source lock before writing.
        if row is None:
            row = AppSetting(key=_alert_key(sid))
            session.add(row)
        token = uuid4().hex
        row.value = dict(day=start.date().isoformat(), status='running', claim=token,
                         started_utc=at.isoformat(),
                         wait_until_utc=(at + timedelta(seconds=cfg.lease_seconds)).isoformat())
        return token


def _finish_alert(db, sid, token, result):
    from app.models_v2 import AppSetting
    with db.transaction() as session:
        row = session.get(AppSetting, _alert_key(sid), with_for_update=True)
        if row is None or row.value.get('claim') != token:
            log.warning('Alert scan %s lost its claim. Leaving newer status intact.', sid)
            return
        at = now()
        final = dict(day=row.value['day'], started_utc=row.value['started_utc'],
                     finished_utc=at.isoformat(), **result)
        if result['status'] == 'failed':
            final['wait_until_utc'] = (at + ALERT_RETRY).isoformat()
        row.value = final


def _scan_alerts(db, cfg, sid):
    token = _claim_alert(db, cfg, sid)
    if not token:
        return
    result = {'status': 'failed'}
    try:
        settings_service.heartbeat(db, 'collecting', sid)
        try:
            reader = import_module('live_tenders')
        except (ImportError, SystemExit):
            raise FetchError('Check live_tenders.py, local_tenders.py and their dependencies.') from None
        if not callable(getattr(reader, 'run_alert_import', None)):
            raise FetchError('Deploy the version of live_tenders.py with alert support.')
        report = reader.run_alert_import(cfg, sid, db=db)
        counts = {key: int(report[key]) for key in ALERT_COUNTS}
        if counts['rejected_messages'] or counts['conflicting_notices']:
            status = 'review'
        else:
            status = 'completed' if counts['messages'] else 'empty'
        result = dict(status=status, **counts)
        level = logging.WARNING if status != 'completed' else logging.INFO
        log.log(level, 'Supplier alerts %s | %s', sid, result)
    except Exception as exc:
        log.error('Supplier alerts %s failed. Retry in 15 minutes within the daily window. %s',
                  sid, safe_error(exc))
    finally:
        try:
            _finish_alert(db, sid, token, result)
        finally:
            settings_service.heartbeat(db, 'idle')


def run_due_alerts(db, cfg):
    """One scan per configured source from 14:00 Dhaka, even after a portal 403."""
    if not sys.platform.startswith('linux'):
        return
    at = now()
    if at < lifecycle.daily_start(at):
        return
    for sid in ALERT_PREFIX:
        source = cfg.sources.get(sid)
        if not source or not source.enabled or _alert_config(sid) == 'not configured':
            continue
        try:
            _scan_alerts(db, cfg, sid)
        except Exception as exc:
            log.error('Alert scheduler %s: %s', sid, safe_error(exc))


def print_json(data):
    print(json.dumps(data,indent=2,ensure_ascii=False,default=str),flush=True)


def parser():
    p=argparse.ArgumentParser(description='TEC Tender API V2')
    sub=p.add_subparsers(dest='command',required=True)
    for name in ['init','sync-sources','sources','fetch-all','serve','stats']:
        sub.add_parser(name)
    sub.add_parser('alert-status', help='Read supplier alert settings and last scan counts without opening mail')
    route = sub.add_parser('browser-owner', help='Show or assign scheduled AusTender and Victoria collection')
    route.add_argument('owner', nargs='?', choices=OWNERS)
    worker = sub.add_parser('worker', help='Schedule enabled sources assigned to this worker')
    worker.add_argument('--browser-only', action='store_true',
                        help='Windows only. Collect AusTender and Victoria without running VPS maintenance.')
    worker.add_argument('--brave', action='store_true', help='Compatibility flag. Browser selection is automatic.')
    worker.add_argument('--check', action='store_true', help='Check browser configuration and schedule without starting a worker')
    retention = sub.add_parser('retention', help='Preview expired non-favourites')
    retention.add_argument('--apply', action='store_true', help='Delete listed eligible records')
    sub.add_parser('schema-status',help='Read-only database table, column and index check')
    probe=sub.add_parser('probe',help='Test public feed without connecting to MySQL')
    probe.add_argument('source_id')
    probe.add_argument('--brave', action='store_true', help='Compatibility flag for AusTender and Victoria browser previews')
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
    user.add_argument('--name',required=True)
    user.add_argument('--role',choices=tuple(accounts.ROLES),default='super_admin')
    reset=sub.add_parser('reset-user-password',help='Offline administrator password recovery')
    reset.add_argument('--email',required=True)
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
        if args.command=='probe':
            def capture(page,body):
                directory=Path('probe-output')/args.source_id
                directory.mkdir(parents=True,exist_ok=True)
                ext={'rss':'xml','nt_html':'html','vic_html':'html'}.get(cfg.sources[args.source_id].format,'json')
                path=directory/f'page-{page:03d}.{ext}'
                path.write_bytes(body)
                print(f'Saved {path}',flush=True)
            if args.brave and args.source_id not in BROWSER_SOURCES:
                raise ValueError('Browser previews are available only for austender and vic_tenders.')
            if args.brave and args.save:
                raise ValueError('The browser preview does not save raw pages.')
            if args.source_id in BROWSER_SOURCES and not args.save:
                print_json(browser_adapter().preview(cfg, args.source_id))
            else:
                print_json(collector.probe(cfg,args.source_id,capture=capture if args.save else None))
            return 0
        db=Database(cfg)
        if args.command not in ('init', 'sync-sources', 'schema-status'):
            cfg=settings_service.effective_config(db,cfg)
        if args.command=='alert-status':
            print_json(alert_status(db, cfg))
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
                    result=accounts.new_user(s,args.email,args.name,password,args.role)
                else:
                    user=s.scalar(select(User).where(User.email_hash==email_identity(accounts.email_value(args.email))).with_for_update())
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
            result=collector.collect(db,cfg,args.source_id)
            print_json(result)
            return int(result['status']!='succeeded')
        elif args.command=='fetch-all':
            results=[]
            for source in cfg.sources.values():
                if source.enabled:
                    try:
                        result=collector.collect(db,cfg,source.id)
                    except BusyError as exc:
                        result={'source_id':source.id,'status':'busy','error':str(exc)}
                    except Exception as exc:
                        result={'source_id':source.id,'status':'failed','error':safe_error(exc)}
                    results.append(result)
                    print_json(result)
            return int(any(r['status']!='succeeded' for r in results))
        elif args.command=='worker':
            local = args.browser_only
            if local and sys.platform != 'win32':
                raise ValueError('--browser-only requires a Windows desktop with Brave.')
            owner = browser_owner(db)
            print(f'AusTender and Victoria scheduled owner: {owner}', flush=True)
            if not local and args.check:
                for sid, info in alert_status(db, cfg)['sources'].items():
                    print(f"{sid} | supplier alerts | {info['mode']} | {info['configuration']}", flush=True)
            if local and owner != 'windows' and not args.check:
                raise ValueError('First assign these sources with python -m app.cli browser-owner windows')
            try:
                if args.check or local or owner == 'main':
                    show_browser_schedule(db, cfg)
            except FetchError as exc:
                if args.check or local:
                    raise
                # Report the problem now. Each due job also records its failure
                # with the normal retry delay, without blocking the other sources.
                log.error('Browser setup: %s. Other collectors will continue.', safe_error(exc))
            if args.check:
                return 0
            base_cfg=settings()
            poll=60 if local else min(base_cfg.poll_seconds,10)
            log.info('%s started; poll=%ds. Ctrl+C stops it.',
                     'Windows browser-only scheduler' if local else 'Main scheduler', poll)
            next_cleanup=next_retention=0
            next_alert_check = 0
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
                    for source_id in collector.due_sources(db,cfg):
                        if local and source_id not in BROWSER_SOURCES:
                            continue
                        # Reload settings for each source before claiming a lease.
                        cfg=settings_service.effective_config(db,base_cfg)
                        if not cfg.sources[source_id].enabled or not scheduled_here(db, source_id, local):
                            continue
                        try:
                            if not local:
                                settings_service.heartbeat(db,'collecting',source_id)
                            collect_due_source(db, cfg, source_id)
                        except BusyError:
                            log.info('Source %s already running',source_id)
                        except Exception as exc:
                            log.error('Source %s: %s',source_id,safe_error(exc))
                        finally:
                            if not local:
                                settings_service.heartbeat(db,'idle')
                    # Browser jobs have released their leases. Do not use due_sources
                    # for mail, as provider backoff can extend beyond the daily window.
                    if (not local and time.monotonic() >= next_alert_check
                            and sys.platform.startswith('linux')):
                        next_alert_check = time.monotonic() + 60
                        run_due_alerts(db, cfg)
                    if not local and time.monotonic() >= next_retention:
                        next_retention=time.monotonic()+60
                        report=lifecycle.daily_cleanup(db,cfg)
                        if report is not None:
                            log.info('Retention: %s',report)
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
    except ValueError as exc:
        print(f'Configuration or input error: {exc}',flush=True)
        return 1
    except Exception as exc:
        print(f'Error: {safe_error(exc)}',flush=True)
        return 1

if __name__=='__main__':
    raise SystemExit(main())
