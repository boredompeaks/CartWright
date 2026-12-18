"""Consume a real ``pg_dump`` artifact: sniff it, restore it into an ephemeral
database, and verify the result against a manifest taken at backup time.

``backup_db`` takes dumps; this module is the half that proves a dump is
usable. ``restore_drill`` used to rehearse only a ``dumpdata`` fixture
round-trip, which cannot detect a truncated or corrupt archive because it never
opens the file the backup command wrote. Everything here works on that file.

Two rules shape the design:

* Nothing here touches a configured database. The restore target is a database
  this module creates and drops, whose name must carry ``PREFIX``.
* A verification that cannot be computed is a failure, not a pass. A missing
  manifest, a table the manifest names but the restore does not have, or a
  ``pg_restore`` that exits non-zero all fail the drill instead of being
  skipped, because the question the drill answers is exactly "is this archive
  complete".
"""

import hashlib
import json
import os
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

# Module binding, not from-names: tests patch django.db.connections and
# django.db.transaction.atomic at the origin module.
from django import db

# Every artifact this module or backup_db writes starts with these five bytes
# (the pg_dump custom-format magic); a file that does not is refused before any
# subprocess runs.
PGDMP_MAGIC = b"PGDMP"

# The ephemeral target's name must carry this prefix: a drill that restores over
# a real database is the incident, not the rehearsal.
PREFIX = "restore_drill_verify_"

MANIFEST_SUFFIX = ".manifest.json"

PG_RESTORE_HINT = "postgresql-client (pg_restore from the same or a newer major)"
PG_CREATEDB_HINT = "postgresql-client (createdb/dropdb)"


class ArtifactError(Exception):
    """A dump or manifest that cannot be used; the message says why."""


def sniff(path):
    """Return the archive format version from a custom-format dump's header.

    Reads only the first bytes, so a truncated file is refused here rather
    than by ``pg_restore`` after it has already started writing rows.
    """
    path = Path(path)
    try:
        with open(path, "rb") as handle:
            head = handle.read(8)
    except OSError as exc:
        raise ArtifactError(f"cannot read backup artifact '{path}': {exc}") from exc
    if len(head) < len(PGDMP_MAGIC) or head[: len(PGDMP_MAGIC)] != PGDMP_MAGIC:
        # The common accident is a dump truncated before the header finished,
        # so name both cases instead of only the empty one.
        if not head:
            raise ArtifactError(
                f"'{path}' is empty: a zero-byte file is a backup of nothing."
            )
        raise ArtifactError(
            f"'{path}' is not a pg_dump custom-format archive (its first bytes "
            f"are not {PGDMP_MAGIC!r}); backup_db writes --format=custom dumps."
        )
    return head[5] if len(head) > 5 else None


