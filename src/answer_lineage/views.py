"""The asker view and the reviewer page of one run, written from the gate's receipt log.

The asker view holds the question and the agent's answer, each written number marked:
highlighted when it is in the final query's result, dotted when not, and tinted amber when it comes
from a figure no certified measure covers. Under the answer come the line that says what was
checked, the tags, what the answer rests on, and the numbers.

The reviewer page judges the same answer. It shows the count of flags and the count of numbers
not in the result, apart, and every question the agent asked. Its table sets what was asked
beside what is defined and what was executed, each flag in its row. Then come the answer with
what code did not check, the result, the final query, the earlier answers the agent replaced,
and every step. A declined run shows the agent's text and its evidence before the rest.

The last answer of a run is its answer. Every value from a person, an agent or the dataset is
escaped. Each page carries the app's stylesheet and a short script, and loads nothing else. The
gate serves both pages to the asker's token (`GET /runs/<run id>/asker` and `/reviewer`), and the
app serves them at `/runs/<run id>/views/<view>`.
"""

import difflib
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote

from answer_lineage.glossary import Calculation, Glossary, Measure
from answer_lineage.parts import (
    STATUS_WORDS,
    Uncertified,
    answer_text_html,
    check_line,
    figure_sql,
    glossary_terms,
    measure_checks,
    numbers_html,
    rate_of,
    rates_of,
    rests_html,
    rows_table,
    sql_html,
    status_html,
    steps_html,
    tags_html,
    time_html,
    uncertified_numbers,
)
from answer_lineage.prose import NOTED

Line = Mapping[str, Any]

AGENT_NAMES = {"claude": "Claude", "codex": "Codex"}
"""The agents, by the name their token and a runner's claim give them, and the name pages show."""

STYLESHEET = "".join(
    (Path(__file__).parent / "style" / name).read_text(encoding="utf-8")
    for name in ("tokens.css", "app.css")
)
"""The pages' styles: tokens.css, then app.css."""

_PART_WORDS = {
    "rate: on top": "Counted as meeting the measure",
    "rate: underneath": "Counted underneath",
    "figure": "Figure",
    "period": "Period",
    "filter": "Which flights",
    "grouping": "Broken down by",
    "join": "Joined with",
    "counting": "Counting",
}
_ELSEWHERE = {
    "earlier query": "in an earlier query's result",
    "question": "in the question",
    "asker's replies": "in the asker's replies",
    "measure definition": "in the certified definition",
    "final query": "in the final query",
}
_WORDS_AND_SPACES = re.compile(r"(\s+)")

# Localizes each time by its data-form, and scrolls from a number or tag to what it points at:
# the number's row (#num-<i>) or, lacking one, the number check (#sec-nums), or a tag's section.
_SCRIPT = """
(function () {
  var forms = {
    minute: {hour: '2-digit', minute: '2-digit'},
    second: {hour: '2-digit', minute: '2-digit', second: '2-digit'},
    day: {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'}
  };
  document.querySelectorAll('time[data-form]').forEach(function (t) {
    var d = new Date(t.getAttribute('datetime'));
    var form = forms[t.getAttribute('data-form')];
    if (form && !isNaN(d)) t.textContent = d.toLocaleString([], form);
  });
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-num],[data-go],[data-copy]');
    if (!b) return;
    if (b.hasAttribute('data-copy')) {
      navigator.clipboard.writeText(b.getAttribute('data-copy'));
      return;
    }
    var num = b.getAttribute('data-num');
    var row = num === null ? null : document.getElementById('num-' + num);
    var go = b.getAttribute('data-go') || 'nums';
    var target = row || document.getElementById('sec-' + go);
    document.querySelectorAll('tr.hit').forEach(function (r) { r.classList.remove('hit'); });
    if (row) row.classList.add('hit');
    if (target) target.scrollIntoView({behavior: 'smooth', block: 'center'});
  });
})();
"""


