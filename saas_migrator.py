#!/usr/bin/env python3
"""
SaaS Data Migrator — one table at a time (with interactive NOT NULL defaults).

• Connects to TWO databases (source/legacy and target/SaaS) via SQLAlchemy.
• Copies relevant data table-by-table in batches.
• Lets you rename columns, inject constants (e.g., tenant_id), and run per-row transforms.
• Supports INSERT everywhere; UPSERT when target is PostgreSQL (optional).
• Dry-run mode, progress logs, and simple error handling.
• Interactive strategy for NOT NULL columns with missing data:
  - Preflight checks the target schema for NOT NULL columns that won't be populated.
  - Suggests safe defaults based on data type (e.g., "", 0, False, NOW()).
  - If --interactive-defaults is used (and not --dry-run), it prompts you to accept/override.
  - Honors DB/server defaults by omitting those columns so the DB fills them.

Usage examples:
  python saas_migrator.py --src postgresql+psycopg2://user:pass@host:5432/old_db \
                          --dst postgresql+psycopg2://user:pass@host:5432/saas_db \
                          --config mapping.yaml --tenant-id school_abc --tables students,classes --batch-size 5000 \
                          --interactive-defaults

Dependencies: pip install sqlalchemy pyyaml psycopg2-binary (or the right driver for your DB)

Notes:
- Works with PostgreSQL, MySQL/MariaDB, SQL Server, SQLite (pick the proper SQLAlchemy URL/driver)
- If you need zero-downtime, pair this one-off backfill with CDC later (outside this script).
"""
from __future__ import annotations
import argparse
import importlib.util
import logging
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from datetime import datetime, date
import uuid, json, decimal

import yaml
from sqlalchemy import create_engine, MetaData, Table, text, insert
from sqlalchemy.engine import Engine, Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.schema import Column

try:
    from sqlalchemy.dialects.postgresql import insert as pg_insert
except Exception:  # Not critical if you're not on Postgres
    pg_insert = None  # type: ignore


# ------------------------------ Config Models ------------------------------ #
@dataclass
class TableConfig:
    name: str  # friendly name for logs
    source: str  # e.g. "public.students" or "students"
    target: str  # e.g. "public.students" or "students"
    pk: Optional[str] = None  # primary key for ordering (recommended)
    where: Optional[str] = None  # optional SQL WHERE to filter relevant rows
    include_columns: Optional[List[str]] = None  # columns to SELECT from source
    rename_map: Dict[str, str] = field(default_factory=dict)  # src_col -> dest_col
    inject: Dict[str, Any] = field(default_factory=dict)  # dest_col -> value (e.g., "const:school_abc" or "{TENANT_ID}")
    defaults: Dict[str, Any] = field(default_factory=dict)  # dest_col -> fallback default when missing
    pre_row_hook: Optional[str] = None  # name of a function in transforms.py
    mode: str = "insert"  # "insert" or "upsert" (upsert = Postgres only)
    conflict_columns: Optional[List[str]] = None  # required for upsert


@dataclass
class MigrationConfig:
    tables: List[TableConfig]


# ------------------------------ Parsing & Utils ---------------------------- #

def load_yaml_config(path: str) -> MigrationConfig:
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    tables = []
    for t in raw.get("tables", []):
        tables.append(
            TableConfig(
                name=t["name"],
                source=t["source"],
                target=t["target"],
                pk=t.get("pk"),
                where=t.get("where"),
                include_columns=t.get("include_columns"),
                rename_map=t.get("rename_map", {}) or {},
                inject=t.get("inject", {}) or {},
                defaults=t.get("defaults", {}) or {},
                pre_row_hook=t.get("pre_row_hook"),
                mode=(t.get("mode") or "insert").lower(),
                conflict_columns=t.get("conflict_columns"),
            )
        )
    return MigrationConfig(tables=tables)


def load_transforms_module(module_path: Optional[str]):
    if not module_path:
        return None
    spec = importlib.util.spec_from_file_location("transforms", module_path)
    if spec and spec.loader:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    raise FileNotFoundError(f"Could not load transforms module at {module_path}")


def parse_schema_table(qualified: str) -> tuple[Optional[str], str]:
    parts = qualified.split(".")
    if len(parts) == 1:
        return None, parts[0]
    schema = ".".join(parts[:-1])
    table = parts[-1]
    return schema, table


# ------------------------------ Default Helpers ---------------------------- #

def _has_db_default(col: Column) -> bool:
    """True if the destination column has a server/default value."""
    return bool(col.default is not None or col.server_default is not None)

