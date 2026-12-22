# coding=utf-8
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from cli import app
from cli.image_origins import run_backfill_image_origins, run_reconcile_image_origins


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


class FakeReconcilePg:
    def __init__(self): self.cleared = []
    def list_mapped_image_origins(self, days):
        assert days == 7
        return [("h1", "news/2026-12-22/images/a.jpg"),
                ("h2", "news/2026-12-22/images/b.jpg")]
    def clear_missing_image_origins(self, hashes):
        self.cleared.append(list(hashes)); return len(hashes)


class FakeReconcileStorage:
    def __init__(self, keys=None, fail=False, raise_exc=False):
        self.keys = keys; self.fail = fail; self.raise_exc = raise_exc; self.calls = []
    def list_all_keys(self, prefix=""):
        self.calls.append(prefix)
        if self.raise_exc: raise RuntimeError("boom")
        if self.fail: return None
        return self.keys


def test_run_reconcile_resets_only_missing_rows():
    pg = FakeReconcilePg()
    storage = FakeReconcileStorage(keys=["news/2026-12-22/images/a.jpg"])
    out = run_reconcile_image_origins(pg, storage, 7)
    assert out == {"checked": 2, "missing": 1, "cleared": 1}
    assert pg.cleared == [["h2"]]
    assert storage.calls == ["news/"]


def test_run_reconcile_list_none_or_error_does_not_clear(monkeypatch):
    pg = FakeReconcilePg()
    for storage in (FakeReconcileStorage(fail=True), FakeReconcileStorage(raise_exc=True)):
        try:
            run_reconcile_image_origins(pg, storage, 7)
            raise AssertionError("should raise")
        except RuntimeError:
            pass
    assert pg.cleared == []
    class NoList: pass
    try:
        run_reconcile_image_origins(pg, NoList(), 7); raise AssertionError("should raise")
    except RuntimeError:
        pass
    assert pg.cleared == []


CFG_RECONCILE = {"postgresql": {"host": "h"},
                 "storage": {"resource": {"endpoint_url": "e"}}}


def _reconcile_mocks():
    order = []
    pg = MagicMock()
    pg.connect.side_effect = lambda: order.append("connect")
    pg.init_schema.side_effect = lambda: order.append("init_schema")
    pg.close.side_effect = lambda: order.append("close")
    pg.list_mapped_image_origins.return_value = [
        ("h1", "news/2026-12-22/images/a.jpg"),
        ("h2", "news/2026-12-22/images/b.jpg")]
    pg.clear_missing_image_origins.return_value = 1
    storage = MagicMock()
    storage.list_all_keys.return_value = ["news/2026-12-22/images/a.jpg"]
    return pg, storage, order


def test_reconcile_command_wiring_default_days_and_order():
    pg, storage, order = _reconcile_mocks()
    with patch("storage.postgres.PostgreSQL", return_value=pg) as pg_cls, \
         patch("storage.files.S3Storage", return_value=storage) as s3_cls, \
         patch("cli.image_origins.load_config", return_value=CFG_RECONCILE):
        result = CliRunner().invoke(app, ["reconcile-image-origins"])

    assert result.exit_code == 0, result.output
    assert order == ["connect", "init_schema", "close"]
    pg.list_mapped_image_origins.assert_called_once_with(7)
    pg.clear_missing_image_origins.assert_called_once_with(["h2"])
    pg_cls.assert_called_once_with({"host": "h"})
    s3_cls.assert_called_once_with({"endpoint_url": "e"})
    assert "检查 2 行" in result.output
    assert "缺失 1 行" in result.output
    assert "回置待下载 1 行" in result.output


def test_reconcile_command_explicit_days():
    pg, storage, _ = _reconcile_mocks()
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config", return_value=CFG_RECONCILE):
        result = CliRunner().invoke(
            app, ["reconcile-image-origins", "--days", "30"])

    assert result.exit_code == 0, result.output
    pg.list_mapped_image_origins.assert_called_once_with(30)


def test_reconcile_command_bad_days_rejected():
    result = CliRunner().invoke(
        app, ["reconcile-image-origins", "--days", "0"])
    assert result.exit_code != 0


def test_reconcile_command_s3_config_missing_exits_1_without_pg():
    with patch("storage.postgres.PostgreSQL") as pg_cls, \
         patch("storage.files.S3Storage",
               side_effect=ValueError("S3Storage requires valid remote config")), \
         patch("cli.image_origins.load_config", return_value=CFG_RECONCILE):
        result = CliRunner().invoke(app, ["reconcile-image-origins"])

    assert result.exit_code == 1
    pg_cls.assert_not_called()


def test_reconcile_command_list_failure_exits_1_and_closes_pg():
    pg, storage, order = _reconcile_mocks()
    storage.list_all_keys.side_effect = RuntimeError("boom")
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config", return_value=CFG_RECONCILE):
        result = CliRunner().invoke(app, ["reconcile-image-origins"])

    assert result.exit_code == 1
    assert "close" in order
    pg.clear_missing_image_origins.assert_not_called()


def test_reconcile_command_help_mentions_updated_at():
    result = CliRunner().invoke(
        app, ["reconcile-image-origins", "--help"])
    assert result.exit_code == 0, result.output
    assert "updated_at" in result.output
