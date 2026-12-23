# coding=utf-8
import hashlib
from datetime import datetime
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from cli import app
from cli.image_origins import (
    run_backfill_image_origins,
    run_migrate_legacy_image_paths,
    run_reconcile_image_origins,
)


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


def _h(s):
    return hashlib.sha256(s[:4000].encode("utf-8")).hexdigest()

C1 = "![a](images/a.jpg)"
C1N = "![a](news/2026-12-10/images/a.jpg)"
C2 = "![b](images/b.png)"
C2N = "![b](news/2026-12-12/images/b.png)"
C3 = "![r](https://cdn/x/images/q.jpg)"
C4 = "![m](images/missing.jpg)"
D10 = datetime(2026, 12, 10, 8, 0)
D12 = datetime(2026, 12, 12, 8, 0)
D15 = datetime(2026, 12, 15, 8, 0)
KEYS = ["news/2026-12-10/images/a.jpg", "news/2026-12-12/images/b.png"]
ROWS = [
    (1, "https://e/1", D10, D10, C1),
    (2, "https://e/2", D12, D15, C2),
    (3, "https://e/3", D10, D10, C3),
    (4, "https://e/4", D10, D10, C4),
]

class FakeMigratePg:
    def __init__(self, rows, conflict_ids=(), stale_urls=()):
        self.rows = list(rows)
        self.conflict_ids = set(conflict_ids)
        self.stale_urls = set(stale_urls)
        self.applied = []
        self.get_calls = []

    def get_legacy_image_articles(self, after_id, limit):
        self.get_calls.append((after_id, limit))
        return [r for r in self.rows if r[0] > after_id][:limit]

    def apply_legacy_image_updates(self, updates):
        self.applied.append(list(updates))
        conflicts = [u[0] for u in updates if u[0] in self.conflict_ids]
        ok = [u for u in updates if u[0] not in self.conflict_ids]
        hashes = sum(
            1 for u in ok
            if u[4] is not None and u[3] not in self.stale_urls
        )
        return len(ok), hashes, conflicts

def test_run_migrate_dry_run_counts_and_no_writes():
    pg = FakeMigratePg(ROWS)
    storage = FakeReconcileStorage(keys=KEYS)
    out = run_migrate_legacy_image_paths(pg, storage, apply=False, batch_size=2)
    assert out == {"scanned": 4, "changed_articles": 2, "rewritten_refs": 2,
                   "unresolved_refs": 1, "hash_updates": 2, "conflicts": 0,
                   "applied": False}
    assert pg.applied == []
    assert pg.get_calls == [(0, 2), (2, 2), (4, 2)]
    assert storage.calls == ["news/"]

def test_run_migrate_apply_payload_and_stale_hash_guard():
    pg = FakeMigratePg(ROWS, stale_urls={"https://e/2"})
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=True, batch_size=2
    )
    assert out == {"scanned": 4, "changed_articles": 2, "rewritten_refs": 2,
                   "unresolved_refs": 1, "hash_updates": 1, "conflicts": 0,
                   "applied": True}
    assert len(pg.applied) == 1
    assert pg.applied[0] == [
        (1, C1, C1N, "https://e/1", _h(C1), _h(C1N)),
        (2, C2, C2N, "https://e/2", _h(C2), _h(C2N)),
    ]

def test_run_migrate_hash_boundary_after_4000_chars():
    content = "x" * 4000 + " ![a](images/a.jpg)"
    row = (1, "https://e/1", D10, D10, content)
    pg = FakeMigratePg([row])
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=True
    )
    assert out["changed_articles"] == 1 and out["rewritten_refs"] == 1
    assert out["hash_updates"] == 0
    new_content = "x" * 4000 + " ![a](news/2026-12-10/images/a.jpg)"
    assert pg.applied == [[(1, content, new_content, "https://e/1", None, None)]]

def test_run_migrate_conflict_counts_skip_refs_and_conflicts():
    pg = FakeMigratePg(ROWS[:2], conflict_ids={2})
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=True, batch_size=2
    )
    assert out == {"scanned": 2, "changed_articles": 1, "rewritten_refs": 1,
                   "unresolved_refs": 0, "hash_updates": 1, "conflicts": 1,
                   "applied": True}

