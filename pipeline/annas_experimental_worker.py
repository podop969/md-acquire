"""Isolated Chrome worker. No desktop mouse control or personal browser profile."""
from contextlib import suppress
import json
import logging
import os
from pathlib import Path
import platform
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode, urlsplit
import zipfile

import requests

from .annas_archive import AnnaSearchError, parse_results, record_md5, validate_base_url
from .annas_download import ready_download_urls, slow_download_links, verify_selected_file
from .progress import emit, listen


class Stopped(BaseException):
    pass


def send(message):
    print(json.dumps(message), flush=True)


def open_browser(profile):
    try:
        import certifi
        import undetected_chromedriver as uc
    except ImportError as exc:
        raise RuntimeError('Install requirements-annas-experimental.txt using the Python that runs the app.') from exc
    os.environ.setdefault('SSL_CERT_FILE', certifi.where())
    logging.getLogger('undetected_chromedriver').setLevel(logging.CRITICAL)
    cache = profile.parent / 'experimental-driver'
    uc.Patcher.data_path = str(cache)
    if platform.system() == 'Darwin' and platform.machine() == 'arm64':
        original_platform = uc.Patcher._set_platform_name
        original_patch = uc.Patcher.patch_exe
        def native_platform(patcher):
            original_platform(patcher)
            if not patcher.is_old_chromedriver:
                patcher.platform_name = 'mac-arm64'
        def signed_patch(patcher):
            original_patch(patcher)
            subprocess.run(['codesign', '--force', '--sign', '-', patcher.executable_path],
                           check=True, capture_output=True, timeout=15)
        uc.Patcher._set_platform_name = native_platform
        uc.Patcher.patch_exe = signed_patch
    executable = uc.find_chrome_executable()
    if not executable:
        raise RuntimeError('Install Google Chrome to use the experimental browser mode.')
    version = None
    if platform.system() == 'Darwin':
        info = Path(executable).parent.parent / 'Info.plist'
        if info.exists():
            version = int(plistlib.loads(info.read_bytes())['CFBundleShortVersionString'].split('.')[0])
    profile.mkdir(parents=True, exist_ok=True)
    options = uc.ChromeOptions()
    options.add_argument('--disable-blink-features=AutomationControlled')
    options.add_argument('--window-size=1280,900')
    options.add_experimental_option('prefs', {'download.prompt_for_download': False,
                                             'plugins.always_open_pdf_externally': True})
    emit('connecting', 'Opening the experimental Chrome session.')
    try:
        driver = uc.Chrome(options=options, browser_executable_path=executable,
                           user_data_dir=str(profile), version_main=version,
                           use_subprocess=True)
    except Exception as exc:
        raise RuntimeError('Could not start experimental Chrome. Close its previous window and retry; '
                           'the matching driver may need an internet connection to install.') from exc
    driver.set_page_load_timeout(25)
    driver.set_script_timeout(10)
    return driver


