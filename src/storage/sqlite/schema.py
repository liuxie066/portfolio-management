"""SQLite v1 primary schema DDL (12 tables + constraints + indexes).

This DDL strictly matches v7 §3.2 of the SQLite primary storage specification:
- Every primary key is explicitly NOT NULL with non-empty CHECK constraints.
- All financial numeric columns are stored as canonical Decimal TEXT.
- Original source timestamps and ``imported_at_utc`` are stored separately.
- ``cash_flow`` uses ``idx_cash_flow_manual_scope(account, flow_date, currency)``.
- ``effect_apply_receipts`` enforces partial uniqueness on
  ``(futu_posting_account, futu_posting_reference)``.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
import sqlite3
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = 2

SCHEMA_TABLES = (
    "schema_migrations",
    "db_meta",
    "accounts",
    "account_groups",
    "account_group_members",
    "holdings",
    "cash_flow",
    "nav_history",
    "holdings_snapshot",
    "transactions_archive",
    "holding_audit_log",
    "effect_apply_receipts",
)

# SQLite trim() only strips ASCII 0x20 by default; strip the full Unicode
# whitespace set matching Python str.strip() (tabs, newlines, control spaces,
# NBSP, ideographic/fullwidth space U+3000, etc.).
_SQLITE_WS_CHARS = (
    "char(9,10,11,12,13,28,29,30,31,32,133,160,5760,"
    "8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,"
    "8232,8233,8239,8287,12288)"
)


def _trim_ws(col: str) -> str:
    return f"trim({col}, {_SQLITE_WS_CHARS})"


V1_SCHEMA_DDL = f"""
-- 1. Schema 版本与库元数据（含单调写序号 write_seq）
CREATE TABLE IF NOT EXISTS schema_migrations (
    version         INTEGER PRIMARY KEY NOT NULL,
    migration_id    TEXT NOT NULL UNIQUE CHECK(length({_trim_ws('migration_id')}) > 0),
    description     TEXT NOT NULL,
    checksum        TEXT NOT NULL,
    applied_at_utc  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS db_meta (
    key             TEXT PRIMARY KEY NOT NULL CHECK(length({_trim_ws('key')}) > 0),
    value           TEXT NOT NULL,
    updated_at_utc  TEXT NOT NULL
);

-- 2. 产品化账户注册表（独立账户元信息 + 双轨新鲜度）
CREATE TABLE IF NOT EXISTS accounts (
    account_id              TEXT PRIMARY KEY NOT NULL
                            CHECK(length({_trim_ws('account_id')}) BETWEEN 1 AND 64),
    display_name            TEXT NOT NULL CHECK(length({_trim_ws('display_name')}) > 0),
    account_kind            TEXT NOT NULL DEFAULT 'standard'
                            CHECK(account_kind IN ('standard', 'broker_synced', 'manual', 'archived')),
    base_currency           TEXT NOT NULL DEFAULT 'CNY'
                            CHECK(length({_trim_ws('base_currency')}) BETWEEN 3 AND 5),
    sync_mode               TEXT NOT NULL DEFAULT 'manual'
                            CHECK(sync_mode IN ('futu_opend', 'manual', 'hybrid')),
    nav_enabled             INTEGER NOT NULL DEFAULT 1 CHECK(nav_enabled IN (0, 1)),
    start_year              INTEGER CHECK(start_year IS NULL OR (start_year >= 1990 AND start_year <= 2100)),
    online_sync_at_utc      TEXT,
    manual_snapshot_at_utc  TEXT,
    status                  TEXT NOT NULL DEFAULT 'active'
                            CHECK(status IN ('active', 'archived')),
    notes                   TEXT,
    created_at_utc          TEXT NOT NULL,
    updated_at_utc          TEXT NOT NULL
);

-- 3. 轻量合并账簿（纯关系映射，绝不复制持仓数据）
CREATE TABLE IF NOT EXISTS account_groups (
    group_id        TEXT PRIMARY KEY NOT NULL CHECK(length({_trim_ws('group_id')}) BETWEEN 1 AND 64),
    name            TEXT NOT NULL UNIQUE CHECK(length({_trim_ws('name')}) > 0),
    description     TEXT,
    display_order   INTEGER NOT NULL DEFAULT 0,
    archived        INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0, 1)),
    created_at_utc  TEXT NOT NULL,
    updated_at_utc  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_group_members (
    group_id        TEXT NOT NULL REFERENCES account_groups(group_id) ON DELETE CASCADE,
    account_id      TEXT NOT NULL REFERENCES accounts(account_id) ON DELETE RESTRICT,
    added_at_utc    TEXT NOT NULL,
    PRIMARY KEY (group_id, account_id)
);
CREATE INDEX IF NOT EXISTS idx_account_group_members_account
    ON account_group_members(account_id);

