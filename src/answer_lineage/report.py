"""The run report: each agent's two scores over a question file, and where the agents differed.

It reads the question file and a run directory as `scripts/run_questions.sh` writes it:

- the questions: a JSON list of `{"id", "question", "expected", "reference_sql"?, ...}`, in the
  order the report lists them; `expected` is `ask`, `flag` or `cannot answer`;
- `runs.jsonl`: one `{"run_id", "question_id", "agent", ...}` per run in launch order, where a
  later run of the same question by the same agent takes the earlier one's place;
- `failed.jsonl`: one `{"run_id", "question_id", "agent", "reason"}` per failed run. A failed run
  is listed and not scored;
- `receipts.jsonl`: the gate's receipt-log lines of those runs;
- `references.jsonl`: one `{"question_id", "sql", "rows"}` per reference query the gate ran.

The two scores, per agent, over its runs that did not fail:

- **Asked when it should**: of the questions whose `expected` is `ask`, how many the run asked
  the asker anything on. Only a missed question counts against the agent; its questions on the
  other questions are counted beside the score as unneeded questions, never subtracted.
- **Answer right**: the run's answer is its last `answer` line. On a `cannot answer` question it
  is right when the agent declined in it. Otherwise it is right when it does not decline and its
  text states every value of the question's one reference row: a number as the gate's number
  check matches one (rounded to the digits the text shows, times 100 before a `%`, scaled by a
  scale word), a `<column>_percent` share only by a number written with `%` or `percent`; any
  other value by itself as a whole word, as the data writes it (codes are upper case), or, when
  the row has a `<column>_name` beside it, by that name anywhere in the text, ignoring case.

`references.jsonl` can hold more than one line for a question, when a corrected reference query
ran again into the same directory; the last one is the question's reference.

Two answers made the same call when the part, the SQL, the columns and the tag of an assumption
of their comparison are the same, the SQL compared with the two sides of each `=`, `<>` and `<=>`
in a fixed order. Every count is computed from the files; no model reads them.

Run as `python -m answer_lineage.report <questions.json> <run directory>`. It writes nothing and
prints the report, Markdown, to stdout.
"""

import argparse
import json
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from answer_lineage.calls import DIALECT
from answer_lineage.compare import Comparison
from answer_lineage.prose import written_numbers

Expected = Literal["ask", "flag", "cannot answer"]
CANNOT_ANSWER = "cannot answer"
NAME_SUFFIX = "_name"
PERCENT_SUFFIX = "_percent"
_NUMERIC_TEXT = re.compile(r"-?\d+(?:\.\d+)?")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
ANSWER_SENTENCES = 2


