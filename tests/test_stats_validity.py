# -*- coding: utf-8 -*-
"""
``stats_valid`` means what it says: no cached answer survives it being false.

Before this, write paths cleared the flag but read paths ignored it, so a
count cached before a ``restat=False`` write kept being served afterwards.
These tests pin the whole contract -- which lookups are gated, which are
deliberately not, when the flag is cleared and restored, and that all of it is
decided by the database rather than by a Boolean on a Python object, which is
what makes it hold across processes and across a rollback.
"""
import threading
import time

import pytest

from psycopg.sql import SQL, Identifier, Literal

from conftest import sample_row
from psycodict.utils import DelayCommit

# Long enough that a loaded machine does not fail the concurrency tests
# spuriously, short enough that a genuine hang is reported rather than waited
# out.
TIMEOUT = 30

# Of sample_row(0), ..., sample_row(199), the rows with flag = True are those
# with i % 3 == 0.
NFLAGGED = len([i for i in range(200) if i % 3 == 0])  # 67


@pytest.fixture
def cached_table(table_factory):
    """
    A saving table with statistics computed and recorded, and the flag true.
    """
    table = table_factory()
    table.insert_many([sample_row(i) for i in range(200)])
    table.stats.saving = True
    table.stats.refresh_stats()
    return table


@pytest.fixture
def other_handle(config):
    """
    A second ``PostgresDatabase``, on its own connection.

    The point of most of what follows: a deployment runs several webserver
    processes, each holding its own table objects, and an invalidation from
    one of them has to be visible to the others.  A fixture rather than a
    second cursor because the object-level caching is what is under test.
    """
    from psycodict.database import PostgresDatabase

    other = PostgresDatabase(config=config)
    yield other
    other.conn.close()


def twin(table, other_handle):
    """
    The same search table, as seen by a second database handle.

    Its ``_stats_valid`` and ``total`` are read when this object is built and
    then left alone, exactly like those of a table object held by another
    webserver process.
    """
    other_handle.refresh_tables()
    return other_handle[table.search_table]


def stats_valid_in_meta(table):
    """
    The flag as stored, rather than as cached on the Python object.
    """
    cur = table._execute(
        SQL("SELECT stats_valid FROM meta_tables WHERE name = %s"),
        [table.search_table],
    )
    return cur.fetchone()[0]


# ---------------------------------------------------------------------------
# every gated lookup reports a miss while the flag is false
# ---------------------------------------------------------------------------

def test_a_stale_count_is_not_served_after_an_unrestatted_write(cached_table):
    """
    The case from the review: cache a nonempty query, change the rows it
    matches without refreshing, and the old number kept coming back.
    """
    query = {"flag": True}
    before = cached_table.stats.count(query, record=True)
    assert cached_table.stats.quick_count(query) == before

    cached_table.update(query, {"flag": False}, restat=False)
    assert not cached_table._stats_valid

    # the cached row is still physically there ...
    cur = cached_table._execute(
        SQL("SELECT count FROM {0} WHERE cols = %s").format(
            Identifier(cached_table.stats.counts)
        ),
        [cached_table.stats._split_dict(query)[0]],
    )
    assert cur.rowcount

    # ... but it is not an answer any more, and count() computes the truth
    assert cached_table.stats.quick_count(query) is None
    assert cached_table.stats.count(query) == 0


def test_quick_count_distinct_is_gated(cached_table):
    cols = ["flag"]
    cached_table.stats._slow_count_distinct(cols, record=True)
    assert cached_table.stats.quick_count_distinct(cols) is not None
    cached_table._break_stats()
    assert cached_table.stats.quick_count_distinct(cols) is None


def test_quick_statistic_is_gated(cached_table):
    from psycodict.encoding import Json

    assert cached_table.stats.max("n") == 199
    ccols, cvals = Json([]), Json([])
    assert cached_table.stats._quick_statistic("n", ccols, cvals, "max") is not None
    cached_table._break_stats()
    assert cached_table.stats._quick_statistic("n", ccols, cvals, "max") is None
    # and the public method still returns the right answer, the slow way
    assert cached_table.stats.max("n") == 199


def test_the_recompute_predicates_are_not_gated(cached_table):
    """
    _has_stats and _has_numstats answer "is this recorded", which is what
    add_stats and column_counts use to decide whether to compute.  Gating them
    makes those recompute the whole family on every call and never converge,
    because only refresh_stats restores the flag: measured on the LMFDB, that
    turned a four-minute downstream suite into one still running after
    forty-five.  They stay ungated, and the staleness that leaves is recorded
    in the test below.
    """
    from psycodict.encoding import Json

    cached_table.stats.add_stats(["flag"])
    cached_table.stats.add_numstats("num", ["flag"])
    jcols, empty = Json(["flag"]), Json([])
    assert cached_table.stats._has_stats(jcols, empty, empty, None)
    assert cached_table.stats._has_numstats(Json(["num"]), Json(["flag"]), empty, None)

    cached_table._break_stats()
    assert cached_table.stats._has_stats(jcols, empty, empty, None)
    assert cached_table.stats._has_numstats(Json(["num"]), Json(["flag"]), empty, None)


@pytest.mark.xfail(
    reason="column_counts can still report a value recorded before an "
           "unrefreshed write; closing this needs freshness per statistic "
           "rather than one flag per table",
    strict=True,
)
def test_column_counts_can_still_be_stale(cached_table):
    """
    The gap left by the paragraph above, pinned so that it is a known quantity
    rather than a surprise, and so that a future per-statistic freshness change
    turns this green.
    """
    cached_table.stats.add_stats(["flag"])
    flagged = cached_table.stats.column_counts("flag")[True]
    assert flagged > 0
    cached_table.update({"flag": True}, {"flag": False}, restat=False)
    assert cached_table.stats.column_counts("flag").get(True, 0) == 0


def test_null_counts_is_not_gated(cached_table):
    """
    A miss here costs one full count per search column, not one bounded query,
    so null_counts reads what is recorded like the other bulk paths.  This is
    the call LMFDB's results_complete makes for every query it checks, and
    gating it is what took the downstream suite past forty-five minutes.
    """
    cached_table.stats.refresh_null_counts()
    before = cached_table.stats.null_counts()
    cached_table._break_stats()
    assert cached_table.stats.null_counts() == before


# ---------------------------------------------------------------------------
# what is deliberately not gated
# ---------------------------------------------------------------------------

def test_the_empty_query_total_survives_invalidation(cached_table):
    """
    total is maintained on every write, so it is exact regardless of the flag;
    gating it would make count() do a full scan after every insert.
    """
    cached_table.insert_many([sample_row(1000)], restat=False)
    assert not cached_table._stats_valid
    assert cached_table.stats.quick_count({}) == 201
    assert cached_table.count() == 201


def test_status_still_reports_what_the_cache_holds(cached_table):
    """
    refresh_stats learns which statistics to recompute from _status, so gating
    it would make an invalid table forget what it is supposed to have.
    """
    cached_table.stats.add_stats(["flag"])
    before = cached_table.stats._status()
    cached_table._break_stats()
    assert cached_table.stats._status() == before


def test_a_suffixed_table_is_not_gated_by_the_live_flag(cached_table):
    """
    A _tmp copy carries its own caches; stats_valid describes the live table.
    """
    table = cached_table
    assert table.stats.count({"flag": True}, record=True) > 0
    tmp = table.search_table + "_tmp"
    table._db._execute(
        SQL("CREATE TABLE {0} AS TABLE {1}").format(
            Identifier(tmp), Identifier(table.search_table)
        )
    )
    table._db._execute(
        SQL("CREATE TABLE {0} AS TABLE {1}").format(
            Identifier(table.stats.counts + "_tmp"), Identifier(table.stats.counts)
        )
    )
    try:
        table._break_stats()
        assert table.stats.quick_count({"flag": True}) is None
        assert table.stats.quick_count({"flag": True}, suffix="_tmp") is not None
    finally:
        for name in (tmp, table.stats.counts + "_tmp"):
            table._db._execute(SQL("DROP TABLE IF EXISTS {0}").format(Identifier(name)))


# ---------------------------------------------------------------------------
# restoring the flag
# ---------------------------------------------------------------------------

def test_refresh_stats_restores_the_flag_and_the_cache(cached_table):
    cached_table.update({"flag": True}, {"flag": False}, restat=False)
    assert not cached_table._stats_valid
    assert stats_valid_in_meta(cached_table) is False

    cached_table.stats.refresh_stats()
    assert cached_table._stats_valid
    assert stats_valid_in_meta(cached_table) is True
    assert cached_table.stats.count({"flag": False}, record=True) == 200
    assert cached_table.stats.quick_count({"flag": False}) == 200


def test_a_failed_refresh_leaves_the_table_invalid(cached_table, monkeypatch):
    """
    The flag is set inside the refresh transaction, so a failure part-way
    cannot leave a table claiming a cache it does not have.
    """
    cached_table._break_stats()

    def boom(*args, **kwargs):
        raise RuntimeError("refresh blew up")

    monkeypatch.setattr(cached_table.stats, "refresh_null_counts", boom)
    with pytest.raises(RuntimeError):
        cached_table.stats.refresh_stats()
    cached_table._db.conn.rollback()

    cached_table._refresh()
    assert not cached_table._stats_valid
    assert stats_valid_in_meta(cached_table) is False


def test_refreshing_a_tmp_copy_does_not_validate_the_live_table(cached_table):
    table = cached_table
    for base in (table.search_table, table.stats.counts, table.stats.stats):
        table._db._execute(
            SQL("CREATE TABLE {0} AS TABLE {1}").format(
                Identifier(base + "_tmp"), Identifier(base)
            )
        )
    try:
        table._break_stats()
        table.stats.refresh_stats(suffix="_tmp")
        assert not table._stats_valid
        assert stats_valid_in_meta(table) is False
    finally:
        for base in (table.search_table, table.stats.counts, table.stats.stats):
            table._db._execute(
                SQL("DROP TABLE IF EXISTS {0}").format(Identifier(base + "_tmp"))
            )


# ---------------------------------------------------------------------------
# planner statistics
# ---------------------------------------------------------------------------

def analyzed(table, name=None):
    """
    Whether PostgreSQL holds planner statistics for a relation.
    """
    cur = table._execute(
        SQL(
            "SELECT c.reltuples >= 0 AND s.last_analyze IS NOT NULL "
            "OR s.last_analyze IS NOT NULL "
            "FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "LEFT JOIN pg_stat_all_tables s ON s.relid = c.oid "
            "WHERE n.nspname = current_schema() AND c.relname = %s"
        ),
        [name or table.search_table],
    )
    row = cur.fetchone()
    return bool(row and row[0])


