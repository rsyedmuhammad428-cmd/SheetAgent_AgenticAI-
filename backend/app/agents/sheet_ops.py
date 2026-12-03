"""
Deterministic spreadsheet operations on list[dict] rows.

The LLM router turns a user's instruction into a list of `SheetOp`s; this
module applies them exactly (no LLM involved), so edits are reproducible and
cannot hallucinate data. It also computes analyses (sum/avg/group-by...) and a
compact data profile used as LLM context.

Formulas use a small safe expression language, evaluated with an AST walker
(never `eval`):
    [Math] + [Physics]                 column refs in square brackets
    ROUND([Total] / 3, 1)              IF, AND, OR, NOT, ROUND, ABS, MIN, MAX,
    IF([Score] >= 50, "Pass", "Fail")  SUM, AVERAGE, LEN, UPPER, LOWER, CONCAT
Excel-style `=`, `<>` and a leading `=` are accepted.
"""
from __future__ import annotations

import ast
import logging
import math
import re
import statistics
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.utils.data import coerce, columns_of

logger = logging.getLogger(__name__)

OpName = Literal[
    "add_column", "remove_columns", "rename_column", "reorder_columns",
    "add_rows", "remove_rows", "update_cells", "sort", "filter",
    "remove_duplicates", "add_total_row", "add_average_row", "remove_summary_rows",
    "set_title", "set_theme", "set_chart",
]

CondOp = Literal[
    "==", "!=", ">", ">=", "<", "<=", "contains", "not_contains",
    "startswith", "endswith", "is_empty", "not_empty", "in", "not_in",
]


_COND_SYNONYMS = {
    "=": "==", "eq": "==", "equals": "==", "is": "==", "equal": "==",
    "<>": "!=", "ne": "!=", "not_equals": "!=", "is_not": "!=",
    "gt": ">", "greater_than": ">", "gte": ">=", "ge": ">=",
    "lt": "<", "less_than": "<", "lte": "<=", "le": "<=",
    "like": "contains", "includes": "contains", "starts_with": "startswith",
    "ends_with": "endswith", "empty": "is_empty", "is_null": "is_empty",
    "not_null": "not_empty", "not_in_list": "not_in",
}


class Condition(BaseModel):
    model_config = ConfigDict(extra="ignore")
    column: str
    op: CondOp = "=="
    value: Any = None

    @field_validator("op", mode="before")
    @classmethod
    def _op(cls, v):
        if v is None:
            return "=="
        v = str(v).strip().lower()
        return _COND_SYNONYMS.get(v, v)


class SheetOp(BaseModel):
    """One edit. Only the fields relevant to `op` are used."""
    model_config = ConfigDict(extra="ignore")

    op: OpName
    column: Optional[str] = None            # target column
    columns: Optional[list[str]] = None     # remove / reorder / dedupe subset / sort keys
    new_name: Optional[str] = None          # rename
    expression: Optional[str] = None        # add_column / update_cells formula
    value: Any = None                       # constant for add_column / update_cells
    rows: Optional[list[dict]] = None       # add_rows
    position: Optional[int] = None          # add_column: 1-based insert position
    where: Optional[list[Condition]] = None  # row selector (AND)
    row_numbers: Optional[list[int]] = None  # 1-based row selector
    ascending: bool = True
    title: Optional[str] = None
    theme: Optional[str] = None
    chart_type: Optional[str] = None

    @field_validator("ascending", mode="before")
    @classmethod
    def _ascending(cls, v):
        if v is None:
            return True
        if isinstance(v, str):
            return v.strip().lower() not in ("false", "desc", "descending", "no", "0")
        return v

    @field_validator("columns", mode="before")
    @classmethod
    def _columns(cls, v):
        return [v] if isinstance(v, str) else v


class AnalysisSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")
    func: Literal["sum", "average", "mean", "min", "max", "count", "median",
                  "std", "count_distinct", "top", "bottom", "describe"] = "describe"
    column: Optional[str] = None
    group_by: Optional[str] = None
    where: Optional[list[Condition]] = None
    n: int = Field(default=5, ge=1, le=100)

    @field_validator("func", mode="before")
    @classmethod
    def _func(cls, v):
        v = str(v or "describe").strip().lower()
        return {"avg": "average", "total": "sum", "highest": "top", "lowest": "bottom",
                "maximum": "max", "minimum": "min", "distinct": "count_distinct",
                "unique": "count_distinct", "stdev": "std", "summary": "describe"}.get(v, v)

    @field_validator("n", mode="before")
    @classmethod
    def _n(cls, v):
        try:
            return min(100, max(1, int(v)))
        except (TypeError, ValueError):
            return 5


