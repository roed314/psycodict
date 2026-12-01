# -*- coding: utf-8 -*-
"""
``resort()`` rebuilds the table so ascending id follows the configured sort.

Before rc3 it was a disabled no-op (``print("resorting disabled"); return None``)
because the old implementation renumbered every id in place, which stalls
replication and does not lay the rows out on disk in order.  It is now a
physical rebuild through reload's machinery, and the row-level writes that used
to accept a ``resort=`` flag reject ``resort=True`` and point at it.
"""
import pytest

from psycopg.sql import SQL, Identifier

from conftest import sample_row
from psycodict.base import export_format_line


def ids_in_disk_order(table):
    """
    The ids in physical (heap) order -- ``ctid`` follows the on-disk layout.
    A resorted table must have these ascending, not just the logical ids.
    """
    cur = table._execute(
        SQL("SELECT id FROM {0} ORDER BY ctid").format(Identifier(table.search_table))
    )
    return [rec[0] for rec in cur]


@pytest.fixture
def shuffled_table(table_factory):
    """
    An id_ordered table sorted by ``n`` whose rows were inserted in an order
    that does *not* match ``n``, so its ids do not follow the sort.
    """
    table = table_factory(sort=["n"])
    order = [3, 0, 4, 1, 2, 7, 5, 6, 9, 8]
    table.insert_many([sample_row(i) for i in order])
    table.stats.saving = True
    return table


def test_resort_puts_ids_in_sort_order(shuffled_table):
    table = shuffled_table
    # before: id order does not match n order
    by_id = [rec["n"] for rec in table.search({}, ["n"], sort=[["id", 1]])]
    assert by_id != sorted(by_id)

    assert table.resort() is True

    by_id = [rec["n"] for rec in table.search({}, ["n"], sort=[["id", 1]])]
    assert by_id == sorted(by_id)


def test_resort_assigns_contiguous_ids_from_one(shuffled_table):
    shuffled_table.resort()
    ids = sorted(rec["id"] for rec in shuffled_table.search({}, ["id"]))
    assert ids == list(range(1, len(ids) + 1))


def test_resort_lays_rows_out_on_disk_in_order(shuffled_table):
    """
    The point of id-ordering is sequential disk reads: an in-place renumber
    would leave the heap order untouched.  A rebuild must not.
    """
    shuffled_table.resort()
    assert ids_in_disk_order(shuffled_table) == sorted(
        ids_in_disk_order(shuffled_table)
    )


def test_resort_marks_the_table_ordered(shuffled_table):
    shuffled_table._break_order()
    assert shuffled_table._out_of_order is True
    shuffled_table.resort()
    assert shuffled_table._id_ordered is True
    assert shuffled_table._out_of_order is False
    # and persisted
    cur = shuffled_table._execute(
        SQL("SELECT id_ordered, out_of_order FROM meta_tables WHERE name = %s"),
        [shuffled_table.search_table],
    )
    assert cur.fetchone() == (True, False)


def test_resort_preserves_the_data(shuffled_table):
    before = {rec["n"]: rec["label"] for rec in shuffled_table.search({}, ["n", "label"])}
    shuffled_table.resort()
    after = {rec["n"]: rec["label"] for rec in shuffled_table.search({}, ["n", "label"])}
    assert before == after
    assert shuffled_table.count() == len(before)


def test_resort_keeps_a_backup(shuffled_table):
    shuffled_table.resort()
    # reload keeps the previous table as _old1
    assert shuffled_table._table_exists(shuffled_table.search_table + "_old1")


def test_resort_rebuilds_indexes(shuffled_table):
    shuffled_table.resort()
    built = set(shuffled_table._list_built_indexes())
    assert shuffled_table.search_table + "_pkey" in built


def test_resort_reports_nothing_to_do_when_already_ordered(shuffled_table):
    shuffled_table.resort()
    # a second resort with the table already ordered does nothing
    assert shuffled_table.resort() is False


def test_resort_force_rebuilds_even_when_ordered(shuffled_table):
    shuffled_table.resort()
    assert shuffled_table.resort(force=True) is True


