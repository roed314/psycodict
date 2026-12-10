# -*- coding: utf-8 -*-
"""
``update_from_file`` in its non-inplace form builds a replacement search table
and swaps it in.  When ``restat`` is requested it also recomputes the counts
and statistics into ``_tmp`` tables -- but those only reach the live names if
they are included in the final swap, which is what this file guards.
"""
import pytest

from conftest import sample_row


@pytest.fixture
def saving_table(table_factory):
    """A filled table whose stats object persists what it computes."""
    table = table_factory()
    table.insert_many([sample_row(i) for i in range(200)])
    table.stats.saving = True
    return table


def _write_flag_file(path, labels, value):
    """An update file setting ``flag`` to ``value`` for the given labels."""
    with open(path, "w") as F:
        F.write("label|flag\ntext|boolean\n\n")
        for label in labels:
            F.write("%s|%s\n" % (label, "t" if value else "f"))


def test_non_inplace_restat_publishes_refreshed_stats(saving_table, tmp_path):
    # A recorded stat that the update will invalidate: sample_row sets
    # flag = (i % 3 == 0), so 67 of the 200 rows start True.
    saving_table.stats.add_stats(["flag"])
    assert saving_table.stats.column_counts("flag") == {
        True: len([i for i in range(200) if i % 3 == 0]),
        False: len([i for i in range(200) if i % 3 != 0]),
    }

    # Flip every row to True, out of place, asking for a restat.
    datafile = str(tmp_path / "flags.txt")
    _write_flag_file(datafile, ["l%d" % i for i in range(200)], value=True)
    saving_table.update_from_file(datafile, "label", inplace=False, restat=True)

    # The refreshed counts must be live: every row is now True.  Before the
    # fix the swap covered only the search table, so the recomputed stats
    # stayed in the _tmp counts table and column_counts saw the stale split.
    assert list(saving_table.search({"flag": False}, "id")) == []
    assert saving_table.stats.column_counts("flag") == {True: 200}

    # ...and the _tmp counts/stats tables must not be left orphaned (they are
    # exactly what #95's leftover check would later trip over).
    assert not saving_table._table_exists(saving_table.stats.counts + "_tmp")
    assert not saving_table._table_exists(saving_table.stats.stats + "_tmp")


def test_non_inplace_without_restat_leaves_no_tmp_stats(saving_table, tmp_path):
    # The no-restat path must likewise leave nothing behind (it never builds
    # the _tmp stats tables, so there is nothing to swap either).
    saving_table.stats.add_stats(["flag"])
    datafile = str(tmp_path / "flags.txt")
    _write_flag_file(datafile, ["l%d" % i for i in range(200)], value=True)
    saving_table.update_from_file(datafile, "label", inplace=False, restat=False)

    assert list(saving_table.search({"flag": False}, "id")) == []
    assert not saving_table._table_exists(saving_table.stats.counts + "_tmp")
    assert not saving_table._table_exists(saving_table.stats.stats + "_tmp")


def test_non_inplace_restat_keeps_counts_indexes(saving_table, tmp_path):
    # A production counts table carries the standard lookup indexes (reload
    # builds them).  The non-inplace restat swap clones the counts table with a
    # bare LIKE, which copies no indexes, so unless they are rebuilt on the
    # _tmp table before the swap the indexed live counts table is replaced by
    # an unindexed one and cached-count lookups degrade to sequential scans.
    from psycodict.table import _counts_indexes

    saving_table.stats.add_stats(["flag"])

    # Establish the counts indexes the way a prior reload would have, and
    # confirm they are present before the update.
    counts = saving_table.search_table + "_counts"
    index_names = [idx["name"].format(counts) for idx in _counts_indexes]
    saving_table._create_counts_indexes()
    assert all(saving_table._relation_exists(name) for name in index_names)

    datafile = str(tmp_path / "flags.txt")
    _write_flag_file(datafile, ["l%d" % i for i in range(200)], value=True)
    saving_table.update_from_file(datafile, "label", inplace=False, restat=True)

    # The live counts indexes must survive the swap.
    for name in index_names:
        assert saving_table._relation_exists(name), (
            "counts index %s missing after non-inplace restat update" % name
        )


@pytest.fixture
def hook_calls(saving_table, monkeypatch):
    """
    Stub the write hooks: ``_check_locks`` returns a fixed logid and every
    ``_log_db_change`` call is recorded, the way a downstream override that
    reserves resources in ``_check_locks`` would see them.
    """
    calls = []
    monkeypatch.setattr(saving_table, "_check_locks", lambda *args, **kwds: 17)
    monkeypatch.setattr(saving_table, "_log_db_change", lambda **kwds: calls.append(kwds))
    return calls


@pytest.mark.parametrize("inplace", [True, False])
def test_failed_update_reports_its_logid(saving_table, hook_calls, tmp_path, inplace):
    # label is not the first column, so the update fails after _check_locks.
    datafile = str(tmp_path / "bad.txt")
    with open(datafile, "w") as F:
        F.write("flag|label\nboolean|text\n\nt|l0\n")
    with pytest.raises(ValueError, match="must be the first column"):
        saving_table.update_from_file(datafile, "label", inplace=inplace)
    assert [(c["operation"], c["logid"], c["aborted"]) for c in hook_calls] == [("file_update", 17, True)]


def test_update_reports_its_logid_and_keeps_default(saving_table, hook_calls, tmp_path):
    import inspect

    datafile = str(tmp_path / "flags.txt")
    _write_flag_file(datafile, ["l0"], value=True)
    saving_table.update_from_file(datafile, "label", inplace=True)
    assert [(c["operation"], c["logid"], c["aborted"]) for c in hook_calls] == [("file_update", 17, False)]
    default = inspect.signature(type(saving_table).update_from_file).parameters["logging"].default
    assert default == {"operation": "file_update"}
