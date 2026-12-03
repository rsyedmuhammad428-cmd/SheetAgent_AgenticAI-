"""
Understand a table the way an analyst would, before building a dashboard or chart.

`build_plan(rows, columns, focus=..., chart_type=...)` decides:
  * what each column is (number, percent, date, time, text, id),
  * the data's domain (finance, academic, measurement, general),
  * the MAIN metric (user-named column > AI hint > domain priority > most varied),
  * the label axis (names / cities / products, or dates and times),
  * the chart type (user choice wins; otherwise readings over time -> line,
    shares of a whole -> pie, comparisons of people/items -> bar),
  * the chart points (grouped when a label repeats).

Column names are matched by whole words ("Feels_Like_C" is never "fee"), so
the plan cannot mistake a weather column for money.
"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Optional

from app.utils.data import coerce

# ── Vocabulary (whole-word tokens) ────────────────────────────────────────────

FINANCE = {
    "revenue", "sales", "sale", "profit", "profits", "income", "earnings", "cost", "costs",
    "expense", "expenses", "salary", "salaries", "budget", "price", "amount", "fee", "fees",
    "spend", "spending", "turnover", "margin", "payment", "payments", "balance", "net",
    "gross", "pay", "wage", "wages", "bonus", "tax", "invoice", "debit", "credit", "value",
}
ACADEMIC = {
    "cgpa", "gpa", "sgpa", "marks", "mark", "score", "scores", "grade", "grades",
    "obtained", "exam", "exams", "quiz", "midterm", "final", "attendance", "result",
    "math", "maths", "physics", "chemistry", "biology", "english", "urdu", "science",
    "computer", "history", "subject", "student", "students", "semester",
}
MEASURE = {
    "temperature", "temp", "humidity", "pressure", "wind", "speed", "precipitation",
    "rain", "rainfall", "feels", "celsius", "fahrenheit", "aqi", "visibility", "uv",
    "dew", "altitude", "elevation", "weight", "height", "bmi", "heart", "pulse",
    "glucose", "sugar", "cholesterol", "oxygen", "voltage", "current", "power",
    "energy", "consumption", "level", "reading", "pm2", "pm10", "snow", "cloud",
}
SHARE = {"percent", "percentage", "pct", "share", "ratio", "proportion", "portion", "split"}
COUNTABLE = {"count", "qty", "quantity", "units", "orders", "items", "visits", "views",
             "clicks", "downloads", "students", "employees", "population", "stock",
             "sold", "total", "number"}
ID_WORDS = {"id", "code", "no", "num", "phone", "zip", "zipcode", "roll", "serial",
            "ref", "reference", "uuid", "pin", "cnic", "sr", "sno", "isbn", "sku"}
LABEL_WORDS = {
    "name", "student", "employee", "company", "product", "item", "city", "country",
    "region", "department", "dept", "branch", "store", "category", "subject", "month",
    "team", "customer", "client", "title", "brand", "model", "state", "province",
    "district", "station", "location", "course", "class", "section", "vendor",
    "supplier", "project", "player", "school", "university", "service", "day",
}
DATE_WORDS = {"date", "day", "month", "year", "week", "quarter", "period", "time",
              "timestamp", "datetime", "hour"}

# Main-metric priority inside each domain (earlier = more important).
PRIORITY = {
    "academic": ["cgpa", "gpa", "sgpa", "percentage", "total", "obtained", "marks", "score",
                 "grade", "result", "attendance"],
    "finance": ["revenue", "sales", "profit", "income", "earnings", "turnover", "amount",
                "salary", "budget", "price", "cost", "expense", "spend", "fee", "value"],
    "measure": ["temperature", "temp", "aqi", "humidity", "precipitation", "rainfall",
                "rain", "wind", "pressure", "feels"],
    "general": ["total", "amount", "count", "quantity", "qty", "score", "value", "units",
                "percentage", "rate"],
}

_TIME_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?\s*([ap]\.?m\.?)?$", re.I)
_DATE_RE = re.compile(
    r"^(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}([ T]\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?)?"
    r"|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}"
    r"|\d{1,2}[ -]?[A-Za-z]{3,9}[ -]?\d{2,4}"
    r"|[A-Za-z]{3,9}[ -]\d{1,2},?[ -]\d{2,4}"
    r"|[A-Za-z]{3,9}[ -]\d{4})$")
_MONTHS = {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "sept", "oct",
           "nov", "dec", "january", "february", "march", "april", "june", "july",
           "august", "september", "october", "november", "december"}


def tokens(name: Any) -> list[str]:
    """'Feels_Like_C' -> ['feels','like','c']; 'EmployeeID' -> ['employee','id']; 'CGPA' -> ['cgpa']."""
    parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", str(name or ""))
    return [p.lower() for p in parts]


# ── Column profiling ─────────────────────────────────────────────────────────

@dataclass
class ColumnInfo:
    name: str
    kind: str  # number | percent | date | time | text | empty
    tokens: list[str]
    values: list[Any]
    numbers: list[float] = field(default_factory=list)
    unique: int = 0
    filled: int = 0
    is_id: bool = False

    @property
    def numeric(self) -> bool:
        return self.kind in ("number", "percent")

    @property
    def is_time_axis(self) -> bool:
        return self.kind in ("date", "time")


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return None if (isinstance(v, float) and (math.isnan(v) or math.isinf(v))) else float(v)
    s = str(v).strip().replace("$", "").replace("Rs", "").replace("PKR", "").strip()
    pct = s.endswith("%")
    c = coerce(s.rstrip("%").strip())
    if isinstance(c, (int, float)) and not isinstance(c, bool):
        return float(c)
    return None


def _is_date(v: Any) -> bool:
    if isinstance(v, (datetime, date)):
        return True
    s = str(v).strip()
    if _DATE_RE.match(s):
        return True
    return s.lower() in _MONTHS


def profile_column(name: str, rows: list[dict]) -> ColumnInfo:
    values = [r.get(name) for r in rows]
    present = [v for v in values if v is not None and str(v).strip() != ""]
    toks = tokens(name)
    info = ColumnInfo(name=name, kind="empty", tokens=toks, values=values,
                      filled=len(present), unique=len({str(v).strip().lower() for v in present}))
    if not present:
        return info

    n = len(present)
    times = sum(1 for v in present if _TIME_RE.match(str(v).strip()))
    dates = sum(1 for v in present if _is_date(v))
    nums = [x for x in (_num(v) for v in present) if x is not None]
    pcts = sum(1 for v in present if str(v).strip().endswith("%"))

    if times >= 0.8 * n:
        info.kind = "time"
    elif dates >= 0.8 * n:
        info.kind = "date"
    elif len(nums) >= 0.8 * n:
        is_year = ("year" in toks and all(1900 <= x <= 2100 and x == int(x) for x in nums))
        if is_year:
            info.kind = "date"
        else:
            info.kind = "percent" if (pcts >= 0.5 * n or set(toks) & SHARE) else "number"
            info.numbers = [_num(v) if _num(v) is not None else math.nan for v in values]
    else:
        info.kind = "text"

    if set(toks) & ID_WORDS:
        info.is_id = True
    elif info.kind == "number":
        clean = [x for x in info.numbers if not math.isnan(x)]
        ints = all(x == int(x) for x in clean)
        sequential = ints and len(clean) > 3 and sorted(clean) == [clean[0] + i for i in range(len(clean))] \
            and sorted(clean) == clean
        if sequential:
            info.is_id = True
    return info


def _clean(nums: list[float]) -> list[float]:
    return [x for x in nums if not math.isnan(x)]


# ── The plan ─────────────────────────────────────────────────────────────────

@dataclass
class DataPlan:
    domain: str
    metric: Optional[str]
    secondary: list[str]
    label_col: Optional[str]
    time_cols: list[str]
    chart_type: str           # bar | line | pie
    chart_title: str
    x_title: str
    points: list[tuple[str, float]]  # chart points in display order
    additive: bool            # does "total" make sense for the metric?
    percent: bool
    reason: str
    columns: dict[str, ColumnInfo] = field(default_factory=dict)
    row_labels: list[str] = field(default_factory=list)  # one display label per data row

    def values(self, col: str) -> list[float]:
        info = self.columns.get(col)
        return info.numbers if info else []


_DATA_LINE = re.compile(r"([,\t|;].*){2,}")


def instruction_text(text: str) -> str:
    """The user's words without pasted table rows (a CSV header names every column)."""
    return "\n".join(line for line in (text or "").splitlines() if not _DATA_LINE.search(line))


