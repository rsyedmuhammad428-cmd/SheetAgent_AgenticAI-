"""
LLM intent router.

One structured LLM call decides what the user wants, using the recent
conversation, the uploaded file and the active workbook as context:

    create            build a new workbook (from pasted data, a file or a description)
    extract           pull data out of the uploaded file into a workbook
    edit              change the active workbook -> list of SheetOp
    analyze           compute things over the active data -> list of AnalysisSpec
    answer            reply conversationally (incl. questions about a file/image)
    ask_clarification the request is ambiguous; ask one short question

The output is validated with Pydantic. If no provider is reachable, a keyword
fallback keeps basic create/extract/answer routing working.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from app.agents.sheet_ops import AnalysisSpec, SheetOp, Workbook

logger = logging.getLogger(__name__)

Action = Literal["create", "extract", "edit", "analyze", "answer", "ask_clarification"]

THEME_IDS = ("blue", "pink", "green", "orange", "purple", "teal", "brown", "dark")
CHART_TYPES = ("bar", "line", "pie")


class RouterDecision(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: Action
    operations: list[SheetOp] = []
    analysis: list[AnalysisSpec] = []
    clarification_question: Optional[str] = None
    title: Optional[str] = None
    theme: Optional[str] = None
    chart_type: Optional[str] = None
    focus_column: Optional[str] = None  # column the dashboard/chart should be about
    wants_style_picker: bool = False
    source: Literal["none", "message", "file", "workbook"] = "none"
    summary: str = ""
    via: Literal["llm", "fallback"] = "llm"

    @field_validator("theme")
    @classmethod
    def _theme(cls, v):
        v = (v or "").lower().strip()
        return v if v in THEME_IDS else None

    @field_validator("chart_type")
    @classmethod
    def _chart(cls, v):
        v = (v or "").lower().strip()
        return v if v in CHART_TYPES else None


_SYSTEM = """You are the planner of SheetAgent, an AI spreadsheet assistant. Read the
conversation context and the user's latest message, then decide the single best
action and return JSON only.

ACTIONS
- "create": the user wants a NEW spreadsheet/workbook/report/template, from data in
  their message, from the uploaded file, or from a description ("make a budget sheet").
- "extract": the user wants the data from the uploaded file/image put into a sheet
  ("extract this", "convert this image to excel", "(process this file)").
- "edit": the user wants to CHANGE the active workbook (add/remove/rename columns or
  rows, update cells, formulas, sort, filter, dedupe, totals, title, theme, chart).
  Requires an active workbook. Fill "operations".
- "analyze": a question that needs calculations over the active workbook data
  (totals, averages, max, counts, comparisons, top N, trends). Fill "analysis".
- "answer": greetings, questions about SheetAgent, Excel how-to, or questions about the
  uploaded file/image content that need no calculation.
- "ask_clarification": the request is genuinely ambiguous; set clarification_question.
  Prefer acting over asking when a reasonable interpretation exists.

Polite phrasing ("can you make...", "could you add...") is still a request, not a question.
Follow-up messages ("now add a total", "make it green", "remove the last one") refer to
the active workbook.

OPERATIONS (for "edit"; use exact column names from the workbook; row numbers are 1-based)
{"op":"add_column","column":"Total","expression":"[Math]+[Physics]","position":null}
{"op":"add_column","column":"Status","value":"Pending"}
{"op":"remove_columns","columns":["Age"]}
{"op":"rename_column","column":"Qty","new_name":"Quantity"}
{"op":"reorder_columns","columns":["Name","Total"]}
{"op":"add_rows","rows":[{"Name":"Ali","Math":90}],"position":null}
{"op":"remove_rows","row_numbers":[3]}  or  {"op":"remove_rows","where":[{"column":"Score","op":"<","value":50}]}
{"op":"update_cells","column":"Math","value":95,"where":[{"column":"Name","op":"==","value":"Ali"}]}
{"op":"update_cells","column":"Grade","expression":"IF([Total]>=150,\\"A\\",\\"B\\")"}
{"op":"sort","columns":["Total"],"ascending":false}
{"op":"filter","where":[{"column":"Department","op":"==","value":"Sales"}]}
{"op":"remove_duplicates","columns":null}
{"op":"add_total_row"} {"op":"add_average_row"} {"op":"remove_summary_rows"}
{"op":"set_title","title":"Q3 Sales"} {"op":"set_theme","theme":"green"} {"op":"set_chart","chart_type":"pie"}
{"op":"set_chart","chart_type":"auto","column":"CGPA"}  (base the dashboard + chart on a column)
Condition ops: == != > >= < <= contains not_contains startswith endswith is_empty not_empty in not_in
Formula syntax: column names in [brackets]; + - * / ; IF, AND, OR, NOT, ROUND, ABS, MIN, MAX, SUM, AVERAGE, LEN, UPPER, LOWER, CONCAT.

