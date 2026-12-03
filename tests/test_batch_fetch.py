import hashlib
import io
import json
from pathlib import Path

import pytest

from pipeline import annas_experimental, cli, search, webui
from pipeline.adapters.annas_archive import AnnasArchiveAdapter
from pipeline.bulk import pending_specs
from pipeline.models import Candidate, WorkSpec
from pipeline.spec import parse_file
from tests.conftest import FakeResponse, wire_cli


def test_general_spec_discovers_anna_matches_and_rejects_wrong_books(make_config, monkeypatch):
    cfg = make_config(adapters=['annas_archive'])
    book = dict(title='Pride and Prejudice', authors=['Austen, Jane'], listed_format='pdf',
                source_url=cfg.annas_archive_url + '/md5/' + 'a' * 32)
    seen = []
    def lookup(source, query, config):
        seen.append((source, query))
        return [book, book, dict(book, title='Pride and Prejudice Study Guide'),
                dict(book, authors=['Another Author']), dict(book, listed_format='mobi')]
    monkeypatch.setattr(search, '_lookup', lookup)
    spec = WorkSpec('austen', 'Pride and Prejudice', ['Jane Austen'])
    candidates = AnnasArchiveAdapter(cfg).lookup(None, spec)
    assert seen == [('annas_archive', 'Pride and Prejudice Jane Austen')]
    assert len(candidates) == 1 and candidates[0].extra['md5'] == 'a' * 32
    assert candidates[0].fmt == 'pdf'


def test_batch_search_groups_sources_and_selects_exact_book(make_config, monkeypatch):
    cfg = make_config(adapters=['openlibrary', 'gutenberg', 'annas_archive'])
    sources = []
    def lookup(source, query, config):
        sources.append(source)
        return [dict(title='Pride and Prejudice', authors=['Austen, Jane'] if source == 'gutenberg'
                     else ['Jane Austen'], formats=['epub']),
                dict(title='Pride and Prejudice Study Guide', authors=['Other'], formats=['pdf'])]
    monkeypatch.setattr(search, '_lookup', lookup)
    result = search.search_book('Pride and Prejudice | Jane Austen', cfg)
    assert set(sources) == set(cfg.adapters)
    assert len(result['results']) == 1
    chosen = result['results'][result['selected']]
    assert chosen['title'] == 'Pride and Prejudice'
    assert set(chosen['sources']) == set(cfg.adapters)
    assert chosen['download_scope'] == 'any_source'


def test_search_excludes_retellings_and_adaptations_and_preserves_query(make_config, monkeypatch):
    books = [dict(title='Pride and Prejudice and Prudence: A Pride and Prejudice Variation', authors=['Mabry, Wynne']),
             dict(title='Pride and Prejudice [adaptation]', authors=['Jane Austen']),
             dict(title='Pride and Prejudice', authors=['Jane Austen'])]
    monkeypatch.setattr(search, '_lookup', lambda *a: books)
    result = search.search_book('Pride and Prejudice', make_config(adapters=['openlibrary']))
    assert result['selected'] == 0
    assert [b['title'] for b in result['results']] == ['Pride and Prejudice']
    assert result['results'][0]['search_query'] == 'Pride and Prejudice'
    natural = search.search_book('Pride and Prejudice by Jane Austen', make_config(adapters=['openlibrary']))
    assert natural['results'][0]['title'] == 'Pride and Prejudice'
    assert natural['selected'] == 0
    books.pop()
    empty = search.search_book('Pride and Prejudice', make_config(adapters=['openlibrary']))
    assert empty['results'] == [] and empty['selected'] is None
    assert 'Related titles' in empty['warnings'][0]


def test_agreement_between_sources_disambiguates_same_title(make_config, monkeypatch):
    def lookup(source, *args):
        if source == 'annas_archive':
            return [dict(title='A Tale of Two Cities (Illustrated Edition)', authors=['Charles Dickens'])]
        return [dict(title='A Tale of Two Cities', authors=[author]) for author in ('Charles Dickens', 'SparkNotes')]
    monkeypatch.setattr(search, '_lookup', lookup)
    result = search.search_book('A Tale of Two Cities', make_config(adapters=['openlibrary', 'annas_archive']))
    assert result['selected'] == 0
    assert result['results'][0]['authors'] == ['Charles Dickens']
    assert len(set(result['results'][0]['sources'])) == 2