def test_resort_requires_id_ordered(table_factory):
    table = table_factory(sort=["n"], id_ordered=False)
    table.insert_many([sample_row(i) for i in range(5)])
    with pytest.raises(ValueError, match="id_ordered"):
        table.resort()


def test_resort_requires_a_sort(table_factory):
    table = table_factory(sort=["n"])
    table.set_sort(None)
    table.insert_many([sample_row(i) for i in range(5)])
    with pytest.raises(ValueError, match="id_ordered|sort"):
        table.resort()


def test_resort_handles_a_descending_sort(table_factory):
    table = table_factory(sort=[("n", -1)])
    table.insert_many([sample_row(i) for i in [2, 0, 4, 1, 3]])
    table.resort()
    by_id = [rec["n"] for rec in table.search({}, ["n"], sort=[["id", 1]])]
    assert by_id == sorted(by_id, reverse=True)


def test_resort_on_an_empty_table(table_factory):
    table = table_factory(sort=["n"])
    table._break_order()
    assert table.resort() is True
    assert table.count() == 0


def test_resort_does_not_recurse_through_reload(shuffled_table, monkeypatch):
    """
    resort() reuses reload, and reload must renumber via the private helper,
    not by calling public resort() again.
    """
    calls = {"resort": 0}
    original = type(shuffled_table).resort

    def counting(self, *a, **k):
        calls["resort"] += 1
        return original(self, *a, **k)

    monkeypatch.setattr(type(shuffled_table), "resort", counting)
    shuffled_table.resort()
    assert calls["resort"] == 1  # the outer call only; reload did not re-enter


# ---------------------------------------------------------------------------
# reload still establishes order through the rebuild helper
# ---------------------------------------------------------------------------

def test_reload_orders_a_no_id_file(table_factory, tmp_path):
    table = table_factory(sort=["n"])
    table.insert_many([sample_row(i) for i in [4, 1, 3, 0, 2]])
    dump = tmp_path / "d.txt"
    table.copy_to(str(dump), include_id=False)
    table.reload(str(dump), resort=True)
    by_id = [rec["n"] for rec in table.search({}, ["n"], sort=[["id", 1]])]
    assert by_id == sorted(by_id)
    assert table._out_of_order is False


# ---------------------------------------------------------------------------
# the rebuild follows the relation it is actually rebuilding
#
# Under reload(adjust_schema=True) the _tmp relation is built from the data
# file's header, so it need not have the columns of the live table object.
# ---------------------------------------------------------------------------

def _reload_file(path, header, types, rows, sep="|"):
    """
    A reload search file: names, types, a blank line, then the rows.
    """
    with open(path, "w") as F:
        F.write(sep.join(header) + "\n")
        F.write(sep.join(types) + "\n\n")
        for row in rows:
            F.write(sep.join(row) + "\n")
    return str(path)


ROW_ORDER = [3, 1, 4, 0, 2]


@pytest.fixture
def two_col_table(table_factory):
    """
    A small id_ordered table sorted by ``n``, with rows loaded out of order.
    """
    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": i, "label": "l%d" % i} for i in ROW_ORDER])
    return table


@pytest.fixture
def three_col_table(table_factory):
    """
    The same, plus an ``extra`` column running against ``n``.
    """
    table = table_factory(
        columns=[("n", "integer"), ("label", "text"), ("extra", "text")], sort=["n"]
    )
    table.insert_many(
        [{"n": i, "label": "l%d" % i, "extra": "e%d" % (4 - i)} for i in ROW_ORDER]
    )
    return table


def test_adjusted_schema_reload_preserves_an_added_column(db, two_col_table, tmp_path):
    """
    A column the file adds exists in the _tmp relation but not in the live
    table object.  Copying the rows by the object's columns dropped it from
    the INSERT, so every value loaded from the file came back NULL.
    """
    name = two_col_table.search_table
    path = _reload_file(
        tmp_path / "d.txt",
        ["n", "label", "extra"],
        ["integer", "text", "text"],
        [[str(i), "l%d" % i, "e%d" % i] for i in ROW_ORDER],
    )
    two_col_table.reload(path, adjust_schema=True, resort=True)

    table = db[name]
    rows = list(table.search({}, projection=["n", "label", "extra"], sort=[["id", 1]]))
    assert [rec["n"] for rec in rows] == [0, 1, 2, 3, 4]
    assert [rec["extra"] for rec in rows] == ["e0", "e1", "e2", "e3", "e4"]