def test_a_reload_analyzes_before_the_swap(cached_table, tmp_path):
    """
    A bulk-loaded relation has no planner statistics until autovacuum reaches
    it, and a rename carries the catalog entry along, so the _tmp copy is
    analyzed while it is still _tmp.
    """
    searchfile = tmp_path / "data.txt"
    cached_table.copy_to(str(searchfile))

    seen = []
    original = type(cached_table)._analyze

    def record(self, tables, suffix=""):
        seen.append((list(tables), suffix))
        return original(self, tables, suffix)

    type(cached_table)._analyze = record
    try:
        cached_table.reload(str(searchfile))
    finally:
        type(cached_table)._analyze = original

    assert seen, "the reload did not analyze anything"
    tables, suffix = seen[0]
    assert suffix == "_tmp"
    assert cached_table.search_table in tables
    assert analyzed(cached_table)


def test_copy_from_analyzes_the_live_table(cached_table, table_factory, tmp_path):
    searchfile = tmp_path / "more.txt"
    cached_table.copy_to(str(searchfile))
    target = table_factory()

    seen = []
    original = type(target)._analyze

    def record(self, tables, suffix=""):
        seen.append((list(tables), suffix))
        return original(self, tables, suffix)

    type(target)._analyze = record
    try:
        target.copy_from(str(searchfile), restat=False)
    finally:
        type(target)._analyze = original

    assert seen == [([target.search_table], "")]
    assert target.count() == 200


# ---------------------------------------------------------------------------
# no changed-data path keeps a cached answer by forgetting the flag
#
# The whole gate above is worth nothing if a write changes rows, does not
# refresh the caches, and leaves stats_valid true: the cached rows are then
# still served as answers.  These check the flag, the cache and the truth.
# ---------------------------------------------------------------------------

QUERY = {"flag": True}


@pytest.fixture
def counted(cached_table):
    """
    ``cached_table`` with a nonempty-query count actually recorded and served.
    """
    before = cached_table.stats.count(QUERY, record=True)
    assert before == 67
    assert cached_table.stats.quick_count(QUERY) == before
    assert stats_valid_in_meta(cached_table) is True
    return cached_table


def assert_invalidated(table, expected):
    """
    The flag is false, no cached answer is served, and the truth is available.
    """
    assert table._stats_valid is False
    assert stats_valid_in_meta(table) is False
    assert table.stats.quick_count(QUERY) is None
    assert table.count(QUERY) == expected


def _flag_flip_file(table, tmp_path, name="u.txt"):
    """
    An update file clearing ``flag`` on the rows the cached query counts.
    """
    labels = [
        rec["label"]
        for rec in table.search(QUERY, projection=["label"])
    ]
    path = tmp_path / name
    with open(path, "w") as F:
        F.write("label|flag\ntext|boolean\n\n")
        for label in labels:
            F.write("%s|f\n" % label)
    return str(path)


def test_inplace_update_from_file_without_restat_invalidates(counted, tmp_path):
    counted.update_from_file(
        _flag_flip_file(counted, tmp_path), inplace=True, restat=False
    )
    assert_invalidated(counted, 0)


def test_replacement_update_from_file_without_restat_invalidates(db, counted, tmp_path):
    name = counted.search_table
    counted.update_from_file(_flag_flip_file(counted, tmp_path), restat=False)
    assert_invalidated(db[name], 0)


def test_rewrite_without_restat_clears_the_flag(db, counted):
    name = counted.search_table

    def clear_flag(rec):
        rec["flag"] = False
        return rec

    counted.rewrite(clear_flag, restat=False)
    assert_invalidated(db[name], 0)


def test_inplace_rewrite_without_restat_invalidates(counted):
    def clear_flag(rec):
        rec["flag"] = False
        return rec

    counted.rewrite(clear_flag, inplace=True, restat=False)
    assert_invalidated(counted, 0)


def test_reload_without_matching_caches_invalidates(db, counted, tmp_path):
    """
    A reload with no counts/stats files swaps changed search data in beside
    companions it merely cloned; with restat off nothing rebuilds them.
    """
    name = counted.search_table
    searchfile = tmp_path / "data.txt"
    counted.copy_to(str(searchfile), include_id=False)
    # a file whose rows differ from the cached ones
    text = open(searchfile).read().replace("|t|", "|f|")
    with open(searchfile, "w") as F:
        F.write(text)

    counted.reload(str(searchfile), restat=False)
    assert_invalidated(db[name], 0)


def test_a_metafile_cannot_vouch_for_caches_the_reload_did_not_build(db, counted, tmp_path):
    """
    meta_tables is replaced wholesale by the metafile, stats_valid included.
    That flag describes the database the file came from; it must not be
    installed over caches this reload never rebuilt.
    """
    name = counted.search_table
    searchfile = tmp_path / "data.txt"
    metafile = tmp_path / "meta.txt"
    counted.copy_to(str(searchfile), include_id=False, metafile=str(metafile))
    assert "|t|" in open(metafile).read()  # the file asserts stats_valid

    text = open(searchfile).read().replace("|t|", "|f|")
    with open(searchfile, "w") as F:
        F.write(text)
    counted.reload(str(searchfile), metafile=str(metafile), restat=False)

    assert_invalidated(db[name], 0)


def test_a_reload_carrying_its_own_caches_stays_valid(db, counted, tmp_path):
    """
    The other half of the rule: an export that supplies counts and stats
    alongside the search file installed caches built for exactly that data,
    so the table is entitled to go on serving them.
    """
    name = counted.search_table
    searchfile = tmp_path / "data.txt"
    countsfile = tmp_path / "counts.txt"
    statsfile = tmp_path / "stats.txt"
    counted.copy_to(str(searchfile), countsfile=str(countsfile), statsfile=str(statsfile))

    counted.reload(str(searchfile), countsfile=str(countsfile), statsfile=str(statsfile))

    table = db[name]
    assert table._stats_valid is True
    assert stats_valid_in_meta(table) is True
    assert table.stats.quick_count(QUERY) == 67


def test_a_refreshing_replacement_restores_validity(db, counted, tmp_path):
    """
    And a replacement that does recompute its caches ends valid, serving the
    new answer rather than the old one.
    """
    name = counted.search_table
    counted.update_from_file(_flag_flip_file(counted, tmp_path), restat=True)

    table = db[name]
    assert table._stats_valid is True
    assert stats_valid_in_meta(table) is True
    assert table.count(QUERY) == 0


def test_a_failed_swap_does_not_leave_validity_behind(counted, tmp_path, monkeypatch):
    """
    The flag moves in the same transaction as the swap, so a swap that fails
    leaves the table exactly as it was -- still valid, still holding the data
    the caches describe.
    """
    name = counted.search_table
    searchfile = tmp_path / "data.txt"
    counted.copy_to(str(searchfile), include_id=False)

    def boom(*args, **kwargs):
        raise RuntimeError("swap blew up")

    monkeypatch.setattr(type(counted), "_swap_in_tmp", boom)
    with pytest.raises(RuntimeError):
        counted.reload(str(searchfile), restat=False)
    counted._db.conn.rollback()
    counted.drop_tmp()

    counted._refresh()
    assert counted._stats_valid is True
    assert stats_valid_in_meta(counted) is True
    assert counted.stats.quick_count(QUERY) == 67
    assert counted.search_table == name


def test_resort_of_a_non_saving_table_ends_invalid(db, table_factory):
    """
    ``resort()`` renumbers the rows, so a cached count of a query on ``id``
    is wrong afterwards, and the replacement path rebuilds the caches only
    with ``saving`` on.  Documented in ``resort``'s docstring: refresh
    afterwards.
    """
    table = table_factory(sort=["n"])
    table.insert_many([sample_row(i) for i in [3, 1, 2, 0]])
    assert table.stats.saving is False
    name = table.search_table
    table._execute(
        SQL("UPDATE meta_tables SET stats_valid = true WHERE name = %s"), [name]
    )
    table._db.conn.commit()
    table._refresh()

    table.resort()
    assert stats_valid_in_meta(db[name]) is False


def test_resort_of_a_saving_table_stays_valid(db, counted):
    """
    With saving on, the resort rebuilds the counts against the renumbered
    rows, so the table is entitled to go on serving cached answers.  (The
    rebuild recomputes the recorded statistics families; a one-off count
    recorded by hand beforehand is not among them and is not restored.)
    """
    name = counted.search_table
    # sample_row(1000) has flag False, so the cached query still counts 67;
    # the insert is here to break the order and give resort() work to do.
    counted.insert_many([sample_row(1000)], restat=False)
    counted.stats.refresh_stats()
    counted.resort()

    # The swap installs a fresh table object, and `saving` lives on the
    # object rather than in meta_tables, so turn it back on to record.
    table = db[name]
    table.stats.saving = True
    assert table._stats_valid is True
    assert stats_valid_in_meta(table) is True
    assert table.stats.count(QUERY, record=True) == 67
    assert table.stats.quick_count(QUERY) == 67


def test_cache_files_are_not_trusted_when_they_are_not_loaded(db, counted, tmp_path):
    """
    Only a table with ``saving`` on loads its counts and stats companions, so
    on one without it both files are accepted and quietly ignored: the live
    caches stay exactly as they were, describing the data being replaced.
    Reading freshness off the filenames alone therefore marked caches for the
    old rows as agreeing with the new ones.
    """
    name = counted.search_table
    searchfile = tmp_path / "data.txt"
    countsfile = tmp_path / "counts.txt"
    statsfile = tmp_path / "stats.txt"
    counted.copy_to(
        str(searchfile), countsfile=str(countsfile), statsfile=str(statsfile)
    )
    # Keep the header (through its blank line) and five rows, so the cached
    # 67 is no longer the answer to anything.
    lines = open(searchfile).read().split("\n")
    header = lines.index("") + 1
    with open(searchfile, "w") as F:
        F.write("\n".join(lines[:header + 5]) + "\n")

    counted.stats.saving = False
    counted.reload(
        str(searchfile),
        countsfile=str(countsfile),
        statsfile=str(statsfile),
        restat=False,
    )

    table = db[name]
    assert table.count() == 5
    truth = table._execute(
        SQL("SELECT count(*) FROM {0} WHERE flag").format(Identifier(name))
    ).fetchone()[0]
    assert truth != 67
    assert stats_valid_in_meta(table) is False
    assert table.stats.quick_count(QUERY) is None
    assert table.count(QUERY) == truth