def test_run_migrate_conflict_article_keeps_unresolved_count():
    content = C1 + " ![m](images/missing.jpg)"
    pg = FakeMigratePg(
        [(1, "https://e/1", D10, D10, content)], conflict_ids={1}
    )
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=True
    )
    assert out == {"scanned": 1, "changed_articles": 0, "rewritten_refs": 0,
                   "unresolved_refs": 1, "hash_updates": 0, "conflicts": 1,
                   "applied": True}

def test_run_migrate_second_run_is_idempotent():
    rows2 = [
        (1, "https://e/1", D10, D10, C1N),
        (2, "https://e/2", D12, D15, C2N),
        (3, "https://e/3", D10, D10, C3),
        (4, "https://e/4", D10, D10, C4),
    ]
    pg = FakeMigratePg(rows2)
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=True
    )
    assert out == {"scanned": 4, "changed_articles": 0, "rewritten_refs": 0,
                   "unresolved_refs": 1, "hash_updates": 0, "conflicts": 0,
                   "applied": True}
    assert pg.applied == []

def test_run_migrate_limit_stops_pagination():
    pg = FakeMigratePg(ROWS)
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=False,
        batch_size=2, limit=3,
    )
    assert pg.get_calls == [(0, 2), (2, 1)]
    assert out == {"scanned": 3, "changed_articles": 2, "rewritten_refs": 2,
                   "unresolved_refs": 0, "hash_updates": 2, "conflicts": 0,
                   "applied": False}

def test_run_migrate_storage_failures_raise_without_pg_calls():
    class NoList:
        pass
    cases = [
        (NoList(), "storage 不支持列举对象: NoList"),
        (FakeReconcileStorage(fail=True), "S3 对象列举失败"),
        (FakeReconcileStorage(raise_exc=True), "S3 对象列举失败"),
        (FakeReconcileStorage(keys=["news/notes.txt"]), "S3 未发现图片对象"),
    ]
    for storage, msg in cases:
        pg = FakeMigratePg(ROWS)
        try:
            run_migrate_legacy_image_paths(pg, storage, apply=True)
            raise AssertionError("should raise")
        except RuntimeError as e:
            assert str(e) == msg
        assert pg.get_calls == [] and pg.applied == []


def test_migrate_command_default_dry_run_wiring():
    order = []
    pg = MagicMock()
    pg.connect.side_effect = lambda: order.append("connect")
    pg.init_schema.side_effect = lambda: order.append("init_schema")
    pg.close.side_effect = lambda: order.append("close")
    pg.get_legacy_image_articles.return_value = []
    storage = MagicMock()
    storage.list_all_keys.return_value = ["news/2026-12-10/images/a.jpg"]
    cfg = {"postgresql": {"host": "h"}, "storage": {"resource": {"endpoint_url": "e"}}}
    with patch("storage.postgres.PostgreSQL", return_value=pg) as pg_cls, \
         patch("storage.files.S3Storage", return_value=storage) as s_cls, \
         patch("cli.image_origins.load_config", return_value=cfg):
        result = CliRunner().invoke(app, ["migrate-legacy-image-paths"])
    assert result.exit_code == 0, result.output
    pg_cls.assert_called_once_with({"host": "h"})
    s_cls.assert_called_once_with({"endpoint_url": "e"})
    storage.list_all_keys.assert_called_once_with("news/")
    pg.get_legacy_image_articles.assert_called_once_with(0, 500)
    pg.apply_legacy_image_updates.assert_not_called()
    assert order == ["connect", "init_schema", "close"]
    assert "[LegacyImagePaths] 演练：扫描 0 篇（LIKE 超集）" in result.output
    assert "将尝试更新提炼 hash 0 条" in result.output

