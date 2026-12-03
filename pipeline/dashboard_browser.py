"""Headless Playwright session owned by the local dashboard."""
import asyncio
import base64
from contextlib import contextmanager, suppress
import secrets
import threading
import time
from urllib.parse import urlencode, urlsplit

from .annas_archive import AnnaSearchError, parse_results


CHALLENGE_VISIBLE = """() => /just a moment|verify|verification|ddos-guard|security check|attention required|access denied|captcha/i.test(document.title)
                    || !!document.querySelector('#challenge-form,#cf-challenge-running,.cf-turnstile,iframe[src*="challenges.cloudflare.com"],iframe[src*="captcha"]')"""
CHECK_WAIT_SECONDS = 12
CHECK_REQUIRED = 'The site still requires verification. Skipping this source or mirror.'


class VerificationWait:
    """Allow a site-managed check time to finish on its own."""
    def __init__(self):
        self.started = None

    async def expired(self, page):
        if not await page.evaluate(CHALLENGE_VISIBLE):
            self.started = None
            return False
        now = time.monotonic()
        if self.started is None:
            self.started = now
        return now - self.started >= CHECK_WAIT_SECONDS


class DashboardBrowser:
    """All Playwright calls run on one loop, including dashboard clicks."""

    def __init__(self):
        self.lock = threading.Lock()
        self.loop = self.thread = None
        self.pw = self.context = self.idle = None
        self.batch_running = threading.Event()
        self.operation = None
        self.closing = None
        self.active = False
        self.shown = None

    @contextmanager
    def batch(self):
        self.batch_running.set()
        try:
            yield
        finally:
            self.batch_running.clear()
            with self.lock:
                if self.loop:
                    self.loop.call_soon_threadsafe(self._schedule_idle_close)

    def _schedule_idle_close(self):
        if self.idle:
            self.idle.cancel()
        if not self.active and not self.batch_running.is_set():
            self.idle = self.loop.call_later(120, self._expire)

    def _expire(self):
        if not self.active and not self.batch_running.is_set():
            self.closing = self.loop.create_task(self._close())

    def run(self, cfg, timeout, operation):
        with self.lock:
            if self.loop is None:
                self.loop = asyncio.new_event_loop()
                self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
                self.thread.start()
            future = asyncio.run_coroutine_threadsafe(self._run(cfg, timeout, operation), self.loop)
        return future.result()

    async def _run(self, cfg, timeout, operation):
        from playwright.async_api import async_playwright
        if self.idle:
            self.idle.cancel()
        if self.active:
            raise RuntimeError('Another dashboard browser operation is running.')
        self.prompts_enabled = cfg.show_verification_prompts
        self.active = True
        self.operation = asyncio.current_task()
        try:
            if self.closing:
                await self.closing
                self.closing = None
            if self.context is None:
                self.pw = await async_playwright().start()
                channel = cfg.annas_archive_browser_channel
                profile = cfg.annas_archive_profile_dir.resolve().with_name(
                    cfg.annas_archive_profile_dir.name + '-dashboard')
                try:
                    self.context = await self.pw.chromium.launch_persistent_context(
                        str(profile), channel=None if channel == 'chromium' else channel,
                        headless=True, accept_downloads=True, viewport={'width': 1000, 'height': 700})
                except Exception as exc:
                    raise RuntimeError('Background browser could not start. Check the configured browser installation and dashboard profile.') from exc
            return await asyncio.wait_for(operation(self.context), timeout)
        finally:
            self.active = False
            self.shown = None
            if self.context:
                try:
                    # Keep cookies and the browser process, drop pages and their listeners.
                    old = self.context.pages
                    await self.context.new_page()
                    for page in old:
                        await page.close()
                except Exception:
                    await self._close()
            elif self.pw:
                await self._close()
            self.operation = None
            self._schedule_idle_close()

    async def _close(self):
        context, pw = self.context, self.pw
        self.context = self.pw = None
        if context:
            with suppress(Exception):
                await context.close()
        if pw:
            with suppress(Exception):
                await pw.stop()

    async def _shutdown(self):
        if self.operation:
            self.operation.cancel()
            with suppress(asyncio.CancelledError):
                await self.operation
        if self.idle:
            self.idle.cancel()
        if self.closing:
            await self.closing
        await self._close()

    def close(self):
        with self.lock:
            if self.loop is None:
                return
            asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop).result()
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()
            self.loop.close()
            self.loop = None

    def search(self, cfg, query):
        async def find(context):
            from playwright.async_api import Error, TimeoutError as BrowserTimeout
            page = context.pages[0] if context.pages else await context.new_page()
            url = cfg.annas_archive_url.rstrip('/') + '/search?' + urlencode({'q': query, 'check': '1'})
            with suppress(BrowserTimeout):
                await page.goto(url, wait_until='domcontentloaded', timeout=30000)
            wait = VerificationWait()
            while True:
                try:
                    return parse_results(await page.content(), cfg.annas_archive_url)
                except (AnnaSearchError, Error):
                    if page.is_closed():
                        raise AnnaSearchError('The background search page closed.')
                if not cfg.show_verification_prompts:
                    with suppress(Error):
                        if await wait.expired(page):
                            raise AnnaSearchError(CHECK_REQUIRED)
                await asyncio.sleep(.5)
        try:
            return self.run(cfg, cfg.annas_archive_browser_timeout, find)
        except TimeoutError as exc:
            raise AnnaSearchError('Anna’s Archive background search timed out.') from exc
        except RuntimeError as exc:
            raise AnnaSearchError(str(exc)) from exc

    def interact(self, payload):
        with self.lock:
            if self.loop is None:
                return {}
            future = asyncio.run_coroutine_threadsafe(self._interact(payload), self.loop)
        return future.result()

    async def _interact(self, payload):
        from playwright.async_api import Error
        if not self.active or not self.prompts_enabled or not self.context:
            return {}
        for page in reversed(self.context.pages):
            if urlsplit(page.url).scheme not in ('http', 'https'):
                continue
            try:
                challenge = await page.evaluate(CHALLENGE_VISIBLE)
                if not challenge or not self.active:
                    continue
                if not self.shown or self.shown[0] is not page or self.shown[1] != page.url:
                    self.shown = (page, page.url, secrets.token_urlsafe(18))
                token = self.shown[2]
                if payload.get('action'):
                    if payload.get('token') != token:
                        return {}
                    action = payload['action']
                    if action == 'click':
                        x, y = payload.get('x'), payload.get('y')
                        if not (type(x) is int and 0 <= x < 1000 and type(y) is int and 0 <= y < 700):
                            raise ValueError('Invalid click position.')
                        await page.mouse.click(x, y)
                    elif action == 'text' and isinstance(payload.get('text'), str) and len(payload['text']) == 1 and payload['text'].isprintable():
                        await page.keyboard.insert_text(payload['text'])
                    elif action == 'key' and payload.get('key') in ('Tab', 'Shift+Tab', 'Space', 'Enter', 'ArrowDown', 'ArrowUp', 'PageDown', 'PageUp', 'Backspace', 'Delete'):
                        await page.keyboard.press(payload['key'])
                    else:
                        raise ValueError('Unsupported verification input.')
                    return {}
                frame = await page.screenshot(type='jpeg', quality=70, timeout=2000)
                if not self.active or not self.shown or self.shown[2] != token:
                    return {}
                return {'token': token, 'host': urlsplit(page.url).hostname,
                        'image': base64.b64encode(frame).decode('ascii')}
            except Error:
                continue
        self.shown = None
        return {}