class RunNotAnswered(Exception):
    """The run has no answer call in the log."""


def asker_view(lines: Sequence[Line], glossary: Glossary) -> str:
    answer = _last_answer(lines)
    agent = AGENT_NAMES[answer["agent"]]
    declined = answer.get("declined", False)
    status = "declined" if declined else "answered"
    lead = (
        f'<div class="lead">{escape(agent)} says this data can\'t answer the question.</div>'
        if declined
        else ""
    )
    prose = answer["prose"]
    top = (
        '<a class="brand" href="/">answer-lineage</a>'
        f'<span class="ttl">{escape(answer["question"])}</span>'
        f"{status_html(status, STATUS_WORDS[status])}"
    )
    body = (
        f'<div class="me">{escape(answer["question"])}</div>'
        f'<div class="bot"><div class="from">{escape(agent)}</div>{lead}'
        f"{answer_text_html(answer)}{check_line(prose, agent)}"
        f"{tags_html(answer, lines, agent)}</div>"
        '<section class="card" id="sec-rests"><h2>What this answer rests on</h2>'
        f"{rests_html(answer, lines, glossary, agent)}</section>"
        '<section class="card" id="sec-nums"><h2>The numbers</h2>'
        f"{numbers_html(answer, agent)}</section>"
    )
    return _page(answer["question"], top, body)


def reviewer_view(lines: Sequence[Line], glossary: Glossary, *, asked_here: bool = False) -> str:
    """The reviewer's page. `asked_here` marks a run asked from the browser, whose question page
    exists, so the top bar links back to it."""
    answer = _last_answer(lines)
    agent = AGENT_NAMES[answer["agent"]]
    declined = answer.get("declined", False)
    asks = [line for line in lines if line["kind"] == "ask"]
    question = escape(answer["question"])
    back = ""
    if asked_here:
        href = escape(f"/runs/{quote(answer['run_id'], safe='')}")
        back = f'<a class="back" href="{href}">← The question</a>'
    top = (
        '<a class="brand" href="/">answer-lineage</a>'
        f"{back}"
        f'<span class="ttl">Review: {question}</span>'
    )
    header = _header(answer, agent, declined)
    asked = _asked(asks, agent)
    table = _asked_defined_executed(answer, answer["question"], asks, glossary, agent)
    text = _answer(answer, agent, declined)
    result = _card("Result", rows_table(answer["answer"]))
    final = _card("Final query", sql_html(answer["sql"]))
    if declined:
        blocks = [header, text, result, final, asked, table]
    else:
        blocks = [header, asked, table, text, result, final]
    blocks.append(_earlier(lines, answer))
    steps = f"Everything {escape(agent)} did · {_count(len(lines), 'step')}"
    blocks.append(_card(steps, steps_html(lines, glossary, agent, "reviewer")))
    return _page(f"Review: {answer['question']}", top, "".join(blocks))


def _last_answer(lines: Sequence[Line]) -> Line:
    answers = [line for line in lines if line["kind"] == "answer"]
    if not answers:
        raise RunNotAnswered("the run has no answer")
    return answers[-1]


def _not_in_result(number: Mapping[str, Any]) -> bool:
    """Whether a written number is in no result value, the measure's definition nor the final
    query."""
    return not number["matched"] and not NOTED.intersection(number["also_in"])


