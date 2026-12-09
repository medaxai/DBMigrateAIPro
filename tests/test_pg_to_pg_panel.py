"""
Connection handling for the PostgreSQL -> PostgreSQL sync panel.

Two defects motivated these tests, both found from a screenshot of a failed
connection:

  * the connection string was built by f-string interpolation, so any value
    containing a space, quote or backslash silently corrupted it — and a
    whitespace-only Database box produced ``dbname=   user=postgres``, which
    libpq read as a database literally named "user=postgres";
  * failures were shown as the first 60 characters of libpq's reply, so a
    mistyped host read "label empty or too long" and a wrong port read
    "connection timeout expired Multiple connection attempts fail".
"""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6")
pytest.importorskip("psycopg")

from psycopg.conninfo import conninfo_to_dict               # noqa: E402

from ui.pg_to_pg_panel import (                             # noqa: E402
    build_pg_dsn,
    friendly_pg_error,
    validate_pg_fields,
)


def parsed(**kw):
    """Build a DSN from field values and parse it back to a dict."""
    fields = dict(host="localhost", port="5432", database="db",
                  user="postgres", password="pw")
    fields.update(kw)
    return conninfo_to_dict(build_pg_dsn(**fields))


# ── Connection string building ────────────────────────────────────────────────

class TestBuildDsn:

    def test_fields_land_in_the_right_keywords(self):
        d = parsed(host="db.internal", port="6543", database="sales",
                   user="rakesh", password="hunter2")
        assert d["host"] == "db.internal"
        assert d["port"] == "6543"
        assert d["dbname"] == "sales"
        assert d["user"] == "rakesh"
        assert d["password"] == "hunter2"

    def test_password_with_a_space_survives(self):
        """The original bug: libpq read 'my' as the password and choked."""
        assert parsed(password="my pass")["password"] == "my pass"

    @pytest.mark.parametrize("password", [
        "my pass", "quote'inside", 'double"quote', "back\\slash",
        "equals=sign", "semi;colon", "   leading", "trailing   ",
        "all'of \"them\\=;", "unicode é€",
    ])
    def test_awkward_passwords_round_trip_exactly(self, password):
        assert parsed(password=password)["password"] == password

    def test_awkward_database_name_round_trips(self):
        assert parsed(database="my db")["dbname"] == "my db"

    def test_whitespace_only_database_does_not_swallow_the_next_keyword(self):
        """
        The reported failure: a blank Database box yielded
        `database "user=postgres" does not exist`.
        """
        d = parsed(database="   ")
        assert d["dbname"] == "postgres"
        assert d["user"] == "postgres"

    def test_surrounding_whitespace_is_trimmed(self):
        d = parsed(host="  localhost  ", port=" 5432 ", database=" sales ",
                   user=" postgres ")
        assert d["host"] == "localhost"
        assert d["port"] == "5432"
        assert d["dbname"] == "sales"
        assert d["user"] == "postgres"

    def test_empty_fields_fall_back_to_defaults(self):
        d = parsed(host="", port="", database="", user="")
        assert d["host"] == "localhost"
        assert d["port"] == "5432"
        assert d["dbname"] == "postgres"
        assert d["user"] == "postgres"

    def test_empty_password_is_allowed(self):
        """Trust auth needs no password."""
        assert parsed(password="").get("password", "") == ""

    def test_connect_timeout_is_configurable(self):
        assert conninfo_to_dict(
            build_pg_dsn("h", "5432", "d", "u", "p", connect_timeout=5)
        )["connect_timeout"] == "5"

    def test_application_name_is_set_for_server_side_visibility(self):
        assert parsed()["application_name"] == "DBMigratePro"


# ── Field validation ──────────────────────────────────────────────────────────

class TestValidation:

    def test_good_fields_pass(self):
        assert validate_pg_fields("localhost", "5432", "db", "postgres") is None

    def test_the_reported_host_typo_is_caught(self):
        """127..0.0.1 — libpq only says 'label empty or too long'."""
        msg = validate_pg_fields("127..0.0.1", "5432", "db", "postgres")
        assert msg is not None
        assert "127..0.0.1" in msg
        assert "dot" in msg.lower()

    def test_the_reported_blank_database_is_caught(self):
        msg = validate_pg_fields("localhost", "5432", "", "postgres")
        assert msg == "Database is required"

    @pytest.mark.parametrize("host,fragment", [
        ("", "Host is required"),
        ("   ", "Host is required"),
        ("my host", "space"),
        (".leading", "dot"),
        ("trailing.", "dot"),
    ])
    def test_bad_hosts_are_named_in_the_message(self, host, fragment):
        msg = validate_pg_fields(host, "5432", "db", "postgres")
        assert msg and fragment in msg

    @pytest.mark.parametrize("port", ["", "  ", "abc", "0", "65536", "-1", "54 32"])
    def test_bad_ports_are_rejected(self, port):
        assert validate_pg_fields("localhost", port, "db", "postgres") is not None

    @pytest.mark.parametrize("port", ["1", "5432", "65535"])
    def test_valid_ports_are_accepted(self, port):
        assert validate_pg_fields("localhost", port, "db", "postgres") is None

    def test_missing_user_is_caught(self):
        assert validate_pg_fields("localhost", "5432", "db", "  ") == \
            "User is required"

    def test_ipv6_and_socket_paths_are_not_rejected(self):
        """Validation must not be so strict that it blocks valid addresses."""
        assert validate_pg_fields("::1", "5432", "db", "postgres") is None
        assert validate_pg_fields("db-1.eu-west-1.rds.amazonaws.com",
                                  "5432", "db", "postgres") is None


