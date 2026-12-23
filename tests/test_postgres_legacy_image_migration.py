from datetime import datetime


def test_get_legacy_image_articles_pages_by_id(db, mock_cursor):
    c_at = datetime(2026, 12, 10, 8, 0)
    u_at = datetime(2026, 12, 15, 8, 0)
    mock_cursor.fetchall.return_value = [
        (7, "https://e/1", c_at, u_at, "![x](images/a.jpg)")
    ]
    rows = db.get_legacy_image_articles(6, 500)
    assert rows == [
        (7, "https://e/1", c_at, u_at, "![x](images/a.jpg)")
    ]
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "SELECT a.id, a.url, a.created_at, a.updated_at, a.content" in sql
    assert "LEFT JOIN news_distilled" not in sql
    assert "a.id > %s" in sql and "a.content LIKE %s" in sql
    assert "ORDER BY a.id" in sql and "LIMIT %s" in sql
    assert params == (6, "%images/%", 500)


def test_apply_legacy_image_updates_optimistic_and_hash_guard(
    db, mock_pool, mock_conn, mock_cursor
):
    counts = iter([1, 1, 1, 0])  # art1 ok, hash1 ok, art2 ok, art3 conflict
    mock_cursor.execute.side_effect = lambda *a, **k: setattr(
        mock_cursor, "rowcount", next(counts)
    )
    ret = db.apply_legacy_image_updates([
        (1, "old1", "new1", "https://e/1", "old_h", "new_h"),
        (2, "old2", "new2", None, None, None),
        (3, "old3", "new3", "https://e/3", "old_h3", "new_h3"),
    ])
    assert ret == (2, 1, [3])
    calls = mock_cursor.execute.call_args_list
    assert calls[0].args == (
        "UPDATE news_articles SET content = %s WHERE id = %s AND content = %s",
        ("new1", 1, "old1"),
    )
    assert calls[1].args == (
        "UPDATE news_distilled SET content_hash = %s WHERE url = %s AND content_hash = %s",
        ("new_h", "https://e/1", "old_h"),
    )
    assert calls[2].args == (
        "UPDATE news_articles SET content = %s WHERE id = %s AND content = %s",
        ("new2", 2, "old2"),
    )
    assert calls[3].args == (
        "UPDATE news_articles SET content = %s WHERE id = %s AND content = %s",
        ("new3", 3, "old3"),
    )
    assert len(calls) == 4
    assert all("updated_at" not in c.args[0] for c in calls)
    assert mock_pool.getconn.call_count == 1
    assert mock_conn.commit.call_count == 1


def test_apply_legacy_image_updates_stale_hash_rowcount_zero(db, mock_cursor):
    counts = iter([1, 0])  # article updated, distilled hash row already stale
    mock_cursor.execute.side_effect = lambda *a, **k: setattr(
        mock_cursor, "rowcount", next(counts)
    )
    ret = db.apply_legacy_image_updates([
        (1, "old1", "new1", "https://e/1", "old_h", "new_h"),
    ])
    assert ret == (1, 0, [])
    sqls = [c.args[0] for c in mock_cursor.execute.call_args_list]
    assert sqls[1] == (
        "UPDATE news_distilled SET content_hash = %s WHERE url = %s AND content_hash = %s"
    )


def test_apply_legacy_image_updates_empty_is_noop(db, mock_cursor):
    assert db.apply_legacy_image_updates([]) == (0, 0, [])
    mock_cursor.execute.assert_not_called()
