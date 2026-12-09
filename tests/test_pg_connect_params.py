"""PostgreSQL connection parameters: TLS modes and password handling."""

from __future__ import annotations

from connectors.base import ConnectionConfig
from connectors.postgres import PostgresConnector


def _kw(ssl=False, **extra):
    c = PostgresConnector(ConnectionConfig(
        host="10.0.0.5", port=5432, database="db", username="u",
        password="p@ss word='x' host=evil", ssl=ssl, extra_params=extra))
    return c._conn_kwargs()


def test_password_is_passed_whole_not_spliced_into_a_string():
    kw = _kw()
    assert kw["password"] == "p@ss word='x' host=evil"
    assert kw["host"] == "10.0.0.5"


def test_default_is_no_tls():
    assert _kw()["sslmode"] == "disable"


def test_ssl_with_ca_certificate_verifies_the_server():
    kw = _kw(ssl=True, sslrootcert="C:/certs/ca.pem")
    assert kw["sslmode"] == "verify-full"
    assert kw["sslrootcert"] == "C:/certs/ca.pem"


def test_ssl_without_ca_encrypts_and_warns(monkeypatch):
    warned = []
    monkeypatch.setattr("connectors.postgres.logger.warning", lambda m: warned.append(m))
    assert _kw(ssl=True)["sslmode"] == "require"
    assert warned and "not verified" in warned[0]


def test_explicit_sslmode_and_client_cert_pass_through():
    kw = _kw(sslmode="verify-ca", sslcert="c.pem", sslkey="k.pem")
    assert (kw["sslmode"], kw["sslcert"], kw["sslkey"]) == ("verify-ca", "c.pem", "k.pem")
    assert "sslrootcert" not in kw
