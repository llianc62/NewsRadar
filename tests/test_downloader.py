# coding=utf-8
"""Downloader HTTP core: request/response, retries, stop lifecycle."""

import threading
import time

from news.downloader import Downloader, DownloadRequest


def test_invalid_url_fails_fast():
    d = Downloader({}, max_workers=2)
    try:
        r = d.submit(DownloadRequest(url="article.coverUrl", kind="html")).result(timeout=1)
        assert not r.ok and r.error.startswith("invalid url")
    finally:
        d.close()


def test_http_retries_three_times_then_succeeds(monkeypatch):
    calls = {"n": 0}

    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}
        text = "<html>ok</html>"

        def raise_for_status(self):
            pass

    def fake_get(self, url, **kw):
        calls["n"] += 1
        if calls["n"] < 3:
            raise __import__("requests").RequestException("boom")
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({}, max_workers=2)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert r.ok and "ok" in r.html and calls["n"] == 3
    finally:
        d.close()


def test_image_download_returns_bytes_and_content_type(monkeypatch):
    class Resp:
        headers = {"Content-Type": "image/jpeg"}
        content = b"\xff\xd8abc"

        def raise_for_status(self):
            pass

    monkeypatch.setattr("news.downloader.requests.Session.get",
                        lambda self, url, **kw: Resp())
    d = Downloader({}, max_workers=1, kind="image")
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a.jpg", kind="image")).result(timeout=2)
        assert r.ok and r.content == b"\xff\xd8abc" and r.content_type == "image/jpeg"
    finally:
        d.close()


def test_stop_interrupts_backoff_and_submit_after_stop():
    from news.downloader import _sleep_interruptible

    ev = threading.Event()
    t0 = time.monotonic()
    th = threading.Thread(target=_sleep_interruptible, args=(5, ev))
    th.start()
    time.sleep(0.05)
    ev.set()
    th.join(1)
    assert not th.is_alive() and time.monotonic() - t0 < 1
    d = Downloader({}, max_workers=1)
    d.stop()
    r = d.submit(DownloadRequest(url="https://e.com/a", kind="image")).result(timeout=1)
    assert not r.ok and r.error == "stopped"
    # idempotent and close after stop does not raise
    d.stop()
    d.close()
    d.close()


def test_http_inflight_stop_returns_stopped(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    class Resp:
        headers = {"Content-Type": "text/html; charset=utf-8"}
        text = "<html>ok</html>"

        def raise_for_status(self):
            pass

    def blocking_get(self, url, **kw):
        started.set()
        release.wait(2)
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", blocking_get)
    d = Downloader({}, max_workers=1)
    try:
        fut = d.submit(DownloadRequest(url="https://e.com/a", kind="html"))
        assert started.wait(1)
        d.stop()
        release.set()
        r = fut.result(timeout=2)
        assert not r.ok and r.error == "stopped"
    finally:
        d.close()


def test_import_downloader_does_not_import_crawl4ai():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).parent.parent
    out = subprocess.check_output(
        [sys.executable, "-c",
         "import news.downloader, sys; print('crawl4ai' in sys.modules)"],
        cwd=str(root),
    )
    assert out.strip() == b"False"


def test_stop_does_not_set_shared_event_and_shared_event_still_stops():
    shared = threading.Event()
    d = Downloader({}, max_workers=1, stop_event=shared)
    try:
        d.stop()
        assert not shared.is_set()
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="image")).result(timeout=1)
        assert not r.ok and r.error == "stopped"
    finally:
        d.close()

    shared2 = threading.Event()
    d2 = Downloader({}, max_workers=1, stop_event=shared2)
    try:
        shared2.set()
        r2 = d2.submit(DownloadRequest(url="https://e.com/a", kind="image")).result(timeout=1)
        assert not r2.ok and r2.error == "stopped"
    finally:
        d2.close()


def test_shared_stop_event_interrupts_http_retry_backoff(monkeypatch):
    shared = threading.Event()
    calls = {"n": 0}

    def fake_get(self, url, **kw):
        calls["n"] += 1
        raise __import__("requests").RequestException("boom")

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    d = Downloader({"crawler": {"timeout": 5}}, max_workers=1,
                   stop_event=shared)
    try:
        fut = d.submit(DownloadRequest(url="https://e.com/a", kind="html"))
        time.sleep(0.1)
        t0 = time.monotonic()
        shared.set()
        r = fut.result(timeout=2)
        assert not r.ok and r.error == "stopped"
        assert time.monotonic() - t0 < 1.0
        assert calls["n"] == 1
    finally:
        d.close()