class Browser:
    def __init__(self, driver, deadline):
        self.driver = driver
        self.deadline = deadline
        self.next_attempt = 0
        self.attempts = 0
        self.last_notice = None

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError('Anna’s Archive operation timed out. Increase the timeout for a slow transfer.')
        return left

    def wait(self):
        self.remaining()
        if not self.driver.window_handles:
            raise RuntimeError('The Anna’s Archive browser was closed. Retry to open it again.')
        time.sleep(min(0.5, self.remaining()))

    def navigate(self, url):
        from selenium.common.exceptions import TimeoutException
        self.driver.set_page_load_timeout(max(1, min(25, self.remaining())))
        try:
            self.driver.get(url)
        except TimeoutException:
            pass  # A verification page may still be loading.

    def verification(self):
        """Wait for automatic checks; try visible checkboxes inside this browser only."""
        from selenium.common.exceptions import WebDriverException
        title = self.driver.title.lower()
        text = self.driver.find_element('tag name', 'body').text.lower()
        checking = (any(x in title for x in ('just a moment', 'ddos-guard', 'security check'))
                    or any(x in text for x in (
                        'checking your browser', 'verify you are human',
                        'verify that you are human', 'performing security verification'))
                    or any(element.is_displayed() for element in self.driver.find_elements(
                        'css selector', '#challenge-form, #cf-challenge-running, .cf-turnstile')))
        if not checking:
            return False
        message = 'Waiting for browser verification. If a prompt remains, complete it in the Chrome window.'
        if self.last_notice != message:
            emit('waiting', message)
            self.last_notice = message
        if self.attempts >= 3 or time.monotonic() < self.next_attempt:
            return True
        self.next_attempt = time.monotonic() + 10
        driver = self.driver
        try:
            frames = driver.find_elements('css selector', 'iframe')
            for frame in [None, *frames]:
                driver.switch_to.default_content()
                if frame is not None:
                    driver.switch_to.frame(frame)
                for checkbox in driver.find_elements('css selector', 'input[type="checkbox"], [role="checkbox"]'):
                    if checkbox.is_displayed() and checkbox.is_enabled():
                        checkbox.click()
                        self.attempts += 1
                        return True
        except WebDriverException:
            pass
        finally:
            with suppress(WebDriverException):
                driver.switch_to.default_content()
        return True


def search(browser, query, base):
    from selenium.common.exceptions import WebDriverException
    browser.navigate(base.rstrip('/') + '/search?' + urlencode({'q': query, 'check': '1'}))
    while True:
        browser.remaining()
        try:
            if not browser.verification():
                return parse_results(browser.driver.page_source, base)
        except (AnnaSearchError, WebDriverException):
            pass  # Verification redirects can replace the document during a read.
        browser.wait()


def transfer(browser, url, referer, output, fmt, md5):
    """Stream through the verified session; exact file checks reject partial/wrong data."""
    driver = browser.driver
    with requests.Session() as session:
        session.headers.update({'User-Agent': driver.execute_script('return navigator.userAgent'),
                                'Referer': referer, 'Accept-Encoding': 'identity'})
        for cookie in driver.get_cookies():
            session.cookies.set(cookie['name'], cookie['value'], domain=cookie['domain'],
                                path=cookie.get('path', '/'), secure=cookie.get('secure', False))
        with session.get(url, stream=True, timeout=(min(10, browser.remaining()), min(20, browser.remaining()))) as response:
            if response.status_code in (401, 403, 429) or 'html' in response.headers.get('Content-Type', '').lower():
                return None
            response.raise_for_status()
            size = response.headers.get('Content-Length', '')
            total = int(size) if size.isdigit() and not response.headers.get('Content-Encoding') else None
            received = 0
            emit('downloading', 'Receiving the selected book.', received=0, total=total)
            with output.open('wb') as handle:
                for chunk in response.iter_content(64 * 1024):
                    browser.remaining()
                    if chunk:
                        handle.write(chunk)
                        received += len(chunk)
                        emit('downloading', 'Receiving the selected book.', received=received, total=total)
            verify_selected_file(output, fmt, md5)
            if fmt == 'epub':
                with zipfile.ZipFile(output) as archive:
                    if archive.testzip() is not None:
                        raise ValueError('The downloaded EPUB is damaged.')
            return {'download_host': urlsplit(response.url).hostname, 'partner_page': referer,
                    'transport': 'experimental-verified-session-request'}


