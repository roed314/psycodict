# -*- coding: utf-8 -*-
"""
Tests for staged (transactional) uploads: the ``staged`` context manager.

``table.staged()`` copies the search table to a ``_tmp`` suffixed table,
yields a table object pointed at the copy, and on a clean exit swaps the copy
into place with the same rename dance as ``reload`` (keeping the previous
version as ``_old1`` so that ``reload_revert``/``cleanup_from_reload`` apply).
On an exception the copy is dropped and the live table was never touched.

The live table is queried mid-context throughout, always from the same
connection, since the whole point is that readers never see a half-edited
table.
"""
import pytest
from psycopg import DataError, IntegrityError
from psycopg.sql import SQL, Identifier

from psycodict.database import PostgresDatabase
from psycodict.utils import LockError

from conftest import sample_row


def _num_rows(table):
    """
    The number of rows actually stored in the search table.
    """
    return len(list(table.search({}, projection="id")))


def _all_rows(table):
    """
    Every row of the table including its id, ordered by id.
    """
    return sorted(table.search({}, projection=3), key=lambda rec: rec["id"])


def _tmp_leftovers(table):
    """
    All _tmp suffixed postgres tables associated with the search table.
    """
    name = table.search_table
    return [
        t for t in table._all_tablenames()
        if t.startswith(name) and t.endswith("_tmp")
    ]


def _index_names(table, tablename):
    """
    The names of the postgres indexes on ``tablename``.
    """
    return [
        row[0] for row in table._execute(
            SQL("SELECT indexname FROM pg_indexes WHERE tablename = %s"), [tablename]
        )
    ]


##################################################################
# the commit path                                                #
##################################################################


def test_staged_commit_applies_writes_without_touching_live_midway(db, filled_table):
    name = filled_table.search_table
    filled_table.create_index(["label"])
    with filled_table.staged() as staged:
        staged.insert_many([sample_row(i) for i in range(200, 210)])
        staged.update({"n": 5}, {"label": "staged-update"})
        staged.delete({"n": {"$gte": 150, "$lt": 200}})
        # The live table is untouched mid-context, on the same connection.
        assert _num_rows(filled_table) == 200
        assert filled_table.lucky({"n": 5}, projection="label") == "l5"
        assert filled_table.count({"n": {"$gte": 150, "$lt": 200}}) == 50
        assert filled_table.count({"n": {"$gte": 200}}) == 0
        # The staged handle sees the pending state.
        assert staged.lucky({"n": 5}, projection="label") == "staged-update"
        assert staged.count({"n": {"$gte": 200}}) == 10
        assert staged.count({}) == 160
    # After the swap the database hands out a fresh table object, as reload
    # does after its final swap.
    table = db[name]
    assert table is not filled_table
    assert _num_rows(table) == 160
    assert table.lucky({"n": 5}, projection="label") == "staged-update"
    assert table.count({"n": {"$gte": 150, "$lt": 200}}) == 0
    assert table.count({"n": {"$gte": 200}}) == 10
    # Surviving rows keep their ids and inserted rows continue from max_id.
    assert table.lucky({"n": 42}, projection="id") == 42
    assert sorted(table.search({"n": {"$gte": 200}}, projection="id")) == list(range(200, 210))
    assert table.max_id() == 209
    # The primary key and the index recorded in meta_indexes were built on
    # the swapped-in table.
    built = set(table._list_built_indexes())
    assert name + "_pkey" in built
    assert name + "_label" in built
    # The previous version is kept as a reload-style backup and no _tmp
    # tables remain.
    assert table._table_exists(name + "_old1")
    assert _tmp_leftovers(table) == []
    # The swap invalidates statistics rather than refreshing them.
    assert table._stats_valid is False


def test_staged_upsert_and_rewrite(db, filled_table):
    name = filled_table.search_table

    def bump(rec):
        rec["num"] = rec["n"] + 1
        return rec

    with filled_table.staged() as staged:
        new_row, row_id = staged.upsert({"label": "l5"}, {"n": 5000})
        assert new_row is False
        assert row_id == 5
        new_row, row_id = staged.upsert({"label": "brand-new"}, {"n": 6000})
        assert new_row is True
        assert row_id == 200
        staged.rewrite(bump, query={"n": {"$lt": 3}})
        # None of it hit the live table.
        assert filled_table.lucky({"label": "l5"}, projection="n") == 5
        assert filled_table.lucky({"label": "brand-new"}, projection="n") is None
        assert filled_table.lucky({"n": 1}, projection="num") == 17
    table = db[name]
    assert table.lucky({"label": "l5"}, projection="n") == 5000
    assert table.lucky({"label": "brand-new"}, projection="n") == 6000
    assert table.lucky({"n": 1}, projection="num") == 2
    assert _num_rows(table) == 201


