from dataclasses import replace
from pathlib import Path
import json
import pytest
from sqlalchemy.engine import make_url
from app.config import Settings,Source
from app.db import Database
from app.services.collector import sync_sources

@pytest.fixture
def cfg(tmp_path):
    url=make_url('sqlite:///'+str(tmp_path/'db.sqlite'))
    sources={}
    line=next(x for x in (Path(__file__).resolve().parents[1]/'.env.example').read_text().splitlines() if x.startswith('SOURCES_JSON='))
    for entry in json.loads(line.split('=',1)[1][1:-1]):
        s=Source.parse(entry)
        sources[s.id]=s
    return Settings(url,'A'*40,'B'*40,sources,delay_ms=0,batch_size=2)

@pytest.fixture
def db(cfg):
    db=Database(cfg)
    db.initialize()
    sync_sources(db,cfg)
    yield db
    db.engine.dispose()