def test_a_partial_cache_pair_is_still_not_trusted(db, counted, tmp_path):
    """
    The rule needs *both* companions: one file leaves the other an empty
    clone, which is not the cache the data was exported with.
    """
    name = counted.search_table
    searchfile = tmp_path / "data.txt"
    countsfile = tmp_path / "counts.txt"
    counted.copy_to(str(searchfile), countsfile=str(countsfile))

    counted.reload(str(searchfile), countsfile=str(countsfile), restat=False)
    assert stats_valid_in_meta(db[name]) is False


# ---------------------------------------------------------------------------
# the flag is the database's, not the Python object's
#
# A deployment runs several webserver processes, and a rollback undoes SQL and
# not Python, so ``self.table._stats_valid`` answers neither "is this table
# valid" nor "was this transition already made".  These are the cases where it
# disagrees with the row.
# ---------------------------------------------------------------------------

def test_a_second_handle_does_not_serve_a_count_invalidated_elsewhere(
    cached_table, other_handle
):
    """
    The headline case in a deployment: one process writes with restat=False,
    and every other process must stop serving the count it had cached.
    """
    query = {"flag": True}
    before = cached_table.stats.count(query, record=True)
    assert before == NFLAGGED

    reader = twin(cached_table, other_handle)
    assert reader.stats.quick_count(query) == before

    cached_table.update(query, {"flag": False}, restat=False)

    # The reader's copy of the flag still says true -- nothing told it
    # otherwise, and nothing ever would ...
    assert reader._stats_valid is True
    # ... but the row it would have answered from is not an answer any more.
    assert reader.stats.quick_count(query) is None
    assert reader.stats.count(query) == 0


def test_a_second_handle_does_not_serve_a_distinct_count_invalidated_elsewhere(
    cached_table, other_handle
):
    cols = ["flag"]
    assert cached_table.stats._slow_count_distinct(cols, record=True) == 2

    reader = twin(cached_table, other_handle)
    assert reader.stats.quick_count_distinct(cols) == 2

    cached_table.update({"flag": True}, {"flag": False}, restat=False)

    assert reader._stats_valid is True
    assert reader.stats.quick_count_distinct(cols) is None
    assert reader.stats.count_distinct("flag") == 1


@pytest.mark.parametrize("kind,before,after", [("max", 199, 99), ("min", 0, 0), ("sum", 19900, 4950)])
def test_a_second_handle_does_not_serve_a_statistic_invalidated_elsewhere(
    cached_table, other_handle, kind, before, after
):
    from psycodict.encoding import Json

    assert getattr(cached_table.stats, kind)("n") == before

    reader = twin(cached_table, other_handle)
    empty = Json([])
    assert reader.stats._quick_statistic("n", empty, empty, kind) is not None

    cached_table.delete({"n": {"$gte": 100}}, restat=False)

    assert reader._stats_valid is True
    assert reader.stats._quick_statistic("n", empty, empty, kind) is None
    assert getattr(reader.stats, kind)("n", record=False) == after


def test_a_second_handle_sees_a_total_another_handle_changed(cached_table, other_handle):
    """
    ``total`` is maintained rather than cached, so it is exempt from the gate --
    which makes reading it from meta_tables rather than from ``self.total`` the
    only thing keeping it honest across processes.
    """
    reader = twin(cached_table, other_handle)

    cached_table.insert_many([sample_row(1000 + i) for i in range(5)], restat=False)
    cached_table.delete({"n": 0}, restat=False)

    # The value this reader was built with, untouched by either write ...
    assert reader.stats.total == 200
    # ... and the value it answers with.
    assert reader.stats.quick_count({}) == 204
    assert reader.count() == 204


def test_a_stale_local_false_does_not_skip_the_invalidation(cached_table, other_handle):
    """
    The inverse failure: a table object whose copy of the flag is already false
    would, if the transition were conditional on it, leave the row true while
    changing the data.
    """
    query = {"n": {"$lt": 100}}
    assert cached_table.stats.count(query, record=True) == 100

    cached_table.update({"label": "l0"}, {"x": 9.5}, restat=False)
    assert cached_table._stats_valid is False

    refresher = twin(cached_table, other_handle)
    refresher.stats.saving = True
    refresher.stats.refresh_stats()
    assert stats_valid_in_meta(cached_table) is True
    # ... which the first handle has no way of hearing about.
    assert cached_table._stats_valid is False

    cached_table.update({"label": "l1"}, {"x": 8.5}, restat=False)
    assert stats_valid_in_meta(cached_table) is False
    assert cached_table.stats.quick_count(query) is None


def test_a_rolled_back_restore_does_not_make_the_cache_usable(cached_table):
    """
    A rollback undoes the ``UPDATE`` and not the attribute, so after one the
    Python object claims a validity the database denies.  The database wins.
    """
    query = {"flag": True}
    assert cached_table.stats.count(query, record=True) == NFLAGGED
    cached_table.update(query, {"flag": False}, restat=False)
    assert cached_table.stats.quick_count(query) is None

    with pytest.raises(RuntimeError):
        with DelayCommit(cached_table):
            cached_table.stats.refresh_stats()
            assert cached_table._stats_valid is True
            raise RuntimeError("the caller changed its mind")

    # The object was left saying true and the row says false ...
    assert cached_table._stats_valid is True
    assert stats_valid_in_meta(cached_table) is False
    # ... so the stale row the rollback restored is still not an answer.
    assert cached_table.stats.quick_count(query) is None
    assert cached_table.stats.count(query) == 0


def test_a_refresh_and_a_concurrent_write_are_serialized(cached_table, other_handle):
    """
    A refresh claims the meta_tables row before it rebuilds anything, so a
    write that overlaps it waits, and the outcome is one of the two the
    ordering allows rather than a lost invalidation.

    Here the refresh goes first: the writer's rows are not in the caches it
    builds, so the writer's ``_break_stats`` lands afterwards and the table
    ends invalid.  Without the claim, the refresh's restore would have
    overwritten an invalidation that had already committed.
    """
    query = {"flag": True}
    assert cached_table.stats.count(query, record=True) == NFLAGGED
    cached_table.update({"label": "l0"}, {"x": 7.5}, restat=False)

    writer = twin(cached_table, other_handle)
    refresh_started = threading.Event()
    write_finished = threading.Event()
    failures = []

    def write():
        try:
            refresh_started.wait(TIMEOUT)
            # Blocks on the row lock the refresh took, until it commits.
            writer.update(query, {"flag": False}, restat=False)
        except Exception as err:  # pragma: no cover - reported below
            failures.append(err)
        finally:
            write_finished.set()

    thread = threading.Thread(target=write)
    thread.start()
    try:
        # Hooked at the very start of the rebuild, before refresh_stats writes
        # anything of its own to meta_tables: later than this and the total's
        # own UPDATE has already taken the row lock, and the test would pass
        # whether or not the refresh claimed the row deliberately.
        original = cached_table.stats._status

        def midway(*args, **kwds):
            refresh_started.set()
            # Long enough for the writer to reach the lock and block on it.
            time.sleep(1)
            assert not write_finished.is_set(), (
                "the write committed in the middle of the refresh"
            )
            return original(*args, **kwds)

        cached_table.stats._status = midway
        try:
            cached_table.stats.refresh_stats()
        finally:
            del cached_table.stats._status
    finally:
        refresh_started.set()
        thread.join(TIMEOUT)

    assert not thread.is_alive(), "the writer never unblocked"
    assert not failures, failures
    # The write landed after the refresh, so the caches it built do not
    # describe it, and the table says so.
    assert stats_valid_in_meta(cached_table) is False
    assert cached_table.stats.quick_count(query) is None
    assert cached_table.stats.count(query) == 0


# ---------------------------------------------------------------------------
# every write and swap path makes the transition, in its own transaction
#
# The row-level paths always cleared the flag; the bulk and replacement paths
# did not, so a swap could leave new data under old caches and a true flag.
# Each of these starts from a valid cached count of the rows it is about to
# change.
# ---------------------------------------------------------------------------

def _write_flag_file(path, labels, value):
    """An update file setting ``flag`` to ``value`` for the given labels."""
    with open(path, "w") as F:
        F.write("label|flag\ntext|boolean\n\n")
        for label in labels:
            F.write("%s|%s\n" % (label, "t" if value else "f"))


@pytest.fixture
def flagged(cached_table):
    """
    A cached, valid count of the flagged rows: what every path below is about
    to make wrong.
    """
    query = {"flag": True}
    assert cached_table.stats.count(query, record=True) == NFLAGGED
    assert cached_table.stats.quick_count(query) == NFLAGGED
    assert stats_valid_in_meta(cached_table) is True
    return query


def assert_disowned(table, query, after=0):
    """
    The persisted flag and the public answer, after a path that changed the
    data without rebuilding the caches.
    """
    assert stats_valid_in_meta(table) is False
    assert table.stats.quick_count(query) is None
    assert table.stats.count(query) == after


def test_in_place_update_from_file_without_restat_invalidates(cached_table, flagged, tmp_path):
    datafile = str(tmp_path / "flags.txt")
    _write_flag_file(datafile, ["l%d" % i for i in range(200)], value=False)
    cached_table.update_from_file(datafile, "label", inplace=True, restat=False)
    assert_disowned(cached_table, flagged)


def test_a_swapping_update_from_file_without_restat_invalidates(cached_table, flagged, tmp_path):
    """
    The worst of the untransitioned paths: the search table is replaced and the
    old counts and stats relations are kept, so every cached answer is now
    about data that is no longer there.
    """
    datafile = str(tmp_path / "flags.txt")
    _write_flag_file(datafile, ["l%d" % i for i in range(200)], value=False)
    cached_table.update_from_file(datafile, "label", inplace=False, restat=False)
    # The old counts row really did survive the swap ...
    assert cached_table.stats._cached_count({"flag": True}) == NFLAGGED
    # ... and is not served.
    assert_disowned(cached_table, flagged)


def test_rewrite_without_restat_invalidates(cached_table, flagged):
    cached_table.rewrite(lambda rec: dict(rec, flag=False), restat=False)
    assert_disowned(cached_table, flagged)


def test_reload_without_restat_invalidates(cached_table, flagged, tmp_path):
    searchfile = str(tmp_path / "data.txt")
    cached_table.copy_to(searchfile)
    cached_table.update({"flag": True}, {"flag": False}, restat=False)
    cached_table.stats.refresh_stats()
    assert stats_valid_in_meta(cached_table) is True

    # Reload the file dumped before that change: the data goes back to having
    # flagged rows, and the counts and stats swapped in are empty clones this
    # reload never wrote, so it does not vouch for them.
    cached_table.reload(searchfile, restat=False)
    table = cached_table._db[cached_table.search_table]
    assert stats_valid_in_meta(table) is False
    assert table.stats.count({"flag": True}) == NFLAGGED