ANALYSIS (for "analyze")
{"func":"sum|average|min|max|count|median|std|count_distinct|top|bottom|describe",
 "column":"Sales","group_by":"Region","where":[...],"n":5}
For "who/which has the highest/lowest X" use {"func":"top"|"bottom","column":"X","n":1}.

EXAMPLES
"can you make me a budget sheet?" -> {"action":"create","source":"none"}
"(process this file)" with a file -> {"action":"extract","source":"file"}
"what's in this image?" / "describe this pdf" with a file -> {"action":"answer"}
"convert this image to excel" with a file -> {"action":"extract","source":"file"}
"remove Sara" with a workbook -> {"action":"edit","operations":[{"op":"remove_rows","where":[{"column":"Name","op":"==","value":"Sara"}]}]}
"average salary by department?" -> {"action":"analyze","analysis":[{"func":"average","column":"Salary","group_by":"Department"}]}

STYLE: theme is one of blue, pink, green, orange, purple, teal, brown, dark (map colour
words: red->pink, navy->blue, black->dark). chart_type is bar, line or pie (leave null to let SheetAgent pick the best chart for the
data). focus_column: the exact column the user wants the dashboard/chart based on
("dashboard according to CGPA" -> "CGPA"), else null. Set theme/chart_type only
when the user mentions them. Set wants_style_picker=true only if the user asks to choose
a style/theme from options.

