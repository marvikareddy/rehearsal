"""Deterministic rewrites for well-understood hazards. Tried before any model is called."""
import pglast
from pglast import ast
from pglast.enums import AlterTableType as AT
from pglast.enums import ConstrType as CT
from pglast.enums import ObjectType
from pglast.stream import RawStream

from .hazards import is_volatile
from .plan import BackfillStep, Plan, SqlStep, identifier

# Every query on the table queues behind a waiting ALTER, so this wait is itself downtime. It must stay far below the
# block limit. Autovacuum often holds a conflicting lock right after a backfill, which is why retries are many.
QUICK = {"lock_timeout_ms": 50, "retries": 50}


def quick(*statements: str) -> SqlStep:
    """A metadata change: needs a strong lock, but only for an instant, so give up fast and retry."""
    return SqlStep(statements=list(statements), **QUICK)


def slow(*statements: str) -> SqlStep:
    """Long-running work whose lock does not conflict with reads or writes."""
    return SqlStep(statements=list(statements), transaction=False)


def text(node) -> str:
    return RawStream()(node)


def rewrite(plan: Plan, stats: dict) -> tuple[Plan | None, str]:
    """Return a safer plan, or None when no rule applies."""
    steps, notes = [], []
    for step in plan.steps:
        if isinstance(step, BackfillStep):
            steps.append(step)
            continue
        for statement in step.statements:
            node = pglast.parse_sql(statement)[0].stmt
            made, note = _statement(node, statement, stats)
            steps += made
            if note:
                notes.append(note)
    if not notes:
        return None, "No deterministic rewrite applies."
    if len(steps) > 1:
        notes.append("Steps commit separately, so a failure part-way leaves earlier steps in place.")
    return Plan(steps=steps), " ".join(dict.fromkeys(notes))


def _statement(node, sql: str, stats: dict) -> tuple[list, str | None]:
    if isinstance(node, ast.IndexStmt):
        if node.concurrent:
            return [slow(sql)], None
        node.concurrent = True
        return [slow(text(node))], "Builds the index concurrently so writes continue."
    if isinstance(node, ast.DropStmt) and node.removeType == ObjectType.OBJECT_INDEX and len(node.objects) == 1:
        node.concurrent = True
        return [slow(text(node))], "Drops the index concurrently."
    if isinstance(node, ast.UpdateStmt) and not node.fromClause and not node.withClause:
        table = node.relation.relname
        key = stats.get("tables", {}).get(table, {}).get("key")
        sets = {t.name for t in node.targetList}
        if key and key not in sets and not node.relation.alias:
            assignments = ", ".join(f"{identifier(t.name)} = {text(t.val)}" for t in node.targetList)
            where = text(node.whereClause) if node.whereClause else None
            return ([BackfillStep(table=table, key=key, assignments=assignments, where=where)],
                    "Updates in short committed batches instead of one long transaction.")
    if isinstance(node, ast.AlterTableStmt) and node.objtype == ObjectType.OBJECT_TABLE:
        steps, notes = [], []
        for cmd in node.cmds:
            made, note = _alter(node.relation, cmd, stats)
            steps += made
            notes += [note] if note else []
        return steps, " ".join(notes) or None
    return [quick(sql)], None


def _alter(relation, cmd, stats: dict) -> tuple[list, str | None]:
    table = identifier(".".join(p for p in (relation.schemaname, relation.relname) if p))
    prefix = f"ALTER TABLE {table}"
    plain = text(ast.AlterTableStmt(relation=relation, cmds=(cmd,), objtype=ObjectType.OBJECT_TABLE,
                                    missing_ok=False))
    if cmd.subtype == AT.AT_SetNotNull:
        return not_null(table, relation.relname, cmd.name), "Proves NOT NULL with a check validated without blocking."
    if cmd.subtype == AT.AT_AddColumn:
        return _add_column(table, relation.relname, cmd.def_, stats) or ([quick(plain)], None)
    if cmd.subtype == AT.AT_AlterColumnType:
        return _change_type(table, relation.relname, cmd, stats) or ([quick(plain)], None)
    if cmd.subtype == AT.AT_AddConstraint and not cmd.def_.skip_validation:
        constraint = cmd.def_
        if constraint.contype in (CT.CONSTR_FOREIGN, CT.CONSTR_CHECK):
            name = constraint.conname or _default_name(relation.relname, constraint)
            if name:
                constraint.conname = name
                constraint.skip_validation, constraint.initially_valid = True, False
                return ([quick(f"{prefix} ADD {text(constraint)}"),
                         slow(f"{prefix} VALIDATE CONSTRAINT {identifier(name)}")],
                        "Adds the constraint unvalidated, then validates it without blocking writes.")
        if constraint.contype in (CT.CONSTR_UNIQUE, CT.CONSTR_PRIMARY) and constraint.keys:
            columns = [k.sval for k in constraint.keys]
            primary = constraint.contype == CT.CONSTR_PRIMARY
            name = constraint.conname or (f"{relation.relname}_pkey" if primary
                                          else f"{relation.relname}_{'_'.join(columns)}_key")
            known = stats.get("tables", {}).get(relation.relname, {}).get("columns", {})
            if len(name) <= 63 and not (primary and any("not null" not in known.get(c, "") for c in columns)):
                quoted, listed = identifier(name), ", ".join(map(identifier, columns))
                return ([slow(f"CREATE UNIQUE INDEX CONCURRENTLY {quoted} ON {table} ({listed})"),
                         quick(f"{prefix} ADD CONSTRAINT {quoted} {'PRIMARY KEY' if primary else 'UNIQUE'} "
                               f"USING INDEX {quoted}")],
                        "Builds the unique index concurrently, then attaches it as the constraint.")
    return [quick(plain)], None


