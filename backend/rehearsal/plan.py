"""The migration plan format, its safety policy, and its executor."""
import time
from collections.abc import Callable
from typing import Annotated, Literal

import pglast
import psycopg
from pglast import ast
from pglast.parser import ParseError
from pglast.visitors import Visitor
from psycopg import sql as pgsql
from pydantic import BaseModel, ConfigDict, Field


class SqlStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["sql"] = "sql"
    statements: list[str] = Field(min_length=1, max_length=50)
    transaction: bool = True
    lock_timeout_ms: int | None = Field(None, ge=10, le=60_000)
    retries: int = Field(0, ge=0, le=50)


class BackfillStep(BaseModel):
    """Update a table in short committed batches ordered by a unique, not-null key."""
    model_config = ConfigDict(extra="forbid")
    kind: Literal["backfill"] = "backfill"
    table: str
    key: str
    assignments: str = Field(description="SET clause without the word SET")
    where: str | None = None
    batch_size: int = Field(2000, ge=1, le=50_000)
    pause_ms: int = Field(10, ge=0, le=5_000)


Step = Annotated[SqlStep | BackfillStep, Field(discriminator="kind")]


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    steps: list[Step] = Field(min_length=1, max_length=40)


class PolicyError(ValueError):
    pass


ALLOWED = (
    ast.AlterTableStmt, ast.IndexStmt, ast.CreateStmt, ast.DropStmt, ast.UpdateStmt, ast.InsertStmt,
    ast.DeleteStmt, ast.SelectStmt, ast.CreateTrigStmt, ast.CreateFunctionStmt, ast.RenameStmt,
    ast.CreateEnumStmt, ast.AlterEnumStmt, ast.CommentStmt, ast.CreateSeqStmt, ast.AlterSeqStmt,
    ast.ViewStmt, ast.CreateSchemaStmt, ast.CreateStatsStmt, ast.CreateTableAsStmt, ast.ReindexStmt,
    ast.CreateDomainStmt, ast.VariableSetStmt, ast.VacuumStmt,
)
SETTINGS = {"lock_timeout", "statement_timeout"}
# Defence in depth: the sandbox role has no rights to these either.
BLOCKED_FUNCTIONS = ("pg_read_", "pg_ls_", "lo_import", "lo_export", "dblink", "pg_terminate_backend",
                     "pg_cancel_backend", "pg_reload_conf", "set_config", "pg_sleep", "pg_advisory")


class _Functions(Visitor):
    def visit_FuncCall(self, ancestors, node):  # noqa: N802 - name required by pglast
        name = node.funcname[-1].sval.lower()
        if name.startswith(BLOCKED_FUNCTIONS):
            raise PolicyError(f"function {name} is not allowed")


def split(sql: str) -> tuple[list[str], bool]:
    """Split a script. An outer BEGIN/COMMIT pair is removed and reported as the second value."""
    try:
        parts = [p for p in pglast.split(sql) if p.strip()]
        kinds = [pglast.parse_sql(p)[0].stmt for p in parts]
    except ParseError as e:
        raise PolicyError(f"SQL could not be parsed: {e.args[0]}") from e
    if not parts:
        raise PolicyError("the migration is empty")
    wrapped = len(parts) > 2 and all(isinstance(k, ast.TransactionStmt) for k in (kinds[0], kinds[-1]))
    return (parts[1:-1], True) if wrapped else (parts, False)


def check_statement(sql: str) -> None:
    try:
        parsed = pglast.parse_sql(sql)
    except ParseError as e:
        raise PolicyError(f"SQL could not be parsed: {e.args[0]}") from e
    if len(parsed) != 1:
        raise PolicyError("each entry must contain exactly one statement")
    node = parsed[0].stmt
    if not isinstance(node, ALLOWED):
        raise PolicyError(f"{type(node).__name__.removesuffix('Stmt')} statements are not allowed")
    if isinstance(node, ast.VariableSetStmt) and node.name not in SETTINGS:
        raise PolicyError(f"SET {node.name} is not allowed")
    if isinstance(node, ast.CreateFunctionStmt):
        language = next((o.arg.sval for o in node.options if o.defname == "language"), "sql")
        if language not in ("sql", "plpgsql"):
            raise PolicyError(f"language {language} is not allowed")
    _Functions()(parsed)


def check(plan: Plan) -> None:
    for number, step in enumerate(plan.steps, 1):
        try:
            if isinstance(step, SqlStep):
                for statement in step.statements:
                    check_statement(statement)
                    if step.transaction and " concurrently " in f" {statement.lower()} ":
                        raise PolicyError("CONCURRENTLY cannot run inside a transaction")
            else:
                text = backfill_sql(step)
                check_statement(text)
                node = pglast.parse_sql(text)[0].stmt
                # A comment or extra clause in the assignments would remove RETURNING or add FROM.
                if not isinstance(node, ast.UpdateStmt) or not node.returningClause or node.fromClause:
                    raise PolicyError("backfill does not form a plain UPDATE")
                # Parsed alone, "true) OR (true" is a syntax error, so it cannot escape the batch range.
                if step.where:
                    check_statement(f"SELECT {step.where}")
        except PolicyError as e:
            raise PolicyError(f"step {number}: {e}") from e


def original(sql: str, transaction: bool = True) -> Plan:
    statements, wrapped = split(sql)
    plan = Plan(steps=[SqlStep(statements=statements, transaction=transaction or wrapped)])
    check(plan)
    return plan


