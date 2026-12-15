"""HTML fragments the run page, the asker view and the reviewer page share, read from the gate's
receipt lines (`Gate._record`: search, lookup, ask, query, answer).

Every value from a person, an agent or the dataset is escaped. The fragments use the classes of
`style/app.css`. `agent` is always the agent's name as pages show it ("Claude"). `voice` says who
reads: "asker" addresses the person who asked ("you said"), "reviewer" a third party ("the asker
said").
"""

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from html import escape
from typing import Any, Literal, NamedTuple

from answer_lineage.compare import NO_CERTIFIED_MEASURE
from answer_lineage.glossary import Glossary
from answer_lineage.prose import number_spans, stating_columns, written_numbers
from answer_lineage.receipt import UNTRUSTED_CLOSE, UNTRUSTED_OPEN

Line = Mapping[str, Any]
Voice = Literal["asker", "reviewer"]
TimeForm = Literal["minute", "second", "day"]

STATUS_WORDS = {
    "queued": "Waiting to start",
    "starting": "Starting the warehouse",
    "working": "Working",
    "waiting": "Waiting for you",
    "answered": "Answered",
    "declined": "Can't answer",
    "failed": "Failed",
}
"""A run's status, by its key, in the asker's words."""

_TIME_FORMS: dict[TimeForm, str] = {
    "minute": "%H:%M UTC",
    "second": "%H:%M:%S UTC",
    "day": "%d %b %H:%M UTC",
}
_ALSO_IN = {
    "question": "your question",
    "asker's replies": "your replies",
    "measure definition": "the certified definition",
    "final query": "the final query",
}
# Where a clause of a query starts, outside quoted text: each starts a new line when shown.
_CLAUSE = re.compile(
    r"'(?:[^']|'')*'|\"[^\"]*\"|`[^`]*`"
    r"|\s+(?P<clause>\b(?:FROM|WHERE|GROUP\s+BY|ORDER\s+BY|HAVING|QUALIFY|LIMIT|UNION(?:\s+ALL)?"
    r"|(?:(?:LEFT|RIGHT|FULL|INNER|CROSS)\s+)?(?:OUTER\s+)?JOIN)\b)",
    re.IGNORECASE,
)


def status_html(key: str, label: str) -> str:
    """A status dot and word; `key` is queued, working, waiting, answered, declined or failed."""
    return f'<span class="st {escape(key)}">{escape(label)}</span>'


def time_html(at: str, form: TimeForm = "minute") -> str:
    """A time element in UTC, which the page's script rewrites in the reader's zone by its
    `data-form`: minute (20:42), second (20:42:02) or day (9 Dec 20:42)."""
    try:
        moment = datetime.fromisoformat(at)
    except ValueError:
        return escape(at)
    shown = moment.strftime(_TIME_FORMS[form])
    return f'<time datetime="{escape(at)}" data-form="{form}">{shown}</time>'


def envelope_rows(enveloped: str) -> list[dict[str, Any]]:
    """The rows inside an untrusted-data envelope; raise ValueError when it is not one."""
    lines = enveloped.splitlines()
    if len(lines) < 2 or lines[0] != UNTRUSTED_OPEN or lines[-1] != UNTRUSTED_CLOSE:
        raise ValueError("not one untrusted-data envelope")
    return [json.loads(line) for line in lines[1:-1]]


