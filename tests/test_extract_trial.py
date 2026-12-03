"""Regression checks for the optional Extract test download trial."""
import hashlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[1] / 'Extract test/AA Download extractor/AA Extractor/selected_download.py'
spec = importlib.util.spec_from_file_location('extract_selected_download', MODULE)
trial = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trial)
BASE = 'https://annas-archive.gl'
MD5 = 'a' * 32


@pytest.mark.parametrize('suffix', ['', '?check=1', '?&check=1'])
def test_accepts_record_after_browser_check(suffix):
    assert trial.selected_record_id(BASE + '/md5/' + MD5 + suffix, BASE) == MD5


@pytest.mark.parametrize('url', [
    BASE + '/account/downloaded', BASE + '/fast_download/' + MD5 + '/0/0',
    'https://other.example/md5/' + MD5, BASE + '/md5/' + MD5 + '?token=secret',
    BASE + '/md5/' + MD5 + '#other',
])
def test_rejects_wrong_record_locations(url):
    with pytest.raises(ValueError):
        trial.selected_record_id(url, BASE)


def test_requires_completed_file_and_selected_checksum(tmp_path):
    data = b'%PDF-1.4\nselected sample\n%%EOF'
    md5 = hashlib.md5(data).hexdigest()
    pending = tmp_path / 'book.pdf.crdownload'
    pending.write_bytes(data)
    (tmp_path / 'wrong.pdf').write_bytes(b'%PDF-1.4 wrong book')
    assert trial.completed_file(tmp_path, md5) is None
    completed = pending.rename(tmp_path / 'book.pdf')
    assert trial.completed_file(tmp_path, md5) == completed


def test_same_title_fallback_skips_unrelated_books(monkeypatch):
    def link(title, digest):
        return SimpleNamespace(text=title, get_attribute=lambda name: BASE + '/md5/' + digest)
    first = link('Pride and Prejudice', 'a' * 32)
    second = link('Pride and Prejudice', 'b' * 32)
    unrelated = link('Pride and Prejudice Study Guide', 'c' * 32)
    visited = []
    driver = SimpleNamespace(find_elements=lambda *args: [first, unrelated, second], get=visited.append)
    downloader = SimpleNamespace(driver=driver, base_url=BASE)
    monkeypatch.setattr(trial, 'download_current_record', lambda obj: len(visited) == 2)
    assert trial.download_search_results(downloader, first)
    assert visited == [BASE + '/md5/' + 'a' * 32, BASE + '/md5/' + 'b' * 32]


@pytest.mark.parametrize('kind', ['valid', 'wrong_file', 'html'])
def test_streamed_transfer_checks_content_and_cleans_partial_files(monkeypatch, tmp_path, kind):
    expected = b'%PDF-1.4\nselected book\n%%EOF'
    payload = {'valid': expected, 'wrong_file': b'%PDF-1.4\nother book', 'html': b'<html>Verify</html>'}[kind]
    class Response:
        status_code = 200
        headers = {'Content-Type': 'text/html' if kind == 'html' else 'application/pdf'}
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def raise_for_status(self): pass
        def iter_content(self, chunk_size): yield payload
    def get(session, url, **kwargs):
        assert kwargs['stream'] is True
        assert kwargs.get('verify', True) is True
        assert session.headers['Referer'] == BASE
        return Response()
    monkeypatch.setattr(trial.requests.Session, 'get', get)
    driver = SimpleNamespace(execute_script=lambda script: 'test-agent', get_cookies=lambda: [])
    md5 = hashlib.md5(expected).hexdigest()
    if kind == 'wrong_file':
        with pytest.raises(ValueError, match='MD5 mismatch'):
            trial.transfer_file(driver, 'https://mirror.example/book', BASE, tmp_path, md5)
    else:
        saved = trial.transfer_file(driver, 'https://mirror.example/book', BASE, tmp_path, md5)
        assert (saved.read_bytes() == expected) if saved else kind == 'html'
    assert not list(tmp_path.glob('*.part'))


@pytest.mark.parametrize('supports_range', [True, False])
def test_resume_handles_range_and_servers_that_restart(monkeypatch, tmp_path, supports_range):
    data = b'%PDF-1.4\ncomplete book\n%%EOF'
    md5 = hashlib.md5(data).hexdigest()
    (tmp_path / (md5 + '.part')).write_bytes(data[:8])
    class Response:
        status_code = 206 if supports_range else 200
        headers = {'Content-Type': 'application/pdf', 'Content-Range': 'bytes 8-26/27'}
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def raise_for_status(self): pass
        def iter_content(self, chunk_size): yield data[8:] if supports_range else data
    def get(session, url, **kwargs):
        assert session.headers['Range'] == 'bytes=8-'
        return Response()
    monkeypatch.setattr(trial.requests.Session, 'get', get)
    driver = SimpleNamespace(execute_script=lambda script: 'test-agent', get_cookies=lambda: [])
    saved = trial.transfer_file(driver, 'https://mirror.example/book', BASE, tmp_path, md5)
    assert saved.read_bytes() == data
    assert not list(tmp_path.glob('*.part'))
