"""
Tests for core/data_masking.py — DataMasker PII anonymisation engine.
27 test cases covering all 7 strategies and edge cases.
"""
import pytest
from core.data_masking import (
    DataMasker, MaskingConfig, MaskingRule, MaskingStrategy, MaskingStats,
)


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _rule(strategy: MaskingStrategy, pii_type: str = "email",
          col: str = "col", **kw) -> MaskingRule:
    return MaskingRule(column_name=col, pii_type=pii_type, strategy=strategy, **kw)


def _masker(key: str | None = None) -> DataMasker:
    cfg = MaskingConfig(rules=[], encryption_key=key, seed=42)
    return DataMasker(cfg)


# ── HASH strategy ─────────────────────────────────────────────────────────────

class TestHashStrategy:
    def test_returns_hex_string(self):
        m = _masker()
        r = _rule(MaskingStrategy.HASH)
        out = m.mask_value("alice@example.com", r)
        assert isinstance(out, str)

    def test_fixed_length_16(self):
        m = _masker()
        r = _rule(MaskingStrategy.HASH)
        out = m.mask_value("test@test.com", r)
        assert len(out) == 16

    def test_deterministic_same_seed(self):
        r = _rule(MaskingStrategy.HASH)
        m1 = _masker(); m2 = _masker()
        assert m1.mask_value("hello", r) == m2.mask_value("hello", r)

    def test_different_values_differ(self):
        m = _masker()
        r = _rule(MaskingStrategy.HASH)
        assert m.mask_value("a@a.com", r) != m.mask_value("b@b.com", r)

    def test_none_passthrough(self):
        m = _masker()
        r = _rule(MaskingStrategy.HASH)
        assert m.mask_value(None, r) is None


# ── NULLIFY strategy ──────────────────────────────────────────────────────────

class TestNullifyStrategy:
    def test_always_returns_none(self):
        m = _masker()
        r = _rule(MaskingStrategy.NULLIFY)
        assert m.mask_value("anything", r) is None
        assert m.mask_value(12345, r) is None

    def test_none_input_also_none(self):
        m = _masker()
        r = _rule(MaskingStrategy.NULLIFY)
        assert m.mask_value(None, r) is None


# ── PARTIAL strategy ──────────────────────────────────────────────────────────

class TestPartialStrategy:
    def test_email_masked(self):
        m = _masker()
        r = _rule(MaskingStrategy.PARTIAL, partial_show_start=2, partial_show_end=2)
        out = m.mask_value("alice@example.com", r)
        assert out.startswith("al")
        assert out.endswith("om")
        assert "*" in out

    def test_short_value_all_stars(self):
        m = _masker()
        r = _rule(MaskingStrategy.PARTIAL, partial_show_start=3, partial_show_end=3)
        out = m.mask_value("ab", r)
        assert out == "**"

    def test_zero_end(self):
        m = _masker()
        r = MaskingRule("c", "phone", MaskingStrategy.PARTIAL,
                        partial_show_start=3, partial_show_end=0)
        out = m.mask_value("1234567890", r)
        assert out.startswith("123")
        assert out.endswith("*")

    def test_empty_string(self):
        m = _masker()
        r = _rule(MaskingStrategy.PARTIAL)
        assert m.mask_value("", r) == ""


# ── FAKE strategy ─────────────────────────────────────────────────────────────

class TestFakeStrategy:
    def test_fake_email_format(self):
        m = _masker()
        r = _rule(MaskingStrategy.FAKE, pii_type="email")
        out = m.mask_value("real@real.com", r)
        assert "@" in out
        assert "." in out.split("@")[1]

    def test_fake_phone_format(self):
        m = _masker()
        r = _rule(MaskingStrategy.FAKE, pii_type="phone")
        out = m.mask_value("+1-800-555-1234", r)
        assert "(" in out or "-" in out or len(out) > 5

    def test_fake_name_single_word(self):
        m = _masker()
        r = _rule(MaskingStrategy.FAKE, pii_type="name")
        out = m.mask_value("Alice", r)
        assert " " not in out   # single word input → single word output
        assert len(out) > 1

    def test_fake_name_full(self):
        m = _masker()
        r = _rule(MaskingStrategy.FAKE, pii_type="name")
        out = m.mask_value("Alice Smith", r)
        assert " " in out   # two words → two words

    def test_fake_address_format(self):
        m = _masker()
        r = _rule(MaskingStrategy.FAKE, pii_type="address")
        out = m.mask_value("123 Main St", r)
        assert "," in out

    def test_fake_deterministic(self):
        r = _rule(MaskingStrategy.FAKE, pii_type="email")
        m1 = _masker(); m2 = _masker()
        assert m1.mask_value("test@test.com", r) == m2.mask_value("test@test.com", r)

    def test_unknown_pii_falls_back_to_hash(self):
        m = _masker()
        r = _rule(MaskingStrategy.FAKE, pii_type="unknown_type")
        out = m.mask_value("value", r)
        assert len(out) == 16   # hash fallback


# ── TOKENIZE strategy ─────────────────────────────────────────────────────────

