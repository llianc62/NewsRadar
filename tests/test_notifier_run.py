# coding=utf-8
"""Tests for run_notifier time-range filtering and ISO 8601 conversion."""

import shutil
from unittest.mock import MagicMock, patch

import pytest

from news.models import NewsData, NewsItem
from news.notifier import _iso_to_db_format, _merge_s3_shards, run_notifier
from storage.sqlite import Sqlite


class TestIsoToDbFormat:
    def test_converts_utc_z_suffix(self):
        assert _iso_to_db_format("2026-06-27T08:00:00Z") == "2026-06-27 16:00:00"

    def test_converts_with_offset(self):
        assert _iso_to_db_format("2026-06-27T08:00:00+00:00") == "2026-06-27 16:00:00"

    def test_converts_microseconds(self):
        assert _iso_to_db_format("2026-06-27T08:00:00.123456Z") == "2026-06-27 16:00:00"

    def test_empty_string_returns_none(self):
        assert _iso_to_db_format("") is None

    def test_none_returns_none(self):
        assert _iso_to_db_format(None) is None

    def test_invalid_returns_none(self):
        assert _iso_to_db_format("not-a-date") is None

    def test_unparseable_garbage_returns_none(self):
        assert _iso_to_db_format("abc123") is None


class TestRunNotifierTimeFiltering:
    """Integration-level: run_notifier passes start_time/end_time to db.get_all."""

    def _run_with(self, config, **run_kwargs):
        """Run notifier with mocked dependencies."""
        mock_db = MagicMock()
        mock_db.get_all.return_value = []

        patchers = {
            "storage.sqlite.Sqlite": patch("storage.sqlite.Sqlite", return_value=mock_db),
            "news.notifier.S3Client": patch("news.notifier.S3Client"),
            "news.keywords.load_frequency_words": patch("news.keywords.load_frequency_words", return_value=([], [], [])),
            "news.keywords.match_and_group": patch("news.keywords.match_and_group", return_value={}),
            "news.notifier.build_html_report": patch("news.notifier.build_html_report", return_value="<html></html>"),
            "news.notifier.save_html_report": patch("news.notifier.save_html_report"),
            "news.notifier.send_email": patch("news.notifier.send_email"),
            "utils.format_date_today": patch("utils.format_date_today", return_value="2026-06-27"),
            "utils.format_time_now": patch("utils.format_time_now", return_value="08:30"),
        }

        with patchers["storage.sqlite.Sqlite"] as mock_db_patched, \
             patchers["news.notifier.S3Client"] as mock_s3_cls, \
             patchers["news.keywords.load_frequency_words"], \
             patchers["news.keywords.match_and_group"], \
             patchers["news.notifier.build_html_report"], \
             patchers["news.notifier.save_html_report"], \
             patchers["news.notifier.send_email"], \
             patchers["utils.format_date_today"], \
             patchers["utils.format_time_now"], \
             patch("os.path.exists", return_value=False):

            mock_s3 = mock_s3_cls.init_by_config.return_value
            mock_s3.object_exists.return_value = False
            mock_s3.list_objects.return_value = []

            run_notifier(config, **run_kwargs)

        return mock_db

    def test_passes_start_time_to_db(self):
        """start_time is converted and passed to db.get_all."""
        config = {
            "app": {"timezone": "Asia/Shanghai"},
            "storage": {"local": {"data_path": "/tmp"}, "cloud": {}},
            "notification": {"email": {}},
        }
        mock_db = self._run_with(config, start_time="2026-06-27T07:00:00Z")
        mock_db.get_all.assert_called_once_with(
            "2026-06-27", start_time="2026-06-27 15:00:00", end_time=None
        )

    def test_passes_end_time_to_db(self):
        config = {
            "app": {"timezone": "Asia/Shanghai"},
            "storage": {"local": {"data_path": "/tmp"}, "cloud": {}},
            "notification": {"email": {}},
        }
        mock_db = self._run_with(config, end_time="2026-06-27T18:00:00Z")
        mock_db.get_all.assert_called_once_with(
            "2026-06-27", start_time=None, end_time="2026-06-28 02:00:00"
        )

    def test_no_time_params_calls_get_all_without_filters(self):
        """Backward-compatible: no start_time/end_time → get_all(date) with no filters."""
        config = {
            "app": {"timezone": "Asia/Shanghai"},
            "storage": {"local": {"data_path": "/tmp"}, "cloud": {}},
            "notification": {"email": {}},
        }
        mock_db = self._run_with(config)
        mock_db.get_all.assert_called_once_with("2026-06-27", start_time=None, end_time=None)

    def test_invalid_start_time_falls_back_to_none(self):
        """Invalid ISO 8601 → log warning, pass None as start_time."""
        config = {
            "app": {"timezone": "Asia/Shanghai"},
            "storage": {"local": {"data_path": "/tmp"}, "cloud": {}},
            "notification": {"email": {}},
        }
        mock_db = self._run_with(config, start_time="garbage")
        mock_db.get_all.assert_called_once_with("2026-06-27", start_time=None, end_time=None)

    def test_dry_run_skips_send_email(self):
        """dry_run=True should skip send_email even when email config is present."""
        mock_db = MagicMock()
        mock_db.get_all.return_value = []

        with patch("storage.sqlite.Sqlite", return_value=mock_db), \
             patch("news.notifier.S3Client") as mock_s3_cls, \
             patch("news.keywords.load_frequency_words", return_value=([], [], [])), \
             patch("news.keywords.match_and_group", return_value={}), \
             patch("news.notifier.build_html_report", return_value="<html></html>"), \
             patch("news.notifier.save_html_report"), \
             patch("news.notifier.send_email") as mock_send, \
             patch("utils.format_date_today", return_value="2026-06-27"), \
             patch("utils.format_time_now", return_value="08:30"), \
             patch("os.path.exists", return_value=False):

            mock_s3 = mock_s3_cls.init_by_config.return_value
            mock_s3.object_exists.return_value = False
            mock_s3.list_objects.return_value = []

            config = {
                "app": {"timezone": "Asia/Shanghai"},
                "storage": {"local": {"data_path": "/tmp"}, "cloud": {}},
                "notification": {"email": {}},
            }

            run_notifier(config, dry_run=True)
            mock_send.assert_not_called()


