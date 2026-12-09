"""Tests for scripts/linkedin_poster.py (no real network calls)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import linkedin_poster as lp  # noqa: E402


class TestPayload:
    def test_share_payload_shape(self):
        p = lp.build_share_payload("hello world", "urn:li:person:abc")
        assert p["author"] == "urn:li:person:abc"
        assert p["commentary"] == "hello world"
        assert p["visibility"] == "PUBLIC"
        assert p["lifecycleState"] == "PUBLISHED"


class TestPosting:
    def test_dry_run_when_no_token(self, monkeypatch):
        monkeypatch.delenv("LINKEDIN_ACCESS_TOKEN", raising=False)
        res = lp.post_to_linkedin("hi", author_urns=["urn:li:person:abc"])
        assert len(res) == 1 and res[0].dry_run and res[0].ok

    def test_multi_target(self, monkeypatch):
        monkeypatch.delenv("LINKEDIN_ACCESS_TOKEN", raising=False)
        res = lp.post_to_linkedin(
            "hi", author_urns=["urn:li:person:abc", "urn:li:organization:99"]
        )
        assert [r.target for r in res] == ["urn:li:person:abc", "urn:li:organization:99"]
        assert all(r.dry_run for r in res)

    def test_targets_from_env_comma_separated(self, monkeypatch):
        monkeypatch.delenv("LINKEDIN_ACCESS_TOKEN", raising=False)
        monkeypatch.setenv("LINKEDIN_AUTHOR_URN", "urn:li:person:a, urn:li:organization:b")
        res = lp.post_to_linkedin("hi")
        assert {r.target for r in res} == {"urn:li:person:a", "urn:li:organization:b"}

    def test_no_targets_returns_empty(self, monkeypatch):
        monkeypatch.delenv("LINKEDIN_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINKEDIN_AUTHOR_URN", raising=False)
        assert lp.post_to_linkedin("hi") == []

    def test_real_post_path_mocked(self, monkeypatch):
        # With a token, it should hit httpx.post — mock it to avoid network.
        calls = {}

        class _Resp:
            status_code = 201
            headers = {"x-restli-id": "urn:li:share:123"}
            text = ""

        import httpx
        def _fake_post(url, **kw):
            calls["url"] = url
            calls["json"] = kw.get("json")
            calls["auth"] = kw.get("headers", {}).get("Authorization")
            return _Resp()
        monkeypatch.setattr(httpx, "post", _fake_post)

        res = lp.post_to_linkedin("ship it", token="tok123", author_urns=["urn:li:organization:7"])
        assert res[0].ok and res[0].post_id == "urn:li:share:123"
        assert calls["url"].endswith("/rest/posts")
        assert calls["auth"] == "Bearer tok123"
        assert calls["json"]["author"] == "urn:li:organization:7"