def file_sha256(path):
    """SHA-256 of a file's bytes, for binding a manifest to its artifact."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise ArtifactError(f"cannot read backup artifact '{path}': {exc}") from exc
    return digest.hexdigest()


def binary(name, hint):
    found = shutil.which(name)
    if not found:
        raise ArtifactError(
            f"cannot run the drill: {name} is not on PATH. Install the "
            f"PostgreSQL client ({hint}) on the host that runs this command."
        )
    return found


def target_name(stamp):
    return f"{PREFIX}{stamp}"


def check_target_name(name):
    """Refuse a restore target that is not one this module created."""
    if not name or not str(name).startswith(PREFIX):
        raise ArtifactError(
            f"refusing to restore into '{name}': the drill only writes to a "
            f"database it created, whose name starts with '{PREFIX}'."
        )
    return name


@dataclass
class Manifest:
    """What the backup contained, as counted at backup time."""

    tables: dict = field(default_factory=dict)
    fks: list = field(default_factory=list)
    source_engine: str = ""
    stamp: str = ""
    artifact: str = ""
    artifact_sha256: str = ""

    @classmethod
    def load(cls, path):
        path = Path(path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ArtifactError(
                f"no manifest at '{path}': the drill compares the restored copy "
                f"against counts taken when the backup was made, so it cannot "
                f"verify an archive without one. Take the backup with "
                f"`manage.py backup_db` (it writes the manifest beside the dump), "
                f"or pass --manifest."
            ) from exc
        except (OSError, ValueError) as exc:
            raise ArtifactError(f"cannot read manifest '{path}': {exc}") from exc
        if not isinstance(raw, dict):
            raise ArtifactError(
                f"manifest '{path}' is not a JSON object, so it names neither "
                f"an artifact nor tables; a manifest must be the object "
                f"`manage.py backup_db` writes."
            )
        tables = raw.get("tables")
        if not isinstance(tables, dict) or not tables:
            raise ArtifactError(
                f"manifest '{path}' names no tables, so there is nothing to "
                f"compare; a manifest with an empty table set verifies nothing."
            )
        try:
            counts = {str(k): int(v) for k, v in tables.items()}
        except (TypeError, ValueError) as exc:
            raise ArtifactError(
                f"manifest '{path}' has a table row count that is not an integer: {exc}"
            ) from exc
        artifact_name = raw.get("artifact")
        if not isinstance(artifact_name, str) or not artifact_name.strip():
            raise ArtifactError(
                f"manifest '{path}' does not name the artifact it describes. "
                f"A manifest is only valid for the dump it was written beside; "
                f"take the backup with `manage.py backup_db` (it records "
                f"'artifact'), or pass the manifest written for this dump."
            )
        artifact_sha256 = raw.get("artifact_sha256", "")
        if not isinstance(artifact_sha256, str) or not artifact_sha256:
            raise ArtifactError(
                f"manifest '{path}' has no content hash. A manifest without "
                f"artifact_sha256 is legacy or untrusted: the drill cannot bind "
                f"it to the artifact's bytes. Re-take the backup with "
                f"`manage.py backup_db` (it records the hash), or pass a "
                f"manifest that carries one."
            )
        if len(artifact_sha256) != 64 or any(
            ch not in "0123456789abcdef" for ch in artifact_sha256
        ):
            raise ArtifactError(
                f"manifest '{path}' has an artifact_sha256 that is not a "
                f"lowercase sha256 hex digest."
            )
        raw_fks = raw.get("foreign_keys", [])
        if not isinstance(raw_fks, list):
            raise ArtifactError(
                f"manifest '{path}' has a foreign_keys value that is not a "
                f"list; a manifest whose checks cannot be read verifies nothing."
            )
        fks = []
        for index, row in enumerate(raw_fks):
            if not isinstance(row, dict):
                raise ArtifactError(
                    f"manifest '{path}' foreign key row {index} is not an "
                    f"object; a check that cannot be read must not be skipped."
                )
            try:
                values = [row[k] for k in ("name", "child", "parent", "definition")]
            except KeyError as exc:
                raise ArtifactError(
                    f"manifest '{path}' foreign key row {index} is malformed "
                    f"({exc}); a check that cannot be read must not be skipped."
                ) from exc
            if any(not isinstance(value, str) or not value.strip() for value in values):
                raise ArtifactError(
                    f"manifest '{path}' foreign key row {index} is malformed: "
                    f"name, child, parent and definition must be non-empty "
                    f"strings."
                )
            check = FkCheck(*values)
            if check.violation_sql() is None:
                raise ArtifactError(
                    f"manifest '{path}' foreign key row {index} has a definition "
                    f"that cannot be checked: {check.definition!r}."
                )
            fks.append(check)
        return cls(
            tables=counts,
            fks=fks,
            source_engine=str(raw.get("source_engine") or ""),
            stamp=str(raw.get("stamp") or ""),
            artifact=artifact_name.strip(),
            artifact_sha256=artifact_sha256,
        )


def default_manifest_path(dump_path):
    """The manifest backup_db writes beside a dump: <name>.dump.manifest.json."""
    return Path(str(dump_path) + MANIFEST_SUFFIX)


def quote_ident(name):
    """Quote an identifier the way PostgreSQL does, tolerating a schema prefix."""
    parts = str(name).split(".")
    return ".".join(
        '"' + part.replace('"', '""') + '"' if not part.startswith('"') else part
        for part in parts
    )


_FK_SQL = """
SELECT con.conname,
       child.relname AS child_table,
       parent.relname AS parent_table,
       pg_get_constraintdef(con.oid) AS definition
  FROM pg_constraint con
  JOIN pg_class child ON child.oid = con.conrelid
  JOIN pg_class parent ON parent.oid = con.confrelid
 WHERE con.contype = 'f'
   AND child.relnamespace = 'public'::regnamespace
 ORDER BY child.relname, con.conname