-- 4. 核心表 #1：holdings（当前持仓与现金快照）
CREATE TABLE IF NOT EXISTS holdings (
    record_id               TEXT PRIMARY KEY NOT NULL
                            CHECK(length({_trim_ws('record_id')}) BETWEEN 1 AND 128),
    account                 TEXT NOT NULL REFERENCES accounts(account_id) ON DELETE RESTRICT,
    broker                  TEXT NOT NULL CHECK(length({_trim_ws('broker')}) > 0),
    asset_id                TEXT NOT NULL CHECK(length({_trim_ws('asset_id')}) > 0),
    asset_name              TEXT NOT NULL CHECK(length({_trim_ws('asset_name')}) > 0),
    asset_type              TEXT NOT NULL CHECK(length({_trim_ws('asset_type')}) > 0),
    quantity                TEXT NOT NULL CHECK(length({_trim_ws('quantity')}) > 0),
    avg_cost                TEXT,
    contract_multiplier     INTEGER CHECK(contract_multiplier IS NULL OR contract_multiplier > 0),
    currency                TEXT NOT NULL CHECK(length({_trim_ws('currency')}) BETWEEN 3 AND 5),
    asset_class             TEXT,
    industry                TEXT,
    tag_json                TEXT NOT NULL DEFAULT '[]',
    data_source             TEXT NOT NULL DEFAULT 'manual'
                            CHECK(data_source IN ('futu_sync', 'manual', 'cash_flow_effect', 'feishu_import', 'repair')),
    online_sync_at_utc      TEXT,
    manual_snapshot_at_utc  TEXT,
    snapshot_as_of          TEXT,
    source_snapshot_id      TEXT,
    row_version             INTEGER NOT NULL DEFAULT 1 CHECK(row_version >= 1),
    legacy_created_at       TEXT,
    legacy_updated_at       TEXT,
    created_at_utc          TEXT NOT NULL,
    updated_at_utc          TEXT NOT NULL,
    imported_at_utc         TEXT,
    UNIQUE(account, broker, asset_id)
);
CREATE INDEX IF NOT EXISTS idx_holdings_account_broker ON holdings(account, broker);
CREATE INDEX IF NOT EXISTS idx_holdings_account_type   ON holdings(account, asset_type);
CREATE INDEX IF NOT EXISTS idx_holdings_asset_id       ON holdings(asset_id);

-- 5. 核心表 #2：cash_flow（外部出入金事实；兼容合法待补行 + 请求摘要绑定 + 全候选查重索引）
CREATE TABLE IF NOT EXISTS cash_flow (
    record_id               TEXT PRIMARY KEY NOT NULL
                            CHECK(length({_trim_ws('record_id')}) BETWEEN 1 AND 128),
    flow_date               TEXT NOT NULL CHECK(length(flow_date) = 10),
    account                 TEXT NOT NULL REFERENCES accounts(account_id) ON DELETE RESTRICT,
    broker                  TEXT NOT NULL CHECK(length({_trim_ws('broker')}) > 0),
    amount                  TEXT NOT NULL CHECK(length({_trim_ws('amount')}) > 0),
    currency                TEXT NOT NULL CHECK(currency IN ('CNY', 'USD', 'HKD')),
    flow_type               TEXT CHECK(flow_type IS NULL OR flow_type IN ('DEPOSIT', 'WITHDRAW')),
    exchange_rate           TEXT,
    cny_amount              TEXT,
    dedup_key               TEXT UNIQUE,
    source                  TEXT,
    remark                  TEXT,
    client_request_id       TEXT UNIQUE,
    request_digest          TEXT,
    source_updated_at       TEXT,
    created_at_utc          TEXT NOT NULL,
    updated_at_utc          TEXT NOT NULL,
    imported_at_utc         TEXT,
    CHECK(client_request_id IS NULL OR (request_digest IS NOT NULL AND length(request_digest) = 64))
);
CREATE INDEX IF NOT EXISTS idx_cash_flow_account_date   ON cash_flow(account, flow_date);
CREATE INDEX IF NOT EXISTS idx_cash_flow_account_broker ON cash_flow(account, broker);
CREATE INDEX IF NOT EXISTS idx_cash_flow_manual_scope
    ON cash_flow(account, flow_date, currency);