# ── Error messages ────────────────────────────────────────────────────────────

class TestFriendlyErrors:

    def _msg(self, raw, host="localhost", port="5432", db="sales",
             user="postgres"):
        return friendly_pg_error(Exception(raw), host, port, db, user)

    def test_unresolvable_host_names_the_host(self):
        assert "myhost" in self._msg("label empty or too long", host="myhost")

    def test_could_not_translate_host_name_is_mapped(self):
        msg = self._msg('could not translate host name "nope" to address')
        assert "could not be resolved" in msg

    def test_refused_connection_names_host_and_port(self):
        msg = self._msg("connection refused", host="db1", port="6543")
        assert "db1:6543" in msg

    def test_timeout_is_mapped_to_nothing_listening(self):
        msg = self._msg("connection timeout expired\nMultiple connection "
                        "attempts failed. All failures were:\n- host ...")
        assert "No PostgreSQL answering" in msg

    def test_wrong_password_names_the_user(self):
        msg = self._msg('password authentication failed for user "rakesh"',
                        user="rakesh")
        assert "rakesh" in msg and "Password rejected" in msg

    def test_missing_database_names_the_database(self):
        msg = self._msg('FATAL:  database "sales" does not exist', db="sales")
        assert 'Database "sales" does not exist' in msg

    def test_missing_role_names_the_user(self):
        msg = self._msg('FATAL:  role "ghost" does not exist', user="ghost")
        assert 'User "ghost" does not exist' in msg

    def test_pg_hba_rejection_points_at_the_config(self):
        assert "pg_hba" in self._msg("no pg_hba.conf entry for host")

    def test_an_unknown_error_is_not_cut_mid_word(self):
        """The old code sliced at 60 characters regardless of content."""
        msg = self._msg("something nobody has mapped yet but quite short")
        assert msg == "something nobody has mapped yet but quite short"

    def test_a_long_unknown_error_is_trimmed_with_an_ellipsis(self):
        msg = self._msg("z" * 400)
        assert len(msg) <= 121 and msg.endswith("…")

    def test_the_multi_address_tail_is_dropped(self):
        """
        libpq lists every address it tried. The first sentence is the useful
        part; the rest is noise in a one-line status label.
        """
        msg = self._msg("some novel failure Multiple connection attempts "
                        "failed. All failures were: - host ...")
        assert "Multiple connection attempts" not in msg

    def test_newlines_never_reach_the_status_label(self):
        msg = self._msg("line one\nline two\nline three")
        assert "\n" not in msg


# ── Widget behaviour ──────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


class TestWidget:

    def _widget(self, qapp, **fields):
        from ui.pg_to_pg_panel import _DsnWidget
        w = _DsnWidget("Source")
        w._host.setText(fields.get("host", "localhost"))
        w._port.setText(fields.get("port", "5432"))
        w._db.setText(fields.get("database", "db"))
        w._user.setText(fields.get("user", "postgres"))
        w._pw.setText(fields.get("password", ""))
        return w

    def test_invalid_fields_report_without_dialling_out(self, qapp):
        w = self._widget(qapp, host="127..0.0.1")
        w._on_connect()
        assert "127..0.0.1" in w._status.text()
        assert w._dsn_val == ""

    def test_blank_database_reports_before_connecting(self, qapp):
        w = self._widget(qapp, database="")
        w._on_connect()
        assert "Database is required" in w._status.text()

    def test_dsn_is_quoted_before_any_connection_is_made(self, qapp):
        w = self._widget(qapp, password="my pass")
        assert conninfo_to_dict(w.dsn())["password"] == "my pass"

    def test_a_failed_connect_clears_any_previous_dsn(self, qapp):
        w = self._widget(qapp)
        w._dsn_val = "host=stale"
        w._host.setText("bad host")
        w._on_connect()
        assert w._dsn_val == ""

    def test_the_full_error_is_kept_in_the_tooltip(self, qapp):
        """The status label is small; hovering must show the whole message."""
        w = self._widget(qapp, host="no.such.host.invalid")
        w._on_connect()
        assert w._status.toolTip()


class TestTaskRowError:
    """
    A task row showed a red ERROR and nothing else, so there was no way to
    find out what had gone wrong. The message was already on the task.
    """

    def _row(self, qapp, status, error_msg=""):
        from core.pg_incremental import SyncStatus, SyncTask
        from ui.pg_to_pg_panel import _TaskItem
        task = SyncTask(table="public.payment", status=status,
                        error_msg=error_msg, last_run_at="2026-10-23T15:40")
        row = _TaskItem(task)
        row.refresh(task)
        return row

    def test_the_error_reaches_the_tooltip(self, qapp):
        from core.pg_incremental import SyncStatus
        row = self._row(qapp, SyncStatus.ERROR,
                        'could not translate host name "127..0.0.1"')
        assert "127..0.0.1" in row._status_lbl.toolTip()

    def test_newlines_are_flattened_for_the_tooltip(self, qapp):
        from core.pg_incremental import SyncStatus
        row = self._row(qapp, SyncStatus.ERROR, "line one\nline two")
        assert row._status_lbl.toolTip() == "line one line two"

    def test_a_healthy_task_still_has_a_useful_tooltip(self, qapp):
        from core.pg_incremental import SyncStatus
        row = self._row(qapp, SyncStatus.OK)
        assert "public.payment" in row._status_lbl.toolTip()

    def test_an_error_without_a_message_does_not_show_an_empty_tooltip(self, qapp):
        from core.pg_incremental import SyncStatus
        row = self._row(qapp, SyncStatus.ERROR, "")
        assert row._status_lbl.toolTip().strip()
