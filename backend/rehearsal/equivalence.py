"""Compare the final schema and data of two idle databases."""
import psycopg

CATALOG = {
    "columns": """
      SELECT format('%I.%I.%I', n.nspname, c.relname, a.attname),
             concat_ws(' ', format_type(a.atttypid, a.atttypmod), CASE WHEN a.attnotnull THEN 'NOT NULL' END,
               'default=' || pg_get_expr(d.adbin, d.adrelid), 'identity=' || nullif(a.attidentity::text, ''),
               'generated=' || nullif(a.attgenerated::text, ''),
               'collation=' || nullif(a.attcollation, 0)::regcollation::text)
      FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
      WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r','p','v','m') AND {ns}""",
    "constraints": """
      SELECT format('%s.%I', conrelid::regclass, conname),
             pg_get_constraintdef(k.oid) || CASE WHEN convalidated THEN '' ELSE ' [not validated]' END
      FROM pg_constraint k JOIN pg_namespace n ON n.oid = k.connamespace WHERE conrelid <> 0 AND {ns}""",
    "indexes": """
      SELECT format('%I.%I', n.nspname, c.relname),
             pg_get_indexdef(i.indexrelid) || CASE WHEN indisvalid THEN '' ELSE ' [invalid]' END
      FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {ns}""",
    "triggers": """
      SELECT format('%s.%I', tgrelid::regclass, tgname), pg_get_triggerdef(t.oid) || ' ' || tgenabled::text
      FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE NOT tgisinternal AND {ns}""",
    "functions": """
      SELECT p.oid::regprocedure::text, md5(pg_get_functiondef(p.oid)) FROM pg_proc p
      JOIN pg_namespace n ON n.oid = p.pronamespace WHERE p.prokind IN ('f','p') AND {ns}
        AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')""",
    "types": """
      SELECT format('%I.%I', n.nspname, t.typname), (SELECT string_agg(enumlabel, ',' ORDER BY enumsortorder)
        FROM pg_enum e WHERE e.enumtypid = t.oid) FROM pg_type t
      JOIN pg_namespace n ON n.oid = t.typnamespace WHERE t.typtype = 'e' AND {ns}""",
    "sequences": """
      SELECT format('%I.%I', schemaname, sequencename), concat_ws(' ', data_type, start_value, increment_by,
        'last=' || last_value) FROM pg_sequences n WHERE {seq}""",
    "views": """
      SELECT format('%I.%I', n.nspname, c.relname), pg_get_viewdef(c.oid) FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('v','m') AND {ns}""",
}
NS = "n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"


def schema(conn: psycopg.Connection) -> dict[str, dict[str, str]]:
    seq = "n.schemaname !~ '^pg_'"
    return {kind: dict(conn.execute(q.replace("{ns}", NS).replace("{seq}", seq)).fetchall())
            for kind, q in CATALOG.items()}


def checksums(conn: psycopg.Connection) -> dict[str, dict]:
    """Row count plus one order-independent checksum per column, tied to the primary key.

    Hashing (key, value) pairs detects values that moved between rows. Column checksums do not
    depend on physical column order, which expand-and-contract plans legitimately change.
    """
    out = {}
    tables = conn.execute(f"""
        SELECT format('%I.%I', n.nspname, c.relname),
          (SELECT array_agg(a.attname::text ORDER BY a.attname) FROM pg_attribute a
            WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped),
          (SELECT array_agg(a.attname::text ORDER BY a.attname) FROM pg_index i
            JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey)
            WHERE i.indrelid = c.oid AND i.indisprimary)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'r' AND {NS}""").fetchall()  # noqa: S608
    quote = psycopg.sql.Identifier
    for name, columns, key in tables:
        identity = psycopg.sql.SQL(" || '|' || ").join(
            psycopg.sql.SQL("coalesce({}::text, '')").format(quote(k)) for k in key or [])
        parts = [psycopg.sql.SQL("sum(hashtextextended(coalesce({}::text, '<null>'), "
                                 "hashtextextended({}, 7))::numeric)")
                 .format(quote(c), identity if key else psycopg.sql.SQL("''")) for c in columns or []]
        query = psycopg.sql.SQL("SELECT count(*){} FROM " + name).format(  # noqa: S608 - quoted by format()
            psycopg.sql.SQL("").join(psycopg.sql.SQL(", ") + p for p in parts))
        row = conn.execute(query).fetchone()
        out[name] = {"rows": row[0], "columns": dict(zip(columns or [], map(str, row[1:]), strict=True))}
    return out


def snapshot(conn: psycopg.Connection, reference: dict | None = None) -> dict:
    """With a reference, also describe the columns whose values are not reproducible (random, now())."""
    out = {"schema": schema(conn), "data": checksums(conn), "volatile": {}}
    for column in volatile_columns(reference, out) if reference else ():
        table, name = column.rsplit(".", 1)
        out["volatile"][column] = list(conn.execute(
            psycopg.sql.SQL("SELECT count({0}), count(DISTINCT {0}::text) FROM " + table)  # noqa: S608 - quoted by format()
            .format(psycopg.sql.Identifier(name))).fetchone())
    return out


def compare(expected: dict, actual: dict) -> dict:
    """Columns that differ even between two runs of the original are compared by filled and distinct counts."""
    differences = []
    for kind, wanted in expected["schema"].items():
        got = actual["schema"][kind]
        for name in sorted(wanted.keys() | got.keys()):
            if wanted.get(name) != got.get(name):
                differences.append({"kind": kind, "name": name, "expected": wanted.get(name), "actual": got.get(name)})
    skipped = []
    for table in sorted(expected["data"].keys() & actual["data"].keys()):
        a, b = expected["data"][table], actual["data"][table]
        if a["rows"] != b["rows"]:
            differences.append({"kind": "rows", "name": table, "expected": str(a["rows"]), "actual": str(b["rows"])})
        for column in sorted(a["columns"].keys() & b["columns"].keys()):
            name = f"{table}.{column}"
            if name in expected["volatile"]:
                skipped.append(name)
                wanted, got = expected["volatile"][name], actual["volatile"].get(name)
                # Random values may collide, so distinct counts get a 1% tolerance. Filled counts do not.
                if got and (wanted[0] != got[0] or abs(wanted[1] - got[1]) > 0.01 * max(wanted[1], 1)):
                    differences.append({"kind": "data", "name": name,
                                        "expected": f"{wanted[0]} filled, {wanted[1]} distinct",
                                        "actual": f"{got[0]} filled, {got[1]} distinct"})
            elif a["columns"][column] != b["columns"][column]:
                differences.append({"kind": "data", "name": f"{table}.{column}", "expected": "same values",
                                    "actual": "different values"})
    return {"equivalent": not differences, "differences": differences[:50], "compared_by_shape": skipped,
            "tables": len(actual["data"]), "rows": sum(t["rows"] for t in actual["data"].values())}


def volatile_columns(first: dict, second: dict) -> set[str]:
    return {f"{t}.{c}" for t in first["data"].keys() & second["data"].keys()
            for c, v in first["data"][t]["columns"].items() if second["data"][t]["columns"].get(c) != v}