-- 6. 核心表 #3：nav_history（分账户独立日净值事实）
CREATE TABLE IF NOT EXISTS nav_history (
    record_id           TEXT PRIMARY KEY NOT NULL
                        CHECK(length({_trim_ws('record_id')}) BETWEEN 1 AND 128),
    account             TEXT NOT NULL REFERENCES accounts(account_id) ON DELETE RESTRICT,
    date                TEXT NOT NULL CHECK(length(date) = 10),
    total_value         TEXT NOT NULL CHECK(length({_trim_ws('total_value')}) > 0),
    shares              TEXT NOT NULL CHECK(length({_trim_ws('shares')}) > 0),
    nav                 TEXT NOT NULL CHECK(length({_trim_ws('nav')}) > 0),
    cash_value          TEXT,
    stock_value         TEXT,
    fund_value          TEXT,
    cn_stock_value      TEXT,
    us_stock_value      TEXT,
    hk_stock_value      TEXT,
    stock_weight        TEXT,
    cash_weight         TEXT,
    cash_flow           TEXT,
    share_change        TEXT,
    mtd_nav_change      TEXT,
    ytd_nav_change      TEXT,
    pnl                 TEXT,
    mtd_pnl             TEXT,
    ytd_pnl             TEXT,
    details_json        TEXT,
    source_updated_at   TEXT,
    created_at_utc      TEXT NOT NULL,
    updated_at_utc      TEXT NOT NULL,
    imported_at_utc     TEXT,
    UNIQUE(account, date)
);
CREATE INDEX IF NOT EXISTS idx_nav_history_account_date_desc ON nav_history(account, date DESC);

-- 7. 核心表 #4：holdings_snapshot（按 NAV 日期封存的可审计持仓快照）
CREATE TABLE IF NOT EXISTS holdings_snapshot (
    record_id           TEXT PRIMARY KEY NOT NULL
                        CHECK(length({_trim_ws('record_id')}) BETWEEN 1 AND 128),
    as_of               TEXT NOT NULL CHECK(length(as_of) = 10),
    account             TEXT NOT NULL REFERENCES accounts(account_id) ON DELETE RESTRICT,
    asset_id            TEXT NOT NULL CHECK(length({_trim_ws('asset_id')}) > 0),
    broker              TEXT NOT NULL CHECK(length({_trim_ws('broker')}) > 0),
    quantity            TEXT NOT NULL CHECK(length({_trim_ws('quantity')}) > 0),
    currency            TEXT NOT NULL CHECK(length({_trim_ws('currency')}) BETWEEN 3 AND 5),
    price               TEXT NOT NULL CHECK(length({_trim_ws('price')}) > 0),
    cny_price           TEXT NOT NULL CHECK(length({_trim_ws('cny_price')}) > 0),
    market_value_cny    TEXT NOT NULL CHECK(length({_trim_ws('market_value_cny')}) > 0),
    dedup_key           TEXT NOT NULL UNIQUE CHECK(length({_trim_ws('dedup_key')}) > 0),
    asset_name          TEXT,
    avg_cost            TEXT,
    contract_multiplier INTEGER CHECK(contract_multiplier IS NULL OR contract_multiplier > 0),
    source              TEXT,
    remark              TEXT,
    created_at_utc      TEXT NOT NULL,
    imported_at_utc     TEXT,
    UNIQUE(as_of, account, asset_id, broker)
);
CREATE INDEX IF NOT EXISTS idx_holdings_snapshot_account_asof ON holdings_snapshot(account, as_of);

