# Changelog

All notable changes to psycodict are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 1.0.0

The first release with a stable, documented API. It consolidates a large body
of standalone bug fixes, a driver port, a rebuilt query and data-management
layer, and full test coverage. Because it tightens several long-standing
defaults, it contains breaking changes; each is listed below with a one-line
migration note.

### Breaking changes

- **The search/extras table split is gone.** Tables are now a single table
  instead of a `search` table paired with an `extras` table. *Migration:* rerun
  `create_table` without the extras argument; columns that used to live in the
  extras table are ordinary columns now. (#59)
- **Ported from psycopg2 to psycopg 3.** psycodict no longer depends on
  psycopg2, and it re-exports `SQL`, `Identifier`, `Placeholder`, `Literal`,
  `Composable` and `Composed` from `psycodict` so callers need not import a
  driver directly. *Migration:* psycopg is a plain dependency, so
  `pip install psycodict` brings the pure-Python driver for your system
  `libpq`; add the `pgbinary` extra for the bundled binary build
  (`pip install "psycodict[pgbinary]"`) or `pgc` for a locally compiled one.
  The supported range is psycopg 3.x, version 3.2.4 or later -- the
  notification listener relies on psycopg 3.2 APIs and on 3.2.4's
  notification-delivery fix. Import the SQL composition classes
  from `psycodict` rather than `psycopg2.sql`. (#88)
- **The old `join_search` method is removed.** *Migration:* pass `join=` to
  `search` (or `count` / `lucky`) instead; see the joins section of
  QueryLanguage.md. (#89)
- **Non-public methods are underscore-prefixed.** The following are now private:
  `cursor` → `_cursor`, `log_db_change` → `_log_db_change`,
  `is_alive` → `_is_alive`, `is_read_only` → `_is_read_only`,
  `can_read_write_knowls` → `_can_read_write_knowls`,
  `can_read_write_userdb` → `_can_read_write_userdb`,
  `register_object` → `_register_object`, `logger` → `_logger`,
  `has_id` → `_has_id`. *Migration:* add the leading underscore at call sites,
  or stop calling them — none were part of the intended public API. (#92)
- **`count` and `count_distinct` no longer cache by default** (`record=False`).
  Search-page counts are still recorded. *Migration:* pass `record=True` to
  cache a count you will ask for repeatedly. (#93)
- **Numeric precision is derived from significant digits**, and an all-zero
  decimal round-trips to an exact integer zero rather than a slightly different
  float. *Migration:* none needed unless you relied on the previous, less
  precise rounding. (#94)
- **`reindex=False` is now an error in `rewrite` and `update_from_file`**
  instead of being silently ignored; `rewrite` no longer accepts the parameter
  at all, and its trailing parameters are keyword-only. *Migration:* drop
  `reindex=False`, or reindex explicitly after the operation. (#96)
- **`include_nones` defaults to `True`**, and the choice is stored per table.
  *Migration:* pass `include_nones=False` at `create_table` to keep the old
  behavior of omitting `None`-valued keys from result dictionaries. (#103)
- **Metadata format 1.** The layout of the `meta_*` tables is now versioned
  (format 0 is the unstamped 0.x baseline; format 1, which arrives with this
  release, adds `meta_indexes.whereclause`), stamped in the new `meta_format`
  table and checked on connect.  A format-0 database keeps working — every
  connection warns and operates at the old format, with the format-1 features
  unavailable — and read-only replicas need no action.  See
  MetadataFormats.md for the compatibility policy.  *Migration:* connect once
  with `PostgresDatabase(upgrade=True)` (or run `db.upgrade_metadata()`) to
  migrate the `meta_*` tables in place and silence the warning.  **Caveat:**
  do not run a pre-1.0 psycodict against a database a 1.0+ psycodict has
  created or migrated — it predates `meta_format`, so it cannot be told to
  refuse, and its index/reload paths would silently drop partial-index
  predicates.  This only matters during a mixed-version rollout. (#90, #110)
- **`Configuration` behaves like a library.** It no longer parses the host
  program's command line by default (`readargs` was auto-enabled in scripts
  and an unrecognized option raised `SystemExit`); with no explicit location
  the configuration file is discovered — `$PSYCODICT_CONFIG`, then
  `./config.ini` if it already exists, then `~/.psycodict/config.ini` — and a
  missing file is created under `~/.psycodict`, never in the working
  directory; the default `slow_queries.log` lands in a `logs` directory next
  to the configuration file (falling back to `~/.psycodict/logs` when that
  location is not writable); and the default secrets file sits next to the
  configuration file.  Existing `./config.ini` setups keep working unchanged.
  *Migration:* pass `readargs=True` in a script whose command line psycodict
  should parse; set `PSYCODICT_CONFIG` (or pass `config_file`) to pin a
  location.  Subclasses supplying their own parser (LMFDB, seminars) are
  unaffected. (#119)
- **`sum` and `random` honor the `saving` flag.** With the default
  `saving = False` they no longer write to the counts/stats cache tables (they
  were the only two paths that did). *Migration:* enable `saving` on the stats
  table — as data-management deployments already do — to persist computed
  statistics. (#118)
- **Python 3.9 or newer is required** (3.8 is past end of life). *Migration:*
  upgrade the interpreter; no code changes. (#121)

### Added

- **Joined queries.** `join=` on `search`, `count` and `lucky` supports inner,
  left, right and full joins, with `"table.column"` qualification in queries,
  projections, sorts, `$col` and `$raw`, and dotted paths in joined
  projections. (#89)
- **New query operators.** `$col` compares two columns, `$raw` documents the
  raw-SQL escape hatch, and `$size` constrains array/jsonb cardinality; path
  specifiers now work in plain projections and sorts, not just queries.
  (#89, #107, #108)
- **Partial indexes**, declared through the meta-index machinery (part of
  metadata format 1). (#110)
- **`staged()` transactional uploads** — a context manager that groups writes
  with write exclusion and drift detection. (#100)
- **`db.refresh_tables()`** re-reads the schema so structural changes are picked
  up without restarting the process. (#99)
- **Metadata format protocol.** The `meta_format` stamp — `(version,
  min_compat)` — written at creation and checked on connect; older-but-
  compatible databases warn and degrade gracefully instead of being refused,
  newer databases are accepted when their stamped `min_compat` admits this
  psycodict, migrations run stepwise via `db.upgrade_metadata()` /
  `PostgresDatabase(upgrade=True)`, and `db.meta_format` exposes the format a
  connection operates at.  MetadataFormats.md documents the policy and the
  checklist for future format changes. (#90, #110)
- **Query and lock introspection.** `show_queries` and `show_blocked` report
  running and blocked queries via `pg_blocking_pids`, and reloads now warn about
  outstanding locks. (#91)
- **Slow-query log analysis** in the new `psycodict.slowlog` module. (#102)
- **`db.compare` / `db.show_differences`** detect drift between two databases.
  (#101)
- **Schema-change notifications** and a small publish/subscribe layer built on
  PostgreSQL LISTEN/NOTIFY. (#111)
- **Documentation.** `DataManagement.md` (write side) and `Searching.md` (read
  API), plus docstring housekeeping across the package (#104, #105, #106);
  `Versioning.md` states what the version number promises (#123), and
  `CONTRIBUTING.md` and `SECURITY.md` set out the contribution workflow and
  the security policy.
- **A documentation site.** Sphinx/MyST build of the guides plus an autodoc
  API reference, built warning-free in CI and publishable on Read the Docs;
  the canonical copies of the guides stay at the repository root. (#122)
- **`psycodict.__version__`** — the package version as an attribute, and the
  single source of truth for packaging. (#121)

### Fixed

Roughly two dozen fixes landed while splitting the search/extras tables and
hardening standalone use; the highlights:

- Counts-table totals are now maintained correctly on writes rather than drifting
  out of sync. (#61–#87)
- `text[]` values no longer corrupt on `COPY` because of quoting. (#61–#87)
- A Python `None` in a jsonb value maps to SQL `NULL` with consistent semantics,
  including nested jsonb decoding. (#61–#87)
- `$maxgte` and related operators work without requiring custom SQL functions.
  (#61–#87)
- Statistics and counts no longer accumulate duplicate rows, and `refresh_stats`
  converges. (#97)
- Sage-free statistics, fresh-database bootstrap (`create=True`), and jsonb
  `$in` / `$nin` on composite values all work in standalone (non-LMFDB) use.
  (#56, #57)
- A leftover `_tmp` index or constraint is caught by a preflight check before a
  reload or rewrite. (#95)
- `create_table_like` preserves per-column `STORAGE` / `COMPRESSION` settings and
  analyzes the copy. (#98)
- `reload` with a metafile and resorting no longer fails with a `TypeError`.
  (#114)
- Non-inplace `update_from_file(restat=True)` publishes the refreshed
  statistics it computes (they used to be left orphaned in `_tmp` tables) and
  rebuilds the counts indexes on the table it swaps in. (#115)
- `copy_dumps` escapes the COPY delimiter inside text, json and array values,
  so its output round-trips through `COPY FROM` and matches `COPY TO` byte for
  byte. (#116)
- `postgresql_dbname` was the one option whose default ignored the `defaults`
  dictionary passed to `Configuration`. (#119)

### Security

- **Column types are validated against the whole string, not a prefix.** The
  type of a column has to be interpolated into `CREATE TABLE` and `ALTER TABLE`
  as SQL text, since PostgreSQL has no placeholder for a type. The check that
  guarded that interpolation matched a prefix, so a type beginning with a valid
  type — `text; ...`, `varchar(16); ...` — was accepted with the rest attached
  and executed. `create_table`, `create_table_like`, `add_column` and the
  column types read from the header of a reloaded data file
  (`reload(adjust_schema=True)`, `reload_all(adjust_schema=True)`) were all
  affected. Types are now validated by
  `psycodict.validation.validate_column_type`,
  which matches the complete string and returns the spelling that callers must
  emit; the character-type grammar it replaces was also malformed, so
  `varchar(N)`, `char(N)` and `character varying(N)` are now described
  deliberately rather than accepted as prefixes of `varchar`. A declaration is
  read in the order PostgreSQL writes it — a scalar type, then any array
  brackets, then a collation — so arrays of parameterized types and
  multidimensional arrays (`varchar(16)[]`, `numeric(10, 2)[][]`,
  `varchar(16)[] COLLATE "C"`) compose without a pattern for every combination,
  and a `COLLATE` clause is accepted only on a collatable type. An interval
  precision is a fractional-seconds precision, so it is now accepted only
  without a field restriction or with one that reaches `SECOND`
  (`interval day to second(6)`, not `interval day(3)`). An invalid type raises
  `InvalidColumnTypeError`, a subclass of both `ValueError` and the
  `RuntimeError` raised before. What psycodict checks before putting it into a
  statement now lives in its own module, `psycodict.validation`; the names are
  re-exported from `psycodict.base`, where they used to be.

- **Index and constraint definitions are validated when imported and again
  when used.** `meta_indexes` and `meta_constraints` hold what an index or
  constraint is rebuilt from, sometimes years and several psycodict versions
  after it was created, and in between the rows can be edited with plain SQL,
  exported to a file, carried to another database and imported, or restored
  from history. `create_index` and `create_constraint` checked their arguments,
  but nothing rechecked a row on the way back out, and the access method,
  column modifiers, storage-parameter names, check function and partial-index
  predicate were formatted into the statement as text. A poisoned
  `meta_indexes` row could therefore run its own statements the next time the
  index was restored. Definitions are now checked by
  `validate_index_definition` / `validate_constraint_definition` at import
  (`reload_indexes`, `reload_constraints`, the `revert_*` methods) and again
  immediately before the DDL is built, and everything they are built from is
  either a quoted identifier or fixed SQL selected by a validated key. An
  invalid definition raises `InvalidDefinitionError` (a `ValueError`). Names
  are held to what they must be rather than to a convention: every identifier
  is quoted, so a name may contain punctuation, spaces or non-ASCII characters,
  and what is refused is an empty name, a control character, or a name over
  PostgreSQL's 63-*byte* limit that the server would truncate into something
  the metadata does not name — refused wherever it arrives, including from a
  reloaded file, a reverted history version or a row edited in place, and
  refused rather than shortened, since a stored name is what the relation is
  called. Names psycodict *derives* — `_tmp`, `_oldN`, `_depN`, `_pkey` — go
  through one helper that keeps the suffix and shortens the base on a UTF-8
  character boundary, so no path relies on server-side truncation and no two
  paths can disagree about a derived name. A search table's own relations
  (`_counts`, `_stats` and their `_tmp`/`_oldN` copies) are concatenated rather
  than shortened, because PostgreSQL truncates consistently and an existing
  database already has them under the truncated spelling; creating one under an
  over-long name is refused instead. A
  `CHECK` constraint's function may be schema-qualified and is emitted as
  `"schema"."function"` rather than as one identifier. Boolean index storage
  parameters accept PostgreSQL's spellings (`on`, `yes`, `t`, `1`) and are
  stored normalized, floats are refused, and `gin_pending_list_limit` no longer
  carries a client-side maximum, since its ceiling depends on the server's
  architecture. Because
  the import runs inside the reload transaction, the metadata that was there
  before survives intact. A partial-index predicate remains raw administrative
  SQL, but may no longer contain a semicolon, a comment, a dollar-quoted string
  or control characters. The unused, unvalidated `_copy_from_meta` helper is
  gone. These rules live in `psycodict.validation`, next to the column-type
  grammar; `psycodict.base` no longer holds any of them.

- **A reconnect reproduces the connection it replaces.** `reset_connection`
  rebuilt the connection from the configuration alone, dropping the overrides
  passed to `PostgresDatabase(...)` — TLS mode and certificates, an alternate
  host, port, database or user, libpq `options`, connect and keepalive
  timeouts. A connection that dropped could come back weaker than the one it
  replaced, or somewhere else entirely. Options now come from one place
  (`_connection_options`), used for the first connection and every replacement;
  session setup moved into `_configure_session`, so the statement timeout and
  friends are reapplied rather than lost with the session they were set on; and
  a replacement is checked to have reached the same database as the same role,
  with the read-only, superuser, knowls and userdb capability flags recomputed
  from it instead of carried over. Retry behavior is unchanged: a standalone
  statement is retried once, and a statement inside `DelayCommit` still raises
  rather than replaying a transaction whose earlier statements are gone.
- **`PostgresDatabase(session_settings=...)`** applies `statement_timeout`,
  `lock_timeout`, `idle_in_transaction_session_timeout` or `application_name`
  to the main connection and to every replacement main connection. The 25
  second statement timeout for the `webserver` role is now the default value of
  this setting rather than a one-off `SET` in the constructor. A notification
  listener's connection deliberately does not inherit them — it exists to
  wait — though it does inherit the connection overrides that decide which
  server and database it reaches.

- **Search table names have one grammar, and table objects have their own
  registry.** A table name is used as a PostgreSQL identifier, as the key the
  table object is reached by, and as the stem of the files `copy_to` writes,
  but nothing checked it against any of those uses. A name with a path
  separator or a `..` component sent an export out of the folder it was asked
  for, and because table objects were stored in the database object's instance
  dictionary, a table named `conn`, `config` or `tablenames` — from
  `create_table` or from a `meta_tables` row edited with plain SQL — replaced
  that attribute. Names are now checked by `validate_search_table_name`
  (lowercase letters, digits and underscores, starting with a letter, at most
  63 bytes, not ending in a suffix psycodict appends to a table's own name, not
  the name of something else on the database object) in `create_table`,
  `create_table_like` and `rename_table`, where the limit is 49 bytes rather
  than PostgreSQL's 63 so that the relations psycodict names after the table
  (`<name>_counts_old<N>` is the longest) cannot be truncated into each other;
  names already in `meta_tables` may keep a legacy spelling but are checked as
  a set, before anything is registered, against the relations the database
  actually has — a row is refused if it names one of psycodict's own relations,
  ends in scratch space (`_tmp`, `_oldN`, `_depN`, `_pkey`), exceeds 63 bytes,
  claims a relation another row already claims, or lacks its counts or stats
  table, where "has" is decided against the spelling the catalog holds, since a
  legacy name long enough that `<name>_counts` does not fit in 63 bytes has that
  relation under the truncated one (a name with 62 or 63 bytes, whose counts and
  stats tables PostgreSQL would store as a single relation, is refused and
  said so); renaming a table plans the new names of its indexes and constraints
  before renaming anything, so the metadata and the catalog cannot end up with
  different spellings when substituting a longer table name pushes one past the
  limit; the transient index a staged write builds is named by one helper
  rather than by three concatenations; table objects live in `db.tables`; and
  the files an export generates go through
  `safe_child_path`, which resolves symlinks and refuses anything that is not
  under the requested folder. *Migration:* `db.tablenames` is now a sorted
  property derived from `db.tables` rather than a list to mutate, and
  attribute access (`db.mytable`) is unchanged. `reload_all` and `rename_table`
  raise `ValueError` where they used to `assert`.

- **Table creation no longer grants privileges to hard-coded roles.** Creating
  a search table granted `SELECT` on it to `lmfdb` and `webserver`, and
  `SELECT`/`INSERT` on its counts and stats tables, wherever those roles
  happened to exist; the metadata tables did the same, and a reload reapplied
  it. That is the LMFDB's deployment rather than a fact about a PostgreSQL
  database, so a new table holding anything at all was readable by two roles
  the administrator may never have heard of. Privileges are now stated by a
  `psycodict.grants.GrantPolicy`, passed as
  `PostgresDatabase(grant_policy=...)` and applied through one helper wherever
  psycodict creates or swaps a relation. *Migration:* the default policy grants
  nothing; LMFDB and any other deployment that wants the old behavior passes
  `LMFDBGrantPolicy()`. A policy that names a role the cluster does not have
  raises by default (`LMFDBGrantPolicy` warns and skips, as before), and
  `grant_select`, `grant_insert`, `grant_update` and `grant_delete` now require
  their `users` argument instead of defaulting to those roles.
- **A reload warns when it takes access away.** A reload swaps in a clone, and
  PostgreSQL gives a clone no privileges of its own, so under the default
  policy the replacement is reachable only by its owner even when the table it
  replaced was readable by an application role. That is what the policy asks
  for, but it should not be discovered by a website going dark, so psycodict
  logs a warning naming the roles that lost access.
- **A reload's backup table is no longer left as readable as the table it
  replaced.** PostgreSQL carries privileges along with a rename, so the `_oldN`
  table — a copy of the live data — inherited the live table's grants. The
  policy is now applied to it as its own relation kind, which grants nothing
  under `LMFDBGrantPolicy`. `reload_revert` applies the same rule, so reverting
  a reload no longer hands the restored table its backup's privileges and the
  backup the live table's. The legacy `_oldstats` relation has its own
  `oldstats` kind and keeps the read-only access it always had, rather than
  being treated as an ordinary stats table (which under `LMFDBGrantPolicy`
  would have given the website `INSERT` on it). Note that the *default* policy
  names no roles, so it revokes nothing: a freshly created relation has no
  non-owner grants to begin with, but a renamed one keeps the ACL it had.

### Infrastructure

- A test suite of 500+ tests and a continuous-integration workflow covering the
  supported Python and PostgreSQL versions, plus downstream regression jobs that
  run LMFDB and seminars against the new code. (#58)
- `config.ini` is no longer tracked in the repository; copy
  `config.ini.example` (or rely on the configuration discovery above). (#120)
- A trusted-publishing release workflow: publishing a GitHub release builds
  the distributions, checks their metadata and uploads to PyPI via OpenID
  Connect — no long-lived token is stored anywhere. (#113)
- `CITATION.cff`, so GitHub renders a citation for the package. (#124)

### Fixed after the first release candidates

- **`max_id` and `min_id` compose the table name they are given.** Both took a
  `table=` argument and formatted it into the statement as text, so a name
  needing quotes was a syntax error and a name carrying its own statement ran
  it. Both now use `Identifier`. `max_id` returns -1 for an empty table, which
  is the only empty sentinel: 0 is a real id, and `random()` treated a table
  whose single row had id 0 as empty.
- **Approximate statistics are scaled by the table they describe.**
  `_approx_most_common` took `reltuples` from a hard-coded `public.nf_fields`
  while taking frequencies from the real table, so on every other table the
  estimate was that table's frequencies multiplied by an unrelated row count.
  The array type it casts to is now built by the validated
  `array_cast_type_sql`, which adds the dimension to the data type instead of
  after the column declaration: appending `[]` to a collated column type gave
  the unparseable `text COLLATE "C"[]`.
- **`update_from_file` no longer shares log state between calls.** Its
  `logging` default was a dictionary literal that the method wrote `logid` and
  `aborted` into, so consecutive default calls saw each other's values and a
  caller-supplied dictionary came back modified. The default is now `None` and
  the mapping is copied per call.
- **Random selection edge cases.** `random(query, pick_first=...)` returned
  `None` rather than raising `IndexError` when nothing satisfies the query; a
  projected value of `0`, `False`, `""` or `[]` counts as a result instead of
  being skipped until `maxtries` ran out; a row that exists with SQL `NULL` in
  the column a scalar projection names returns `None`, as `lucky` does, rather
  than being mistaken for a missing id; `random_sample` raises `ValueError`
  naming the accepted modes instead of silently returning `None` for an
  unknown one; and a repeatable `choice` sample uses a local
  `random.Random(seed)` rather than reseeding the process-wide generator.

- **`stats_valid` is enforced, not just recorded.** Write paths cleared the
  flag but read paths ignored it, so a count cached before a `restat=False`
  write kept being served afterwards -- verified: a query counted at 67, then
  every matching row changed, still answered 67. Every lookup that would serve
  a cached answer now reports a miss while the flag is false: `quick_count`,
  `quick_count_distinct` and `_quick_statistic`, which is what makes `count`,
  `max`, `min` and `sum` compute the answer instead of returning a recorded
  one. The line is whether a miss costs one bounded query or a rebuild, so
  these are deliberately not gated: the empty-query `total`, maintained on
  every write and so exact; the `_status` / `status` / `extra_counts`
  inventory, which is how `refresh_stats` discovers what to recompute;
  `_has_stats` / `_has_numstats`, which decide whether a whole statistics
  family needs computing; and `null_counts`, whose fallback is one full count
  *per search column*. Gating that last group made `column_counts`, `numstats`
  and `null_counts` rebuild on every call with nothing to converge on, since
  only `refresh_stats` restores the flag -- measured on the LMFDB, four minutes
  of downstream suite became over forty-five. **The gap that leaves:**
  `column_counts`, `numstats` and `null_counts` can still report a value
  recorded before an unrefreshed write.
  Closing it needs freshness per statistic rather than one flag per table,
  which is a metadata format change; `refresh_stats()` is the remedy
  meanwhile. A suffixed (`_tmp`, `_oldN`) table is not gated by the live
  table's flag, since it carries its own caches.
- **The flag is the database's, and it is tested in the same statement as the
  cache.** Each gated lookup carries `AND EXISTS (SELECT 1 FROM meta_tables
  WHERE name = %s AND stats_valid)` into the `SELECT` that reads the cached
  row, rather than consulting the `_stats_valid` attribute a table object was
  built with. That attribute is a copy: another process's `restat=False` write
  moves the row and not the copy, so a second webserver process would have gone
  on serving the counts it had cached, and a rolled-back transaction moves the
  copy and not the row. Testing the flag in one statement and reading the cache
  in the next would leave a window between two snapshots for a write to commit
  in, so both readings go into one statement. `count()` on an empty query
  likewise answers from `meta_tables.total` rather than from `self.total` --
  a single-row metadata lookup, not a scan -- so a total another process
  changed is the one served. `_break_stats` and `_restore_stats` now issue
  their `UPDATE` unconditionally, since a transition skipped because the local
  copy already said so is a transition skipped on stale information; the row
  lock that `UPDATE` takes is also what serializes a refresh against concurrent
  writers, a refresh now claiming the row before it rebuilds anything rather
  than only restoring it at the end. A value a reader computes on a miss (by
  `count`, `count_distinct`, `max`/`min`/`sum`, `random`, or a family built
  for `column_counts`, `numstats` or `_get_values_counts`) is recorded only
  in a transaction of its own, only if the `meta_tables` row's `xmin` is
  unchanged since before it was computed, checked under READ COMMITTED and a
  shared per-table advisory lock, so a slow count cannot overwrite a refresh
  that committed while it ran. Every write takes that lock exclusively before
  touching the table, so writers and refreshes take their locks in one order.
  When recording is skipped, or fails for want of privileges, the call still
  answers from what it computed, and a failed recording never rolls back a
  caller's transaction. An explicit `add_stats` or `add_numstats` is a write:
  it takes the lock before reading anything, and raises rather than storing
  from a REPEATABLE READ snapshot older than the last write. An empty family
  is recorded as a total of 0.
- **Every replacement and bulk path makes its validity transition, in the
  transaction that does the work.** `update_from_file` (in place or not),
  `rewrite`, `reload`, `reload_all`, `reload_revert` and the staged swaps could
  all change the live data while leaving `stats_valid = true`, so the new gate
  went on serving the old counts. `_swap_in_tmp` and `reload_final_swap` now
  take the intended state as an argument and write it with the renames:
  true when the counts and stats arriving at the live names were rebuilt or
  loaded for the data arriving with them, false when the old cache companions
  are kept. A `metafile`'s own `stats_valid` can veto but not vouch: a false
  there keeps cache files loaded alongside it invalid, and an explicit
  `restat=True` now rebuilds loaded cache files rather than skipping the
  refresh when both are present, replaying the statistics families the loaded
  stats file lists. `reload_revert` invalidates (a backup carries
  no validity bit of its own) and also recounts the total, and nothing inherits
  the old live table's flag.
- **`reload` returns what it prepared, and `reload_all` finalizes that.**
  `reload_all` runs every reload before any swap, and built each deferred
  swap's list of relations from the files in the input folder. That is not the
  list `reload` prepared: a saving table's reload always readies *both* cache
  companions, refreshing them when a file is missing, so a folder with no
  `_counts.txt` produced a swap naming only the search table — stranding the
  refreshed companions under `_tmp` and leaving the old live ones, describing
  data that had just been replaced, paired with the new data and (once the
  transitions above were added) marked valid. `reload` now returns a
  `ReloadPlan` with the exact swap list, the intended `stats_valid` and the
  resolved `ordered`, and `reload_all` passes it straight through, so
  preparation and finalization cannot drift apart. `stats_valid` is true only
  when both cache companions are in the list actually being swapped.
- **Cache maintenance asks whether the row exists, not whether it may be
  served.** `_record_count`, `_record_count_distinct` and `_record_statistic`
  chose between `INSERT` and `UPDATE`/`DELETE` by calling the public lookups,
  which under the new gate answer "missing" for a row that is physically there
  -- on every invalid table, which is every table they run on. Each write left
  a second row behind under a key the rest of the code takes to identify at
  most one; the plainest case was a write clearing the flag and then
  duplicating the `{}` total row it maintains. They now use private physical
  lookups that ignore the flag. This is also the first thing ever to reach
  `_record_count_distinct`'s update statement, which named a column `stats`
  that has always been called `stat`; like the other recorders it now gives
  up quietly where that update is not permitted (the webserver role may only
  `INSERT`), so `count_distinct` still returns its answer.
- **Bulk paths run `ANALYZE`.** A relation that has just been bulk loaded has
  no planner statistics until autovacuum reaches it, so queries against it are
  costed as though it were tiny. Replacement tables are analyzed while still
  named `_tmp` -- before the swap, and outside its transaction, since the
  catalog entry follows the relation through the rename -- which covers
  `reload`, `rewrite`, non-inplace `update_from_file` and staged commits
  through the one helper they share; `copy_from` analyzes the live table it
  loaded into.

- **A database operates in exactly one schema.** `PostgresDatabase` takes a
  `schema=` argument (default `"public"`, so nothing changes for existing
  deployments), validates it as an identifier, and pins `search_path` to it on
  the first connection and on every replacement. Catalog inspection was
  previously a mixture of hard-coded `'public'` and no filter at all -- 30-odd
  queries across `pg_tables`, `pg_indexes`, `pg_class`, `pg_constraint` and
  `information_schema` -- so with two schemas holding a relation of the same
  name, column discovery could mix their columns, an index or constraint in
  the other schema counted as present, `_all_tablenames` listed the name
  twice, and a lock on the other schema's copy refused a write to this one.
  Every one is now filtered to the selected schema, which is bound as a value
  rather than interpolated, and the advisory lock that orders cache recording
  against writes is keyed by the schema-qualified table name, since advisory
  locks span schemas. The schema goes into `search_path` as one quoted
  identifier rather than as text (a `search_path` is a comma-separated list,
  in which a name needing quotes is parsed rather than used), `pg_temp` is
  named after it so a temporary relation cannot shadow a real one, and
  `current_schema()` is checked afterwards, since PostgreSQL silently ignores
  an entry naming a schema that is missing or not accessible. *Migration:*
  none unless you were relying on psycodict seeing relations outside `public`,
  which it did only by accident. The schema must exist and the role needs
  `USAGE` on it; the name `$user` is refused, PostgreSQL substituting the
  role's name for it even when quoted.

- **`resort()` rebuilds and swaps instead of renumbering in place.** It was a
  disabled no-op (the in-place `UPDATE` of every id stalled replication and left
  the rows in their old physical order, defeating the point of id-ordering).
  It now dumps the table, loads it into a fresh table whose ids are assigned
  `1..N` in sort order, and swaps it in through `reload`'s machinery -- primary
  key, indexes, constraints, grants and counts/stats companions rebuilt,
  `ANALYZE` run, previous table kept as an `_oldN` backup. **The ids change.**
  A table already ordered reports nothing to do unless `force=True`.
  Writes through psycodict wait for a running resort rather than being lost
  in its swap, and `rewrite()` reads and applies its rows in one locked
  transaction, so a resort cannot renumber the ids in between.
  `reload_revert()` now marks an `id_ordered` table `out_of_order`, since the
  restored rows' order state is not kept with the backup. An id-ordered sort
  may end in an ascending `id` but not contain a descending one, which
  `set_sort`, `resort` and an ordered `metafile` now refuse. If an enclosing
  transaction rolls back (including through a failed commit, an aborted
  `staged()` block or a lost connection), table objects stop claiming the order it undid and get
  back their previous sort; `resort()` reads the sort and order flags from
  `meta_tables`, and is no longer available on a staged handle.
- **Row-level writes no longer resort.** `resort=True` on `insert_many`,
  `update`, `copy_from` or an in-place `update_from_file` now raises and points
  at `resort()`, so a small write cannot silently trigger a full-table rebuild;
  `resort=False` is unaffected. `reload`, `rewrite` and a non-inplace
  `update_from_file` still establish order as part of the replacement they were
  already building. *Migration:* drop `resort=True` from row-level calls and
  call `table.resort()` in a maintenance window instead.
- **`finalize_changes()` is removed.** It was a documented public no-op; the
  supported write methods already leave `total`, the order flag and
  `stats_valid` correct when they return.
- **`resort=False` no longer suppresses the order bookkeeping.** Whether an
  update can move the id order is now decided from the file's columns rather
  than from the `resort` option, so an `update_from_file` or `rewrite` that
  touches a sort column marks the table `out_of_order` even when it was told
  not to rebuild — on the in-place path, on the replacement path, and through a
  staged commit. Previously such a write could leave `out_of_order = false`
  standing, an assertion search code is allowed to act on by replacing
  `ORDER BY <sort>` with `ORDER BY id`. *Migration:* none; run `resort()` on
  tables the audit below reports as `MISMATCH`.
- **A reload that assigns or renumbers ids does not trust loaded cache
  files.** A `countsfile`/`statsfile` pair was exported for the old ids, so a
  cached count of a query on `id` described other rows once `resort` (or a
  search file without ids) renumbered them. Such a reload now leaves
  `stats_valid` false unless `restat` rebuilds the caches; a reload that is
  handed cache files it will not load says so rather than dropping them
  silently. `resort()` renumbers too, so on a table without `saving`, where
  nothing rebuilds the caches, it ends invalid. *Migration:* run
  `refresh_stats()` after a `resort()` on such a table.
- **A `metafile` claiming to be ordered must install a sort.** `reload` now
  refuses one carrying `id_ordered = true`, `out_of_order = false` and no
  sort: there is nothing for ascending `id` to follow, so the flags assert an
  invariant that cannot hold. Previously the rows were numbered by the sort
  the file was *replacing* and the table went live in exactly the state the
  audit reports as an error. The check runs before anything is rebuilt or
  swapped, so a rejected reload leaves the live table untouched. *Migration:*
  give such a metafile a sort, or let it record `out_of_order = true`.
- **`scripts/audit_id_order.py`**, a read-only check that streams each
  `id_ordered` table in sort order and reports whether its ids actually
  increase, since the flag can drift. Each table is audited in a read
  transaction of its own, so one table's error does not poison the rest of the
  run, and `id_ordered` with no configured sort is reported as an error rather
  than trivially passing.

- **psycopg is a plain dependency.** `pip install psycodict` now installs a
  working package (pure-Python psycopg using the system `libpq`); `pgbinary`
  adds the bundled binary build and `pgc` a locally compiled one. The
  `pgsource` extra is removed -- plain install replaces it -- and a `<4` ceiling
  keeps an unreviewed future driver major out of a 1.x environment. *Migration:*
  replace `psycodict[pgsource]` with plain `psycodict`; `psycodict[pgbinary]` is
  unchanged.
- **Search-data export files carry an optional format marker.** A file written
  by `copy_to`/`rewrite` now begins with `# psycodict-export-format: 1`; a file
  without one is format 0, so every older export still loads, and a reader
  refuses a version it does not understand before loading any data. This is the
  data-file format, distinct from the `meta_*` metadata format. Versioning.md
  states the realistic compatibility promise (newer readers read older files,
  not necessarily the reverse) and decouples both format numbers from the
  package major version.
- **Generic defaults instead of LMFDB ones.** The default database name is
  `postgres` rather than `lmfdb` -- the maintenance database conventionally
  created with a PostgreSQL cluster, so the one most likely to exist. (Note
  that it is not libpq's own default, which is the connection user name.)
  Deployments name their own database in the config or constructor, as LMFDB
  already does. The unused `secretsfile` argument to `PostgresDatabase` is
  removed (secrets-file resolution lives in `Configuration`).
- **Packaging.** The source distribution is complete -- tests including
  `conftest.py`, the maintenance scripts, the guides and metadata files -- and
  CI unpacks it and runs its database-free tests, so a missing file fails the
  build. The release workflow's actions are pinned to commit SHAs, and the
  install smoke tests assert `importlib.metadata.version == __version__` and run
  `pip check` for both a plain and a binary-extra install.
- **The public API is defined by `__all__`.** Each module now declares the
  names psycodict promises to keep across 1.x, and the API reference documents
  exactly those (Sphinx `undoc-members` is off). A name absent from `__all__` --
  even one with a docstring -- is implementation: not part of the stability
  promise, though **explicit imports of it still resolve**, so
  `from psycodict.utils import range_formatter` keeps working. *Wildcard*
  imports do change: `from psycodict.utils import *` now binds only the four
  curated names rather than every non-underscore module name, so a module that
  relied on `import *` to pull in a helper may bind fewer names than before.
  `tests/test_public_api.py` freezes the surface, and checks the wildcard
  behavior of every module, so a change to either is deliberate. Versioning.md is
  rewritten around this, and states that `db[name]` is the canonical table lookup
  while `db.<name>` is convenience syntax a real database attribute wins over --
  so adding a method in a minor release never makes a table unreachable through
  `db[name]`.

- **No implicit statement timeout from a role name.** A connection as
  `webserver` was silently given a 25 second `statement_timeout`; a generic
  library should not act on a role name, so that special case is gone.
  `session_settings=` still applies (and survives reconnects) -- a deployment
  that wants a timeout passes it explicitly. **LMFDB does this in its subclass**
  ([lmfdb#7131](https://github.com/LMFDB/lmfdb/pull/7131)); land that before
  bumping LMFDB to a psycodict that includes this change, or the web workers
  lose their timeout. *Migration:* pass
  `session_settings={"statement_timeout": "25s"}` (or your value) when
  constructing the database.

### Release candidates

1.0.0 is published as a sequence of release candidates first. `pip` ignores
them unless asked (`pip install --pre psycodict`), so a deployment can run
against the real artifact before the version everybody gets by default exists.
Each candidate is the whole of 1.0.0 as it stood when it was built; this list
records only what changed between them.

- **1.0.0rc2** — adds everything under **Security** above: the five findings of
  the August 2026 audit, two of which were confirmed exploitable end to end
  (a column type carrying its own statements into DDL, and a poisoned
  `meta_indexes` row executing on `restore_index`). Also `psycodict.validation`,
  the module those checks now live in. **rc1 has none of this; upgrade rather
  than pin to it.** One of the five changes a default a deployment may be
  relying on: the default grant policy grants nothing, so a deployment that
  wants the privileges psycodict used to hand out has to say so with
  `grant_policy=`. Read the *Migration* note on that entry before upgrading
  anything that creates or reloads tables. (#133–#137)
- **1.0.0rc1** — the first candidate, and the rehearsal of the trusted-publishing
  path: it created the project on PyPI without touching the version `pip`
  installs by default.

## 0.1.x and earlier

Pre-1.0 releases did not keep a changelog.