def test_adjusted_schema_reload_can_drop_a_column(db, three_col_table, tmp_path):
    """
    And the other direction: a column the file leaves out is gone from the
    _tmp relation, so naming it in the copy failed with an undefined column.
    """
    name = three_col_table.search_table
    path = _reload_file(
        tmp_path / "d.txt",
        ["n", "label"],
        ["integer", "text"],
        [[str(i), "l%d" % i] for i in ROW_ORDER],
    )
    three_col_table.reload(path, adjust_schema=True, resort=True)

    table = db[name]
    assert "extra" not in table.search_cols
    rows = list(table.search({}, projection=["n", "label"], sort=[["id", 1]]))
    assert [rec["n"] for rec in rows] == [0, 1, 2, 3, 4]
    assert [rec["label"] for rec in rows] == ["l0", "l1", "l2", "l3", "l4"]


def _metafile_with_sort(table, tmp_path, sort_json, name="meta.txt"):
    """
    This table's metafile with its ``sort`` column replaced, still claiming
    to be ordered.
    """
    from psycodict.base import _meta_tables_cols

    path = tmp_path / name
    table.copy_to_meta(str(path))
    with open(path) as F:
        fields = F.read().rstrip("\n").split("|")
    fields[_meta_tables_cols.index("sort")] = sort_json
    fields[_meta_tables_cols.index("id_ordered")] = "t"
    fields[_meta_tables_cols.index("out_of_order")] = "f"
    with open(path, "w") as F:
        F.write("|".join(fields) + "\n")
    return str(path)


def test_a_metafile_reload_numbers_by_the_sort_it_installs(db, two_col_table, tmp_path):
    """
    A reload carrying a metafile replaces the sort.  Numbering the rows by the
    sort being replaced and then installing the new one asserts an ordering the
    ids do not have -- the metadata would claim ORDER BY id is ORDER BY extra
    while the ids in fact followed n.
    """
    name = two_col_table.search_table
    path = _reload_file(
        tmp_path / "d.txt",
        ["n", "label", "extra"],
        ["integer", "text", "text"],
        # extra runs against n, so ordering by one is visibly not the other
        [[str(i), "l%d" % i, "e%d" % (4 - i)] for i in ROW_ORDER],
    )
    metafile = _metafile_with_sort(two_col_table, tmp_path, '["extra"]')
    two_col_table.reload(path, metafile=metafile, adjust_schema=True, resort=True)

    table = db[name]
    assert table._sort_orig == ["extra"]
    rows = list(table.search({}, projection=["n", "extra"], sort=[["id", 1]]))
    # the added column survived the rebuild ...
    assert [rec["extra"] for rec in rows] == ["e0", "e1", "e2", "e3", "e4"]
    # ... and the ids follow the new sort, not the old one
    assert [rec["n"] for rec in rows] == [4, 3, 2, 1, 0]
    assert table._out_of_order is False

    from test_id_order_audit import audit

    assert audit.audit_table(db, name)[0] == "OK"


def test_a_metafile_reload_refuses_a_sort_the_imported_schema_lacks(db, three_col_table, tmp_path):
    """
    If the file and the metafile disagree -- the sort names a column the
    imported schema does not have -- say so before anything is dropped, rather
    than failing part way through the rebuild.
    """
    name = three_col_table.search_table
    before = list(three_col_table.search({}, projection=["n", "extra"], sort=[["n", 1]]))
    path = _reload_file(
        tmp_path / "d.txt",
        ["n", "label"],
        ["integer", "text"],
        [[str(i), "l%d" % i] for i in ROW_ORDER],
    )
    metafile = _metafile_with_sort(three_col_table, tmp_path, '["extra"]')
    with pytest.raises(ValueError, match="extra"):
        three_col_table.reload(path, metafile=metafile, adjust_schema=True, resort=True)

    # The live table is untouched, and no half-built relation is left behind.
    table = db[name]
    assert list(table.search({}, projection=["n", "extra"], sort=[["n", 1]])) == before
    assert not table._table_exists(name + "_tmp")


