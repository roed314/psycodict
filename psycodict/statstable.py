# -*- coding: utf-8 -*-
"""
Precomputed counts and statistics for a search table.

:class:`PostgresStatsTable`, available as ``table.stats``, records the
number of rows matching queries (in an auxiliary ``_counts`` table) and
statistics -- minimum, maximum, average, totals -- on numerical columns
(in a ``_stats`` table), so that count displays and statistics pages need
not rescan large tables.  Statistics are added with ``add_stats`` and
``add_numstats``, kept current by the data management methods of
:class:`~psycodict.table.PostgresTable`, and read back with ``count``,
``quick_count``, ``max``, ``column_counts``, ``numstats`` and friends.
"""
import itertools
import logging
import math
import time
from collections import defaultdict, namedtuple
from contextlib import contextmanager

from psycopg import DatabaseError
from psycopg.pq import TransactionStatus
from psycopg.sql import SQL, Identifier, Literal

from .base import PostgresBase
from .validation import array_cast_type_sql, physical_table_name
from .encoding import Json, numeric_converter
from .utils import DelayCommit, KeyedDefaultDict, make_tuple

# The supported public API of this module: the names psycodict promises to
# keep across 1.x.  Other non-underscore names are implementation that may
# change; see Versioning.md.
__all__ = [
    "PostgresStatsTable",
]

# What a family builder computed: whether it was stored, and the counts and
# stats rows, in the form they are inserted in.
BuiltFamily = namedtuple("BuiltFamily", ["stored", "counts", "stats"])

# The following is used in bucketing for statistics
pg_to_py = {}
for typ in [
    "int2",
    "smallint",
    "smallserial",
    "serial2",
    "int4",
    "int",
    "integer",
    "serial",
    "serial4",
    "int8",
    "bigint",
    "bigserial",
    "serial8",
]:
    pg_to_py[typ] = int
for typ in ["numeric", "decimal"]:
    pg_to_py[typ] = numeric_converter
for typ in ["float4", "real", "float8", "double precision"]:
    pg_to_py[typ] = float
for typ in ["text", "char", "character", "character varying", "varchar"]:
    pg_to_py[typ] = str


