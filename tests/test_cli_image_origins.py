# coding=utf-8
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from cli import app
from cli.image_origins import run_backfill_image_origins


class FakeSeedPg:
    def __init__(self):
        self.recorded = None
    def get_article_contents_for_image_seed(self, days):
        assert days == 7
        return [("https://e/1", "![x](https://cdn/a.jpg?w=1) ![y](images/local.jpg)"),
                ("https://e/2", '<img src="//cdn/b.png">')]
    def record_image_urls(self, items):
        self.recorded = list(items)
        return 2


def test_run_backfill_extracts_remote_urls_and_idempotent_payload():
    pg = FakeSeedPg()
    out = run_backfill_image_origins(pg, 7)
    assert out == {"articles": 2, "urls": 2, "inserted": 2}
    assert pg.recorded == [
        ("https://cdn/a.jpg?w=1", "https://e/1"),
        ("//cdn/b.png", "https://e/2"),
    ]


def test_run_backfill_no_urls_skips_record():
    class EmptyPg:
        def get_article_contents_for_image_seed(self, days):
            return [("https://e/1", "plain")]
        def record_image_urls(self, items):
            raise AssertionError("should not record")
    assert run_backfill_image_origins(EmptyPg(), 7) == {
        "articles": 1, "urls": 0, "inserted": 0}


def test_backfill_command_wiring_and_days():
    order = []
    pg = MagicMock()
    pg.connect.side_effect = lambda: order.append("connect")
    pg.init_schema.side_effect = lambda: order.append("init_schema")
    pg.close.side_effect = lambda: order.append("close")
    pg.get_article_contents_for_image_seed.return_value = [
        ("https://e/1", "![x](https://cdn/a.jpg)")]
    pg.record_image_urls.return_value = 1

    with patch("storage.postgres.PostgreSQL", return_value=pg) as pg_cls, \
         patch("cli.image_origins.load_config",
               return_value={"postgresql": {"host": "h"}}):
        result = CliRunner().invoke(
            app, ["backfill-image-origins", "--days", "3"])

    assert result.exit_code == 0, result.output
    pg_cls.assert_called_once_with({"host": "h"})
    pg.get_article_contents_for_image_seed.assert_called_once_with(3)
    pg.record_image_urls.assert_called_once_with(
        [("https://cdn/a.jpg", "https://e/1")])
    assert order == ["connect", "init_schema", "close"]
    assert "新登记 1 行" in result.output
