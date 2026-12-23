# luxarch:schema-drift asserter v11 — DO NOT edit the marker line above.
#
# WHY THIS FILE EXISTS
# The guards are STATIC — luxarch/luxlint/luxaudit read files; none of them ever opens your database.
# So the one thing they structurally cannot see is whether your ORM models still match the schema that
# is actually in the DB. A repo can be fully onboarded, every guard green, every scan honest — and be
# one `alembic revision --autogenerate` away from a migration that DROPS tables, columns and indexes,
# because that drift lives in the database, not the AST. Nothing lied; the boundary was never the
# guards' to check. (one repo hit exactly this: 113 pending autogenerate ops, 42 destructive — 35
# index drops, 2 tables, a column, an FK, 3 constraints — accumulated under a green onboard-check.)
#
# WHAT THIS DOES
# Diffs your `Base.metadata` against the LIVE schema (alembic's `compare_metadata`) and FAILS ONLY on
# DESTRUCTIVE operations — a drop of a table / column / index / constraint / foreign key. Additive
# (`add_*`) and in-place modifications (`modify_type`/`modify_nullable`/`modify_default`) are REPORTED,
# not failed. Cosmetic `modify_comment` diffs are ignored entirely — a check that fails on cosmetics is
# one people learn to ignore, and in a generated migration those cosmetic lines pad the file so the
# real drops don't stand out on review. Binary and un-gameable: the FACT that the DB and the models
# disagree DESTRUCTIVELY, not a static guess. A drop the next release's migration makes on purpose is
# named in .luxarch.toml, one `[[migrations.contract]]` row each, and skipped (the contract rows, below).
#
# WHY IT OWNS ITS OWN ENGINE (do not "reuse the app engine")
# It builds a short-lived engine from a URL and disposes it INSIDE its own event loop. That is
# deliberate: reusing the app's pooled AsyncEngine here leaks a connection onto the loop this test
# opens and closes (`Event loop is closed` / `Future attached to a different loop`), and the usual
# workaround — a dedicated NullPool engine — then trips `fw.dev_prod_pool_parity`. Owning
# the lifecycle end-to-end needs no NullPool and touches no shared pool, so no adopting repo hits that.
#
# WHAT THIS DOES *NOT* DO (use `--emit migration-chain` for that)
# This validates a LIVE schema against the models; it does NOT prove the migration CHAIN builds that
# schema from empty. A baseline that omits three tables reports `add_table` — ADDITIVE — which this waves
# through, so a chain broken on its first revision passes here. And it does NOT run against the
# create_all-built test DB the suite uses: both sides then derive from the same metadata, so it could
# only agree with itself. v7 checks that premise: when its database is the one TEST_DATABASE_URL names,
# it SKIPS with the reason (pytest prints it under -ra). v6 ran inside the emitted test block's gate,
# whose suite collects all of tests/ with the app's database set to the suite's own, and PASSed there.
# "Does the chain BUILD the models, from empty?" is a different question with a different
# failure policy (fail on ANY structural diff) — that is `luxarch --emit migration-chain`, gated by
# repo.migrations_build_schema.
#
# HOW TO WIRE IT (see: FLEET-ONBOARDING-STANDARD "the static/runtime boundary")
#   1) Save as tests/test_schema_drift.py (or paste into an existing DB-backed test module).
#   2) Point DB_URL_IMPORT at the app's database URL (the one the deployed app uses, not TEST_DATABASE_URL),
#      and METADATA_IMPORT at the package that imports EVERY model (so Base.metadata is complete — see
#      the note on each below).
#   3) Run it against a DB migrated to HEAD — a REAL migrated DB, not the create_all test DB (see above):
#      `make schema-drift` (the db-verify block, `luxarch --emit db-verify`) pipes this file into the dev
#      stack's running app container, `python - < tests/test_schema_drift.py`, the way `make db-drift`
#      runs the migration-chain verifier. It runs as a script there: no pytest, no conftest (the
#      test-db-bound block binds every pytest run to the suite's own database), the database that
#      container's settings name, inside a READ ONLY transaction (PostgreSQL; `PRAGMA query_only` on a
#      SQLite file that must already exist; any other dialect is refused). Exit 0: no destructive drift;
#      1: destructive drift; 2: a refusal (the suite's database, an unreachable database, a database
#      holding none of the models' tables, models that cannot load), never a pass. Against a DB that is behind, it reports the un-applied migrations
#      themselves as drift (a real fact, but a different one).
#   4) Under `make test` it SKIPS, saying so: the suite's database cannot answer its question, and the
#      test block's stack cannot reach the dev database by design. luxarch can EMIT this file; it can
#      never RUN it (it has no DB). Two spellings of one host (`localhost`, `127.0.0.1`)
#      are two databases to the premise check.
from __future__ import annotations