def _suggest_default_for(col: Column, tenant_id: Optional[str]) -> Any:
    """Heuristic default suggestion based on column name and type."""
    name = col.name.lower()

    # Opinionated short-circuits
    if name == "tenant_id" and tenant_id is not None:
        return tenant_id
    if name in ("created_at", "updated_at", "createdon", "updatedon"):
        return datetime.utcnow()
    if name in ("created_date", "updated_date"):
        return date.today()

    # Type-based
    t = getattr(col.type, "python_type", None)
    try:
        if t is str:
            return ""
        if t is int:
            return 0
        if t in (float, decimal.Decimal):
            return 0
        if t is bool:
            return False
        if t is datetime:
            return datetime.utcnow()
        if t is date:
            return date.today()
    except Exception:
        pass

    # JSON-ish
    if col.type.__class__.__name__.lower() in ("json", "jsonb"):
        return {}

    # UUID-ish heuristic
    if "uuid" in col.type.__class__.__name__.lower():
        return str(uuid.uuid4())

    # Generic safe fallback
    return ""

def _coerce_value_for_column(val: Any, col: Column) -> Any:
    """Coerce a provided string/default into the column's expected Python type."""
    if val is None:
        return None

    if isinstance(val, str):
        v = val.strip()
        # Magic tokens
        if v.upper() in ("NOW()", "CURRENT_TIMESTAMP"):
            return datetime.utcnow()
        if v.upper() == "TODAY()":
            return date.today()
        if v.upper() == "UUID4()":
            return str(uuid.uuid4())
        if v.upper() == "EMPTY":
            return ""
        if v.upper() == "ZERO":
            return 0
        if v.upper() in ("TRUE", "FALSE"):
            return v.upper() == "TRUE"
        if v.startswith("json:"):
            return json.loads(v.split(":", 1)[1])

    t = getattr(col.type, "python_type", None)
    try:
        if t is str:
            return str(val)
        if t is int:
            return int(val)
        if t is float:
            return float(val)
        if t is bool:
            if isinstance(val, str):
                return val.strip().lower() in ("1", "true", "t", "yes", "y")
            return bool(val)
        if t is datetime:
            if isinstance(val, datetime):
                return val
            return datetime.fromisoformat(str(val))
        if t is date:
            if isinstance(val, date):
                return val
            return date.fromisoformat(str(val))
    except Exception:
        return val
    return val


