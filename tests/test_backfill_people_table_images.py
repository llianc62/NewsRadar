"""Tests for scripts/backfill_people_table_images.py."""

import importlib.util
import re
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_people_table_images.py"
_spec = importlib.util.spec_from_file_location("backfill_people_table_images", _SCRIPT)
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)

OLD_CONTENT = "|  |\n| --- |\n|  |\n| 图注：科考船采集水样。 |\n"
NEW_CONTENT = (
    "|  |\n| --- |\n"
    "| ![](http://paper.people.com.cn/rmrb/pc/pic/a.jpg) |\n"
    "| 图注：科考船采集水样。 |\n"
)


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows
        self.last_sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.last_sql = sql

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, rows):
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self._rows)


class _FakePg:
    def __init__(self, rows):
        self.rows = rows
        self.updated = []

    def get_conn(self):
        return _FakeConn(self.rows)

    def update_article_content(self, article_id, content):
        self.updated.append((article_id, content))
        return True


class _FakeItem:
    def __init__(self, content):
        self.content = content


class _FakeCrawler:
    def __init__(self, responses):
        self.responses = responses
        self.image_calls = []

    def _fetch_parse_item(self, url):
        resp = self.responses[url]
        if isinstance(resp, Exception):
            raise resp
        return _FakeItem(resp)

    def update_images(self, article_urls):
        self.image_calls.append(list(article_urls))
        return {"scanned": 1, "downloaded": 1, "failed": 0, "applied": 1}


def test_empty_image_table_regex_matches_dropped_and_not_backfilled():
    assert re.search(bf.EMPTY_IMAGE_TABLE_RE, OLD_CONTENT)
    assert not re.search(bf.EMPTY_IMAGE_TABLE_RE, NEW_CONTENT)


def test_backfill_dry_run_reports_without_writing():
    rows = [(1, "http://a/1.html", OLD_CONTENT)]
    pg = _FakePg(rows)
    crawler = _FakeCrawler({"http://a/1.html": NEW_CONTENT})
    stats = bf.backfill(crawler, pg, apply=False)
    assert stats["recoverable"] == 1 and stats["updated"] == 0
    assert pg.updated == []
    assert crawler.image_calls == []


def test_backfill_apply_updates_only_when_images_recovered():
    rows = [
        (1, "http://a/1.html", OLD_CONTENT),
        (2, "http://a/2.html", OLD_CONTENT),
        (3, "http://a/3.html", OLD_CONTENT),
    ]
    pg = _FakePg(rows)
    crawler = _FakeCrawler({
        "http://a/1.html": NEW_CONTENT,
        "http://a/2.html": OLD_CONTENT,   # 重抓仍无图：不动
        "http://a/3.html": RuntimeError("download failed"),
    })
    stats = bf.backfill(crawler, pg, apply=True)
    assert stats["recoverable"] == 1 and stats["updated"] == 1
    assert stats["unchanged"] == 1 and stats["failed"] == 1
    assert pg.updated == [(1, NEW_CONTENT)]
    assert crawler.image_calls == [["http://a/1.html"]]