def test_a_swapping_update_from_file_with_restat_ends_valid(cached_table, tmp_path):
    """
    The other half of the contract: when the counts and stats reaching the live
    names were rebuilt for the data reaching the live name, the swap says so,
    and the rebuilt value is served.
    """
    cached_table.stats.add_stats(["flag"])
    assert cached_table.stats.quick_count({"flag": True}) == NFLAGGED

    # Start invalid, so that ending valid is a transition this swap made
    # rather than one it inherited from the table it replaced.
    cached_table.update({"label": "l0"}, {"x": 6.5}, restat=False)
    assert stats_valid_in_meta(cached_table) is False

    datafile = str(tmp_path / "flags.txt")
    _write_flag_file(datafile, ["l%d" % i for i in range(200)], value=True)
    cached_table.update_from_file(datafile, "label", inplace=False, restat=True)

    assert stats_valid_in_meta(cached_table) is True
    assert cached_table.stats.quick_count({"flag": True}) == 200


def test_a_reload_with_restat_ends_valid(cached_table, tmp_path):
    cached_table.stats.add_stats(["flag"])
    searchfile = str(tmp_path / "data.txt")
    cached_table.copy_to(searchfile)

    cached_table.update({"flag": True}, {"flag": False}, restat=False)
    assert stats_valid_in_meta(cached_table) is False

    cached_table.reload(searchfile, restat=True)
    table = cached_table._db[cached_table.search_table]
    assert stats_valid_in_meta(table) is True
    assert table.stats.quick_count({"flag": True}) == NFLAGGED


def test_a_reload_with_a_metafile_does_not_take_its_validity_from_the_file(
    cached_table, tmp_path
):
    """
    A metafile's ``stats_valid`` describes the table it was exported from at
    export time, and cannot know whether this reload rebuilt anything.  The
    swap's own answer wins, and the rest of the row still lands.
    """
    searchfile = str(tmp_path / "data.txt")
    metafile = str(tmp_path / "meta.txt")
    cached_table.copy_to(searchfile, metafile=metafile)
    with open(metafile) as F:
        assert "|t|" in F.read()  # exported while valid

    cached_table.reload(searchfile, metafile=metafile, restat=False, silence_meta=True)
    table = cached_table._db[cached_table.search_table]
    assert stats_valid_in_meta(table) is False


def test_reload_revert_invalidates(cached_table, tmp_path):
    """
    A backup carries no validity bit of its own: meta_tables has one row, and
    it stayed with the live name.  So a backup taken while the table was
    invalid can be swapped back under a flag that has since been set true, and
    the only safe answer is to clear it.
    """
    table = cached_table
    table.stats.add_stats(["flag"])
    searchfile = str(tmp_path / "data.txt")
    table.copy_to(searchfile)

    # Back up an invalid state: change the data, do not restat, then reload
    # (which files the current relations away as _old1 and ends valid).
    table.update({"flag": True}, {"flag": False}, restat=False)
    assert stats_valid_in_meta(table) is False
    table.reload(searchfile, restat=True)
    table = table._db[table.search_table]
    assert stats_valid_in_meta(table) is True

    table.reload_revert()
    assert stats_valid_in_meta(table) is False
    # and the total describes what is now live, not what was
    assert table.stats.quick_count({}) == table.stats._slow_count({}, record=False)


def test_the_flag_and_the_swap_roll_back_together(cached_table, tmp_path, monkeypatch):
    """
    The transition is written in the transaction that does the renames, so a
    failure between them cannot commit one without the other.
    """
    table = cached_table
    searchfile = str(tmp_path / "data.txt")
    table.copy_to(searchfile)
    table.update({"label": "l0"}, {"x": 4.5}, restat=False)
    assert stats_valid_in_meta(table) is False

    def boom(self, *args, **kwds):
        raise RuntimeError("the swap blew up")

    # The last thing reload_final_swap does inside its transaction, after both
    # the renames and the flag.
    monkeypatch.setattr(type(table._db), "_notify_schema_change", boom)
    with pytest.raises(RuntimeError):
        table.reload(searchfile, restat=True)
    table._db.conn.rollback()

    # Neither half committed: the flag is still what it was, and there is no
    # backup, so the renames did not happen either.  (DDL is transactional, so
    # the rollback took the _tmp relations the reload had built with it.)
    assert stats_valid_in_meta(table) is False
    assert not table._table_exists(table.search_table + "_old1")
    assert not table._table_exists(table.search_table + "_tmp")
    assert table.stats.count({}) == 200


@pytest.mark.parametrize(
    "path,after",
    [
        ("update", 0),
        ("delete", 0),
        ("upsert", 0),
        ("insert_many", 0),
        ("copy_from", 2 * NFLAGGED),
    ],
)
def test_the_row_level_paths_still_invalidate(cached_table, flagged, tmp_path, path, after):
    """
    The paths that always did, re-checked now that the transition is
    unconditional -- a table object whose copy of the flag has drifted must not
    skip it.
    """
    table = cached_table
    if path == "update":
        table.update({"flag": True}, {"flag": False}, restat=False)
    elif path == "delete":
        table.delete({"flag": True}, restat=False)
    elif path == "upsert":
        for i in range(0, 200, 3):
            table.upsert({"label": "l%d" % i}, {"flag": False})
    elif path == "insert_many":
        table.delete({"flag": True}, restat=False)
        table._restore_stats()
        table.insert_many([dict(sample_row(1000), flag=False)], restat=False)
    else:
        # include_id=False so the appended rows get fresh ids after the
        # existing ones rather than colliding with them.
        searchfile = str(tmp_path / "more.txt")
        table.copy_to(searchfile, query={"flag": True}, include_id=False)
        table.copy_from(searchfile, restat=False)
    assert_disowned(table, flagged, after)


def test_a_staged_commit_invalidates(cached_table, flagged):
    """
    A staged commit swaps in empty counts and stats tables, so whatever the
    live ones held is gone and nothing has been rebuilt.
    """
    with cached_table.staged() as staged:
        staged.update({"flag": True}, {"flag": False}, restat=False)
    table = cached_table._db[cached_table.search_table]
    assert_disowned(table, flagged)


# ---------------------------------------------------------------------------
# "may this be served" is not "is this row here"
#
# Cache maintenance chooses between INSERT and UPDATE by asking whether the row
# it is about to write already exists.  Routed through the gated lookups, that
# question is answered "no" on every invalid table -- which is every table the
# maintenance runs on -- and each recorder leaves a second row behind under a
# key the rest of the code takes to identify at most one.
# ---------------------------------------------------------------------------

def stored_counts_for(table, query, split=False):
    """
    Every count physically stored under this cache key, gate or no gate.
    """
    cols, vals = table.stats._split_dict(query)
    cur = table._execute(
        SQL(
            "SELECT count FROM {0} WHERE cols = %s AND values = %s AND split = %s"
        ).format(Identifier(table.stats.counts)),
        [cols, vals, split],
    )
    return [row[0] for row in cur]


def stored_stat_values(table, cols, kind, query={}):
    """
    Every statistic physically stored under this cache key.
    """
    from psycodict.encoding import Json

    ccols, cvals = table.stats._split_dict(query)
    cur = table._execute(
        SQL(
            "SELECT value FROM {0} WHERE stat = %s AND cols = %s "
            "AND constraint_cols = %s AND constraint_values = %s"
        ).format(Identifier(table.stats.stats)),
        [kind, Json(cols), ccols, cvals],
    )
    return [int(row[0]) for row in cur]


def test_updating_the_total_while_invalid_leaves_one_row(cached_table):
    """
    The reproducible case: a write clears the flag and then maintains the
    total, and the maintenance asked the gated lookup whether the ``{}`` row
    was there.  It said no, because the flag was false, so a second ``{}`` row
    was inserted -- by the write that had just cleared the flag itself.
    """
    assert stored_counts_for(cached_table, {}) == [200]

    cached_table.insert_many([sample_row(1000)], restat=False)
    assert stats_valid_in_meta(cached_table) is False

    assert stored_counts_for(cached_table, {}) == [201]
    assert cached_table.stats.quick_count({}) == 201


def test_recording_a_count_again_while_invalid_leaves_one_row(cached_table):
    query = {"n": {"$lt": 100}}
    assert cached_table.stats.count(query, record=True) == 100
    assert stored_counts_for(cached_table, query) == [100]

    cached_table.delete({"n": {"$lt": 50}}, restat=False)
    assert stats_valid_in_meta(cached_table) is False

    assert cached_table.stats.count(query, record=True) == 50
    # One row, holding the recomputed value -- not two that happen to agree.
    assert stored_counts_for(cached_table, query) == [50]


def test_recording_a_distinct_count_again_while_invalid_leaves_one_row(cached_table):
    """
    Also the first thing ever to run ``_record_count_distinct``'s update
    statement, which named a column ``stats`` that has always been called
    ``stat``: while the gated lookup answered this question, the update branch
    was unreachable on exactly the tables that needed it.
    """
    cols = ["flag"]
    assert cached_table.stats._slow_count_distinct(cols, record=True) == 2
    assert stored_stat_values(cached_table, cols, "distinct") == [2]

    cached_table.update({"flag": True}, {"flag": False}, restat=False)
    assert stats_valid_in_meta(cached_table) is False

    assert cached_table.stats._slow_count_distinct(cols, record=True) == 1
    assert stored_stat_values(cached_table, cols, "distinct") == [1]


@pytest.mark.parametrize("kind,before,after", [("max", 199, 99), ("min", 0, 0), ("sum", 19900, 4950)])
def test_recording_a_statistic_again_while_invalid_leaves_one_row(
    cached_table, kind, before, after
):
    assert getattr(cached_table.stats, kind)("n") == before
    assert stored_stat_values(cached_table, ["n"], kind) == [before]

    cached_table.delete({"n": {"$gte": 100}}, restat=False)
    assert stats_valid_in_meta(cached_table) is False

    assert getattr(cached_table.stats, kind)("n") == after
    assert stored_stat_values(cached_table, ["n"], kind) == [after]