def test_staged_on_an_empty_table_inserts_from_id_zero(db, empty_table):
    name = empty_table.search_table
    with empty_table.staged() as staged:
        staged.insert_many([sample_row(i) for i in range(3)])
        assert _num_rows(empty_table) == 0
    table = db[name]
    assert [rec["id"] for rec in _all_rows(table)] == [0, 1, 2]
    assert table.max_id() == 2


def test_staged_with_no_writes_swaps_an_identical_copy(db, filled_table):
    name = filled_table.search_table
    before = _all_rows(filled_table)
    with filled_table.staged():
        pass
    table = db[name]
    assert _all_rows(table) == before
    assert table._table_exists(name + "_old1")


##################################################################
# the exception path                                             #
##################################################################


def test_staged_exception_drops_the_copy_and_preserves_live(db, filled_table):
    name = filled_table.search_table
    before = _all_rows(filled_table)
    with pytest.raises(RuntimeError, match="boom"):
        with filled_table.staged() as staged:
            staged.insert_many([sample_row(777)])
            staged.delete({})
            # The staged tables exist while the context is active.
            assert filled_table._table_exists(name + "_tmp")
            raise RuntimeError("boom")
    assert _all_rows(filled_table) == before
    assert db[name] is filled_table
    # No _tmp leftovers in pg_tables, and no backup was created either.
    assert _tmp_leftovers(filled_table) == []
    for ext in ["", "_counts", "_stats"]:
        assert not filled_table._table_exists(name + ext + "_tmp")
    assert not filled_table._table_exists(name + "_old1")


def test_staged_aborts_cleanly_after_a_failed_write(db, filled_table):
    before = _all_rows(filled_table)
    # A write rejected by validation, before any SQL runs.
    with pytest.raises(ValueError):
        with filled_table.staged() as staged:
            staged.insert_many([{"nosuchcol": 1}])
    assert _all_rows(filled_table) == before
    assert _tmp_leftovers(filled_table) == []
    # A write that fails inside postgres, leaving behind an aborted
    # transaction that the cleanup must clear before it can drop the copy.
    with pytest.raises(DataError):
        with filled_table.staged() as staged:
            staged.insert_many([{"n": "not an integer", "label": "x"}])
    assert _all_rows(filled_table) == before
    assert _tmp_leftovers(filled_table) == []


##################################################################
# the revert path                                                #
##################################################################


def test_staged_swap_can_be_reverted_and_reapplied(db, filled_table):
    name = filled_table.search_table
    with filled_table.staged() as staged:
        staged.delete({"n": {"$gte": 100}})
    table = db[name]
    assert _num_rows(table) == 100
    # The reload undo machinery applies to staged swaps unchanged.
    table.reload_revert()
    assert _num_rows(db[name]) == 200
    db[name].reload_revert()
    assert _num_rows(db[name]) == 100


def test_cleanup_from_reload_drops_the_staged_backup(db, filled_table):
    name = filled_table.search_table
    with filled_table.staged() as staged:
        staged.delete({"n": 0})
    table = db[name]
    assert table._table_exists(name + "_old1")
    table.cleanup_from_reload()
    for ext in ["", "_counts", "_stats"]:
        assert not table._table_exists(name + ext + "_old1")
    assert _num_rows(db[name]) == 199


##################################################################
# concurrent staging                                             #
##################################################################


def test_concurrent_staged_contexts_fail_fast_at_enter(db, filled_table):
    name = filled_table.search_table
    with filled_table.staged() as staged:
        staged.update({"n": 0}, {"label": "first"})
        with pytest.raises(ValueError, match="already exists"):
            with filled_table.staged():
                pass
        # The failed attempt did not disturb the active staging.
        assert filled_table._table_exists(name + "_tmp")
        assert staged.lucky({"n": 0}, projection="label") == "first"
    assert db[name].lucky({"n": 0}, projection="label") == "first"