def mentions_column(text: str, column: str) -> bool:
    """Does the user's instruction refer to this column (CGPA ~ 'gpa', Humidity_% ~ 'humidity')?"""
    words = set(tokens(instruction_text(text)))
    col_words = [t for t in tokens(column) if len(t) > 2]
    return any(t in words or any(len(w) > 2 and w in t for w in words) for t in col_words)


def resolve_mentioned_column(text: str, columns: list[str]) -> Optional[str]:
    """A column the user named in their message ("dashboard by CGPA" -> "CGPA").
    Pasted data rows are ignored, so a CSV header does not count as a request."""
    text = instruction_text(text)
    if not text.strip():
        return None
    msg_tokens = set(tokens(text))
    low = text.lower()
    best, best_score = None, 0.0
    for col in columns:
        ct = tokens(col)
        if not ct:
            continue
        if re.search(rf"(?<![a-z0-9]){re.escape(str(col).lower())}(?![a-z0-9])", low):
            score = 10 + len(str(col))
        else:
            hit = [t for t in ct if t in msg_tokens and len(t) > 1 and t not in {"c", "f", "of", "the"}]
            if not hit:
                continue
            score = len(hit) / len(ct) * 5
        if score > best_score:
            best, best_score = col, score
    return best if best_score >= 2.5 else None


