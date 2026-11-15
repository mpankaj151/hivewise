"""The per-deployment app role: `[store] app_role` names the role a store runs as, granted on
its own schema on every open, with the cluster-wide hivewise_app's privileges there revoked.

Every test creates its roles under one fresh `hw_app_<hex>` name and drops them afterwards,
after the schemas, whether or not the test passed: roles are cluster-wide, and the container
is shared by every run.
"""

import re
import secrets
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.errors import InsufficientPrivilege
from psycopg.rows import dict_row

from hivewise_core.errors import StoreError
from hivewise_core.models import FakeEmbedder
from hivewise_core.testing.factories import SOLO, make_item
from hivewise_postgres.store import PgStore
from hivewise_postgres.testing import fresh_schema

Conn = psycopg.Connection[dict[str, Any]]

_CREATE_APP_ROLE = (
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hivewise_app') "
    "THEN CREATE ROLE hivewise_app NOLOGIN; END IF; END $$;"
)


def _plain(dsn: str) -> Conn:
    """A connection as the DSN's user, with no role switch."""
    return psycopg.connect(dsn, autocommit=True, row_factory=dict_row)


def _is_superuser(conn: Conn) -> bool:
    row = conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()
    return row is not None and bool(row["rolsuper"])


def _drop_role(admin: Conn, role: str) -> None:
    if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
        admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.fixture
