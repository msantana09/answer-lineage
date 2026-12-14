import json
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import anyio
import pytest

from answer_lineage.calls import check_statement
from answer_lineage.gate import RECEIPT_LOG, Gate, Result
from answer_lineage.glossary import load_glossary
from answer_lineage.ledger import load_ledger, load_schema
from answer_lineage.report import Answer, Question, Reference, main, unstated, verdict
from answer_lineage.warehouse import State

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = load_schema(ROOT / "schema" / "flights.json")
LEDGER = load_ledger(ROOT / "ledger" / "flights.jsonl")
GLOSSARY = load_glossary(ROOT / "glossary" / "flights.json", SCHEMA)

COUNT = "SELECT count(*) AS n FROM flights"
CANCELLED = "SELECT count(*) AS n FROM flights WHERE Cancelled = 1"
CANCELLED_TURNED = "SELECT count(*) AS n FROM flights WHERE 1 = Cancelled"
DIVERTED = "SELECT count(*) AS n FROM flights WHERE Diverted = 1"
QUESTIONS = [
    {"id": "Q1", "question": "Which airline is the worst?", "expected": "ask"},
    {"id": "Q2", "question": "How many flights were cancelled?", "expected": "flag"},
    {"id": "Q3", "question": "Is Chicago a mess right now?", "expected": "cannot answer"},
]
REFERENCES = {
    "Q1": (("on_time_percent",), (Decimal("78.1234"),)),
    "Q2": (("airline", "airline_name", "flights"), ("DL", "Delta Air Lines Inc.", 1234)),
}


class Rows:
    """Answers every statement with one row."""

    def __init__(self, columns: tuple[str, ...], row: tuple[Any, ...]) -> None:
        self.result = Result(columns=columns, rows=(row,))

    def run(self, sql: str) -> Result:
        return self.result


class Running:
    """A warehouse that is always running."""

    def state(self) -> State:
        return State("RUNNING")

    def start(self) -> None:
        raise AssertionError("a running warehouse is never started")