# ------------------------------ Core Migrator ------------------------------ #
class Migrator:
    def __init__(
        self,
        src_engine: Engine,
        dst_engine: Engine,
        tenant_id: Optional[str],
        transforms_module: Any = None,
        batch_size: int = 5000,
        dry_run: bool = False,
        interactive_defaults: bool = False,
    ):
        self.src_engine = src_engine
        self.dst_engine = dst_engine
        self.tenant_id = tenant_id
        self.transforms_module = transforms_module
        self.batch_size = batch_size
        self.dry_run = dry_run
        self.interactive_defaults = interactive_defaults

    def _reflect_table(self, engine: Engine, qualified: str) -> Table:
        schema, table = parse_schema_table(qualified)
        md = MetaData()
        return Table(table, md, autoload_with=engine, schema=schema)

    def _get_hook(self, name: Optional[str]):
        if not name or not self.transforms_module:
            return None
        fn = getattr(self.transforms_module, name, None)
        if callable(fn):
            return fn
        raise AttributeError(f"Transform hook '{name}' not found in transforms module")

    # ---- Preflight: find NOT NULL target columns that won't be populated ---- #
    def _preflight_defaults(self, cfg: TableConfig, src_table: Table, dst_table: Table) -> Dict[str, Any]:
        """
        Return a map of dest_col -> default value for required columns not satisfied by mapping/inject/defaults.
        Prompts the user when --interactive-defaults is on and not --dry-run; otherwise uses type-based suggestions.
        """
        provided_dest_cols: set[str] = set(cfg.inject.keys()) | set(cfg.defaults.keys())

        # Columns provided by source selection (projected + rename_map)
        if cfg.include_columns:
            for s in cfg.include_columns:
                provided_dest_cols.add(cfg.rename_map.get(s, s))
        else:
            for c in src_table.columns:
                provided_dest_cols.add(cfg.rename_map.get(c.name, c.name))

        needed: Dict[str, Any] = {}
        for col in dst_table.columns:
            # Consider only required columns with no DB default
            if col.nullable:
                continue
            if _has_db_default(col):
                continue
            # autoincrement / identity should not be supplied
            if getattr(col, "autoincrement", None):
                continue
            if col.name in provided_dest_cols:
                continue
            # We need a default suggestion
            needed[col.name] = _suggest_default_for(col, self.tenant_id)

        runtime_defaults: Dict[str, Any] = {}
        if needed:
            logging.warning("Table %s: required columns without data detected: %s", cfg.name, ", ".join(needed.keys()))
            if self.interactive_defaults and not self.dry_run:
                print(f"\n[INTERACTIVE] Provide defaults for required columns in target {cfg.target} (table {cfg.name}):")
                for colname, suggested in needed.items():
                    col = dst_table.c[colname]
                    prompt = f"  - {colname} ({col.type} NOT NULL) default [{suggested!r}]: "
                    try:
                        user_in = input(prompt)
                    except EOFError:
                        user_in = ""
                    value = suggested if (user_in.strip() == "") else user_in
                    runtime_defaults[colname] = _coerce_value_for_column(value, col)
            else:
                # Non-interactive: accept suggestions
                for k, v in needed.items():
                    runtime_defaults[k] = _coerce_value_for_column(v, dst_table.c[k])
                logging.warning("Table %s: using suggested defaults (non-interactive): %s", cfg.name, runtime_defaults)
        return runtime_defaults

    def migrate_table(self, cfg: TableConfig):
        logging.info("=== Migrating table: %s (src=%s -> dst=%s) ===", cfg.name, cfg.source, cfg.target)
        src_table = self._reflect_table(self.src_engine, cfg.source)
        dst_table = self._reflect_table(self.dst_engine, cfg.target)

        # Build base SELECT (drop missing source columns instead of crashing)
        columns = list(cfg.include_columns) if cfg.include_columns else None
        if columns:
            missing = [c for c in columns if c not in src_table.c.keys()]
            if missing:
                logging.warning("Table %s: dropping missing source columns from include_columns: %s", cfg.name, ", ".join(missing))
                columns = [c for c in columns if c in src_table.c.keys()]
            selectable_cols = [src_table.c[col] for col in columns] if columns else list(src_table.c)
        else:
            selectable_cols = list(src_table.c)

        where_clause = text(cfg.where) if cfg.where else None

        # Ordering — prefer explicit PK if provided and present
        order_col = None
        if cfg.pk and cfg.pk in src_table.c:
            order_col = src_table.c[cfg.pk]
        elif cfg.pk and cfg.pk not in src_table.c:
            logging.warning("Table %s: pk '%s' not found on source; proceeding without ORDER BY", cfg.name, cfg.pk)

        # Optional per-row transform hook
        hook = self._get_hook(cfg.pre_row_hook)

        # Preflight: compute runtime defaults to satisfy NOT NULLs
        runtime_defaults = self._preflight_defaults(cfg, src_table, dst_table)
        # Precedence: inject > per-row > cfg.defaults > runtime_defaults > DB default
        merged_defaults = {**runtime_defaults, **cfg.defaults}

        total_rows = 0
        offset = 0

        with self.src_engine.connect() as src_conn, self.dst_engine.begin() as dst_conn:
            while True:
                sel = src_table.select().with_only_columns(*selectable_cols)
                if where_clause is not None:
                    sel = sel.where(where_clause)
                if order_col is not None:
                    sel = sel.order_by(order_col)
                sel = sel.limit(self.batch_size).offset(offset)

                rows = src_conn.execute(sel).fetchall()
                if not rows:
                    break

                payload: List[Dict[str, Any]] = []
                for row in rows:
                    row_dict = dict(row._mapping)

                    # Apply hook if provided
                    if hook:
                        hook_ctx = {
                            "table": cfg.name,
                            "source": cfg.source,
                            "target": cfg.target,
                            "tenant_id": self.tenant_id,
                            "src_conn": src_conn,
                            "dst_conn": dst_conn,
                        }
                        row_dict = hook(row_dict, hook_ctx) or row_dict

                    # Apply renames
                    for src_col, dest_col in cfg.rename_map.items():
                        if src_col in row_dict:
                            row_dict[dest_col] = row_dict.pop(src_col)

                    # Inject constants (e.g., tenant_id)
                    for dest_col, value in cfg.inject.items():
                        if isinstance(value, str) and value == "{TENANT_ID}":
                            if self.tenant_id is None:
                                raise ValueError("TENANT_ID requested in mapping but --tenant-id not provided")
                            row_dict[dest_col] = self.tenant_id
                        elif isinstance(value, str) and value.startswith("const:"):
                            row_dict[dest_col] = value.split(":", 1)[1]
                        else:
                            row_dict[dest_col] = value

                    # Build final row honoring DB defaults and required fills
                    final_row: Dict[str, Any] = {}
                    for col in dst_table.columns:
                        v = row_dict.get(col.name, None)
                        if v is None:
                            # If DB has a server/default, omit so DB fills it
                            if _has_db_default(col):
                                continue
                            # else, try merged defaults or suggestions
                            if col.name in merged_defaults:
                                v = _coerce_value_for_column(merged_defaults[col.name], col)
                            elif not col.nullable:
                                # last-ditch suggestion (applies also in dry-run to preview)
                                v = _coerce_value_for_column(_suggest_default_for(col, self.tenant_id), col)
                        final_row[col.name] = v

                    payload.append(final_row)

                logging.info("Batch %s: prepared %s rows", (offset // self.batch_size) + 1, len(payload))

                if not self.dry_run:
                    self._write_batch(dst_conn, dst_table, payload, cfg)
                else:
                    logging.info("DRY-RUN: skipping write for %s rows", len(payload))

                total_rows += len(payload)
                offset += self.batch_size

        logging.info("Table '%s' done. Migrated rows: %s", cfg.name, total_rows)

    def _write_batch(self, conn: Connection, dst_table: Table, payload: List[Dict[str, Any]], cfg: TableConfig):
        if not payload:
            return

        try:
            if cfg.mode == "upsert" and conn.engine.dialect.name == "postgresql":
                if not pg_insert:
                    raise RuntimeError("PostgreSQL dialect not available for UPSERT")
                if not cfg.conflict_columns:
                    raise ValueError("UPSERT requires 'conflict_columns' in mapping for table %s" % cfg.name)

                stmt = pg_insert(dst_table).values(payload)
                update_cols = [c.name for c in dst_table.columns if c.name not in (cfg.conflict_columns or [])]
                stmt = stmt.on_conflict_do_update(
                    index_elements=cfg.conflict_columns,
                    set_={c: getattr(stmt.excluded, c) for c in update_cols},
                )
                conn.execute(stmt)
            else:
                # Plain INSERT (assumes target doesn't have conflicting keys for the batch)
                conn.execute(insert(dst_table), payload)
        except SQLAlchemyError as e:
            logging.exception("Write failed for table %s: %s", cfg.name, e)
            raise


# ------------------------------ CLI Entrypoint ----------------------------- #

def main():
    parser = argparse.ArgumentParser(description="Migrate data from legacy DB to SaaS DB (one table at a time)")
    parser.add_argument("--src", required=True, help="SQLAlchemy URL for SOURCE DB")
    parser.add_argument("--dst", required=True, help="SQLAlchemy URL for TARGET DB")
    parser.add_argument("--config", required=True, help="YAML mapping file path")
    parser.add_argument("--tenant-id", default=None, help="Tenant identifier to inject when mapping uses {TENANT_ID}")
    parser.add_argument("--transforms", default=None, help="Path to transforms.py with optional hooks")
    parser.add_argument("--tables", default=None, help="Comma-separated subset of table 'name' entries to migrate")
    parser.add_argument("--batch-size", type=int, default=5000, help="Batch size for SELECT/INSERT")
    parser.add_argument("--dry-run", action="store_true", help="Prepare rows but do not write to target")
    parser.add_argument("--interactive-defaults", action="store_true", help="Prompt for NOT NULL defaults when missing")
    parser.add_argument("--log-level", default="INFO", help="DEBUG, INFO, WARNING, ERROR")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)s | %(message)s",
    )

    cfg = load_yaml_config(args.config)
    transforms_module = load_transforms_module(args.transforms)

    src_engine = create_engine(args.src, pool_pre_ping=True, future=True)
    dst_engine = create_engine(args.dst, pool_pre_ping=True, future=True)

    migrator = Migrator(
        src_engine=src_engine,
        dst_engine=dst_engine,
        tenant_id=args.tenant_id,
        transforms_module=transforms_module,
        batch_size=args.batch_size,
        dry_run=args.dry_run,
        interactive_defaults=args.interactive_defaults,
    )

    # Filter tables if subset requested
    tables = cfg.tables
    if args.tables:
        wanted = set(x.strip() for x in args.tables.split(",") if x.strip())
        tables = [t for t in tables if t.name in wanted]
        if not tables:
            logging.error("No matching tables found for --tables=%s", args.tables)
            sys.exit(2)

    for tcfg in tables:
        migrator.migrate_table(tcfg)

    logging.info("All done.")


if __name__ == "__main__":
    main()