class OpError(ValueError):
    """An operation could not be applied (bad column, bad formula...)."""


# ═══════════════════════════════════════════════════════════════════════════
#  Column resolution & conditions
# ═══════════════════════════════════════════════════════════════════════════

def _norm(name: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(name)).lower()


def resolve_column(name: Optional[str], columns: list[str]) -> str:
    if not name:
        raise OpError("A column name is required.")
    if name in columns:
        return name
    target = _norm(name)
    for c in columns:
        if _norm(c) == target:
            return c
    matches = [c for c in columns if target and target in _norm(c)]
    if len(matches) == 1:
        return matches[0]
    raise OpError(f"Column '{name}' not found. Available columns: {', '.join(columns)}")


def _is_empty(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip()) or (
        isinstance(v, float) and math.isnan(v))


def _cmp_values(a: Any, b: Any) -> tuple[Any, Any]:
    """Compare numbers as numbers and everything else case-insensitively."""
    ca, cb = coerce(a) if isinstance(a, str) else a, coerce(b) if isinstance(b, str) else b
    if isinstance(ca, (int, float)) and isinstance(cb, (int, float)) and not isinstance(ca, bool):
        return ca, cb
    return str(a if a is not None else "").strip().lower(), str(b if b is not None else "").strip().lower()


def _matches(row: dict, cond: Condition, columns: list[str]) -> bool:
    col = resolve_column(cond.column, columns)
    v = row.get(col)
    op = cond.op
    if op == "is_empty":
        return _is_empty(v)
    if op == "not_empty":
        return not _is_empty(v)
    if op in ("in", "not_in"):
        options = cond.value if isinstance(cond.value, list) else [cond.value]
        hit = any(_cmp_values(v, o)[0] == _cmp_values(v, o)[1] for o in options)
        return hit if op == "in" else not hit
    sv, cv = str(v if v is not None else "").lower(), str(cond.value if cond.value is not None else "").lower()
    if op == "contains":
        return cv in sv
    if op == "not_contains":
        return cv not in sv
    if op == "startswith":
        return sv.startswith(cv)
    if op == "endswith":
        return sv.endswith(cv)
    a, b = _cmp_values(v, cond.value)
    try:
        return {
            "==": a == b, "!=": a != b, ">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b,
        }[op]
    except TypeError:  # number vs text
        return False


def _select(rows: list[dict], op: SheetOp, columns: list[str]) -> list[int]:
    """Indices of rows chosen by row_numbers and/or where (AND)."""
    idx = list(range(len(rows)))
    if op.row_numbers:
        wanted = {n - 1 for n in op.row_numbers}
        bad = [n for n in op.row_numbers if n < 1 or n > len(rows)]
        if bad:
            raise OpError(f"Row number(s) {bad} out of range (1-{len(rows)}).")
        idx = [i for i in idx if i in wanted]
    if op.where:
        idx = [i for i in idx if all(_matches(rows[i], c, columns) for c in op.where)]
    return idx


# ═══════════════════════════════════════════════════════════════════════════
#  Safe expression evaluator
# ═══════════════════════════════════════════════════════════════════════════

def _num(v: Any) -> float:
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return v
    c = coerce(v) if isinstance(v, str) else v
    if isinstance(c, (int, float)):
        return c
    if _is_empty(v):
        return 0
    raise OpError(f"'{v}' is not a number")


def _flat(args) -> list:
    out = []
    for a in args:
        out.extend(a if isinstance(a, list) else [a])
    return out


def _avg(*a):
    vals = [_num(x) for x in _flat(a) if not _is_empty(x)]
    return sum(vals) / len(vals) if vals else 0