def _domain_of(info: ColumnInfo) -> Optional[str]:
    t = set(info.tokens)
    if t & MEASURE:
        return "measure"
    if t & FINANCE:
        return "finance"
    if t & ACADEMIC:
        return "academic"
    return None


def _priority(info: ColumnInfo, domain: str) -> int:
    order = PRIORITY.get(domain, []) + PRIORITY["general"]
    for i, word in enumerate(order):
        if word in info.tokens:
            return i
    return 999


def _qualifier(info: ColumnInfo) -> int:
    """Average > max/high > plain > min/low, for twins like Min_/Max_Temperature."""
    t = set(info.tokens)
    if t & {"avg", "average", "mean"}:
        return 0
    if t & {"max", "maximum", "high", "highest", "peak"}:
        return 1
    if t & {"min", "minimum", "low", "lowest"}:
        return 3
    return 2


def _cv(nums: list[float]) -> float:
    nums = _clean(nums)
    if len(nums) < 2:
        return 0.0
    mean = statistics.fmean(nums)
    sd = statistics.pstdev(nums)
    return sd / abs(mean) if mean else sd


def _fmt_time_label(v: Any) -> str:
    s = str(v).strip()
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M") if (v.hour or v.minute) else v.strftime("%Y-%m-%d")
    if isinstance(v, date):
        return v.isoformat()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(:\d{2}(\.\d+)?)?$", s)
    if m:
        return m.group(1) if m.group(2) == "00:00" else f"{m.group(1)} {m.group(2)}"
    return s