def _add_column(table: str, relname: str, column, stats: dict) -> tuple[list, str] | None:
    constraints = {c.contype: c for c in column.constraints or []}
    default = constraints.get(CT.CONSTR_DEFAULT)
    key = stats.get("tables", {}).get(relname, {}).get("key")
    if not default or not is_volatile(default.raw_expr) or not key:
        return None
    if constraints.keys() - {CT.CONSTR_DEFAULT, CT.CONSTR_NOTNULL, CT.CONSTR_NULL}:
        return None
    name, value = identifier(column.colname), text(default.raw_expr)
    steps = [quick(f"ALTER TABLE {table} ADD COLUMN {name} {text(column.typeName)}",
                   f"ALTER TABLE {table} ALTER COLUMN {name} SET DEFAULT {value}"),
             BackfillStep(table=relname, key=key, assignments=f"{name} = {value}", where=f"{name} IS NULL")]
    if CT.CONSTR_NOTNULL in constraints:
        steps += not_null(table, relname, column.colname)
    return steps, "Adds the column empty, then fills it in batches instead of rewriting the table."


def _change_type(table: str, relname: str, cmd, stats: dict) -> tuple[list, str] | None:
    """Expand and contract: fill a new column beside the old one, then swap names.

    Dropping the old column also drops its default, indexes and constraints. This rule does not rebuild
    them; the equivalence check rejects the plan when there were any.
    """
    info = stats.get("tables", {}).get(relname, {})
    key, current = info.get("key"), info.get("columns", {}).get(cmd.name)
    # raw_default holds a USING expression, which may not be a plain cast.
    if not key or not current or key == cmd.name or cmd.def_.raw_default or len(relname) > 40:
        return None
    column, fresh = identifier(cmd.name), identifier(f"{cmd.name[:50]}_rh_new")
    sync, kind = identifier(f"{relname}_rh_sync"), text(cmd.def_.typeName)
    steps = [quick(f"ALTER TABLE {table} ADD COLUMN {fresh} {kind}",
                   f"CREATE FUNCTION {sync}() RETURNS trigger LANGUAGE plpgsql AS "
                   f"$$ BEGIN NEW.{fresh} := NEW.{column}; RETURN NEW; END $$",
                   f"CREATE TRIGGER {sync} BEFORE INSERT OR UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION {sync}()"),
             BackfillStep(table=relname, key=key, assignments=f"{fresh} = {column}::{kind}",
                          where=f"{fresh} IS DISTINCT FROM {column}::{kind}")]
    swap = [f"DROP TRIGGER {sync} ON {table}", f"DROP FUNCTION {sync}()", f"ALTER TABLE {table} DROP COLUMN {column}",
            f"ALTER TABLE {table} RENAME COLUMN {fresh} TO {column}"]
    if "not null" in current:
        *prove, finish = not_null(table, relname, f"{cmd.name[:50]}_rh_new")
        steps += prove
        swap = finish.statements + swap
    return [*steps, quick(*swap)], "Fills a new column in batches, keeps it in sync with a trigger, then swaps names."


def not_null(table: str, relname: str, column: str) -> list:
    check, name = identifier(f"{relname}_{column}_nn"[:63]), identifier(column)
    return [quick(f"ALTER TABLE {table} ADD CONSTRAINT {check} CHECK ({name} IS NOT NULL) NOT VALID"),
            slow(f"ALTER TABLE {table} VALIDATE CONSTRAINT {check}"),
            quick(f"ALTER TABLE {table} ALTER COLUMN {name} SET NOT NULL",
                  f"ALTER TABLE {table} DROP CONSTRAINT {check}")]


def _default_name(table: str, constraint) -> str | None:
    """PostgreSQL's generated name for the simple cases; the equivalence check catches any mismatch."""
    if constraint.contype == CT.CONSTR_FOREIGN:
        name = f"{table}_{'_'.join(k.sval for k in constraint.fk_attrs)}_fkey"
        return name if len(name) <= 63 else None
    columns = set()

    class Columns(pglast.visitors.Visitor):
        def visit_ColumnRef(self, ancestors, node):  # noqa: N802
            columns.add(node.fields[-1].sval)

    Columns()(constraint.raw_expr)
    name = f"{table}_{next(iter(columns))}_check" if len(columns) == 1 else f"{table}_check"
    return name if len(name) <= 63 else None