import importlib
import os
import sys
import tomllib
from datetime import date
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy import Connection, MetaData

# --- EDIT THIS ---------------------------------------------------------------------------------------
# The DB URL (a string, or a `module:attr` that resolves to one — dotted attrs work, e.g. a settings
# object). Sync (`postgresql://…`) and async (`postgresql+asyncpg://…`) drivers are both handled.
DB_URL_IMPORT = "app.core.config:settings.DATABASE_URL"
# The declarative Base — imported from the PACKAGE that registers every model (its `__init__` imports
# all model modules and re-exports Base). Do NOT point at a bare `base_model`: that Base's metadata
# reflects only whatever models happened to be imported by this test's import chain, so every
# unimported table reads as a false "remove_table". Point at the thing that pulls the whole model set.
METADATA_IMPORT = "app.models:Base"
# -----------------------------------------------------------------------------------------------------

# Operation names alembic emits for a DROP — the only ones that fail this test.
_DESTRUCTIVE_PREFIX = "remove_"  # remove_table / remove_column / remove_index / remove_constraint / remove_fk


def _load(path: str) -> object:
    mod, _, attr = path.partition(":")
    if not attr:
        raise ValueError(f"expected 'module:attribute', got {path!r}")
    obj: object = importlib.import_module(mod)
    for each_part in attr.split(
        "."
    ):  # dotted attrs (settings.database_url) resolve step by step
        obj = getattr(obj, each_part)
    return obj


def _metadata(obj: object) -> MetaData:
    from sqlalchemy import MetaData

    # A declarative Base carries its MetaData as `.metadata`; a MetaData stands for itself.
    found = getattr(obj, "metadata", obj)
    if isinstance(found, MetaData):
        return found
    raise TypeError(
        f"{METADATA_IMPORT!r} resolves to a {type(found).__name__}: point METADATA_IMPORT at the "
        "declarative Base, or at its MetaData"
    )


def _url(obj: object) -> str:
    return (
        obj if isinstance(obj, str) else str(obj)
    )  # accept a URL string or a URL object


def _same_database(a: str, b: str) -> bool:
    # One database whatever the driver or the password: `postgresql+asyncpg://u:p@db:5432/x` and
    # `postgresql://u@db/x` are the same one.
    from sqlalchemy import make_url

    default_port = {"postgresql": 5432, "mysql": 3306}

    def key(url: str) -> tuple[str, str | None, int | None, str | None]:
        u = make_url(url)
        backend = u.get_backend_name()
        return backend, u.host, u.port or default_port.get(backend), u.database

    return key(a) == key(b)


def _flatten(diffs: list[object]) -> list[tuple[object, ...]]:
    # compare_metadata returns a list whose entries are either an op-tuple or a LIST of op-tuples. An
    # entry of any other shape is kept, as a one-item op, so it is still judged by its name.
    out: list[tuple[object, ...]] = []
    for each_d in diffs:
        for each_op in each_d if isinstance(each_d, list) else [each_d]:
            out.append(each_op if isinstance(each_op, tuple) else (each_op,))
    return out


class Refused(Exception):
    """The comparison cannot be made: a refusal, never a pass."""