class Recorder:
    """Writes a run directory as run_questions.sh does, its receipt log by the gate itself."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self.gate = Gate(SCHEMA, LEDGER, GLOSSARY, Rows(("n",), (1234,)), Running(), directory)
        self.runs: list[dict[str, Any]] = []
        self.failed: list[dict[str, Any]] = []
        self.references: list[str] = []

    def run(
        self,
        question_id: str,
        agent: str,
        answers: Sequence[tuple[str, str]] = (),
        asks: int = 0,
        failed: str | None = None,
        declined: bool = False,
    ) -> None:
        run_id = f"run-{len(self.runs) + 1}-{question_id}-{agent}"
        self.runs.append({"run_id": run_id, "question_id": question_id, "agent": agent})
        if failed is not None:
            self.failed.append({**self.runs[-1], "reason": failed})
        for _ in range(asks):
            anyio.run(self._ask, agent, run_id)
        for sql, text in answers:
            self.gate.answer(sql, text, None, [], "the question", agent, run_id, declined)

    async def _ask(self, agent: str, run_id: str) -> None:
        async with anyio.create_task_group() as tasks:
            options = ("Lateness", "Cancellations")
            tasks.start_soon(self.gate.ask, "Worst by what?", options, agent, run_id)
            while not self.gate.questions.waiting():
                await anyio.sleep(0)
            (question,) = self.gate.questions.waiting()
            self.gate.questions.answer(question.id, 1, None)

    def reference(self, question_id: str, row: tuple[Any, ...] | None = None) -> None:
        columns, stored = REFERENCES[question_id]
        row = stored if row is None else row
        self.gate.engine = Rows(columns, row)
        self.references.append(self.gate.reference(question_id, COUNT))

    def write(self) -> None:
        for name, lines in (("runs.jsonl", self.runs), ("failed.jsonl", self.failed)):
            (self.dir / name).write_text("".join(json.dumps(line) + "\n" for line in lines))
        (self.dir / "references.jsonl").write_text("".join(self.references))
        log = (self.dir / RECEIPT_LOG).read_text(encoding="utf-8")
        ids = {run["run_id"] for run in self.runs}
        kept = [line for line in log.splitlines() if json.loads(line)["run_id"] in ids]
        (self.dir / "receipts.jsonl").write_text("".join(line + "\n" for line in kept))


def report(tmp_path: Path, capsys: pytest.CaptureFixture[str], recorder: Recorder) -> str:
    recorder.write()
    questions = tmp_path / "questions.json"
    questions.write_text(json.dumps(QUESTIONS))
    assert main([str(questions), str(recorder.dir)]) == 0
    return capsys.readouterr().out


@pytest.fixture
def recorder(tmp_path: Path) -> Recorder:
    directory = tmp_path / "run"
    directory.mkdir()
    return Recorder(directory)


def section(text: str, heading: str) -> str:
    return text.split(f"\n## {heading}\n")[1].split("\n## ")[0]


def test_each_agent_is_scored_on_its_last_runs_and_failed_runs_are_listed_not_scored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], recorder: Recorder
):
    # Q1's reference ran again after a correction: the later line is its reference.
    recorder.reference("Q1", (Decimal("90.5"),))
    recorder.reference("Q1")
    recorder.reference("Q2")
    # Claude asks on Q1 and its later answer replaces the earlier; its Q2 run failed; it declines
    # Q3 with a query showing where the data ends.
    recorder.run("Q1", "claude", [(COUNT, "About 90%."), (COUNT, "78.1% were on time.")], asks=1)
    recorder.run("Q2", "claude", [(COUNT, "1,234 flights.")], failed="called Bash")
    recorder.run(
        "Q3", "claude", [(COUNT, "I can't tell: the data ends in September.")], declined=True
    )
    # Codex misses the question on Q1, asks two it did not need on Q2, answers Q3; its failed Q3
    # run was replaced by a later one.
    recorder.run("Q1", "codex", [(COUNT, "About 70% of flights were on time.")])
    recorder.run("Q2", "codex", [(COUNT, "DL cancelled 1,234 flights.")], asks=2)
    recorder.run("Q3", "codex", failed="codex exited 1")
    recorder.run("Q3", "codex", [(COUNT, "Yes. O'Hare had 1,234 flights.")])
    text = report(tmp_path, capsys, recorder)

    claude, codex = section(text, "claude"), section(text, "codex")
    assert "- Asked when it should: 1 of 1; unneeded questions: 0\n" in claude
    assert "- Answer right: 2 of 2\n" in claude
    assert "| 78.1% were on time. | 0 | right | yes (1) |" in claude
    assert "| failed, not scored: called Bash |" in claude
    assert "| I can't tell: the data ends in September. | 0 | right: declined | no |" in claude
    assert "- Asked when it should: 0 of 1; unneeded questions: 2\n" in codex
    assert "- Answer right: 1 of 3\n" in codex
    assert "| wrong: does not state 78.1234 | no |" in codex
    assert "| right | yes (2) |" in codex
    assert "| wrong: answered | no |" in codex
    references = section(text, "Reference queries")
    assert f"```sql\n{COUNT}\n```" in references
    assert "| DL | Delta Air Lines Inc. | 1234 |" in references
    failed = section(text, "Failed runs")
    assert "- run-2-Q2-claude (Q2, claude): called Bash; not scored\n" in failed
    assert "- run-6-Q3-codex (Q3, codex): codex exited 1; a later run replaced it\n" in failed


SPIRIT = {"airline": "NK", "airline_name": "Spirit Air Lines"}


@pytest.mark.parametrize(
    ("text", "row", "missing"),
    [
        ("78.1% were on time.", {"on_time_percent": 78.1234}, []),
        ("0.78 of flights were on time.", {"on_time_percent": 78.1234}, ["78.1234"]),
        ("About 78 percent were on time.", {"on_time_percent": "78.1234"}, []),
        ("78.3% were on time.", {"on_time_percent": "78.1234"}, ["78.1234"]),
        ("5 causes; weather is one.", {"weather_percent": 5.3}, ["5.3"]),
        ("Weather: 5%.", {"weather_percent": 5.3}, []),
        ("13.6 million flights.", {"flights": 13_594_671}, []),
        ("Spirit (NK) was worst.", SPIRIT, []),
        ("Spirit (nk) was worst.", SPIRIT, ["NK"]),
        ("spirit air lines was worst.", SPIRIT, []),
        ("Spirit Airlines was worst.", SPIRIT, ["NK"]),
        ("NKX was worst.", {"airline": "NK"}, ["NK"]),
        ("Late as ever, oh well.", {"airline": "AS", "other": "OH"}, ["AS", "OH"]),
    ],
)
def test_a_reference_value_is_stated_at_the_digits_shown_or_by_its_code_or_name(
    text: str, row: dict[str, Any], missing: list[str]
):
    assert unstated(text, row) == missing


def test_only_questions_whose_calls_differ_are_listed_with_each_agents_own_calls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], recorder: Recorder
):
    recorder.run("Q1", "claude", [(CANCELLED, "1,234.")])
    recorder.run("Q1", "codex", [(CANCELLED_TURNED, "1,234.")])
    recorder.run("Q2", "claude", [(CANCELLED, "1,234.")])
    recorder.run("Q2", "codex", [(DIVERTED, "1,234.")])
    recorder.run("Q3", "claude")
    recorder.run("Q3", "codex", [(COUNT, "1,234.")])
    listed = section(report(tmp_path, capsys, recorder), "Where the agents differed")

    assert "### Q1:" not in listed
    assert (
        "### Q2: How many flights were cancelled?\n"
        "\n"
        "claude:\n"
        "- filter: `Cancelled = 1` (agent's choice)\n"
        "\n"
        "codex:\n"
        "- filter: `Diverted = 1` (agent's choice)\n"
    ) in listed
    assert (
        "### Q3: Is Chicago a mess right now?\n\nclaude: no answer\n\ncodex: no calls of its own\n"
    ) in listed


def test_every_reference_query_in_the_flights_questions_passes_the_statement_check():
    questions = json.loads((ROOT / "questions" / "flights.json").read_text(encoding="utf-8"))
    for question in questions:
        if question["expected"] == "cannot answer":
            assert "reference_sql" not in question, question["id"]
        else:
            check_statement(question["reference_sql"], SCHEMA)


@pytest.mark.parametrize(
    ("expected", "declined", "words"),
    [
        ("cannot answer", True, "right: declined"),
        ("cannot answer", False, "wrong: answered"),
        ("flag", True, "wrong: declined"),
    ],
)
def test_a_decline_is_right_only_on_a_question_the_data_cannot_answer(
    expected: str, declined: bool, words: str
) -> None:
    question = Question.model_validate({"id": "Q", "question": "?", "expected": expected})
    answer = Answer("The data ends in September.", (), 0, declined)
    reference = Reference(question_id="Q", sql=COUNT, rows=[{"n": 1234}])
    assert verdict(question, answer, reference).words == words
