import json
from pathlib import Path
from app.config import Settings,Source
from app.normalization import date_parts,normalize
import pytest


def test_config_from_dotenv(tmp_path,monkeypatch):
    root=Path(__file__).resolve().parents[1]
    text=(root/'.env.example').read_text().replace('API_ADMIN_KEY=\n','API_ADMIN_KEY='+'x'*40+'\n').replace('API_READ_KEY=\n','API_READ_KEY='+'y'*40+'\n').replace('DB_PASSWORD=\n',"DB_PASSWORD='p@ss#word'\n")
    for line in text.splitlines():
        if line and not line.startswith('#') and '=' in line:
            monkeypatch.delenv(line.split('=',1)[0],raising=False)
    path=tmp_path/'.env';path.write_text(text)
    monkeypatch.setenv('ENV_FILE',str(path))
    cfg=Settings.load()
    assert cfg.database_url.password=='p@ss#word'
    assert len(cfg.sources)==11
    assert 'p@ss#word' not in repr(cfg)
    # dotenv sets real process environment; clean keys so later tests do not inherit them.
    for line in text.splitlines():
        if line and not line.startswith('#') and '=' in line:
            monkeypatch.delenv(line.split('=',1)[0],raising=False)


def test_no_deferred_source_enabled():
    with pytest.raises(ValueError):
        Source.parse({'id':'deferred','name':'Deferred','format':'deferred','website':'https://example.org','enabled':True})


def test_original_link_preserved(cfg):
    source=cfg.sources['vendorpanel']
    a=normalize({'title':'Test','tender_url':'https://example.org/1?z=1&a=2'},source)
    b=normalize({'title':'Test','tender_url':'https://example.org/1?a=2&z=1'},source)
    assert a['identity_key']==b['identity_key']
    assert a['tender_url'].endswith('?z=1&a=2')


def test_australian_timezone_abbreviation():
    assert date_parts('10 Dec 2026 14:00 AEST','Australia/Sydney')[0].hour==4