def _when(answer: Line) -> str:
    """When the question was asked, from the UTC stamp every run id starts with; when the id has
    none, the time the answer was written, said so."""
    try:
        asked = datetime.strptime(answer["run_id"][:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return f"<span>Answered {time_html(answer['at'], 'day')}</span>"
    return f"<span>Asked {time_html(asked.isoformat(), 'day')}</span>"


def _header(answer: Line, agent: str, declined: bool) -> str:
    """The question; the status, when it was asked, the agent and the run id; and the count of
    flags and of numbers not in the result, apart."""
    comparison = answer["comparison"]
    flags = len(comparison["flags"]) + sum(len(a["flags"]) for a in comparison["assumptions"])
    missing = sum(1 for number in answer["prose"] if _not_in_result(number))
    counts = [_count(flags, "flag") if flags else "No flags"]
    if missing:
        counts.append(f"{_count(missing, 'number')} not in the result")
    key, word = ("declined", "Declined") if declined else ("answered", "Answered")
    status = status_html(key, word)
    run_id = escape(answer["run_id"])
    return (
        f"<div><h1>{escape(answer['question'])}</h1>"
        f'<div class="meta">{status}{_when(answer)}<span>{escape(agent)}</span>'
        f'<code>{run_id}</code><button type="button" class="btn" data-copy="{run_id}" '
        f'aria-label="Copy the run id">Copy</button></div>'
        f'<p class="counts">{" · ".join(counts)}</p></div>'
    )


def _asked(asks: Sequence[Line], agent: str) -> str:
    """Every question the agent asked, in order, with the reply and how it was given; the options
    open on demand."""
    if not asks:
        return _card("Asked", f'<p class="empty">{escape(agent)} asked nothing.</p>')
    items = []
    for ask in asks:
        reply, options = ask["reply"], ask["options"]
        picked = reply["option"]
        how = "own words" if picked is None else f"option {picked} of {len(options)}"
        listed = "".join(
            f'<li class="pick">{escape(option)} · picked</li>'
            if number == picked
            else f"<li>{escape(option)}</li>"
            for number, option in enumerate(options, start=1)
        )
        shown = (
            f"<details><summary>{_count(len(options), 'option')}</summary>"
            f'<ol class="ch">{listed}</ol></details>'
            if options
            else ""
        )
        items.append(
            f'<div class="kv"><div>{escape(ask["question"])}</div>'
            f'<div>“{escape(reply["words"])}” <span class="note">· {how}</span></div>{shown}</div>'
        )
    return _card("Asked", "".join(items))


def _asked_defined_executed(
    answer: Line,
    question: str,
    asks: Sequence[Line],
    glossary: Glossary,
    agent: str,
) -> str:
    """A measure line per certified measure the rates are compared with or the agent names and
    the flags about the whole query under them, then one row per assumption: its part (with its
    rate's column when the query has several rates, and a figure's alias), the reply it cites (or
    the asker's question, when that backs it), the certified fragment for its part, the executed
    fragment with its glossary terms, flags and notes, and its source."""
    comparison = answer["comparison"]
    measures = {m.name: m for m in glossary.measures}
    checks = measure_checks(answer)
    parts = [
        _measure_line(measures[check.measure], check.certified, check.reversed, agent)
        for check in checks
    ] or [_measure_line(None, False, False, agent)]
    parts += [_flag(flag, asks) for flag in comparison["flags"]]
    if not comparison["assumptions"]:
        parts.append('<p class="empty">No conditions were found in the final query.</p>')
        return _card("Asked, defined, executed", "".join(parts))
    replies = {ask["question_id"]: ask["reply"]["words"] for ask in asks}
    rates = rates_of(comparison)
    first = measures[checks[0].measure] if checks else None
    rows = []
    for a in comparison["assumptions"]:
        index = rate_of(a)
        rate = None if index is None else rates[index]
        if rate is None:
            measure = first
        else:
            measure = None if rate["measure"] is None else measures[rate["measure"]]
        question_id = a.get("question_id")
        if question_id is not None:
            reply = replies.get(question_id)
        else:
            reply = question if a["tag"] == "you said" else None
        cited = "" if reply is None else f"“{escape(reply)}”"
        executed = f"<code>{escape(a['sql'])}</code>"
        terms = glossary_terms(a["columns"], glossary)
        if terms:
            executed += f'<p class="note">{escape(", ".join(terms))}</p>'
        executed += "".join(_flag(flag, asks) for flag in a["flags"])
        executed += "".join(f'<p class="note">{escape(note)}</p>' for note in a["notes"])
        part = _PART_WORDS[a["part"]]
        if rate is not None and rate["reversed"] and a["part"] == "rate: on top":
            part = "Counted as not meeting the measure"
        if rate is not None and rate["column"] is not None and len(rates) > 1:
            part += f" ({escape(rate['column'])})"
        if a["part"] == "figure" and a.get("column") is not None:
            part += f" ({escape(a['column'])})"
        rows.append(
            f"<tr><td>{part}</td><td>{cited}</td>"
            f"<td>{_defined(a['part'], measure)}</td><td>{executed}</td>"
            f"<td>{_source(a['tag'], agent)}</td></tr>"
        )
    parts.append(
        '<table class="data"><thead><tr><th>Part</th><th>Asked</th><th>Defined</th>'
        f"<th>Executed</th><th>Source</th></tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )
    return _card("Asked, defined, executed", "".join(parts))


def _measure_line(measure: Measure | None, certified: bool, turned: bool, agent: str) -> str:
    """The measure named or found, whether code confirmed it as certified, whether the answer
    counts what it leaves out, and its stored calculation."""
    if measure is None:
        return "<p><b>Measure: none certified</b></p>"
    name = escape(measure.name)
    if turned:
        head = f"Measure: {name}, certified, reversed: this answer counts the flights it does not"
    elif certified:
        head = f"Measure: {name}, certified"
    else:
        head = f"Measure: {name}, named by {escape(agent)}, not confirmed by code"
    calculation = measure.calculation
    stored = (
        f"On top: <code>{escape(calculation.top)}</code> · underneath: "
        f"{_underneath(calculation)} · period: {_period(calculation)}"
    )
    return (
        f'<p><b>{head}</b></p><p class="note">{escape(measure.definition)}</p>'
        f'<p class="note">{stored}</p>'
    )


def _defined(part: str, measure: Measure | None) -> str:
    """The certified fragment for an assumption's part, "No certified measure" for a figure, or
    "Not certified"."""
    if part == "figure":
        return "No certified measure"
    if measure is None:
        return "Not certified"
    calculation = measure.calculation
    if part == "rate: on top":
        return f"<code>{escape(calculation.top)}</code>"
    if part == "rate: underneath":
        return _underneath(calculation)
    if part == "filter":
        return f"Underneath: {_underneath(calculation)}"
    if part == "period":
        return _period(calculation)
    return "Not certified"


def _underneath(calculation: Calculation) -> str:
    if calculation.bottom is None:
        return f"every row of {escape(calculation.table)}"
    return f"<code>{escape(calculation.bottom)}</code>"


def _period(calculation: Calculation) -> str:
    period = f"<code>{escape(calculation.period)}</code>"
    if calculation.period_parts:
        parts = ", ".join(f"<code>{escape(part)}</code>" for part in calculation.period_parts)
        period += f" (or {parts})"
    return period


def _source(tag: str, agent: str) -> str:
    """Where an assumption came from, in words addressed to a third party."""
    return {
        "certified": "Certified",
        "you said": "Asker said",
        "you said, not confirmed": 'Asker said <span class="warn">Not confirmed</span>',
        "agent's choice": f"{escape(agent)}'s choice",
    }[tag]


def _flag(flag: str, asks: Sequence[Line]) -> str:
    """A flag as compare.py wrote it, each question id it names replaced by the question."""
    for ask in asks:
        flag = flag.replace(
            f"question {ask['question_id']}", f"the asker's reply to “{ask['question']}”"
        )
    return f'<div class="flag">{escape(flag)}</div>'


def _answer(answer: Line, agent: str, declined: bool) -> str:
    """The agent's text with its numbers marked, what code did not check, and the number check:
    the numbers not in the result, those noted, and each figure no certified measure covers that
    a number comes from, with its SQL and those numbers."""
    name = escape(agent)
    lead = (
        f'<p class="lead">{name} declined: it says the data cannot answer the question.</p>'
        if declined
        else ""
    )
    prose = answer["prose"]
    missing = [number for number in prose if _not_in_result(number)]
    noted = [number for number in prose if not number["matched"] and not _not_in_result(number)]
    check = _kv("Numbers not in the result", _grouped(missing) or "None")
    if noted:
        check += _kv("Noted", _grouped(noted))
    quoted: dict[Uncertified, list[str]] = {}
    for index, figures in (uncertified_numbers(answer) or {}).items():
        for figure in figures:
            quoted.setdefault(figure, []).append(prose[index]["written"])
    if quoted:
        items = "".join(
            f"<li>{figure_sql(figure)}: {escape(', '.join(dict.fromkeys(written)))}</li>"
            for figure, written in quoted.items()
        )
        check += _kv("Not certified", f'<ul class="own">{items}</ul>')
    return _card(
        f"{name}'s text" if declined else f"{name}'s answer",
        f"{lead}{answer_text_html(answer)}"
        '<div class="box"><b>Not checked by code: the wording and the verdict.</b> In this text, '
        "code checked only the numbers, against the final query's result.</div>"
        f'<div id="sec-nums">{check}</div>',
    )


def _grouped(numbers: Sequence[Mapping[str, Any]]) -> str:
    """Each distinct written number once, with its count when more than one and where else it
    appears."""
    groups: dict[str, tuple[int, Sequence[str]]] = {}
    for number in numbers:
        count, also_in = groups.get(number["written"], (0, number["also_in"]))
        groups[number["written"]] = (count + 1, also_in)
    shown = []
    for written, (count, also_in) in groups.items():
        text = escape(written) + (f" ×{count}" if count > 1 else "")
        places = [_ELSEWHERE[source] for source in also_in if source in _ELSEWHERE]
        if places:
            text += f" ({'; '.join(places)})"
        shown.append(text)
    return ", ".join(shown)


def _earlier(lines: Sequence[Line], answer: Line) -> str:
    """Each answer the agent replaced: its text with the words the final answer changed marked,
    and its query, or that it is the final query."""
    earlier = [line for line in lines if line["kind"] == "answer" and line is not answer]
    if not earlier:
        return ""
    final_sql = " ".join(answer["sql"].split())
    items = []
    for line in earlier:
        query = (
            '<p class="note">Same query as the final answer.</p>'
            if " ".join(line["sql"].split()) == final_sql
            else sql_html(line["sql"])
        )
        items.append(
            f'<div class="kv"><div class="k">Replaced · written at '
            f"{time_html(line['at'], 'second')}</div>"
            f'<div class="say diff">{_changes(line["text"], answer["text"])}</div>{query}</div>'
        )
    return _card("Earlier answers the agent replaced", "".join(items))


def _changes(earlier: str, final: str) -> str:
    """The earlier text with the words the final text dropped struck and those it added
    underlined."""
    old, new = _WORDS_AND_SPACES.split(earlier), _WORDS_AND_SPACES.split(final)
    shown = []
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for op, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        dropped = escape("".join(old[old_start:old_end]))
        added = escape("".join(new[new_start:new_end]))
        if op == "equal":
            shown.append(dropped)
            continue
        if dropped:
            shown.append(f"<del>{dropped}</del>")
        if added:
            shown.append(f"<ins>{added}</ins>")
    return "".join(shown)


def _card(title: str, body: str) -> str:
    return f'<section class="card"><h2>{title}</h2>{body}</section>'


def _kv(key: str, value: str) -> str:
    return f'<div class="kv"><div class="k">{key}</div>{value}</div>'


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _page(title: str, top: str, body: str) -> str:
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light">'
        f"<title>{escape(title)}</title><style>{STYLESHEET}</style></head>"
        f'<body><div class="app"><header class="top">{top}</header>'
        f'<main class="doc"><div>{body}</div></main></div>'
        f"<script>{_SCRIPT}</script></body></html>\n"
    )