# --- contract rows (the same text in the migration-chain verifier and the schema-drift asserter) ------
# An expand release leaves a column, an index or a constraint in the database that no model maps, for the
# build still running, and the next release's migration drops it. `.luxarch.toml` names each one:
#
#   [[migrations.contract]]
#   table = "comments"            # "schema.table" outside the default schema
#   column = "is_deleted"         # or `index = "..."`, or `constraint = "..."` (a foreign key too)
#   evidence = "the running build reads it until the next release"
#   added = "2026-12-18"
#
# The make target hands the file over as LUXARCH_KEY, and the day it is judged on as LUXARCH_KEY_DAY
# (HEAD's commit day, or today for a file not committed as it is). A row takes exactly the drop it names
# out of the comparison. A malformed row, one past its window, one the database does not hold or a model
# still maps, and a column no insert can leave out are refusals.
_CONTRACT_WINDOW = 30
_CONTRACT_KINDS = ("column", "index", "constraint")


def _contract_day(row: dict[str, object], name: str, shown: str) -> date | None:
    value = row.get(name)
    if value is None and name == "reviewed":
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise Refused(f"{shown}: `{name}` is not a YYYY-MM-DD date") from None


def _contract_rows() -> dict[tuple[str, str, str], str]:
    """(kind, table, name) of each row, with the day it was added."""
    try:
        key = tomllib.loads(os.environ.get("LUXARCH_KEY", ""))
    except tomllib.TOMLDecodeError as exc:
        raise Refused(f".luxarch.toml does not parse: {exc}") from None
    found: list[object] = []
    targets = key.get("target", [])
    for each_scope in [key, *(targets if isinstance(targets, list) else [])]:
        section = each_scope.get("migrations") if isinstance(each_scope, dict) else None
        rows = section.get("contract", []) if isinstance(section, dict) else []
        if not isinstance(rows, list):
            raise Refused("[migrations].contract is not an array of [[...]] rows")
        found += rows
    out: dict[tuple[str, str, str], str] = {}
    for each_row in found:
        if not isinstance(each_row, dict):
            raise Refused("a [migrations].contract entry is not a table")
        kinds = [k for k in _CONTRACT_KINDS if k in each_row]
        texts = [each_row.get(k) for k in ("table", "evidence", *kinds)]
        extra = set(each_row) - {"table", "evidence", "added", "reviewed", *kinds}
        if len(kinds) != 1 or extra or not all(isinstance(t, str) and t for t in texts):
            raise Refused(
                f"the [migrations].contract row {each_row} needs `table`, `evidence`, `added` and exactly "
                "one of `column`, `index`, `constraint`, and takes nothing else but `reviewed`"
            )
        spot = (kinds[0], str(each_row["table"]), str(each_row[kinds[0]]))
        shown = f"the contract row for {spot[0]} {spot[1]}.{spot[2]}"
        if spot in out:
            raise Refused(f"{shown} is written twice")
        today = _contract_day(
            {"LUXARCH_KEY_DAY": os.environ.get("LUXARCH_KEY_DAY", "")},
            "LUXARCH_KEY_DAY",
            shown,
        )
        stamps = [_contract_day(each_row, n, shown) for n in ("added", "reviewed")]
        ages = [(today - d).days for d in stamps if d is not None and today is not None]
        if min(ages) < 0:
            raise Refused(f"{shown} is dated after {today}")
        if min(ages) > _CONTRACT_WINDOW:
            raise Refused(
                f"{shown} is past its {_CONTRACT_WINDOW}-day window: ship the migration that drops "
                "it and delete the row"
            )
        out[spot] = str(each_row["added"])
    return out


def _contract_spot(op: tuple[object, ...]) -> tuple[str, str, str] | None:
    """What a drop takes out of the database, as a row names it."""
    kind = str(op[0]).removeprefix("remove_")
    if kind == "fk":
        kind = "constraint"
    if kind == str(op[0]) or kind not in _CONTRACT_KINDS:
        return None
    if kind == "column":
        schema, table, obj = op[1], op[2], op[3]
    else:
        obj = op[1]
        parent = getattr(obj, "table", None)
        schema, table = getattr(parent, "schema", None), getattr(parent, "name", None)
    return (
        kind,
        f"{schema}.{table}" if schema else str(table),
        str(getattr(obj, "name", "")),
    )


