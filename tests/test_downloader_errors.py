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


def test_ssl_eof_retries_with_fresh_session(monkeypatch):
    calls = []

    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        text = "<html>ok</html>"

        def raise_for_status(self):
            pass

    def fake_get(self, url, **kw):
        calls.append(id(self))
        if len(calls) == 1:
            raise requests.exceptions.SSLError(
                "SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred')")
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({"crawler": {"timeout": 5}}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert r.ok and len(calls) == 2 and calls[0] != calls[1]
    finally:
        d.close()


def test_ssl_cert_error_does_not_rebuild_session(monkeypatch):
    calls = []

    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        text = "<html>ok</html>"

        def raise_for_status(self):
            pass

    def fake_get(self, url, **kw):
        calls.append(id(self))
        if len(calls) == 1:
            raise requests.exceptions.SSLError("certificate verify failed")
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({"crawler": {"timeout": 5}}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert r.ok and calls[0] == calls[1]
    finally:
        d.close()


def test_proxy_bypass_uses_direct_session(monkeypatch):
    seen = []
    closed = []

    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        text = "<html>ok</html>"

        def raise_for_status(self):
            pass

    def fake_get(self, url, **kw):
        seen.append((url, self.trust_env))
        return Resp()

    def fake_close(self):
        closed.append(id(self))

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader.requests.Session.close", fake_close)
    d = Downloader({"crawler": {"proxy_bypass_hosts": ["www.csrc.gov.cn"]}}, max_workers=1)
    try:
        assert d.submit(DownloadRequest(url="http://www.csrc.gov.cn/a", kind="html")).result(timeout=2).ok
        assert d.submit(DownloadRequest(url="https://content.csrc.gov.cn/b", kind="html")).result(timeout=2).ok
        assert d.submit(DownloadRequest(url="https://example.com/a", kind="html")).result(timeout=2).ok
        assert seen[0] == ("http://www.csrc.gov.cn/a", False)
        assert seen[1] == ("https://content.csrc.gov.cn/b", False)
        assert seen[2] == ("https://example.com/a", True)
    finally:
        d.close()
    assert len(set(closed)) >= 2  # 普通与直连 session 都关闭


def test_ssl_eof_twice_uses_fresh_session_each_retry_and_final_kind(monkeypatch):
    calls = []

    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        text = "<html>ok</html>"

        def raise_for_status(self):
            pass

    def fake_get(self, url, **kw):
        calls.append(id(self))
        if len(calls) <= 2:
            raise requests.exceptions.SSLError(
                "SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred')")
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({"crawler": {"timeout": 5}}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert r.ok and len(calls) == 3
        assert calls[1] != calls[0] and calls[2] != calls[1]
    finally:
        d.close()
    calls2 = []

    def fake_fail(self, url, **kw):
        calls2.append(id(self))
        raise requests.exceptions.SSLError(
            "SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred')")

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_fail)
    d2 = Downloader({"crawler": {"timeout": 5}}, max_workers=1)
    try:
        r2 = d2.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert not r2.ok and r2.error_kind == "ssl_eof" and len(calls2) == 3
    finally:
        d2.close()