def test_ambiguous_title_needs_choice_and_source_failure_keeps_other_results(make_config, monkeypatch):
    cfg = make_config(adapters=['openlibrary', 'annas_archive'])
    def lookup(source, *args):
        if source == 'annas_archive':
            raise RuntimeError('Unavailable')
        return [dict(title='Same Title', authors=[author], formats=['pdf']) for author in ('Alice', 'Bob')]
    monkeypatch.setattr(search, '_lookup', lookup)
    result = search.search_book('Same Title', cfg)
    assert result['selected'] is None
    assert len(result['results']) == 2 and result['warnings']
    assert search.search_book('Same Title | Alice', cfg)['selected'] == 0


def test_batch_spec_is_source_independent_and_preserves_existing_notes(make_config):
    cfg = make_config()
    path = cfg.specs_dir / 'book.md'
    original = '---\ntitle: Book\nauthors: [Author]\nformats: [pdf, epub]\n---\nMy notes\n'
    path.write_text(original)
    book = dict(title='Book', authors=['Author'], source='annas_archive', download_scope='any_source',
                listed_format='epub', source_url='https://example.org/md5/' + 'a' * 32)
    assert search.add_spec(book, cfg.specs_dir) == ('book', False)
    assert path.read_text() == original
    key, _ = search.add_spec(dict(book, title='New Book'), cfg.specs_dir)
    spec = parse_file(cfg.specs_dir / (key + '.md'))
    assert spec.formats == ['pdf', 'epub'] and not spec.source


def test_pdf_failure_falls_back_to_anna_without_requiring_epub(make_config, monkeypatch, fake_client,
                                                             mock_adapter, pdf_bytes):
    cfg = make_config(download_format_policy='first_available', annas_archive_browser_engine='experimental')
    path = cfg.specs_dir / 'book.md'
    path.write_text('---\ntitle: Book\nauthors: [Author]\nformats: [epub, pdf]\n---\n')
    md5 = hashlib.md5(pdf_bytes).hexdigest()
    monkeypatch.setattr(search, '_lookup', lambda *a: [dict(title='Book', authors=['Author'],
        listed_format='pdf', source_url=cfg.annas_archive_url + '/md5/' + md5)])
    client = fake_client({'broken.pdf': FakeResponse(content=b'<html>failed</html>')})
    normal = mock_adapter([
        Candidate('openlibrary', 'https://example.org/broken.pdf', 'pdf', score=99),
        Candidate('gutenberg', 'https://example.org/book.epub', 'epub', score=100),
        Candidate('arxiv', 'https://example.org/unrelated.pdf', 'pdf', title='Study Guide', score=120)])
    wire_cli(monkeypatch, client, [normal, AnnasArchiveAdapter(cfg)])
    calls = []
    def worker(operation, config, **fields):
        calls.append(operation)
        Path(fields['output']).write_bytes(pdf_bytes)
        return {'transport': 'test'}
    monkeypatch.setattr(annas_experimental, 'run_worker', worker)
    result = cli.run(cfg, [path])[0]
    assert result.status == 'ok' and len(result.saved) == 1
    assert result.saved[0].suffix == '.pdf' and calls == ['download']
    assert 'Missing formats' not in result.detail
    assert not any('epub' in url or 'unrelated' in url for url, _ in client.calls)
    record = json.loads((cfg.out_dir / 'manifest.jsonl').read_text())
    assert record['source'] == 'annas_archive' and record['extra']['md5'] == md5