def test_staged_leftover_tmp_is_reported_and_drop_tmp_recovers(db, filled_table):
    name = filled_table.search_table
    # Simulate a staging interrupted by a crash after its copy committed.
    filled_table._clone(name, name + "_tmp")
    with pytest.raises(ValueError, match="drop_tmp"):
        with filled_table.staged():
            pass
    filled_table.drop_tmp()
    with filled_table.staged() as staged:
        staged.update({"n": 0}, {"label": "recovered"})
    assert db[name].lucky({"n": 0}, projection="label") == "recovered"


##################################################################
# concurrent writes to the live table                            #
##################################################################


def test_live_writes_blocked_while_staged(db, config, filled_table):
    name = filled_table.search_table
    # A separate database connection, as a concurrent uploader would have.
    other = PostgresDatabase(config=config)
    try:
        other_table = other[name]
        with pytest.raises(RuntimeError, match="boom"):
            with filled_table.staged() as staged:
                staged.insert_many([sample_row(200)])
                # psycodict writes to the live table are refused, from the
                # staging connection and from any other, so that they cannot
                # be silently discarded by the swap.
                with pytest.raises(LockError, match="staged"):
                    filled_table.update({"n": 0}, {"label": "lost"})
                with pytest.raises(LockError, match="drop_tmp"):
                    other_table.insert_many([sample_row(300)])
                # Reads on the live table are unaffected.
                assert filled_table.lucky({"n": 0}, projection="label") == "l0"
                raise RuntimeError("boom")
        # Once the context is aborted the copy is gone and writes work again.
        other_table.insert_many([sample_row(300)])
        assert filled_table.lucky({"n": 300}, projection="id") == 200
        assert filled_table.lucky({"n": 0}, projection="label") == "l0"
    finally:
        other.conn.close()


def test_raw_sql_drift_aborts_the_swap(db, config, filled_table):
    name = filled_table.search_table
    other = PostgresDatabase(config=config)
    try:
        with pytest.raises(RuntimeError, match="changed during staging"):
            with filled_table.staged() as staged:
                staged.update({"n": 1}, {"label": "staged-edit"})
                # A raw insert from another connection slips past the guard
                # in _check_locks; the commit-time check refuses the swap.
                other._execute(
                    SQL("INSERT INTO {0} (id, n, label) VALUES (%s, %s, %s)").format(Identifier(name)),
                    [200, 200, "raw"],
                )
        # The live table is intact, including the raw row, and nothing was
        # swapped in.
        assert _num_rows(filled_table) == 201
        assert filled_table.lucky({"n": 1}, projection="label") == "l1"
        assert filled_table.lucky({"n": 200}, projection="label") == "raw"
        assert db[name] is filled_table
        # The staged work is kept for repair, as after a failed swap;
        # drop_tmp discards it.
        for ext in ["", "_counts", "_stats"]:
            assert filled_table._table_exists(name + ext + "_tmp")
        filled_table.drop_tmp()
        assert _tmp_leftovers(filled_table) == []
    finally:
        other.conn.close()


def test_drift_error_explains_both_drop_and_force_swap(db, config, filled_table):
    name = filled_table.search_table
    other = PostgresDatabase(config=config)
    try:
        with pytest.raises(RuntimeError) as excinfo:
            with filled_table.staged() as staged:
                staged.update({"n": 1}, {"label": "staged-edit"})
                other._execute(
                    SQL("INSERT INTO {0} (id, n, label) VALUES (%s, %s, %s)").format(Identifier(name)),
                    [200, 200, "raw"],
                )
        msg = str(excinfo.value)
        # Both ways forward are spelled out: discard, or force the swap.
        assert "drop_tmp()" in msg
        assert "staged_force_swap()" in msg
        filled_table.drop_tmp()
    finally:
        other.conn.close()