class TestMergeS3Shards:
    """Cloud CI now uploads append-only shards — notifier must merge them."""

    DATE = "2026-06-27"

    def _write_shard(self, tmp_path, name, items):
        """Create a shard DB shaped like cli/crawl.py's upload."""
        shard_dir = tmp_path / name
        db = Sqlite(data_dir=str(shard_dir))
        news_data = NewsData(date=self.DATE)
        news_data.items["weibo"] = items
        db.save_news_data(news_data)
        db.cleanup()
        return shard_dir / "db" / f"{self.DATE}.db"

    def _fake_s3(self, tmp_path, shards):
        """Mock S3 with download_to_temp copying from *shards*."""
        s3 = MagicMock()

        def download_to_temp(key):
            dst = tmp_path / "downloads" / f"{key.replace('/', '_')}"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(shards[key], dst)
            return dst

        s3.download_to_temp.side_effect = download_to_temp
        return s3

    def test_merges_two_shards_and_dedups(self, tmp_path):
        a = self._write_shard(tmp_path, "shard_a", [
            NewsItem(title="A", source_id="weibo", source_type="hotlist", url="https://x/a"),
            NewsItem(title="B", source_id="weibo", source_type="hotlist", url="https://x/b"),
        ])
        b = self._write_shard(tmp_path, "shard_b", [
            # same URL as shard A → must not be counted twice
            NewsItem(title="A again", source_id="weibo", source_type="hotlist", url="https://x/a"),
            NewsItem(title="C", source_id="weibo", source_type="hotlist", url="https://x/c"),
        ])
        keys = ["db/2026-06-27/100000.db", "db/2026-06-27/110000.db"]
        s3 = self._fake_s3(tmp_path, dict(zip(keys, (a, b))))

        db_path = tmp_path / "output" / "db" / f"{self.DATE}.db"
        _merge_s3_shards(s3, keys, db_path)

        db = Sqlite(data_dir=str(tmp_path / "output"))
        rows = db.get_all(self.DATE)
        db.cleanup()
        urls = [row["url"] for row in rows]
        assert len(rows) == 3
        assert urls.count("https://x/a") == 1
        assert set(urls) == {"https://x/a", "https://x/b", "https://x/c"}
        # temp downloads were cleaned up
        assert list((tmp_path / "downloads").iterdir()) == []

    def test_failed_shard_download_is_skipped(self, tmp_path):
        s3 = MagicMock()
        s3.download_to_temp.return_value = None
        db_path = tmp_path / "output" / "db" / f"{self.DATE}.db"

        _merge_s3_shards(s3, ["db/2026-06-27/100000.db"], db_path)

        db = Sqlite(data_dir=str(tmp_path / "output"))
        assert db.get_all(self.DATE) == []
        db.cleanup()


