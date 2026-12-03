"""Optional local browser check: python tests/browser_batch_smoke.py. No external catalogue calls."""
import io
import json
import sys
import tempfile
import threading
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from playwright.sync_api import sync_playwright
from pipeline import webui
from pipeline.models import Candidate
from tests.conftest import FakeClient, FakeResponse, MockAdapter, route


def lookup(source, query, cfg):
    if query.startswith('Pride'):
        title, authors = 'Pride and Prejudice', ['Jane Austen']
    elif query.startswith('A Tale'):
        title, authors = 'A Tale of Two Cities', ['Charles Dickens']
    else:
        return [dict(title='Same Title', authors=[a], formats=['pdf']) for a in ('Alice', 'Bob')]
    return [dict(title=title + ' [adaptation]', authors=authors, formats=['pdf']),
            dict(title=title + ' Variation', authors=['Another Author'], formats=['pdf']),
            dict(title=title, authors=authors, formats=['pdf'])]


class Copies(MockAdapter):
    name = 'openlibrary'
    def lookup(self, client, spec):
        fmt = 'pdf' if spec.title.startswith('Pride') else 'epub'
        return [Candidate('openlibrary', 'https://test.example/book.' + fmt, fmt, title=spec.title, score=90)]


with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    config = root / 'config.yaml'
    config.write_text(f'specs_dir: {root}/specs\nout_dir: {root}/library\n'
                      'adapters: [openlibrary, gutenberg, annas_archive]\ndownload_format_policy: first_available\n')
    epub = io.BytesIO()
    with zipfile.ZipFile(epub, 'w') as archive:
        archive.writestr('mimetype', 'application/epub+zip')
        archive.writestr('META-INF/container.xml', '<container/>')
    client = FakeClient(route({'book.pdf': FakeResponse(content=b'%PDF-1.4\nbody\n%%EOF'),
                              'book.epub': FakeResponse(content=epub.getvalue())}))
    job = webui.Job()
    server = ThreadingHTTPServer(('127.0.0.1', 0), None)
    server.RequestHandlerClass = webui.make_handler(str(config), job, port=server.server_port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with patch('pipeline.search._lookup', lookup), patch('pipeline.cli.Client', return_value=client), \
                patch('pipeline.cli.build_adapters', return_value=[Copies()]), sync_playwright() as pw:
            browser = pw.chromium.launch(channel='chrome', headless=True)
            page = browser.new_page(viewport={'width': 1200, 'height': 1000})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(f'http://127.0.0.1:{server.server_port}/')
            page.locator('#search-query').fill('Pride and Prejudice | Jane Austen\nA Tale of Two Cities | Charles Dickens\nSame Title')
            page.locator('#search-submit').click()
            page.get_by_role('button', name='Fetch 2 books', exact=True).wait_for(state='visible')
            page.wait_for_function("!document.querySelector('#fetch-matches').disabled")
            assert page.locator('#search-results select').count() == 3
            assert 'adaptation' not in page.locator('#search-results').inner_text()
            assert 'Variation' not in page.locator('#search-results').inner_text()
            assert page.get_by_label('Match for Same Title', exact=True).input_value() == ''
            assert page.locator('#format-mode').input_value() == 'pdf_only'
            page.locator('#format-mode').select_option('pdf_first')
            page.locator('#fetch-matches').click()
            page.wait_for_function("document.querySelectorAll('#download-results li').length === 2")
            page.wait_for_timeout(1200)  # Allow the normal post-job reload.
            assert not errors, errors
            status = page.request.get(f'http://127.0.0.1:{server.server_port}/status').json()
            assert status['exit_code'] == 0 and len(status['results']) == 2
            assert all(row['result'] == 'ok' for row in status['results'])
            assert len(list((root / 'specs').glob('*.md'))) == 2
            records = [json.loads(line) for line in (root / 'library/manifest.jsonl').read_text().splitlines()]
            assert {r['format'] for r in records} == {'pdf', 'epub'}
            assert page.get_by_role('button', name='re-fetch', exact=True).count() == 2
            assert 'Missing formats' not in page.locator('#download-results').inner_text()
            assert 'No matching PDF returned' in page.locator('#download-results').inner_text()
            epub_path, = (root / 'library').glob('*.epub')
            original = epub_path.read_bytes()
            page.goto(f'http://127.0.0.1:{server.server_port}/library')
            page.get_by_role('button', name='Look for PDF').click()
            page.wait_for_url('**/#download-status')
            page.wait_for_function("document.querySelector('#download-results').textContent.includes('No matching PDF')")
            assert epub_path.read_bytes() == original
            from pipeline.spec import parse_file
            assert parse_file(root / 'specs/a-tale-of-two-cities.md').formats == ['pdf']
            assert not errors, errors
            print('PASS: PDF default, EPUB fallback, library PDF retry, and pending result.')
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