def test_staged_force_swap_adopts_and_finalizes_the_staged_copy(db, config, filled_table):
    # staged_force_swap (the recovery named in the drift error) swaps the
    # staged copy in with the same finalization as a clean commit: rebuilt
    # main-table and counts indexes, invalidated stats, and the order flag
    # conservatively broken.  (The two-command restore_indexes/
    # reload_final_swap recipe it replaces skipped all of that: the refused
    # commit's transaction rolled back its index builds and never reached
    # _break_stats/_break_order.)
    from psycodict.table import _counts_indexes

    name = filled_table.search_table
    # A real meta index, so the swap has something meaningful to restore.
    filled_table.create_index(["n"])
    live_indexes_before = set(_index_names(filled_table, name))
    # The fixture's insert_many already broke both flags on the live table;
    # reset them to the healthy state so that what this test detects is the
    # swap's own invalidation.
    filled_table._execute(
        SQL("UPDATE meta_tables SET stats_valid = true, out_of_order = false WHERE name = %s"),
        [name],
    )
    filled_table._stats_valid = True
    filled_table._out_of_order = False
    other = PostgresDatabase(config=config)
    try:
        with pytest.raises(RuntimeError, match="staged_force_swap"):
            with filled_table.staged() as staged:
                # insert_many on a staged handle skips resorting, so the copy
                # is out of id order and the live table must be flagged
                staged.insert_many([sample_row(200)])
                staged.update({"n": 1}, {"label": "staged-edit"})
                other._execute(
                    SQL("INSERT INTO {0} (id, n, label) VALUES (%s, %s, %s)").format(Identifier(name)),
                    [201, 201, "raw"],
                )
        # The refusal rolled its transaction back without touching the flags;
        # breaking them is the recovery's job.
        assert filled_table._stats_valid is True
        filled_table.staged_force_swap()
        live = db[name]
        # The staged writes won and the concurrent raw row was discarded.
        assert live.lucky({"n": 1}, projection="label") == "staged-edit"
        assert live.lucky({"n": 200}, projection="label") == "l200"
        assert live.lucky({"n": 201}, projection="label") is None
        assert _num_rows(live) == 201
        # The main-table indexes were rebuilt (the refused commit rolled its
        # builds back), without the staging-only label index riding along.
        assert live_indexes_before <= set(_index_names(live, name))
        assert not any("staged_label" in idx for idx in _index_names(live, name))
        # The counts table kept its standard indexes: the staged clone is
        # built by a bare LIKE, so they only exist if the swap rebuilt them.
        counts_indexes = set(_index_names(live, name + "_counts"))
        for index in _counts_indexes:
            assert index["name"].format(name + "_counts") in counts_indexes
        # The swapped-in stats tables are empty clones and the copy's id
        # order is unknown, so both flags must be broken, as a clean commit
        # would have done.
        assert live._stats_valid is False
        assert live._out_of_order is True
        live.cleanup_from_reload()
        assert _tmp_leftovers(live) == []
    finally:
        other.conn.close()


def test_staged_force_swap_requires_the_staged_tables(filled_table):
    # With nothing staged there is nothing to adopt.
    with pytest.raises(ValueError, match="missing"):
        filled_table.staged_force_swap()


def test_staged_copy_has_a_label_index_for_lookups(db, filled_table):
    name = filled_table.search_table
    with filled_table.staged() as staged:
        # The copy carries a plain index on the label column (not just the
        # pkey), so label-keyed staged writes are index scans.
        staged_idxs = _index_names(filled_table, name + "_tmp")
        assert sum("staged_label" in idx for idx in staged_idxs) == 1
        staged.update({"label": "l5"}, {"num": 12345})
    # The staging index is not one of the real indexes, so it must not survive
    # the swap into the live table.
    assert not any("staged_label" in idx for idx in _index_names(db[name], name))


##################################################################
# sort order and id integrity after the swap                     #
##################################################################


def test_staged_swap_preserves_default_sort_and_id_invariants(db, filled_table):
    name = filled_table.search_table
    with filled_table.staged() as staged:
        staged.insert_many([sample_row(i) for i in range(200, 205)])
    table = db[name]
    # Search with the default sort (["n"]) works on the swapped-in table.
    ns = list(table.search({}, projection="n"))
    assert ns == sorted(ns)
    assert ns == list(range(205))
    assert table.min_id() == 0
    assert table.max_id() == 204
    # Later writes continue from the swapped-in ids.
    new_row, row_id = table.upsert({"label": "after-swap"}, {"n": 999})
    assert new_row is True
    assert row_id == 205


##################################################################
# constraints                                                    #
##################################################################


def test_staged_swap_restores_constraints(db, filled_table):
    name = filled_table.search_table
    filled_table.create_constraint(["label"], "unique")
    with filled_table.staged() as staged:
        staged.insert_many([sample_row(200)])
    table = db[name]
    assert name + "_c_label" in table._list_built_constraints()
    # The restored constraint is enforced on the swapped-in table.
    with pytest.raises(IntegrityError):
        table.insert_many([dict(sample_row(300), label="l5")])
    assert _num_rows(table) == 201