class TestTokenizeStrategy:
    def test_token_format(self):
        m = _masker()
        r = _rule(MaskingStrategy.TOKENIZE)
        out = m.mask_value("secret", r)
        assert out.startswith("TKN_")
        assert len(out) == 16  # TKN_ + 12 chars

    def test_same_input_same_token(self):
        m = _masker()
        r = _rule(MaskingStrategy.TOKENIZE)
        t1 = m.mask_value("abc", r)
        t2 = m.mask_value("abc", r)
        assert t1 == t2

    def test_different_inputs_different_tokens(self):
        m = _masker()
        r = _rule(MaskingStrategy.TOKENIZE)
        assert m.mask_value("a", r) != m.mask_value("b", r)

    def test_detokenize(self):
        m = _masker()
        r = _rule(MaskingStrategy.TOKENIZE)
        token = m.mask_value("original_value", r)
        assert m.detokenize(token) == "original_value"

    def test_detokenize_unknown_returns_none(self):
        m = _masker()
        assert m.detokenize("TKN_NOTEXIST0000") is None


# ── REDACT strategy ───────────────────────────────────────────────────────────

class TestRedactStrategy:
    def test_default_redact_value(self):
        m = _masker()
        r = _rule(MaskingStrategy.REDACT)
        assert m.mask_value("sensitive", r) == "REDACTED"

    def test_custom_redact_value(self):
        m = _masker()
        r = MaskingRule("c", "ssn", MaskingStrategy.REDACT, redact_value="***")
        assert m.mask_value("123-45-6789", r) == "***"


# ── ENCRYPT strategy ──────────────────────────────────────────────────────────

class TestEncryptStrategy:
    def test_encrypt_decrypt_roundtrip(self):
        pytest.importorskip("cryptography")
        m = _masker(key="my-secret-key-2024")
        r = _rule(MaskingStrategy.ENCRYPT)
        cipher = m.mask_value("plaintext_data", r)
        assert cipher != "plaintext_data"
        plain  = m.decrypt_value(cipher)
        assert plain == "plaintext_data"

    def test_encrypt_no_key_falls_back(self):
        m = _masker(key=None)
        r = _rule(MaskingStrategy.ENCRYPT)
        out = m.mask_value("value", r)
        assert len(out) == 16   # hash fallback

    def test_decrypt_invalid_returns_none(self):
        pytest.importorskip("cryptography")
        m = _masker(key="key1")
        assert m.decrypt_value("not-valid-ciphertext") is None


# ── Batch masking ─────────────────────────────────────────────────────────────

class TestBatchMasking:
    def test_mask_row_applies_rules(self):
        m = _masker()
        rules = [
            MaskingRule("email", "email", MaskingStrategy.REDACT),
            MaskingRule("name",  "name",  MaskingStrategy.FAKE),
        ]
        row = {"email": "a@b.com", "name": "Alice", "age": 30}
        out = m.mask_row(row, rules)
        assert out["email"] == "REDACTED"
        assert out["age"]   == 30
        assert out["name"]  != "Alice"

    def test_mask_row_case_insensitive_column(self):
        m = _masker()
        rules = [MaskingRule("EMAIL", "email", MaskingStrategy.NULLIFY)]
        row   = {"email": "x@y.com"}
        out   = m.mask_row(row, rules)
        assert out["email"] is None

    def test_mask_batch_returns_same_count(self):
        m = _masker()
        rules = [MaskingRule("col", "email", MaskingStrategy.HASH)]
        rows  = [{"col": str(i)} for i in range(50)]
        out   = m.mask_batch(rows, rules)
        assert len(out) == 50

    def test_mask_tuple_batch(self):
        m = _masker()
        rules = [MaskingRule("email", "email", MaskingStrategy.REDACT)]
        rows  = [("a@a.com", "Alice"), ("b@b.com", "Bob")]
        cols  = ["email", "name"]
        out   = m.mask_tuple_batch(rows, cols, rules)
        assert out[0][0] == "REDACTED"
        assert out[0][1] == "Alice"   # unmasked column unchanged


# ── Stats tracking ────────────────────────────────────────────────────────────

class TestStats:
    def test_stats_count_rows_and_values(self):
        m = _masker()
        rules = [MaskingRule("email", "email", MaskingStrategy.HASH)]
        rows  = [{"email": "a@b.com"} for _ in range(10)]
        m.mask_batch(rows, rules)
        stats = m.get_stats()
        assert stats.rows_processed   == 10
        assert stats.values_masked    == 10

    def test_stats_null_tracking(self):
        m = _masker()
        r = _rule(MaskingStrategy.HASH)
        m.mask_value(None, r)
        m.mask_value(None, r)
        assert m.get_stats().nulls_encountered == 2

    def test_stats_summary_string(self):
        m = _masker()
        rules = [MaskingRule("c", "email", MaskingStrategy.REDACT)]
        m.mask_batch([{"c": "x"}], rules)
        s = m.get_stats().summary()
        assert "1" in s
        assert "row" in s.lower()