Return JSON:
{"action":"...","operations":[],"analysis":[],"clarification_question":null,
 "title":null,"theme":null,"chart_type":null,"focus_column":null,"wants_style_picker":false,
 "source":"none|message|file|workbook","summary":"one short sentence of what you will do"}"""


def _context_block(
    message: str,
    history: list,
    workbook: Optional[Workbook],
    file_info: Optional[dict],
) -> str:
    parts = []
    if history:
        lines = [f"{t.role.upper()}: {t.content[:600]}" for t in history]
        parts.append("RECENT CONVERSATION:\n" + "\n".join(lines))
    if file_info:
        parts.append(
            "UPLOADED FILE: "
            + json.dumps({k: file_info.get(k) for k in
                          ("name", "type", "extracted", "row_count", "columns")}, default=str)
        )
        if file_info.get("text_preview"):
            parts.append("FILE CONTENT PREVIEW:\n" + file_info["text_preview"][:1500])
    else:
        parts.append("UPLOADED FILE: none")
    if workbook and workbook.columns:
        preview = workbook.rows[:5]
        parts.append(
            f"ACTIVE WORKBOOK: title={workbook.title!r}, {len(workbook.rows)} rows, "
            f"columns={workbook.columns}, summary_rows={workbook.summary_rows}, "
            f"theme={workbook.theme_id}, chart={workbook.chart_type}\n"
            f"First rows: {json.dumps(preview, default=str)[:1500]}"
        )
    else:
        parts.append("ACTIVE WORKBOOK: none")

    msg = message if len(message) <= 6000 else (
        message[:5000] + f"\n...[{len(message) - 5000} more characters of pasted data]")
    parts.append(f"LATEST USER MESSAGE:\n{msg}")
    return "\n\n".join(parts)


async def route(
    message: str,
    *,
    history: list,
    workbook: Optional[Workbook],
    file_info: Optional[dict],
    has_inline_data: bool,
) -> RouterDecision:
    from app.agents.quota_helper import is_quota_error
    from app.services.gemini_service import LLMProviderError, gemini_service

    prompt = _context_block(message, history, workbook, file_info)
    try:
        raw = await gemini_service.analyze_json(prompt, system=_SYSTEM)
        if isinstance(raw, list):  # some models wrap the object in a list
            raw = raw[0] if raw and isinstance(raw[0], dict) else {}
        decision = RouterDecision.model_validate(raw)
        decision = _sanity(decision, workbook, file_info, message)
        logger.info("[Router] %s ops=%d analysis=%d | %s", decision.action,
                    len(decision.operations), len(decision.analysis), decision.summary[:100])
        return decision
    except LLMProviderError as e:
        if is_quota_error(e):
            raise
        logger.warning("[Router] LLM unavailable, using keyword fallback: %s", e)
        reason = "unavailable"
    except (ValidationError, ValueError) as e:
        logger.warning("[Router] Invalid router output, using keyword fallback: %s", e)
        reason = "unparsed"
    return fallback_route(message, workbook=workbook, has_file=bool(file_info),
                          has_inline_data=has_inline_data, reason=reason)


_STYLE_WORDS = ("theme", "colour", "color", "style", "look", "red", "navy", "black", "grey",
                "gray", "violet", "gold", "yellow", "cyan", *THEME_IDS)
_DESC_CUES = r"\b(highest|largest|biggest|most|descending|desc|high to low|top first|best first|z to a)\b"
_ASC_CUES = r"\b(lowest first|smallest first|ascending|asc|low to high|a to z)\b"
_NUMERIC_QUESTION = ("total", "sum", "average", "avg", "mean", "median", "highest", "lowest",
                     "max", "maximum", "min", "minimum", "how many", "count", "best", "worst",
                     "top", "bottom", "most", "least")


def _repair_edit_ops(d: RouterDecision, lower: str) -> None:
    """Fix common small-model mistakes in edit plans, using the user's own words."""
    styled = any(re.search(rf"\b{w}\b", lower) for w in _STYLE_WORDS)
    charted = bool(re.search(r"\b(chart|graph|dashboard|plot|visuali[sz]e|visual)\b", lower))
    theme = _find(lower, THEME_IDS) or (d.theme if styled else None)
    chart = (_find(lower, CHART_TYPES) or d.chart_type) if charted else None

    # Drop style changes the user did not ask for.
    d.operations = [o for o in d.operations
                    if not (o.op == "set_theme" and not styled)
                    and not (o.op == "set_chart" and not charted)]
    # Restore style changes the model dropped ("make it green with a pie chart").
    present = {o.op for o in d.operations}
    if theme and "set_theme" not in present:
        d.operations.append(SheetOp(op="set_theme", theme=theme))
    if chart and "set_chart" not in present:
        d.operations.append(SheetOp(op="set_chart", chart_type=chart))
    if d.title and "set_title" not in present and re.search(r"\b(title|rename the (sheet|workbook))\b", lower):
        d.operations.append(SheetOp(op="set_title", title=d.title))
    # "sort by total, highest first" must be descending.
    if re.search(_DESC_CUES, lower) and not re.search(_ASC_CUES, lower):
        for o in d.operations:
            if o.op == "sort":
                o.ascending = False


def _is_content_question(message: str) -> bool:
    lower = message.lower().strip()
    asks = lower.endswith("?") or lower.startswith(_QUESTION_START + ("describe", "summarize", "summarise"))
    wants_sheet = any(w in lower for w in ("extract", "convert", "excel", "sheet", "table", "spreadsheet"))
    return asks and not wants_sheet