def identifier(name: str) -> str:
    return pgsql.Identifier(*name.replace('"', "").split(".")).as_string(None)


def backfill_sql(step: BackfillStep) -> str:
    """The shape every batch has. Used for validation and hazard analysis."""
    key = identifier(step.key)
    extra = f" AND ({step.where})" if step.where else ""
    return (f"UPDATE {identifier(step.table)} SET {step.assignments} "  # noqa: S608
            f"WHERE {key} > '0' AND {key} <= '1'{extra} RETURNING 1")


def describe(step: Step) -> str:
    if isinstance(step, SqlStep):
        return ";\n".join(step.statements)
    where = f" where {step.where}" if step.where else ""
    return f"backfill {step.table} set {step.assignments}{where} (batches of {step.batch_size})"


def to_script(plan: Plan) -> str:
    """Readable psql script for the approved plan. Backfills become a committed loop."""
    out = ["-- Generated by Rehearsal. Run with psql, outside a transaction.", r"\set ON_ERROR_STOP on"]
    for number, step in enumerate(plan.steps, 1):
        out.append(f"\n-- Step {number}")
        if isinstance(step, SqlStep):
            if step.lock_timeout_ms:
                out.append(f"SET lock_timeout = '{step.lock_timeout_ms}ms'; "
                           f"-- if this times out, run the step again (up to {step.retries} times)")
            body = [s.rstrip(";") + ";" for s in step.statements]
            out += ["BEGIN;", *body, "COMMIT;"] if step.transaction else body
            if step.lock_timeout_ms:
                out.append("RESET lock_timeout;")
        else:
            table, key = identifier(step.table), identifier(step.key)
            extra = f" AND ({step.where})" if step.where else ""
            out.append(f"""DO $backfill$
DECLARE last_key {table}.{key}%TYPE; next_key {table}.{key}%TYPE;
BEGIN
  LOOP
    SELECT max(k) INTO next_key FROM (SELECT {key} AS k FROM {table}
      WHERE last_key IS NULL OR {key} > last_key ORDER BY {key} LIMIT {step.batch_size}) b;
    EXIT WHEN next_key IS NULL;
    UPDATE {table} SET {step.assignments}
      WHERE {key} <= next_key AND (last_key IS NULL OR {key} > last_key){extra};
    COMMIT;
    last_key := next_key;
    PERFORM pg_sleep({step.pause_ms / 1000});
  END LOOP;
END $backfill$;""")  # noqa: S608 - parts were validated by check()
    return "\n".join(out) + "\n"


def execute(plan: Plan, conn: psycopg.Connection, on_step: Callable[[int, str, dict], None]) -> None:
    """Run a plan on an autocommit connection. Raises the database error if a step fails for good."""
    for index, step in enumerate(plan.steps):
        on_step(index, "start", {"sql": describe(step)})
        info = _run_sql(step, conn) if isinstance(step, SqlStep) else _run_backfill(step, conn)
        on_step(index, "end", info)


def _run_sql(step: SqlStep, conn: psycopg.Connection) -> dict:
    conn.execute(f"SET lock_timeout = {step.lock_timeout_ms or 0}")
    # Without a transaction, statements that already succeeded must not run again on retry.
    done, attempt = 0, 0
    while True:
        try:
            if step.transaction:
                with conn.transaction():
                    for statement in step.statements:
                        conn.execute(statement)
            else:
                while done < len(step.statements):
                    conn.execute(step.statements[done])
                    done += 1
            return {"retries": attempt}
        except psycopg.errors.LockNotAvailable:
            if attempt >= step.retries:
                raise
            if not step.transaction:
                _drop_invalid_index(step.statements[done], conn)
            attempt += 1
            time.sleep(min(0.05 * 2**attempt, 2.0))


def _drop_invalid_index(statement: str, conn: psycopg.Connection) -> None:
    """A failed CREATE INDEX CONCURRENTLY leaves an invalid index that blocks the retry."""
    node = pglast.parse_sql(statement)[0].stmt
    if isinstance(node, ast.IndexStmt) and node.concurrent and node.idxname:
        conn.execute("SET lock_timeout = 0")
        conn.execute(pgsql.SQL("DROP INDEX CONCURRENTLY IF EXISTS {}").format(pgsql.Identifier(node.idxname)))


def _run_backfill(step: BackfillStep, conn: psycopg.Connection) -> dict:
    table, key = identifier(step.table), identifier(step.key)
    extra = f" AND ({step.where})" if step.where else ""
    last, batches, rows = None, 0, 0
    conn.execute("SET lock_timeout = 0")
    while True:
        lower = "true" if last is None else f"{key} > %(last)s"
        top = conn.execute(f"SELECT max(k) FROM (SELECT {key} AS k FROM {table} WHERE {lower} "  # noqa: S608
                           f"ORDER BY {key} LIMIT {step.batch_size}) b", {"last": last}).fetchone()[0]
        if top is None:
            return {"batches": batches, "rows": rows}
        assignments, condition = step.assignments.replace("%", "%%"), extra.replace("%", "%%")
        done = conn.execute(f"UPDATE {table} SET {assignments} WHERE {lower} AND {key} <= %(top)s"  # noqa: S608
                            f"{condition}", {"last": last, "top": top})
        last, batches, rows = top, batches + 1, rows + done.rowcount
        time.sleep(step.pause_ms / 1000)
