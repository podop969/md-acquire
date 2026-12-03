"""Bounded subprocess bridge for the optional Chrome experiment."""
from contextlib import suppress
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time

from .progress import emit


def run_worker(operation, cfg, **fields):
    if cfg.annas_archive_browser_channel != 'chrome':
        raise RuntimeError('The experimental browser needs Chrome. Set annas_archive_browser_channel: chrome.')
    timeout = (cfg.annas_archive_browser_timeout if operation == 'search'
               else cfg.annas_archive_download_timeout)
    payload = dict(operation=operation, base_url=cfg.annas_archive_url,
                   profile=str(cfg.annas_archive_profile_dir.resolve()), timeout=timeout, **fields)
    messages = queue.Queue()
    process = subprocess.Popen(
        [sys.executable, '-m', 'pipeline.annas_experimental_worker'],
        cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        start_new_session=os.name != 'nt',
    )
    def read_output():
        try:
            for line in process.stdout:
                try:
                    messages.put(json.loads(line))
                except ValueError:
                    pass  # Driver diagnostics are not part of the event protocol.
        finally:
            messages.put(None)
    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    try:
        process.stdin.write(json.dumps(payload) + '\n')
        process.stdin.close()
        while time.monotonic() < deadline:
            try:
                message = messages.get(timeout=min(0.25, max(0.01, deadline - time.monotonic())))
            except queue.Empty:
                continue
            if message is None:
                raise RuntimeError('The experimental browser stopped before completing the request. Retry, or switch to playwright mode.')
            if message.get('type') == 'progress':
                emit(**message['event'])
            elif message.get('type') == 'result':
                return message['value']
            elif message.get('type') == 'error':
                raise RuntimeError(message['message'])
        raise RuntimeError(f'Anna’s Archive {operation} timed out after {timeout:g} seconds. '
                           'Complete any browser verification, or increase the configured timeout for slow downloads.')
    finally:
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=2)
        if process.poll() is None:
            # The worker handles TERM by closing its own Chrome session.
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            else:
                process.terminate()
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
        if process.poll() is None:
            if os.name != 'nt':
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            process.wait(timeout=5)
        reader.join(timeout=1)
        process.stdout.close()