def test_resort_refuses_a_relation_with_no_columns_besides_id(db, table_factory):
    """
    An id-only table has nothing to sort by.  Building the copy from an empty
    column list would emit ``INSERT INTO t (id, ) SELECT ...``; refuse it with
    an explanation instead.
    """
    table = table_factory(columns=[("n", "integer")], label_col=None, sort=None)
    table.drop_column("n", force=True)
    assert table.search_cols == []

    with pytest.raises(ValueError, match="no columns besides id"):
        table._generate_sorted_ids(sort=["n"])
    # and through the public entry point it never gets that far
    with pytest.raises(ValueError, match="id_ordered"):
        table.resort()


def test_a_metafile_sort_may_be_a_direction_pair(db, two_col_table, tmp_path):
    """
    The sort arrives from the metafile as JSON, so a ``(column, -1)`` pair
    comes back as a two-element list rather than a tuple.
    """
    name = two_col_table.search_table
    path = _reload_file(
        tmp_path / "d.txt",
        ["n", "label"],
        ["integer", "text"],
        [[str(i), "l%d" % i] for i in ROW_ORDER],
    )
    metafile = _metafile_with_sort(two_col_table, tmp_path, '[["n", -1]]')
    two_col_table.reload(path, metafile=metafile, resort=True)

    table = db[name]
    assert table._sort_orig == [["n", -1]]
    assert [rec["n"] for rec in table.search({}, projection=["n"], sort=[["id", 1]])] == [
        4, 3, 2, 1, 0
    ]

    from test_id_order_audit import audit

    assert audit.audit_table(db, name)[0] == "OK"


def _leftover_relations(table):
    """
    Any _tmp or _resort relation belonging to this table.
    """
    name = table.search_table
    return [
        t for t in table._all_tablenames()
        if t.startswith(name) and (t.endswith("_tmp") or t.endswith("_resort"))
    ]


def test_a_metafile_may_not_claim_order_without_a_sort(db, two_col_table, tmp_path):
    """
    ``id_ordered = true`` with ``out_of_order = false`` and no sort describes
    an invariant nothing can satisfy: there is no sort for ascending id to
    follow.  Left alone the reload numbers the rows by the sort the metafile is
    *replacing* and then installs the combination the id-order audit reports as
    an error, so refuse it up front.
    """
    name = two_col_table.search_table
    before = list(two_col_table.search({}, projection=["n", "label"], sort=[["n", 1]]))
    was_out_of_order = two_col_table._out_of_order
    path = _reload_file(
        tmp_path / "d.txt",
        ["n", "label"],
        ["integer", "text"],
        [[str(i), "l%d" % i] for i in ROW_ORDER],
    )
    metafile = _metafile_with_sort(two_col_table, tmp_path, "\\N")

    with pytest.raises(ValueError, match="no sort"):
        two_col_table.reload(path, metafile=metafile, resort=True)

    # nothing was installed, rebuilt or left half-built
    table = db[name]
    assert table._sort_orig == ["n"]
    assert table._id_ordered is True
    assert table._out_of_order is was_out_of_order
    assert list(table.search({}, projection=["n", "label"], sort=[["n", 1]])) == before
    assert _leftover_relations(table) == []


def test_the_refusal_does_not_depend_on_resorting(db, two_col_table, tmp_path):
    """
    The renumbering is only half of it: without one, reload_meta installs the
    same impossible row.  A search file carrying ids resorts nothing, and the
    metafile must still be refused.
    """
    name = two_col_table.search_table
    path = str(tmp_path / "d.txt")
    two_col_table.copy_to(path)
    metafile = _metafile_with_sort(two_col_table, tmp_path, "\\N")

    with pytest.raises(ValueError, match="no sort"):
        two_col_table.reload(path, metafile=metafile, resort=False)

    table = db[name]
    assert table._sort_orig == ["n"]
    assert _leftover_relations(table) == []