def test_refreshing_an_invalid_table_leaves_every_key_unique(cached_table):
    """
    A refresh records the total through the same recorder, on a table it has
    just marked invalid, so it could duplicate the very keys it was rebuilding.
    """
    from test_stats_duplicates import duplicated_count_keys, duplicated_stat_keys

    table = cached_table
    table.stats.add_stats(["flag"])
    assert table.stats.count({"n": {"$lt": 100}}, record=True) == 100  # an extra count
    table.stats.max("n")

    table.delete({"n": {"$gte": 150}}, restat=False)
    assert stats_valid_in_meta(table) is False

    table.stats.refresh_stats()
    assert stats_valid_in_meta(table) is True

    assert duplicated_count_keys(table) == []
    assert duplicated_stat_keys(table) == []
    assert stored_counts_for(table, {}) == [150]
    assert stored_counts_for(table, {"n": {"$lt": 100}}) == [100]
    assert stored_counts_for(table, {"flag": True}) == [len([i for i in range(150) if i % 3 == 0])]


# ---------------------------------------------------------------------------
# reload_all finalizes what each reload prepared
#
# reload_all runs every reload first and swaps afterwards, so the second pass
# has to be handed the swap list the first pass built.  Reconstructing it there
# from the files in the folder is not the same list: a saving table's reload
# always prepares both cache companions, refreshing them when a file is
# missing, so a folder without a _counts.txt yielded a swap list naming only
# the search table -- leaving the refreshed companions under _tmp and the old
# live ones, describing replaced data, marked valid.
# ---------------------------------------------------------------------------

def reload_folder(table, tmp_path, counts=True, stats=True):
    """
    A ``reload_all`` input folder for one table, optionally without its cache
    files, exported before whatever change the test is about.
    """
    folder = tmp_path / ("data_%d_%d" % (counts, stats))
    table._db.copy_to([table.search_table], str(folder))
    if not counts:
        (folder / (table.search_table + "_counts.txt")).unlink()
    if not stats:
        (folder / (table.search_table + "_stats.txt")).unlink()
    return folder


def assert_coherent_after_reload_all(table, expect_valid):
    """
    Nothing stranded under _tmp, and the flag saying what the swap did.
    """
    live = table._db[table.search_table]
    for name in (live.search_table, live.stats.counts, live.stats.stats):
        assert not live._table_exists(name + "_tmp"), "%s_tmp was left behind" % name
    assert stats_valid_in_meta(live) is expect_valid
    return live


@pytest.mark.parametrize("counts,stats", [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("sequential_swap", [False, True])
def test_reload_all_with_a_cache_file_missing_swaps_the_whole_family(
    cached_table, tmp_path, counts, stats, sequential_swap
):
    """
    The refreshed companions must reach the live names, and the flag may only
    be true because they did.
    """
    cached_table.stats.add_stats(["flag"])
    assert cached_table.stats.quick_count({"flag": True}) == NFLAGGED
    folder = reload_folder(cached_table, tmp_path, counts=counts, stats=stats)

    # Make the live caches disagree with what the folder holds, so that
    # serving them after the reload is visibly wrong.
    cached_table.update({"flag": True}, {"flag": False}, restat=False)
    cached_table.stats.refresh_stats()
    assert cached_table.stats.quick_count({"flag": True}) is None

    cached_table._db.reload_all(
        str(folder), restat=True, sequential_swap=sequential_swap
    )

    live = assert_coherent_after_reload_all(cached_table, expect_valid=True)
    # the rebuilt value, from the reloaded data -- not the pre-reload cache
    assert live.stats.quick_count({"flag": True}) == NFLAGGED
    assert live.stats.count({"flag": True}) == NFLAGGED


@pytest.mark.parametrize("counts,stats", [(False, False), (True, False)])
def test_reload_all_without_restat_leaves_the_table_invalid(
    cached_table, tmp_path, counts, stats
):
    """
    Retaining old caches is allowed; claiming they are valid is not.
    """
    cached_table.stats.add_stats(["flag"])
    folder = reload_folder(cached_table, tmp_path, counts=counts, stats=stats)
    cached_table.update({"flag": True}, {"flag": False}, restat=False)
    cached_table.stats.refresh_stats()

    cached_table._db.reload_all(str(folder), restat=False)

    live = assert_coherent_after_reload_all(cached_table, expect_valid=False)
    assert live.stats.quick_count({"flag": True}) is None
    assert live.stats.count({"flag": True}) == NFLAGGED


def test_reload_all_with_both_cache_files_ends_valid(cached_table, tmp_path):
    """
    The unchanged case, kept honest: both companions come from the folder, so
    the swap has all three relations and may say so.
    """
    cached_table.stats.add_stats(["flag"])
    folder = reload_folder(cached_table, tmp_path)
    cached_table.update({"flag": True}, {"flag": False}, restat=False)

    cached_table._db.reload_all(str(folder))

    live = assert_coherent_after_reload_all(cached_table, expect_valid=True)
    assert live.stats.quick_count({"flag": True}) == NFLAGGED


def test_a_deferred_swap_is_told_what_the_reload_prepared(cached_table, tmp_path):
    """
    The plan itself: a saving table's reload prepares both cache companions
    whatever files it was given, and says so, so a caller deferring the swap
    has no reason to reconstruct the list.
    """
    searchfile = str(tmp_path / "data.txt")
    cached_table.copy_to(searchfile)
    plan = cached_table.reload(searchfile, restat=True, final_swap=False)
    try:
        assert set(plan.tables) == {
            cached_table.search_table,
            cached_table.stats.counts,
            cached_table.stats.stats,
        }
        assert plan.stats_valid is True
    finally:
        cached_table.drop_tmp()


def test_reload_all_keeps_an_exported_false_flag(cached_table, tmp_path):
    """
    An export of an invalid table carries its stale cache rows and a metafile
    saying they are stale.  Loading those rows is not rebuilding them, so the
    reload must not be what makes them valid.
    """
    query = {"flag": True}
    assert cached_table.stats.count(query, record=True) == NFLAGGED
    cached_table.update({"label": "l0"}, {"flag": False}, restat=False)
    folder = reload_folder(cached_table, tmp_path)

    cached_table._db.reload_all(str(folder))

    live = assert_coherent_after_reload_all(cached_table, expect_valid=False)
    assert live.stats.quick_count(query) is None
    assert live.stats.count(query) == NFLAGGED - 1


def test_an_explicit_restat_rebuilds_loaded_cache_files(cached_table, tmp_path):
    """
    With both cache files present a reload used to skip the refresh even when
    asked for one, so the stale rows it loaded were what got marked valid.
    """
    query = {"flag": True}
    assert cached_table.stats.count(query, record=True) == NFLAGGED
    cached_table.update({"label": "l0"}, {"flag": False}, restat=False)
    folder = reload_folder(cached_table, tmp_path)

    cached_table._db.reload_all(str(folder), restat=True)

    live = assert_coherent_after_reload_all(cached_table, expect_valid=True)
    assert live.stats.quick_count(query) == NFLAGGED - 1


# ---------------------------------------------------------------------------
# a reader's slow count does not overwrite a refresh that finished after it
#
# The reader computes, then records in a later transaction.  A writer that
# invalidates and refreshes in between must not have its result replaced by
# the reader's older one -- including when the flag went false and back to
# true in the meantime, which the flag alone cannot show.
# ---------------------------------------------------------------------------

def _race_case(kind):
    """
    How to compute (and record), serve and recompute one cached statistic of
    the flagged rows.  The ``stale`` row is unflagged without restat before
    the reader computes, the ``refresh`` row with restat while the reader is
    paused before recording.
    """
    from psycodict.encoding import Json

    query = {"flag": True}
    ccols, cvals = Json(["flag"]), Json([True])
    if kind == "count":
        return dict(
            compute=lambda t: t.stats.count(query, record=True),
            serve=lambda t: t.stats.quick_count(query),
            truth=lambda t: t.stats._slow_count(query, record=False),
            recorder="_record_count",
            stale="l0", refresh="l3",
        )
    if kind == "count_distinct":
        return dict(
            compute=lambda t: t.stats.count_distinct("n", query, record=True),
            serve=lambda t: t.stats.quick_count_distinct(["n"], query),
            truth=lambda t: t.stats._slow_count_distinct(["n"], query, record=False),
            recorder="_record_count_distinct",
            stale="l0", refresh="l3",
        )
    return dict(
        compute=lambda t: t.stats.max("n", query),
        serve=lambda t: t.stats._quick_statistic("n", ccols, cvals, "max"),
        truth=lambda t: t.stats._slow_statistic("n", query, "max"),
        recorder="_record_statistic",
        stale="l198", refresh="l195",
    )


@pytest.mark.parametrize("kind", ["count", "count_distinct", "max"])
def test_a_slow_count_does_not_overwrite_a_later_refresh(
    cached_table, other_handle, monkeypatch, kind
):
    case = _race_case(kind)
    case["compute"](cached_table)
    cached_table.update({"label": case["stale"]}, {"flag": False}, restat=False)

    reader = twin(cached_table, other_handle)
    reader.stats.saving = True
    original = getattr(reader.stats, case["recorder"])
    paused = []

    def write_then_record(*args, **kwds):
        # The reader has its answer and has not recorded it yet.
        if not paused:
            paused.append(True)
            cached_table.update({"label": case["refresh"]}, {"flag": False}, restat=True)
            assert stats_valid_in_meta(cached_table) is True
        return original(*args, **kwds)

    monkeypatch.setattr(reader.stats, case["recorder"], write_then_record)
    stale_answer = case["compute"](reader)
    assert paused

    truth = case["truth"](cached_table)
    assert truth != stale_answer
    assert stats_valid_in_meta(cached_table) is True
    assert case["serve"](cached_table) in (None, truth)


def test_a_reader_does_not_wait_for_an_open_write_to_record(cached_table, other_handle):
    """
    While a writer's transaction is open, a reader computes its count and
    skips recording it rather than queueing behind the writer.
    """
    query = {"n": 5}
    reader = twin(cached_table, other_handle)
    reader.stats.saving = True
    # A regression to a blocking lock fails here instead of hanging.
    reader._execute(SQL("SET lock_timeout = '5s'"))

    with DelayCommit(cached_table):
        cached_table._break_stats()
        assert reader.stats.count(query, record=True) == 1
    assert cached_table.stats._cached_count(query) is None

    assert reader.stats.count(query, record=True) == 1
    assert cached_table.stats._cached_count(query) == 1


def test_random_does_not_record_a_count_a_refresh_has_replaced(
    cached_table, other_handle, monkeypatch
):
    """
    ``random`` counts its matches as a side effect and records them, so it is
    a reader computing then recording like ``count``.
    """
    query = {"flag": True}
    assert cached_table.stats.count(query, record=True) == NFLAGGED
    cached_table.update({"label": "l0"}, {"flag": False}, restat=False)

    reader = twin(cached_table, other_handle)
    reader.stats.saving = True
    original = reader.stats._record_count
    paused = []

    def write_then_record(*args, **kwds):
        if not paused:
            paused.append(True)
            cached_table.update({"label": "l3"}, {"flag": False}, restat=True)
        return original(*args, **kwds)

    monkeypatch.setattr(reader.stats, "_record_count", write_then_record)
    assert reader.random(query) is not None
    assert paused

    truth = cached_table.stats._slow_count(query, record=False)
    assert truth == NFLAGGED - 2
    assert stats_valid_in_meta(cached_table) is True
    assert cached_table.stats.quick_count(query) in (None, truth)


@pytest.mark.parametrize("builder", ["column_counts", "numstats"])
def test_a_family_builder_does_not_record_what_a_refresh_replaced(
    cached_table, other_handle, monkeypatch, builder
):
    """
    A reader building a missing family computes it and then replaces its
    rows; a write and refresh committing in between must win.  (An explicit
    ``add_stats`` is a writer, holding writes out for its whole build.)
    """
    reader = twin(cached_table, other_handle)
    reader.stats.saving = True
    if builder == "column_counts":
        hook, build, label = "_compute_stats", lambda: reader.stats.column_counts("flag"), "l0"
    else:
        hook, build, label = "_compute_numstats", lambda: reader.stats.numstats("n", ["flag"]), "l198"
    original = getattr(reader.stats, hook)

    def compute_then_write(*args, **kwds):
        rows = list(original(*args, **kwds))
        cached_table.update({"label": label}, {"flag": False}, restat=True)
        return rows

    monkeypatch.setattr(reader.stats, hook, compute_then_write)
    build()

    assert stats_valid_in_meta(cached_table) is True
    if builder == "column_counts":
        assert cached_table.stats.column_counts("flag")[True] == NFLAGGED - 1
    else:
        assert cached_table.stats.numstats("n", ["flag"])[(True,)]["max"] == 195


def _wait_until_waiting(pid):
    """
    Return once backend ``pid`` is waiting for a lock: a condition, polled from
    a third connection, not a guess at how long that takes.
    """
    import psycopg
    from conftest import _connection_kwargs

    with psycopg.connect(autocommit=True, **_connection_kwargs()) as conn:
        deadline = time.time() + TIMEOUT
        while time.time() < deadline:
            cur = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted)", [pid]
            )
            if cur.fetchone()[0]:
                return
            time.sleep(0.01)
    raise AssertionError("backend %s never waited for a lock" % pid)