_FUNCS = {
    "round": lambda x, n=0: round(_num(x), int(_num(n))),
    "abs": lambda x: abs(_num(x)),
    "min": lambda *a: min(_num(x) for x in _flat(a)),
    "max": lambda *a: max(_num(x) for x in _flat(a)),
    "sum": lambda *a: sum(_num(x) for x in _flat(a)),
    "average": _avg, "avg": _avg, "mean": _avg,
    "len": lambda x: len(str(x if x is not None else "")),
    "upper": lambda x: str(x if x is not None else "").upper(),
    "lower": lambda x: str(x if x is not None else "").lower(),
    "concat": lambda *a: "".join(str(x if x is not None else "") for x in a),
    "and": lambda *a: all(a), "or": lambda *a: any(a), "not": lambda x: not x,
    "int": lambda x: int(_num(x)), "float": lambda x: float(_num(x)),
    "str": lambda x: "" if x is None else str(x),
}

def _add(a: Any, b: Any) -> Any:
    """Numbers add; anything non-numeric concatenates as text."""
    try:
        return _num(a) + _num(b)
    except OpError:
        return f"{'' if a is None else a}{'' if b is None else b}"


_BINOPS = {
    ast.Add: lambda a, b: _add(a, b),
    ast.Sub: lambda a, b: _num(a) - _num(b),
    ast.Mult: lambda a, b: _num(a) * _num(b),
    ast.Div: lambda a, b: (_num(a) / _num(b)) if _num(b) != 0 else None,
    ast.FloorDiv: lambda a, b: (_num(a) // _num(b)) if _num(b) != 0 else None,
    ast.Mod: lambda a, b: (_num(a) % _num(b)) if _num(b) != 0 else None,
    ast.Pow: lambda a, b: _num(a) ** _num(b) if abs(_num(b)) <= 100 else None,
}


class Formula:
    """Compiled formula; call .evaluate(row)."""

    def __init__(self, expression: str, columns: list[str]):
        self.source = expression
        self._vars: dict[str, str] = {}
        text = expression.strip()
        if text.startswith("="):
            text = text[1:]

        def _sub(m: re.Match) -> str:
            col = resolve_column(m.group(1), columns)
            var = f"__c{len(self._vars)}"
            self._vars[var] = col
            return var

        text = re.sub(r"\[([^\[\]]+)\]", _sub, text)
        # Excel operators -> Python
        text = text.replace("<>", "!=")
        text = re.sub(r"(?<![<>!=])=(?!=)", "==", text)
        text = re.sub(r"\bTRUE\b", "True", text, flags=re.I)
        text = re.sub(r"\bFALSE\b", "False", text, flags=re.I)
        # Bare single-word column names (e.g. Price * Qty)
        bare = {c for c in columns if re.fullmatch(r"[A-Za-z_]\w*", c)}

        def _bare(m: re.Match) -> str:
            word = m.group(0)
            if word in bare and word.lower() not in _FUNCS and word.lower() != "if":
                var = f"__c{len(self._vars)}"
                self._vars[var] = word
                return var
            return word

        text = re.sub(r"(?<![\"'\w])[A-Za-z_]\w*(?![\"'\w])", _bare, text)
        try:
            self._tree = ast.parse(text, mode="eval")
        except SyntaxError as e:
            raise OpError(f"Could not understand formula '{expression}': {e.msg}") from None
        self._check(self._tree)

    def _check(self, node: ast.AST) -> None:
        allowed = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp,
                   ast.Constant, ast.Name, ast.Call, ast.Load, ast.operator, ast.unaryop,
                   ast.boolop, ast.cmpop, ast.List, ast.Tuple)
        for n in ast.walk(node):
            if not isinstance(n, allowed):
                raise OpError(f"Formula '{self.source}' uses unsupported syntax.")
            if isinstance(n, ast.Call):
                if not isinstance(n.func, ast.Name) or n.keywords:
                    raise OpError(f"Formula '{self.source}' uses unsupported syntax.")
                fname = n.func.id.lower()
                if fname not in _FUNCS and fname != "if":
                    raise OpError(f"Unknown function '{n.func.id}' in formula.")
            if isinstance(n, ast.Name) and not n.id.startswith("__c") and n.id.lower() not in _FUNCS \
                    and n.id.lower() != "if" and n.id not in ("True", "False", "None"):
                raise OpError(f"Unknown name '{n.id}' in formula. Put column names in [brackets].")

    def evaluate(self, row: dict) -> Any:
        try:
            result = self._eval(self._tree.body, row)
        except (OpError, TypeError, ValueError, OverflowError, ZeroDivisionError):
            return None
        if isinstance(result, float):
            if math.isnan(result) or math.isinf(result):
                return None
            return round(result, 6) if result != int(result) else (
                int(result) if abs(result) < 1e15 else result)
        return result

    def _eval(self, n: ast.AST, row: dict) -> Any:
        if isinstance(n, ast.Constant):
            return n.value
        if isinstance(n, ast.Name):
            if n.id.startswith("__c"):
                v = row.get(self._vars[n.id])
                return coerce(v) if isinstance(v, str) else v
            return {"True": True, "False": False, "None": None}.get(n.id)
        if isinstance(n, (ast.List, ast.Tuple)):
            return [self._eval(e, row) for e in n.elts]
        if isinstance(n, ast.UnaryOp):
            v = self._eval(n.operand, row)
            if isinstance(n.op, ast.Not):
                return not v
            return -_num(v) if isinstance(n.op, ast.USub) else _num(v)
        if isinstance(n, ast.BinOp):
            return _BINOPS[type(n.op)](self._eval(n.left, row), self._eval(n.right, row))
        if isinstance(n, ast.BoolOp):
            vals = [self._eval(v, row) for v in n.values]
            return all(vals) if isinstance(n.op, ast.And) else any(vals)
        if isinstance(n, ast.Compare):
            left = self._eval(n.left, row)
            for op, comp in zip(n.ops, n.comparators):
                right = self._eval(comp, row)
                a, b = _cmp_values(left, right)
                ok = {ast.Eq: a == b, ast.NotEq: a != b}.get(type(op))
                if ok is None:
                    try:
                        ok = {ast.Lt: a < b, ast.LtE: a <= b, ast.Gt: a > b,
                              ast.GtE: a >= b}[type(op)]
                    except TypeError:
                        ok = False
                if not ok:
                    return False
                left = right
            return True
        if isinstance(n, ast.IfExp):
            return self._eval(n.body, row) if self._eval(n.test, row) else self._eval(n.orelse, row)
        if isinstance(n, ast.Call):
            fname = n.func.id.lower()
            if fname == "if":  # lazy: IF(cond, a, b)
                args = n.args + [ast.Constant(value=None)] * (3 - len(n.args))
                return self._eval(args[1], row) if self._eval(args[0], row) else self._eval(args[2], row)
            return _FUNCS[fname](*[self._eval(a, row) for a in n.args])
        raise OpError("unsupported expression")