def build_plan(
    rows: list[dict],
    columns: Optional[list[str]] = None,
    *,
    focus: Optional[str] = None,
    hint: Optional[str] = None,
    chart_type: Optional[str] = None,
    max_points: int = 40,
) -> DataPlan:
    columns = columns or (list(rows[0].keys()) if rows else [])
    infos = {c: profile_column(c, rows) for c in columns}
    numeric = [i for i in infos.values() if i.numeric and not i.is_id]
    if not numeric:  # fall back to ID-like numbers rather than nothing
        numeric = [i for i in infos.values() if i.numeric]

    # Domain: vote by column vocabulary (numeric columns weigh most).
    votes: dict[str, float] = {}
    for i in infos.values():
        d = _domain_of(i)
        if d:
            votes[d] = votes.get(d, 0) + (2 if i.numeric else 0.5)
    domain = max(votes, key=votes.get) if votes else "general"

    # Main metric.
    def pick(name: Optional[str]) -> Optional[ColumnInfo]:
        if not name:
            return None
        if name in infos and infos[name].numeric:
            return infos[name]
        low = str(name).strip().lower()
        for i in numeric:
            if i.name.lower() == low:
                return i
        return None

    reason_bits: list[str] = []
    metric = pick(focus)
    if metric:
        reason_bits.append(f"you asked for **{metric.name}**")
    elif focus and focus in infos:
        reason_bits.append(f"**{focus}** is not numeric, so I used the main numeric column")
    if not metric:
        metric = pick(hint)
    if not metric and numeric:
        metric = sorted(numeric, key=lambda i: (_priority(i, domain), _qualifier(i), -_cv(i.numbers)))[0]
        if _priority(metric, domain) < 999:
            reason_bits.append(f"**{metric.name}** is the key {_DOMAIN_WORD[domain]}")
        else:
            reason_bits.append(f"**{metric.name}** varies the most")
    if metric:
        domain = _domain_of(metric) or domain

    secondary = [i.name for i in sorted(numeric, key=lambda i: (_priority(i, domain), _qualifier(i), -_cv(i.numbers)))
                 if metric is None or i.name != metric.name][:3]

    # Axes.
    time_cols = [i.name for i in infos.values() if i.is_time_axis]
    text_cols = [i for i in infos.values() if i.kind == "text" and not i.is_id and i.unique > 1]

    def label_score(i: ColumnInfo) -> tuple:
        named = bool(set(i.tokens) & LABEL_WORDS)
        uniq = i.unique / max(i.filled, 1)
        return (named, uniq if uniq < 1.0 or i.filled < 60 else 0.5, -columns.index(i.name))

    label = max(text_cols, key=label_score) if text_cols else None
    label_repeats = bool(label and label.unique < label.filled)

    # One display label per row: entity name, plus date/time when it repeats.
    row_labels: list[str] = []
    for idx, r in enumerate(rows):
        parts = []
        if label is not None:
            parts.append(str(r.get(label.name) or "").strip())
        if time_cols and (label is None or label_repeats):
            parts.extend(_fmt_time_label(r.get(c)) for c in time_cols if r.get(c) not in (None, ""))
        row_labels.append(" ".join(p for p in parts if p) or f"Row {idx + 1}")

    percent = bool(metric and metric.kind == "percent")
    additive = bool(metric) and domain in ("finance", "general") and not percent and \
        not (set(metric.tokens) & (MEASURE | {"rate", "rating", "average", "avg", "mean", "price", "age"}))
    if metric and set(metric.tokens) & COUNTABLE:
        additive = True and not percent

    # Chart type.
    vals = _clean(metric.numbers) if metric else []
    requested = (chart_type or "").lower().strip()
    if requested in ("bar", "line", "pie"):
        ctype = requested
        why = "you chose it"
    elif metric is None:
        ctype, why = "bar", ""
    else:
        total = sum(vals) if vals else 0
        groups = label.unique if label else len(vals)
        whole = percent and 95 <= total <= 105
        if (whole or (set(metric.tokens) & SHARE and 2 <= groups <= 8 and 95 <= total <= 105)) \
                and groups <= 10 and all(v >= 0 for v in vals):
            ctype, why = "pie", "the values are shares of a whole"
        elif domain == "measure":
            ctype, why = "line", "these are readings that change over time"
        elif time_cols and (label is None or label_repeats) and len(vals) >= 3:
            ctype, why = "line", "the data runs over time"
        else:
            ctype, why = "bar", "it compares values across " + (
                f"each {label.name.lower()}" if label else "records")

    # Chart points (aggregate repeating labels when there is no time axis to tell them apart).
    points: list[tuple[str, float]] = []
    x_title = label.name if label else (time_cols[0] if time_cols else "Record")
    if metric:
        if label_repeats and not time_cols and ctype != "line":
            groups: dict[str, list[float]] = {}
            for r, v in zip(rows, metric.numbers):
                if not math.isnan(v):
                    groups.setdefault(str(r.get(label.name) or "").strip() or "(blank)", []).append(v)
            agg = sum if additive else statistics.fmean
            points = [(k, round(agg(v), 2)) for k, v in groups.items()]
        else:
            points = [(lbl, v) for lbl, v in zip(row_labels, metric.numbers) if not math.isnan(v)]
            if label_repeats and time_cols:
                x_title = f"{label.name} & {' '.join(time_cols)}" if label else " ".join(time_cols)
        if ctype in ("bar", "pie"):
            points.sort(key=lambda p: p[1], reverse=True)
        if ctype == "pie" and len(points) > 8:
            head, tail = points[:7], points[7:]
            points = head + [("Other", round(sum(v for _, v in tail), 2))]
        points = points[:max_points] if ctype != "line" else points[-max_points * 3:]

    if metric:
        verb = "over time" if ctype == "line" and time_cols else f"by {x_title}"
        chart_title = f"{metric.name} {verb}"
    else:
        chart_title = "Data overview"
    reason = "; ".join(b for b in reason_bits if b)
    if metric and why:
        reason = (reason + "; " if reason else "") + f"**{ctype}** chart because {why}"

    return DataPlan(
        domain=domain, metric=metric.name if metric else None, secondary=secondary,
        label_col=label.name if label else None, time_cols=time_cols, chart_type=ctype,
        chart_title=chart_title, x_title=x_title, points=points, additive=additive,
        percent=percent, reason=reason, columns=infos, row_labels=row_labels,
    )


_DOMAIN_WORD = {"finance": "financial measure", "academic": "academic measure",
                "measure": "measurement", "general": "measure"}


def fmt_number(v: Optional[float], percent: bool = False) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "—"
    if percent:
        return f"{v * 100:.1f}%" if abs(v) <= 1.0 else f"{v:.1f}%"
    if abs(v) >= 1000:
        return f"{v:,.0f}"
    if v == int(v):
        return f"{int(v)}"
    return f"{v:,.2f}".rstrip("0").rstrip(".")


def correlation(a: list[float], b: list[float]) -> Optional[float]:
    pairs = [(x, y) for x, y in zip(a, b) if not (math.isnan(x) or math.isnan(y))]
    if len(pairs) < 4:
        return None
    xs, ys = zip(*pairs)
    try:
        return statistics.correlation(xs, ys)
    except statistics.StatisticsError:
        return None
