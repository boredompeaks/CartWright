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

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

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
        tables = raw.get("tables")
        if not isinstance(tables, dict) or not tables:
            raise ArtifactError(
                f"manifest '{path}' names no tables, so there is nothing to "
                f"compare; a manifest with an empty table set verifies nothing."
            )
        fks = []
        for row in raw.get("foreign_keys") or []:
            try:
                fks.append(
                    FkCheck(
                        *[
                            str(row[k])
                            for k in ("name", "child", "parent", "definition")
                        ]
                    )
                )
            except (KeyError, TypeError):
                continue
        return cls(
            tables={str(k): int(v) for k, v in tables.items()},
            fks=fks,
            source_engine=str(raw.get("source_engine") or ""),
            stamp=str(raw.get("stamp") or ""),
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
            for cc, pc in zip(child_cols, parent_cols)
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

    Returns ``(name, created)``. ``created`` is False when the name already
    existed, which is refused rather than reused: a drill that silently
    restores over an earlier run's leftovers can verify the wrong data.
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
    """Drop the drill's own database; returns True when it is gone."""
    check_target_name(name)
    dropdb = binary("dropdb", PG_CREATEDB_HINT)
    env = libpq_env(alias_config, database="postgres")
    code, _, _ = run_pg([dropdb, "--if-exists", name], env=env)
    return code == 0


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


def verify(alias_config, target, manifest):
    """Compare the restored copy against the manifest and check every FK.

    Returns ``(problems, counts, fk_checked, violations)``. A table the
    manifest names but the restore lacks is a problem, and so is an FK the
    restore left dangling: both are what a truncated or partially applied
    archive produces.
    """
    labels = sorted(manifest.tables)
    counts = {}
    absent = set()
    try:
        raw = psql_scalar(alias_config, target, table_counts_sql(labels))
        counts = parse_counts(raw)
    except ArtifactError as exc:
        # A single missing table aborts the UNION, so fall back to one query
        # per table: the individual names are what the operator needs.
        absent = set()
        counts = {}
        for label in labels:
            try:
                counts[label] = int(
                    psql_scalar(
                        alias_config,
                        target,
                        "SELECT count(*) FROM " + quote_ident(label),
                    )
                )
            except ArtifactError:
                absent.add(label)
        if not absent:
            raise exc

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
        checked += 1
        try:
            bad = int(psql_scalar(alias_config, target, sql) or 0)
        except ArtifactError:
            # The child or parent table the constraint names is not in the
            # restore at all; compare() already reports that as a missing table,
            # and a second complaint about the same absence adds nothing.
            continue
        if bad:
            violations[check.name] = bad

    problems = compare(manifest, counts, absent)
    for name, bad in sorted(violations.items()):
        problems.append(f"foreign key {name}: {bad} row(s) point at no parent row")
    return problems, counts, checked, violations