# ═══════════════════════════════════════════════════════════════════════════
#  Workbook state & operations
# ═══════════════════════════════════════════════════════════════════════════

class Workbook(BaseModel):
    """The active spreadsheet kept in session memory."""
    model_config = ConfigDict(extra="ignore")

    title: str = "Workbook"
    sheet_name: str = "Data"
    columns: list[str] = []
    rows: list[dict] = []
    summary_rows: list[Literal["total", "average"]] = []
    formulas: dict[str, str] = {}  # computed column -> expression, recalculated on edit
    theme_id: Optional[str] = None
    chart_type: Optional[str] = None  # bar | line | pie | auto (decided from the data) | None
    focus_column: Optional[str] = None  # main metric for dashboard + chart (None = decide)
    source: str = ""  # e.g. "upload:sales.pdf", "message", "template"

    def table(self) -> tuple[list[str], list[dict]]:
        """Columns and rows including computed summary rows (for export/preview)."""
        out = [dict(r) for r in self.rows]
        for kind in self.summary_rows:
            out.append(summary_row(self.rows, self.columns, kind))
        return self.columns, out


def summary_row(rows: list[dict], columns: list[str], kind: str) -> dict:
    label = "TOTAL" if kind == "total" else "AVERAGE"
    out: dict[str, Any] = {}
    label_placed = False
    for c in columns:
        nums = [coerce(r.get(c)) for r in rows]
        nums = [v for v in nums if isinstance(v, (int, float)) and not isinstance(v, bool)]
        numeric_col = nums and len(nums) >= max(1, int(0.6 * len([r for r in rows if not _is_empty(r.get(c))])))
        if numeric_col and not _looks_like_id(c):
            val = sum(nums) if kind == "total" else sum(nums) / len(nums)
            out[c] = round(val, 2) if isinstance(val, float) else val
        elif not label_placed:
            out[c] = label
            label_placed = True
        else:
            out[c] = None
    if not label_placed and columns:
        out[columns[0]] = label
    return out