def app_role(pg_dsn: str) -> Iterator[str]:
    """A fresh role name, `hw_app_<hex>`. Every role whose name starts with it is dropped
    afterwards. Request it before any schema fixture, so its teardown runs after theirs.
    Skips unless the DSN user may create roles."""
    admin = _plain(pg_dsn)
    try:
        row = admin.execute(
            "SELECT rolsuper OR rolcreaterole AS creates FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
        if row is None or not row["creates"]:
            pytest.skip("the DSN user may not create roles")
    except BaseException:
        admin.close()
        raise
    name = f"hw_app_{uuid.uuid4().hex}"
    try:
        yield name
    finally:
        try:
            admin.execute("SET lock_timeout = '10s'")
            rows = admin.execute(
                "SELECT rolname FROM pg_roles WHERE starts_with(rolname, %s)", (name,)
            ).fetchall()
            for r in rows:
                _drop_role(admin, str(r["rolname"]))
        finally:
            admin.close()


@contextmanager
def _owner(pg_dsn: str, owner: str, *, app_role: str | None) -> Iterator[tuple[str, str]]:
    """A LOGIN role named `owner`, neither a superuser nor CREATEROLE, a member of
    hivewise_app (the migration grants it to every migrating owner, so a member owner must
    already hold it) and of `app_role` when one is given, owning a schema of its own: yields
    the schema and a DSN that signs in as it with that schema on its search path. The schema
    and the login are dropped afterwards."""
    admin = _plain(pg_dsn)
    schema = f"hw_{uuid.uuid4().hex}"
    try:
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
        params["options"] = f"-c search_path={schema},public"
        yield schema, make_conninfo("", **params)
    finally:
        admin.execute("SET lock_timeout = '10s'")
        admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        _drop_role(admin, owner)
        admin.close()


def _who(conn: Conn) -> str:
    row = conn.execute("SELECT current_user AS who").fetchone()
    assert row is not None
    return str(row["who"])


def _items_in(conn: Conn, schema: str) -> int:
    row = conn.execute(
        sql.SQL("SELECT count(*) AS n FROM {}.items").format(sql.Identifier(schema))
    ).fetchone()
    assert row is not None
    return int(row["n"])


def _refused(conn: Conn, statement: sql.Composable) -> None:
    """The statement fails with InsufficientPrivilege, inside a savepoint of its own so the
    enclosing transaction stays usable."""
    with pytest.raises(InsufficientPrivilege), conn.transaction():
        conn.execute(statement)


def _walled_off(store: PgStore, *, own: tuple[str, str, str], other: tuple[str, str]) -> None:
    """Through the store's own connection: it reads its own schema, and neither its app role,
    nor a SET ROLE to the other deployment's, nor its owner login after RESET ROLE reaches the
    other deployment's rows. `own` is (schema, app role, owner), `other` (schema, app role)."""
    own_schema, own_role, owner = own
    other_schema, other_role = other
    conn = store._conn
    assert _who(conn) == own_role
    other_items = sql.SQL("SELECT count(*) FROM {}.items").format(sql.Identifier(other_schema))
    with conn.transaction(force_rollback=True):
        conn.execute("SELECT set_config('hivewise.scopes', '*', true)")
        assert _items_in(conn, own_schema) == 1  # the positive control
        _refused(conn, other_items)
        _refused(conn, sql.SQL("SET ROLE {}").format(sql.Identifier(other_role)))
        conn.execute("RESET ROLE")
        assert _who(conn) == owner
        _refused(conn, other_items)
    assert _who(conn) == own_role  # the forced rollback undid the RESET ROLE


def test_two_deployments_with_their_own_roles_cannot_read_each_other(
    app_role: str, pg_dsn: str
) -> None:
    # Two distinct non-superuser logins, one per deployment: a superuser DSN user may SET ROLE
    # to any role, and one login shared by two deployments would hold both app roles.
    hexid = app_role.removeprefix("hw_app_")
    role_a, role_b = f"{app_role}a", f"{app_role}b"
    owner_a, owner_b = f"hw_owner_{hexid}a", f"hw_owner_{hexid}b"
    admin = _plain(pg_dsn)
    try:
        # A non-CREATEROLE owner may not create its role: the operator does, once.
        for role in (role_a, role_b):
            admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        with (
            _owner(pg_dsn, owner_a, app_role=role_a) as (schema_a, dsn_a),
            _owner(pg_dsn, owner_b, app_role=role_b) as (schema_b, dsn_b),
        ):
            store_a = PgStore(dsn_a, FakeEmbedder(16), app_role=role_a)
            try:
                store_b = PgStore(dsn_b, FakeEmbedder(16), app_role=role_b)
                try:
                    store_a.insert([make_item()], actor="ingest")
                    store_b.insert([make_item()], actor="ingest")
                    _walled_off(store_a, own=(schema_a, role_a, owner_a), other=(schema_b, role_b))
                    _walled_off(store_b, own=(schema_b, role_b, owner_b), other=(schema_a, role_a))
                    # The cluster-wide role, which every migrating owner holds, has lost both.
                    for schema in (schema_a, schema_b):
                        row = admin.execute(
                            "SELECT has_table_privilege('hivewise_app', %s, 'SELECT') AS items, "
                            "has_table_privilege('hivewise_app', %s, 'SELECT') AS meta, "
                            "has_schema_privilege('hivewise_app', %s, 'USAGE') AS usage",
                            (f"{schema}.items", f"{schema}.meta", schema),
                        ).fetchone()
                        assert row == {"items": False, "meta": False, "usage": False}, schema
                finally:
                    store_b.close()
            finally:
                store_a.close()
    finally:
        admin.close()


def test_the_default_role_is_unchanged_and_a_reopen_keeps_the_configured_role(
    app_role: str, pg_dsn: str, pg_schema_dsn: str
) -> None:
    default = PgStore(pg_schema_dsn, FakeEmbedder(16))
    try:
        assert _who(default._conn) == "hivewise_app"
    finally:
        default.close()
    admin = _plain(pg_dsn)
    try:
        with fresh_schema(pg_dsn) as dsn2:
            # Not created beforehand: a DSN user that may create roles creates it on open.
            store = PgStore(dsn2, FakeEmbedder(16), app_role=app_role)
            try:
                item = make_item()
                store.insert([item], actor="ingest")
                assert _who(store._conn) == app_role
                pid = store._conn.info.backend_pid
                admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
                with pytest.raises(StoreError, match=r"^postgres: \w+$"):
                    store.get(item.core.id, SOLO)
                assert store.get(item.core.id, SOLO) is not None
                assert store._conn.info.backend_pid != pid
                assert _who(store._conn) == app_role
            finally:
                store.close()
    finally:
        admin.close()


def test_a_failed_role_grant_writes_no_secret(app_role: str, pg_dsn: str) -> None:
    owner = f"hw_owner_{app_role.removeprefix('hw_app_')}"
    with _owner(pg_dsn, owner, app_role=None) as (schema, dsn):
        # The owner may not create roles, and nobody created this one.
        with pytest.raises(StoreError, match=r"^postgres: \w+$"):
            PgStore(dsn, FakeEmbedder(16), app_role=app_role)
        admin = _plain(pg_dsn)
        try:
            # As hivewise_app, which kept 0001's grants (the role grant failed at its first
            # step), under the store's own authority: it would read a secret had one been
            # written.
            meta = sql.Identifier(schema, "meta")
            with admin.transaction():
                admin.execute("SET LOCAL ROLE hivewise_app")
                admin.execute("SELECT set_config('hivewise.scopes', '*', true)")
                version = admin.execute(
                    sql.SQL("SELECT count(*) AS n FROM {} WHERE key = 'db_version'").format(meta)
                ).fetchone()
                assert version == {"n": 1}  # the positive control: the migration wrote it
                secret = admin.execute(
                    sql.SQL("SELECT count(*) AS n FROM {} WHERE key = 'secret'").format(meta)
                ).fetchone()
                assert secret == {"n": 0}
        finally:
            admin.close()


def test_a_role_that_bypasses_row_security_is_refused(
    app_role: str, pg_dsn: str, pg_schema_dsn: str
) -> None:
    admin = _plain(pg_dsn)
    try:
        if not _is_superuser(admin):
            pytest.skip("creating a BYPASSRLS role needs a superuser DSN")
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN BYPASSRLS").format(sql.Identifier(app_role)))
    finally:
        admin.close()
    with pytest.raises(
        StoreError, match=rf"^postgres: {re.escape(app_role)} bypasses row security$"
    ):
        PgStore(pg_schema_dsn, FakeEmbedder(16), app_role=app_role)