def test_a_metafile_may_drop_the_sort_when_it_drops_the_ordering(db, two_col_table, tmp_path):
    """
    The coherent way to remove a sort: stop claiming to be id_ordered.  Only
    the impossible combination is refused, not every sortless metafile.
    """
    from psycodict.base import _meta_tables_cols

    name = two_col_table.search_table
    path = str(tmp_path / "d.txt")
    two_col_table.copy_to(path)
    metafile = tmp_path / "meta.txt"
    two_col_table.copy_to_meta(str(metafile))
    fields = open(metafile).read().rstrip("\n").split("|")
    fields[_meta_tables_cols.index("sort")] = "\\N"
    fields[_meta_tables_cols.index("id_ordered")] = "f"
    fields[_meta_tables_cols.index("out_of_order")] = "f"
    with open(metafile, "w") as F:
        F.write("|".join(fields) + "\n")

    two_col_table.reload(path, metafile=str(metafile), resort=True)

    table = db[name]
    assert table._sort_orig is None
    assert table._id_ordered is False
    assert table.count() == len(ROW_ORDER)


def test_reload_never_installs_a_state_the_audit_calls_an_error(db, two_col_table, tmp_path):
    """
    The invariant behind the refusal, stated in the audit's own terms.
    """
    from test_id_order_audit import audit

    two_col_table.resort()
    name = two_col_table.search_table
    assert audit.audit_table(db, name)[0] == "OK"

    table = db[name]
    path = str(tmp_path / "d.txt")
    table.copy_to(path)
    metafile = _metafile_with_sort(table, tmp_path, "\\N")
    with pytest.raises(ValueError):
        table.reload(path, metafile=metafile, resort=True)

    # Had the metafile gone in, the table would be id_ordered with no sort,
    # which the audit reports as an error rather than as an ordering.
    assert audit.audit_table(db, name)[0] == "OK"


# ---------------------------------------------------------------------------
# the ordering metadata stays honest across revert, rollback and odd names
# ---------------------------------------------------------------------------

def _stored_order_flags(table):
    return table._execute(
        SQL("SELECT id_ordered, out_of_order FROM meta_tables WHERE name = %s"),
        [table.search_table],
    ).fetchone()


def test_reverting_a_resort_withdraws_its_ordering_claim(two_col_table):
    """
    reload_revert swaps the unordered backup back in; the flag resort() set
    described the rebuilt rows, so the default search must stop trusting id.
    """
    table = two_col_table
    assert table.resort() is True
    table.reload_revert()
    assert [rec["n"] for rec in table.search({}, ["n"])] == [0, 1, 2, 3, 4]
    assert _stored_order_flags(table) == (True, True)
    assert table.resort() is True


def test_a_rolled_back_update_does_not_suppress_later_order_breaks(db, table_factory, tmp_path):
    """
    The failed update set the cached out_of_order before its transaction
    rolled back; the next update touching the sort must still record it.
    """
    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": n, "label": "l%d" % n} for n in [1, 2, 3]])
    table.resort()
    table.create_constraint(["n"], "unique")
    bad = _reload_file(tmp_path / "bad.txt", ["label", "n"], ["text", "integer"], [["l1", "2"]])
    with pytest.raises(Exception):
        table.update_from_file(bad, "label", inplace=True, reindex=True)
    assert _stored_order_flags(table) == (True, False)

    good = _reload_file(tmp_path / "good.txt", ["label", "n"], ["text", "integer"], [["l1", "4"]])
    table.update_from_file(good, "label", inplace=True, reindex=True)
    assert _stored_order_flags(table) == (True, True)
    db.refresh_tables()
    assert [rec["n"] for rec in db[table.search_table].search({}, ["n"])] == [2, 3, 4]


