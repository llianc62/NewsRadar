import pytest

from agent.redaction import Redactor


def test_redacts_phone_id_secret_email_bank():
    r = Redactor()
    text = "联系 13800138000，身份证 110101199003071234，密钥 sk-abc123，邮箱 a@b.com，卡号 6222020202020202"
    out, hits = r.redact(text)
    assert "[REDACTED:PHONE]" in out and "[REDACTED:ID]" in out
    assert "[REDACTED:SECRET]" in out and "[REDACTED:EMAIL]" in out
    assert "[REDACTED:BANK]" in out and hits >= 5


def test_redact_value_recurses_dict_and_list():
    r = Redactor()
    out, hits = r.redact_value({"args": {"token": "sk-abc123"}, "items": ["13800138000"]})
    assert out["args"]["token"] == "[REDACTED:SECRET]"
    assert out["items"] == ["[REDACTED:PHONE]"] and hits == 2


def test_disabled_redactor_is_noop():
    out, hits = Redactor(enabled=False).redact("13800138000")
    assert out == "13800138000" and hits == 0


def test_ordinary_news_numbers_not_over_redacted():
    out, hits = Redactor().redact("2026年12月27日，成交额 12.5 亿元")
    assert out == "2026年12月27日，成交额 12.5 亿元" and hits == 0


def test_16_digit_bank_card_not_eaten_by_id_pattern():
    out, _ = Redactor().redact("卡号 6222020202020202")
    assert out == "卡号 [REDACTED:BANK]" and "[REDACTED:ID]" not in out


def test_redact_none_and_non_string_value():
    r = Redactor()
    assert r.redact(None) == (None, 0)
    value, hits = r.redact_value({"n": 42, "ok": True, "nested": [("a@b.com", 1)]})
    assert value == {"n": 42, "ok": True, "nested": [("[REDACTED:EMAIL]", 1)]}
    assert hits == 1


def test_extra_patterns_and_invalid_regex():
    out, hits = Redactor(extra_patterns=[{"name": "CUSTOM", "regex": r"XYZ-\d+"}]).redact("id XYZ-123")
    assert out == "id [REDACTED:CUSTOM]" and hits == 1
    with pytest.raises(ValueError):
        Redactor(extra_patterns=[{"name": "BAD", "regex": "("}])