def test_staged_constraint_violation_fails_the_swap_and_keeps_the_copy(db, filled_table):
    name = filled_table.search_table
    filled_table.create_constraint(["label"], "unique")
    before = _all_rows(filled_table)
    # The copy carries no constraints during staging, so the duplicate is
    # only caught when the constraint is rebuilt at swap time -- at which
    # point it stops the swap instead of corrupting the live table.
    with pytest.raises(IntegrityError):
        with filled_table.staged() as staged:
            staged.insert_many([dict(sample_row(200), label="l5")])
    assert _all_rows(filled_table) == before
    assert db[name] is filled_table
    # The staged work is kept for repair, as after a failed reload; drop_tmp
    # discards it.
    assert filled_table._table_exists(name + "_tmp")
    filled_table.drop_tmp()
    assert _tmp_leftovers(filled_table) == []


##################################################################
# schema changes are out of scope inside staging                 #
##################################################################


def test_staged_blocks_schema_changes(db, filled_table):
    name = filled_table.search_table
    with filled_table.staged() as staged:
        for blocked in [
            lambda: staged.add_column("extra_note", "text"),
            lambda: staged.drop_column("num", force=True),
            lambda: staged.create_index(["label"]),
            lambda: staged.set_sort(["label"]),
            lambda: staged.reload("nofile"),
            lambda: staged.reload_revert(),
            lambda: staged.resort(force=True),
            lambda: staged.staged(),
            lambda: staged.staged_force_swap(),
        ]:
            with pytest.raises(ValueError, match="not supported on a staged table"):
                blocked()
        with pytest.raises(ValueError, match="in place"):
            staged.update_from_file("nofile", inplace=False)
    # The failed calls did not poison the context: the swap still happens.
    assert _num_rows(db[name]) == 200
    assert "extra_note" not in db[name].search_cols


def _has_pkey(db, tablename):
    cur = db._execute(
        SQL("SELECT COUNT(*) FROM pg_constraint WHERE conrelid = %s::regclass AND contype = 'p'"),
        [tablename],
    )
    return cur.fetchone()[0] == 1


def test_staged_blocks_pkey_and_meta_tampering(db, filled_table):
    name = filled_table.search_table
    with filled_table.staged() as staged:
        # The commit only rebuilds what meta_indexes and meta_constraints
        # record, which does not include the primary key, so a drop_pkeys
        # here would strip it from the swapped-in table for good; and the
        # meta reload/revert methods would write meta_* rows keyed on the
        # scratch name.
        for blocked in [
            lambda: staged.drop_pkeys(),
            lambda: staged.restore_pkeys(),
            lambda: staged.reload_meta("nofile"),
            lambda: staged.reload_indexes("nofile"),
            lambda: staged.reload_constraints("nofile"),
            lambda: staged.revert_meta(),
            lambda: staged.revert_indexes(),
            lambda: staged.revert_constraints(),
        ]:
            with pytest.raises(ValueError, match="not supported on a staged table"):
                blocked()
        staged.insert_many([sample_row(200)])
    # The swapped-in live table still has its primary key.
    table = db[name]
    assert _num_rows(table) == 201
    assert _has_pkey(db, name)
    assert name + "_pkey" in table._list_built_indexes()


def test_staged_bulk_insert_over_reindex_threshold_keeps_pkey(db, filled_table):
    # More than 1000 rows makes insert_many default to dropping the primary
    # key around the insert and rebuilding it afterward; on the staged
    # handle that pair is blocked, so the handle forces reindex off and the
    # key must survive to the swap.
    name = filled_table.search_table
    with filled_table.staged() as staged:
        staged.insert_many([sample_row(i) for i in range(200, 1401)])
    table = db[name]
    assert _num_rows(table) == 1401
    assert table.max_id() == 1400
    assert _has_pkey(db, name)


##################################################################
# per-column storage settings survive the swap                   #
##################################################################