class PostgresStatsTable(PostgresBase):
    """
    This object is used for storing statistics and counts for a search table,
    available as the ``stats`` attribute of a
    :class:`~psycodict.searchtable.PostgresSearchTable`.

    For each search table (e.g. ec_curvedata), there are two auxiliary tables supporting
    statistics functionality.  The counts table (e.g. ec_curvedata_counts) records
    the number of rows in the search table that satisfy a particular query.
    These counts are used by the website to display the number of matches on a
    search results page, and is also used on statistics pages and some browse pages.
    The stats table (e.g. ec_curvedata_stats) is used to record minimum, maximum and
    average values taken on by a numerical column (possibly over rows subject to some
    constraint).

    The stats table also serves a second purpose.  When displaying statistics for a
    section of the website, we often want to compute counts over all possible
    values of a set of columns.  For example, we might compute the number of
    elliptic curves with each possible torsion structure, or statistics on the
    conductor norm for elliptic curves over each number field.  The ``add_stats``
    and ``add_numstats`` methods provide these features, and when they are called
    a row is added to the stats table recording that these statistics were computed.

    We are only able to store counts and statistics in this way because our tables
    rarely change.  When we do make a change, statistics need to be updated.  This
    is done using the ``refresh_statistics`` method, which is called by default
    by the data management methods of ``PostgresTable`` like ``reload`` or ``copy_from``.
    As a consequence, once statistics are added, they do not need to be manually
    updated.

    The backend functionality of this object supports the StatsDisplay object
    available in the LMFDB (``lmfdb.utils.display_stats``).  See that module
    for more details on making a statistics page for a section of the LMFDB.
    In particular, the interface there has the capacity to automatically call
    ``add_stats`` so that viewing an appropriate stats page
    (e.g. beta.lmfdb.org/ModularForm/GL2/Q/holomorphic/stats) is sufficient to
    add the necessary statistics to the stats and counts tables.  The methods
    ``_get_values_counts`` and ``_get_total_avg`` exist to support the
    ``StatsDisplay`` object.

    Once statistics have been added, they are accessed using the following functions:

    - ``quick_count`` -- count the number of rows satisfying a query,
      returning None if not already cached.
    - ``count`` -- count the number of rows satisfying a query, computing and
      storing the result if not yet cached.
    - ``max`` -- returns the maximum value attained by a column, computing and
      storing the result if not yet cached.
    - ``column_counts`` -- provides all counts stored for a given column or
      set of columns.  This will be much faster than calling ``count``
      repeatedly.  If ``add_stats`` has not been called, it will do so.
    - ``numstats`` -- provides numerical statistics on a single column,
      grouped by the values taken on by another set of columns.
    - ``extra_counts`` -- returns a dictionary giving counts that were added
      separately from an ``add_stats`` call (for example, via user requests
      on the website)
    - ``status`` -- prints a summary of the statistics currently stored.

    EXAMPLES:

    We add some statistics.  These specific commands aren't required in order to access stats,
    but they hopefully provide an example of how to add statistics that can be generalized to
    other tables.

    Adding statistics on degree::

        >>> nf = db.test_fields
        >>> nf.stats.add_stats(['degree'])
        True

    This makes counts available::

        >>> nf.stats.quick_count({'degree': 2})
        12
        >>> degrees = nf.stats.column_counts('degree')
        >>> degrees[3]
        9

    Adding numerical statistics on disc_abs, grouped by degree::

        >>> nf.stats.add_numstats('disc_abs', ['degree'])

    Once added, we can later retrieve the statistics::

        >>> dstats = nf.stats.numstats('disc_abs', ['degree'])

    And find the largest absolute discriminant of a cubic field in the table::

        >>> dstats[3,]['max']
        87

    You can also find this directly, but if you need the same kind of statistic many times
    then the ``numstats`` method will be faster::

        >>> nf.stats.max('disc_abs', {'degree': 3})
        87

    Counts recorded outside an ``add_stats`` call (for example by search
    pages displaying the number of results) are "extra" counts; recording
    them is opt-in, requiring ``saving`` on the stats table and
    ``record=True`` in the call.  You can see what extra counts are stored
    using the ``extra_counts`` method::

        >>> nf.stats.saving = True
        >>> nf.stats.count({'class_number': 3}, record=True)
        1
        >>> sorted(nf.stats.extra_counts())
        [('class_number',)]
        >>> nf.stats.extra_counts()[('class_number',)]
        [((3,), 1)]

    SCHEMA:

    The columns in a counts table are:

    - ``cols`` -- these are the columns specified in the query.  A list, stored as a jsonb.
    - ``values`` -- these could be numbers, or dictionaries giving a more complicated constraint.
      A list, of the same length as ``cols``, stored as a jsonb.
    - ``count`` -- the number of rows in the search table where the columns take on the given values.
    - ``extra`` -- false if the count was added in an ``add_stats`` method,
      true if it was added separately (such as by a request on a search results page).
    - ``split`` -- used when column values are arrays.  If true, then the array is split
      up before counting.  For example, when counting ramified primes,
      if split were false then [2,3,5] and [2,3,7] would count as separate values
      (there are 888280 number fields in the LMFDB with ramps = [2,3,5]).
      If split were true, then both [2,3,5] and [2,3,7] would contribute toward the count for 2.

    For example,
    ["ramps"], [[2, 3, 5]], 888280, t, f
    would record the count of number fields with ramps=[2, 3, 5], and
    ["ramps"], [2], 11372999, f, t
    would record the count of number fields with ramps containing 2.

    Rows are keyed by ``(cols, values, split)``: at most one row should be
    stored per key.  There is no unique index enforcing this, but
    ``add_stats`` and ``add_numstats`` replace any existing rows with the
    keys they insert -- whether recorded by a one-off count or by an
    overlapping statistics run -- rather than adding duplicates.

    The columns in a stats table are:

    - ``stat`` -- a text field giving the statistic type.  Currently, will be one of
      "max", "min", "avg", "total" (one such row for each add_stats call),
      "ntotal" (one such row for each add_numstats call), "split_total"
      (one such row for each add_stats call with split_list True).
    - ``cols`` -- the columns for which statistics are being computed.  Must have
      length 1 and be numerical in order to have "max", "min" or "avg"
    - ``constraint_cols`` -- columns in the constraint dictionary
    - ``constraint_values`` -- the values specified for the columns in ``ccols``
    - ``threshold`` -- NULL or an integer.  If specified, only value sets where the
      row count surpasses the threshold will be added to the counts table and
      counted toward min, max and avg statistics.

    BUCKETED STATS:

    Sometimes you want to add statistics on a column, but it takes on too many values.
    For example, you want to give an idea of the distribution of levels for classical
    modular forms, but there are thousands of possibilities.

    You can use the ``add_bucketed_counts`` in this circumstance.  You provide a
    dictionary whose keys are columns, and whose values are a list of strings giving intervals.
    Counts are computed with values grouped into intervals.

    EXAMPLES::

        >>> nf = db.test_fields
        >>> nf.stats.add_bucketed_counts(['disc_abs'], {'disc_abs': ['1-9', '10-49', '50-90']})

    You can now count certain ranges::

        >>> nf.stats.quick_count({'disc_abs': {'$gte': 10, '$lte': 49}})
        10

    But only those specified by the buckets::

        >>> nf.stats.quick_count({'disc_abs': {'$gte': 20, '$lte': 40}}) is None
        True

    INPUT:

    - ``table`` -- a ``PostgresTable`` object.
    - ``total`` -- an integer, the number of rows in the search table.  If not provided,
      it will be looked up or computed.
    """
    # By default we don't save counts.  You can inherit from this class and change
    # the following value to True, then set _stats_table_class_ to your new stats class on your table class
    saving = False

    def __init__(self, table, total=None):
        PostgresBase.__init__(self, table.search_table, table._db)
        self.table = table
        self.search_table = st = table.search_table
        # One formula for these, shared with creation, reload and cleanup: see
        # physical_table_name for why they are concatenated rather than
        # shortened.
        self.stats = physical_table_name(st, "stats")
        self.counts = physical_table_name(st, "counts")
        self._init_total(total)

    def _init_total(self, total=None):
        """
        Set the cached row count ``self.total`` from the given value, usually
        the ``total`` column of ``meta_tables``, computing it if that cache
        is empty.

        Called at startup and by ``PostgresTable._refresh``; compare
        ``_set_total``, which stores the result of a recount.
        """
        if total is None:
            # The physical row, not the maintained total: this runs precisely
            # when there is no maintained total to read.
            total = self._cached_count({})
            if total is None:
                total = self._slow_count({}, extra=False)
        self.total = total

    def _get_tablespace(self):
        # We use the same tablespace for stats and counts tables as for the main search table
        return self.table._get_tablespace()

    def _may_use_cache(self, suffix=""):
        """
        Whether a cached count or statistic may be used as an answer.

        ``stats_valid`` is an assertion that every cached nonempty-query count,
        distinct count and custom statistic for the live table agrees with the
        live data.  A write that does not refresh them clears it, and until a
        refresh restores it a cached row is a stale answer, not an answer -- so
        every lookup that would serve one is gated on it and reports a miss
        instead, leaving the caller to compute or recompute.

        The flag is read from ``meta_tables`` rather than from
        ``self.table._stats_valid``, which is a copy taken when the table
        object was built: another process invalidating or refreshing the table
        moves the row and not the copy, and the copy is what a second
        webserver process would otherwise be serving stale counts on the
        strength of.  The copy is refreshed from the row here, and remains
        advisory.

        The gated lookups do not call this.  A separate "is it valid" query
        followed by a cache query is still two snapshots, and another
        connection's write can commit between them; they inline
        :meth:`_cache_gate` instead, so that one statement reads both.  This
        is the readable form of the same question, for callers -- and tests --
        that want the flag itself.

        Two things are deliberately outside the rule:

        - the empty-query ``total``, which is maintained on every write and
          stays usable regardless (see :meth:`quick_count`);
        - a suffixed table.  A ``_tmp`` or ``_oldN`` copy carries its own
          counts and stats, built or loaded together with its data, and
          ``stats_valid`` says nothing about them.

        Reads that report what the cache *contains*, rather than answering a
        question about the data -- ``_status``, ``status``, ``extra_counts`` --
        are also not gated: ``refresh_stats`` uses them to discover what to
        recompute, so gating them would make an invalid table forget what
        statistics it is supposed to have.  Neither are the *physical* lookups
        (``_cached_count`` and friends), which ask whether a row with a given
        cache key exists rather than whether its value is an answer; cache
        maintenance runs on invalid tables by definition.

        The line this draws is whether a miss costs one bounded query or a
        rebuild.  ``quick_count``, ``quick_count_distinct`` and
        ``_quick_statistic`` each fall back to a single statement about the
        rows in question, so a miss is affordable and they are gated.
        ``_has_stats`` and ``_has_numstats`` decide whether a whole statistics
        family needs computing, and ``null_counts`` falls back to one full
        count *per search column*; gating those makes ``column_counts``,
        ``numstats`` and ``null_counts`` rebuild on every call with nothing to
        converge on, since only ``refresh_stats`` restores the flag.  Measured
        on the LMFDB, that took a four-minute downstream suite past
        forty-five, mostly inside ``null_counts`` over ``nf_fields`` and
        friends.

        What that leaves is a real gap: a value recorded before an unrefreshed
        write is still reported by ``column_counts``, ``numstats`` and
        ``null_counts``.  Closing it needs freshness per statistic rather than
        one flag per table, which is a metadata format change;
        ``refresh_stats()`` is the remedy meanwhile.
        """
        if suffix:
            return True
        cur = self._execute(
            SQL("SELECT stats_valid FROM meta_tables WHERE name = %s"),
            [self.search_table],
        )
        row = cur.fetchone()
        # A table with no meta_tables row has no assertion to go on, and the
        # conservative reading of a missing assertion is that it does not hold.
        valid = bool(row) and bool(row[0])
        self.table._stats_valid = valid
        return valid

    def _cache_gate(self, suffix=""):
        """
        A ``WHERE``-clause fragment, and its parameters, restricting a cache
        read to the case where the live table's statistics are valid.

        Returned as SQL rather than evaluated, so that the caller can put it in
        the statement that reads the cached row.  Testing the flag in one
        statement and reading the cache in the next leaves a window between two
        snapshots, and a ``restat=False`` write committing inside it is exactly
        the case this is here to stop: the answer served would be one the
        database had already disowned by the time it was served.  One statement
        has one snapshot, and no window.

        A suffixed relation is not gated; see :meth:`_may_use_cache` for that
        and for the rest of the contract.

        OUTPUT:

        A pair ``(sql, values)``, to be appended to the ``WHERE`` clause and to
        the parameter list respectively.
        """
        if suffix:
            return SQL(""), []
        return (
            SQL(" AND EXISTS (SELECT 1 FROM meta_tables WHERE name = %s AND stats_valid)"),
            [self.search_table],
        )

    def _as_stored(self, rows, types):
        """
        ``rows`` as reading them back would give them had they been inserted
        into columns of the given SQL ``types``: what a family builder
        computed but did not store is answered in exactly the form a cache
        read would have used.
        """
        out = []
        row_sql = SQL("({0})").format(
            SQL(", ").join(SQL("%s::{0}").format(SQL(typ)) for typ in ("integer",) + tuple(types))
        )
        for start in range(0, len(rows), 1000):
            chunk = rows[start:start + 1000]
            selecter = SQL("SELECT * FROM (VALUES {0}) AS t ORDER BY 1").format(
                SQL(", ").join([row_sql] * len(chunk))
            )
            values = [v for i, row in enumerate(chunk) for v in (i,) + tuple(row)]
            out.extend(rec[1:] for rec in self._execute(selecter, values))
        return out

    def _unstored_counts(self, counts):
        """
        ``(values, count)`` pairs for counts rows a builder did not store.
        """
        return self._as_stored([(row[1], row[2]) for row in counts], ("jsonb", "bigint"))

    def _cache_generation(self, query=True, suffix=""):
        """
        A token naming the current version of this table's ``meta_tables``
        row, read before computing a value to record; pass it to the recorder,
        which records only if :meth:`_may_record` still sees it.

        Every write that can change the data updates that row in the same
        transaction, and every committed ``UPDATE`` gives the row a new
        ``xmin``, so an unchanged ``xmin`` means no such write has committed
        in between -- including an invalidation followed by a refresh, which
        leaves the flag where it was.  ``None`` (record unconditionally) for a
        suffixed relation, which writers do not mark, and for the empty query,
        whose row is maintained by the writers themselves.
        """
        if suffix or not query:
            return None
        cur = self._execute(
            SQL("SELECT xmin::text FROM meta_tables WHERE name = %s"),
            [self.search_table],
        )
        row = cur.fetchone()
        return "" if row is None else row[0]

    def _may_record(self, generation, own):
        """
        Whether a value computed under ``generation`` may be recorded now, in
        the :meth:`_recording_transaction` that yielded ``own``.

        In a transaction of our own (started READ COMMITTED), this takes the
        shared side of :meth:`PostgresBase._lock_stats_recorders` without
        waiting, held until that transaction ends, so no write can commit
        between this check and the recording; if a writer holds the lock, its
        commit will move the row anyway and the value is dropped.  The row is
        then re-read, in a statement whose snapshot follows the lock.

        In a caller's transaction only a session already holding the exclusive
        side records -- it is the writer, and nothing else can commit
        meanwhile -- and only if its snapshot is current: under READ
        COMMITTED, or once it has written the ``meta_tables`` row itself
        (which fails from a snapshot older than another write of it).  Any
        other caller is left alone: its snapshot may predate a write, and a
        shared lock held to its commit would deadlock against its own later
        write if another caller did the same.
        """
        key = self._stats_lock_key(self.search_table)
        cur = self._execute(
            SQL(
                "SELECT CASE "
                "WHEN EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                "AND pid = pg_backend_pid() AND mode = 'ExclusiveLock' AND granted "
                "AND classid = hashtext('psycodict.stats')::oid "
                "AND objid = hashtext(%s)::oid AND objsubid = 2) THEN "
                "current_setting('transaction_isolation') = 'read committed' "
                "OR (SELECT xmin FROM meta_tables WHERE name = %s) = pg_current_xact_id()::xid "
                "WHEN NOT %s THEN false "
                "ELSE pg_try_advisory_xact_lock_shared(hashtext('psycodict.stats'), hashtext(%s)) "
                "END"
            ),
            [key, self.search_table, own, key],
        )
        if not cur.fetchone()[0]:
            return False
        return self._cache_generation() == generation

    @contextmanager
    def _recording_transaction(self):
        """
        The transaction in which a computed value is checked by
        :meth:`_may_record` and recorded; yields whether it is our own.

        A transaction this starts is started READ COMMITTED, whatever the
        session default, since that is what the check needs.  Inside a
        caller's transaction (a ``DelayCommit``, or one already open) the
        caller's transaction is used as it is.
        """
        own = (
            self._db._nocommit_stack == 0
            and self.conn.info.transaction_status == TransactionStatus.IDLE
        )
        with DelayCommit(self, silence=True):
            if own:
                self._execute(SQL("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            yield own

    def _store_optionally(self, own, store, *args):
        """
        Call ``store(*args)``, a recording the caller can do without; return
        whether it was stored.

        A failure (the webserver role may ``INSERT`` into the caches but not
        ``UPDATE`` them) is dropped only in a transaction of our own: the
        failed statement has rolled the whole connection back, and in a
        caller's transaction that would be the caller's work, so there it is
        raised.
        """
        try:
            store(*args)
        except DatabaseError:
            if not own:
                raise
            self._logger.info("Could not record a computed statistic; not cached")
            return False
        return True

    def _record_if_current(self, generation, store, *args):
        """
        ``store(*args)``, if :meth:`_may_record` allows it.
        """
        with self._recording_transaction() as own:
            if self._may_record(generation, own):
                self._store_optionally(own, store, *args)

    def _live_total(self):
        """
        The live table's row count, as recorded in ``meta_tables``.

        ``self.total`` is a copy taken when this object was built; a write from
        another process updates the row rather than the copy, so an old table
        object answering ``count()`` from the copy reports a total that is
        simply out of date.  The row is what every writer maintains, so the row
        is what is answered from, and the copy is refreshed from it here.

        This is a single-row lookup on ``meta_tables``, not a scan of the
        search table, which is why ``count()`` can afford to make it on every
        empty query -- the reason the total is exempt from the validity gate in
        the first place is that it is maintained rather than cached.
        """
        cur = self._execute(
            SQL("SELECT total FROM meta_tables WHERE name = %s"),
            [self.search_table],
        )
        row = cur.fetchone()
        if row is None or row[0] is None:
            # No meta_tables row, or none recorded in it: nothing better than
            # the value this object was built with.
            return self.total
        self.total = row[0]
        return self.total

    def _has_stats(self, jcols, ccols, cvals, threshold, split_list=False, threshold_inequality=False, suffix=""):
        """
        Checks whether statistics have been recorded for a given set of columns.
        It just checks whether the "total" stat has been computed.

        INPUT:

        - ``jcols`` -- a list of the columns to be accumulated (wrapped in Json).
        - ``ccols`` -- a list of the constraint columns (wrapped in Json).
        - ``cvals`` -- a list of the values required for the constraint columns (wrapped in Json).
        - ``threshold`` -- an integer: if the number of rows with a given tuple of
           values for the accumulated columns is less than this threshold, those
           rows are thrown away.
        - ``split_list`` -- whether entries of lists should be counted once for each entry.
        - ``threshold_inequality`` -- if true, then any lower threshold will still count for having stats.

        Deliberately *not* gated on ``stats_valid``: this answers "is this
        statistic recorded", which is what ``add_stats`` and ``column_counts``
        use to decide whether to compute it.  Reporting False while the table
        is invalid makes them recompute the whole family on every call, and
        since nothing but ``refresh_stats`` restores the flag, they never stop
        -- measured on the LMFDB, that turned a four-minute test suite into one
        still running after forty-five.  See :meth:`_may_use_cache` for what
        that costs in staleness.
        """
        if split_list:
            values = [jcols, "split_total"]
        else:
            values = [jcols, "total"]
        values.extend([ccols, cvals])
        ccols = "constraint_cols = %s"
        cvals = "constraint_values = %s"
        if threshold is None:
            threshold = "threshold IS NULL"
        else:
            values.append(threshold)
            if threshold_inequality:
                threshold = "(threshold IS NULL OR threshold <= %s)"
            else:
                threshold = "threshold = %s"
        selecter = SQL("SELECT 1 FROM {0} WHERE cols = %s AND stat = %s AND {1} AND {2} AND {3}")
        selecter = selecter.format(Identifier(self.stats + suffix), SQL(ccols), SQL(cvals), SQL(threshold))
        cur = self._execute(selecter, values)
        return cur.rowcount > 0

    def _cached_count(self, query, split_list=False, suffix=""):
        """
        The count stored under this cache key, or None if there is no such row.

        The physical counterpart of :meth:`quick_count`: it answers "is there a
        row here", not "may this value be served", so it does not consult
        ``stats_valid``.  Cache maintenance needs precisely that question --
        ``_record_count`` chooses between ``INSERT`` and ``UPDATE``/``DELETE``
        by it, and a gated lookup calling an existing row missing would insert
        a second row under a key the rest of the code takes to identify at most
        one.  See :meth:`_may_use_cache` for the distinction.

        INPUT:

        - ``query`` -- a mongo-style dictionary, as in the ``search`` method.
        - ``split_list`` -- see the ``add_stats`` method
        - ``suffix`` -- if provided, the table with that suffix added is read
        """
        cols, vals = self._split_dict(query)
        selecter = SQL(
            "SELECT count FROM {0} WHERE cols = %s AND values = %s AND split = %s"
        ).format(Identifier(self.counts + suffix))
        cur = self._execute(selecter, [cols, vals, split_list])
        if cur.rowcount:
            return int(cur.fetchone()[0])

    def quick_count(self, query, split_list=False, suffix="", startup=False):
        """
        Tries to quickly determine the number of results for a given query
        using the count table.

        INPUT:

        - ``query`` -- a mongo-style dictionary, as in the ``search`` method.
        - ``split_list`` -- see the ``add_stats`` method
        - ``suffix`` -- if provided, the table with that suffix added will be
            used to perform the count
        - ``startup`` -- for an empty query, read the counts table rather than
            the maintained total.  Used when ``meta_tables`` has no total yet.

        OUTPUT:

        Either an integer giving the number of results, or None if not cached
        or if the cache may not be used.
        """
        if not query:
            # The empty-query total is maintained on every write rather than
            # cached, so it is exact even when the rest of the cache is not,
            # and it is not gated.  A suffixed relation has no maintained
            # total -- the live one describes the live table -- so there, as
            # at startup, the counts row is what there is to read.
            if startup or suffix:
                return self._cached_count(query, split_list, suffix)
            return self._live_total()
        gate, gate_values = self._cache_gate(suffix)
        cols, vals = self._split_dict(query)
        selecter = SQL(
            "SELECT count FROM {0} WHERE cols = %s AND values = %s AND split = %s{1}"
        ).format(Identifier(self.counts + suffix), gate)
        cur = self._execute(selecter, [cols, vals, split_list] + gate_values)
        if cur.rowcount:
            return int(cur.fetchone()[0])

    def null_counts(self, suffix=""):
        """
        Returns the columns with null values, together with the count of the number of null rows for each
        """
        selecter = SQL(
            "SELECT cols, count FROM {0} WHERE values = %s AND split = %s"
        ).format(Identifier(self.counts + suffix))
        cur = self._execute(selecter, [Json([None]), False])
        allcounts = {rec[0][0]: rec[1] for rec in cur}
        for col in self.table.search_cols:
            if col not in allcounts:
                allcounts[col] = self._slow_count({col: None}, suffix=suffix, extra=False)
        return {col: cnt for col, cnt in allcounts.items() if cnt > 0}

    def refresh_null_counts(self, suffix=""):
        """
        Recomputes the counts of null values for all search columns
        """
        for col in self.table.search_cols:
            self._slow_count({col: None}, suffix=suffix, extra=False)

    def _set_total(self, total, suffix=""):
        """
        Set the total row count to an absolute value, after a recount.

        For the live table (no suffix) this updates both this object and
        meta_tables.  For a staged table (e.g. ``suffix="_tmp"`` during a
        reload) neither is touched -- the staged count only becomes the live
        total when ``reload_final_swap`` swaps the table in and recounts --
        but under ``saving`` it is still recorded in the suffixed counts
        table.

        Unlike the statistics and counts tables, the total is maintained on
        every write path regardless of ``saving``, since ``count()`` with an
        empty query is answered from it; ``saving`` only controls whether the
        total is *also* recorded in the counts table.  Compare ``_break_stats``,
        which likewise writes meta_tables unconditionally.
        """
        total = max(0, total)
        with DelayCommit(self, silence=True):
            if not suffix:
                self.total = total
                updater = SQL("UPDATE meta_tables SET total = %s WHERE name = %s")
                self._write_meta_row(self.search_table, updater, [total, self.search_table], silent=True)
            if self.saving:
                # extra=False: the empty-query total is maintained by the library,
                # so it should not be reported by extra_counts.
                self._record_count({}, total, suffix=suffix, extra=False)

    def _update_total(self, delta):
        """
        Adjust the total row count by ``delta`` rows, atomically.

        The write paths use this rather than ``_set_total`` so that
        concurrent writers compose: an absolute value computed from a cached
        ``self.total`` would silently lose the rows another connection wrote
        in between.  The delta is applied by the database itself, and
        RETURNING hands back the post-update value so the in-memory total
        reflects concurrent activity too.
        """
        updater = SQL(
            "UPDATE meta_tables SET total = GREATEST(total + %s, 0) "
            "WHERE name = %s RETURNING total"
        )
        with DelayCommit(self, silence=True):
            cur = self._write_meta_row(self.search_table, updater, [delta, self.search_table], silent=True)
            row = cur.fetchone()
            self.total = max(0, self.total + delta) if row is None else row[0]
            if self.saving:
                self._record_count({}, self.total, extra=False)

    def _slow_count(self, query, split_list=False, record=True, suffix="", extra=True):
        """
        No shortcuts: actually count the rows in the search table.

        INPUT:

        - ``query`` -- a mongo-style dictionary, as in the ``search`` method.
        - ``split_list`` -- see the ``add_stats`` method.
        - ``record`` -- boolean (default True).  Whether to store the result in the
            count table (which happens only when ``saving`` is enabled).
        - ``suffix`` -- if provided, the table with that suffix added will be
            used to perform the count
        - ``extra`` -- used if the result is recorded (see discussion at the top of this class).

        OUTPUT:

        The number of rows in the search table satisfying the query.
        """
        if split_list:
            raise NotImplementedError
        record = record and self.saving
        if record:
            generation = self._cache_generation(query, suffix)
        selecter = SQL("SELECT COUNT(*) FROM {0}").format(Identifier(self.search_table + suffix))
        qstr, values = self.table._parse_dict(query)
        if qstr is not None:
            selecter = SQL("{0} WHERE {1}").format(selecter, qstr)
        cur = self._execute(selecter, values)
        nres = cur.fetchone()[0]
        if record:
            self._record_count(query, nres, split_list, suffix, extra, generation=generation)
        return nres

    def _record_count(self, query, count, split_list=False, suffix="", extra=True, generation=None):
        """
        Add the count to the counts table.

        INPUT:

        - ``query`` -- a dictionary
        - ``count`` -- the count of rows in the search table satisfying the query
        - ``split_list`` -- see the ``add_stats`` method
        - ``suffix`` -- if provided, the table with that suffix added will be
          used to store the count
        - ``extra`` -- see the discussion at the top of this class.
        - ``generation`` -- from :meth:`_cache_generation`, read before the
          count was computed; nothing is recorded if a write has committed
          since.  ``None`` records unconditionally.
        """
        if generation is not None:
            self._record_if_current(generation, self._store_count, query, count, split_list, suffix, extra)
            return
        with DelayCommit(self, silence=True):
            if not query and not suffix:
                # The empty query's row is mirrored in meta_tables.
                self._lock_stats_recorders(self.search_table)
            self._store_count(query, count, split_list, suffix, extra)

    def _store_count(self, query, count, split_list, suffix, extra):
        """
        The write :meth:`_record_count` makes, once it has decided to.
        """
        # We only want to record 0 counts for value [NULL], since other cases can break stats
        nullrec = (list(query.values()) == [None])
        cols, vals = self._split_dict(query)
        data = [count, cols, vals, split_list]
        # Consult the counts table itself to decide between INSERT and UPDATE,
        # passing split_list so that we test the same key we are about to
        # write.  This is the *physical* lookup, not quick_count: the question
        # is whether a row is there to update, and while stats_valid is false
        # -- which, on every path that gets here after a write, it is -- the
        # gated lookup would call an existing row missing and this would insert
        # a second row under the same key.
        if self._cached_count(query, split_list, suffix=suffix) is None:
            if count == 0 and not nullrec:
                return # we don't want to store 0 counts since it can break stats
            updater = SQL("INSERT INTO {0} (count, cols, values, split, extra) VALUES (%s, %s, %s, %s, %s)")
            data.append(extra)
        else:
            if count == 0 and not nullrec:
                updater = SQL("DELETE FROM {0} WHERE cols = %s AND values = %s AND split = %s")
                data = [cols, vals, split_list]
            else:
                updater = SQL("UPDATE {0} SET count = %s WHERE cols = %s AND values = %s AND split = %s")
        self._execute(updater.format(Identifier(self.counts + suffix)), data)
        # We also store the total count in meta_tables to improve startup
        # speed -- but only for the live table: a suffixed count (e.g. of a
        # _tmp table staged for reload) must not overwrite the live total.
        if not query and not suffix:
            updater = SQL("UPDATE meta_tables SET total = %s WHERE name = %s")
            # This should never be called from the webserver, since we only record
            # counts for {} when data is updated.
            self._write_meta_row(self.search_table, updater, [count, self.search_table])

    def count(self, query={}, groupby=None, record=False):
        """
        Count the number of results for a given query.

        INPUT:

        - ``query`` -- a mongo-style dictionary, as in the ``search`` method.
        - ``record`` -- (default False) whether to record the number of results
          in the counts table.  Recording is useful for queries whose counts
          are displayed repeatedly (search pages record theirs), but every
          distinct recorded query adds a row to the counts table, so it is
          opt-in: scripts running many one-off counts no longer clutter the
          table (and slow down reloads) by accident.  Recording also requires
          ``saving`` to be enabled; with the psycodict default
          ``saving = False`` nothing is written.
        - ``groupby`` -- (default None) a list of columns

        OUTPUT:

        If ``grouby`` is None, the number of records satisfying the query.
        Otherwise, a dictionary with keys the distinct tuples of values taken on by the columns
        in ``groupby``, and values the number of rows with those values.

        EXAMPLES::

            >>> nf = db.test_fields
            >>> nf.stats.count({'degree': 2, 'r2': 1})
            8
        """
        if groupby is None:
            nres = self.quick_count(query)
            if nres is None:
                nres = self._slow_count(query, record=record)
            return int(nres)
        else:
            # We don't currently support caching groupby counts
            qstr, values = self.table._parse_dict(query)
            if qstr is None:
                qstr = SQL("")
            else:
                qstr = SQL(" WHERE ") + qstr
            selecter = SQL("SELECT COUNT(*), {0} FROM {1}{2} GROUP BY {0}").format(
                SQL(", ").join(map(Identifier, groupby)),
                Identifier(self.search_table),
                qstr,
            )
            cur = self._execute(selecter, values)
            return {tuple(rec[1:]): int(rec[0]) for rec in cur}

    def quick_count_distinct(self, cols, query={}, suffix=""):
        """
        Tries to quickly determine the number of distinct values of a column
        using the stats table.

        INPUT:

        - ``cols`` -- a list of column names
        - ``query`` -- a search query, as a dictionary
        - ``suffix`` -- if provided, the table with that suffix added will be
            used to perform the count

        OUTPUT:

        Either an integer giving the number of distinct values, or None if not
        cached or if the cache may not be used.
        """
        gate, gate_values = self._cache_gate(suffix)
        ccols, cvals = self._split_dict(query)
        selecter = SQL(
            "SELECT value FROM {0} WHERE stat = %s AND cols = %s "
            "AND constraint_cols = %s AND constraint_values = %s{1}"
        ).format(Identifier(self.stats + suffix), gate)
        cur = self._execute(selecter, ["distinct", Json(cols), ccols, cvals] + gate_values)
        if cur.rowcount:
            return int(cur.fetchone()[0])

    def _cached_count_distinct(self, cols, query={}, suffix=""):
        """
        Whether a distinct count is stored under this cache key, and its value.

        The physical counterpart of :meth:`quick_count_distinct`, ungated for
        the reason given in :meth:`_cached_count`.
        """
        ccols, cvals = self._split_dict(query)
        selecter = SQL(
            "SELECT value FROM {0} WHERE stat = %s AND cols = %s "
            "AND constraint_cols = %s AND constraint_values = %s"
        ).format(Identifier(self.stats + suffix))
        cur = self._execute(selecter, ["distinct", Json(cols), ccols, cvals])
        if cur.rowcount:
            return int(cur.fetchone()[0])

    def _slow_count_distinct(self, cols, query={}, record=True, suffix=""):
        """
        No shortcuts: actually count the number of distinct values in the search table.

        INPUT:

        - ``cols`` -- a list of column names
        - ``query`` -- a search query, as a dictionary
        - ``record`` -- boolean (default True).  Whether to store the result in the
            stats table (which happens only when ``saving`` is enabled).
        - ``suffix`` -- if provided, the table with that suffix added will be
            used to perform the count

        OUTPUT:

        The number of distinct values taken on by the specified columns among rows satisfying the constraint.
        """
        qstr, values = self.table._parse_dict(query)
        selecter = SQL("SELECT COUNT(DISTINCT ({0})) FROM {1}{2}").format(
            SQL(", ").join(map(Identifier, cols)),
            Identifier(self.search_table + suffix),
            SQL("") if qstr is None else SQL(" WHERE {0}").format(qstr))
        record = record and self.saving
        if record:
            generation = self._cache_generation(suffix=suffix)
        cur = self._execute(selecter, values)
        nres = cur.fetchone()[0]
        if record:
            self._record_count_distinct(cols, query, nres, suffix, generation=generation)
        return nres

    def _record_count_distinct(self, cols, query, count, suffix="", generation=None):
        """
        Add the count to the stats table.

        INPUT:

        - ``cols`` -- a list of column names
        - ``query`` -- a search query, as a dictionary
        - ``count`` -- the number of distinct values taken on by the column
        - ``suffix`` -- if provided, the table with that suffix added will be
            used to perform the count
        - ``generation`` -- as in :meth:`_record_count`
        """
        if generation is not None:
            self._record_if_current(generation, self._store_count_distinct, cols, query, count, suffix)
            return
        self._store_count_distinct(cols, query, count, suffix)

    def _store_count_distinct(self, cols, query, count, suffix):
        """
        The write :meth:`_record_count_distinct` makes, once it has decided to.
        """
        ccols, cvals = self._split_dict(query)
        data = [count, Json(cols), "distinct", ccols, cvals]
        # The physical lookup, for the reason given in ``_record_count``.
        if self._cached_count_distinct(cols, query, suffix=suffix) is None:
            updater = SQL("INSERT INTO {0} (value, cols, stat, constraint_cols, constraint_values) VALUES (%s, %s, %s, %s, %s)")
        else:
            # ``stat``, not ``stats``: the column is singular, and with the
            # gated lookup here this branch was never reached on a table whose
            # flag a write had just cleared, so the misspelling went unnoticed
            # until the physical lookup started sending rows down it.
            updater = SQL("UPDATE {0} SET value = %s WHERE cols = %s AND stat = %s AND constraint_cols = %s AND constraint_values = %s")
        self._execute(updater.format(Identifier(self.stats + suffix)), data)

    def count_distinct(self, col, query={}, record=False):
        """
        Count the number of distinct values taken on by given column(s).

        The result will be the same as taking the length of the distinct values, but a bit faster and can cache the answer

        INPUT:

        - ``col`` -- the name of the column, or a list of such names
        - ``query`` -- a query dictionary constraining which rows are considered
        - ``record`` -- (default False) whether to record the number of results
          in the stats table; opt-in for the same reason as in ``count``.
        """
        if isinstance(col, str):
            col = [col]
        nres = self.quick_count_distinct(col, query)
        if nres is None:
            nres = self._slow_count_distinct(col, query, record=record)
        return int(nres)

    def column_counts(self, cols, constraint=None, threshold=1, split_list=False):
        """
        Returns all of the counts for a given column or set of columns.

        INPUT:

        - ``cols`` -- a string or list of strings giving column names.
        - ``constraint`` -- only rows satisfying this constraint will be considered.
            It should take the form of a dictionary of the form used in search queries.
        - ``threshold`` -- an integer or None.  If specified, only values with
            counts above the threshold are returned.
        - ``split_list`` -- see the documentation for add_stats.

        OUTPUT:

        A dictionary with keys the values taken on by the columns in the database,
        and value the count of rows taking on those values.  If threshold is provided,
        only counts at least the threshold will be included.

        If cols is a string, then the keys of the dictionary will be just the values
        taken on by that column.  If cols is a list of strings, then the keys will
        be tuples of values taken on by the dictionary.

        If the value taken on by a column is a dictionary D, then the key will be tuple(D.items()).  However, we omit entries where D contains only keys starting with ``$``, since these are used to encode queries.
        """
        if isinstance(cols, str):
            cols = [cols]
            one_col = True
        else:
            one_col = False
            cols = sorted(cols)
        if constraint is None:
            ccols, cvals, allcols = Json([]), Json([]), cols
        else:
            ccols, cvals = self._split_dict(constraint)
            allcols = sorted(set(cols + list(constraint)))
            # Ideally we would include the constraint in the query, but it's not easy to do that
            # So we check the results in Python
        jcols = Json(cols)
        if not self._has_stats(
            jcols,
            ccols,
            cvals,
            threshold=threshold,
            split_list=split_list,
            threshold_inequality=True,
        ):
            built = self._build_stats(cols, constraint, threshold, split_list)
        else:
            built = None
        if built is not None and not built.stored:
            cur = [
                rec for rec in self._unstored_counts(built.counts)
                if threshold is None or rec[1] >= threshold
            ]
        else:
            jallcols = Json(allcols)
            if threshold is None:
                thresh = SQL("")
            else:
                thresh = SQL(" AND count >= {0}").format(Literal(threshold))
            selecter = SQL(
                "SELECT values, count FROM {0} WHERE cols = %s AND split = %s{1}"
            ).format(Identifier(self.counts), thresh)
            cur = self._execute(selecter, [jallcols, split_list])
        if one_col:
            def _make_tuple(x): return make_tuple(x)[0]
        else:
            _make_tuple = make_tuple
        if constraint is None:
            # We need to remove counts that aren't the actual value,
            # but instead part of a query
            return {
                _make_tuple(rec[0]): rec[1]
                for rec in cur
                if not any(
                    isinstance(val, dict) and all(
                        isinstance(k, str) and k.startswith("$") for k in val
                    )
                    for val in rec[0]
                )
            }
        else:
            constraint_list = [
                (i, constraint[col])
                for (i, col) in enumerate(allcols)
                if col in constraint
            ]
            column_indexes = [i for (i, col) in enumerate(allcols) if col not in constraint]

            def satisfies_constraint(val):
                return all(val[i] == c for i, c in constraint_list) and not any(
                    isinstance(val[i], dict)
                    and all(
                        isinstance(k, str) and k.startswith("$")
                        for k in val[i]
                    )
                    for i in column_indexes
                )

            def remove_constraint(val):
                return [val[i] for i in column_indexes]

            return {
                _make_tuple(remove_constraint(rec[0])): rec[1]
                for rec in cur
                if satisfies_constraint(rec[0])
            }

    def _quick_statistic(self, col, ccols, cvals, kind="max"):
        """
        Return the min or max value achieved by the column, or None if not cached.

        INPUT:

        - ``col`` -- the column
        - ``ccols`` -- constraint columns
        - ``cvals`` -- constraint values.  The max will be taken over rows where
          the constraint columns take on these values.
        - ``kind`` -- either "min" or "max" or "sum"
        """
        gate, gate_values = self._cache_gate()
        constraint = SQL("constraint_cols = %s AND constraint_values = %s")
        values = [kind, Json([col]), ccols, cvals] + gate_values
        selecter = SQL(
            "SELECT value FROM {0} WHERE stat = %s AND cols = %s AND threshold IS NULL AND {1}{2}"
        ).format(Identifier(self.stats), constraint, gate)
        cur = self._execute(selecter, values)
        if cur.rowcount:
            return cur.fetchone()[0]

    def _cached_statistic(self, col, ccols, cvals, kind="max"):
        """
        Whether a statistic is stored under this cache key, and its value.

        The physical counterpart of :meth:`_quick_statistic`, ungated for the
        reason given in :meth:`_cached_count`.  ``None`` here means no row: a
        row holding a NULL value is reported as ``(True, None)``, since
        ``_record_statistic`` must still update it rather than insert beside
        it.

        OUTPUT:

        A pair ``(present, value)``.
        """
        constraint = SQL("constraint_cols = %s AND constraint_values = %s")
        selecter = SQL(
            "SELECT value FROM {0} WHERE stat = %s AND cols = %s AND threshold IS NULL AND {1}"
        ).format(Identifier(self.stats), constraint)
        cur = self._execute(selecter, [kind, Json([col]), ccols, cvals])
        if cur.rowcount:
            return True, cur.fetchone()[0]
        return False, None

    def _slow_statistic(self, col, constraint, kind="max"):
        """
        Compute the minimum/maximum value achieved by the column.

        INPUT:

        - ``col`` -- the column
        - ``constraint`` -- a dictionary giving a constraint.
          The min/max will be taken over rows satisfying this constraint.
        """
        qstr, values = self.table._parse_dict(constraint)
        if qstr is None:
            where = SQL("")
            values = []
        else:
            where = SQL(" WHERE {0}").format(qstr)

        if kind == "min":
            base_selecter = SQL("SELECT {0} FROM {1}{2} ORDER BY {0}")
        elif kind == "max":
            base_selecter = SQL("SELECT {0} FROM {1}{2} ORDER BY {0} DESC ")
        elif kind == "sum":
            base_selecter = SQL("SELECT SUM({0}) FROM {1}{2} ")
        else:
            raise ValueError("Invalid kind")
        base_selecter = base_selecter.format(
            Identifier(col), Identifier(self.search_table), where
        )
        selecter = base_selecter + SQL("LIMIT 1")
        cur = self._execute(selecter, values)
        # With no matching rows there is no row to fetch at all (fetchone()
        # returns None), and the statistic is None.
        row = cur.fetchone()
        m = None if row is None else row[0]
        if m is None and kind == "max":
            # the default order ends with NULLs, so we now have to use NULLS LAST,
            # preventing the use of indexes.
            selecter = base_selecter + SQL("NULLS LAST LIMIT 1")
            cur = self._execute(selecter, values)
            row = cur.fetchone()
            m = None if row is None else row[0]
        return m

    def _record_statistic(self, col, ccols, cvals, m, kind="max", generation=None):
        """
        Store a computed statistic (referenced by ``kind``) in the stats table.

        INPUT:

        - ``col`` -- the column on which the max is taken
        - ``ccols`` -- the constraint columns
        - ``cvals`` -- the constraint values
        - ``m`` -- the maximum value to be stored
        - ``kind`` -- the kind of statistic. Usually ``min`` or ``max`` or ``sum``
        - ``generation`` -- as in :meth:`_record_count`
        """
        if generation is not None:
            self._record_if_current(generation, self._store_statistic, col, ccols, cvals, m, kind)
            return
        self._store_statistic(col, ccols, cvals, m, kind)

    def _store_statistic(self, col, ccols, cvals, m, kind):
        """
        The write :meth:`_record_statistic` makes, once it has decided to.
        """
        # Replace the row under this key if there is one.  ``max`` and
        # friends only get here when the gated lookup missed, which
        # happens both when nothing is recorded and when the table is
        # invalid -- so the physical lookup is what distinguishes "record
        # this" from "correct what is recorded", and without it every
        # max/min/sum taken on an invalid table left another row behind.
        present, _ = self._cached_statistic(col, ccols, cvals, kind)
        if present:
            updater = SQL(
                "UPDATE {0} SET value = %s "
                "WHERE cols = %s AND stat = %s AND threshold IS NULL "
                "AND constraint_cols = %s AND constraint_values = %s"
            )
            values = [m, Json([col]), kind, ccols, cvals]
        else:
            updater = SQL(
                "INSERT INTO {0} "
                "(cols, stat, value, constraint_cols, constraint_values) "
                "VALUES (%s, %s, %s, %s, %s)"
            )
            values = [Json([col]), kind, m, ccols, cvals]
        self._execute(updater.format(Identifier(self.stats)), values)

    def max(self, col, constraint={}, record=True):
        """
        The maximum value attained by the given column, which must be in the search table.

        Will raise an error if there are no non-null values of the column.

        INPUT:

        - ``col`` -- the column on which the max is taken.
        - ``constraint`` -- a dictionary giving a constraint.  The max will be taken
            over rows satisfying this constraint.
        - ``record`` -- whether to store the result in the stats table
            (which happens only when ``saving`` is enabled).

        EXAMPLES::

            >>> db.test_fields.stats.max('class_number')
            5
        """
        if col == "id":
            # We just use the count in this case
            return self.count(record=record)
        if col not in self.table.search_cols:
            raise ValueError("%s not a column of %s" % (col, self.search_table))
        ccols, cvals = self._split_dict(constraint)
        m = self._quick_statistic(col, ccols, cvals, kind="max")
        if m is None:
            generation = self._cache_generation() if record and self.saving else None
            m = self._slow_statistic(col, constraint, kind="max")
            if m is None:
                # The docstring's promised error, deliberately, rather than
                # the TypeError that used to escape from fetchone().
                raise ValueError("no non-null values of %s in %s" % (col, self.search_table))
            if record and self.saving:
                self._record_statistic(col, ccols, cvals, m, kind="max", generation=generation)
        return m

    def min(self, col, constraint={}, record=True):
        """
        The minimum value attained by the given column, which must be in the search table.

        Will raise an error if there are no non-null values of the column.

        INPUT:

        - ``col`` -- the column on which the min is taken.
        - ``constraint`` -- a dictionary giving a constraint.  The min will be taken
            over rows satisfying this constraint.
        - ``record`` -- whether to store the result in the stats table
            (which happens only when ``saving`` is enabled).

        EXAMPLES::

            >>> db.test_fields.stats.min('disc_abs')
            1
        """
        if col not in self.table.search_cols:
            raise ValueError("%s not a column of %s" % (col, self.search_table))
        ccols, cvals = self._split_dict(constraint)
        m = self._quick_statistic(col, ccols, cvals, kind="min")
        if m is None:
            generation = self._cache_generation() if record and self.saving else None
            m = self._slow_statistic(col, constraint, kind="min")
            if m is None:
                # The docstring's promised error, deliberately, rather than
                # the TypeError that used to escape from fetchone().
                raise ValueError("no non-null values of %s in %s" % (col, self.search_table))
            if record and self.saving:
                self._record_statistic(col, ccols, cvals, m, kind="min", generation=generation)
        return m

    def sum(self, col, constraint={}, record=True):
        """
        The sum of the given column over rows satisfying the constraint.

        Answered from the stats table when cached; otherwise computed, and
        stored in the stats table when ``record`` and ``saving`` are both set.

        INPUT:

        - ``col`` -- the column to be summed, which must be in the search table.
        - ``constraint`` -- a dictionary giving a constraint.  The sum is
            taken over rows satisfying this constraint.
        - ``record`` -- whether to store the result in the stats table
            (which happens only when ``saving`` is enabled).
        """
        ccols, cvals = self._split_dict(constraint)
        m = self._quick_statistic(col, ccols, cvals, kind="sum")
        if m is None:
            generation = self._cache_generation() if record and self.saving else None
            m = self._slow_statistic(col, constraint, kind="sum")
            if record and self.saving:
                self._record_statistic(col, ccols, cvals, m, kind="sum", generation=generation)
        return m

    def _bucket_iterator(self, buckets, constraint):
        """
        Utility function for adding buckets to a constraint

        INPUT:

        - ``buckets`` -- a dictionary whose keys are columns, and whose values are
            lists of strings giving either single integers or intervals.
        - ``constraint`` -- a dictionary giving additional constraints on other columns.

        OUTPUT:

        Iterates over the cartesian product of the buckets formed, yielding in each case
        a dictionary that can be used as a query.
        """
        expanded_buckets = []
        for col, divisions in buckets.items():
            parse_singleton = pg_to_py[self.table.col_type[col]]
            cur_list = []
            for bucket in divisions:
                if not bucket:
                    continue
                if bucket[-1] == "-":
                    a = parse_singleton(bucket[:-1])
                    cur_list.append({col: {"$gte": a}})
                elif "-" not in bucket[1:]:
                    cur_list.append({col: parse_singleton(bucket)})
                else:
                    if bucket[0] == "-":
                        L = bucket[1:].split("-")
                        L[0] = "-" + L[0]
                    else:
                        L = bucket.split("-")
                    a, b = map(parse_singleton, L)
                    cur_list.append({col: {"$gte": a, "$lte": b}})
            expanded_buckets.append(cur_list)
        for X in itertools.product(*expanded_buckets):
            if constraint is None:
                bucketed_constraint = {}
            else:
                bucketed_constraint = dict(constraint)  # copy
            for D in X:
                bucketed_constraint.update(D)
            yield bucketed_constraint

    def add_bucketed_counts(self, cols, buckets, constraint={}):
        """
        A convenience function for adding statistics on a given set of columns,
        where rows are grouped into intervals by a bucketing dictionary.

        See the ``add_stats`` method for the actual statistics computed.

        INPUT:

        - ``cols`` -- the columns to be displayed.  This will usually be a list of strings of length 1 or 2.
        - ``buckets`` -- a dictionary whose keys are columns, and whose values are lists
            of strings giving either single integers or intervals.
        - ``constraint`` -- a dictionary giving additional constraints on other columns.
        """
        # Conceptually, it makes sense to have the bucket keys included in the columns,
        # but they should be removed in order to treat the bucketed_constraint properly
        # as a constraint.
        cols = [col for col in cols if col not in buckets]
        for bucketed_constraint in self._bucket_iterator(buckets, constraint):
            self.add_stats(cols, bucketed_constraint)

    def _split_dict(self, D):
        """
        A utility function for splitting a dictionary into parallel lists of keys and values.
        """
        if D:
            return [Json(t) for t in zip(*sorted(D.items()))]
        else:
            return [Json([]), Json([])]

    def _join_dict(self, ccols, cvals):
        """
        A utility function for joining a list of keys and of values into a dictionary.
        """
        assert len(ccols) == len(cvals)
        return dict(zip(ccols, cvals))

    def _print_statmsg(
        self, cols, constraint, threshold, grouping=None, split_list=False, tense="now"
    ):
        """
        Print a message describing the statistics being added.

        INPUT:

        - ``cols`` -- as for ``add_stats``
        - ``constraint`` -- as output by ``_process_constraint``
        - ``threshold`` -- as for ``add_stats``
        - ``grouping`` -- as for ``add_numstats``
        - ``split_list`` -- as for ``add_stats``
        - ``tense`` -- either "now" or "past".  Just affects the grammar.
        """
        if isinstance(constraint, tuple):
            if constraint == (None, None):
                constraint = {}
            else:
                constraint = self._join_dict(*constraint)
        if split_list:
            msg = "split statistics"
        elif grouping is None:
            msg = "statistics"
        else:
            msg = "numerical statistics for %s, grouped by %s," % (
                cols[0],
                "+".join(grouping),
            )
        if tense == "now":
            msg = "Adding %s to %s " % (msg, self.search_table)
        else:
            msg = "%s " % msg.capitalize()
        if grouping is None and cols:
            msg += "for " + ", ".join(cols)
        if constraint:
            from .utils import range_formatter

            msg += ": " + ", ".join(
                "{col} = {disp}".format(col=col, disp=range_formatter(val))
                for col, val in constraint.items()
            )
        if threshold:
            msg += " (threshold=%s)" % threshold
        if tense == "now":
            self._logger.info(msg)
        else:
            print(msg)

    def _compute_numstats(
        self,
        col,
        grouping,
        where,
        values,
        constraint=None,
        threshold=None,
        suffix="",
        silent=False,
    ):
        """
        Computes statistics on a single numerical column, grouped by the values of another set of columns.

        This function is used by add_numstats to compute the statistics to add.

        INPUT:

        - ``col`` -- as for ``add_numstats``
        - ``grouping`` -- as for ``add_numstats``
        - ``where`` -- as output by ``_process_constraint``
        - ``values`` -- as output by ``_process_constraint``
        - ``constraint`` -- as output by ``_process_constraint``
        - ``threshold`` -- as for ``add_numstats``
        - ``suffix`` -- as for ``add_numstats``
        - ``silent`` -- whether to print an info message to the logger.
        """
        if not silent:
            self._print_statmsg([col], constraint, threshold, grouping=grouping)
        if threshold is None:
            having = SQL("")
        else:
            having = SQL(" HAVING COUNT(*) >= {0}").format(Literal(threshold))
        cols = SQL("COUNT(*), AVG({0}), MIN({0}), MAX({0})").format(Identifier(col))
        if grouping:
            groups = SQL(", ").join(map(Identifier, grouping))
            groupby = SQL(" GROUP BY {0}").format(groups)
            cols = SQL("{0}, {1}").format(cols, groups)
        else:
            groupby = SQL("")
        selecter = SQL("SELECT {cols} FROM {table}{where}{groupby}{having}").format(
            cols=cols,
            table=Identifier(self.search_table + suffix),
            groupby=groupby,
            where=where,
            having=having,
        )
        return self._execute(selecter, values)

    def _delete_superseded_counts(self, rows, suffix=""):
        """
        Delete rows of the counts table that are about to be reinserted.

        The counts table has no unique constraint, but rows are keyed by
        ``(cols, values, split)``: ``quick_count`` and the display helpers
        assume there is at most one row per key.  Rows with the keys that
        ``add_stats`` or ``add_numstats`` is about to insert may already be
        present -- recorded by a one-off ``count(record=True)`` call
        (with ``extra = True``), or by an overlapping family (the same columns
        under a different threshold, a constraint family contained in a larger
        one, or an ``add_numstats`` call grouped by the same columns).
        Inserting alongside them would produce duplicate rows, which show up
        as repeated headers in displayed statistics; see LMFDB issue #4103.

        INPUT:

        - ``rows`` -- a list of tuples ``(cols, values, count, split, extra)``
            prepared for insertion into the counts table, with ``cols`` and
            ``values`` wrapped in Json.  All rows must share the same ``cols``
            and ``split``, as those produced by a single ``add_stats`` or
            ``add_numstats`` call do.
        - ``suffix`` -- if provided, the table with that suffix added will be
            used to perform the deletion.
        """
        if not rows:
            return
        jcols, split = rows[0][0], rows[0][3]
        jvalues = Json([row[1].obj for row in rows])
        deleter = SQL(
            "DELETE FROM {0} WHERE cols = %s AND split = %s"
            " AND values IN (SELECT jsonb_array_elements(%s))"
        ).format(Identifier(self.counts + suffix))
        self._execute(deleter, [jcols, split, jvalues])

    def _delete_superseded_stats(self, jcols, stat_names, ccols, jcvals_list, threshold, suffix=""):
        """
        Delete rows of the stats table that are about to be reinserted.

        Like the counts table, the stats table has no unique constraint, but
        rows are keyed by ``(cols, stat, constraint_cols, constraint_values,
        threshold)``.  Rows with the keys that ``add_stats`` or
        ``add_numstats`` is about to insert may already be present -- recorded
        by a one-off ``max()``/``min()`` call, or by the overlap between
        ``add_stats`` and ``add_numstats`` (for example, ``add_stats(["n"],
        {"flag": True})`` and ``add_numstats("n", ["flag"])`` both record an
        avg/min/max of ``n`` constrained to ``flag = True``).  Only the listed
        ``stat_names`` are deleted, so unrelated statistics on the same
        columns (such as ``sum`` or ``distinct`` rows) are left alone.

        INPUT:

        - ``jcols`` -- the columns being statted, wrapped in Json.
        - ``stat_names`` -- a list of the stat values being inserted
            (e.g. ``["total", "avg", "min", "max"]``).
        - ``ccols`` -- the constraint columns, wrapped in Json.
        - ``jcvals_list`` -- a list of Json-wrapped constraint values, one for
            each family being inserted (a single element for ``add_stats``,
            one per group for ``add_numstats``).
        - ``threshold`` -- an integer or None, as stored with the new rows.
        - ``suffix`` -- if provided, the table with that suffix added will be
            used to perform the deletion.
        """
        if not stat_names or not jcvals_list:
            return
        values = [jcols, stat_names, ccols, Json([jcv.obj for jcv in jcvals_list])]
        if threshold is None:
            thresh = SQL("threshold IS NULL")
        else:
            values.append(threshold)
            thresh = SQL("threshold = %s")
        deleter = SQL(
            "DELETE FROM {0} WHERE cols = %s AND stat = ANY(%s) AND constraint_cols = %s"
            " AND constraint_values IN (SELECT jsonb_array_elements(%s)) AND {1}"
        ).format(Identifier(self.stats + suffix), thresh)
        self._execute(deleter, values)

    def _begin_build(self, mode, suffix):
        """
        Start a family build in its :meth:`_recording_transaction`, before it
        reads the cache or the table: take the writer's lock, or read the
        generation a reader's build is checked against.  Returns that
        generation (None when there is nothing to check).

        The lock does not move a REPEATABLE READ snapshot taken before it, so
        the writer also locks the ``meta_tables`` row, which every data write
        updates: from a snapshot older than the last such write, that raises a
        serialization failure rather than storing what the snapshot shows.
        """
        if suffix or mode == "never":
            return None
        if mode == "writer":
            self._lock_stats_recorders(self.search_table)
            self._execute(
                SQL("SELECT 1 FROM meta_tables WHERE name = %s FOR UPDATE"),
                [self.search_table],
            )
            return None
        return self._cache_generation()

    def _finish_build(self, mode, own, generation, store):
        """
        Store a computed family with ``store()`` if ``mode`` allows it now;
        return whether it was stored.
        """
        if mode == "never":
            return False
        if generation is None:
            store()
            return True
        if not self._may_record(generation, own):
            self._logger.info("Not recording statistics computed before a later write")
            return False
        return self._store_optionally(own, store)

    def _insert_family(self, counts, stats, suffix):
        """
        Insert a family's stats rows, and its counts rows in place of any
        under the same keys.
        """
        inserter = SQL("INSERT INTO {0} (cols, stat, value, constraint_cols, constraint_values, threshold) VALUES %s")
        self._execute(inserter.format(Identifier(self.stats + suffix)), stats, values_list=True)
        self._delete_superseded_counts(counts, suffix=suffix)
        inserter = SQL("INSERT INTO {0} (cols, values, count, split, extra) VALUES %s")
        self._execute(inserter.format(Identifier(self.counts + suffix)), counts, values_list=True)

    def add_numstats(self, col, grouping, constraint=None, threshold=None, suffix=""):
        """
        For each value taken on by the columns in ``grouping``, numerical statistics on ``col`` (min, max, avg) will be added.

        This function does not add counts of each distinct value taken on by ``col``,
        and it uses SQL rather than Python to compute MIN, MAX and AVG.  This makes it more
        suitable than ``add_stats`` if a column takes on a large number of distinct values.

        INPUT:

        - ``col`` -- the column whose minimum, maximum and average values are to be computed.
            Should be an integer or real type in order for ``AVG`` to function.
        - ``grouping`` -- a list of columns.  Statistics will be computed within groups defined by
            the values taken on by these columns.  If no columns given, then the overall statistics
            will be computed.
        - ``constraint`` -- a dictionary or pair of lists, giving a query.  Only rows satisfying this
            constraint will be included in the statistics.
        - ``threshold`` -- if given, only sets of values for the grouping columns where the
            count surpasses this threshold will be included.
        - ``suffix`` -- if given, the counts will be performed on the table with the suffix appended.
        """
        self._build_numstats(col, grouping, constraint, threshold, suffix, mode="writer")

    def _build_numstats(self, col, grouping, constraint=None, threshold=None, suffix="",
                        mode="if_current"):
        """
        :meth:`add_numstats`, returning what it computed.

        ``mode`` says what may be stored: ``"writer"`` (an explicit call, as
        from :meth:`add_stats`) takes :meth:`_lock_stats_recorders` before
        computing and stores, raising on failure; ``"if_current"`` (a reader
        building a family it needs) stores only if :meth:`_may_record` allows
        it; ``"never"`` only computes, even if the family is recorded.

        OUTPUT:

        None if the statistics were already recorded; otherwise a
        :data:`BuiltFamily` whose ``stats`` rows are what was (or, if
        ``stored`` is false, would have been) inserted into the stats table.
        """
        if isinstance(grouping, str):
            grouping = [grouping]
        else:
            grouping = sorted(grouping)
        if isinstance(col, (list, tuple)):
            if len(col) == 1:
                col = col[0]
            else:
                raise ValueError("Must provide exactly one column")
        where, values, constraint, ccols, cvals, _ = self._process_constraint([col], constraint)
        jcol = Json([col])
        # Two key conventions are in play.  The avg/min/max stats rows and the
        # counts rows are keyed by the jointly sorted union of the constraint
        # and grouping columns, matching _split_dict on a query dictionary.
        # The "ntotal" row instead records the constraint columns followed by
        # the grouping columns, without sorting them together, so that _status
        # can split them apart again (the first len(cvals) entries are the
        # constraint columns).  The existence guard checks the ntotal row, so
        # it must use the latter key: sorting it (as this used to do) made
        # repeated constrained calls miss the previous run's row and stack up
        # duplicate ntotal rows.  list(): _split_dict wraps tuples, which
        # cannot be concatenated with the grouping list.
        cgcols = list(ccols.adapted) + grouping
        jcgcols = Json(sorted(cgcols))
        now = time.time()
        with self._recording_transaction() as own:
            generation = self._begin_build(mode, suffix)
            if mode != "never" and self._has_numstats(jcol, Json(cgcols), cvals, threshold, suffix=suffix):
                self._logger.info("Numstats already exist")
                return None
            counts_to_add = []
            stats_to_add = []
            total = 0
            cur = self._compute_numstats(col, grouping, where, values, constraint, threshold, suffix)
            for statvec in cur:
                cnt, colstats, gvals = statvec[0], statvec[1:4], statvec[4:]
                total += cnt
                if constraint is None:
                    jcgvals = gvals
                else:
                    jcgvals = []
                    i = 0
                    for col in jcgcols.adapted:
                        if col in grouping:
                            jcgvals.append(gvals[i])
                            i += 1
                        else:
                            jcgvals.append(constraint[col])
                jcgvals = Json(jcgvals)
                counts_to_add.append((jcgcols, jcgvals, cnt, False, False))
                for st, val in zip(["avg", "min", "max"], colstats):
                    stats_to_add.append((jcol, st, val, jcgcols, jcgvals, threshold))
            # We record the grouping in a record to be inserted in the stats table
            # Note that we don't sort ccols and grouping together, so that we can distinguish them
            stats_to_add.append((
                jcol,
                "ntotal",
                total,
                Json(cgcols),
                cvals,
                threshold,
            ))
            # It's possible that stats/counts with these keys have already been
            # added, by an add_stats call or an overlapping add_numstats call,
            # and inserting alongside them would create duplicate rows (LMFDB
            # issue #4103).  There is no unique index to hang ON CONFLICT on,
            # so instead we delete the rows being replaced first.  The ntotal
            # row cannot collide: it is inserted with the same key that
            # _has_numstats checked above, so we would have returned already.
            def store():
                self._delete_superseded_stats(
                    jcol,
                    ["avg", "min", "max"],
                    jcgcols,
                    [row[1] for row in counts_to_add],
                    threshold,
                    suffix=suffix,
                )
                self._insert_family(counts_to_add, stats_to_add, suffix)

            stored = self._finish_build(mode, own, generation, store)
        if stored:
            self._logger.info("Added numstats in %.3f secs" % (time.time() - now))
        return BuiltFamily(stored, counts_to_add, stats_to_add)

    def _has_numstats(self, jcol, cgcols, cvals, threshold, suffix=""):
        """
        Checks whether statistics have been recorded for a given set of columns.
        It just checks whether the "ntotal" stat has been added.

        INPUT:

        - ``jcol`` -- a list containing the column name whose min/max/avg were computed (wrapped in Json)
        - ``cgcols`` -- the sorted constraint columns, followed by the sorted
            grouping columns (wrapped in Json).  These are *not* sorted
            together: this is the key the ntotal row is stored under, chosen
            so that ``_status`` can recover the two parts.
        - ``cvals`` -- a list of the values required for the constraint columns (wrapped in Json).
        - ``threshold`` -- an integer: if the number of rows with a given tuple of
           values for the grouping columns is less than this threshold, those
           rows are thrown away.

        Not gated on ``stats_valid``, for the reason given in
        :meth:`_has_stats`.
        """
        values = [jcol, "ntotal", cgcols, cvals]
        if threshold is None:
            threshold = "threshold IS NULL"
        else:
            values.append(threshold)
            threshold = "threshold = %s"
        selecter = SQL("SELECT 1 FROM {0} WHERE cols = %s AND stat = %s AND constraint_cols = %s AND constraint_values = %s AND {1}")
        selecter = selecter.format(Identifier(self.stats + suffix), SQL(threshold))
        cur = self._execute(selecter, values)
        return cur.rowcount > 0

    def numstats(self, col, grouping, constraint=None, threshold=None):
        """
        Returns statistics on a column, grouped by a set of other columns.

        If the statistics are not already cached, the ``add_numstats`` method will be called.

        INPUT:

        - ``col`` -- the column whose minimum, maximum and average values are to be computed.
            Should be an integer or real type in order for ``AVG`` to function.
        - ``grouping`` -- a list of columns.  Statistics will be computed within groups defined by
            the values taken on by these columns.  If no columns given, then the overall statistics
            will be computed.
        - ``constraint`` -- a dictionary or pair of lists, giving a query.  Only rows satisfying this
            constraint will be included in the statistics.
        - ``threshold`` -- if given, only sets of values for the grouping columns where the
            count surpasses this threshold will be included.

        OUTPUT:

        A dictionary with keys the possible values taken on the columns in grouping.
        Each value is a dictionary with keys 'min', 'max', 'avg'
        """
        if isinstance(grouping, str):
            onegroup = True
            grouping = [grouping]
        else:
            onegroup = False
        if isinstance(col, (list, tuple)):
            if len(col) == 1:
                col = col[0]
            else:
                raise ValueError("Only single columns supported")
        grouping = sorted(grouping)
        ccols, cvals = self._split_dict(constraint)
        # As in add_numstats: the existence check keys on the ntotal row
        # (constraint columns followed by grouping columns), while the
        # avg/min/max rows fetched below are keyed by the sorted union.
        cgcols = list(ccols.adapted) + grouping
        jcgcols = Json(sorted(cgcols))
        jcol = Json([col])
        built = None
        if not self._has_numstats(jcol, Json(cgcols), cvals, threshold):
            self._logger.info("Missing numstats, adding them")
            built = self._build_numstats(col, grouping, constraint, threshold)
        if built is not None and not built.stored:
            rows = self._as_stored(
                [(st, val, jcgvals) for (_, st, val, _, jcgvals, _) in built.stats if st != "ntotal"],
                ("text", "numeric", "jsonb"),
            )
        else:
            values = [jcol, jcgcols]
            if threshold is None:
                threshold = SQL("threshold IS NULL")
            else:
                values.append(threshold)
                threshold = SQL("threshold = %s")
            selecter = SQL("SELECT stat, value, constraint_values FROM {0} WHERE cols = %s AND constraint_cols = %s AND {1}")
            selecter = selecter.format(Identifier(self.stats), threshold)
            rows = self._execute(selecter, values)
        nstats = defaultdict(dict)
        if onegroup:
            def _make_tuple(x): return make_tuple(x)[0]
        else:
            _make_tuple = make_tuple
        for rec in rows:
            stat, val, cgvals = rec
            if stat == "ntotal":
                continue
            if constraint is None:
                gvals = _make_tuple(cgvals)
            else:
                gvals = []
                for c, v in zip(jcgcols.adapted, cgvals):
                    if c in constraint:
                        if constraint[c] != v:
                            gvals = None
                            break
                    else:
                        gvals.append(v)
                if gvals is None:
                    # Doesn't satisfy constraint, so skip to next row
                    continue
                gvals = _make_tuple(gvals)
            nstats[gvals][stat] = val
        return nstats

    def _process_constraint(self, cols, constraint):
        """
        INPUT:

        - ``cols`` -- a list of columns
        - ``constraint`` -- a dictionary or a pair of lists (the result of calling _split_dict on a dict)

        OUTPUT:

        - ``where`` -- the where clause for a query
        - ``values`` -- a list of values for input into the _execute statement.
        - ``constraint`` -- the constraint dictionary
        - ``ccols`` -- a Json object holding the constraint columns
        - ``cvals`` -- a Json object holding the constraint values
        - ``allcols`` -- a sorted list of all columns in cols or constraint
        """
        where = [SQL("{0} IS NOT NULL").format(Identifier(col)) for col in cols]
        values, ccols, cvals = [], Json([]), Json([])
        if constraint is None or constraint == (None, None):
            allcols = cols
            constraint = None
        else:
            if isinstance(constraint, tuple):
                # reconstruct constraint from ccols and cvals
                ccols, cvals = constraint
                constraint = self._join_dict(ccols, cvals)
                ccols, cvals = Json(ccols), Json(cvals)
            else:
                ccols, cvals = self._split_dict(constraint)
            # We need to include the constraints in the count table if we're not grouping by that column
            allcols = sorted(set(cols + list(constraint)))
            if any(key.startswith("$") for key in constraint):
                raise ValueError("Top level special keys not allowed")
            qstr, values = self.table._parse_dict(constraint)
            if qstr is not None:
                where.append(qstr)
        if allcols:
            where = SQL(" WHERE {0}").format(SQL(" AND ").join(where))
        else:
            where = SQL("")
        return where, values, constraint, ccols, cvals, allcols

    def _compute_stats(
        self,
        cols,
        where,
        values,
        constraint=None,
        threshold=None,
        split_list=False,
        suffix="",
        silent=False,
    ):
        """
        Computes statistics on a set of columns, subject to a given constraint.

        This function is used by add_stats to compute the statistics to add.

        INPUT:

        - ``cols`` -- as for ``add_stats``, but must be sorted
        - ``where`` -- as output by ``_process_constraint``
        - ``values`` -- as output by ``_process_constraint``
        - ``constraint`` -- as output by ``_process_constraint``
        - ``threshold`` -- as for ``add_stats``
        - ``split_list`` -- as for ``add_stats``
        - ``suffix`` -- as for ``add_stats``
        - ``silent`` -- whether to print an info message to the logger.

        OUTPUT:

        A cursor yielding n+1 tuples, the first n being the values taken on by ``cols``,
        and the last the count of rows with those values.
        """
        if not silent:
            self._print_statmsg(cols, constraint, threshold, split_list=split_list)
        having = SQL("")
        if threshold is not None:
            having = SQL(" HAVING COUNT(*) >= {0}").format(Literal(threshold))
        if cols:
            cols_vars = SQL(", ").join(map(Identifier, cols))
            groupby = SQL(" GROUP BY {0}").format(cols_vars)
            cols_vars = SQL("{0}, COUNT(*)").format(cols_vars)
        else:
            cols_vars = SQL("COUNT(*)")
            groupby = SQL("")
        selecter = SQL(
            "SELECT {cols_vars} FROM {table}{where}{groupby}{having}"
        ).format(
            cols_vars=cols_vars,
            table=Identifier(self.search_table + suffix),
            groupby=groupby,
            where=where,
            having=having,
        )
        return self._execute(selecter, values)

    def add_stats(
        self,
        cols,
        constraint=None,
        threshold=None,
        split_list=False,
        suffix="",
    ):
        """
        Add statistics on counts, average, min and max values for a given set of columns.

        INPUT:

        - ``cols`` -- a list of columns, usually of length 1 or 2.
        - ``constraint`` -- only rows satisfying this constraint will be considered.
            It should take the form of a dictionary of the form used in search queries.
            Alternatively, you can provide a pair ccols, cvals giving the items in the dictionary.
        - ``threshold`` -- an integer or None.
        - ``split_list`` -- if True, then counts each element of lists separately.  For example,
            if the list [2,4,8] occurred as the value for a certain column,
            the counts for 2, 4 and 8 would each be incremented.  Constraint columns are not split.
            This option is not supported for nontrivial thresholds.
        - ``suffix`` -- if given, the counts will be performed on the table with the suffix appended.

        OUTPUT:

        Counts for each distinct tuple of values will be stored,
        as long as the number of rows sharing that tuple is above
        the given threshold.  If there is only one column and it is numeric,
        average, min, and max will be computed as well.

        Existing rows of the counts and stats tables with the same keys as
        the fresh rows (for example one-off counts previously recorded from
        a search results page) are replaced instead of duplicated.

        Returns a boolean: whether any counts were stored.
        """
        built = self._build_stats(cols, constraint, threshold, split_list, suffix, mode="writer")
        return None if built is None else built.stored and bool(built.counts)

    def _build_stats(self, cols, constraint=None, threshold=None, split_list=False, suffix="",
                     mode="if_current"):
        """
        :meth:`add_stats`, returning what it computed.

        ``mode`` says what may be stored: ``"writer"`` (an explicit call, as
        from :meth:`add_stats`) takes :meth:`_lock_stats_recorders` before
        computing and stores, raising on failure; ``"if_current"`` (a reader
        building a family it needs) stores only if :meth:`_may_record` allows
        it; ``"never"`` only computes, even if the family is recorded.

        OUTPUT:

        None if nothing was computed (read-only mode, or the statistics are
        already recorded); otherwise a :data:`BuiltFamily` whose ``counts``
        and ``stats`` rows are what was (or, if ``stored`` is false, would
        have been) inserted.  Readers answer from these when nothing was
        stored, so that a skipped recording never changes their answer.
        """
        if self._db._read_only and mode != "never":
            self._logger.info("Read only mode, not recording stats")
            return None
        if split_list and threshold is not None:
            raise ValueError("split_list and threshold not simultaneously supported")
        cols = sorted(cols)
        where, values, constraint, ccols, cvals, allcols = self._process_constraint(cols, constraint)
        now = time.time()
        seen_one = False
        if split_list:
            to_add = defaultdict(int)
            allcols = tuple(allcols)
        else:
            to_add = []
            jallcols = Json(allcols)
        total = 0
        onenumeric = False  # whether we're grouping by a single numeric column
        if len(cols) == 1 and self.table.col_type.get(cols[0]) in [
            "numeric",
            "bigint",
            "integer",
            "smallint",
            "double precision",
        ]:
            onenumeric = True
            avg = 0
            mn = None
            mx = None
        with self._recording_transaction() as own:
            generation = self._begin_build(mode, suffix)
            if mode != "never" and self._has_stats(Json(cols), ccols, cvals, threshold, split_list, suffix=suffix):
                self._logger.info("Statistics already exist")
                return None
            cur = self._compute_stats(cols, where, values, constraint, threshold, split_list, suffix)
            for countvec in cur:
                seen_one = True
                colvals, count = countvec[:-1], countvec[-1]
                if constraint is None:
                    allcolvals = colvals
                else:
                    allcolvals = []
                    i = 0
                    for col in allcols:
                        if col in cols:
                            allcolvals.append(colvals[i])
                            i += 1
                        else:
                            allcolvals.append(constraint[col])
                if split_list:
                    listed = [(x if isinstance(x, list) else list(x)) for x in allcolvals]
                    for vals in itertools.product(*listed):
                        total += count
                        to_add[(allcols, vals)] += count
                else:
                    to_add.append((jallcols, Json(allcolvals), count, False, False))
                    total += count
                if onenumeric:
                    val = colvals[0]
                    avg += val * count
                    if mn is None or val < mn:
                        mn = val
                    if mx is None or val > mx:
                        mx = val

            if not seen_one:
                # Recorded all the same, as a total of 0 with no counts, so
                # that the family is known to be empty rather than missing.
                self._logger.info("No rows exceeded the threshold")
            jcols = Json(cols)
            if split_list:
                stats = [(jcols, "split_total", total, ccols, cvals, threshold)]
            else:
                stats = [(jcols, "total", total, ccols, cvals, threshold)]
            if onenumeric and total != 0:
                avg = float(avg) / total
                stats.append((jcols, "avg", avg, ccols, cvals, threshold))
                stats.append((jcols, "min", mn, ccols, cvals, threshold))
                stats.append((jcols, "max", mx, ccols, cvals, threshold))

            # Note that the cols in the stats table does not add the constraint columns, while in the counts table it does.
            # Rows with the keys we are about to insert may already exist,
            # recorded by one-off count(record=True) or max()/min() calls or
            # by an overlapping add_stats/add_numstats family.  Inserting
            # fresh rows alongside them would create duplicates, which make
            # quick_count nondeterministic and show up as repeated headers in
            # displayed statistics (LMFDB issue #4103), so delete them first.
            if split_list:
                to_add = [
                    (Json(c), Json(v), ct, True, False)
                    for ((c, v), ct) in to_add.items()
                ]
            def store():
                self._delete_superseded_stats(jcols, [s[1] for s in stats], ccols, [cvals], threshold, suffix=suffix)
                self._insert_family(to_add, stats, suffix)

            stored = self._finish_build(mode, own, generation, store)
        if stored:
            if len(to_add) > 10000:
                logging.warning(
                    "{:d} rows were just inserted to".format(len(to_add))
                    + " into {}, ".format(self.counts + suffix)
                    + "all with cols = {}. ".format(jallcols)
                    + "This might decrease the counts table performance "
                    + "significantly! Consider clearing all the stats "
                    + "db.{}.stats._clear_stats_counts()".format(self.search_table)
                    + " and rebuilding the stats more carefully."
                )
            self._logger.info("Added stats in %.3f secs" % (time.time() - now))
        return BuiltFamily(stored, to_add, stats)

    def _approx_most_common(self, col, n):
        """
        Returns the n most common values for ``col``.  Counts are only approximate,
        but this functions should be quite fast.  Note that the returned list
        may have length less than ``n`` if there are not many common values.

        Returns a list of pairs ``(value, count)`` where ``count`` is
        the number of rows where ``col`` takes on the value ``value``.

        INPUT:

        - ``col`` -- a column name
        - ``n`` -- an integer
        """
        if col not in self.table.search_cols:
            raise ValueError("Column %s not a search column for %s" % (col, self.search_table))
        # reltuples has to come from the table these frequencies are about.  It
        # used to be read from a hard-coded public.nf_fields, so on any other
        # table the estimate was that table's frequencies scaled by an
        # unrelated row count.
        #
        # most_common_vals is an anyarray, read out as text and cast back to an
        # array of the column's type.  That cast target comes from
        # array_cast_type_sql rather than from the column declaration, which may
        # carry a COLLATE clause that cannot take array brackets.
        selecter = SQL(
            """SELECT v.{0}, (c.reltuples * freq)::int as estimate_ct
FROM pg_stats s
CROSS JOIN LATERAL
   unnest(s.most_common_vals::text::{1}
        , s.most_common_freqs) WITH ORDINALITY v ({0}, freq, ord)
CROSS  JOIN (
   SELECT c.reltuples FROM pg_class c
   JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE n.nspname = %s AND c.relname = %s) c
WHERE schemaname = %s AND tablename = %s AND attname = %s
ORDER BY v.ord LIMIT %s"""
        ).format(Identifier(col), array_cast_type_sql(self.table.col_type[col]))
        schema = self._db.schema
        cur = self._execute(
            selecter, [schema, self.search_table, schema, self.search_table, col, n]
        )
        return [tuple(x) for x in cur]

    def _common_cols(self, threshold=700):
        """
        Returns a list of columns where the most common value has a count of at least the given threshold.
        """
        common_cols = []
        for col in self.table.search_cols:
            most_common = self._approx_most_common(col, 1)
            if most_common and most_common[0][1] >= threshold:
                common_cols.append(col)
        return common_cols

    def _clear_stats_counts(self, extra=True, suffix=""):
        """
        Deletes all stats and counts.  This cannot be undone.

        INPUT:

        - ``extra`` -- if false, only delete the rows of the counts table not marked as extra.
        """
        with DelayCommit(self, silence=True):
            if not suffix:
                self._lock_stats_recorders(self.search_table)
            deleter = SQL("DELETE FROM {0}")
            self._execute(deleter.format(Identifier(self.stats + suffix)))
            if not extra:
                deleter = SQL("DELETE FROM {0} WHERE extra IS NOT TRUE")  # false and null
            self._execute(deleter.format(Identifier(self.counts + suffix)))

    def add_stats_auto(self, cols=None, constraints=[None], max_depth=None, threshold=1000):
        """
        Searches for combinations of columns with many rows having the same set of values.

        The main application is determining which indexes might be useful to add.

        INPUT:

        - ``cols`` -- a set of columns.  If not provided, columns where the most common value has at least 700 rows will be used.
        - ``constraints`` -- a list of constraints.  Statistics will be added for each set of constraints.
        - ``max_depth`` -- the maximum number of columns to include
        - ``threshold`` -- only counts above this value will be included.
        """
        with DelayCommit(self, silence=True):
            self._lock_stats_recorders(self.search_table)
            if cols is None:
                cols = self._common_cols()
            for constraint in constraints:
                ccols, cvals = self._split_dict(constraint)
                level = 0
                curlevel = [([], None)]
                while curlevel:
                    i = 0
                    logging.info(
                        "Starting level %s/%s (%s/%s colvecs)"
                        % (level, len(cols), len(curlevel), math.comb(len(cols), level))
                    )
                    while i < len(curlevel):
                        colvec, _ = curlevel[i]
                        if self._has_stats(
                            Json(cols),
                            ccols,
                            cvals,
                            threshold=threshold,
                            threshold_inequality=True,
                        ):
                            i += 1
                            continue
                        added_any = self.add_stats(colvec, constraint=constraint, threshold=threshold)
                        if added_any:
                            i += 1
                        else:
                            curlevel.pop(i)
                    if max_depth is not None and level >= max_depth:
                        break
                    prevlevel = curlevel
                    curlevel = []
                    for colvec, m in prevlevel:
                        if m is None:
                            for j, col in enumerate(cols):
                                if not isinstance(col, list):
                                    col = [col]
                                curlevel.append((col, j))
                        else:
                            for j in range(m + 1, len(cols)):
                                col = cols[j]
                                if not isinstance(col, list):
                                    col = [col]
                                curlevel.append((colvec + col, j))
                    level += 1

    def _status(self, reset_None_to_1=False, suffix=""):
        """
        Returns information that can be used to recreate the statistics table.

        INPUT:

        - ``reset_None_to_1`` -- change threshold None to 1 in the stored statistics
        - ``suffix`` -- read the stats table with this suffix appended

        OUTPUT:

        - ``stats_cmds`` -- a list of quadruples (cols, ccols, cvals, threshold) for input into add_stats
        - ``split_cmds`` -- a list of quadruples (cols, ccols, cvals, threshold) for input into add_stats with split_list=True
        - ``nstat_cmds`` -- a list of quintuples (col, grouping, ccols, cvals, threshold) for input into add_numstats
        """
        selecter = SQL(
            "SELECT cols, constraint_cols, constraint_values, threshold FROM {0} WHERE stat = %s"
        ).format(Identifier(self.stats + suffix))
        stat_cmds = list(self._execute(selecter, ["total"]))
        split_cmds = list(self._execute(selecter, ["split_total"]))
        nstat_cmds = []
        for rec in self._execute(selecter, ["ntotal"]):
            cols, cgcols, cvals, threshold = rec
            if cvals is None:
                grouping = cgcols
                ccols = []
                cvals = []
            else:
                grouping = cgcols[len(cvals):]
                ccols = cgcols[: len(cvals)]
            nstat_cmds.append((cols[0], grouping, ccols, cvals, threshold))
        if reset_None_to_1:
            for L in [stat_cmds, split_cmds, nstat_cmds]:
                for i in range(len(L)):
                    newval = list(L[i])
                    if newval[-1] is None:
                        newval[-1] = 1
                        L[i] = tuple(newval)
        return stat_cmds, split_cmds, nstat_cmds

    def refresh_stats(self, total=True, reset_None_to_1=False, suffix="", families_from=""):
        """
        Regenerate stats and counts, using rows with ``stat = "total"`` in the stats
        table to determine which stats to recompute, and the rows with ``extra = True``
        in the counts table which have been added by user searches.

        INPUT:

        - ``total`` -- if False, doesn't update the total count (since we can often
            update the total cheaply)
        - ``reset_None_to_1`` -- change threshold None to 1 in stored statistics
        - ``suffix`` -- appended to the table name when computing and storing stats.
            Used when reloading a table.
        - ``families_from`` -- the suffix of the stats table whose statistics
            families are rebuilt: the live one by default, ``suffix`` when it
            holds a loaded stats file.

        A live refresh claims the table's ``meta_tables`` row before it starts,
        by marking it invalid, and marks it valid again only at the end -- so
        the flag is false for the whole rebuild, and the row lock that claim
        takes is held until this transaction ends.  Every library write marks
        the same row too, so a writer and a refresh that overlap cannot
        interleave; one of them waits, and the two possible orders are the two
        acceptable outcomes:

        - the writer went first, so its rows are in the data this rebuild
          reads, and the caches this commits describe them; or
        - the refresh went first, and the writer's ``_break_stats`` lands
          afterwards, leaving the table invalid -- correctly, since its rows
          are not in the caches just built.

        Restoring the flag at the end without claiming it at the start would
        admit a third: a write committing mid-rebuild, its invalidation then
        overwritten by a refresh that had already counted some families
        without it.
        """
        self._logger.info("Refreshing statistics on %s" % self.search_table)
        t0 = time.time()
        with DelayCommit(self, silence=True):
            if not suffix:
                self.table._break_stats()
            # Determine the stats and counts currently recorded
            stat_cmds, split_cmds, nstat_cmds = self._status(reset_None_to_1, suffix=families_from)
            col_value_dict = self.extra_counts(include_counts=False, suffix=suffix)

            # Delete all stats and counts
            deleter = SQL("DELETE FROM {0}")
            self._execute(deleter.format(Identifier(self.stats + suffix)))
            self._execute(deleter.format(Identifier(self.counts + suffix)))

            # Regenerate stats and counts
            for cols, ccols, cvals, threshold in stat_cmds:
                if any(col not in self.table.search_cols for col in cols + ccols):
                    # Column may have been deleted
                    continue
                self.add_stats(cols, (ccols, cvals), threshold, suffix=suffix)
            for cols, ccols, cvals, threshold in split_cmds:
                if any(col not in self.table.search_cols for col in cols + ccols):
                    # Column may have been deleted
                    continue
                self.add_stats(cols, (ccols, cvals), threshold, split_list=True, suffix=suffix)
            for col, grouping, ccols, cvals, threshold in nstat_cmds:
                # Check the columns this command actually uses.  This used to
                # read the ``cols`` left over from the loops above -- unbound
                # when only numstats were recorded -- with the generator
                # variable shadowing ``col``.
                if any(c not in self.table.search_cols for c in [col] + grouping + ccols):
                    # Column may have been deleted
                    continue
                self.add_numstats(col, grouping, (ccols, cvals), threshold, suffix=suffix)
            self._add_extra_counts(col_value_dict, suffix=suffix)

            if total:
                # Refresh total in meta_tables
                self._set_total(self._slow_count({}, suffix=suffix, extra=False), suffix=suffix)
            self.refresh_null_counts(suffix=suffix)
            if not suffix:
                # Everything above ran in this transaction, so the caches now
                # agree with the data and the table can be marked valid with
                # them.  A suffixed refresh is rebuilding some other relation's
                # caches and says nothing about the live table.
                self.table._restore_stats()
            self._logger.info("Refreshed statistics in %.3f secs" % (time.time() - t0))

    def status(self, reset_None_to_1=False):
        """
        Prints a status report on the statistics for this table.
        """
        stat_cmds, split_cmds, nstat_cmds = self._status(reset_None_to_1)
        col_value_dict = self.extra_counts(include_counts=False)
        have_stats = stat_cmds or split_cmds or nstat_cmds
        if have_stats:
            for cols, ccols, cvals, threshold in stat_cmds:
                print("  ", end=" ")
                self._print_statmsg(cols, (ccols, cvals), threshold, tense="past")
            for cols, ccols, cvals, threshold in split_cmds:
                print("  ", end=" ")
                self._print_statmsg(cols, (ccols, cvals), threshold, split_list=True, tense="past")
            for col, grouping, ccols, cvals, threshold in nstat_cmds:
                print("  ", end=" ")
                self._print_statmsg([col], (ccols, cvals), threshold, grouping=grouping, tense="past")
            selecter = SQL("SELECT COUNT(*) FROM {0} WHERE extra = %s").format(Identifier(self.counts))
            count_nrows = self._execute(selecter, [False]).fetchone()[0]
            selecter = SQL("SELECT COUNT(*) FROM {0}").format(Identifier(self.stats))
            stats_nrows = self._execute(selecter).fetchone()[0]
            msg = (
                "hese statistics take up %s rows in the stats table and %s rows in the counts table."
                % (stats_nrows, count_nrows)
            )
            if len(stat_cmds) + len(split_cmds) + len(nstat_cmds) == 1:
                print("T" + msg)
            else:
                print("Altogether, t" + msg)
        else:
            print("No statistics have been computed for this table.")
        if col_value_dict:
            if have_stats:
                print(
                    "In addition to the statistics described above, "
                    "additional counts are recorded",
                    end=" ",
                )
            else:
                print("The following counts are being stored", end=" ")
            print(" (we collect all counts referring to the same columns):")
            for cols, values in col_value_dict.items():
                print(
                    "  (%s): %s row%s in counts table"
                    % (", ".join(cols), len(values), "" if len(values) == 1 else "s")
                )
        else:
            if have_stats:
                print("No additional counts are stored.")
            else:
                print("No counts are stored for this table.")

    def _copy_extra_counts_to_tmp(self):
        """
        Generates the extra counts in the ``_tmp`` table using the
        extra counts that currently exist in the main table.
        """
        col_value_dict = self.extra_counts(include_counts=False)
        self._add_extra_counts(col_value_dict, suffix="_tmp")

    def _add_extra_counts(self, col_value_dict, suffix=""):
        """
        Records the counts requested in the col_value_dict.

        INPUT:

        - ``col_value_dict`` -- a dictionary giving queries to be counted,
            as output by the ``extra_counts`` function.
        - ``suffix`` -- A suffix (e.g. ``_tmp``) specifying where to
            perform and record the counts
        """
        for cols, values_list in col_value_dict.items():
            if any(col not in self.table.search_cols for col in cols):
                # Column could have been deleted
                continue
            for values in values_list:
                query = self._join_dict(cols, values)
                # "is this one already recorded here", not "may it be served":
                # the caller is filling a counts table, and on the live table
                # it is doing so inside a refresh, which has marked the table
                # invalid.  The gated lookup would report every one of these
                # missing and recount them all.
                if self._cached_count(query, suffix=suffix) is None:
                    self._slow_count(query, record=True, suffix=suffix)

    def extra_counts(self, include_counts=True, suffix=""):
        """
        Returns a dictionary of the extra counts that have been added by explicit ``count`` calls
        that were not included in counts generated by ``add_stats``.

        The keys are tuples giving the columns being counted, the values are lists of pairs,
        where the first entry is the tuple of values and the second is the count of rows
        with those values.  Note that sometimes the values could be dictionaries
        giving more complicated search queries on the corresponding columns.

        INPUT:

        - ``include_counts`` -- if False, will omit the counts and just give lists of values.
        - ``suffix`` -- Used when dealing with ``_tmp`` or ``_old*`` tables.
        """
        selecter = SQL("SELECT cols, values, count FROM {0} WHERE extra ='t'").format(
            Identifier(self.counts + suffix)
        )
        cur = self._execute(selecter)
        ans = defaultdict(list)
        for cols, values, count in cur:
            if include_counts:
                ans[tuple(cols)].append((tuple(values), count))
            else:
                ans[tuple(cols)].append(tuple(values))

        return ans

    def _get_values_counts(
        self,
        cols,
        constraint,
        split_list,
        formatter,
        query_formatter,
        base_url,
        buckets=None,
        recursing=False,
        source=None,
    ):
        """
        Utility function used in ``display_data``, used to generate data for stats tables.

        Returns a list of pairs (value, count), where value is a list of values taken on by the specified
        columns and count is an integer giving the number of rows with those values.

        If the relevant statistics are not available, it will compute and insert them.

        INPUT:

        - ``cols`` -- a list of column names that are stored in the counts table.
        - ``constraint`` -- a dictionary specifying a constraint on rows to consider.
        - ``split_list`` -- see ``add_stats``.
        - ``formatter`` -- a dictionary whose keys are column names and whose values are functions that take a value of that column as input and return a string for display
        - ``query_formatter`` -- a dictionary whose keys are column names and whose values are functions that take a value of that column as input and return a string for inclusion in a url argument list
        - ``base_url`` -- the initial part of the url, including the '?' (and possibly some universal arguments)
        - ``buckets`` -- a dictionary with column names and keys and lists of strings as values.  See ``_bucket_iterator`` for more details
        - ``source`` -- used internally: counts rows computed for every family
          this call covers, read in place of the counts table when one of them
          could not be stored

        OUTPUT:

        - ``header`` -- a list of lists giving the values to print along the top or side of the table
        - ``data`` -- a dictionary with data on counts
        """
        selecter_constraints = [SQL("split = %s"), SQL("cols = %s"), SQL("count > 0")]
        if constraint:
            allcols = sorted(set(cols + list(constraint)))
            selecter_values = [split_list, Json(allcols)]
            for i, x in enumerate(allcols):
                if x in constraint:
                    cx = constraint[x]
                    if isinstance(cx, dict) and all(isinstance(k, str) and k and k[0] == "$" for k in cx):
                        # Have to handle some constraint parsing here
                        typ = self.table.col_type[x]
                        for k, v in cx.items():
                            if k in ['$gte', '$gt']:
                                oe = '>='
                                ko = '$gte' if k == '$gt' else '$gt'
                                op = '>' if k == '$gt' else '>='
                            elif k in ['$lte', '$lt']:
                                oe = '<='
                                ko = '$lte' if k == '$lt' else '$lt'
                                op = '<' if k == '$lt' else '<='
                            else:
                                raise ValueError("Unsupported constraint key: %s" % k)
                            selecter_constraints.append(SQL(
                                "((values->{0}?%s AND (values->{0}->>%s)::{1} {3} %s) OR "
                                "(values->{0}?%s AND (values->{0}->>%s)::{1} {2} %s) OR "
                                "(jsonb_typeof(values->{0}) = %s AND (values->>{0})::{1} {2} %s))".format(
                                    i, typ, op, oe)))
                            selecter_values.extend([k, k, v, ko, ko, v, "number", v])
                    else:
                        selecter_constraints.append(SQL("values->{0} = %s".format(i)))
                        selecter_values.append(Json(cx))
        else:
            allcols = sorted(cols)
            selecter_values = [split_list, Json(allcols)]
        positions = [allcols.index(x) for x in cols]
        if source is None:
            selecter = SQL("SELECT values, count FROM {0} WHERE {1}").format(
                Identifier(self.counts), SQL(" AND ").join(selecter_constraints)
            )
        else:
            # The same predicates, applied to the computed rows.
            selecter = SQL(
                "SELECT values, count FROM jsonb_to_recordset(%s::jsonb) "
                "AS c(cols jsonb, values jsonb, count bigint, split boolean) WHERE {0}"
            ).format(SQL(" AND ").join(selecter_constraints))
            selecter_values = [Json([
                {"cols": row[0].obj, "values": row[1].obj, "count": row[2], "split": row[3]}
                for row in source
            ])] + selecter_values
        headers = [[] for _ in cols]
        default_proportion = "      0.00%" if len(cols) == 1 else ""

        def make_count_dict(values, cnt):
            if isinstance(values, (list, tuple)):
                query = base_url + "&".join(query_formatter[col](val) for col, val in zip(cols, values))
            else:
                query = base_url + query_formatter[cols[0]](values)
            return {
                "count": cnt,
                "query": query,
                "proportion": default_proportion,  # will be overridden for nonzero cnts.
            }

        data = KeyedDefaultDict(lambda key: make_count_dict(key, 0))
        if buckets:
            buckets_seen = set()
            bucket_positions = [i for (i, col) in enumerate(cols) if col in buckets]
        for values, count in self._execute(selecter, values=selecter_values):
            values = [values[i] for i in positions]
            if any(
                isinstance(val, dict)
                and any(relkey in val for relkey in ["$lt", "$lte", "$gt", "$gte", "$exists"])
                and cols[i] not in buckets
                for (i, val) in enumerate(values)
            ):
                # For non-bucketed statistics, we don't want to include counts for range queries
                continue
            for val, header in zip(values, headers):
                header.append(val)
            D = make_count_dict(values, count)
            if len(cols) == 1:
                values = formatter[cols[0]](values[0])
                if buckets:
                    buckets_seen.add((values,))
            else:
                values = tuple(formatter[col](val) for col, val in zip(cols, values))
                if buckets:
                    buckets_seen.add(tuple(values[i] for i in bucket_positions))
            data[values] = D
        # Ensure that we have all the statistics necessary
        if recursing:
            families, missing = [], []
        elif not buckets:
            # Just check that the results are nonempty
            families = [(cols, constraint, split_list)]
            missing = [] if data else [0]
        else:
            # Make sure that every bucket is hit in data
            bcols = [col for col in cols if col in buckets]
            ucols = [col for col in cols if col not in buckets]
            families = [(ucols, bc, False) for bc in self._bucket_iterator(buckets, constraint)]
            missing = []
            for i, (_, bucketed_constraint, _) in enumerate(families):
                cseen = tuple(formatter[col](bucketed_constraint[col]) for col in bcols)
                if cseen not in buckets_seen:
                    missing.append(i)
                    logging.info(
                        "Adding statistics for %s with constraints %s"
                        % (
                            ", ".join(cols),
                            ", ".join(
                                "%s:%s" % (cc, cv)
                                for cc, cv in bucketed_constraint.items()
                            ),
                        )
                    )
        if missing:
            built = {}
            for i in missing:
                fcols, fconstraint, fsplit = families[i]
                built[i] = self._build_stats(fcols, fconstraint, split_list=fsplit)
            if any(b is not None and not b.stored and b.counts for b in built.values()):
                # Not everything could be stored, so the cache cannot be read
                # back: answer from one source, every family computed now.
                source = []
                for i, (fcols, fconstraint, fsplit) in enumerate(families):
                    b = built.get(i)
                    if b is None:
                        b = self._build_stats(fcols, fconstraint, split_list=fsplit, mode="never")
                    source.extend(b.counts)
            return self._get_values_counts(
                cols,
                constraint,
                split_list,
                formatter,
                query_formatter,
                base_url,
                buckets,
                recursing=True,
                source=source,
            )
        if len(cols) == 1:
            return headers[0], data
        else:
            return headers, data

    def _get_total_avg(self, cols, constraint, avg, split_list):
        """
        Utility function used in ``display_data``.

        Returns the total number of rows and average value for the column, subject to the given constraint.

        INPUT:

        - ``cols`` -- a list of columns
        - ``constraint`` -- a dictionary specifying a constraint on rows to consider
        - ``avg`` -- boolean, whether to compute the average
        - ``split_list`` -- see the ``add_stats`` method

        OUTPUT:

        - the total number of rows satisying the constraint
        - the average value of the given column (only possible if cols has length 1),
          or None if the average not requested
        """
        jcols = Json(cols)
        total_str = "split_total" if split_list else "total"
        totaler = SQL(
            "SELECT value FROM {0} WHERE cols = %s AND stat = %s AND threshold IS NULL"
        ).format(Identifier(self.stats))
        ccols, cvals = self._split_dict(constraint)
        totaler = SQL("{0} AND constraint_cols = %s AND constraint_values = %s").format(totaler)
        totaler_values = [jcols, total_str, ccols, cvals]
        cur_total = self._execute(totaler, values=totaler_values)
        if cur_total.rowcount == 0:
            # Missing when the family was built but not stored (see
            # _build_stats), so build it again and answer from that.
            built = self._build_stats(cols, constraint, split_list=split_list)
            if built is None or not built.stats:
                raise ValueError("Database does not contain stats for %s" % (cols[0],))
            if built.stored:
                return self._get_total_avg(cols, constraint, avg, split_list)
            found = dict(self._as_stored([row[1:3] for row in built.stats], ("text", "numeric")))
            return found[total_str], (found.get("avg") if avg else False)
        total = cur_total.fetchone()[0]
        if avg:
            # Modify totaler_values in place since query for avg is very similar
            totaler_values[1] = "avg"
            row = self._execute(totaler, values=totaler_values).fetchone()
            # A family recorded as empty has a total and no average.
            avg = None if row is None else row[0]
        else:
            avg = False
        return total, avg

    def create_oldstats(self, filename):
        """
        Temporary support for statistics created in Mongo.
        """
        name = self.search_table + "_oldstats"
        with DelayCommit(self, silence=True):
            creator = SQL('CREATE TABLE {0} (_id text COLLATE "C", data jsonb)').format(Identifier(name))
            self._execute(creator)
            self._db._apply_grant_policy(name, "oldstats")
            with open(filename) as F:
                try:
                    self._copy_from_stdin(F, self.search_table + "_oldstats")
                except Exception:
                    self._db._rollback()
                    raise
        print("Oldstats created successfully")

    def get_oldstat(self, name):
        """
        Temporary support for statistics created in Mongo.
        """
        selecter = SQL("SELECT data FROM {0} WHERE _id = %s").format(Identifier(self.search_table + "_oldstats"))
        cur = self._execute(selecter, [name])
        if cur.rowcount != 1:
            raise ValueError("Not a unique oldstat identifier")
        return cur.fetchone()[0]
