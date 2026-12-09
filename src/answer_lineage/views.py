"""The asker view and the reviewer view of one run, written from the gate's receipt log.

The asker view holds the question, the agent's written answer (its wording not checked, its
numbers checked against the result), the result, and each assumption in plain words with its tag:
certified, you said, or the agent's choice. The reviewer view holds the same, then the flags to
judge, the final query, every earlier answer the agent replaced, and the whole trail: glossary
searches, lookups, questions and replies, and exploration queries, in the order they happened.

The last answer of a run is its answer. Every value from the dataset or an agent is escaped. The
gate serves both pages to the asker (`GET /runs/<run id>/asker` and `/reviewer`).
"""

import json
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

from answer_lineage.glossary import Glossary
from answer_lineage.prose import NOTED
from answer_lineage.receipt import UNTRUSTED_CLOSE, UNTRUSTED_OPEN

AGENT_NAMES = {"claude": "Claude", "codex": "Codex"}
"""The agents, by the name their token and a runner's claim give them, and the name pages show."""
_TAG_WORDS = {
    "certified": "Certified",
    "you said": "You said",
    "you said, not confirmed": "You said, not confirmed",
    "agent's choice": "Agent's choice",
}
_PART_WORDS = {
    "rate: on top": "Counted as meeting the measure",
    "rate: underneath": "Counted underneath",
    "period": "Period",
    "filter": "Which flights",
    "grouping": "Broken down by",
    "join": "Joined with",
    "counting": "Counting",
}

_STYLE = """
:root { color-scheme: light; --ink: #1d2433; --muted: #5b6474; --line: #dde2ea;
  --flag: #b42318; --flag-soft: #fdeceb; --ok: #1f6f43; --chip: #eef2f7; }
body { background: #ffffff; color: var(--ink); margin: 0;
  font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
main { max-width: 860px; margin: 0 auto; padding: 32px 24px 64px; }
h1 { font-size: 22px; margin: 0 0 4px; } h2 { font-size: 16px; margin: 32px 0 8px; }
.muted { color: var(--muted); } .flag { color: var(--flag); } .ok { color: var(--ok); }
.answer { border: 1px solid var(--line); border-radius: 8px; padding: 12px 16px; }
table { border-collapse: collapse; width: 100%; font-size: 14px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line);
  vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
code, pre { font: 13px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace; }
pre { background: #f6f8fa; border: 1px solid var(--line); border-radius: 6px; padding: 10px;
  overflow-x: auto; white-space: pre-wrap; }
.tag { background: var(--chip); border-radius: 4px; padding: 1px 6px; font-size: 13px;
  white-space: nowrap; }
.flags li { background: var(--flag-soft); border-radius: 6px; padding: 6px 10px; margin: 4px 0;
  list-style: none; }
ol.trail { padding-left: 20px; } ol.trail li { margin: 10px 0; }
"""


class RunNotAnswered(Exception):
    """The run has no answer call in the log."""


def asker_view(lines: Sequence[Mapping[str, Any]], glossary: Glossary) -> str:
    answer = _last_answer(lines)
    body = [
        f"<h1>{escape(answer['question'])}</h1>",
        f'<p class="muted">Run {escape(answer["run_id"])} · answered by '
        f"{AGENT_NAMES[answer['agent']]}</p>",
        *_answer_parts(answer, lines, glossary),
    ]
    return _page("Answer", body)


def reviewer_view(lines: Sequence[Mapping[str, Any]], glossary: Glossary) -> str:
    answer = _last_answer(lines)
    comparison = answer["comparison"]
    flags = list(comparison["flags"]) + [
        f"{_PART_WORDS[a['part']]}: {flag}"
        for a in comparison["assumptions"]
        for flag in a["flags"]
    ]
    flags += [
        f"The written answer says {number['written']}, which is not in the result"
        + (f" (it appears in the {', '.join(number['also_in'])})" if number["also_in"] else "")
        for number in answer["prose"]
        if _flagged(number)
    ]
    earlier = [line for line in lines if line["kind"] == "answer" and line is not answer]
    body = [
        f"<h1>{escape(answer['question'])}</h1>",
        f'<p class="muted">Reviewer view · run {escape(answer["run_id"])} · answered by '
        f"{AGENT_NAMES[answer['agent']]} · {len(flags)} flag{'s' if len(flags) != 1 else ''}</p>",
        "<h2>Flags to judge</h2>",
        _list(flags, "flags") if flags else '<p class="ok">No flags.</p>',
        *_answer_parts(answer, lines, glossary),
        "<h2>Final query</h2>",
        f"<pre>{escape(answer['sql'])}</pre>",
    ]
    if earlier:
        body.append("<h2>Earlier answers the agent replaced</h2>")
        body += [f"<pre>{escape(line['sql'])}</pre>" for line in earlier]
    body += ["<h2>Trail</h2>", '<ol class="trail">', *map(_trail_item, lines), "</ol>"]
    return _page("Reviewer view", body)


def _flagged(number: Mapping[str, Any]) -> bool:
    """Whether a written number is flagged: in no result value, the measure's definition nor the
    final query."""
    return not number["matched"] and not NOTED.intersection(number["also_in"])