def _looks_like_id(col: str) -> bool:
    return bool(re.search(r"(^|\b|_)(id|code|no|number|phone|zip|year|roll)(\b|_|$)", col, re.I))


def _sort_key(v: Any):
    c = coerce(v) if isinstance(v, str) else v
    if _is_empty(c):
        return (2, 0, "")
    if isinstance(c, (int, float)) and not isinstance(c, bool):
        return (0, c, "")
    return (1, 0, str(c).lower())


def apply_ops(wb: Workbook, ops: list[SheetOp]) -> tuple[Workbook, list[str]]:
    """Apply ops to a copy of `wb`. Returns (new workbook, change notes).
    Raises OpError on the first op that cannot be applied (nothing is changed)."""
    new = wb.model_copy(deep=True)
    notes: list[str] = []
    for op in ops:
        notes.append(_apply_one(new, op))
    new.columns = [c for c in new.columns if c] or columns_of(new.rows)
    recalculate(new)
    return new, notes


def recalculate(wb: Workbook) -> None:
    """Recompute formula columns (in column order) so they follow data edits."""
    for col in [c for c in wb.columns if c in wb.formulas]:
        try:
            formula = Formula(wb.formulas[col], wb.columns)
        except OpError:
            wb.formulas.pop(col, None)  # references a column that no longer exists
            continue
        for r in wb.rows:
            r[col] = formula.evaluate(r)
    for col in [c for c in wb.formulas if c not in wb.columns]:
        wb.formulas.pop(col, None)


