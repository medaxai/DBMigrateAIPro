"""
DataMasker — PII data masking / anonymization engine.
Applied as a transform step during migration to protect sensitive data.

Strategies:
  HASH      — SHA-256 (irreversible, consistent within run)
  NULLIFY   — Replace with NULL
  PARTIAL   — Show first/last N chars: Jo** **ith
  FAKE      — Replace with realistic fake placeholder
  TOKENIZE  — Reversible token (lookup table stored in memory)
  REDACT    — Replace with fixed string 'REDACTED'
  ENCRYPT   — AES-256 encrypt (reversible with key) [requires cryptography]

No external APIs — built on hashlib, secrets, re.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import string
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Dict, List, Optional

from loguru import logger


# ── Enums ─────────────────────────────────────────────────────────────────────

class MaskingStrategy(Enum):
    HASH     = "hash"
    NULLIFY  = "nullify"
    PARTIAL  = "partial"
    FAKE     = "fake"
    TOKENIZE = "tokenize"
    REDACT   = "redact"
    ENCRYPT  = "encrypt"


# ── Models ────────────────────────────────────────────────────────────────────

@dataclass
class MaskingRule:
    column_name:       str
    pii_type:          str           # 'email', 'phone', 'ssn', 'name', 'address', etc.
    strategy:          MaskingStrategy
    preserve_format:   bool = True
    partial_show_start: int = 2
    partial_show_end:  int  = 2
    redact_value:      str  = "REDACTED"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["strategy"] = self.strategy.value
        return d


@dataclass
class MaskingConfig:
    rules:          List[MaskingRule]
    encryption_key: Optional[str] = None
    seed:           int = 42                    # For reproducible fake data

    def to_dict(self) -> dict:
        return {
            "rules": [r.to_dict() for r in self.rules],
            "seed": self.seed,
        }


@dataclass
class MaskingStats:
    """Stats collected during a masking run."""
    columns_masked:    Dict[str, int] = field(default_factory=dict)
    rows_processed:    int = 0
    values_masked:     int = 0
    nulls_encountered: int = 0

    def summary(self) -> str:
        return (
            f"Masking complete: {self.rows_processed:,} rows, "
            f"{self.values_masked:,} values masked across "
            f"{len(self.columns_masked)} column(s)"
        )


# ── DataMasker ────────────────────────────────────────────────────────────────

class DataMasker:
    """
    Applies configurable masking to rows during migration.

    Usage::

        config = MaskingConfig(rules=[
            MaskingRule("email", "email", MaskingStrategy.HASH),
            MaskingRule("phone", "phone", MaskingStrategy.PARTIAL),
            MaskingRule("ssn",   "ssn",   MaskingStrategy.REDACT),
        ])
        masker = DataMasker(config)

        masked_rows = masker.mask_batch(rows, rules=config.rules)
    """

    # Fake data pools (no Faker dependency needed)
    _FAKE_FIRST_NAMES = [
        "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley",
        "Quinn", "Avery", "Drew", "Sage", "Blair", "Cameron",
        "Dana", "Elliot", "Finley", "Glen", "Harley", "Indigo",
    ]
    _FAKE_LAST_NAMES = [
        "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia",
        "Miller", "Davis", "Wilson", "Martinez", "Anderson", "Taylor",
        "Thomas", "Moore", "Jackson", "Martin", "Lee", "Walker",
    ]
    _FAKE_DOMAINS = [
        "example.com", "test.org", "sample.net", "demo.io",
        "placeholder.com", "masked.example",
    ]
    _FAKE_CITIES   = ["Springfield", "Shelbyville", "Ogdenville", "North Haverbrook"]
    _FAKE_STREETS  = ["Main St", "Oak Ave", "Maple Dr", "Cedar Ln", "Elm Blvd"]

    def __init__(self, config: MaskingConfig):
        self._config    = config
        self._seed      = config.seed
        self._token_map: Dict[str, str] = {}     # For TOKENIZE strategy
        self._stats     = MaskingStats()

        # Setup AES encryption if key provided
        self._fernet = None
        if config.encryption_key:
            try:
                from cryptography.fernet import Fernet
                import base64
                key = hashlib.sha256(config.encryption_key.encode()).digest()
                b64_key = base64.urlsafe_b64encode(key)
                self._fernet = Fernet(b64_key)
            except ImportError:
                logger.warning(
                    "[Masker] cryptography not installed — ENCRYPT strategy unavailable. "
                    "Install with: pip install cryptography"
                )

    # ── Public API ────────────────────────────────────────────────────────────

    def mask_value(self, value: Any, rule: MaskingRule) -> Any:
        """Apply a masking rule to a single value."""
        if value is None:
            self._stats.nulls_encountered += 1
            return None

        str_val = str(value)

        result = {
            MaskingStrategy.HASH:     lambda: self._hash_value(str_val),
            MaskingStrategy.NULLIFY:  lambda: None,
            MaskingStrategy.PARTIAL:  lambda: self._partial_mask(
                                           str_val,
                                           rule.partial_show_start,
                                           rule.partial_show_end),
            MaskingStrategy.FAKE:     lambda: self._fake_value(str_val, rule.pii_type),
            MaskingStrategy.TOKENIZE: lambda: self._tokenize(str_val),
            MaskingStrategy.REDACT:   lambda: rule.redact_value,
            MaskingStrategy.ENCRYPT:  lambda: self._encrypt_value(str_val),
        }.get(rule.strategy, lambda: value)()

        self._stats.values_masked += 1
        return result

    def mask_row(self, row: Dict[str, Any],
                 rules: List[MaskingRule]) -> Dict[str, Any]:
        """Apply masking rules to a single row dict."""
        masked = dict(row)
        rule_map = {r.column_name.upper(): r for r in rules}

        for col_key in list(masked.keys()):
            rule = rule_map.get(col_key.upper())
            if rule:
                masked[col_key] = self.mask_value(masked[col_key], rule)
                self._stats.columns_masked[col_key] = (
                    self._stats.columns_masked.get(col_key, 0) + 1
                )

        self._stats.rows_processed += 1
        return masked

    def mask_batch(self, rows: List[Dict[str, Any]],
                   rules: List[MaskingRule]) -> List[Dict[str, Any]]:
        """Apply masking rules to a batch of row dicts."""
        return [self.mask_row(row, rules) for row in rows]

    def mask_tuple_batch(self, rows: List[tuple],
                         column_names: List[str],
                         rules: List[MaskingRule]) -> List[tuple]:
        """Mask a batch of row tuples (used during streaming migration)."""
        rule_map = {r.column_name.upper(): r for r in rules}
        col_upper = [c.upper() for c in column_names]

        result = []
        for row in rows:
            row_list = list(row)
            for i, col in enumerate(col_upper):
                if col in rule_map and i < len(row_list):
                    row_list[i] = self.mask_value(row_list[i], rule_map[col])
            result.append(tuple(row_list))
            self._stats.rows_processed += 1
        return result

    def auto_rules_from_profile(self, table_profile) -> List[MaskingRule]:
        """
        Generate masking rules automatically from a DataProfiler TableProfile.
        Uses PII types detected during profiling.
        """
        rules = []
        default_strategy_map = {
            "email":       MaskingStrategy.HASH,
            "phone":       MaskingStrategy.PARTIAL,
            "ssn":         MaskingStrategy.REDACT,
            "credit_card": MaskingStrategy.REDACT,
            "ip_address":  MaskingStrategy.HASH,
            "date_of_birth": MaskingStrategy.PARTIAL,
            "name":        MaskingStrategy.FAKE,
            "address":     MaskingStrategy.FAKE,
        }

        for col in getattr(table_profile, "columns", []):
            if getattr(col, "is_pii", False):
                for pii_type in getattr(col, "pii_types", []):
                    strategy = default_strategy_map.get(pii_type, MaskingStrategy.HASH)
                    rules.append(MaskingRule(
                        column_name=col.column_name,
                        pii_type=pii_type,
                        strategy=strategy,
                    ))
                    break   # One rule per column

        logger.info(f"[Masker] Auto-generated {len(rules)} masking rule(s) from profile")
        return rules

    def get_stats(self) -> MaskingStats:
        return self._stats

    # ── Strategy implementations ───────────────────────────────────────────────

    def _hash_value(self, value: str) -> str:
        """SHA-256 hash — irreversible but consistent within run."""
        salted = f"{self._seed}:{value}"
        return hashlib.sha256(salted.encode("utf-8", errors="replace")).hexdigest()[:16]

    def _partial_mask(self, value: str, show_start: int, show_end: int) -> str:
        """Show first/last N characters, mask the rest with *."""
        if not value:
            return value
        n = len(value)
        if n <= show_start + show_end:
            return "*" * n

        start = value[:show_start]
        end   = value[-show_end:] if show_end > 0 else ""
        mid   = "*" * max(1, n - show_start - show_end)
        return f"{start}{mid}{end}"

    def _fake_value(self, original: str, pii_type: str) -> str:
        """Return a realistic-looking fake value of the same PII type."""
        # Use hash of original for deterministic fakes
        idx = int(hashlib.md5(f"{self._seed}:{original}".encode()).hexdigest(), 16)

        if pii_type == "email":
            return self._fake_email(original, idx)
        if pii_type in ("phone", "telephone"):
            return self._fake_phone(original, idx)
        if pii_type in ("name", "first_name", "last_name", "full_name"):
            return self._fake_name(original, idx)
        if pii_type in ("address", "street"):
            return self._fake_address(idx)
        # Default: hash
        return self._hash_value(original)

    def _fake_email(self, original: str, idx: int) -> str:
        first = self._FAKE_FIRST_NAMES[idx % len(self._FAKE_FIRST_NAMES)].lower()
        last  = self._FAKE_LAST_NAMES[(idx // 17) % len(self._FAKE_LAST_NAMES)].lower()
        domain = self._FAKE_DOMAINS[(idx // 53) % len(self._FAKE_DOMAINS)]
        return f"{first}.{last}@{domain}"

    def _fake_phone(self, original: str, idx: int) -> str:
        # Generate a fake US-format phone preserving format
        digits = str((idx * 7 + 5550000) % 9000000 + 1000000)
        area   = str((idx * 3 + 200) % 800 + 200)
        return f"({area}) {digits[:3]}-{digits[3:7]}"

    def _fake_name(self, original: str, idx: int) -> str:
        first = self._FAKE_FIRST_NAMES[idx % len(self._FAKE_FIRST_NAMES)]
        last  = self._FAKE_LAST_NAMES[(idx // 13) % len(self._FAKE_LAST_NAMES)]
        # Preserve format (first-only, full, etc.)
        words = original.strip().split()
        if len(words) == 1:
            return first
        return f"{first} {last}"

    def _fake_address(self, idx: int) -> str:
        num    = (idx % 9000) + 100
        street = self._FAKE_STREETS[idx % len(self._FAKE_STREETS)]
        city   = self._FAKE_CITIES[idx % len(self._FAKE_CITIES)]
        return f"{num} {street}, {city}"

    def _tokenize(self, value: str) -> str:
        """
        Reversible tokenization: replace value with a random token.
        Same input → same token within a run (deterministic).
        """
        if value in self._token_map:
            return self._token_map[value]

        # Generate deterministic token from hash
        h = hashlib.sha256(f"{self._seed}:{value}".encode()).hexdigest()
        token = f"TKN_{h[:12].upper()}"
        self._token_map[value] = token
        return token

    def detokenize(self, token: str) -> Optional[str]:
        """Reverse a token back to original value (only within same run)."""
        reverse = {v: k for k, v in self._token_map.items()}
        return reverse.get(token)

    def _encrypt_value(self, value: str) -> str:
        """AES-256 encrypt using cryptography.Fernet. Returns base64 ciphertext."""
        if self._fernet is None:
            logger.warning("[Masker] Encryption unavailable — falling back to HASH")
            return self._hash_value(value)
        encrypted = self._fernet.encrypt(value.encode("utf-8"))
        return encrypted.decode("ascii")

    def decrypt_value(self, encrypted: str) -> Optional[str]:
        """Decrypt a value encrypted with _encrypt_value."""
        if self._fernet is None:
            return None
        try:
            return self._fernet.decrypt(encrypted.encode("ascii")).decode("utf-8")
        except Exception:
            return None