def test_resort_accepts_a_sort_ending_in_id(table_factory):
    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": n % 2, "label": "l%d" % n} for n in [3, 0, 2, 1]])
    table.set_sort(["n", "id"])  # resorts
    assert _stored_order_flags(table) == (True, False)
    by_id = [rec["n"] for rec in table.search({}, ["n"], sort=[["id", 1]])]
    assert by_id == [0, 0, 1, 1]


def test_a_metafile_round_trips_a_sort_on_a_quoted_column_name(db, table_factory, tmp_path):
    """
    COPY escapes the backslash JSON puts before the quote, so the sort field
    has to be COPY-decoded before it is read as JSON.
    """
    col = 'a"b'
    table = table_factory(columns=[("n", "integer"), (col, "text")], label_col=None, sort=[col])
    table.insert_many([{"n": n, col: "v%d" % n} for n in [2, 0, 1]])
    data, meta = str(tmp_path / "d.txt"), str(tmp_path / "m.txt")
    table.copy_to(data)
    table.copy_to_meta(meta)
    table.reload(data, metafile=meta, resort=False)
    assert db[table.search_table]._sort_orig == [col]


# ---------------------------------------------------------------------------
# reloaded cache files must describe the rows, ids included
# ---------------------------------------------------------------------------

def _export(table, tmp_path, meta=False):
    files = {k: str(tmp_path / ("%s.txt" % k)) for k in ["search", "counts", "stats", "meta"]}
    table.copy_to(files["search"], countsfile=files["counts"], statsfile=files["stats"])
    if meta:
        table.copy_to_meta(files["meta"])
    return files


def _true_count(table, query):
    return table.stats._slow_count(query, record=False)


@pytest.fixture
def saving_pair(table_factory):
    """Rows with n = 20, 10 in id order, sorted by n, statistics saved."""
    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": 20, "label": "a"}, {"n": 10, "label": "b"}])
    table.stats.saving = True
    table.stats.refresh_stats()
    return table


def test_reload_keeps_an_exported_invalid_flag(db, saving_pair, tmp_path):
    query = {"n": 20}
    assert saving_pair.stats.count(query, record=True) == 1
    saving_pair.update({"n": 20}, {"n": 30}, restat=False)
    files = _export(saving_pair, tmp_path, meta=True)
    saving_pair.reload(files["search"], countsfile=files["counts"],
                       statsfile=files["stats"], metafile=files["meta"])
    table = db[saving_pair.search_table]
    assert table._stats_valid is False
    assert table.count(query) == _true_count(table, query) == 0


@pytest.mark.parametrize("restat", [None, True])
def test_renumbering_reload_does_not_serve_id_dependent_caches(db, saving_pair, tmp_path, restat):
    """
    The cache files were exported for the old ids; resort=True renumbers, so a
    count keyed on id no longer describes the rows.
    """
    query = {"id": saving_pair.lucky({"n": 20}, "id"), "n": 20}
    assert saving_pair.stats.count(query, record=True) == 1
    files = _export(saving_pair, tmp_path)
    with open(files["search"]) as F:
        assert F.readline() == export_format_line() + "\n"
    saving_pair.reload(files["search"], countsfile=files["counts"],
                       statsfile=files["stats"], resort=True, restat=restat)
    table = db[saving_pair.search_table]
    assert [(r["id"], r["n"]) for r in table.search({}, ["id", "n"], sort=["id"])] == [(1, 10), (2, 20)]
    assert query["id"] != 2
    assert table.count(query) == _true_count(table, query) == 0
    assert table._stats_valid is bool(restat)


def test_reload_without_renumbering_trusts_complete_cache_files(db, saving_pair, tmp_path):
    query = {"id": saving_pair.lucky({"n": 20}, "id"), "n": 20}
    assert saving_pair.stats.count(query, record=True) == 1
    files = _export(saving_pair, tmp_path)
    saving_pair.reload(files["search"], countsfile=files["counts"],
                       statsfile=files["stats"], resort=False)
    table = db[saving_pair.search_table]
    assert table._stats_valid is True
    assert table.count(query) == 1