def _apply_one(wb: Workbook, op: SheetOp) -> str:
    cols, rows = wb.columns, wb.rows

    if op.op == "add_column":
        name = (op.column or op.new_name or "").strip()
        if not name:
            raise OpError("New column needs a name.")
        if name in cols:
            raise OpError(f"Column '{name}' already exists.")
        formula = Formula(op.expression, cols) if op.expression else None
        for r in rows:
            r[name] = formula.evaluate(r) if formula else op.value
        pos = len(cols) if op.position is None else max(0, min(len(cols), op.position - 1))
        cols.insert(pos, name)
        if formula:
            wb.formulas[name] = op.expression
        return f"Added column **{name}**" + (f" = `{op.expression}`" if formula else "")

    if op.op == "remove_columns":
        targets = [resolve_column(c, cols) for c in (op.columns or [op.column])]
        for c in targets:
            cols.remove(c)
            wb.formulas.pop(c, None)
            for r in rows:
                r.pop(c, None)
        if wb.focus_column in targets:
            wb.focus_column = None
        return f"Removed column(s) **{', '.join(targets)}**"

    if op.op == "rename_column":
        old = resolve_column(op.column, cols)
        new_name = (op.new_name or "").strip()
        if not new_name:
            raise OpError("Rename needs a new name.")
        if new_name in cols and new_name != old:
            raise OpError(f"Column '{new_name}' already exists.")
        cols[cols.index(old)] = new_name
        for r in rows:
            if old in r:
                r[new_name] = r.pop(old)
        if old in wb.formulas:
            wb.formulas[new_name] = wb.formulas.pop(old)
        if wb.focus_column == old:
            wb.focus_column = new_name
        for k, expr in wb.formulas.items():
            wb.formulas[k] = expr.replace(f"[{old}]", f"[{new_name}]")
        return f"Renamed **{old}** to **{new_name}**"

    if op.op == "reorder_columns":
        first = [resolve_column(c, cols) for c in (op.columns or [])]
        wb.columns = first + [c for c in cols if c not in first]
        return "Reordered columns"

    if op.op == "add_rows":
        new_rows = []
        for raw in op.rows or []:
            row = {c: None for c in cols}
            for k, v in raw.items():
                try:
                    row[resolve_column(k, cols)] = coerce(v) if isinstance(v, str) else v
                except OpError:
                    cols.append(k)  # unknown key -> new column
                    for r in rows:
                        r.setdefault(k, None)
                    row[k] = coerce(v) if isinstance(v, str) else v
            new_rows.append(row)
        if not new_rows:
            raise OpError("No rows to add.")
        pos = len(rows) if op.position is None else max(0, min(len(rows), op.position - 1))
        rows[pos:pos] = new_rows
        return f"Added {len(new_rows)} row(s)"

    if op.op == "remove_rows":
        if not op.where and not op.row_numbers:
            raise OpError("Say which rows to remove (row numbers or a condition).")
        drop = set(_select(rows, op, cols))
        wb.rows = [r for i, r in enumerate(rows) if i not in drop]
        return f"Removed {len(drop)} row(s)"

    if op.op == "update_cells":
        col = op.column
        if col and col not in cols:
            try:
                col = resolve_column(col, cols)
            except OpError:
                cols.append(col)  # updating a new column creates it
                for r in rows:
                    r.setdefault(col, None)
        col = resolve_column(col, cols)
        targets = _select(rows, op, cols) if (op.where or op.row_numbers) else list(range(len(rows)))
        formula = Formula(op.expression, cols) if op.expression else None
        for i in targets:
            rows[i][col] = formula.evaluate(rows[i]) if formula else (
                coerce(op.value) if isinstance(op.value, str) else op.value)
        if formula and len(targets) == len(rows):
            wb.formulas[col] = op.expression      # whole column -> live formula
        else:
            wb.formulas.pop(col, None)            # manual values override a formula
        return f"Updated **{col}** in {len(targets)} row(s)"

    if op.op == "sort":
        keys = [resolve_column(c, cols) for c in (op.columns or [op.column])]
        wb.rows = sorted(rows, key=lambda r: tuple(_sort_key(r.get(k)) for k in keys),
                         reverse=not op.ascending)
        if not op.ascending:  # keep empties last when descending
            wb.rows.sort(key=lambda r: _is_empty(r.get(keys[0])))
        return f"Sorted by **{', '.join(keys)}** ({'ascending' if op.ascending else 'descending'})"

    if op.op == "filter":
        if not op.where:
            raise OpError("Filter needs a condition.")
        keep = set(_select(rows, op, cols))
        removed = len(rows) - len(keep)
        wb.rows = [r for i, r in enumerate(rows) if i in keep]
        return f"Filtered: kept {len(keep)} row(s), removed {removed}"

    if op.op == "remove_duplicates":
        subset = [resolve_column(c, cols) for c in op.columns] if op.columns else cols
        seen, out = set(), []
        for r in rows:
            key = tuple(str(r.get(c, "")).strip().lower() for c in subset)
            if key not in seen:
                seen.add(key)
                out.append(r)
        removed = len(rows) - len(out)
        wb.rows = out
        return f"Removed {removed} duplicate row(s)"

    if op.op in ("add_total_row", "add_average_row"):
        kind = "total" if op.op == "add_total_row" else "average"
        if kind not in wb.summary_rows:
            wb.summary_rows.append(kind)
        return f"Added a {kind.upper()} row"

    if op.op == "remove_summary_rows":
        wb.summary_rows = []
        return "Removed total/average rows"

    if op.op == "set_title":
        if not op.title:
            raise OpError("New title is empty.")
        wb.title = op.title.strip()[:80]
        return f"Title set to **{wb.title}**"

    if op.op == "set_theme":
        wb.theme_id = (op.theme or "").lower().strip() or None
        return f"Theme set to **{wb.theme_id}**"

    if op.op == "set_chart":
        ct = (op.chart_type or "").lower().strip()
        if op.column:
            col = resolve_column(op.column, wb.columns)
            if not _numeric_values(wb.rows, col):
                raise OpError(f"'{col}' has no numbers to chart. Pick a numeric column.")
            wb.focus_column = col
            if not ct:
                ct = wb.chart_type or "auto"
        if ct not in ("bar", "line", "pie", "auto", "none"):
            raise OpError("Chart type must be bar, line or pie.")
        wb.chart_type = None if ct == "none" else ct
        what = "chosen automatically" if ct == "auto" else f"**{ct}**"
        if op.column:
            return f"Dashboard and chart now focus on **{wb.focus_column}** (chart {what})"
        return f"Chart set to {what}"

    raise OpError(f"Unsupported operation '{op.op}'")  # pragma: no cover