def _last_answer(lines: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    answers = [line for line in lines if line["kind"] == "answer"]
    if not answers:
        raise RunNotAnswered("the run has no answer")
    return answers[-1]


def _answer_parts(
    answer: Mapping[str, Any], lines: Sequence[Mapping[str, Any]], glossary: Glossary
) -> list[str]:
    prose = answer["prose"]
    flagged = [number["written"] for number in prose if _flagged(number)]
    noted = [
        f"{number['written']} ({', '.join(s for s in number['also_in'] if s in NOTED)})"
        for number in prose
        if not number["matched"] and not _flagged(number)
    ]
    checked = len(prose)
    matched = sum(1 for number in prose if number["matched"])
    if not checked:
        numbers = "It writes no number to check."
    elif matched == checked:
        numbers = f'<span class="ok">Every number in it ({checked}) is in the result.</span>'
    else:
        numbers = ""
        if flagged:
            numbers += (
                f'<span class="flag">Not in the result: {escape(", ".join(flagged))}.</span> '
            )
        if noted:
            numbers += f"From the definition or query, not the result: {escape(', '.join(noted))}. "
        numbers += f"{matched} of {checked} numbers match it."
    # Answers the gate recorded before it took a decline carry no `declined`.
    declined = answer.get("declined", False)
    parts = [
        "<h2>The agent's answer</h2>",
        *(
            [
                "<p><strong>The agent declined: it says the data cannot answer the "
                "question.</strong></p>"
            ]
            if declined
            else []
        ),
        f'<div class="answer">{escape(answer["text"])}</div>',
        f'<p class="muted">Its wording and verdict are not checked. {numbers}</p>',
        "<h2>Result</h2>",
        _rows_table(_rows(answer["answer"])),
        "<h2>What the answer assumes</h2>",
    ]
    comparison = answer["comparison"]
    if comparison["measure"] is not None:
        measure = next(m for m in glossary.measures if m.name == comparison["measure"])
        parts.append(
            f"<p>Measure: <strong>{escape(measure.name)}</strong> (certified): "
            f"{escape(measure.definition)}</p>"
        )
    else:
        parts.append("<p>Measure: none certified; the agent chose how to compute it.</p>")
    replies = {line.get("question_id"): line for line in lines if line["kind"] == "ask"}
    rows = [
        "<tr><th>Part</th><th>Assumption</th><th>From</th></tr>",
        *(_assumption_row(a, replies, glossary) for a in comparison["assumptions"]),
    ]
    parts.append(f"<table>{''.join(rows)}</table>")
    return parts


def _assumption_row(
    assumption: Mapping[str, Any], replies: Mapping[Any, Mapping[str, Any]], glossary: Glossary
) -> str:
    source = f'<span class="tag">{_TAG_WORDS[assumption["tag"]]}</span>'
    asked = replies.get(assumption.get("question_id"))
    if asked is not None:
        source += (
            f'<br><span class="muted">asked “{escape(asked["question"])}”, '
            f"reply “{escape(asked['reply']['words'])}”</span>"
        )
    notes = "".join(
        f'<br><span class="muted">{escape(note)}</span>' for note in assumption["notes"]
    )
    words = _plain(assumption["sql"], assumption["columns"], glossary)
    return (
        f"<tr><td>{_PART_WORDS[assumption['part']]}</td><td>{words}{notes}</td>"
        f"<td>{source}</td></tr>"
    )


def _plain(sql: str, columns: Sequence[str], glossary: Glossary) -> str:
    """The fragment, with each column it reads named by the glossary term that lists it."""
    named = []
    for column in columns:
        term = next(
            (t.name for t in glossary.terms if any(c.endswith(f".{column}") for c in t.columns)),
            None,
        )
        if term is not None:
            named.append(f"{escape(term)} ({escape(column)})")
    terms = f'<br><span class="muted">{"; ".join(named)}</span>' if named else ""
    return f"<code>{escape(sql)}</code>{terms}"


def _rows(enveloped: str) -> list[dict[str, Any]]:
    """The rows inside an untrusted-data envelope."""
    lines = enveloped.splitlines()
    if not lines or lines[0] != UNTRUSTED_OPEN or lines[-1] != UNTRUSTED_CLOSE:
        raise ValueError("the answer is not one untrusted-data envelope")
    return [json.loads(line) for line in lines[1:-1]]


def _rows_table(rows: Sequence[Mapping[str, Any]]) -> str:
    if not rows:
        return '<p class="muted">The query returned no rows.</p>'
    columns = list(rows[0])
    head = "".join(f"<th>{escape(str(column))}</th>" for column in columns)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(str(row.get(c)))}</td>" for c in columns) + "</tr>"
        for row in rows
    )
    return f"<table><tr>{head}</tr>{body}</table>"


def _trail_item(line: Mapping[str, Any]) -> str:
    kind = line["kind"]
    at = f'<span class="muted">{escape(line["at"])}</span>'
    if kind == "search":
        found = ", ".join(line["entries"]) or "nothing"
        return f"<li>{at} Glossary search “{escape(line['words'])}”: {escape(found)}</li>"
    if kind == "lookup":
        return f"<li>{at} Lookup <code>{escape(line['subject'])}</code></li>"
    if kind == "ask":
        options = "".join(f"<li>{escape(option)}</li>" for option in line["options"])
        reply = line["reply"]
        picked = "own words" if reply["option"] is None else f"option {reply['option']}"
        return (
            f"<li>{at} Asked “{escape(line['question'])}”<ol>{options}</ol>"
            f"Reply ({picked}): “{escape(reply['words'])}”</li>"
        )
    if kind == "query":
        sql = line.get("receipt", {}).get("sql", "")
        return f"<li>{at} Exploration query, {line['row_count']} rows<pre>{escape(sql)}</pre></li>"
    if kind == "answer":
        return f"<li>{at} Answer with this query<pre>{escape(line['sql'])}</pre></li>"
    return f"<li>{at} {escape(kind)}</li>"


def _list(items: Sequence[str], css: str) -> str:
    return f'<ul class="{css}">' + "".join(f"<li>{escape(item)}</li>" for item in items) + "</ul>"


def _page(title: str, body: Sequence[str]) -> str:
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body><main>{''.join(body)}</main></body></html>\n"
    )