def test_staged_swap_preserves_column_storage(db, filled_table):
    name = filled_table.search_table
    version = int(db._execute(
        SQL("SELECT current_setting('server_version_num')")
    ).fetchone()[0])
    db._execute(SQL("ALTER TABLE {0} ALTER COLUMN label SET STORAGE EXTERNAL").format(Identifier(name)))
    if version >= 140000:
        db._execute(SQL("ALTER TABLE {0} ALTER COLUMN label SET COMPRESSION pglz").format(Identifier(name)))

    def att(prop):
        cur = db._execute(
            SQL("SELECT {0} FROM pg_attribute WHERE attrelid = %s::regclass AND attname = %s").format(Identifier(prop)),
            [name, "label"],
        )
        return cur.fetchone()[0]

    with filled_table.staged() as staged:
        staged.update({"n": 0}, {"label": "stored"})
    # The swapped-in table is the staged clone, so a bare CREATE TABLE LIKE
    # would have silently reset these to the defaults.
    assert att("attstorage") == "e"
    if version >= 140000:
        assert att("attcompression") == "p"
    assert db[name].lucky({"n": 0}, projection="label") == "stored"


##################################################################
# order bookkeeping across the swap                              #
##################################################################


def _flags(table):
    """
    ``out_of_order`` as meta_tables records it for the live table.
    """
    cur = table._execute(
        SQL("SELECT out_of_order FROM meta_tables WHERE name = %s"), [table.search_table]
    )
    return cur.fetchone()[0]


@pytest.fixture
def staged_ordered(table_factory):
    """
    An ordered table of 20 rows sorted by n, ready to be staged.
    """
    table = table_factory(sort=["n"])
    table.insert_many([sample_row(i) for i in range(20)])
    table.resort()
    assert _flags(table) is False
    return table


def test_staged_rewrite_of_a_sort_key_lands_out_of_order(db, staged_ordered):
    """
    A staged write is deliberately not allowed to rebuild in sort order, so
    whatever it did to the sort keys has to reach the live table as
    out_of_order.  The staged wrapper drops the rewrite's resort request; when
    that request was also the only record that a sort column had moved, the
    replacement went live claiming ORDER BY id still matched the sort.
    """
    name = staged_ordered.search_table

    def reverse_n(rec):
        rec["n"] = 1000 - rec["n"]
        return rec

    with staged_ordered.staged() as staged:
        staged.rewrite(reverse_n)

    live = db[name]
    assert live._out_of_order is True
    assert _flags(live) is True
    # And the claim is true: ids no longer follow the sort.
    ns = list(live.search({}, projection="n", sort=[["id", 1]]))
    assert ns != sorted(ns)


def test_staged_rewrite_of_a_sort_key_is_seen_by_the_audit(db, staged_ordered):
    """
    The audit is the ground truth the flag is checked against: it must report
    the same broken ordering, and report OK again once resort() has rebuilt.
    """
    from test_id_order_audit import audit

    name = staged_ordered.search_table

    def reverse_n(rec):
        rec["n"] = 1000 - rec["n"]
        return rec

    with staged_ordered.staged() as staged:
        staged.rewrite(reverse_n)

    assert audit.audit_table(db, name)[0] == "MISMATCH"
    db[name].resort()
    assert audit.audit_table(db, name)[0] == "OK"
    assert _flags(db[name]) is False


def test_staged_update_from_file_records_the_broken_order(db, staged_ordered, tmp_path):
    """
    An explicit resort=True on a staged update still does not rebuild inside
    the staged context, but it must not lose the fact that the file moves a
    sort column either.
    """
    name = staged_ordered.search_table
    dump = tmp_path / "u.txt"
    with open(dump, "w") as F:
        F.write("label|n\ntext|integer\n\nl5|9999\n")

    with staged_ordered.staged() as staged:
        staged.update_from_file(str(dump), resort=True)
        # The staged copy was edited in place, not rebuilt: no renumbering.
        assert staged._out_of_order is True

    assert _flags(db[name]) is True
    assert db[name].lucky({"label": "l5"}, projection="n") == 9999


def test_staged_write_leaves_untouched_sort_columns_alone(db, staged_ordered, tmp_path):
    """
    Staging does not break the order flag by itself; only a write that could
    have moved a sort key does.
    """
    name = staged_ordered.search_table
    dump = tmp_path / "u.txt"
    with open(dump, "w") as F:
        F.write("label|data\ntext|jsonb\n\nl5|{\"a\": 1}\n")

    with staged_ordered.staged() as staged:
        staged.update_from_file(str(dump))

    assert _flags(db[name]) is False