-- 8. 可选历史只读归档表（不参与日净值计算）
CREATE TABLE IF NOT EXISTS transactions_archive (
    record_id       TEXT PRIMARY KEY NOT NULL CHECK(length({_trim_ws('record_id')}) BETWEEN 1 AND 128),
    request_id      TEXT NOT NULL CHECK(length({_trim_ws('request_id')}) > 0),
    dedup_key       TEXT NOT NULL UNIQUE CHECK(length({_trim_ws('dedup_key')}) > 0),
    tx_date         TEXT NOT NULL CHECK(length(tx_date) = 10),
    tx_type         TEXT NOT NULL CHECK(length({_trim_ws('tx_type')}) > 0),
    asset_id        TEXT NOT NULL CHECK(length({_trim_ws('asset_id')}) > 0),
    account         TEXT NOT NULL CHECK(length({_trim_ws('account')}) > 0),
    quantity        TEXT NOT NULL,
    price           TEXT NOT NULL,
    currency        TEXT NOT NULL,
    asset_name      TEXT,
    asset_type      TEXT,
    market          TEXT,
    amount          TEXT,
    fee             TEXT,
    remark          TEXT,
    UNIQUE(account, request_id)
);
CREATE INDEX IF NOT EXISTS idx_tx_archive_account_date ON transactions_archive(account, tx_date);