def test_pdf_failure_uses_epub_and_next_book_continues(make_config, monkeypatch, fake_client,
                                                    mock_adapter, make_epub):
    cfg = make_config(download_format_policy='first_available')
    for title in ('One', 'Two'):
        (cfg.specs_dir / (title + '.md')).write_text(f'---\ntitle: {title}\nformats: [pdf, epub]\n---\n')
    client = fake_client({'book.pdf': FakeResponse(status_code=404),
                          'book.epub': FakeResponse(content=make_epub().read_bytes())})
    adapter = mock_adapter([Candidate('openlibrary', 'https://example.org/book.pdf', 'pdf', score=90),
                            Candidate('gutenberg', 'https://example.org/book.epub', 'epub', score=80)])
    wire_cli(monkeypatch, client, [adapter, mock_adapter(raises=RuntimeError('Verification timeout'), name='annas_archive')])
    results = cli.run(cfg, [cfg.specs_dir])
    assert len(results) == 2 and all(r.status == 'ok' for r in results)
    assert all('Matching PDF downloads failed.' in r.detail and 'Could not check: annas_archive' in r.detail
               for r in results)
    assert all(r.saved[0].suffix == '.epub' for r in results)
    assert pending_specs([r.spec for r in results], {r.spec.key: {'epub'} for r in results},
                         format_policy='first_available') == []
    assert all(row['all_done'] for row in webui.spec_rows(cfg)[0])


def make_post(config, job, payload, origin='http://127.0.0.1:8619'):
    handler = object.__new__(webui.make_handler(str(config), job, token='batch-test'))
    body = json.dumps(payload).encode()
    handler.path = '/fetch'
    handler.headers = {'Content-Type': 'application/json', 'Content-Length': str(len(body)),
                       'Host': '127.0.0.1:8619', 'Origin': origin, 'X-UI-Token': 'batch-test'}
    handler.rfile = io.BytesIO(body)
    responses = []
    handler._json = lambda data, code=200: responses.append((data, code))
    handler.do_POST()
    return responses[-1]


def test_fetch_endpoint_queues_only_batch_and_rejects_invalid_or_busy(tmp_path, monkeypatch):
    config = tmp_path / 'config.yaml'
    specs = tmp_path / 'specs'
    config.write_text(f'specs_dir: {specs}\ndownload_format_policy: first_available\n')
    work = []
    class Job:
        busy = False
        def start(self, kind, callback):
            if self.busy:
                return False
            work.append(callback)
            return True
    job = Job()
    seen = []
    monkeypatch.setattr(webui, '_bulk_work', lambda cfg, **fields: lambda: seen.append(fields['only']) or 0)
    books = [{'title': 'One'}, {'title': 'Two', 'source': 'annas_archive'}, {'title': 'One'}]
    assert make_post(config, job, {'books': books})[1] == 202
    assert work.pop()() == 0
    assert seen == [{'one', 'two'}]
    assert all(not parse_file(p).source and parse_file(p).formats == ['pdf'] for p in specs.glob('*.md'))
    assert make_post(config, job, {'books': books, 'format_mode': 'invalid'})[1] == 400
    assert make_post(config, job, {'books': [{'title': 'Three'}, {}]})[1] == 400
    assert not (specs / 'three.md').exists()
    assert make_post(config, job, {'books': books}, 'http://foreign.example')[1] == 403
    job.busy = True
    assert make_post(config, job, {'books': [{'title': 'Three'}]})[1] == 409
    assert not (specs / 'three.md').exists()

@pytest.mark.parametrize('fields', [
    'formats: [epub, pdf]\nisbn13: "9781234567890"',
    'formats:\n- epub\n- pdf\nisbn13: "9781234567890"',
    'isbn13: "9781234567890"',
])
def test_existing_epub_retry_updates_only_requested_formats(tmp_path, fields):
    path = tmp_path / 'book.md'
    path.write_text(f'---\ntitle: Book\n{fields}\n---\nKeep these notes.\n')
    search.add_spec(dict(title='Book', download_scope='any_source', format_mode='pdf_only'), tmp_path)
    spec = parse_file(path)
    assert spec.formats == ['pdf'] and spec.notes == 'Keep these notes.'
    assert spec.isbn13 == '9781234567890'
    assert pending_specs([spec], {'book': {'epub'}}, format_policy='first_available') == [spec]
