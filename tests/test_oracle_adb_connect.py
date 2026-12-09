"""Oracle connection parameters: plain TCP, TCPS, and Autonomous Database wallets.

Autonomous Database refuses plain TCP, so the connector must build TCPS or a
wallet (mTLS) connection from the saved settings. No database is needed: these
check the keyword arguments handed to ``oracledb.connect``.
"""
from connectors.base import ConnectionConfig
from connectors.oracle import describe_target, oracle_connect_kwargs


def _cfg(**kw):
    base = dict(host="db.example.com", port=1521, database="ORCLPDB1",
                username="scott", password="secret")
    base.update(kw)
    return ConnectionConfig(**base)


def test_plain_tcp_uses_host_port_service():
    kw = oracle_connect_kwargs(_cfg())
    p = kw["params"]
    assert (p.host, p.port, p.service_name) == ("db.example.com", 1521, "ORCLPDB1")
    assert p.protocol == "tcp"
    assert "dsn" not in kw


def test_ssl_flag_switches_to_tcps_and_default_port_1522():
    kw = oracle_connect_kwargs(_cfg(port=0, ssl=True))
    p = kw["params"]
    assert p.protocol == "tcps"
    assert p.port == 1522


def test_protocol_tcps_in_extra_params():
    kw = oracle_connect_kwargs(_cfg(port=1522, extra_params={"protocol": "TCPS"}))
    assert kw["params"].protocol == "tcps"


def test_adb_wallet_with_tns_alias_in_database_field():
    cfg = _cfg(host="", port=0, database="mydb_high",
               extra_params={"config_dir": "/w/adb", "wallet_password": "wpw"})
    kw = oracle_connect_kwargs(cfg)
    assert kw["dsn"] == "mydb_high"
    assert kw["config_dir"] == "/w/adb"
    assert kw["wallet_location"] == "/w/adb"       # defaults to config_dir
    assert kw["wallet_password"] == "wpw"
    assert "params" not in kw


def test_explicit_dsn_descriptor_wins():
    desc = ("(description=(address=(protocol=tcps)(port=1522)(host=adb.example.com))"
            "(connect_data=(service_name=x_high.adb.oraclecloud.com)))")
    kw = oracle_connect_kwargs(_cfg(extra_params={"dsn": desc}))
    assert kw["dsn"] == desc
    assert kw["user"] == "scott" and kw["password"] == "secret"


def test_describe_target_never_shows_password():
    assert "secret" not in describe_target(_cfg())
    assert describe_target(_cfg(host="", extra_params={"config_dir": "/w"},
                                database="mydb_low")) == "dsn=mydb_low"
    assert describe_target(_cfg(ssl=True)).startswith("tcps://")