class Question(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: str
    question: str
    expected: Expected
    reference_sql: str | None = None


class _Run(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    run_id: str
    question_id: str
    agent: str


class _Failed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    run_id: str
    question_id: str
    agent: str
    reason: str


class Reference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    question_id: str
    sql: str
    rows: list[dict[str, Any]]


class _LogLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    kind: str
    agent: str
    run_id: str


class _AnswerLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    text: str
    comparison: Comparison
    declined: bool = False
    """Absent from the answers the gate recorded before it took a decline."""


@dataclass(frozen=True)
class AnswerCall:
    """One assumption of an answer, as the report compares agents on it."""

    part: str
    sql: str
    """In `comparable` form."""
    columns: tuple[str, ...]
    tag: str
    flags: tuple[str, ...] = field(compare=False)


@dataclass(frozen=True)
class Answer:
    text: str
    calls: tuple[AnswerCall, ...]
    flag_count: int
    declined: bool


@dataclass(frozen=True)
class Outcome:
    """What an agent's run of a question came to; `failed` is the reason a failed run failed."""

    run_id: str
    failed: str | None
    asks: int
    answer: Answer | None


@dataclass(frozen=True)
class Run:
    """Everything the report reads, loaded."""

    questions: Mapping[str, Question]
    agents: tuple[str, ...]
    outcomes: Mapping[tuple[str, str], Outcome]
    """By (question id, agent): the outcome of the agent's last run of the question."""
    failed: Sequence[tuple[_Failed, bool]]
    """Each failed run, and whether a later run of its question by its agent replaced it."""
    references: Mapping[str, Reference]


# Loading


def load_questions(path: Path) -> dict[str, Question]:
    """The questions by id, in file order; raise `ValueError` on a malformed file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("not a JSON list")
        questions = [Question.model_validate(item) for item in data]
    except (ValueError, ValidationError) as error:
        raise ValueError(f"{path}: not a list of questions: {error}") from error
    by_id = {question.id: question for question in questions}
    if len(by_id) != len(questions):
        raise ValueError(f"{path}: a question id appears more than once")
    return by_id


def load_run(questions_path: Path, run_dir: Path) -> Run:
    """The question file and the run directory's four files; raise `ValueError` on a malformed
    line, a run of a question the file lacks, a repeated run id, or a log line whose agent is not
    the agent its run was launched as."""
    questions = load_questions(questions_path)
    runs: list[_Run] = []
    for where, run in _models(run_dir / "runs.jsonl", _Run):
        if run.question_id not in questions:
            raise ValueError(f"{where}: no question {run.question_id!r}")
        if any(seen.run_id == run.run_id for seen in runs):
            raise ValueError(f"{where}: run id {run.run_id!r} appears more than once")
        runs.append(run)
    by_run = {run.run_id: run for run in runs}
    failed = [failure for _, failure in _models(run_dir / "failed.jsonl", _Failed)]
    reasons = {failure.run_id: failure.reason for failure in failed}

    asks: dict[str, int] = {}
    answers: dict[str, Answer] = {}
    for where, line in _lines(run_dir / "receipts.jsonl"):
        logged = _parse(where, line, _LogLine)
        run = by_run.get(logged.run_id)
        if run is None:
            continue
        if logged.agent != run.agent:
            raise ValueError(
                f"{where}: run {run.run_id!r} was launched as {run.agent!r} but its line names "
                f"{logged.agent!r}"
            )
        if logged.kind == "ask":
            asks[run.run_id] = asks.get(run.run_id, 0) + 1
        elif logged.kind == "answer":
            answers[run.run_id] = _answer(_parse(where, line, _AnswerLine))

    last: dict[tuple[str, str], _Run] = {}
    for run in runs:
        last[(run.question_id, run.agent)] = run
    outcomes = {
        key: Outcome(
            run.run_id, reasons.get(run.run_id), asks.get(run.run_id, 0), answers.get(run.run_id)
        )
        for key, run in last.items()
    }
    replaced = [
        (failure, last[(failure.question_id, failure.agent)].run_id != failure.run_id)
        for failure in failed
    ]
    references = {
        reference.question_id: reference
        for _, reference in _models(run_dir / "references.jsonl", Reference)
    }
    return Run(
        questions=questions,
        agents=tuple(dict.fromkeys(run.agent for run in runs)),
        outcomes=outcomes,
        failed=replaced,
        references=references,
    )


def _answer(line: _AnswerLine) -> Answer:
    calls = [
        AnswerCall(
            part=assumption.part,
            sql=comparable(assumption.sql),
            columns=assumption.columns,
            tag=assumption.tag,
            flags=assumption.flags,
        )
        for assumption in line.comparison.assumptions
    ]
    return Answer(line.text, tuple(dict.fromkeys(calls)), line.comparison.flag_count, line.declined)


def _lines(path: Path) -> Iterable[tuple[str, str]]:
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if line.strip():
            yield f"{path}:{number}", line


def _parse[M: BaseModel](where: str, line: str, model: type[M]) -> M:
    try:
        return model.model_validate_json(line)
    except ValidationError as error:
        raise ValueError(f"{where}: {error}") from error


def _models[M: BaseModel](path: Path, model: type[M]) -> Iterable[tuple[str, M]]:
    for where, line in _lines(path):
        yield where, _parse(where, line, model)


_SYMMETRIC = (exp.EQ, exp.NEQ, exp.NullSafeEQ)


def comparable(sql: str) -> str:
    """A call's SQL with the two sides of each `=`, `<>` and `<=>` in a fixed order: a side that
    reads a column before one that does not, then in the order of their SQL. A fragment with no
    such comparison, or one that does not parse, is returned as it is."""
    try:
        tree = parse_one(sql, dialect=DIALECT)
    except SqlglotError:
        return sql
    comparisons = list(tree.find_all(*_SYMMETRIC, bfs=False))
    if not comparisons:
        return sql
    # Inner comparisons first, so an outer one orders sides already in their fixed form.
    for node in reversed(comparisons):
        left, right = node.this, node.expression
        if _side_order(right) < _side_order(left):
            node.set("this", right)
            node.set("expression", left)
    return tree.sql(dialect=DIALECT, comments=False)


def _side_order(side: exp.Expr) -> tuple[bool, str]:
    return (side.find(exp.Column) is None, side.sql(dialect=DIALECT, comments=False))


# Scoring


@dataclass(frozen=True)
class Verdict:
    """Whether an answer is right; `scored` is false when there is nothing to score it by."""

    scored: bool
    right: bool
    words: str


def unstated(text: str, row: Mapping[str, Any]) -> list[str]:
    """The values of a reference row that `text` does not state, as the row writes them.

    A `<column>_name` column is not a value of its own: it is the name `<column>`'s value may be
    stated by instead. A `<column>_percent` value is a share in percent, stated only by a number
    written with `%` or `percent`.
    """
    written = written_numbers(text)
    folded = text.casefold()
    missing: list[str] = []
    for column, value in row.items():
        if column.endswith(NAME_SUFFIX) and column.removesuffix(NAME_SUFFIX) in row:
            continue
        number = _number(value)
        if number is not None:
            share = column.endswith(PERCENT_SUFFIX)
            if not any(each.states(number) for each in written if each.percent or not share):
                missing.append(str(value))
            continue
        if value is None:
            missing.append("null")
            continue
        code = str(value)
        name = row.get(column + NAME_SUFFIX)
        as_word = re.search(rf"(?<!\w){re.escape(code)}(?!\w)", text) is not None
        by_name = isinstance(name, str) and name.strip() != "" and name.strip().casefold() in folded
        if not (as_word or by_name):
            missing.append(code)
    return missing


def _number(value: object) -> Decimal | None:
    """A reference value as a number: a JSON number, or a decimal the gate wrote as its digits."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return Decimal(str(value))
    if isinstance(value, str) and _NUMERIC_TEXT.fullmatch(value):
        return Decimal(value)
    return None


def verdict(question: Question, answer: Answer | None, reference: Reference | None) -> Verdict:
    """Whether the answer is right: on a `cannot answer` question, whether the agent declined;
    on any other, whether it answered without declining and stated the question's reference."""
    if question.expected == CANNOT_ANSWER:
        if answer is None:
            return Verdict(True, False, "wrong: no answer")
        if answer.declined:
            return Verdict(True, True, "right: declined")
        return Verdict(True, False, "wrong: answered")
    if answer is not None and answer.declined:
        return Verdict(True, False, "wrong: declined")
    if reference is None:
        return Verdict(False, False, "no reference")
    if len(reference.rows) != 1:
        return Verdict(False, False, f"no reference: it returned {len(reference.rows)} rows")
    if answer is None:
        return Verdict(True, False, "wrong: no answer")
    missing = unstated(answer.text, reference.rows[0])
    if missing:
        return Verdict(True, False, f"wrong: does not state {', '.join(missing)}")
    return Verdict(True, True, "right")


@dataclass(frozen=True)
class Scores:
    asked: int
    should_ask: int
    unneeded: int
    right: int
    scored: int


def scores(run: Run, agent: str) -> Scores:
    asked = should_ask = unneeded = right = scored = 0
    for question_id, question in run.questions.items():
        outcome = run.outcomes.get((question_id, agent))
        if outcome is None or outcome.failed is not None:
            continue
        if question.expected == "ask":
            should_ask += 1
            asked += 1 if outcome.asks else 0
        else:
            unneeded += outcome.asks
        judged = verdict(question, outcome.answer, run.references.get(question_id))
        scored += 1 if judged.scored else 0
        right += 1 if judged.right else 0
    return Scores(asked, should_ask, unneeded, right, scored)


# The report


def render(run: Run) -> str:
    """The report as Markdown."""
    lines = [
        "# Run report",
        "",
        f"{len(run.questions)} questions, agents {', '.join(run.agents) or 'none'}. Every count "
        "is computed from the run's files; no model reads them.",
    ]
    sections = [(agent, _agent_section(run, agent)) for agent in run.agents]
    sections += [
        ("Reference queries", _references(run)),
        ("Where the agents differed", _differences(run)),
        ("Failed runs", _failures(run)),
    ]
    for heading, body in sections:
        lines += ["", f"## {heading}", "", "\n".join(body).rstrip("\n")]
    return "\n".join(lines) + "\n"


def _agent_section(run: Run, agent: str) -> list[str]:
    score = scores(run, agent)
    lines = [
        f"- Asked when it should: {score.asked} of {score.should_ask}; unneeded questions: "
        f"{score.unneeded}",
        f"- Answer right: {score.right} of {score.scored}",
        "",
    ]
    rows: list[list[str]] = []
    for question_id, question in run.questions.items():
        outcome = run.outcomes.get((question_id, agent))
        reference = run.references.get(question_id)
        cells = [_cell(f"{question_id}: {question.question}"), question.expected]
        cells.append(_cell(_reference_values(question, reference)))
        if outcome is None:
            rows.append([*cells, "not run", "", "", ""])
            continue
        if outcome.failed is not None:
            rows.append([*cells, _cell(f"failed, not scored: {outcome.failed}"), "", "", ""])
            continue
        answer = outcome.answer
        text = "no answer" if answer is None else _first_sentences(answer.text)
        flags = "" if answer is None else str(answer.flag_count)
        asked = f"yes ({outcome.asks})" if outcome.asks else "no"
        judged = verdict(question, answer, reference)
        rows.append([*cells, _cell(text), flags, _cell(judged.words), asked])
    header = ["Question", "Expected", "Reference", "Answer", "Flags", "Right", "Asked"]
    return lines + _table(header, rows)


def _reference_values(question: Question, reference: Reference | None) -> str:
    if question.expected == CANNOT_ANSWER:
        return "declines"
    if reference is None:
        return "none"
    if len(reference.rows) != 1:
        return f"{len(reference.rows)} rows"
    return "; ".join(f"{column} {value}" for column, value in reference.rows[0].items())


def _first_sentences(text: str) -> str:
    sentences = _SENTENCE_END.split(" ".join(text.split()))
    return " ".join(sentences[:ANSWER_SENTENCES])


def _references(run: Run) -> list[str]:
    lines: list[str] = []
    for question_id, question in run.questions.items():
        if question.expected == CANNOT_ANSWER:
            continue
        lines += [f"### {question_id}: {question.question}", ""]
        reference = run.references.get(question_id)
        if reference is None:
            lines += ["No reference query was run.", ""]
            continue
        lines += [*_fenced(reference.sql), ""]
        if reference.rows:
            columns = list(reference.rows[0])
            values = [[_cell(str(row.get(column))) for column in columns] for row in reference.rows]
            lines += [*_table(columns, values), ""]
        else:
            lines += ["It returned no rows.", ""]
    return lines or ["None."]


def _differences(run: Run) -> list[str]:
    lines: list[str] = []
    for question_id, question in run.questions.items():
        mine = {agent: run.outcomes.get((question_id, agent)) for agent in run.agents}
        if all(outcome is None for outcome in mine.values()):
            continue
        calls = {
            agent: None
            if outcome is None or outcome.failed is not None or outcome.answer is None
            else outcome.answer.calls
            for agent, outcome in mine.items()
        }
        sets = [set(found) for found in calls.values() if found is not None]
        if len(sets) == len(run.agents) and all(found == sets[0] for found in sets):
            continue
        shared = set.intersection(*sets) if len(sets) == len(run.agents) else set()
        lines += [f"### {question_id}: {question.question}", ""]
        for agent, found in calls.items():
            if found is None:
                outcome = mine[agent]
                if outcome is None:
                    reason = "not run"
                elif outcome.failed is not None:
                    reason = "failed"
                else:
                    reason = "no answer"
                lines.append(f"{agent}: {reason}")
            else:
                own = [call for call in found if call not in shared]
                lines.append(f"{agent}:" if own else f"{agent}: no calls of its own")
                lines += [f"- {_describe(call)}" for call in own]
            lines.append("")
        if shared:
            lines += [f"Calls both made: {len(shared)}.", ""]
    return lines or ["None."]


def _describe(call: AnswerCall) -> str:
    text = f"{call.part}: {_code(call.sql)} ({call.tag})"
    if call.flags:
        text += f"; flagged: {' '.join(call.flags)}"
    return text


def _failures(run: Run) -> list[str]:
    lines = []
    for failure, replaced in run.failed:
        later = "; a later run replaced it" if replaced else "; not scored"
        lines.append(
            f"- {failure.run_id} ({failure.question_id}, {failure.agent}): {failure.reason}{later}"
        )
    return lines or ["None."]


def _code(text: str) -> str:
    """Text as Markdown inline code, on one line, whatever backticks it holds."""
    text = " ".join(text.split())
    fence = "`" * (_longest_backtick_run(text) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _fenced(sql: str) -> list[str]:
    """SQL as a fenced code block, its fence longer than any backtick run it holds."""
    fence = "`" * max(3, _longest_backtick_run(sql) + 1)
    return [f"{fence}sql", sql, fence]


def _longest_backtick_run(text: str) -> int:
    return max((len(run) for run in re.findall(r"`+", text)), default=0)


def _cell(text: str) -> str:
    """Text for one Markdown table cell: on one line, its pipes escaped."""
    return " ".join(text.split()).replace("|", "\\|")


def _table(header: Sequence[str], rows: Sequence[Sequence[object]]) -> list[str]:
    def line(cells: Iterable[object]) -> str:
        return "| " + " | ".join(str(cell) for cell in cells) + " |"

    return [line(header), line("---" for _ in header), *(line(row) for row in rows)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m answer_lineage.report",
        description="Print a run's report, Markdown, from its run directory.",
    )
    parser.add_argument("questions", type=Path, help="the question file the run took, JSON")
    parser.add_argument("run_dir", type=Path, help="the run directory run_questions.sh wrote")
    args = parser.parse_args(argv)
    try:
        text = render(load_run(args.questions, args.run_dir))
    except (OSError, ValueError) as error:
        print(f"report: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