# ---------------------------------------------------------------------------
# the cached ordering claim does not outlive a rolled-back transaction
# ---------------------------------------------------------------------------

def _two_out_of_order(table_factory):
    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": 2, "label": "b"}, {"n": 1, "label": "a"}])
    return table


def test_a_rolled_back_resort_is_not_cached_as_ordered(db, table_factory):
    from psycodict.utils import DelayCommit

    table = _two_out_of_order(table_factory)
    name = table.search_table
    with pytest.raises(RuntimeError):
        with DelayCommit(table):
            assert table.resort() is True
            raise RuntimeError
    assert _stored_order_flags(table) == (True, True)
    for handle in [table, db[name]]:
        assert [rec["n"] for rec in handle.search({}, ["n"])] == [1, 2]
    assert db[name].resort() is True
    assert [rec["n"] for rec in db[name].search({}, ["n"], sort=[["id", 1]])] == [1, 2]


def test_resort_reads_the_stored_flags_not_the_cached_ones(table_factory):
    table = _two_out_of_order(table_factory)
    table._out_of_order = False  # as a rollback elsewhere could leave it
    assert table.resort() is True
    assert _stored_order_flags(table) == (True, False)


# ---------------------------------------------------------------------------
# a descending id term cannot be followed by ascending ids
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sort", [[("n", 1), ("id", -1)], [("id", -1)], [["id", -1]]])
def test_set_sort_refuses_a_descending_id_when_id_ordered(table_factory, sort):
    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": 0, "label": c} for c in "abc"])
    before = _stored_order_flags(table)
    with pytest.raises(ValueError, match="descending"):
        table.set_sort(sort)
    assert table._sort_orig == ["n"]
    assert _stored_order_flags(table) == before


def test_a_descending_id_is_allowed_without_id_ordering(table_factory):
    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": 0, "label": c} for c in "abc"])
    table.set_sort([("n", 1), ("id", -1)], id_ordered=False)
    assert [rec["label"] for rec in table.search({}, ["label"])] == ["c", "b", "a"]


def test_a_metafile_may_not_claim_order_by_descending_id(db, two_col_table, tmp_path):
    path = str(tmp_path / "d.txt")
    two_col_table.copy_to(path, include_id=False)
    metafile = _metafile_with_sort(two_col_table, tmp_path, '[["id", -1]]')
    for resort in [True, False]:
        with pytest.raises(ValueError, match="descending"):
            two_col_table.reload(path, metafile=metafile, resort=resort)
        assert db[two_col_table.search_table]._sort_orig == ["n"]
        assert _leftover_relations(two_col_table) == []


# ---------------------------------------------------------------------------
# rollback hooks live exactly as long as the transaction they describe
# ---------------------------------------------------------------------------

def _defaults(handle):
    return [rec["n"] for rec in handle.search({}, ["n"])]


def test_rollback_hooks_do_not_outlive_an_autocommit(db, two_col_table, tmp_path):
    from psycodict.utils import DelayCommit

    name = two_col_table.search_table
    path = _reload_file(
        tmp_path / "d.txt", ["n", "label", "extra"], ["integer", "text", "text"],
        [[str(i), "l%d" % i, "e%d" % i] for i in ROW_ORDER],
    )
    with DelayCommit(two_col_table, final_commit=False):
        two_col_table.reload(path, adjust_schema=True)
    db[name].lucky({}, "n")  # commits, outside any DelayCommit
    with pytest.raises(RuntimeError):
        with DelayCommit(db[name]):
            raise RuntimeError
    assert "extra" in db[name].search_cols
    assert db._rollback_hooks == []


def test_a_staged_abort_withdraws_the_order_it_rolled_back(db, table_factory):
    from psycodict.utils import DelayCommit

    table = _two_out_of_order(table_factory)
    other = table_factory()
    name = table.search_table
    with DelayCommit(table):
        assert table.resort() is True
        with pytest.raises(RuntimeError):
            with other.staged():
                raise RuntimeError
    assert _stored_order_flags(table) == (True, True)
    assert _defaults(table) == _defaults(db[name]) == [1, 2]


