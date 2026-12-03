"""Run directly with installed Chrome. All catalogue and file responses are local."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from playwright.async_api import BrowserType
from playwright.sync_api import sync_playwright
from pipeline import webui

unattended = "--unattended" in sys.argv
pdf = b'%PDF-1.4\nfixture\n%%EOF\n'
md5 = hashlib.md5(pdf).hexdigest()


class Catalogue(BaseHTTPRequestHandler):
    def do_GET(self):
        mime = 'text/html'
        if self.path.startswith('/search?'):
            if 'Blocked' in self.path:
                body = '<title>Verify</title><p>Human verification required</p>'
            elif 'searched=1' in self.headers.get('Cookie', ''):
                body = f'<a class="js-vim-focus" href="/md5/{md5}"><h3>Example</h3><span class="text-gray-500">English [en], pdf, 1MB</span></a>'
            else:
                body = """<title>Verify</title><button style="width:300px;height:100px" onclick="document.cookie='searched=1; path=/';location.reload()">Continue</button>"""
                if unattended:
                    body = "<title>Verify</title><script>setTimeout(() => {document.cookie='searched=1; path=/';location.reload()}, 200)</script>"
        elif self.path.startswith('/md5/'):
            body = f'<a href="/slow_download/{md5}/1/1">Download</a>'
            if unattended:
                body += f'<a href="/slow_download/{md5}/2/1">Alternate mirror</a>'
        elif self.path.startswith('/slow_download/'):
            if 'downloaded=1' in self.headers.get('Cookie', '') or self.path.endswith('/2/1'):
                body = '<a href="/sample.pdf">Download now</a>'
            else:
                body = """<title>Verify</title><button style="width:300px;height:100px" onclick="document.cookie='downloaded=1; path=/';location.reload()">Continue</button>"""
        elif self.path == '/sample.pdf':
            body, mime = pdf, 'application/pdf'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else body.encode())

    def log_message(self, *args):
        pass


with TemporaryDirectory() as folder:
    root = Path(folder)
    catalogue = ThreadingHTTPServer(('127.0.0.1', 0), Catalogue)
    config = root / 'config.yaml'
    config.write_text(f'specs_dir: {root}/specs\nout_dir: {root}/books\nadapters: [annas_archive]\n'
                      f'annas_archive_url: http://127.0.0.1:{catalogue.server_port}\n'
                      'download_format_policy: first_available\nannas_archive_mode: browser\nin_app_verification: true\n')
    if unattended:
        with config.open('a') as stream:
            stream.write('show_verification_prompts: false\n')
    job = webui.Job()
    dashboard = ThreadingHTTPServer(('127.0.0.1', 0), None)
    dashboard.RequestHandlerClass = webui.make_handler(str(config), job, port=dashboard.server_port)
    for server in (catalogue, dashboard):
        Thread(target=server.serve_forever, daemon=True).start()
    try:
        with (patch('pipeline.cli.enrich', return_value=[]),
              patch.object(BrowserType, 'launch_persistent_context', autospec=True,
                           side_effect=BrowserType.launch_persistent_context) as launch,
              sync_playwright() as pw):
            client = pw.chromium.launch(channel='chrome')
            page = client.new_page(viewport={'width': 800, 'height': 700})
            page.goto(f'http://127.0.0.1:{dashboard.server_port}')
            page.locator('#search-query').fill('Example')
            page.locator('#search-submit').click()
            frame = page.locator('#verification-frame')
            if unattended:
                assert frame.count() == 0
            else:
                frame.click(position={'x': 35, 'y': 25})
            page.locator('#fetch-matches').click()
            if not unattended:
                frame.wait_for(state='visible')
                frame.focus()
                frame.press('Tab')
                frame.press('Enter')
            page.wait_for_function("document.querySelector('#download-results').textContent.includes('Saved')")
            assert launch.await_count == 1
            assert launch.call_args.kwargs['headless'] is True
            assert next((root / 'books').glob('*.pdf')).read_bytes() == pdf
            assert not page.locator('#verification-panel').is_visible()
            if unattended:
                page.reload()
                page.locator('#search-query').fill('Blocked')
                page.locator('#search-submit').click()
                page.get_by_text('The site still requires verification.', exact=False).first.wait_for()
                assert frame.count() == 0
            print('Passed dashboard verification, search, fetch and file validation.')
    finally:
        for server in (catalogue, dashboard):
            server.shutdown()
            server.server_close()
        dashboard.RequestHandlerClass.dashboard_browser.close()
