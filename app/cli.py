"""One command set for independent probes, MySQL initialization and scheduling."""
import argparse
import json
import logging
from pathlib import Path
import time
from app.config import settings
from app.db import Database
from app.errors import BusyError, safe_error
from app.services import collector,queries

log=logging.getLogger(__name__)


def print_json(data):
    print(json.dumps(data,indent=2,ensure_ascii=False,default=str),flush=True)


def parser():
    p=argparse.ArgumentParser(description='Tender API V1')
    sub=p.add_subparsers(dest='command',required=True)
    for name in ['init','sync-sources','sources','fetch-all','worker','serve','stats']:
        sub.add_parser(name)
    probe=sub.add_parser('probe',help='Test public feed without connecting to MySQL')
    probe.add_argument('source_id')
    probe.add_argument('--save',action='store_true',help='Save raw public feed pages to probe-output/')
    fetch=sub.add_parser('fetch',help='Fetch and save one source immediately')
    fetch.add_argument('source_id')
    jobs=sub.add_parser('jobs')
    jobs.add_argument('--source')
    jobs.add_argument('--limit',type=int,default=10)
    job=sub.add_parser('job')
    job.add_argument('id',type=int)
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
                path=directory/f'page-{page:03d}.xml' if cfg.sources[args.source_id].format=='rss' else directory/f'page-{page:03d}.json'
                path.write_bytes(body)
                print(f'Saved {path}',flush=True)
            print_json(collector.probe(cfg,args.source_id,capture=capture if args.save else None))
            return 0
        db=Database(cfg)
        if args.command=='init':
            db.initialize()
            print(f'Database ready; {collector.sync_sources(db,cfg)} sources registered.',flush=True)
        elif args.command=='sync-sources':
            print(f'Synced {collector.sync_sources(db,cfg)} sources.',flush=True)
        elif args.command=='serve':
            from waitress import serve
            from app.main import create_app
            print(f'API documentation: http://{cfg.host}:{cfg.port}/docs/',flush=True)
            serve(create_app(cfg,db),host=cfg.host,port=cfg.port,threads=cfg.web_threads)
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
            log.info('Scheduler started; poll=%ds. Ctrl+C stops it.',cfg.poll_seconds)
            while True:
                try:
                    for source_id in collector.due_sources(db,cfg):
                        try:
                            collector.collect(db,cfg,source_id,scheduled=True)
                        except BusyError:
                            log.info('Source %s already running',source_id)
                        except Exception as exc:
                            log.error('Source %s: %s',source_id,safe_error(exc))
                except Exception as exc:
                    log.error('Scheduler failed: %s',safe_error(exc))
                time.sleep(cfg.poll_seconds)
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