def download(browser, request, scratch):
    from selenium.common.exceptions import WebDriverException
    driver = browser.driver
    md5 = record_md5(request['url'])
    if md5 != request['md5'] or request['fmt'] not in ('epub', 'pdf'):
        raise ValueError('Invalid selected Anna file.')
    output = Path(request['output'])
    driver.execute_cdp_cmd('Browser.setDownloadBehavior', {'behavior': 'allow', 'downloadPath': str(scratch)})
    browser.navigate(request['url'])
    while True:
        browser.remaining()
        if not browser.verification():
            mirrors = slow_download_links(driver.page_source, request['base_url'], md5)
            if mirrors:
                break
            if driver.find_elements('css selector', '#md5-panel-downloads'):
                raise RuntimeError('This selected edition has no free partner mirrors. Choose another PDF/EPUB result and add it to specs.')
        browser.wait()
    for index, mirror in enumerate(mirrors, 1):
        emit('waiting', f'Opening free mirror {index} of {len(mirrors)}. Waiting for its download link.')
        try:
            browser.navigate(mirror)
            mirror_deadline = time.monotonic() + min(120, browser.remaining())
            attempted = set()
            while time.monotonic() < mirror_deadline:
                browser.remaining()
                for path in scratch.iterdir():
                    if path.is_file() and path.suffix not in ('.crdownload', '.tmp', '.part'):
                        try:
                            verify_selected_file(path, request['fmt'], md5)
                        except ValueError:
                            continue
                        shutil.copyfile(path, output)
                        return {'download_host': urlsplit(driver.current_url).hostname,
                                'partner_page': mirror, 'transport': 'experimental-browser'}
                if driver.title.lower() == 'privacy error' or driver.find_elements('css selector', '#error-code'):
                    break
                if browser.verification():
                    browser.wait()
                    continue
                current, expected = urlsplit(driver.current_url), urlsplit(mirror)
                if (current.netloc, current.path) == (expected.netloc, expected.path):
                    controls = driver.find_elements('css selector',
                        'a[href], button[onclick*="clipboard.writeText"], [data-clipboard-text], input[readonly], textarea[readonly]')
                    html = ''.join(control.get_attribute('outerHTML') for control in controls if control.is_displayed())
                    for url in ready_download_urls(html, driver.current_url):
                        if url in attempted:
                            continue
                        attempted.add(url)
                        result = transfer(browser, url, mirror, output, request['fmt'], md5)
                        if result:
                            return result
                        emit('waiting', 'The file server needs a browser step. Complete verification if prompted.')
                        browser.navigate(url)
                        break
                browser.wait()
        except (requests.RequestException, ValueError, WebDriverException):
            # Never expose signed URLs/cookies from provider exception strings.
            if not driver.window_handles:
                raise RuntimeError('The Anna’s Archive browser was closed before the download completed.')
        output.unlink(missing_ok=True)
        emit('retrying', 'This mirror could not supply a verified file. Trying another free mirror.')
    raise RuntimeError('The listed free mirrors failed. Retry later or select another edition.')


def main():
    driver = None
    def stop(*args):
        raise Stopped()
    signal.signal(signal.SIGTERM, stop)
    try:
        request = json.loads(sys.stdin.readline())
        validate_base_url(request['base_url'])
        profile = Path(request['profile'])
        with listen(lambda event: send({'type': 'progress', 'event': event})):
            deadline = time.monotonic() + request['timeout']
            driver = open_browser(profile)
            browser = Browser(driver, deadline)
            if request['operation'] == 'search':
                value = search(browser, request['query'], request['base_url'])
            else:
                with tempfile.TemporaryDirectory(prefix='anna-transfer-', dir=profile.parent) as temporary:
                    value = download(browser, request, Path(temporary).resolve())
        driver.quit()
        driver = None
        send({'type': 'result', 'value': value})
    except Stopped:
        pass
    except Exception as exc:
        # Only our explicit messages are exposed. Selenium/HTTP exceptions may carry signed URLs.
        message = str(exc) if type(exc) is RuntimeError else 'The experimental browser failed. Close its window and retry, or switch to playwright mode.'
        send({'type': 'error', 'message': message})
    finally:
        if driver is not None:
            with suppress(Exception):
                driver.quit()


if __name__ == '__main__':
    main()
