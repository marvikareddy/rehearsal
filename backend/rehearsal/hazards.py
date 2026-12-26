"""Static analysis: what each statement will lock and for how long relative to table size."""
from dataclasses import asdict, dataclass

import pglast
import psycopg
from pglast import ast
from pglast.enums import AlterTableType as AT
from pglast.enums import ConstrType as CT
from pglast.enums import ObjectType
from pglast.visitors import Visitor

from .plan import BackfillStep, Plan, backfill_sql, check_statement

VOLATILE = {"gen_random_uuid", "uuid_generate_v4", "uuid_generate_v1", "uuidv7", "uuidv4", "random",
            "clock_timestamp", "timeofday", "nextval"}


@dataclass(frozen=True)
class Hazard:
    step: int
    statement: int
    rule: str
    operation: str
    table: str | None
    rows: int
    message: str


def catalog(conn: psycopg.Connection) -> dict:
    rows = conn.execute("""
        SELECT c.relname, greatest(c.reltuples, 0)::bigint, pg_table_size(c.oid),
          (SELECT count(*) FROM pg_index i WHERE i.indrelid = c.oid),
          (SELECT json_object_agg(a.attname, format_type(a.atttypid, a.atttypmod) ||
             CASE WHEN a.attnotnull THEN ' not null' ELSE '' END ORDER BY a.attnum) FROM pg_attribute a
             WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped),
          (SELECT CASE WHEN count(*) = 1 THEN min(a.attname::text) END FROM pg_index i
             JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey)
             WHERE i.indrelid = c.oid AND i.indisprimary)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r','p') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
        ORDER BY c.relname""").fetchall()
    return {"tables": {r[0]: {"rows": r[1], "bytes": r[2], "indexes": r[3], "columns": r[4], "key": r[5]}
                       for r in rows}}


class _Volatile(Visitor):
    found = False

    def visit_FuncCall(self, ancestors, node):  # noqa: N802
        self.found |= node.funcname[-1].sval.lower() in VOLATILE


def is_volatile(expression) -> bool:
    visitor = _Volatile()
    visitor(expression)
    return visitor.found


def classify(node) -> list[tuple[str, str, str | None, str]]:
    """(rule, operation, table, message) for each risky part of one statement."""
    found = []
    if isinstance(node, ast.IndexStmt) and not node.concurrent:
        found.append(("index-blocks-writes", "create_index", node.relation.relname,
                      "CREATE INDEX blocks writes to the table until the whole index is built."))
    elif isinstance(node, ast.UpdateStmt) and node.whereClause is None:
        found.append(("bulk-update", "update_all", node.relation.relname,
                      "One UPDATE locks every row it touches until the transaction ends."))
    elif isinstance(node, ast.DropStmt) and node.removeType == ObjectType.OBJECT_TABLE:
        found.append(("drop-table", "metadata", node.objects[0][-1].sval,
                      "Queries that still use this table will fail."))
    elif isinstance(node, ast.RenameStmt) and node.relation:
        found.append(("rename", "metadata", node.relation.relname,
                      "Application code using the old name will fail as soon as this commits."))
    elif isinstance(node, ast.AlterTableStmt) and node.objtype == ObjectType.OBJECT_TABLE:
        table = node.relation.relname
        for cmd in node.cmds:
            found += [(r, o, table, m) for r, o, m in _alter(cmd)]
    return found


def _alter(cmd) -> list[tuple[str, str, str]]:
    kind = cmd.subtype
    if kind == AT.AT_AddColumn:
        default = next((c.raw_expr for c in cmd.def_.constraints or [] if c.contype == CT.CONSTR_DEFAULT), None)
        if default is not None and is_volatile(default):
            return [("volatile-default", "rewrite", "A volatile default rewrites the whole table under an "
                     "exclusive lock.")]
        if any(c.contype in (CT.CONSTR_UNIQUE, CT.CONSTR_PRIMARY) for c in cmd.def_.constraints or []):
            return [("inline-unique", "create_index", "Builds an index under an exclusive lock.")]
    if kind == AT.AT_AlterColumnType:
        return [("type-change", "rewrite", "Changing the type usually rewrites the table and its indexes under "
                 "an exclusive lock.")]
    if kind == AT.AT_SetNotNull:
        return [("set-not-null", "scan", "Scans the whole table under an exclusive lock.")]
    if kind == AT.AT_DropColumn:
        return [("drop-column", "metadata", "Queries that still use this column will fail.")]
    if kind == AT.AT_AddConstraint and not cmd.def_.skip_validation:
        contype = cmd.def_.contype
        if contype == CT.CONSTR_FOREIGN:
            return [("foreign-key-scan", "validate_fk", "Validates every row while blocking writes on both tables.")]
        if contype == CT.CONSTR_CHECK:
            return [("check-scan", "scan", "Scans the whole table under an exclusive lock.")]
        if contype in (CT.CONSTR_UNIQUE, CT.CONSTR_PRIMARY) and not cmd.def_.indexname:
            return [("constraint-builds-index", "create_index", "Builds an index under an exclusive lock.")]
    return []


def analyse(plan: Plan, stats: dict) -> list[dict]:
    out = []
    for i, step in enumerate(plan.steps):
        if isinstance(step, BackfillStep):
            check_statement(backfill_sql(step))
            continue
        for j, statement in enumerate(step.statements):
            for rule, operation, table, message in classify(pglast.parse_sql(statement)[0].stmt):
                rows = stats.get("tables", {}).get(table, {}).get("rows", 0)
                out.append(asdict(Hazard(i, j, rule, operation, table, rows, message)))
    return out