def test_a_failed_commit_withdraws_the_order_it_rolled_back(db, table_factory):
    import psycopg
    from psycodict.utils import DelayCommit

    table = _two_out_of_order(table_factory)
    name = table.search_table
    deferred = Identifier(name + "_deferred")
    table._execute(SQL("CREATE TABLE {0} (v integer UNIQUE DEFERRABLE INITIALLY DEFERRED)").format(deferred))
    try:
        with pytest.raises(psycopg.errors.UniqueViolation):
            with DelayCommit(table):
                assert table.resort() is True
                table._execute(SQL("INSERT INTO {0} VALUES (1), (1)").format(deferred))
        assert _stored_order_flags(table) == (True, True)
        assert _defaults(table) == _defaults(db[name]) == [1, 2]
        assert db._rollback_hooks == []
    finally:
        table._execute(SQL("DROP TABLE IF EXISTS {0}").format(deferred))


def test_a_rolled_back_set_sort_does_not_leave_its_sort_behind(db, table_factory):
    from test_id_order_audit import audit
    from psycodict.utils import DelayCommit

    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": 3, "label": "a"}, {"n": 1, "label": "c"}, {"n": 2, "label": "b"}])
    name = table.search_table
    with pytest.raises(RuntimeError):
        with DelayCommit(table):
            table.set_sort(["label"])
            raise RuntimeError
    assert table._sort_orig == db[name]._sort_orig == ["n"]
    assert db[name].resort() is True
    assert _defaults(db[name]) == [1, 2, 3]
    assert audit.audit_table(db, name)[0] == "OK"


def test_resort_follows_the_stored_sort_not_the_cached_one(db, table_factory):
    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": 3, "label": "a"}, {"n": 1, "label": "c"}, {"n": 2, "label": "b"}])
    table._set_sort(["label"])  # as a rollback elsewhere could leave it
    assert table.resort() is True
    assert table._sort_orig == ["n"]
    assert _defaults(table) == [1, 2, 3]


# ---------------------------------------------------------------------------
# a transaction lost with its connection, and a sort read by resort
# ---------------------------------------------------------------------------

def test_a_connection_reset_withdraws_the_order_it_lost(db, table_factory):
    from psycodict.utils import DelayCommit

    table = _two_out_of_order(table_factory)
    name = table.search_table
    with DelayCommit(table):
        assert table.resort() is True
        db.reset_connection()
    assert _stored_order_flags(table) == (True, True)
    assert _defaults(table) == _defaults(db[name]) == [1, 2]


def test_a_reconnect_after_a_killed_backend_withdraws_the_order_it_lost(db, table_factory):
    import psycopg
    from conftest import _connection_kwargs
    from psycodict.utils import DelayCommit

    table = _two_out_of_order(table_factory)
    name = table.search_table
    with DelayCommit(table, final_commit=False):
        assert table.resort() is True
    pid = db.conn.info.backend_pid
    with psycopg.connect(autocommit=True, **_connection_kwargs()) as killer:
        killer.execute("SELECT pg_terminate_backend(%s)", [pid])
    db[name].count()  # reconnects and retries, committing on the new connection
    assert _stored_order_flags(table) == (True, True)
    assert _defaults(table) == _defaults(db[name]) == [1, 2]
    assert db._rollback_hooks == []


def test_a_rolled_back_resort_does_not_leave_the_sort_it_read(db, table_factory, tmp_path):
    from psycodict.utils import DelayCommit

    table = table_factory(columns=[("n", "integer"), ("label", "text")], sort=["n"])
    table.insert_many([{"n": 3, "label": "a"}, {"n": 1, "label": "c"}, {"n": 2, "label": "b"}])
    name = table.search_table
    metafile = _metafile_with_sort(table, tmp_path, '["label"]')
    with pytest.raises(RuntimeError):
        with DelayCommit(table):
            table.reload_meta(metafile)
            assert table.resort(force=True) is True
            raise RuntimeError
    assert table._sort_orig == db[name]._sort_orig == ["n"]
    assert _defaults(db[name]) == [1, 2, 3]