@pytest.mark.parametrize("write", ["update", "upsert"])
def test_a_write_past_its_meta_update_does_not_deadlock_a_refresh(
    cached_table, other_handle, write
):
    """
    The writer has already written ``meta_tables`` (order or total) when a
    refresh starts; the refresh waits for it and both complete.
    """
    cached_table._set_ordered()  # so that update's _break_order writes the row
    writer = twin(cached_table, other_handle)
    if write == "update":
        target, hook = writer, "_break_order"
    else:
        target, hook = writer.stats, "_update_total"

    def run_write():
        if write == "update":
            writer.update({"label": "l0"}, {"flag": False}, restat=False)
        else:
            writer.upsert({"label": "new"}, {"n": 1000, "flag": True})
    original = getattr(target, hook)
    reached, go = threading.Event(), threading.Event()

    def pause(*args, **kwds):
        result = original(*args, **kwds)
        reached.set()
        go.wait(TIMEOUT)
        return result

    setattr(target, hook, pause)
    failures = []

    def start(fn):
        def body():
            try:
                fn()
            except Exception as err:  # pragma: no cover - reported below
                failures.append(err)
        thread = threading.Thread(target=body)
        thread.start()
        return thread

    write_thread = start(run_write)
    refresh_thread = None
    try:
        assert reached.wait(TIMEOUT)
        pid = cached_table.conn.info.backend_pid
        refresh_thread = start(cached_table.stats.refresh_stats)
        _wait_until_waiting(pid)
    finally:
        go.set()
        write_thread.join(TIMEOUT)
        if refresh_thread is not None:
            refresh_thread.join(TIMEOUT)
    assert not write_thread.is_alive() and not refresh_thread.is_alive()
    assert not failures, failures
    assert stats_valid_in_meta(cached_table) is True


@pytest.mark.parametrize("pause_at", ["_generate_sorted_ids", "_swap_in_tmp"])
def test_a_resort_and_a_refresh_on_another_connection_both_finish(
    cached_table, other_handle, pause_at
):
    """
    resort() reads and clones the live counts and stats well before its swap
    takes the recorder lock; a refresh arriving in between, or while the swap
    is waiting to start, must not deadlock with it.
    """
    resorter = twin(cached_table, other_handle)
    assert resorter._out_of_order
    original = getattr(resorter, pause_at)
    reached, go = threading.Event(), threading.Event()

    def pause(*args, **kwds):
        reached.set()
        go.wait(TIMEOUT)
        return original(*args, **kwds)

    setattr(resorter, pause_at, pause)
    failures = []

    def start(fn):
        def body():
            try:
                fn()
            except Exception as err:  # pragma: no cover - reported below
                failures.append(err)
        thread = threading.Thread(target=body)
        thread.start()
        return thread

    resort_thread = start(resorter.resort)
    refresh_thread = None
    try:
        assert reached.wait(TIMEOUT)
        refresh_thread = start(cached_table.stats.refresh_stats)
        refresh_thread.join(2)
    finally:
        go.set()
        resort_thread.join(TIMEOUT)
        if refresh_thread is not None:
            refresh_thread.join(TIMEOUT)
    assert not resort_thread.is_alive() and not refresh_thread.is_alive()
    assert not failures, failures
    live = other_handle[cached_table.search_table]
    assert live.stats.count({"flag": True}) == live.stats._slow_count({"flag": True}, record=False)


def _pause(obj, name, reached, go, after=True):
    """
    Wrap ``obj.name`` so that it signals ``reached`` and waits for ``go``,
    after (or before) running.
    """
    original = getattr(obj, name)

    def paused(*args, **kwds):
        if not after:
            reached.set()
            go.wait(TIMEOUT)
        result = original(*args, **kwds)
        if after:
            reached.set()
            go.wait(TIMEOUT)
        return result

    setattr(obj, name, paused)


def _in_thread(fn, failures):
    def body():
        try:
            fn()
        except Exception as err:  # pragma: no cover - reported by the caller
            failures.append(err)
    thread = threading.Thread(target=body)
    thread.start()
    return thread


@pytest.mark.parametrize("write", ["insert", "update"])
def test_a_write_committed_during_a_resort_survives_it(
    cached_table, other_handle, write
):
    """
    A write arriving after resort() has exported the rows must not be
    discarded by the swap of that export: it waits for the resort instead.
    """
    name = cached_table.search_table
    writer = twin(cached_table, other_handle)
    reached, go = threading.Event(), threading.Event()
    _pause(cached_table, "copy_to", reached, go)
    failures = []

    def run_write():
        if write == "insert":
            writer.insert_many([{"label": "new", "n": 99}], restat=False)
        else:
            writer.update({"label": "l3"}, {"n": 30}, restat=False)

    resort_thread = _in_thread(cached_table.resort, failures)
    write_thread = None
    try:
        assert reached.wait(TIMEOUT)
        write_thread = _in_thread(run_write, failures)
        _wait_until_waiting(other_handle.conn.info.backend_pid)
    finally:
        go.set()
        resort_thread.join(TIMEOUT)
        if write_thread is not None:
            write_thread.join(TIMEOUT)
    assert not resort_thread.is_alive() and not write_thread.is_alive()
    assert not failures, failures
    live = other_handle[name]
    if write == "insert":
        assert live.lucky({"label": "new"}, "n") == 99
    else:
        assert live.lucky({"label": "l3"}, "n") == 30


def test_a_rewrite_applies_to_the_rows_it_read_despite_a_resort(
    db, table_factory, other_handle
):
    """
    rewrite() exports rows by id and applies the file by id; a resort
    renumbering in between would make it update whichever rows now hold
    those ids.  The resort waits for the whole rewrite instead.
    """
    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": 4, "label": "l1"}, {"n": 2, "label": "l2"}, {"n": 3, "label": "l3"}])
    resorter = twin(table, other_handle)
    reached, go = threading.Event(), threading.Event()
    _pause(table, "update_from_file", reached, go, after=False)
    failures = []
    rewrite_thread = _in_thread(
        lambda: table.rewrite(
            lambda rec: dict(rec, n=rec["n"] + 10), query={"label": "l1"}, restat=False
        ),
        failures,
    )
    resort_thread = None
    try:
        assert reached.wait(TIMEOUT)
        resort_thread = _in_thread(resorter.resort, failures)
        _wait_until_waiting(other_handle.conn.info.backend_pid)
    finally:
        go.set()
        rewrite_thread.join(TIMEOUT)
        if resort_thread is not None:
            resort_thread.join(TIMEOUT)
    assert not rewrite_thread.is_alive() and not resort_thread.is_alive()
    assert not failures, failures
    live = db[table.search_table]
    rows = [(rec["n"], rec["label"]) for rec in live.search({}, ["n", "label"], sort=["n"])]
    assert rows == [(2, "l2"), (3, "l3"), (14, "l1")]


@pytest.mark.parametrize("operation, pause_at, after", [
    ("resort", "copy_to", True),
    ("resort", "_swap_in_tmp", False),
    ("rewrite", "update_from_file", False),
    ("rewrite", "_swap_in_tmp", False),
])
@pytest.mark.parametrize("builder", ["add_stats", "add_numstats", "add_stats_auto"])
def test_a_stats_builder_waits_for_a_resort_without_deadlock(
    cached_table, other_handle, builder, operation, pause_at, after
):
    """
    resort() and rewrite() hold the writer lock from their read to their
    swap.  An explicit builder on another connection -- inside a
    DelayCommit, or add_stats_auto on its own -- queues behind them rather
    than holding a cache relation or the meta row the swap needs.
    """
    name = cached_table.search_table
    other = twin(cached_table, other_handle)
    reached, go = threading.Event(), threading.Event()
    _pause(cached_table, pause_at, reached, go, after=after)
    failures = []

    def build():
        if builder == "add_stats_auto":
            other.stats.add_stats_auto(cols=["flag"], max_depth=1, threshold=1)
            return
        with DelayCommit(other):
            if builder == "add_stats":
                other.stats.add_stats(["flag"])
            else:
                other.stats.add_numstats("n", ["flag"])

    if operation == "resort":
        run = cached_table.resort
    else:
        def run():
            cached_table.rewrite(lambda rec: dict(rec, num=rec["num"] + 1), restat=True)
    resort_thread = _in_thread(run, failures)
    build_thread = None
    try:
        assert reached.wait(TIMEOUT)
        build_thread = _in_thread(build, failures)
        _wait_until_waiting(other_handle.conn.info.backend_pid)
    finally:
        go.set()
        resort_thread.join(TIMEOUT)
        if build_thread is not None:
            build_thread.join(TIMEOUT)
    assert not resort_thread.is_alive() and not build_thread.is_alive()
    assert not failures, failures
    live = other_handle[name]
    query = {"flag": True}
    assert live.stats.count(query) == live.stats._slow_count(query, record=False)
    assert stats_valid_in_meta(live) is True