"""


@dataclass
class FkCheck:
    name: str
    child_table: str
    parent_table: str
    definition: str

    def violation_sql(self):
        """Count child rows that point at no parent row.

        PostgreSQL's own ``NOT VALID``/``VALIDATE`` machinery would refuse a
        violating row at insert time, but it says nothing about a restore that
        dropped a parent table's rows wholesale; this asks the question the
        restore needs answered.
        """
        # The constraint definition is server-authored text in the form
        # "FOREIGN KEY (a, b) REFERENCES t(x, y) ..."; take the column list only
        # and build NOT EXISTS against the parent's referenced columns.
        cols = _fk_columns(self.definition)
        if not cols:
            return None
        child_cols, parent_cols = cols
        pairs = " AND ".join(
            f"p.{quote_ident(pc)} = c.{quote_ident(cc)}"
            for cc, pc in zip(child_cols, parent_cols, strict=True)
        )
        # MATCH SIMPLE: a composite FK is satisfied when ANY column is NULL, and
        # a single-column FK is satisfied when it is NULL. Counting those as
        # violations would fail every archive that has an optional relation
        # (a guest order's user, an order with no coupon), which is most of them.
        not_null = " AND ".join(f"c.{quote_ident(cc)} IS NOT NULL" for cc in child_cols)
        child = quote_ident(self.child_table)
        parent = quote_ident(self.parent_table)
        return (
            f"SELECT count(*) FROM {child} c WHERE {not_null} "
            f"AND NOT EXISTS (SELECT 1 FROM {parent} p WHERE {pairs})"
        )


def _fk_columns(definition):
    """Extract (child columns, parent columns) from a FOREIGN KEY definition."""
    text = str(definition)
    try:
        after_fk = text.split("FOREIGN KEY", 1)[1]
        child_part, rest = after_fk.split("REFERENCES", 1)
        child_cols = _split_ident_list(child_part)
        parent_part = rest.split("(", 1)[1].split(")", 1)[0]
        parent_cols = _split_ident_list("(" + parent_part + ")")
    except (IndexError, ValueError):
        return None
    if not child_cols or len(child_cols) != len(parent_cols):
        return None
    return child_cols, parent_cols


def _split_ident_list(text):
    inner = text.split("(", 1)[1].split(")", 1)[0]
    return [part.strip().strip('"') for part in inner.split(",") if part.strip()]


def fk_checks(rows):
    return [
        FkCheck(name=r[0], child_table=r[1], parent_table=r[2], definition=r[3])
        for r in rows
    ]


def compare(manifest, counts, missing):
    """Return a list of human-readable mismatches; empty means verified."""
    problems = []
    for table in sorted(missing):
        problems.append(f"{table}: in the manifest but absent from the restore")
    for table in sorted(manifest.tables):
        if table in missing:
            continue
        expected = manifest.tables[table]
        actual = counts.get(table)
        if actual is None:
            problems.append(f"{table}: count could not be read from the restore")
        elif actual != expected:
            problems.append(
                f"{table}: backup had {expected} row(s), restore has {actual}"
            )
    return problems


def run_pg(argv, env=None, timeout=1800):
    """Run a pg client and return (returncode, stdout, stderr)."""
    completed = subprocess.run(
        argv,
        capture_output=True,
        check=False,
        env=env or dict(os.environ),
        timeout=timeout,
    )
    return (
        completed.returncode,
        (completed.stdout or b"").decode("utf-8", "replace"),
        (completed.stderr or b"").decode("utf-8", "replace"),
    )


def bounded(detail, lines=5):
    detail = (detail or "").strip()
    if not detail:
        return ""
    return "\n".join(detail.splitlines()[-lines:])


def libpq_env(config, database=None):
    """The libpq connection environment for a ``DATABASES`` entry.

    Mirrors ``backup_db``: the connection travels in ``PG*`` variables so it
    never reaches a process table or a log line. ``database`` overrides the
    name, which is how the drill reaches the maintenance database before its
    own target exists.
    """
    config = config or {}
    options = config.get("OPTIONS") or {}
    env = dict(os.environ)
    for variable, value in (
        ("PGHOST", config.get("HOST")),
        ("PGPORT", config.get("PORT")),
        ("PGUSER", config.get("USER")),
        ("PGPASSWORD", config.get("PASSWORD")),
        ("PGDATABASE", database or config.get("NAME")),
        ("PGSSLMODE", options.get("sslmode")),
    ):
        if value:
            env[variable] = str(value)
    return env


def redact(text, config):
    """Remove every part of the connection identity from third-party output."""
    text = text or ""
    for key in ("PASSWORD", "USER", "HOST", "PORT", "NAME"):
        value = str((config or {}).get(key) or "")
        if value:
            text = text.replace(value, "***redacted***")
    return text


def _literal(text):
    return "'" + str(text).replace("'", "''") + "'"


def table_counts_sql(tables):
    """One statement returning ``label|count`` rows for the given tables."""
    parts = [
        f"SELECT {_literal(t)} || '|' || count(*) FROM {quote_ident(t)}" for t in tables
    ]
    return " UNION ALL ".join(parts)


def parse_counts(stdout):
    """Parse the ``label|count`` rows emitted by :func:`table_counts_sql`."""
    counts = {}
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        label, _, value = line.partition("|")
        try:
            counts[label] = int(value.strip())
        except ValueError:
            continue
    return counts


FK_SQL = _FK_SQL


def fk_rows(alias_config, database):
    """Every foreign key in the public schema, as manifest rows."""
    raw = psql_scalar(alias_config, database, FK_SQL)
    rows = []
    for line in raw.splitlines():
        parts = line.strip().split("|")
        if len(parts) >= 4:
            rows.append(
                {
                    "name": parts[0],
                    "child": parts[1],
                    "parent": parts[2],
                    "definition": "|".join(parts[3:]),
                }
            )
    return rows


def fk_rows_from_cursor(cursor):
    """Every foreign key in the public schema, read on the snapshot's cursor."""
    cursor.execute(FK_SQL)
    rows = []
    for row in cursor.fetchall():
        if len(row) >= 4:
            rows.append(
                {
                    "name": str(row[0]),
                    "child": str(row[1]),
                    "parent": str(row[2]),
                    "definition": str(row[3]),
                }
            )
    return rows