def test_migrate_command_apply_wiring_and_output():
    pg = MagicMock()
    row = (1, "https://e/1", D10, D10, C1)
    pg.get_legacy_image_articles.side_effect = [[row], []]
    pg.apply_legacy_image_updates.return_value = (1, 1, [])
    storage = MagicMock()
    storage.list_all_keys.return_value = KEYS
    cfg = {"postgresql": {"host": "h"}, "storage": {"resource": {"endpoint_url": "e"}}}
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config", return_value=cfg):
        result = CliRunner().invoke(app, ["migrate-legacy-image-paths", "--apply"])
    assert result.exit_code == 0, result.output
    pg.apply_legacy_image_updates.assert_called_once_with(
        [(1, C1, C1N, "https://e/1", _h(C1), _h(C1N))]
    )
    assert "[LegacyImagePaths] 已迁移：扫描 1 篇（LIKE 超集），改写 1 篇" in result.output
    assert "实际更新提炼 hash 1 行" in result.output

def test_migrate_command_passes_batch_size_and_limit():
    pg = MagicMock()
    pg.get_legacy_image_articles.return_value = []
    storage = MagicMock()
    storage.list_all_keys.return_value = KEYS
    cfg = {"postgresql": {"host": "h"}, "storage": {"resource": {"endpoint_url": "e"}}}
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config", return_value=cfg):
        result = CliRunner().invoke(
            app, ["migrate-legacy-image-paths", "--batch-size", "100", "--limit", "10"])
    assert result.exit_code == 0, result.output
    pg.get_legacy_image_articles.assert_called_once_with(0, 10)

def test_migrate_command_conflict_line():
    pg = MagicMock()
    pg.get_legacy_image_articles.side_effect = [
        [(1, "https://e/1", D10, D10, C1)], []]
    pg.apply_legacy_image_updates.return_value = (0, 0, [1])
    storage = MagicMock()
    storage.list_all_keys.return_value = KEYS
    cfg = {"postgresql": {}, "storage": {"resource": {}}}
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config", return_value=cfg):
        result = CliRunner().invoke(app, ["migrate-legacy-image-paths", "--apply"])
    assert result.exit_code == 0, result.output
    assert "[LegacyImagePaths] 并发冲突 1 篇" in result.output

def test_migrate_command_s3_config_error_and_list_failure():
    with patch("storage.files.S3Storage", side_effect=ValueError("missing")), \
         patch("storage.postgres.PostgreSQL") as pg_cls, \
         patch("cli.image_origins.load_config",
               return_value={"postgresql": {}, "storage": {}}):
        r = CliRunner().invoke(app, ["migrate-legacy-image-paths"])
    assert r.exit_code == 1 and "S3 配置不可用" in r.output
    pg_cls.assert_not_called()

    pg = MagicMock()
    storage = FakeReconcileStorage(raise_exc=True)
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config",
               return_value={"postgresql": {}, "storage": {"resource": {}}}):
        r = CliRunner().invoke(app, ["migrate-legacy-image-paths"])
    assert r.exit_code == 1 and "迁移失败" in r.output
    pg.close.assert_called_once()

def test_migrate_command_help():
    result = CliRunner().invoke(app, ["migrate-legacy-image-paths", "--help"])
    assert result.exit_code == 0
    assert "--apply" in result.output and "演练" in result.output
    assert "--limit" in result.output and "--batch-size" in result.output

def test_migrate_command_connect_failure_closes():
    pg = MagicMock()
    pg.connect.side_effect = RuntimeError("db down")
    storage = MagicMock()
    storage.list_all_keys.return_value = KEYS
    cfg = {"postgresql": {}, "storage": {"resource": {}}}
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config", return_value=cfg):
        result = CliRunner().invoke(app, ["migrate-legacy-image-paths"])
    assert result.exit_code == 1 and "迁移失败" in result.output
    pg.init_schema.assert_not_called()
    pg.close.assert_called_once()

def test_migrate_command_rejects_nonpositive_limits():
    for args in (["--limit", "0"], ["--batch-size", "0"]):
        result = CliRunner().invoke(app, ["migrate-legacy-image-paths", *args])
        assert result.exit_code != 0
