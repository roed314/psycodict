# -*- coding: utf-8 -*-
"""
Tests for the lock-visibility tools (issue #24): show_queries, show_blocked,
show_locks, and the reload lock warning.

These tests open extra raw psycopg connections so that another session
genuinely runs queries, holds locks, or waits on them.
"""
import os
import threading
import time

import psycopg
import pytest
from psycopg.pq import TransactionStatus
from psycopg.sql import SQL

from conftest import sample_row
from psycodict.utils import DelayCommit, LockError


def raw_connection():
    """
    A second connection to the test database, configured from the same
    environment variables as the ``db`` fixture.
    """
    return psycopg.connect(
        host=os.environ.get("PGHOST", "localhost"),
        port=int(os.environ.get("PGPORT", 5432)),
        user=os.environ.get("PGUSER", "postgres"),
        password=os.environ.get("PGPASSWORD", ""),
        dbname=os.environ.get("PGDATABASE", "psycodict_test"),
    )


def wait_until(condition, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_show_queries_sees_other_sessions(db, capsys):
    conn = raw_connection()
    try:
        pid = conn.info.backend_pid

        def sleeper():
            try:
                conn.execute("SELECT pg_sleep(30)")
            except psycopg.errors.QueryCanceled:
                pass

        runner = threading.Thread(target=sleeper)
        runner.start()
        try:
            # pg_stat_activity.query is NULL for a session whose query text
            # this role may not see, so another connection running while this
            # test does must not turn the search into a TypeError
            assert wait_until(lambda: any(
                q[0] == pid and q[3] and "pg_sleep" in q[3]
                for q in db._get_queries()
            )), "the other session's query never showed up in _get_queries"
            db.show_queries()
            out = capsys.readouterr().out
            assert "pid %s" % pid in out
            assert "pg_sleep" in out
        finally:
            conn.cancel()
            runner.join(timeout=10)
    finally:
        conn.close()


def test_show_queries_columns_line_up(db, capsys, monkeypatch):
    # Fixed-width columns: given rows whose pid, duration and user differ in
    # width, the user and query columns must still start at the same offset on
    # every line (and each query's whitespace is collapsed).
    rows = [
        (7, "0:00:01", "alice", "SELECT 1"),
        (1234567, "1 day, 2:03:04", "bob", "SELECT\n  2"),
    ]
    monkeypatch.setattr(db, "_get_queries", lambda: rows)
    db.show_queries()
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert "SELECT 2" in lines[1]  # newline/indent collapsed to one space
    assert lines[0].index("alice") == lines[1].index("bob")
    assert lines[0].index("SELECT 1") == lines[1].index("SELECT 2")


def test_show_queries_reports_when_idle(db, capsys, monkeypatch):
    monkeypatch.setattr(db, "_get_queries", lambda: [])
    db.show_queries()
    assert "No queries currently running" in capsys.readouterr().out


def test_show_blocked_pairs_waiter_with_holder(db, empty_table, capsys):
    name = empty_table.search_table
    holder = raw_connection()
    waiter = raw_connection()
    try:
        hpid = holder.info.backend_pid
        wpid = waiter.info.backend_pid
        holder.execute('LOCK TABLE "%s" IN ACCESS EXCLUSIVE MODE' % name)

        def blocked_lock():
            try:
                waiter.execute('LOCK TABLE "%s" IN ACCESS SHARE MODE' % name)
            except psycopg.Error:
                pass

        blocked = threading.Thread(target=blocked_lock)
        blocked.start()
        try:
            assert wait_until(lambda: any(
                row[0] == wpid and row[2] == hpid for row in db._get_blocked()
            )), "the blocked statement never showed up in _get_blocked"
            db.show_blocked()
            out = capsys.readouterr().out
            assert "pid %s" % wpid in out
            assert "pid %s" % hpid in out
            assert "LOCK TABLE" in out
            # the holder's lock also shows up in the existing show_locks
            db.show_locks()
            out = capsys.readouterr().out
            assert name in out
            assert "AccessExclusiveLock" in out
        finally:
            holder.rollback()
            blocked.join(timeout=10)
    finally:
        waiter.close()
        holder.close()


def test_check_locks_warns_for_reload_when_table_locked(db, empty_table, capsys):
    name = empty_table.search_table
    conn = raw_connection()
    try:
        pid = conn.info.backend_pid
        conn.execute('LOCK TABLE "%s" IN EXCLUSIVE MODE' % name)
        # warns but does not raise: the reload can proceed and only the final
        # swap needs the table to itself
        assert empty_table._check_locks("reload") is None
        out = capsys.readouterr().out
        assert "Warning" in out
        assert str(pid) in out
        assert "show_queries" in out
    finally:
        conn.rollback()
        conn.close()


def test_check_locks_reload_is_quiet_without_locks(empty_table, capsys):
    assert empty_table._check_locks("reload") is None
    assert "Warning" not in capsys.readouterr().out


def test_check_locks_still_raises_for_writes(db, empty_table):
    name = empty_table.search_table
    conn = raw_connection()
    try:
        conn.execute('LOCK TABLE "%s" IN ACCESS EXCLUSIVE MODE' % name)
        with pytest.raises(LockError):
            empty_table._check_locks("insert_many")
    finally:
        conn.rollback()
        conn.close()


def test_lock_error_describes_the_holder(db, empty_table):
    # A transaction left open after reading the table, which is what an
    # unfinished server-side search leaves behind, holds ACCESS SHARE.
    name = empty_table.search_table
    conn = raw_connection()
    try:
        conn.execute("SET application_name = 'lock-holder-test'")
        conn.commit()
        conn.execute('SELECT count(*) FROM "%s"' % name)
        pid = conn.info.backend_pid
        with pytest.raises(LockError) as err:
            empty_table._check_locks("file_update")
        msg = str(err.value)
        assert "pid %s: AccessShareLock held by" % pid in msg
        assert "(lock-holder-test)" in msg
        assert "idle in transaction" in msg
        assert "unfinished search iterator" in msg
        assert 'last statement: SELECT count(*) FROM "%s"' % name in msg
    finally:
        conn.rollback()
        conn.close()


def test_share_update_exclusive_of_a_client_is_waited_for(db, empty_table):
    # autovacuum's lock mode, taken by an ordinary session, which Postgres
    # does not cancel for a waiting request
    name = empty_table.search_table
    conn = raw_connection()
    try:
        conn.execute('LOCK TABLE "%s" IN SHARE UPDATE EXCLUSIVE MODE' % name)
        with pytest.raises(LockError, match="ShareUpdateExclusiveLock"):
            empty_table._check_locks("file_update")
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize("query, cancelable", [
    ("autovacuum: VACUUM public.{}", True),
    ("autovacuum: ANALYZE public.{}", True),
    ("autovacuum: VACUUM public.{} (to prevent wraparound)", False),
])
def test_check_locks_lets_autovacuum_be_canceled(db, empty_table, monkeypatch, capsys, query, cancelable):
    name = empty_table.search_table
    conn = raw_connection()
    try:
        conn.execute('LOCK TABLE "%s" IN SHARE UPDATE EXCLUSIVE MODE' % name)
        pid = conn.info.backend_pid
        monkeypatch.setattr(
            empty_table, "_lock_sessions",
            lambda pids: {pid: (None, None, None, None, None, query.format(name), True)},
        )
        if cancelable:
            assert empty_table._check_locks("file_update") is None
            assert "autovacuum (pid %s)" % pid in capsys.readouterr().out
        else:
            with pytest.raises(LockError, match="anti-wraparound"):
                empty_table._check_locks("file_update")
    finally:
        conn.rollback()
        conn.close()


@pytest.fixture
def short_deadlock_timeout(db):
    # The probe of an autovacuum waits for twice deadlock_timeout plus a
    # second; only a superuser may shorten it.
    try:
        db._execute(SQL("SET deadlock_timeout = '100ms'"))
    except psycopg.errors.InsufficientPrivilege:
        yield
        return
    yield
    db._execute(SQL("RESET deadlock_timeout"))


# An autovacuum's description is hidden from roles without pg_read_all_stats,
# and empty when track_activities is off.  The holder below stands in for it.
@pytest.mark.parametrize("query", [None, ""])
def test_hidden_autovacuum_that_gives_way_is_not_a_conflict(db, empty_table, monkeypatch, capsys, query):
    name = empty_table.search_table
    conn = raw_connection()
    try:
        conn.execute('LOCK TABLE "%s" IN SHARE UPDATE EXCLUSIVE MODE' % name)
        pid = conn.info.backend_pid
        monkeypatch.setattr(
            empty_table, "_lock_sessions",
            lambda pids: {pid: (None, None, None, None, None, query, True)},
        )
        release = threading.Timer(0.3, conn.rollback)
        release.start()
        try:
            assert empty_table._check_locks("file_update") is None
        finally:
            release.join()
        assert "(pid %s) gave way" % pid in capsys.readouterr().out
        assert empty_table._db.conn.info.transaction_status == TransactionStatus.IDLE
    finally:
        conn.close()


@pytest.mark.parametrize("query", [None, ""])
def test_hidden_autovacuum_that_does_not_give_way_is_reported(
        db, empty_table, monkeypatch, short_deadlock_timeout, query):
    name = empty_table.search_table
    conn = raw_connection()
    try:
        conn.execute('LOCK TABLE "%s" IN SHARE UPDATE EXCLUSIVE MODE' % name)
        pid = conn.info.backend_pid
        monkeypatch.setattr(
            empty_table, "_lock_sessions",
            lambda pids: {pid: (None, None, None, None, None, query, True)},
        )
        with pytest.raises(LockError, match="pid %s: ShareUpdateExclusiveLock held by an autovacuum that did not give way" % pid):
            empty_table._check_locks("file_update")
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize("query", [
    # clipped by a track_activity_query_size of 100 bytes
    "autovacuum: VACUUM ANALYZE public.{} (to prevent wra",
    "autovacuum: VACUUM public.{}_other",
])
def test_autovacuum_described_without_this_table_is_probed(db, empty_table, monkeypatch, query):
    name = empty_table.search_table
    conn = raw_connection()
    try:
        conn.execute('LOCK TABLE "%s" IN SHARE UPDATE EXCLUSIVE MODE' % name)
        pid = conn.info.backend_pid
        monkeypatch.setattr(
            empty_table, "_lock_sessions",
            lambda pids: {pid: (None, None, None, None, None, query.format(name), True)},
        )
        probed = []
        monkeypatch.setattr(empty_table, "_autovacuum_yields", lambda tablename: probed.append(tablename))
        with pytest.raises(LockError, match="pid %s: ShareUpdateExclusiveLock held by an autovacuum that did not give way" % pid):
            empty_table._check_locks("file_update")
        assert probed == [name]
    finally:
        conn.rollback()
        conn.close()


def test_lock_error_inside_delay_commit_describes_the_current_statement(db, empty_table):
    name = empty_table.search_table
    conn = raw_connection()
    try:
        conn.execute("SELECT 'before the lock'")
        with DelayCommit(db):
            # reads pg_stat_activity, which then stays cached in this transaction
            empty_table._check_locks("file_update")
            conn.execute('SELECT count(*) FROM "%s"' % name)
            with pytest.raises(LockError) as err:
                empty_table._check_locks("file_update")
        assert 'last statement: SELECT count(*) FROM "%s"' % name in str(err.value)
    finally:
        conn.rollback()
        conn.close()


def test_autovacuum_probe_keeps_the_callers_transaction(db, empty_table):
    name = empty_table.search_table
    with DelayCommit(db):
        empty_table.insert_many([sample_row(0)])
        assert empty_table._autovacuum_yields(name)
        held = db._execute(SQL(
            "SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() "
            "AND relation = %s::regclass AND mode = 'ShareUpdateExclusiveLock'"
        ), [name], commit=False)
        assert held.fetchone()[0] == 0
    assert empty_table.count({}) == 1


def test_lock_error_names_the_application_of_a_hidden_session(db, empty_table, monkeypatch):
    # pg_stat_activity shows every session's application_name, even when it
    # hides the state and query of another role's session
    name = empty_table.search_table
    conn = raw_connection()
    try:
        conn.execute('SELECT count(*) FROM "%s"' % name)
        pid = conn.info.backend_pid
        monkeypatch.setattr(
            empty_table, "_lock_sessions",
            lambda pids: {pid: (None, "lock-holder-test", None, None, None, None, False)},
        )
        with pytest.raises(LockError) as err:
            empty_table._check_locks("file_update")
        assert (
            "pid %s: AccessShareLock held by another role (lock-holder-test) "
            "(pg_read_all_stats is needed" % pid
        ) in str(err.value)
    finally:
        conn.rollback()
        conn.close()


def test_show_blocked_ignores_compatible_bystanders(db, empty_table, capsys):
    # A granted ACCESS SHARE does not conflict with a waiting SHARE, so its
    # holder must not be reported as the blocker (the naive pg_locks
    # self-join matched on resource identity alone and named bystanders).
    name = empty_table.search_table
    bystander = raw_connection()
    holder = raw_connection()
    waiter = raw_connection()
    try:
        bpid = bystander.info.backend_pid
        hpid = holder.info.backend_pid
        wpid = waiter.info.backend_pid
        bystander.execute('LOCK TABLE "%s" IN ACCESS SHARE MODE' % name)
        holder.execute('LOCK TABLE "%s" IN ROW EXCLUSIVE MODE' % name)

        def blocked_lock():
            try:
                waiter.execute('LOCK TABLE "%s" IN SHARE MODE' % name)
            except psycopg.Error:
                pass

        blocked = threading.Thread(target=blocked_lock)
        blocked.start()
        try:
            assert wait_until(lambda: any(
                row[0] == wpid and row[2] == hpid for row in db._get_blocked()
            )), "the real blocker never showed up in _get_blocked"
            pairs = [(row[0], row[2]) for row in db._get_blocked()]
            assert (wpid, hpid) in pairs
            assert (wpid, bpid) not in pairs
        finally:
            holder.rollback()
            blocked.join(timeout=10)
    finally:
        bystander.rollback()
        waiter.close()
        holder.close()
        bystander.close()