def test_a_writer_waits_for_a_reload_swap_without_deadlock(cached_table, other_handle, tmp_path):
    """
    The writer takes the stats lock before touching the live table, so it
    queues behind a reload holding that lock instead of holding a row lock
    the reload's renames need.
    """
    name = cached_table.search_table
    searchfile = str(tmp_path / "data.txt")
    cached_table.copy_to(searchfile)
    writer = twin(cached_table, other_handle)
    reached, go = threading.Event(), threading.Event()
    _pause(cached_table, "_swap_in_tmp", reached, go, after=False)
    failures = []
    reload_thread = _in_thread(lambda: cached_table.reload(searchfile, restat=False), failures)
    write_thread = None
    try:
        assert reached.wait(TIMEOUT)
        write_thread = _in_thread(
            lambda: writer.update({"label": "l3"}, {"n": 30}, restat=False), failures
        )
        _wait_until_waiting(other_handle.conn.info.backend_pid)
    finally:
        go.set()
        reload_thread.join(TIMEOUT)
        if write_thread is not None:
            write_thread.join(TIMEOUT)
    assert not reload_thread.is_alive() and not write_thread.is_alive()
    assert not failures, failures
    assert other_handle[name].lucky({"label": "l3"}, "n") == 30


def test_a_restat_reload_keeps_the_imported_stat_families(db, table_factory, tmp_path):
    """
    A refresh of loaded cache files rebuilds the families the *file* lists,
    not the (here empty) inventory of the live table being replaced.
    """
    from conftest import COLUMNS

    source = table_factory()
    name = source.search_table
    source.insert_many([sample_row(i) for i in range(10)])
    source.stats.saving = True
    source.stats.add_stats(["flag"])
    source.stats.add_numstats("n", ["flag"])
    folder = tmp_path / "export"
    db.copy_to([name], str(folder))

    db.drop_table(name, force=True)
    db.create_table(name, COLUMNS, label_col="label", sort=["n"])
    db[name].stats.saving = True
    db.reload_all(str(folder), restat=True)

    live = db[name]
    stat_cmds, _, nstat_cmds = live.stats._status()
    assert (["flag"], [], [], None) in [tuple(cmd) for cmd in stat_cmds]
    assert ("n", ["flag"], [], [], None) in nstat_cmds
    assert stats_valid_in_meta(live) is True
    assert live.stats.quick_count({"flag": True}) == 4


WEB_PASSWORD = "psycodict-test-web"


@pytest.fixture
def webserver_role(db):
    """
    A login role, granted what ``LMFDBGrantPolicy`` gives ``webserver``.

    It has a password because CI connects with password authentication.
    """
    import uuid

    name = "psycodict_test_web_%s" % uuid.uuid4().hex[:8]
    try:
        db._execute(SQL("CREATE ROLE {0} LOGIN PASSWORD {1}").format(
            Identifier(name), Literal(WEB_PASSWORD)))
    except Exception:
        db.conn.rollback()
        pytest.skip("this test user may not create roles")
    yield name
    db._execute(SQL("DROP OWNED BY {0}").format(Identifier(name)))
    db._execute(SQL("DROP ROLE {0}").format(Identifier(name)))


def _webserver_handle(table, config, role):
    """
    ``table``, seen through a connection as ``role`` with the webserver's
    grants on it: SELECT everywhere, INSERT but not UPDATE on its caches.
    """
    from psycodict.database import PostgresDatabase

    grants = [(table.search_table, "SELECT")]
    grants += [(meta, "SELECT") for meta in (
        "meta_tables", "meta_tables_hist", "meta_indexes", "meta_indexes_hist",
        "meta_constraints", "meta_constraints_hist", "meta_format",
    )]
    grants += [(rel, "SELECT, INSERT") for rel in (table.stats.counts, table.stats.stats)]
    for rel, privileges in grants:
        if table._table_exists(rel):
            table._execute(SQL("GRANT " + privileges + " ON TABLE {0} TO {1}").format(
                Identifier(rel), Identifier(role)))
    web = PostgresDatabase(config=config, user=role, password=WEB_PASSWORD)
    handle = web[table.search_table]
    handle.stats.saving = True
    return handle


def test_count_distinct_answers_when_it_may_not_update_the_cache(
    cached_table, config, webserver_role
):
    query = {"flag": True}
    table = _webserver_handle(cached_table, config, webserver_role)
    try:
        assert table.stats.count_distinct("n", query, record=True) == NFLAGGED
        cached_table.update({"label": "l0"}, {"flag": False}, restat=False)
        # The recorded row is now stale and replacing it needs UPDATE.
        assert table.stats.count_distinct("n", query, record=True) == NFLAGGED - 1
    finally:
        table._db.conn.close()


def test_a_failed_recording_does_not_discard_the_callers_work(
    cached_table, config, webserver_role
):
    """
    A recording that fails for want of UPDATE must not roll back what the
    caller's own transaction wrote before it, nor let what it wrote after it
    commit alone.
    """
    import uuid

    query = {"flag": True}
    marker = "test_marker_%s" % uuid.uuid4().hex[:8]
    cached_table._execute(SQL("CREATE TABLE {0} (k integer)").format(Identifier(marker)))
    try:
        cached_table._execute(SQL("GRANT SELECT, INSERT ON TABLE {0} TO {1}").format(
            Identifier(marker), Identifier(webserver_role)))
        table = _webserver_handle(cached_table, config, webserver_role)
        try:
            assert table.stats.count_distinct("n", query, record=True) == NFLAGGED
            cached_table.update({"label": "l0"}, {"flag": False}, restat=False)
            inserter = SQL("INSERT INTO {0} VALUES (%s)").format(Identifier(marker))
            with DelayCommit(table):
                table._execute(inserter, [1])
                assert table.stats.count_distinct("n", query, record=True) == NFLAGGED - 1
                table._execute(inserter, [2])
        finally:
            table._db.conn.close()
        cur = cached_table._execute(SQL("SELECT k FROM {0} ORDER BY k").format(Identifier(marker)))
        assert [row[0] for row in cur] == [1, 2]
    finally:
        cached_table._execute(SQL("DROP TABLE {0}").format(Identifier(marker)))


@pytest.mark.parametrize("isolation,nested,recorded", [
    ("REPEATABLE READ", True, False),
    ("READ COMMITTED", True, False),
    ("REPEATABLE READ", False, True),
])
def test_recording_from_an_older_snapshot(
    cached_table, other_handle, isolation, nested, recorded
):
    """
    Under REPEATABLE READ inside an open transaction every statement sees the
    transaction's snapshot, so the generation check cannot see a later write;
    a reader records only in a transaction of its own, which it starts READ
    COMMITTED, whatever the session default.
    """
    query = {"n": {"$lt": 10}}
    reader = twin(cached_table, other_handle)
    reader.stats.saving = True
    reader._execute(SQL(
        "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL " + isolation))

    with DelayCommit(reader, active=nested):
        reader._execute(SQL("SELECT 1"))
        cached_table.delete({"n": 0}, restat=True)
        reader.stats.count(query, record=True)

    truth = cached_table.stats._slow_count(query, record=False)
    assert truth == 9
    served = cached_table.stats.quick_count(query)
    assert served in (None, truth)
    assert (served is not None) is recorded


def _every_answer(table):
    """
    Each reader path that computes and records on a miss, called once.
    """
    flagged = {"flag": True}
    formatter = {"flag": str}
    query_formatter = {"flag": lambda v: "flag=%s" % v}
    headers, data = table.stats._get_values_counts(
        ["flag"], {}, False, formatter, query_formatter, "?")
    label = table.random({"n": {"$lt": 50}})
    return {
        "column_counts": table.stats.column_counts("flag"),
        "numstats": dict(table.stats.numstats("n", ["flag"])),
        "values_counts": (sorted(headers), {k: dict(v) for k, v in data.items()}),
        "total_avg": table.stats._get_total_avg(["flag"], {}, False, False),
        "count": table.stats.count(flagged, record=True),
        "count_distinct": table.stats.count_distinct("n", flagged, record=True),
        "max": table.stats.max("n", flagged),
        "min": table.stats.min("n", flagged),
        "sum": table.stats.sum("n", flagged),
        "random": table.lucky({"label": label}, "n") < 50,
        "null_counts": table.stats.null_counts(),
    }


def _nothing_recorded(table):
    from psycodict.encoding import Json

    ccols, cvals = Json(["flag"]), Json([True])
    stats = table.stats
    assert stats._cached_count({"flag": True}) is None
    assert stats._cached_count({"n": {"$lt": 50}}) is None
    assert stats._cached_count_distinct(["n"], {"flag": True}) is None
    for kind in ("max", "min", "sum"):
        assert stats._cached_statistic("n", ccols, cvals, kind) == (False, None)
    assert not stats._has_stats(Json(["flag"]), Json([]), Json([]), None)
    assert not stats._has_numstats(Json(["n"]), Json(["flag"]), Json([]), None)


