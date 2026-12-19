import os
import uuid

import psycopg
import pytest
from psycopg import sql

DSN = os.environ.get("PGRESTACK_TEST_DSN")


@pytest.fixture
def dsn():
    """A fresh database per test. Needs a superuser in PGRESTACK_TEST_DSN."""
    if not DSN:
        pytest.skip("PGRESTACK_TEST_DSN is not set")
    name = f"pgrestack_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        for role in ("pgr_owner", "pgr_reader", "Pgr Writer"):
            if not admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                admin.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        yield psycopg.conninfo.make_conninfo(DSN, dbname=name)
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def db(dsn):
    with psycopg.connect(dsn, autocommit=True) as conn:
        yield conn