# ═══════════════════════════════════════════════════════════════════════════
#  Analysis & profiling
# ═══════════════════════════════════════════════════════════════════════════

def _numeric_values(rows: list[dict], col: str) -> list[float]:
    vals = [coerce(r.get(col)) if isinstance(r.get(col), str) else r.get(col) for r in rows]
    return [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]


def _fmt(v: Any) -> Any:
    if isinstance(v, float):
        return round(v, 2)
    return v


def _aggregate(rows: list[dict], func: str, col: Optional[str]) -> Any:
    if func == "count":
        return len(rows) if not col else sum(1 for r in rows if not _is_empty(r.get(col)))
    if func == "count_distinct":
        return len({str(r.get(col)).strip().lower() for r in rows if not _is_empty(r.get(col))})
    nums = _numeric_values(rows, col)
    if not nums:
        return None
    return _fmt({
        "sum": lambda: sum(nums),
        "average": lambda: statistics.fmean(nums),
        "mean": lambda: statistics.fmean(nums),
        "min": lambda: min(nums),
        "max": lambda: max(nums),
        "median": lambda: statistics.median(nums),
        "std": lambda: statistics.pstdev(nums) if len(nums) > 1 else 0.0,
    }[func]())


def run_analysis(wb: Workbook, specs: list[AnalysisSpec]) -> list[dict]:
    """Compute each spec. Returns [{"spec": str, "result": ...}] (errors included)."""
    results = []
    for spec in specs:
        label = f"{spec.func}({spec.column or '*'})" + (f" by {spec.group_by}" if spec.group_by else "")
        try:
            rows = wb.rows
            if spec.where:
                rows = [r for r in rows if all(_matches(r, c, wb.columns) for c in spec.where)]
                label += " where " + " and ".join(f"{c.column} {c.op} {c.value}" for c in spec.where)
            col = resolve_column(spec.column, wb.columns) if spec.column else None

            if spec.func == "describe":
                results.append({"spec": label, "result": profile(Workbook(columns=wb.columns, rows=rows))})
                continue

            if spec.func in ("top", "bottom"):
                if not col:
                    raise OpError("top/bottom need a column")
                ranked = sorted((r for r in rows if _numeric_values([r], col)),
                                key=lambda r: _numeric_values([r], col)[0],
                                reverse=spec.func == "top")[:spec.n]
                results.append({"spec": f"{spec.func} {spec.n} by {col}", "result": ranked})
                continue

            if spec.func not in ("count", "count_distinct") and not col:
                raise OpError(f"{spec.func} needs a column")

            if spec.group_by:
                g = resolve_column(spec.group_by, wb.columns)
                groups: dict[str, list[dict]] = {}
                for r in rows:
                    groups.setdefault(str(r.get(g)), []).append(r)
                res = {k: _aggregate(v, spec.func, col) for k, v in groups.items()}
                results.append({"spec": label, "result": dict(
                    sorted(res.items(), key=lambda kv: (kv[1] is None, -(kv[1] or 0)
                                                        if isinstance(kv[1], (int, float)) else 0)))})
            else:
                results.append({"spec": label, "result": _aggregate(rows, spec.func, col)})
        except OpError as e:
            results.append({"spec": label, "error": str(e)})
    return results


def profile(wb: Workbook, max_categories: int = 8) -> dict:
    """Compact per-column summary for LLM context."""
    cols = {}
    for c in wb.columns:
        values = [r.get(c) for r in wb.rows]
        non_empty = [v for v in values if not _is_empty(v)]
        nums = _numeric_values(wb.rows, c)
        info: dict[str, Any] = {"non_empty": len(non_empty)}
        if nums and len(nums) >= 0.6 * max(1, len(non_empty)):
            info.update(type="number", min=_fmt(min(nums)), max=_fmt(max(nums)),
                        mean=_fmt(statistics.fmean(nums)), sum=_fmt(sum(nums)))
        else:
            counts: dict[str, int] = {}
            for v in non_empty:
                counts[str(v)] = counts.get(str(v), 0) + 1
            top = sorted(counts.items(), key=lambda kv: -kv[1])[:max_categories]
            info.update(type="text", distinct=len(counts), top_values=dict(top))
        cols[c] = info
    return {"rows": len(wb.rows), "columns": cols}