def _without_contracted(
    ops: list[tuple[object, ...]], metadata: MetaData
) -> list[tuple[object, ...]]:
    """`ops` less each drop a contract row names; every row must name one."""
    rows = _contract_rows()
    drops = {spot: op for op in ops if (spot := _contract_spot(op)) in rows}
    for each_kind, each_table, each_name in rows:
        shown = f"the contract row for {each_kind} {each_table}.{each_name}"
        op = drops.get((each_kind, each_table, each_name))
        model = metadata.tables.get(each_table)
        mapped: dict[str, list[object]] = {}
        if model is not None:
            mapped = {
                "column": [c.name for c in model.columns],
                "index": [i.name for i in model.indexes],
                "constraint": [c.name for c in model.constraints],
            }
        if each_name in mapped.get(each_kind, []):
            raise Refused(f"{shown}: a model still maps it, so nothing awaits a drop")
        if op is None:
            raise Refused(
                f"{shown}: the comparison finds no such {each_kind} left over in the database, so "
                "delete the row"
            )
        col = op[3] if each_kind == "column" else None
        if getattr(col, "nullable", True) is False and not any(
            getattr(col, a, None) is not None
            for a in ("server_default", "identity", "computed")
        ):
            raise Refused(
                f"{shown}: it is NOT NULL with no default, so no insert of the build that does not "
                "map it can succeed: give it a server default in the expand migration"
            )
    if rows:
        print(f"awaiting their contract migration: {len(rows)}")
        for (each_kind, each_table, each_name), each_added in rows.items():
            print(f"  {each_kind} {each_table}.{each_name} (row added {each_added})")
    return [op for op in ops if _contract_spot(op) not in rows]


# --- end contract rows -------------------------------------------------------------------------------


def _read_only(conn: Connection) -> None:
    """Open the connection's transaction READ ONLY, so the server refuses any write it is sent."""
    name = conn.dialect.name
    if name == "postgresql":
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        # A driver in autocommit ends that transaction at once, so the setting has to be read back.
        if conn.exec_driver_sql("SHOW transaction_read_only").scalar() != "on":
            raise Refused(
                "the connection is not read-only (is autocommit set on the URL?)"
            )
    elif name == "sqlite":
        conn.exec_driver_sql("PRAGMA query_only = ON")
    else:
        raise Refused(
            f"cannot open a read-only connection on {name!r}: only PostgreSQL and SQLite"
        )


def _compare_sync(sync_conn: Connection, metadata: MetaData) -> list[object]:
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from sqlalchemy import inspect

    _read_only(sync_conn)
    insp = inspect(sync_conn)
    schemas = {t.schema for t in metadata.tables.values()}
    held = {
        (schema, name)
        for schema in schemas
        for name in insp.get_table_names(schema=schema)
    }
    if not any((t.schema, t.name) in held for t in metadata.tables.values()):
        # a database holding none of the models' tables (an empty or in-memory one, one stamped by
        # alembic and nothing else, the app's tables in another schema) has every model as an
        # additive add_table: no destructive op, and no comparison either
        raise Refused(
            "the database holds none of the models' tables, so there is nothing to compare "
            "them with"
        )
    # every schema the models name is compared, and no other: with include_schemas off, alembic
    # reads the default schema only, and a model in another reads as an additive add_table
    ctx = MigrationContext.configure(
        sync_conn,
        opts={
            "include_schemas": True,
            "include_name": lambda name, type_, _parent: (
                type_ != "schema" or name in schemas
            ),
        },
    )
    return list(compare_metadata(ctx, metadata))


