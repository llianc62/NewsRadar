# coding=utf-8
"""Downloader error classification and strict WAF response detection."""

import requests

from news.downloader import (
    DownloadRequest, DownloadResponse, Downloader,
    classify_request_error, looks_like_waf_response,
)


def test_classify_request_error_kinds():
    assert classify_request_error(
        requests.exceptions.SSLError("SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF')")
    ) == "ssl_eof"
    assert classify_request_error(
        requests.exceptions.SSLError("certificate verify failed")
    ) == "ssl_error"
    assert classify_request_error(
        requests.exceptions.ProxyError("Unable to connect to proxy")
    ) == "proxy_error"
    assert classify_request_error(requests.exceptions.ReadTimeout("read timed out")) == "timeout"
    assert classify_request_error(requests.exceptions.ConnectTimeout("timeout")) == "timeout"
    assert classify_request_error(requests.exceptions.ConnectionError("refused")) == "connection_error"
    assert classify_request_error(requests.exceptions.InvalidURL("bad")) == "invalid_url"
    assert classify_request_error(requests.exceptions.RequestException("boom")) == "unknown"


def test_waf_response_strict_negatives():
    long_body = "<html><body><h1>教程</h1><p>" + "滑动验证码识别方法讲解 " * 40 + "</p></body></html>"
    assert looks_like_waf_response(200, {}, long_body) is False
    assert looks_like_waf_response(
        429, {"Set-Cookie": "acw_tc=abc; Path=/"}, "Too Many Requests") is False
    assert looks_like_waf_response(403, {}, "<html><body>Forbidden</body></html>") is False


def test_waf_response_positives():
    assert looks_like_waf_response(
        200, {}, "<html><head><title>滑动验证</title></head></html>") is True
    assert looks_like_waf_response(
        200, {}, '<p class="title">正在进行安全检测...</p>') is True
    assert looks_like_waf_response(
        403, {}, "<html><body>正在进行安全检测...</body></html>") is True
    # 强组合第二条件：长正文但挑战标记位于 title/meta/script
    long_body = "<html><head><title>滑动验证</title></head><body><p>" + "正常文章内容" * 60 + "</p></body></html>"
    assert looks_like_waf_response(200, {}, long_body) is True
    # 非 2xx + acw_sc__v2 强 cookie
    assert looks_like_waf_response(
        403, {"Set-Cookie": "acw_sc__v2=abc; Path=/"}, "<html></html>") is True
    # status=None / 3xx / 空 body / 缺 headers 兜底
    assert looks_like_waf_response(None, {}, "<html><body>ok</body></html>") is False
    assert looks_like_waf_response(302, {}, "") is False
    assert looks_like_waf_response(302, {}, "<html><head><title>滑动验证</title></head></html>") is True


def test_waf_response_non_2xx_no_retry_and_image_skips_waf(monkeypatch):
    calls = {"n": 0}

    class Resp:
        status_code = 403
        headers = {"Content-Type": "text/html"}
        text = "<html><body>正在进行安全检测...</body></html>"
        content = b"img"

        def raise_for_status(self):
            pass

    def fake_get(self, url, **kw):
        calls["n"] += 1
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "waf_challenge" and calls["n"] == 1
    finally:
        d.close()
    d2 = Downloader({}, max_workers=1, kind="image")
    try:
        r2 = d2.submit(DownloadRequest(url="https://e.com/a.jpg", kind="image")).result(timeout=2)
        assert r2.ok and r2.content == b"img"  # image 不做 WAF 检查
    finally:
        d2.close()


def test_http_2xx_waf_returns_error_kind_without_retry(monkeypatch):
    calls = {"n": 0}

    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        text = "<html><head><title>滑动验证</title></head><body></body></html>"

        def raise_for_status(self):
            pass

    def fake_get(self, url, **kw):
        calls["n"] += 1
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "waf_challenge"
        assert r.error == "WAF challenge detected"
        assert calls["n"] == 1
    finally:
        d.close()


def test_http_404_classified_http_4xx(monkeypatch):
    calls = {"n": 0}

    class Resp:
        status_code = 404
        headers = {"Content-Type": "text/html"}
        text = "<html>not found</html>"

        def raise_for_status(self):
            raise requests.exceptions.HTTPError("404 Client Error: Not Found")

    def fake_get(self, url, **kw):
        calls["n"] += 1
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "http_4xx" and calls["n"] == 3
    finally:
        d.close()


def test_http_response_missing_headers_ok(monkeypatch):
    class Resp:
        status_code = 200
        text = "<html><body>ok</body></html>"

        def raise_for_status(self):
            pass

    monkeypatch.setattr("news.downloader.requests.Session.get", lambda self, url, **kw: Resp())
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert r.ok and "ok" in r.html
    finally:
        d.close()