def _sanity(d: RouterDecision, workbook: Optional[Workbook], file_info: Optional[dict],
            message: str = "") -> RouterDecision:
    """Repair decisions that cannot work with the current state."""
    has_wb = bool(workbook and workbook.columns)
    lower = message.lower()
    if d.action == "edit" and not has_wb:
        d.action = "extract" if file_info else "create"
    if d.action == "edit":
        _repair_edit_ops(d, lower)
        if not d.operations:
            d.action = "ask_clarification"
            d.clarification_question = d.clarification_question or (
                "What exactly should I change in the sheet? For example: "
                "\"add a Total column\", \"sort by Sales descending\" or \"remove row 3\".")
    if d.action == "answer" and has_wb and any(re.search(rf"\b{w}\b", lower) for w in _NUMERIC_QUESTION):
        # Numbers must come from exact computation, not from the model's arithmetic.
        d.action = "analyze"
    if d.action == "analyze" and not has_wb:
        d.action = "answer"
    if d.action == "analyze" and not d.analysis:
        d.analysis = [AnalysisSpec(func="describe")]
    if d.action == "extract" and not file_info:
        d.action = "create"
    if d.action == "extract" and _is_content_question(message):
        d.action = "answer"  # "what's in this image?" is a question, not an extraction
    if d.action == "ask_clarification" and not d.clarification_question:
        d.clarification_question = "Could you tell me a bit more about what you need?"
    return d


# ═══════════════════════════════════════════════════════════════════════════
#  Keyword fallback (no LLM available)
# ═══════════════════════════════════════════════════════════════════════════

_CREATE_WORDS = ("create", "make", "build", "generate", "template", "sheet", "workbook",
                 "excel", "spreadsheet", "report", "tracker", "dashboard", "invoice",
                 "budget", "inventory", "marksheet", "table")
_EDIT_WORDS = ("add", "remove", "delete", "rename", "sort", "filter", "update", "change",
               "replace", "insert", "drop", "duplicate", "column", "row")
_ANALYZE_WORDS = ("average", "total", "sum", "max", "min", "count", "highest", "lowest",
                  "how many", "mean", "median", "compare", "trend", "top")
_QUESTION_START = ("what", "who", "how", "why", "when", "where", "which", "is ", "are ",
                   "do you", "does", "tell me", "explain")


def fallback_route(message: str, *, workbook: Optional[Workbook], has_file: bool,
                   has_inline_data: bool, reason: str = "unavailable") -> RouterDecision:
    lower = message.lower().strip()
    has_wb = bool(workbook and workbook.columns)
    asks = lower.endswith("?") or lower.startswith(_QUESTION_START)
    polite_request = bool(re.match(r"^(can|could|would|will|please)\b", lower))

    def d(action: str) -> RouterDecision:
        return RouterDecision(action=action, via="fallback",
                              theme=_find(lower, THEME_IDS), chart_type=_find(lower, CHART_TYPES))

    if has_inline_data:
        return d("create")
    if has_file and (lower in ("", "(process this file)") or any(
            w in lower for w in ("extract", "convert", "process", "read", "this file",
                                 "this image", "this pdf", *_CREATE_WORDS))):
        return d("extract")
    if has_wb and any(w in lower for w in _ANALYZE_WORDS) and (asks or "?" in lower):
        return d("answer")  # no LLM to plan analysis; answer with profile context
    if any(w in lower for w in _CREATE_WORDS) and (polite_request or not asks):
        return d("create")
    if has_wb and any(w in lower for w in _EDIT_WORDS):
        question = (
            "The AI service is unavailable right now, so I can't apply edits. "
            "Please try again in a minute."
            if reason == "unavailable" else
            "I couldn't work out that change. Could you rephrase it? For example: "
            "\"add a column Line Total = [Qty] * [Price]\" or \"remove row 3\".")
        return RouterDecision(action="ask_clarification", via="fallback",
                              clarification_question=question)
    return d("answer")


def _find(text: str, options) -> Optional[str]:
    for o in options:
        if re.search(rf"\b{o}\b", text):
            return o
    return None


def has_inline_data(msg: str) -> bool:
    """Cheap check: does the message contain pasted tabular data?"""
    lines = [l for l in msg.strip().splitlines() if l.strip()]
    digits = any(ch.isdigit() for ch in msg)
    if len(lines) >= 3 and digits and sum(
            1 for l in lines if re.search(r"[,\t|]|\s{2,}|\d", l)) >= 3:
        return True
    return msg.count(",") >= 6 and digits