def _diff(url: str, metadata: MetaData) -> list[object]:
    """Build a short-lived engine from `url`, diff, dispose — the engine's whole lifecycle stays inside
    this call (and, for async, inside one asyncio.run), so there is no shared pool and no NullPool."""
    from sqlalchemy import make_url

    parsed = make_url(url)
    db = parsed.database or ""
    if (
        parsed.get_backend_name() == "sqlite"
        and db not in ("", ":memory:")
        and not db.startswith("file:")
        and not os.path.exists(db)
    ):
        # connecting would create an empty file and report every table as dropped
        raise Refused("the SQLite database file does not exist")
    if parsed.get_dialect().is_async:
        import asyncio

        from sqlalchemy.ext.asyncio import create_async_engine

        async def _run() -> list[object]:
            engine = create_async_engine(url)
            try:
                async with engine.connect() as conn:
                    diffs = await conn.run_sync(lambda c: _compare_sync(c, metadata))
                    return list(diffs)
            finally:
                await engine.dispose()

        return asyncio.run(_run())

    from sqlalchemy import create_engine

    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return _compare_sync(conn, metadata)
    finally:
        engine.dispose()


_SUITE_DB = (
    "this database is the suite's own (TEST_DATABASE_URL), built from the same metadata, so the "
    "diff could only agree with itself. Run this file against the live, migrated database: "
    "`make schema-drift`, outside `make test`."
)


def _is_suite_db(url: str) -> bool:
    from sqlalchemy import make_url

    suite = os.environ.get("TEST_DATABASE_URL", "")
    if not suite:
        return False
    # under pytest-xdist the suite's database is the worker's own, `<db>_<worker>`
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    own = make_url(suite).set(database=f"{make_url(suite).database}_{worker}")
    return _same_database(url, suite) or (
        bool(worker) and _same_database(url, own.render_as_string(hide_password=False))
    )


def _drift(url: str) -> tuple[list[tuple[object, ...]], int, int]:
    """The destructive ops, and how many additive and in-place ones."""
    metadata = _metadata(_load(METADATA_IMPORT))
    ops = _without_contracted(_flatten(_diff(url, metadata)), metadata)
    destructive = [op for op in ops if str(op[0]).startswith(_DESTRUCTIVE_PREFIX)]
    additive = [op for op in ops if str(op[0]).startswith("add_")]
    modify = [
        op
        for op in ops
        if str(op[0]).startswith("modify_") and op[0] != "modify_comment"
    ]
    if additive or modify:  # informational — never fails the build
        print(
            f"schema drift (non-destructive): {len(additive)} additive, {len(modify)} modify — "
            "review at the next migration, but not a drop."
        )
    return destructive, len(additive), len(modify)


def _destructive_report(destructive: list[tuple[object, ...]]) -> str:
    return (
        f"{len(destructive)} DESTRUCTIVE schema-drift op(s): the models drop what the DB has —\n"
        + "\n".join(f"  {op[0]}: {op[1:]}" for op in destructive)
        + "\nAn `alembic revision --autogenerate` here would generate these DROPs. Reconcile the "
        "models with the DB (or write the intended migration deliberately) before that ships."
    )


def test_no_destructive_schema_drift() -> None:
    import pytest

    url = _url(_load(DB_URL_IMPORT))
    if _is_suite_db(url):
        pytest.skip(f"NOT RUN: {_SUITE_DB}")
    destructive, _, _ = _drift(url)
    assert not destructive, _destructive_report(destructive)


def main() -> int:
    """`make schema-drift`: the same assertion as a script. Exit 0: no destructive drift; 1:
    destructive drift; 2: refused, never a pass. Only an exception's type is printed: a settings
    error's text can hold the URL it refused."""
    try:
        url = _url(_load(DB_URL_IMPORT))
        if _is_suite_db(url):
            raise Refused(_SUITE_DB)
        destructive, additive, modify = _drift(url)
    except Refused as exc:
        print(f"REFUSING: {exc}")
        return 2
    except Exception as exc:
        print(f"REFUSING: the comparison failed: {type(exc).__name__}")
        return 2
    if destructive:
        print(_destructive_report(destructive))
        return 1
    print(
        f"schema drift: 0 destructive ({additive} additive, {modify} modify) between the live "
        "database and the models"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
