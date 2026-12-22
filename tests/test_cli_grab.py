"""cli grab-one：postgresql 图片走 resource S3 分流与前置校验测试。"""

from __future__ import annotations

from unittest.mock import MagicMock

from typer.testing import CliRunner

from cli import app
import cli.grab as grab_mod
from storage.files import LocalStorage
from utils import clean_url

URL = "https://example.com/a"
S3_CFG = {
    "storage": {
        "local": {"data_path": "output"},
        "resource": {
            "endpoint_url": "http://localhost:9000",
            "bucket_name": "newsradar",
            "access_key_id": "ak",
            "secret_access_key": "sk",
        },
    }
}


def _patch(monkeypatch, cfg):
    monkeypatch.setattr(grab_mod, "load_config", lambda path: cfg)
    crawler_cls = MagicMock(name="Crawler")
    crawler = crawler_cls.return_value
    monkeypatch.setattr(grab_mod, "Crawler", crawler_cls)
    return crawler_cls, crawler


def test_postgres_with_images_uses_resource_storage(monkeypatch):
    crawler_cls, crawler = _patch(monkeypatch, S3_CFG)
    result = CliRunner().invoke(
        app, ["grab-one", URL, "-o", "postgresql", "--images"])
    assert result.exit_code == 0, result.output
    crawler.fetch.assert_called_once_with(
        URL, grab_mod.OutputStyle.POSTGRESQL, with_content=True)
    crawler.update_images.assert_called_once_with(
        article_urls=[clean_url(URL)], force=True)
    assert "image_storage" not in crawler.update_images.call_args.kwargs
    crawler.close.assert_called_once()


def test_postgres_with_images_without_s3_fails_fast(monkeypatch):
    cfg = {"storage": {"local": {"data_path": "output"}, "resource": {}}}
    crawler_cls, _ = _patch(monkeypatch, cfg)
    result = CliRunner().invoke(
        app, ["grab-one", URL, "-o", "postgresql", "--images"])
    assert result.exit_code == 1
    assert "storage.resource" in result.output
    crawler_cls.assert_not_called()


def test_postgres_with_images_partial_s3_config_fails(monkeypatch):
    cfg = {"storage": {
        "local": {"data_path": "output"},
        "resource": {
            "endpoint_url": "http://localhost:9000",
            "bucket_name": "newsradar",
            "access_key_id": "ak",
        },
    }}
    crawler_cls, _ = _patch(monkeypatch, cfg)
    result = CliRunner().invoke(
        app, ["grab-one", URL, "-o", "postgresql", "--images"])
    assert result.exit_code == 1
    assert "storage.resource" in result.output
    crawler_cls.assert_not_called()


def test_postgres_without_images_skips_image_download(monkeypatch):
    crawler_cls, crawler = _patch(monkeypatch, {})
    result = CliRunner().invoke(app, ["grab-one", URL, "-o", "postgresql"])
    assert result.exit_code == 0, result.output
    crawler.fetch.assert_called_once_with(
        URL, grab_mod.OutputStyle.POSTGRESQL, with_content=True)
    crawler.update_images.assert_not_called()


def test_markdown_with_images_keeps_local_storage(monkeypatch):
    crawler_cls, crawler = _patch(monkeypatch, S3_CFG)
    result = CliRunner().invoke(
        app, ["grab-one", URL, "-o", "markdown", "--images"])
    assert result.exit_code == 0, result.output
    crawler.fetch_with_local_images.assert_called_once()
    args, kwargs = crawler.fetch_with_local_images.call_args
    assert args[0] == URL
    assert args[1] == grab_mod.OutputStyle.MARKDOWN
    assert kwargs["with_content"] is True
    assert isinstance(kwargs["image_storage"], LocalStorage)
    crawler.fetch.assert_not_called()