@pytest.mark.parametrize("mode", ["writer open", "repeatable read"])
def test_a_skipped_recording_does_not_change_the_answer(cached_table, other_handle, mode):
    """
    Whatever stops a reader recording -- a writer's transaction holding the
    lock, or a snapshot the check cannot see past -- it still answers with
    what it computed, exactly as a cache read would have given it.
    """
    reader = twin(cached_table, other_handle)
    reader.stats.saving = True
    if mode == "writer open":
        with DelayCommit(cached_table):
            cached_table._break_stats()
            answers = _every_answer(reader)
            _nothing_recorded(cached_table)
    else:
        reader._execute(SQL(
            "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        with DelayCommit(reader):
            answers = _every_answer(reader)
        _nothing_recorded(cached_table)

    from psycodict.encoding import Json

    # The same calls, now free to record, read back what they stored.
    expected = _every_answer(cached_table)
    assert cached_table.stats._has_stats(Json(["flag"]), Json([]), Json([]), None)
    assert answers == expected
    assert answers["column_counts"] == {True: NFLAGGED, False: 200 - NFLAGGED}


def _run(fn, failures):
    """``fn`` in a thread, its exception (if any) appended to ``failures``."""
    def body():
        try:
            fn()
        except Exception as err:  # pragma: no cover - reported by the caller
            failures.append(err)
    thread = threading.Thread(target=body)
    thread.start()
    return thread


def test_recording_inside_callers_transactions_does_not_deadlock_their_writes(
    cached_table, other_handle
):
    """
    Two callers each record on a miss and then write disjoint rows, all in
    their own transactions.  A shared lock kept from the recording would make
    each write's exclusive lock wait for the other: a deadlock.
    """
    other = twin(cached_table, other_handle)
    other.stats.saving = True
    barrier = threading.Barrier(2, timeout=TIMEOUT)
    failures = []

    def caller(table, i):
        def body():
            with DelayCommit(table):
                table.stats.count({"n": i}, record=True)
                table.stats.max("x", {"n": i})
                barrier.wait()
                table.update({"label": "l%d" % i}, {"x": 0.25}, restat=False)
        return body

    threads = [_run(caller(cached_table, 1), failures), _run(caller(other, 2), failures)]
    for thread in threads:
        thread.join(TIMEOUT)
    assert not any(thread.is_alive() for thread in threads)
    assert not failures, failures


def test_insert_many_reindexing_does_not_deadlock_a_refresh(cached_table, other_handle):
    """
    Dropping the primary key locks the live table; the refresh, holding the
    stats lock, waits to read it.  The writer must hold the stats lock before
    it touches the table, so that the refresh waits for it instead.
    """
    writer = twin(cached_table, other_handle)
    original = writer.drop_pkeys
    reached, go = threading.Event(), threading.Event()

    def pause(*args, **kwds):
        result = original(*args, **kwds)
        reached.set()
        go.wait(TIMEOUT)
        return result

    writer.drop_pkeys = pause
    failures = []
    write = _run(lambda: writer.insert_many(
        [sample_row(1000 + i) for i in range(3)], reindex=True, restat=False), failures)
    refresh = None
    try:
        assert reached.wait(TIMEOUT)
        pid = cached_table.conn.info.backend_pid
        refresh = _run(cached_table.stats.refresh_stats, failures)
        _wait_until_waiting(pid)
    finally:
        go.set()
        write.join(TIMEOUT)
        if refresh is not None:
            refresh.join(TIMEOUT)
    assert not write.is_alive() and not refresh.is_alive()
    assert not failures, failures


def test_an_update_does_not_deadlock_a_drop_column(cached_table, other_handle):
    """
    Both pass their preflight; the update then holds its row locks, and
    drop_column waits for them in ALTER TABLE.  The update must already hold
    the stats lock by then, so that drop_column waits for it first instead.
    """
    cached_table.add_column("spare", "integer")
    writer = twin(cached_table, other_handle)
    dropper_checked, dropper_go = threading.Event(), threading.Event()
    writer_reached, writer_go = threading.Event(), threading.Event()

    original_check = cached_table._check_locks

    def check_then_pause(*args, **kwds):
        result = original_check(*args, **kwds)
        dropper_checked.set()
        dropper_go.wait(TIMEOUT)
        return result

    original_break = writer._break_order

    def pause_then_break(*args, **kwds):
        writer_reached.set()
        writer_go.wait(TIMEOUT)
        return original_break(*args, **kwds)

    cached_table._check_locks = check_then_pause
    writer._break_order = pause_then_break
    failures = []
    drop = _run(lambda: cached_table.drop_column("spare", force=True), failures)
    write = None
    try:
        assert dropper_checked.wait(TIMEOUT)
        write = _run(lambda: writer.update({"label": "l1"}, {"x": 0.25}, restat=False), failures)
        assert writer_reached.wait(TIMEOUT)
        pid = cached_table.conn.info.backend_pid
        dropper_go.set()
        _wait_until_waiting(pid)
    finally:
        dropper_go.set()
        writer_go.set()
        drop.join(TIMEOUT)
        if write is not None:
            write.join(TIMEOUT)
        del cached_table._check_locks
    assert not drop.is_alive() and not write.is_alive()
    assert not failures, failures
    assert "spare" not in cached_table.search_cols


def _small_table(table_factory, values):
    table = table_factory()
    table.insert_many([dict(sample_row(i), n=v) for i, v in enumerate(values)])
    table.stats.saving = True
    return table


def _values_counts(table, constraint, buckets=None):
    _, data = table.stats._get_values_counts(
        ["n"], constraint, False, {"n": str}, {"n": lambda v: "n=%s" % v}, "?",
        buckets=buckets)
    return {key: value["count"] for key, value in data.items()}


def test_a_family_answer_is_not_mixed_with_a_later_cache(
    table_factory, config, monkeypatch
):
    """
    The reader's family is built from the data before a write and is not
    stored; the writer then stores the family for the data after it.  The
    answer must be one or the other, never both merged.
    """
    from psycodict.database import PostgresDatabase

    table = _small_table(table_factory, [1, 2, 2])
    other = PostgresDatabase(config=config)
    try:
        reader = other[table.search_table]
        reader.stats.saving = True
        original = reader.stats._compute_stats

        def compute_then_write(*args, **kwds):
            rows = list(original(*args, **kwds))
            table.update({"n": 1}, {"n": 3}, restat=False)
            table.stats.add_stats(["n"])
            return rows

        monkeypatch.setattr(reader.stats, "_compute_stats", compute_then_write)
        answer = _values_counts(reader, {})
    finally:
        other.conn.close()
    assert answer in ({"1": 1, "2": 2}, {"2": 2, "3": 1})


def test_an_unstored_bucket_answer_keeps_the_constraint(table_factory, other_handle):
    table = _small_table(table_factory, [1, 2, 2])
    reader = twin(table, other_handle)
    reader.stats.saving = True
    reader._execute(SQL(
        "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    with DelayCommit(reader):  # nothing can be recorded here
        answer = _values_counts(reader, {"n": 1}, buckets={"n": ["1", "2"]})
    assert answer == {"1": 1}


@pytest.mark.parametrize("builder", ["add_stats", "add_numstats"])
def test_an_explicit_build_does_not_publish_an_older_snapshot(
    cached_table, other_handle, builder
):
    """
    Taking the writer's lock does not move a REPEATABLE READ snapshot taken
    before it; an explicit build from such a snapshot must fail rather than
    store a family a committed write has made stale.
    """
    from psycopg import DatabaseError

    builder_table = twin(cached_table, other_handle)
    builder_table._execute(SQL(
        "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    with pytest.raises(DatabaseError):
        with DelayCommit(builder_table):
            builder_table._execute(SQL("SELECT COUNT(*) FROM {0}").format(
                Identifier(builder_table.search_table)))
            cached_table.update({"label": "l198"}, {"flag": False}, restat=True)
            if builder == "add_stats":
                builder_table.stats.add_stats(["flag"])
            else:
                builder_table.stats.add_numstats("n", ["flag"])

    if builder == "add_stats":
        assert cached_table.stats.quick_count({"flag": True}) in (None, NFLAGGED - 1)
        assert cached_table.stats.column_counts("flag")[True] == NFLAGGED - 1
    else:
        assert cached_table.stats.numstats("n", ["flag"])[(True,)]["max"] == 195


def test_holding_the_writer_lock_does_not_validate_an_older_snapshot(
    cached_table, other_handle
):
    """
    A caller's transaction holding the exclusive lock records on a miss only
    if its snapshot is current: under READ COMMITTED, or once it has itself
    written the meta_tables row (which would have failed on a stale snapshot).
    """
    query = {"flag": True}
    reader = twin(cached_table, other_handle)
    reader.stats.saving = True
    reader._execute(SQL(
        "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    with DelayCommit(reader):
        reader._execute(SQL("SELECT 1"))
        cached_table.update({"label": "l0"}, {"flag": False}, restat=True)
        reader._lock_stats_recorders(reader.search_table)
        assert reader.stats.count(query, record=True) == NFLAGGED

    truth = cached_table.stats._slow_count(query, record=False)
    assert truth == NFLAGGED - 1
    assert cached_table.stats.quick_count(query) in (None, truth)


@pytest.mark.parametrize("cols,buckets", [
    (["flag", "n"], {"n": ["1-2", "100-200"]}),
    (["n", "flag"], {"n": ["1", "2", "99"]}),
])
def test_an_empty_bucket_does_not_recompute_the_others(
    table_factory, monkeypatch, cols, buckets
):
    table = _small_table(table_factory, [1, 2, 2])
    calls = []
    original = table.stats._compute_stats

    def counted(*args, **kwds):
        calls.append(args)
        return original(*args, **kwds)

    monkeypatch.setattr(table.stats, "_compute_stats", counted)
    formatter = {col: str for col in cols}
    query_formatter = {col: (lambda v: "x=%s" % v) for col in cols}
    answers = []
    for _ in range(3):
        del calls[:]
        answers.append(table.stats._get_values_counts(
            cols, {}, False, formatter, query_formatter, "?", buckets=buckets))
    assert calls == []
    assert answers[1] == answers[2]


@pytest.mark.parametrize("builder", ["add_stats", "add_numstats"])
def test_a_builder_in_a_transaction_does_not_deadlock_drop_table(
    cached_table, other_handle, builder
):
    """
    The builder's first look at the cache must come after the writer's lock:
    otherwise it holds the stats relation while drop_table, holding the lock,
    waits to drop it, and then waits for the lock itself.
    """
    name = cached_table.search_table
    hook = "_has_stats" if builder == "add_stats" else "_has_numstats"
    original = getattr(cached_table.stats, hook)
    reached, go = threading.Event(), threading.Event()

    def pause(*args, **kwds):
        result = original(*args, **kwds)
        reached.set()
        go.wait(TIMEOUT)
        return result

    setattr(cached_table.stats, hook, pause)

    def build():
        with DelayCommit(cached_table):
            if builder == "add_stats":
                cached_table.stats.add_stats(["flag"])
            else:
                cached_table.stats.add_numstats("n", ["flag"])

    failures = []
    build_thread = _run(build, failures)
    drop_thread = None
    try:
        assert reached.wait(TIMEOUT)
        other_handle.refresh_tables()
        pid = other_handle.conn.info.backend_pid
        drop_thread = _run(lambda: other_handle.drop_table(name, force=True), failures)
        _wait_until_waiting(pid)
    finally:
        go.set()
        build_thread.join(TIMEOUT)
        if drop_thread is not None:
            drop_thread.join(TIMEOUT)
        delattr(cached_table.stats, hook)
    assert not build_thread.is_alive() and not drop_thread.is_alive()
    assert not failures, failures
    assert not cached_table._table_exists(name)