class TestSpecialGroupsPinning:
    """run_notifier 按 special 组把 grouped 重排（特别关注置顶邮件）。"""

    def test_run_notifier_orders_special_first(self):
        mock_db = MagicMock()
        mock_db.get_all.return_value = [{"title": "茅台涨", "source_id": "x"}]

        word_groups = [
            {"name": "科技", "display_name": "科技", "words": ["芯片"],
             "regexes": [], "filter_words": [], "required_words": [],
             "max_count": 0, "special": False},
            {"name": "持仓", "display_name": "持仓", "words": ["茅台"],
             "regexes": [], "filter_words": [], "required_words": [],
             "max_count": 0, "special": True},
        ]
        grouped_in = {"科技": [{"title": "芯片涨"}],
                      "__unmatched__": [{"title": "其他"}],
                      "持仓": [{"title": "茅台涨"}]}

        with patch("storage.sqlite.Sqlite", return_value=mock_db), \
             patch("news.notifier.S3Client") as mock_s3_cls, \
             patch("news.keywords.load_frequency_words",
                   return_value=(word_groups, [], [])), \
             patch("news.keywords.match_and_group", return_value=grouped_in), \
             patch("news.notifier.build_html_report",
                   return_value="<html></html>") as mock_build, \
             patch("news.notifier.save_html_report"), \
             patch("news.notifier.send_email"), \
             patch("utils.format_date_today", return_value="2026-06-27"), \
             patch("utils.format_time_now", return_value="08:30"), \
             patch("os.path.exists", return_value=True):

            mock_s3 = mock_s3_cls.init_by_config.return_value
            mock_s3.object_exists.return_value = False
            mock_s3.list_objects.return_value = []

            run_notifier({"app": {"timezone": "Asia/Shanghai"},
                          "storage": {"local": {"data_path": "/tmp"},
                                      "cloud": {}},
                          "notification": {"email": {}}})

        grouped_arg = mock_build.call_args[0][0]
        names = list(grouped_arg.keys())
        assert names[0] == "持仓", f"特别关注应置顶, got {names}"
        assert "科技" in names and "__unmatched__" in names
        # 条目不丢
        assert grouped_arg["持仓"] == [{"title": "茅台涨"}]

    def test_no_special_zone_email_unchanged(self):
        """无 special 组时不重排——grouped 原序传给模板（现状行为）。"""
        mock_db = MagicMock()
        mock_db.get_all.return_value = [{"title": "x"}]
        grouped_in = {"甲": [1], "__unmatched__": [2], "乙": [3]}
        word_groups = [{"name": "甲", "display_name": "甲", "words": ["a"],
                        "regexes": [], "filter_words": [],
                        "required_words": [], "max_count": 0,
                        "special": False}]

        with patch("storage.sqlite.Sqlite", return_value=mock_db), \
             patch("news.notifier.S3Client") as mock_s3_cls, \
             patch("news.keywords.load_frequency_words",
                   return_value=(word_groups, [], [])), \
             patch("news.keywords.match_and_group", return_value=grouped_in), \
             patch("news.notifier.build_html_report",
                   return_value="<html></html>") as mock_build, \
             patch("news.notifier.save_html_report"), \
             patch("news.notifier.send_email"), \
             patch("utils.format_date_today", return_value="2026-06-27"), \
             patch("utils.format_time_now", return_value="08:30"), \
             patch("os.path.exists", return_value=True):

            mock_s3 = mock_s3_cls.init_by_config.return_value
            mock_s3.object_exists.return_value = False
            mock_s3.list_objects.return_value = []

            run_notifier({"app": {"timezone": "Asia/Shanghai"},
                          "storage": {"local": {"data_path": "/tmp"},
                                      "cloud": {}},
                          "notification": {"email": {}}})

        assert list(mock_build.call_args[0][0].keys()) == list(grouped_in.keys())
