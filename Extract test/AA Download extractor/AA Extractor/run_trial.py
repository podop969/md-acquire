"""Bounded macOS trial of the real experimental downloader, separate from the app.

From the repository root, install requirements-trial.txt in an isolated venv,
then run this file with --base-url https://annas-archive.gl to probe access.
Add --download only when ready for the original physical mouse-click routines.
The default query is Pride and Prejudice by Jane Austen. Fresh browser profiles,
screenshots, downloaded files, and summary.json stay under ignored .browser/.

--secure-dns uses Google DNS over HTTPS in the trial profile only.
--launch-via-open compares macOS LaunchServices with UC's subprocess launcher.
--profile-dir reuses a dedicated profile under .browser/ so a VPN/proxy extension
configured there can be retained. Never use your everyday Chrome profile.
A page_loaded result is connectivity evidence, not proof of solving a challenge.
A downloaded result requires PDF/EPUB format checks and the selected-record MD5;
the original script's boolean success result alone is insufficient.
"""
import argparse
import hashlib
import json
import os
import platform
import plistlib
import signal
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit


class TrialTimeout(BaseException):
    """Escape the legacy script's broad exception handlers on timeout."""


def timeout_handler(signum, frame):
    raise TrialTimeout('Trial deadline reached')


def valid_downloads(folder, expected_md5=None):
    if expected_md5 is None:
        return []
    files = []
    for path in folder.iterdir():
        if not path.is_file() or path.suffix.lower() not in ('.pdf', '.epub'):
            continue
        try:
            if path.suffix.lower() == '.pdf':
                with path.open('rb') as handle:
                    valid = handle.read(5) == b'%PDF-'
            else:
                with zipfile.ZipFile(path) as archive:
                    valid = archive.read('mimetype').strip() == b'application/epub+zip'
                    valid = valid and archive.testzip() is None
            if valid:
                with path.open('rb') as handle:
                    digest = hashlib.file_digest(handle, 'sha256').hexdigest()
                with path.open('rb') as handle:
                    md5 = hashlib.file_digest(handle, 'md5').hexdigest()
                if md5 == expected_md5:
                    files.append({'name': path.name, 'bytes': path.stat().st_size, 'sha256': digest, 'md5': md5})
        except (OSError, KeyError, zipfile.BadZipFile):
            continue
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='https://annas-archive.gl')
    parser.add_argument('--download', action='store_true', help='Run original search/download and physical mouse routines.')
    parser.add_argument('--timeout', type=int, default=240)
    parser.add_argument('--query', default='Pride and Prejudice Jane Austen')
    parser.add_argument('--record-url', help='Retry an already selected book without searching again.')
    parser.add_argument('--resume-file', type=Path, help='Resume a partial file for the explicitly selected record.')
    parser.add_argument('--chrome-version', type=int)
    parser.add_argument('--profile-dir', type=Path, help='Reuse a dedicated profile under the repository .browser directory.')
    parser.add_argument('--secure-dns', action='store_true', help='Use Google DNS over HTTPS in this fresh trial profile only.')
    parser.add_argument('--launch-via-open', action='store_true', help='Launch isolated Chrome through macOS LaunchServices.')
    parser.add_argument('--chrome', default='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    args = parser.parse_args()
    if urlsplit(args.base_url).scheme != 'https' or not urlsplit(args.base_url).hostname:
        parser.error('--base-url must be an HTTPS address')
    if not 30 <= args.timeout <= 1800:
        parser.error('--timeout must be between 30 and 1800 seconds')
    if args.resume_file and not args.record_url:
        parser.error('--resume-file requires --record-url')
    if args.record_url:
        from selected_download import selected_record_id
        selected_record_id(args.record_url, args.base_url)

    root = Path(__file__).resolve().parents[3]
    if args.profile_dir:
        selected_profile = args.profile_dir.expanduser().resolve()
        browser_root = (root / '.browser').resolve()
        if not selected_profile.is_relative_to(browser_root) or selected_profile == browser_root:
            parser.error('--profile-dir must be a dedicated subdirectory of this repository\'s .browser directory')
    output = root / '.browser' / ('extract-trial-' + time.strftime('%Y%m%d-%H%M%S'))
    downloads = output / 'downloads'
    downloads.mkdir(parents=True)
    if args.resume_file:
        record_id = selected_record_id(args.record_url, args.base_url)
        shutil.copyfile(args.resume_file, downloads / (record_id + '.part'))
    profile = selected_profile if args.profile_dir else output / 'profile'
    profile.mkdir(parents=True, exist_ok=True)
    if args.secure_dns:
        state_path = profile / 'Local State'
        state = json.loads(state_path.read_text()) if state_path.exists() else {}
        state.setdefault('async_dns', {})['enabled'] = True
        state.setdefault('dns_over_https', {}).update(
            mode='secure', templates='https://dns.google/dns-query{?dns}')
        state_path.write_text(json.dumps(state))
    result = {'base_url': args.base_url, 'mode': 'download' if args.download else 'probe',
              'query': args.query, 'secure_dns': args.secure_dns, 'launch_via_open': args.launch_via_open,
              'status': 'starting', 'verified_files': []}
    downloader = None
    start = time.monotonic()
    signal.signal(signal.SIGALRM, timeout_handler)
    signal.alarm(args.timeout)
    try:
        # python.org macOS builds may lack configured root certificates for urllib.
        # Use the installed CA bundle while retaining full certificate verification.
        import certifi
        os.environ.setdefault('SSL_CERT_FILE', certifi.where())
        import automated_click_script_final as original
        original.uc.Patcher.data_path = str(output / 'driver-cache')
        if args.launch_via_open:
            if platform.system() != 'Darwin':
                raise ValueError('--launch-via-open requires macOS')

            def launch_chrome(executable, *arguments):
                subprocess.run(['open', '-n', '-a', executable, '--args', *arguments],
                               check=True, timeout=15)
                expected_profile = '--user-data-dir=' + str(profile)
                for _ in range(30):
                    processes = subprocess.check_output(['ps', '-axo', 'pid=,command='], text=True)
                    for line in processes.splitlines():
                        fields = line.strip().split(None, 1)
                        if len(fields) == 2 and fields[1].startswith(executable + ' ') and expected_profile in fields[1]:
                            return int(fields[0])
                    time.sleep(0.25)
                raise RuntimeError('Could not identify the isolated Chrome process')

            original.uc.start_detached = launch_chrome
        # UC 3.5.5 selects mac-x64 on every Mac. Keep its download/patch logic,
        # but request Google's native driver on Apple Silicon.
        if platform.system() == 'Darwin' and platform.machine() == 'arm64':
            set_platform = original.uc.Patcher._set_platform_name

            def set_native_platform(patcher):
                set_platform(patcher)
                if not patcher.is_old_chromedriver:
                    patcher.platform_name = 'mac-arm64'

            original.uc.Patcher._set_platform_name = set_native_platform
            patch_exe = original.uc.Patcher.patch_exe

            def patch_and_sign(patcher):
                patch_exe(patcher)
                # UC modifies executable bytes, invalidating the ARM64 signature.
                # Re-sign this local test binary; do not change macOS security settings.
                subprocess.run(['codesign', '--force', '--sign', '-', patcher.executable_path],
                               check=True, capture_output=True, timeout=15)

            original.uc.Patcher.patch_exe = patch_and_sign
        version = args.chrome_version
        info = Path(args.chrome).parent.parent / 'Info.plist'
        if version is None and info.exists():
            version = int(plistlib.loads(info.read_bytes())['CFBundleShortVersionString'].split('.')[0])
        result['chrome_major'] = version
        print(json.dumps({'stage': 'launching_actual_downloader', 'chrome_major': version,
                          'output': str(output)}), flush=True)
        downloader = original.GridClickDownloader(
            download_dir=str(downloads), base_url=args.base_url, chrome_version=version,
            browser_executable_path=args.chrome, user_data_dir=str(profile),
        )
        driver = downloader.driver
        driver.set_page_load_timeout(30)
        driver.set_script_timeout(15)
        driver.get(args.base_url)
        time.sleep(3)
        result['page_title'] = driver.title
        result['challenge_observed'] = downloader.challenge_present()
        driver.save_screenshot(str(output / 'initial.png'))
        if driver.current_url.startswith('chrome-error:'):
            result['status'] = 'navigation_failed'
        elif args.download:
            original_handler = downloader.handle_cloudflare_grid_click
            result['challenge_attempts'] = []

            def record_challenge_attempt():
                detected = downloader.challenge_present()
                if detected:
                    result['challenge_observed'] = True
                    driver.save_screenshot(str(output / ('challenge-%d.png' % len(result['challenge_attempts']))))
                handled = original_handler()
                if detected:
                    result['challenge_attempts'].append({'script_reported_success': bool(handled)})
                return handled

            downloader.handle_cloudflare_grid_click = record_challenge_attempt
            print(json.dumps({'stage': 'original_search_and_download',
                              'challenge_observed': result['challenge_observed']}), flush=True)
            if args.record_url:
                driver.get(args.record_url)
                result['script_reported_success'] = bool(downloader.attempt_download_from_current_page())
            else:
                result['script_reported_success'] = bool(downloader.process_single_search(args.query, 'grid'))
            result['selected_md5'] = getattr(downloader, 'selected_md5', None)
            for _ in range(30):
                result['verified_files'] = valid_downloads(downloads, result['selected_md5'])
                if result['verified_files']:
                    break
                time.sleep(1)
            result['status'] = 'downloaded' if result['verified_files'] else 'no_verified_download'
        else:
            result['status'] = 'page_loaded'
    except TrialTimeout:
        result['status'] = 'timed_out'
    except KeyboardInterrupt:
        result['status'] = 'interrupted'
    except Exception as exc:
        result['status'] = 'error'
        result['error'] = type(exc).__name__ + ': ' + str(exc).splitlines()[0][:400]
    finally:
        signal.alarm(0)
        if downloader is not None:
            result['selected_md5'] = getattr(downloader, 'selected_md5', None)
            try:
                downloader.driver.save_screenshot(str(output / 'final.png'))
                result['final_title'] = downloader.driver.title
                url = urlsplit(downloader.driver.current_url)
                result['final_host'] = url.hostname
            except Exception:
                pass
            try:
                downloader.close()
            except Exception:
                pass
        result['elapsed_seconds'] = round(time.monotonic() - start, 1)
        (output / 'summary.json').write_text(json.dumps(result, indent=2))
        print(json.dumps(result), flush=True)
        print('Artifacts: ' + str(output), flush=True)
    return 0 if result['status'] in ('page_loaded', 'downloaded') else 1


if __name__ == '__main__':
    raise SystemExit(main())