@dataclass
class RestoreResult:
    target: str
    dropped: bool
    tables: dict
    fk_checked: int
    fk_violations: dict
    problems: list


def restorable_target(alias_config, stamp):
    """Create the ephemeral database the restore lands in.

    Returns ``(name, True)`` on success. A name that already exists is refused,
    not reused: ``createdb`` fails and the error is raised as ``ArtifactError``,
    because a drill that silently restores over an earlier run's leftovers can
    verify the wrong data.
    """
    createdb = binary("createdb", PG_CREATEDB_HINT)
    name = target_name(stamp)
    env = libpq_env(alias_config, database="postgres")
    code, _, err = run_pg([createdb, name], env=env)
    if code != 0:
        raise ArtifactError(
            f"cannot create the drill's target database '{name}': "
            f"{redact(bounded(err), alias_config)}"
        )
    return name, True


def drop_target(alias_config, name):
    """Drop the drill's own database; raise ``ArtifactError`` if it survives."""
    check_target_name(name)
    dropdb = binary("dropdb", PG_CREATEDB_HINT)
    env = libpq_env(alias_config, database="postgres")
    code, _, err = run_pg([dropdb, "--if-exists", name], env=env)
    if code != 0:
        raise ArtifactError(
            f"could not drop the drill's target database '{name}': "
            f"{redact(bounded(err), alias_config)}"
        )
    return True


def pg_restore_into(alias_config, target, dump_path):
    """Restore ``dump_path`` into ``target``; raises with a bounded, redacted error."""
    restore = binary("pg_restore", PG_RESTORE_HINT)
    sniff(dump_path)
    env = libpq_env(alias_config, database=target)
    argv = [
        restore,
        "--no-owner",
        "--no-privileges",
        "--no-password",
        "--exit-on-error",
        "-d",
        target,
        str(dump_path),
    ]
    code, _, err = run_pg(argv, env=env)
    if code != 0:
        raise ArtifactError(
            f"pg_restore failed for '{Path(dump_path).name}' (exit {code}): "
            f"{redact(bounded(err), alias_config)}"
        )


def psql_scalar(alias_config, database, sql):
    """Run one statement and return its single value, or raise ArtifactError."""
    psql = binary("psql", PG_CREATEDB_HINT)
    env = libpq_env(alias_config, database=database)
    code, out, err = run_pg(
        [psql, "--no-psqlrc", "--quiet", "--no-align", "--tuples-only", "-c", sql],
        env=env,
    )
    if code != 0:
        raise ArtifactError(
            f"psql failed against '{database}': {redact(bounded(err), alias_config)}"
        )
    return out.strip()


def cursor_scalar(cursor, sql):
    """Run one statement on an open DB-API cursor and return its first column.

    The caller owns the transaction, which is how the manifest reads the same
    snapshot ``pg_dump --snapshot`` exports instead of a later one.
    """
    cursor.execute(sql)
    return "\n".join(
        "" if row[0] is None else str(row[0]) for row in cursor.fetchall()
    ).strip()


