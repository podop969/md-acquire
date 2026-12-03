"""Free-mirror download flow for the Selenium experiment.

Reuse the app's record-specific link parsers and checksum validation. Do not
fall back to navigation links or member downloads when a mirror is unavailable.
"""
import logging
from pathlib import Path
import sys
import time
from urllib.parse import parse_qsl, urlsplit
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from pipeline.annas_archive import record_md5
from pipeline.annas_download import ready_download_urls, slow_download_links, verify_selected_file

logger = logging.getLogger(__name__)


def transfer_file(driver, url, referer, folder, expected_md5):
    """Stream a supplied file URL using the browser's verified session cookies."""
    temporary = folder / (expected_md5 + '.part')
    try:
        with requests.Session() as session:
            session.headers.update({'User-Agent': driver.execute_script('return navigator.userAgent'),
                                    'Referer': referer, 'Accept-Encoding': 'identity'})
            offset = temporary.stat().st_size if temporary.exists() else 0
            if offset:
                session.headers['Range'] = 'bytes=%d-' % offset
                logger.info('Resuming at %.1f MB.', offset / 1024 / 1024)
            for cookie in driver.get_cookies():
                session.cookies.set(cookie['name'], cookie['value'], domain=cookie['domain'],
                                    path=cookie.get('path', '/'), secure=cookie.get('secure', False))
            with session.get(url, stream=True, timeout=(10, 20)) as response:
                if response.status_code in (401, 403, 429) or 'html' in response.headers.get('Content-Type', '').lower():
                    return None
                response.raise_for_status()
                append = response.status_code == 206 and offset > 0
                if offset and not append:
                    logger.info('Mirror did not honor the byte range; restarting the file safely.')
                if response.status_code == 206 and not response.headers.get('Content-Range', '').startswith('bytes %d-' % offset):
                    raise ValueError('Mirror returned an unexpected byte range')
                received = offset if append else 0
                reported = received
                with temporary.open('ab' if append else 'wb') as handle:
                    for chunk in response.iter_content(64 * 1024):
                        if chunk:
                            handle.write(chunk)
                            received += len(chunk)
                            if received - reported >= 5 * 1024 * 1024:
                                logger.info('Received %.1f MB.', received / 1024 / 1024)
                                reported = received
        with temporary.open('rb') as handle:
            prefix = handle.read(5)
        if prefix.lstrip().startswith(b'<'):
            temporary.unlink(missing_ok=True)
            return None
        fmt = 'pdf' if prefix == b'%PDF-' else 'epub'
        verify_selected_file(temporary, fmt, expected_md5)
        final = folder / (expected_md5 + '.' + fmt)
        temporary.replace(final)
        logger.info('Saved file passed format and selected-record MD5 checks: %s', final.name)
        return final
    except ValueError:
        temporary.unlink(missing_ok=True)
        raise


def selected_record_id(url, base_url):
    parts, origin = urlsplit(url), urlsplit(base_url)
    if ((parts.scheme, parts.netloc) != (origin.scheme, origin.netloc)
            or any(pair != ('check', '1') for pair in parse_qsl(parts.query, keep_blank_values=True))):
        raise ValueError('Unexpected selected-record host or query parameters')
    # The site's browser check appends ?&check=1 to an otherwise valid book URL.
    return record_md5(parts._replace(query='').geturl())


def completed_file(folder, expected_md5):
    for path in folder.iterdir():
        if not path.is_file() or path.suffix in ('.crdownload', '.tmp', '.part'):
            continue
        try:
            with path.open('rb') as handle:
                prefix = handle.read(5)
            fmt = 'pdf' if prefix == b'%PDF-' else 'epub' if prefix.startswith(b'PK') else None
            if fmt:
                verify_selected_file(path, fmt, expected_md5)
                if path.suffix.lower() != '.' + fmt:
                    path = path.rename(path.with_name(expected_md5 + '.' + fmt))
                return path
        except (OSError, ValueError):
            continue
    return None


def download_search_results(downloader, first_result):
    driver = downloader.driver
    title = ' '.join(first_result.text.lower().split())
    urls = [first_result.get_attribute('href')]
    for element in driver.find_elements('css selector', 'a[href*="/md5/"]'):
        if ' '.join(element.text.lower().split()) == title:
            url = element.get_attribute('href')
            if url not in urls:
                urls.append(url)
    for index, url in enumerate(urls[:8], 1):
        selected_record_id(url, downloader.base_url)
        logger.info('Trying same-title record %d/%d.', index, min(len(urls), 8))
        driver.get(url)
        if download_current_record(downloader):
            return True
    return False


def download_current_record(downloader):
    driver = downloader.driver
    folder = Path(downloader.download_dir)
    expected_md5 = selected_record_id(driver.current_url, downloader.base_url)
    downloader.selected_md5 = expected_md5
    logger.info('Selected Anna record: %s', expected_md5)
    driver.execute_cdp_cmd('Browser.setDownloadBehavior', {
        'behavior': 'allow', 'downloadPath': str(folder.resolve()),
    })
    deadline = time.monotonic() + 30
    mirrors = []
    while time.monotonic() < deadline:
        if downloader.challenge_present():
            if not downloader.handle_cloudflare_grid_click():
                return False
        mirrors = slow_download_links(driver.page_source, downloader.base_url, expected_md5)
        if mirrors:
            break
        if driver.find_elements('css selector', '#md5-panel-downloads'):
            # A fully rendered record may contain external links only.
            break
        time.sleep(1)
    driver.save_screenshot(str(folder.parent / 'selected-record.png'))
    if not mirrors:
        (folder.parent / 'selected-record.html').write_text(driver.page_source)
        logger.warning('No free partner links found for the selected record; refusing account/member links.')
        return False
    logger.info('Found %d free mirrors for the selected record.', len(mirrors))
    for index, mirror in enumerate(mirrors, 1):
        logger.info('Opening free mirror %d/%d.', index, len(mirrors))
        try:
            driver.get(mirror)
            deadline = time.monotonic() + 120
            attempted = set()
            while time.monotonic() < deadline:
                saved = completed_file(folder, expected_md5)
                if saved:
                    logger.info('Downloaded file passed format and selected-record MD5 checks: %s', saved.name)
                    return True
                if downloader.challenge_present():
                    if not downloader.handle_cloudflare_grid_click():
                        break
                errors = driver.find_elements('css selector', '#error-code')
                if driver.title.lower() == 'privacy error':
                    logger.warning('Mirror certificate validation failed; trying the next free mirror.')
                    break
                if errors and errors[0].is_displayed():
                    logger.warning('Mirror browser connection failed: %s', errors[0].text)
                    break
                urls = ready_download_urls(driver.page_source, driver.current_url)
                if urls:
                    url = next((u for u in urls if u not in attempted), None)
                    if url:
                        attempted.add(url)
                        logger.info('Opening supplied file URL on %s.', urlsplit(url).hostname)
                        saved = transfer_file(driver, url, mirror, folder, expected_md5)
                        if saved:
                            return True
                        try:
                            driver.get(url)
                        except Exception:
                            # Chrome can report ERR_ABORTED when navigation becomes a download.
                            if not list(folder.iterdir()):
                                raise
                time.sleep(1)
            driver.save_screenshot(str(folder.parent / ('mirror-%d.png' % index)))
        except Exception as exc:
            # Signed download URLs must not be printed in error messages.
            logger.warning('Free mirror %d failed (%s); trying the next one.', index, type(exc).__name__)
    return completed_file(folder, expected_md5) is not None
