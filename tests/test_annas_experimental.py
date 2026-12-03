import hashlib
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import time

import pytest
import requests

from pipeline import annas_browser, annas_download, annas_experimental as bridge
from pipeline import annas_experimental_worker as worker
from pipeline.annas_archive import AnnaSearchError
from pipeline.config import Config
from pipeline.models import Candidate, WorkSpec
from pipeline.progress import listen


def test_config_engine_is_opt_in(tmp_path):
    path = tmp_path / 'config.yaml'
    assert Config.load(str(path)).annas_archive_browser_engine == 'playwright'
    path.write_text('annas_archive_browser_engine: experimental\n')
    assert Config.load(str(path)).annas_archive_browser_engine == 'experimental'


def test_search_dispatch_preserves_helpful_errors_and_releases_lock(make_config, monkeypatch):
    cfg = make_config(annas_archive_browser_engine='experimental')
    def run(operation, config, **fields):
        assert operation == 'search' and fields == {'query': 'Austen'}
        assert annas_browser._BROWSER_LOCK.locked()
        raise RuntimeError('Install requirements-annas-experimental.txt')
    monkeypatch.setattr(bridge, 'run_worker', run)
    with pytest.raises(AnnaSearchError, match='requirements-annas-experimental'):
        annas_browser.lookup('Austen', cfg)
    assert not annas_browser._BROWSER_LOCK.locked()


def test_provider_name_in_download_instructions_is_not_a_challenge():
    pytest.importorskip('selenium')
    driver = SimpleNamespace(title='Download from partner website',
                             find_element=lambda *a: SimpleNamespace(text='Problems with DDoS-Guard? See our FAQ.'),
                             find_elements=lambda *a: [])
    assert worker.Browser(driver, time.monotonic() + 10).verification() is False


@pytest.mark.parametrize('valid', [True, False])
def test_download_dispatch_checks_worker_output(make_config, monkeypatch, pdf_bytes, valid):
    cfg = make_config(annas_archive_browser_engine='experimental')
    md5 = hashlib.md5(pdf_bytes).hexdigest()
    cand = Candidate('annas_archive', cfg.annas_archive_url + '/md5/' + md5,
                     'pdf', extra={'md5': md5})
    spec = WorkSpec('test', 'Selected edition', formats=['pdf'])
    def run(operation, config, **fields):
        assert operation == 'download' and fields['url'] == cand.url
        assert fields['md5'] == md5
        Path(fields['output']).write_bytes(pdf_bytes if valid else b'%PDF-wrong edition')
        return {'transport': 'experimental-verified-session-request'}
    monkeypatch.setattr(bridge, 'run_worker', run)
    if valid:
        path, sha = annas_download.download_selected(cand, spec, cfg.out_dir, cfg)
        assert path.read_bytes() == pdf_bytes
        assert sha == hashlib.sha256(pdf_bytes).hexdigest()
        assert cand.extra['transport'] == 'experimental-verified-session-request'
    else:
        with pytest.raises(ValueError, match='MD5 mismatch'):
            annas_download.download_selected(cand, spec, cfg.out_dir, cfg)
        assert not list(cfg.out_dir.iterdir())
    assert not list(cfg.out_dir.glob('*.part'))
    assert not annas_browser._BROWSER_LOCK.locked()


@pytest.mark.parametrize('terminal', ['result', 'error', 'exit', 'timeout'])
def test_subprocess_protocol_and_cleanup(make_config, monkeypatch, terminal):
    cfg = make_config(annas_archive_browser_timeout=0.2 if terminal == 'timeout' else 5)
    real_popen = subprocess.Popen
    children = []
    script = '''import json, sys, time
request = json.loads(sys.stdin.readline())
assert request['operation'] == 'search'
print('driver diagnostic', flush=True)
print(json.dumps({'type':'progress', 'event':{'stage':'waiting', 'message':'Verification'}}), flush=True)
'''
    if terminal == 'result':
        script += "print(json.dumps({'type':'result','value':[{'title':'Austen'}]}),flush=True)"
    elif terminal == 'error':
        script += "print(json.dumps({'type':'error','message':'Install dependencies'}),flush=True)"
    elif terminal == 'timeout':
        script += 'time.sleep(60)'
    def popen(command, **kwargs):
        child = real_popen([sys.executable, '-c', script], **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(bridge.subprocess, 'Popen', popen)
    events = []
    with listen(events.append):
        if terminal == 'result':
            assert bridge.run_worker('search', cfg, query='Austen') == [{'title': 'Austen'}]
        else:
            reason = {'error': 'Install dependencies', 'exit': 'stopped', 'timeout': 'timed out'}[terminal]
            with pytest.raises(RuntimeError, match=reason):
                bridge.run_worker('search', cfg, query='Austen')
    assert children[0].poll() is not None
    if terminal != 'timeout':
        assert events[0]['message'] == 'Verification'


@pytest.mark.parametrize('body_kind', ['valid', 'wrong', 'challenge'])
def test_stream_uses_browser_session_and_validates_file(monkeypatch, tmp_path, pdf_bytes, body_kind):
    payload = pdf_bytes if body_kind == 'valid' else b'%PDF-wrong file'
    response = SimpleNamespace(status_code=200, url='https://files.example/book.pdf',
                               headers={'Content-Type': 'text/html' if body_kind == 'challenge' else 'application/pdf',
                                        'Content-Length': str(len(payload))},
                               raise_for_status=lambda: None, iter_content=lambda size: [payload])
    class Context:
        def __init__(self, value): self.value = value
        def __enter__(self): return self.value
        def __exit__(self, *args): pass
    session = SimpleNamespace(headers={}, cookies=requests.cookies.RequestsCookieJar())
    def get(url, **kwargs):
        assert kwargs['stream'] is True
        assert kwargs.get('verify', True) is True
        assert session.headers['User-Agent'] == 'test-browser'
        assert session.cookies.get('verified', domain='.files.example') == 'yes'
        return Context(response)
    session.get = get
    monkeypatch.setattr(worker.requests, 'Session', lambda: Context(session))
    driver = SimpleNamespace(execute_script=lambda _: 'test-browser', get_cookies=lambda: [
        {'name': 'verified', 'value': 'yes', 'domain': '.files.example', 'secure': True}])
    browser = SimpleNamespace(driver=driver, remaining=lambda: 60)
    output = tmp_path / 'selected.part'
    args = (browser, response.url, 'https://annas-archive.gl/slow_download/example',
            output, 'pdf', hashlib.md5(pdf_bytes).hexdigest())
    events = []
    with listen(events.append):
        if body_kind == 'wrong':
            with pytest.raises(ValueError, match='MD5 mismatch'):
                worker.transfer(*args)
        elif body_kind == 'challenge':
            assert worker.transfer(*args) is None
            assert not output.exists()
        else:
            assert worker.transfer(*args)['download_host'] == 'files.example'
            assert output.read_bytes() == pdf_bytes
            assert any(event['received'] == len(pdf_bytes) for event in events)