@contextmanager
def pg_snapshot(alias):
    """Hold a repeatable-read transaction open and export its snapshot.

    Yields ``(snapshot_id, cursor)``. ``pg_dump --snapshot=<snapshot_id>``
    exports exactly this snapshot, and every read on ``cursor`` sees the same
    one, so the dump and the manifest describe a single instant even while
    the live database keeps taking writes.
    """
    connection = db.connections[alias]
    with db.transaction.atomic(using=alias):
        cursor = connection.cursor()
        try:
            # SET TRANSACTION must be the transaction's first statement;
            # atomic() has only issued BEGIN at this point.
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            # pg_dump can run for minutes with no SQL on this transaction; the
            # idle-in-transaction leak catcher must not kill the backup.
            cursor.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
            # task: PR356-r4 -- the manifest count reads on this same
            # transaction, and a big database can take longer than the request
            # statement cap: a backup read must not be cancelled by a web
            # timeout.
            cursor.execute("SET LOCAL statement_timeout = 0")
            cursor.execute("SELECT pg_export_snapshot()")
            row = cursor.fetchone()
            if not row or not row[0]:
                raise ArtifactError(
                    f"connection '{alias}' exported no snapshot, so the dump "
                    f"and its manifest cannot be taken at one instant."
                )
            yield str(row[0]), cursor
        finally:
            cursor.close()


def verify(alias_config, target, manifest):
    """Compare the restored copy against the manifest and check every FK.

    Returns ``(problems, counts, fk_checked, violations)``. A table the
    manifest names but the restore lacks is a problem, and so is an FK the
    restore did not recreate or left dangling: all are what a truncated or
    partially applied archive produces. A check that cannot be computed raises
    rather than being skipped, because a skipped check reads exactly like a
    pass.
    """
    labels = sorted(manifest.tables)
    counts = {}
    absent = set()
    try:
        raw = psql_scalar(alias_config, target, table_counts_sql(labels))
        counts = parse_counts(raw)
    except ArtifactError:
        # A single missing table aborts the UNION. Ask the catalog which tables
        # actually exist instead of treating every failed count as an absence:
        # a connection or permission error must not be reported as "tables
        # missing from the restore".
        existing = {
            line.strip()
            for line in psql_scalar(
                alias_config,
                target,
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
            ).splitlines()
            if line.strip()
        }
        absent = set(labels) - existing
        counts = {}
        for label in labels:
            if label in absent:
                continue
            counts[label] = int(
                psql_scalar(
                    alias_config,
                    target,
                    "SELECT count(*) FROM " + quote_ident(label),
                )
            )

    # The constraint list comes from the manifest, not from the restored
    # database: an archive that lost a constraint (a partial restore, or a
    # dump taken from a schema that never had it) would otherwise have that
    # check skipped, and a skipped check reads exactly like a pass.
    checked = 0
    violations = {}
    for check in manifest.fks:
        sql = check.violation_sql()
        if not sql:
            continue
        if check.child_table in absent or check.parent_table in absent:
            # compare() already reports the missing table; a second complaint
            # about the same absence adds nothing, and the check did not run.
            continue
        # Any other failure (connection, permission, bad SQL) means the check
        # could not be computed, which is a failure, not a pass.
        bad = int(psql_scalar(alias_config, target, sql) or 0)
        checked += 1
        if bad:
            violations[check.name] = bad

    problems = compare(manifest, counts, absent)
    # Row data can satisfy a constraint the restore never recreated (a partial
    # restore, or a dump from a schema that lacked it). Compare the constraints
    # themselves against the manifest, not just their effect on the rows.
    if manifest.fks:
        restored_fks = {
            (row["name"], row["child"], row["parent"]): row["definition"]
            for row in fk_rows(alias_config, target)
        }
        for check in manifest.fks:
            key = (check.name, check.child_table, check.parent_table)
            if key not in restored_fks:
                problems.append(
                    f"foreign key {check.name} on {check.child_table} is missing "
                    f"from the restore"
                )
            elif restored_fks[key] != check.definition:
                problems.append(
                    f"foreign key {check.name} on {check.child_table} has a "
                    f"different definition in the restore"
                )
    for name, bad in sorted(violations.items()):
        problems.append(f"foreign key {name}: {bad} row(s) point at no parent row")
    return problems, counts, checked, violations
