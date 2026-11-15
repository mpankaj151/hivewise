"""Postgres test helpers: the DSN gate every Postgres test passes, a schema per test, and
a non-superuser owner login with a schema of its own.

Other packages' conftests import the first two, so every Postgres test in the workspace skips
with one reason when no server is configured and runs in a schema of its own when one is.
"""

from __future__ import annotations

import os
import secrets
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

SKIP_REASON = "HIVEWISE_PG_DSN is not set; see CONTRIBUTING.md"


def require_dsn() -> str:
    """The test server's DSN; skips the calling test when HIVEWISE_PG_DSN is unset or empty."""
    dsn = os.environ.get("HIVEWISE_PG_DSN")
    if not dsn:
        pytest.skip(SKIP_REASON)
    return dsn


@contextmanager
def fresh_schema(dsn: str) -> Iterator[str]:
    """A new empty schema, as a DSN whose search_path selects it, dropped afterwards.

    The DSN is the given one with `options=-c search_path=<schema>,public` appended: the
    store's tables land in the schema, and public stays on the path so the vector type
    resolves. The extension itself lives in public, never in the schema, whose DROP ...
    CASCADE would otherwise take it from every other schema.
    """
    schema = f"hw_{uuid.uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    options = quote(f"-c search_path={schema},public", safe="")
    separator = "&" if "?" in dsn else "?"
    try:
        yield f"{dsn}{separator}options={options}"
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            # A test that left a transaction open fails here instead of hanging the run.
            conn.execute("SET lock_timeout = '10s'")
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


_CREATE_APP_ROLE = (
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hivewise_app') "
    "THEN CREATE ROLE hivewise_app NOLOGIN; END IF; END $$;"
)


def plain_connection(dsn: str) -> psycopg.Connection[dict[str, Any]]:
    """An autocommit connection with dict rows as the DSN's user, with no role switch, for
    looking at what a store built or for administering the test cluster."""
    return psycopg.connect(dsn, autocommit=True, row_factory=dict_row)


def may_create_roles(conn: psycopg.Connection[dict[str, Any]]) -> bool:
    """Whether the connection's user is a superuser or CREATEROLE."""
    row = conn.execute(
        "SELECT rolsuper OR rolcreaterole AS creates FROM pg_roles WHERE rolname = current_user"
    ).fetchone()
    return row is not None and bool(row["creates"])


def drop_role(conn: psycopg.Connection[dict[str, Any]], role: str) -> None:
    """Drop the role, when it exists, with whatever it owns or was granted in this database:
    roles are cluster-wide, and the test cluster is shared by every run."""
    if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
        conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@contextmanager
def owner_with_schema(
    pg_dsn: str,
    *,
    name: str | None = None,
    app_role: str | None = None,
    schema_named_after_it: bool = False,
) -> Iterator[tuple[str, str]]:
    """A LOGIN role that is neither a superuser nor CREATEROLE, and a schema it owns: yields
    the schema and a DSN that signs in as the role, with a synthetic password minted here.

    The role is `name`, or `hw_owner_<hex>`. It is a member of hivewise_app, which the
    migration grants to every migrating owner, so a member owner must already hold it, and of
    `app_role` when one is given (the operator's grant of a per-deployment role it created).
    With `schema_named_after_it` the schema bears the role's name and the DSN carries no
    options, so the role's default search_path finds it; otherwise the DSN selects the schema.
    Skips the calling test unless the DSN user may create roles. The schema and the login are
    dropped afterwards, whether or not the test passed.
    """
    admin = plain_connection(pg_dsn)
    owner = name or f"hw_owner_{uuid.uuid4().hex}"
    schema = owner if schema_named_after_it else f"hw_{uuid.uuid4().hex}"
    try:
        if not may_create_roles(admin):
            pytest.skip("the DSN user may not create roles")
        # The operator's once-per-database step, first: the owner may not create the
        # extension, so no test leans on an earlier test having done it.
        admin.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        admin.execute(_CREATE_APP_ROLE)
        password = secrets.token_hex(16)  # synthetic, minted for this test
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(owner), sql.Literal(password)
            )
        )
        admin.execute(sql.SQL("GRANT hivewise_app TO {}").format(sql.Identifier(owner)))
        if app_role is not None:
            admin.execute(
                sql.SQL("GRANT {} TO {}").format(sql.Identifier(app_role), sql.Identifier(owner))
            )
        admin.execute(
            sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(
                sql.Identifier(schema), sql.Identifier(owner)
            )
        )
        params = {**conninfo_to_dict(pg_dsn), "user": owner, "password": password}
        params.pop("options", None)
        if not schema_named_after_it:
            params["options"] = f"-c search_path={schema},public"
        yield schema, make_conninfo("", **params)
    finally:
        try:
            admin.execute("SET lock_timeout = '10s'")
            admin.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
            )
            drop_role(admin, owner)
        finally:
            admin.close()
