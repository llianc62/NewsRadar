# coding=utf-8
import hashlib
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from web.app import create_app
from web.news import _apply_image_origin_map


def _h(u): return hashlib.sha256(u.encode()).hexdigest()


def test_apply_image_origin_map_replaces_matched_remote_only():
    md = '<img src="https://cdn/x.jpg?w=1000#f"> ![a](https://cdn/y.jpg)'
    db = MagicMock()
    db.get_image_local_keys.return_value = {
        _h("https://cdn/x.jpg?w=1000"): "news/2026-12-22/images/x.jpg"}
    out = _apply_image_origin_map(md, db)
    assert '/media/news/2026-12-22/images/x.jpg' in out
    assert 'https://cdn/y.jpg' in out
    db.get_image_local_keys.assert_called_once_with(
        sorted([_h("https://cdn/x.jpg?w=1000"), _h("https://cdn/y.jpg")]))


def test_apply_image_origin_map_no_remote_urls_skips_db():
    db = MagicMock()
    md = "![a](images/old.jpg) 正文"
    assert _apply_image_origin_map(md, db) == md
    db.get_image_local_keys.assert_not_called()


def test_apply_image_origin_map_db_error_degrades():
    db = MagicMock()
    db.get_image_local_keys.side_effect = RuntimeError("db down")
    md = '<img src="https://cdn/x.jpg">'
    assert _apply_image_origin_map(md, db) == md


def test_apply_image_origin_map_skips_fenced_blocks():
    db = MagicMock()
    db.get_image_local_keys.return_value = {
        _h("https://cdn/x.jpg"): "news/2026-12-22/images/x.jpg"}
    md = '<img src="https://cdn/x.jpg">\n```\n![f](https://cdn/x.jpg)\n```'
    out = _apply_image_origin_map(md, db)
    assert '<img src="/media/news/2026-12-22/images/x.jpg">' in out
    assert '```\n![f](https://cdn/x.jpg)\n```' in out


def _make_article(content):
    return {
        "id": 1, "title": "t", "url": "https://e/1", "source_name": "s",
        "content": content, "updated_at": None, "tags": [], "images": [],
    }


def test_news_detail_route_uses_local_media_when_mapped():
    db = MagicMock()
    db.get_news_by_id.return_value = _make_article(
        '<img src="https://cdn/x.jpg">')
    db.get_image_local_keys.return_value = {
        _h("https://cdn/x.jpg"): "news/2026-12-22/images/x.jpg"}
    app = create_app(db, {}, agent_config={})
    client = TestClient(app)
    resp = client.get("/news/1")
    assert resp.status_code == 200
    assert "/media/news/2026-12-22/images/x.jpg" in resp.text
    assert 'src="https://cdn/x.jpg"' not in resp.text


def test_news_detail_route_degrades_when_lookup_fails():
    db = MagicMock()
    db.get_news_by_id.return_value = _make_article(
        '<img src="https://cdn/x.jpg">')
    db.get_image_local_keys.side_effect = RuntimeError("db down")
    app = create_app(db, {}, agent_config={})
    client = TestClient(app)
    resp = client.get("/news/1")
    assert resp.status_code == 200
    assert "https://cdn/x.jpg" in resp.text
