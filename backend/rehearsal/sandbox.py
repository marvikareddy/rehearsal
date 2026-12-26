"""Disposable database clones with a restricted, single-use role."""
import secrets
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from .config import settings

OWNER = "rehearsal_owner"
CLONE_PREFIX = "rh_clone_"


def admin(dbname: str | None = None, **kwargs) -> psycopg.Connection:
    url = settings().sandbox_url
    return psycopg.connect(make_conninfo(url, dbname=dbname) if dbname else url, autocommit=True, **kwargs)


def prepare_cluster() -> None:
    with admin() as conn:
        conn.execute("SELECT pg_advisory_lock(727275)")
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (OWNER,)).fetchone():
            conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(OWNER)))


def adopt(dbname: str) -> None:
    """Hand every user object to the sandbox owner and close the database to everyone else."""
    with admin(dbname) as conn:
        owner = sql.Identifier(OWNER)
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(dbname)))
        schemas = [r[0] for r in conn.execute(
            "SELECT nspname FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'")]
        for schema in schemas:
            conn.execute(sql.SQL("ALTER SCHEMA {} OWNER TO {}").format(sql.Identifier(schema), owner))
        relations = conn.execute("""
            SELECT format('%%I.%%I', n.nspname, c.relname), c.relkind FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = ANY(%s) AND c.relkind IN ('r','p','v','m','S','f')
              AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype IN ('e','a','i')
                              AND d.classid = 'pg_class'::regclass)""", (schemas,)).fetchall()
        kinds = {"v": "VIEW", "m": "MATERIALIZED VIEW", "S": "SEQUENCE", "f": "FOREIGN TABLE"}
        for name, kind in relations:
            conn.execute(sql.SQL(f"ALTER {kinds.get(kind, 'TABLE')} {name} OWNER TO {{}}").format(owner))
        for (statement,) in conn.execute("""
            SELECT format('ALTER ROUTINE %%s OWNER TO %%I', p.oid::regprocedure, %s::text) FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = ANY(%s)
              AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
            UNION ALL
            SELECT format('ALTER TYPE %%I.%%I OWNER TO %%I', n.nspname, t.typname, %s::text) FROM pg_type t
            JOIN pg_namespace n ON n.oid = t.typnamespace WHERE n.nspname = ANY(%s) AND t.typtype IN ('e','d')
              AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = t.oid AND d.deptype = 'e')
            """, (OWNER, schemas, OWNER, schemas)).fetchall():
            conn.execute(statement)
        conn.execute("ANALYZE")


@dataclass(frozen=True)
class Clone:
    dbname: str
    role: str
    password: str

    @property
    def dsn(self) -> str:
        return make_conninfo(settings().sandbox_url, dbname=self.dbname, user=self.role, password=self.password)

    @property
    def jdbc(self) -> str:
        info = conninfo_to_dict(settings().sandbox_url)
        return f"jdbc:postgresql://{info.get('host', '127.0.0.1')}:{info.get('port', 5432)}/{self.dbname}"


@contextmanager
def clone(template: str):
    token = secrets.token_hex(6)
    made = Clone(CLONE_PREFIX + token, "rh_role_" + token, secrets.token_urlsafe(24))
    db, role, owner = sql.Identifier(made.dbname), sql.Identifier(made.role), sql.Identifier(OWNER)
    with admin() as conn:
        try:
            conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {} STRATEGY FILE_COPY")
                         .format(db, sql.Identifier(template)))
            conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(db))
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {} "
                                 "CONNECTION LIMIT 150").format(role, made.password))
            conn.execute(sql.SQL("ALTER ROLE {} SET temp_file_limit = '4GB'").format(role))
            conn.execute(sql.SQL("GRANT CONNECT, CREATE, TEMPORARY ON DATABASE {} TO {}").format(db, role))
            # The single-use role owns this clone's objects and belongs to no shared role, so it can reach
            # no other clone. SET ROLE to a shared owner would also break parallel index builds, whose
            # workers reconnect as the current role and need CONNECT.
            with admin(made.dbname) as inside:
                inside.execute(sql.SQL("REASSIGN OWNED BY {} TO {}").format(owner, role))
            yield made
        finally:
            destroy(conn, made.dbname, made.role)


def destroy(conn: psycopg.Connection, dbname: str, role: str) -> None:
    conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))
    conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def sweep(min_age_seconds: int) -> int:
    """Remove clones left by crashed workers. Active or recent clones are kept."""
    with admin() as conn:
        stale = conn.execute("""
            SELECT datname FROM pg_database d WHERE datname LIKE 'rh\\_clone\\_%%'
              AND (pg_stat_file('base/' || d.oid || '/PG_VERSION')).modification < now() - make_interval(secs => %s)
              AND NOT EXISTS (SELECT 1 FROM pg_stat_activity a WHERE a.datname = d.datname)""",
                             (min_age_seconds,)).fetchall()
        for (name,) in stale:
            destroy(conn, name, name.replace(CLONE_PREFIX, "rh_role_"))
        return len(stale)