def rows_table(enveloped: str) -> str:
    """The rows of an untrusted-data envelope as a scrolling table, values as returned."""
    rows = envelope_rows(enveloped)
    if not rows:
        return '<p class="empty">No rows.</p>'
    columns = list(rows[0])
    head = "".join(f"<th>{escape(str(column))}</th>" for column in columns)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(_value(row.get(c)))}</td>" for c in columns) + "</tr>"
        for row in rows
    )
    return (
        f'<div class="tw"><table class="mini"><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def sql_html(sql: str) -> str:
    """A query in a pre block, each clause on its own line."""
    lines = _CLAUSE.sub(lambda m: "\n" + m["clause"] if m["clause"] else m[0], sql.strip())
    return f"<pre>{escape(lines)}</pre>"


_TABLE_RULE = re.compile(r"\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?")
_BULLET = re.compile(r"[-*•]\s+")
_NUMBERED = re.compile(r"\d+[.)]\s+")


class Uncertified(NamedTuple):
    """A figure or rate of the final query that no certified measure covers, by its column."""

    column: str
    """Its alias in the select list, the name of its column in the result."""
    sql: str


def uncertified_numbers(answer: Line) -> dict[int, list[Uncertified]] | None:
    """The written numbers of an answer line that come from a figure or rate no certified measure
    covers, by their index in its `prose`, each with the figures it comes from; None when the
    numbers found in its text do not line up with `prose` (a record written before a checker
    change).

    A number matched in the final query's result comes from every result column holding a value
    it states, in any row, by the number check's own rule. It is marked when each of those
    columns is the alias of a figure or rate flagged `NO_CERTIFIED_MEASURE`, and it writes every
    digit of one of those values (`15` for 15.5 is a rounding, likely a number of the agent's
    own, like the 15 minutes that make a flight late); a number that also states a value of any
    other column (a certified rate, a count) is not, since it may be that one. A flagged figure
    or rate that is not a result column (no alias, or computed inside a subquery or CTE) marks no
    number."""
    text, prose = answer["text"], answer["prose"]
    if not _lined_up(text, prose):
        return None
    figures, _ = _uncertified_figures(answer)
    rows = envelope_rows(answer["answer"])
    marked: dict[int, list[Uncertified]] = {}
    for index, (number, written) in enumerate(zip(prose, written_numbers(text), strict=True)):
        if not number["matched"]:
            continue
        columns = {column.lower() for column in stating_columns(written, rows)}
        exact = {column.lower() for column in stating_columns(written, rows, every_digit=True)}
        if columns and exact and columns <= figures.keys():
            marked[index] = [figure for key, figure in figures.items() if key in columns]
    return marked


def _uncertified_figures(answer: Line) -> tuple[dict[str, Uncertified], int]:
    """The figures and rates of an answer's final query flagged `NO_CERTIFIED_MEASURE` that are
    result columns, by lowercased column, and how many flagged ones are not."""
    comparison = answer["comparison"]
    rates = rates_of(comparison)
    rows = envelope_rows(answer["answer"])
    result_columns = {column.lower() for row in rows for column in row}
    figures: dict[str, Uncertified] = {}
    untied = 0
    for assumption in comparison["assumptions"]:
        if NO_CERTIFIED_MEASURE not in assumption["flags"]:
            continue
        index = rate_of(assumption)
        if index is None:
            column, sql = assumption.get("column"), assumption["sql"]
        else:
            column, sql = rates[index]["column"], rates[index]["sql"]
        if column is None or column.lower() not in result_columns:
            untied += 1
        else:
            figures.setdefault(column.lower(), Uncertified(column, sql))
    return figures, untied


def _lined_up(text: str, prose: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the numbers found in `text` are those `prose` records, in the same order."""
    spans = number_spans(text)
    return len(spans) == len(prose) and all(
        text[start:end] == number["written"] and "\n" not in number["written"]
        for (start, end), number in zip(spans, prose, strict=True)
    )


UNCERTIFIED_KEY = "Amber numbers are not certified; tap one for its SQL."
"""The line under an answer with a number from a figure no certified measure covers."""


def answer_text_html(answer: Line) -> str:
    """An answer line's text, its formatting rendered after escaping (paragraphs, line breaks,
    bullet and numbered lists, bold, pipe tables; no HTML, links or images), with each written
    number marked: one in the final query's result is a highlighted button with `data-num` set to
    its index in `prose`, any other is dotted. A highlighted number that comes from a figure no
    certified measure covers (`uncertified_numbers`) is tinted amber, explained in a line under
    the text. When the numbers found in the text do not line up with `prose`, the text is shown
    unmarked."""
    text, prose = answer["text"], answer["prose"]
    uncertified = uncertified_numbers(answer)
    marks: dict[int, tuple[int, str]] = {}
    if uncertified is not None:
        for index, ((start, end), number) in enumerate(zip(number_spans(text), prose, strict=True)):
            written = escape(text[start:end])
            if index in uncertified:
                mark = (
                    f'<button type="button" class="n u" data-num="{index}" aria-label="{written}: '
                    f'not certified; where this number came from">{written}</button>'
                )
            elif number["matched"]:
                mark = (
                    f'<button type="button" class="n" data-num="{index}" '
                    f'aria-label="{written}: where this number came from">{written}</button>'
                )
            else:
                mark = f'<span class="d">{written}</span>'
            marks[start] = (end, mark)
    key = f'<p class="note">{UNCERTIFIED_KEY}</p>' if uncertified else ""
    return f'<div class="say">{_Formatted(text, marks).html()}</div>{key}'


def _kind(line: str) -> str:
    """What a line of the agent's text starts: a table row, a list item, prose, or nothing."""
    if not line:
        return "blank"
    if line.startswith("|"):
        return "row"
    if _BULLET.match(line):
        return "bullet"
    if _NUMBERED.match(line):
        return "numbered"
    return "text"


class _Formatted:
    """The agent's text as blocks: paragraphs, lists and tables. Every piece is a range of the raw
    text, so a number mark, keyed by the offset where its number starts, lands inside whichever
    paragraph, item or cell holds it."""

    def __init__(self, text: str, marks: Mapping[int, tuple[int, str]]) -> None:
        self.text = text
        self.marks = marks

    def html(self) -> str:
        groups: list[tuple[str, list[tuple[int, int]]]] = []
        at = 0
        for raw in self.text.split("\n"):
            span = (at, at + len(raw))
            at += len(raw) + 1
            kind = _kind(raw.strip())
            if groups and groups[-1][0] == kind:
                groups[-1][1].append(span)
            else:
                groups.append((kind, [span]))
        blocks = []
        for kind, spans in groups:
            if kind == "row":
                blocks.append(self._table(spans))
            elif kind == "bullet":
                items = "".join(f"<li>{self._inline(*self._after_bullet(s))}</li>" for s in spans)
                blocks.append(f"<ul>{items}</ul>")
            elif kind == "numbered":
                # The item keeps its own "1." so a number the check counted there stays marked.
                items = "".join(f"<li>{self._inline(*span)}</li>" for span in spans)
                blocks.append(f'<ol class="keep">{items}</ol>')
            elif kind == "text":
                blocks.append(f"<p>{'<br>'.join(self._inline(*span) for span in spans)}</p>")
        return "".join(blocks)

    def _after_bullet(self, span: tuple[int, int]) -> tuple[int, int]:
        start, end = span
        while self.text[start].isspace():
            start += 1
        marker = _BULLET.match(self.text, start)
        return (marker.end() if marker else start, end)

    def _table(self, spans: list[tuple[int, int]]) -> str:
        rule = [_TABLE_RULE.fullmatch(self.text[start:end].strip()) for start, end in spans]
        head = len(spans) > 1 and rule[1] is not None
        rows = []
        for number, span in enumerate(spans):
            if rule[number]:
                continue
            tag = "th" if head and number == 0 else "td"
            cells = "".join(f"<{tag}>{self._inline(*cell)}</{tag}>" for cell in self._cells(span))
            rows.append(f"<tr>{cells}</tr>")
        return f'<div class="tw"><table>{"".join(rows)}</table></div>'

    def _cells(self, span: tuple[int, int]) -> list[tuple[int, int]]:
        """The cell ranges of a table row: between its bars, the outer bars optional."""
        start, end = span
        line = self.text[start:end]
        first = start + len(line) - len(line.lstrip())
        last = start + len(line.rstrip()) - 1
        edges = [at for at in range(first, last + 1) if self.text[at] == "|"]
        if self.text[first] != "|":
            edges.insert(0, first - 1)
        if self.text[last] != "|":
            edges.append(last + 1)
        return [(edges[i] + 1, edges[i + 1]) for i in range(len(edges) - 1)]

    def _inline(self, start: int, end: int) -> str:
        """The range escaped, with its number marks and `**bold**`; an unpaired `**` stays as
        typed."""
        while start < end and self.text[start].isspace():
            start += 1
        while end > start and self.text[end - 1].isspace():
            end -= 1
        stars = []
        at = start
        while at < end:
            if at in self.marks:
                at = self.marks[at][0]
            elif self.text.startswith("**", at) and at + 2 <= end:
                stars.append(at)
                at += 2
            else:
                at += 1
        if len(stars) % 2:
            stars.pop()
        bold = set(stars)
        out = []
        opened = False
        at = plain = start
        while at < end:
            if at in self.marks:
                out.append(escape(self.text[plain:at]))
                at, mark = self.marks[at]
                out.append(mark)
                plain = at
            elif at in bold:
                out.append(escape(self.text[plain:at]))
                out.append("</strong>" if opened else "<strong>")
                opened = not opened
                at = plain = at + 2
            else:
                at += 1
        out.append(escape(self.text[plain:end]))
        return "".join(out)


def check_line(prose: Sequence[Mapping[str, Any]], agent: str) -> str:
    """The line under an answer: which of its numbers match the final query's result, and that
    nothing else was checked."""
    name = escape(agent)
    if not prose:
        text = f"{name} wrote no number to check. The wording and the verdict are not checked."
    elif all(number["matched"] for number in prose):
        text = (
            "Every number matches the final query's result. "
            f"The wording and the verdict are {name}'s and are not checked."
        )
    else:
        text = (
            "Highlighted numbers match the final query's result. Dotted ones were not found in "
            f"it. The wording and the verdict are {name}'s and are not checked."
        )
    return f'<p class="note">{text}</p>'


class MeasureCheck(NamedTuple):
    """A certified measure a rate of the final query is compared with."""

    measure: str
    reversed: bool
    """Whether the rate counts the rows the measure leaves out."""
    certified: bool
    """Whether the rate's top is tagged certified."""


def rates_of(comparison: Mapping[str, Any]) -> list[Line]:
    """The rates of an answer line's comparison, each with its `column`, `sql`, `measure` and
    `reversed`. A line written before rates were read one by one holds one `measure` (and maybe
    `reversed`), read as its one rate."""
    if "rates" in comparison:
        return comparison["rates"]
    return [
        {
            "column": None,
            "sql": "",
            "measure": comparison["measure"],
            "reversed": comparison.get("reversed", False),
        }
    ]


def rate_of(assumption: Mapping[str, Any]) -> int | None:
    """The index in `rates_of` of the rate an assumption is a part of; None for a part that is
    not a rate's. A rate part of a line written before rates were read one by one is the one
    rate's."""
    if "rate" in assumption:
        return assumption["rate"]
    return 0 if assumption["part"] in ("rate: on top", "rate: underneath") else None


def measure_checks(answer: Mapping[str, Any]) -> list[MeasureCheck]:
    """Each certified measure an answer line's final query's rates are compared with, once per
    measure and direction, in the order of the rates; then the measure the agent names when no
    rate is compared with it (code read no rate), not confirmed. A line written before rates were
    read one by one holds its named measure in its one rate."""
    comparison = answer["comparison"]
    checks: dict[tuple[str, bool], MeasureCheck] = {}
    for index, rate in enumerate(rates_of(comparison)):
        measure, turned = rate["measure"], bool(rate.get("reversed"))
        if measure is None or (measure, turned) in checks:
            continue
        certified = any(
            a["part"] == "rate: on top" and a["tag"] == "certified" and rate_of(a) == index
            for a in comparison["assumptions"]
        )
        checks[measure, turned] = MeasureCheck(measure, turned, certified)
    named = answer["measure"]
    if "rates" in comparison and named is not None and all(m != named for m, _ in checks):
        checks[named, False] = MeasureCheck(named, False, False)
    return list(checks.values())


def measure_label(measure: str, turned: bool) -> str:
    """A measure's name, with ", reversed" when the answer counts what it leaves out."""
    return f"{measure}, reversed" if turned else measure


def tags_html(answer: Line, lines: Sequence[Line], agent: str) -> str:
    """The tags under an answer, from its comparison: what no certified measure covers, as the
    count of the text's numbers marked so (`uncertified_numbers`) and of the figures and rates no
    number can be tied to (not a result column; every one in the query when its numbers do not
    line up), each certified measure its rates are compared with, each reply its final query
    rests on, the asker's question when it does, and the count of the agent's own choices. Each
    opens the details panel at "What this answer rests on" (`data-go="rests"`)."""
    comparison = answer["comparison"]
    marked = uncertified_numbers(answer)
    if marked is None:
        numbers = 0
        untied = sum(NO_CERTIFIED_MEASURE in a["flags"] for a in comparison["assumptions"])
    else:
        numbers = len(marked)
        _, untied = _uncertified_figures(answer)
    counts = [_count(numbers, "number")] if numbers else []
    counts += [_count(untied, "figure")] if untied else []
    tags = [f"Not certified: {', '.join(counts)}"] if counts else []
    tags += [
        f"Certified: {measure_label(check.measure, check.reversed)}"
        if check.certified
        else f"{measure_label(check.measure, check.reversed)}, not confirmed as certified"
        for check in measure_checks(answer)
    ] or ["No certified measure"]
    cited = _cited(comparison)
    for ask in _asks(lines):
        if ask["question_id"] in cited:
            said = "You said" if cited[ask["question_id"]] else "You said, not confirmed"
            tags.append(f"{said}: “{ask['reply']['words']}”")
    if _from_question(comparison):
        tags.append(f"You said: “{answer['question']}”")
    if comparison["assumptions"]:
        choices = _choices(comparison)
        tags.append(f"{agent}'s own choices: {choices or 'none'}")
    else:
        tags.append("No conditions found in the final query")
    buttons = "".join(
        f'<button type="button" class="tag" data-go="rests">{escape(tag)}</button>' for tag in tags
    )
    return f'<div class="tags">{buttons}</div>'


def rests_html(answer: Line, lines: Sequence[Line], glossary: Glossary, agent: str) -> str:
    """The body of "What this answer rests on": each certified measure the final query's rates
    are compared with and its definition, every question the agent asked with the reply (marked
    when the final query cites it without code confirming it), the asker's question when the
    final query rests on it, and each of the agent's own choices with the glossary terms for its
    columns."""
    comparison = answer["comparison"]
    name = escape(agent)
    blocks = []
    for check in measure_checks(answer):
        measure = escape(check.measure)
        definition = escape(
            next(m.definition for m in glossary.measures if m.name == check.measure)
        )
        if check.reversed:
            certified = (
                f"<b>{measure}, reversed:</b> this answer counts the flights it does not. "
                f"{definition}"
            )
        elif check.certified:
            certified = f"<b>{measure}.</b> {definition}"
        else:
            certified = (
                f"<b>{measure}</b>, named by {name}; not confirmed as the certified "
                f"calculation. Its definition: {definition}"
            )
        blocks.append(_kv("Certified definition", certified))
    if not blocks:
        blocks.append(_kv("Certified definition", "None used"))
    cited = _cited(comparison)
    asks = _asks(lines)
    for ask in asks:
        reply, question = escape(ask["reply"]["words"]), escape(ask["question"])
        how = ", in your own words," if ask["reply"]["option"] is None else ","
        said = f"“{reply}”{how} to “{question}”"
        if cited.get(ask["question_id"]) is False:
            said += (
                '<span class="warn">Not confirmed</span><p class="note">This could not be '
                "matched to your reply. Check it is what you meant.</p>"
            )
        blocks.append(_kv("Your answer", said))
    if not asks:
        blocks.append(_kv("Your answers", f"{name} asked you nothing."))
    if _from_question(comparison):
        blocks.append(_kv("Your question", f"“{escape(answer['question'])}”"))
    if not comparison["assumptions"]:
        blocks.append(_kv("Conditions", f"No conditions were found in {name}'s final query."))
        return "".join(blocks)
    chosen = [a for a in comparison["assumptions"] if a["tag"] == "agent's choice"]
    items = "".join(
        f"<li><code>{escape(a['sql'])}</code>"
        + "".join(
            f' <span class="term">{escape(term)}</span>'
            for term in glossary_terms(a["columns"], glossary)
        )
        + "</li>"
        for a in chosen
    )
    blocks.append(
        _kv(f"{name}'s own choices", f'<ul class="own">{items}</ul>' if chosen else "None")
    )
    return "".join(blocks)


def glossary_terms(columns: Sequence[str], glossary: Glossary) -> list[str]:
    """The glossary term naming each column, the one with the fewest columns where several do.
    A column written `table.column` matches exactly; a bare one matches by its name."""
    named: list[str] = []
    for column in columns:
        bare = "." not in column
        matching = [
            term
            for term in glossary.terms
            if any(
                (listed.rsplit(".", 1)[-1] == column) if bare else (listed == column)
                for listed in term.columns
            )
        ]
        term = min(matching, key=lambda t: len(t.columns), default=None)
        if term is not None and term.name not in named:
            named.append(term.name)
    return named


def numbers_html(answer: Line, agent: str) -> str:
    """The body of "The numbers": each written number of an answer line as row `num-<index>`,
    saying whether it matches the final query's result, and when it does not, where else it is
    found; one from a figure no certified measure covers says so, with that figure's SQL. Then
    the check line."""
    prose = answer["prose"]
    uncertified = uncertified_numbers(answer) or {}
    rows = []
    for index, number in enumerate(prose):
        if index in uncertified:
            found = (
                '<span class="src q">Matches the final query\'s result</span>'
                '<span class="warn">Not certified</span>'
                + "".join(figure_sql(figure) for figure in uncertified[index])
            )
        elif number["matched"]:
            found = '<span class="src q">Matches the final query\'s result</span>'
        elif "earlier query" in number["also_in"]:
            # A line written before the gate recorded which query matched has no `earlier`.
            queries = [_earlier_query(query) for query in number.get("earlier", [])]
            which = (
                f"the result of {' and of '.join(queries)}"
                if queries
                else "an earlier query's result"
            )
            found = f'<span class="src w">Matches {which}</span>'
        else:
            places = [_ALSO_IN[source] for source in number["also_in"] if source in _ALSO_IN]
            what = (
                f"Found in {' and '.join(places)}, not the result"
                if places
                else "Not found in the final query's result"
            )
            found = f'<span class="src w">{what}</span>'
        rows.append(
            f'<tr id="num-{index}"><td>{escape(number["written"])}</td><td>{found}</td></tr>'
        )
    table = f'<table class="nums"><tbody>{"".join(rows)}</tbody></table>' if rows else ""
    return table + check_line(prose, agent)


def figure_sql(figure: Uncertified) -> str:
    """A figure no certified measure covers as its select-list SQL, `<sql> AS <column>`."""
    return f"<code>{escape(figure.sql)} AS {escape(figure.column)}</code>"


def _earlier_query(query: Mapping[str, Any]) -> str:
    """An earlier query of the run by what it answers and when it ran, as its step shows it."""
    purpose = query["question"]
    named = f"the query “{escape(purpose)}”" if purpose else "the query"
    return f"{named} at {time_html(query['at'], 'second')}"


def steps_html(
    lines: Sequence[Line], glossary: Glossary, agent: str, voice: Voice = "asker"
) -> str:
    """Every receipt line of a run as a step that opens in place, in the order they were written;
    an answer before the last is marked as replaced. The reviewer's page prints the final query
    in its own card, so there a step with the same query says so instead of printing it again."""
    answers = [line for line in lines if line["kind"] == "answer"]
    last = answers[-1] if answers else None
    final_sql = " ".join(last["sql"].split()) if last is not None and voice == "reviewer" else None
    steps = "".join(
        step_html(
            line,
            glossary,
            agent,
            voice,
            line["kind"] == "answer" and line is not last,
            final_sql is not None and _sql_of(line) == final_sql,
        )
        for line in lines
    )
    return f'<div class="steps">{steps}</div>'


def _sql_of(line: Line) -> str | None:
    """A query or answer line's SQL with its whitespace normalized; None for any other line."""
    if line["kind"] == "query":
        return " ".join(line["receipt"]["sql"].split())
    if line["kind"] == "answer":
        return " ".join(line["sql"].split())
    return None


def step_html(
    line: Line,
    glossary: Glossary,
    agent: str,
    voice: Voice = "asker",
    replaced: bool = False,
    same_as_final: bool = False,
) -> str:
    """One receipt line as a step: its time and a summary in plain words, opening to its
    technical detail. The asker sees minutes, the reviewer seconds."""
    summary, detail = _step(line, glossary, agent, voice, replaced, same_as_final)
    at = time_html(line["at"], "minute" if voice == "asker" else "second")
    return (
        f'<details><summary><span class="t">{at}</span><span>{summary}</span></summary>'
        f'<div class="det">{detail}</div></details>'
    )


def step_summary(
    line: Line, glossary: Glossary, agent: str, voice: Voice = "asker", replaced: bool = False
) -> str:
    """One receipt line's summary in plain words, as a step shows it, without its detail."""
    return _step(line, glossary, agent, voice, replaced, False)[0]


_SAME_QUERY = '<p class="note">Same query as the final answer.</p>'
_REFUSED = "refused: "


def _step(
    line: Line, glossary: Glossary, agent: str, voice: Voice, replaced: bool, same_as_final: bool
) -> tuple[str, str]:
    """A receipt line's summary in plain words and its technical detail."""
    kind = line["kind"]
    name = escape(agent)
    if kind == "search":
        words, entries = escape(line["words"]), line["entries"]
        measures = {measure.name for measure in glossary.measures}
        certified = [entry for entry in entries if entry in measures]
        if not entries:
            summary = f"Searched the glossary for “{words}”: nothing found"
        else:
            summary = f"Searched the glossary for “{words}”: {_count(len(entries), 'term')}"
            if certified:
                which = "measure" if len(certified) == 1 else "measures"
                summary += f", including the certified {which} {escape(' and '.join(certified))}"
        terms = "".join(
            f'<span class="cert">{escape(entry)} · certified measure</span>'
            if entry in measures
            else f"<span>{escape(entry)}</span>"
            for entry in entries
        )
        detail = _dk("Words searched") + f"<code>{words}</code>"
        if entries:
            detail += _dk(f"Terms found ({len(entries)})") + f'<div class="terms">{terms}</div>'
        return summary, detail
    if kind == "lookup":
        resolved = line["resolved"]
        if resolved is None:
            summary = "Looked up something the data does not hold"
        elif " -> " in resolved:
            summary = "Looked up how two tables' keys match"
        elif " = '" in resolved:
            summary = "Looked up a code value"
        elif "." in resolved:
            summary = "Looked up a column"
        else:
            summary = f"Looked up the {escape(resolved)} table"
        detail = _dk("Subject") + f"<code>{escape(line['subject'])}</code>"
        if resolved is not None and resolved != line["subject"]:
            detail += _dk("Read as") + f"<code>{escape(resolved)}</code>"
        return summary, detail
    if kind == "query":
        purpose = line["receipt"]["question"]
        rows = _count(line["row_count"], "row")
        summary = f"Ran a query: {escape(purpose)} ({rows})" if purpose else f"Ran a query ({rows})"
        detail = _dk("Purpose") + escape(purpose) if purpose else ""
        if same_as_final:
            return summary, detail + _SAME_QUERY
        detail += _dk("Query") + sql_html(line["receipt"]["sql"])
        detail += _dk(f"Result ({rows})") + rows_table(line["answer"])
        return summary, detail
    if kind == "ask":
        question, reply = escape(line["question"]), escape(line["reply"]["words"])
        picked = line["reply"]["option"]
        if voice == "asker":
            summary = f"Asked you “{question}”; you said “{reply}”"
            pick, own = " · your pick", "Your answer, in your own words"
        else:
            summary = f"Asked “{question}”; the asker said “{reply}”"
            pick, own = " · picked", "The asker's answer, in their own words"
        detail = _dk(f"{name} asked") + question
        if line["options"]:
            options = "".join(
                f'<li class="pick">{escape(option)}{pick}</li>'
                if number == picked
                else f"<li>{escape(option)}</li>"
                for number, option in enumerate(line["options"], start=1)
            )
            detail += _dk("Choices offered") + f'<ol class="ch">{options}</ol>'
        if picked is None:
            detail += _dk(own) + reply
        return summary, detail
    if kind == "asked":
        question = escape(line["question"])
        asked = f"Asked you “{question}”" if voice == "asker" else f"Asked “{question}”"
        detail = _dk(f"{name} asked") + question
        if line["options"]:
            options = "".join(f"<li>{escape(option)}</li>" for option in line["options"])
            detail += _dk("Choices offered") + f'<ol class="ch">{options}</ol>'
        return f"{asked}; no reply came", detail
    if kind == "error":
        tool, error = line["tool"], line["error"]
        noun = {"run_query": "a query", "answer": "an answer"}[tool]
        if error.startswith(_REFUSED):
            summary = f"Tried {noun} the gate refused: {escape(error.removeprefix(_REFUSED))}"
        else:
            summary = f"Tried {noun} that failed"
        detail = ""
        if tool == "run_query" and line["question"]:
            detail += _dk("Purpose") + escape(line["question"])
        if tool == "answer":
            detail += _dk("Written answer") + escape(line["text"])
        detail += _dk("Query") + sql_html(line["sql"])
        detail += _dk("What the gate said") + f"<pre>{escape(error)}</pre>"
        return summary, detail
    if kind == "answer":
        rows = _count(line["row_count"], "row")
        if replaced:
            summary = "Ran a query and wrote an answer it later replaced"
        elif line.get("declined", False):
            summary = "Ran the final query and said the data can't answer"
        else:
            summary = "Ran the final query and wrote the answer"
        if same_as_final:
            detail = _SAME_QUERY
        else:
            detail = _dk("Query" if replaced else "Final query") + sql_html(line["sql"])
            detail += _dk(f"Result ({rows})") + rows_table(line["answer"])
        comparison = line["comparison"]
        detail += _dk("Where the query's conditions came from")
        if comparison["assumptions"]:
            conditions = "".join(
                f"<tr><td><code>{escape(a['sql'])}</code></td>"
                f"<td>{escape(_source(a['tag'], _rate_label(line, a), agent, voice))}</td>"
                "</tr>"
                for a in comparison["assumptions"]
            )
            detail += (
                '<div class="tw"><table class="mini"><thead><tr><th>Condition</th><th>From</th>'
                f"</tr></thead><tbody>{conditions}</tbody></table></div>"
            )
        else:
            detail += '<p class="empty">No conditions were found in the query.</p>'
        return summary, detail
    return escape(kind), '<p class="empty">Nothing more recorded.</p>'


def _source(tag: str, measure: str | None, agent: str, voice: Voice) -> str:
    """Where an assumption came from, in the reader's words."""
    said = "You said" if voice == "asker" else "Asker said"
    return {
        "certified": f"Certified: {measure}",
        "you said": said,
        "you said, not confirmed": f"{said}, not confirmed",
        "agent's choice": f"{agent}'s choice",
    }[tag]


def _rate_label(answer: Mapping[str, Any], assumption: Mapping[str, Any]) -> str | None:
    """The label of the measure an assumption's rate is compared with; for a part that is not a
    rate's, the first measure checked. None when there is none."""
    rates = rates_of(answer["comparison"])
    index = rate_of(assumption)
    if index is not None:
        rate = rates[index]
        return None if rate["measure"] is None else measure_label(rate["measure"], rate["reversed"])
    checks = measure_checks(answer)
    return measure_label(checks[0].measure, checks[0].reversed) if checks else None


def _asks(lines: Sequence[Line]) -> list[Line]:
    return [line for line in lines if line["kind"] == "ask"]


def _cited(comparison: Mapping[str, Any]) -> dict[str, bool]:
    """The questions the final query's assumptions cite, each with whether every assumption
    citing it was confirmed against the reply."""
    cited: dict[str, bool] = {}
    for a in comparison["assumptions"]:
        question_id = a.get("question_id")
        if question_id is not None:
            confirmed = a["tag"] != "you said, not confirmed"
            cited[question_id] = cited.get(question_id, True) and confirmed
    return cited


def _from_question(comparison: Mapping[str, Any]) -> bool:
    """Whether an assumption of the final query rests on the asker's question itself."""
    return any(
        a["tag"] == "you said" and a.get("question_id") is None for a in comparison["assumptions"]
    )


def _choices(comparison: Mapping[str, Any]) -> int:
    return sum(1 for a in comparison["assumptions"] if a["tag"] == "agent's choice")


def _kv(key: str, value: str) -> str:
    return f'<div class="kv"><div class="k">{key}</div>{value}</div>'


def _dk(key: str) -> str:
    return f'<div class="dk">{key}</div>'


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _value(value: object) -> str:
    """A result value as returned: text as is, anything else as JSON writes it."""
    return value if isinstance(value, str) else json.dumps(value)