-- 9. 轻量审计日志（记录人工快照修订与管理操作；不充当逐笔交易账本）
CREATE TABLE IF NOT EXISTS holding_audit_log (
    audit_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type     TEXT NOT NULL CHECK(entity_type IN ('holding', 'cash_flow', 'account', 'account_group')),
    record_id       TEXT NOT NULL,
    account         TEXT,
    action          TEXT NOT NULL,
    actor           TEXT NOT NULL,
    before_json     TEXT,
    after_json      TEXT,
    reason          TEXT,
    created_at_utc  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_holding_audit_entity  ON holding_audit_log(entity_type, record_id, audit_id DESC);
CREATE INDEX IF NOT EXISTS idx_holding_audit_account ON holding_audit_log(account, created_at_utc DESC);

-- 10. 主库侧 Effect 应用恢复凭证（与 CASH 持仓更新同事务写入，并兜底约束富途凭证唯一占用）
CREATE TABLE IF NOT EXISTS effect_apply_receipts (
    effect_id               TEXT PRIMARY KEY NOT NULL CHECK(length({_trim_ws('effect_id')}) > 0),
    effect_version          INTEGER NOT NULL CHECK(effect_version >= 1),
    preview_hash            TEXT NOT NULL CHECK(length(preview_hash) = 64),
    targets_applied_json    TEXT NOT NULL,
    futu_posting_account    TEXT,
    futu_posting_reference  TEXT,
    applied_at_utc          TEXT NOT NULL,
    CHECK(
        (futu_posting_account IS NULL AND futu_posting_reference IS NULL)
        OR (
            futu_posting_account IS NOT NULL
            AND futu_posting_reference IS NOT NULL
            AND length({_trim_ws('futu_posting_account')}) > 0
            AND length({_trim_ws('futu_posting_reference')}) > 0
        )
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_effect_apply_receipts_futu_posting
    ON effect_apply_receipts(futu_posting_account, futu_posting_reference)
    WHERE futu_posting_reference IS NOT NULL;
""".strip()


_NUMERIC_DEFAULT_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")


def sqlite_type_affinity(col_type: Any) -> str:
    """Determine SQLite column type affinity per SQLite Datatypes §3.1."""
    upper = str(col_type or "").strip().upper()
    if "INT" in upper:
        return "INTEGER"
    if any(tok in upper for tok in ("CHAR", "CLOB", "TEXT")):
        return "TEXT"
    if not upper or "BLOB" in upper:
        return "BLOB"
    if any(tok in upper for tok in ("REAL", "FLOA", "DOUB")):
        return "REAL"
    return "NUMERIC"


def _strip_balanced_outer_parens(expr: str) -> str:
    text = expr.strip()
    while len(text) >= 2 and text[0] == "(" and text[-1] == ")":
        depth = 0
        in_quote: str | None = None
        closes_at_end = True
        idx = 0
        length = len(text)
        while idx < length:
            ch = text[idx]
            if in_quote is not None:
                if ch == in_quote:
                    if idx + 1 < length and text[idx + 1] == in_quote:
                        idx += 2
                        continue
                    in_quote = None
            elif ch in ("'", '"'):
                in_quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < length - 1:
                    closes_at_end = False
                    break
            idx += 1
        if not closes_at_end or depth != 0 or in_quote is not None:
            break
        text = text[1:-1].strip()
    return text


def _parse_sql_quoted_literal(text: str) -> str | None:
    if len(text) < 2 or text[0] not in ("'", '"') or text[-1] != text[0]:
        return None
    quote = text[0]
    inner = text[1:-1]
    out: list[str] = []
    idx = 0
    length = len(inner)
    while idx < length:
        ch = inner[idx]
        if ch == quote:
            if idx + 1 < length and inner[idx + 1] == quote:
                out.append(quote)
                idx += 2
                continue
            return None
        out.append(ch)
        idx += 1
    return "".join(out)


def normalize_sqlite_default(dflt_value: Any, col_type: str = "") -> Any:
    """Canonicalize a SQLite PRAGMA table_info dflt_value expression."""
    if dflt_value is None:
        return None
    text = _strip_balanced_outer_parens(str(dflt_value))
    if not text or text.upper() == "NULL":
        return None
    affinity = sqlite_type_affinity(col_type)
    is_numeric_affinity = affinity in {"INTEGER", "REAL", "NUMERIC"}
    is_text_affinity = affinity == "TEXT"

    quoted = _parse_sql_quoted_literal(text)
    if quoted is not None:
        stripped_quoted = quoted.strip()
        if is_numeric_affinity and _NUMERIC_DEFAULT_RE.fullmatch(stripped_quoted):
            try:
                dec = Decimal(stripped_quoted)
                if dec.is_finite():
                    return ("num", Decimal("0") if dec == 0 else dec.normalize())
            except InvalidOperation:
                pass
        return ("text", quoted)

    if _NUMERIC_DEFAULT_RE.fullmatch(text):
        try:
            dec = Decimal(text)
            if dec.is_finite():
                norm = Decimal("0") if dec == 0 else dec.normalize()
                if is_text_affinity:
                    return ("text", format(norm, "f"))
                return ("num", norm)
        except InvalidOperation:
            pass

    return ("expr", re.sub(r"\s+", " ", text).strip().lower())


def extract_sqlite_index_where_clause(sql: str) -> str:
    """Extract and canonicalize the full WHERE predicate of a CREATE INDEX statement."""
    cleaned = re.sub(r"--[^\n]*", " ", sql or "")
    depth = 0
    close_pos = -1
    for idx, ch in enumerate(cleaned):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                close_pos = idx
                break
    if close_pos < 0:
        return ""
    tail = cleaned[close_pos + 1 :].strip().rstrip(";").strip()
    if not tail:
        return ""
    match = re.match(r"(?is)^where\s+(.+)$", tail)
    if not match:
        return re.sub(r"\s+", " ", tail).strip().lower()
    expr = match.group(1).strip()
    expr = re.sub(r'["`\[](\w+)["`\]]', r"\1", expr)
    expr = re.sub(r"\s+", " ", expr).strip().lower()
    expr = re.sub(r"\s*\(\s*", "(", expr)
    expr = re.sub(r"\s*\)\s*", ")", expr)
    return expr


def _quote_sqlite_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _normalize_explain_collation(p4: Any) -> str:
    """Normalize SQLite EXPLAIN Eq p4 collation token (e.g. 'NOCASE-8' -> 'NOCASE')."""
    if p4 is None:
        return "BINARY"
    text = str(p4).strip()
    if text.lower().startswith("collseq(") and text.endswith(")"):
        text = text[8:-1].strip()
    text = re.sub(r"-(8|16le|16be)$", "", text, flags=re.IGNORECASE)
    return text.upper() or "BINARY"


def _sqlite_column_collation(
    conn: sqlite3.Connection,
    table_name: str,
    col_name: str,
) -> str:
    """Inspect SQLite's actual equality collation for a table column (read-only).

    ``PRAGMA table_info`` omits column-level ``COLLATE`` declarations, and a
    table can declare a column ``COLLATE NOCASE`` while overriding its primary
    key index with ``COLLATE BINARY``. Querying SQLite's own ``EXPLAIN`` plan
    for ``SELECT "col" = ? FROM "tbl"`` reveals the exact collation sequence
    used by ``WHERE col = ?`` predicates and ``UPDATE`` statements.
    """
    qtbl = _quote_sqlite_ident(table_name)
    qcol = _quote_sqlite_ident(col_name)
    rows = conn.execute(f"EXPLAIN SELECT {qcol} = ? FROM {qtbl}", ("",)).fetchall()
    eq_p4 = [row[5] for row in rows if row[1] == "Eq"]
    if len(eq_p4) != 1:
        raise RuntimeError(
            f"unable to determine column collation for {table_name}.{col_name}: "
            f"expected 1 Eq opcode, found {len(eq_p4)}"
        )
    return _normalize_explain_collation(eq_p4[0])


def snapshot_sqlite_schema(conn: sqlite3.Connection) -> dict[str, Any]:
    """Capture canonical table columns (including type affinity, constraints, defaults, collations), uniques, and indexes."""
    tables: dict[str, frozenset[str]] = {}
    table_columns: dict[str, dict[str, dict[str, Any]]] = {}
    table_uniques: dict[str, frozenset[tuple[tuple[str, str], ...]]] = {}
    for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall():
        tbl = str(row[0])
        escaped = tbl.replace("'", "''")
        col_rows = conn.execute(f"PRAGMA table_info('{escaped}')").fetchall()
        tables[tbl] = frozenset(str(col[1]) for col in col_rows)
        table_columns[tbl] = {
            str(col[1]): {
                "affinity": sqlite_type_affinity(col[2]),
                "notnull": bool(int(col[3])),
                "default": normalize_sqlite_default(col[4], str(col[2] or "")),
                "pk": int(col[5]),
                "collation": _sqlite_column_collation(conn, tbl, str(col[1])),
            }
            for col in col_rows
        }
        uniques: set[tuple[tuple[str, str], ...]] = set()
        for idx in conn.execute(f"PRAGMA index_list('{escaped}')").fetchall():
            if int(idx[2]) == 1 and int(idx[4]) == 0:
                idx_name = str(idx[1]).replace("'", "''")
                cols = tuple(
                    (str(col[2]), str(col[4] or "BINARY").upper())
                    for col in conn.execute(f"PRAGMA index_xinfo('{idx_name}')").fetchall()
                    if int(col[5]) == 1
                )
                if cols:
                    uniques.add(cols)
        table_uniques[tbl] = frozenset(uniques)

    indexes: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
    ).fetchall():
        idx_name = str(row[0])
        tbl_name = str(row[1])
        sql_text = str(row[2] or "")
        escaped_tbl = tbl_name.replace("'", "''")
        escaped_idx = idx_name.replace("'", "''")
        meta = next(
            (
                item
                for item in conn.execute(f"PRAGMA index_list('{escaped_tbl}')").fetchall()
                if str(item[1]) == idx_name
            ),
            None,
        )
        cols = tuple(
            (str(col[2]), int(col[3]), str(col[4] or "BINARY").upper())
            for col in conn.execute(f"PRAGMA index_xinfo('{escaped_idx}')").fetchall()
            if int(col[5]) == 1
        )
        indexes[idx_name] = {
            "tbl_name": tbl_name,
            "unique": bool(int(meta[2])) if meta is not None else False,
            "partial": bool(int(meta[4])) if meta is not None else False,
            "columns": cols,
            "where": extract_sqlite_index_where_clause(sql_text),
        }
    return {
        "tables": tables,
        "table_columns": table_columns,
        "table_uniques": table_uniques,
        "indexes": indexes,
    }


def verify_sqlite_schema_matches(
    actual: Mapping[str, Any],
    expected: Mapping[str, Any],
    *,
    label: str,
    required_tables: Iterable[str] | None = None,
    required_indexes: Iterable[str] | None = None,
) -> None:
    """Verify actual SQLite schema matches expected tables, column affinities/constraints/defaults, uniques, and indexes."""
    expected_table_names = set(expected["tables"])
    if required_tables is not None:
        expected_table_names |= set(required_tables)
    missing_tables = sorted(expected_table_names - set(actual["tables"]))
    if missing_tables:
        raise RuntimeError(f"{label} missing required tables: {missing_tables}")

    for tbl_name, expected_cols in sorted(expected["tables"].items()):
        actual_cols = actual["tables"].get(tbl_name, frozenset())
        missing_cols = sorted(expected_cols - actual_cols)
        if missing_cols:
            raise RuntimeError(
                f"{label} table {tbl_name} missing required columns: {missing_cols}"
            )
        exp_col_specs = expected["table_columns"][tbl_name]
        act_col_specs = actual["table_columns"].get(tbl_name, {})
        for col_name, exp_col in sorted(exp_col_specs.items()):
            act_col = act_col_specs[col_name]
            if act_col["pk"] != exp_col["pk"]:
                raise RuntimeError(
                    f"{label} table {tbl_name}.{col_name} primary key mismatch: "
                    f"expected_pk={exp_col['pk']}, actual_pk={act_col['pk']}"
                )
            if act_col["affinity"] != exp_col["affinity"]:
                raise RuntimeError(
                    f"{label} table {tbl_name}.{col_name} column type affinity mismatch: "
                    f"expected={exp_col['affinity']!r}, actual={act_col['affinity']!r}"
                )
            if exp_col["pk"] > 0:
                if exp_col["notnull"] and not act_col["notnull"]:
                    raise RuntimeError(
                        f"{label} table {tbl_name}.{col_name} NOT NULL mismatch: "
                        f"expected={exp_col['notnull']}, actual={act_col['notnull']}"
                    )
            elif act_col["notnull"] != exp_col["notnull"]:
                raise RuntimeError(
                    f"{label} table {tbl_name}.{col_name} NOT NULL mismatch: "
                    f"expected={exp_col['notnull']}, actual={act_col['notnull']}"
                )
            if act_col["default"] != exp_col["default"]:
                raise RuntimeError(
                    f"{label} table {tbl_name}.{col_name} default mismatch: "
                    f"expected={exp_col['default']!r}, actual={act_col['default']!r}"
                )
        for extra_col_name in sorted(set(act_col_specs) - set(exp_col_specs)):
            extra_col = act_col_specs[extra_col_name]
            if extra_col["notnull"] and extra_col["default"] is None:
                raise RuntimeError(
                    f"{label} table {tbl_name} has unexpected NOT NULL column without default: "
                    f"{extra_col_name}"
                )
        expected_uniques = expected["table_uniques"].get(tbl_name, frozenset())
        actual_uniques = actual["table_uniques"].get(tbl_name, frozenset())
        missing_uniques = sorted(expected_uniques - actual_uniques)
        if missing_uniques:
            raise RuntimeError(
                f"{label} table {tbl_name} missing required UNIQUE constraints: {missing_uniques}"
            )
        unexpected_uniques = sorted(actual_uniques - expected_uniques)
        if unexpected_uniques:
            raise RuntimeError(
                f"{label} table {tbl_name} has unexpected UNIQUE constraints: {unexpected_uniques}"
            )
        for col_name, exp_col in sorted(exp_col_specs.items()):
            act_col = act_col_specs[col_name]
            if act_col["collation"] != exp_col["collation"]:
                raise RuntimeError(
                    f"{label} table {tbl_name}.{col_name} column collation mismatch: "
                    f"expected={exp_col['collation']!r}, actual={act_col['collation']!r}"
                )

    expected_index_names = set(expected["indexes"])
    if required_indexes is not None:
        expected_index_names |= set(required_indexes)
    missing_indexes = sorted(expected_index_names - set(actual["indexes"]))
    if missing_indexes:
        raise RuntimeError(f"{label} missing required indexes: {missing_indexes}")

    for idx_name, exp_spec in sorted(expected["indexes"].items()):
        act_spec = actual["indexes"][idx_name]
        if (
            act_spec["tbl_name"] != exp_spec["tbl_name"]
            or act_spec["unique"] != exp_spec["unique"]
            or act_spec["partial"] != exp_spec["partial"]
            or act_spec["where"] != exp_spec["where"]
            or act_spec["columns"] != exp_spec["columns"]
        ):
            raise RuntimeError(
                f"{label} index {idx_name} definition mismatch: "
                f"expected={exp_spec}, actual={act_spec}"
            )
    for idx_name, act_spec in sorted(actual["indexes"].items()):
        if (
            act_spec["unique"]
            and act_spec["partial"]
            and act_spec["tbl_name"] in expected["tables"]
            and idx_name not in expected["indexes"]
        ):
            raise RuntimeError(
                f"{label} table {act_spec['tbl_name']} has unexpected partial UNIQUE index: {idx_name}"
            )


V2_SCHEMA_MIGRATION_DDL = """
ALTER TABLE holdings ADD COLUMN legacy_created_at_raw_json TEXT;
ALTER TABLE holdings ADD COLUMN legacy_updated_at_raw_json TEXT;
ALTER TABLE cash_flow ADD COLUMN source_updated_at_raw_json TEXT;
ALTER TABLE nav_history ADD COLUMN source_updated_at_raw_json TEXT;
"""
