"""What a database's tables are, in a form two databases can be compared by."""

from __future__ import annotations

from sqlalchemy import inspect
from sqlalchemy.engine import Engine

from modelharbor.schema import VERSION_TABLE


def shape(engine: Engine) -> dict[str, dict[str, object]]:
    """Every table but the version's: columns, keys, constraints and indexes, without the names
    the database made up. On PostgreSQL also the values of each enum type, in any order (a value
    added later comes last)."""
    i = inspect(engine)
    # Each asked for every table at once: one by one takes seconds on PostgreSQL.
    columns, primary, foreign, unique, checks, indexes = (
        {table: found for (_, table), found in many().items()} for many in (
            i.get_multi_columns, i.get_multi_pk_constraint, i.get_multi_foreign_keys,
            i.get_multi_unique_constraints, i.get_multi_check_constraints, i.get_multi_indexes))
    out: dict[str, dict[str, object]] = {}
    for table in columns.keys() - {VERSION_TABLE}:
        out[table] = {
            **{f"column {c['name']}": (str(c["type"]), c["nullable"], c["default"])
               for c in columns[table]},
            "primary key": primary[table]["constrained_columns"],
            "foreign keys": {(*f["constrained_columns"], f["referred_table"],
                              *f["referred_columns"], str(f["options"]))
                             for f in foreign[table]},
            "unique": {tuple(u["column_names"]) for u in unique[table]},
            "checks": {(c["name"], c["sqltext"]) for c in checks[table]},
            "indexes": {(x["name"], tuple(x["column_names"]), bool(x["unique"]),
                         str(x.get("dialect_options", {}).get(f"{engine.dialect.name}_where")))
                        for x in indexes[table] if not x.get("duplicates_constraint")}}
    if engine.dialect.name == "postgresql":
        out["enum types"] = {e["name"]: set(e["labels"]) for e in i.get_enums()}
    return out


def differences(have: Engine, want: Engine) -> list[str]:
    """Where `have` is not as `want`, one line each, for a readable failure."""
    a, b = shape(have), shape(want)
    lines = [f"{'extra' if t in a else 'missing'}: {t}" for t in sorted(a.keys() ^ b.keys())]
    for table in sorted(a.keys() & b.keys()):
        for key in sorted(a[table].keys() | b[table].keys()):
            if a[table].get(key) != b[table].get(key):
                lines.append(f"{table}: {key}: has {a[table].get(key)}, "
                             f"wants {b[table].get(key)}")
    return lines
