"""The questions people ask in the browser, held by the gate until a runner beside the agents
takes each one for the agent it runs, runs it and reports how the agent exited.

Each submission gets a run id `<UTC time>-ui.<12 hex digits>`. scripts/stand_in.sh reads a
question file's id from between the last two hyphens of a run id (scripts/run_questions.sh names
its runs `<UTC time>-<question id>-<agent>`); this one has a single hyphen and a dot, which no
question file's id (letters, digits and `_`) holds, so it never takes a person's question for one
of its own.

Every change is appended to `submissions.jsonl` beside the receipt log, one event per line, so a
gate restart keeps the list. A run that was taken but not reported done when the gate stopped is
done from the next start on, with the gate's restart as its reason: it shows as failed unless its
agent had already recorded an answer. The agent's waiting question, if it had one, went with the
gate. A submission can also end before any runner takes it, when the warehouse cannot take it
(`warehouse.py`); its reason is then in the asker's words.
"""

import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SUBMISSIONS_LOG = "submissions.jsonl"
RESTARTED = "the gate restarted during the run"


@dataclass
class Submission:
    """A question asked in the browser and where its run stands."""

    run_id: str
    question: str
    submitted_at: str
    agent: str | None = None
    """The agent the runner that took the run runs; None until a runner takes it."""
    claimed: bool = False
    done: bool = False
    exit: int | None = None
    """How the agent exited, as the runner reported it."""
    reason: str | None = None
    """Why the run ended without an exit status: the runner stopped, or the gate restarted."""


class NotRunning(Exception):
    """A done report for a run that was not taken or is already done; the message says which."""


class Submissions:
    """The submissions, oldest first, and their log. Only the gate's event loop uses it."""

    def __init__(self, log: Path) -> None:
        self.log = log
        self._runs: dict[str, Submission] = {}
        if log.exists():
            with log.open(encoding="utf-8") as lines:
                for line in lines:
                    self._apply(json.loads(line))
        for submission in list(self._runs.values()):
            if submission.claimed and not submission.done:
                self._write({"event": "done", "run_id": submission.run_id, "reason": RESTARTED})

    def submit(self, question: str) -> Submission:
        """Hold a question for the next runner; return it with its new run id."""
        now = datetime.now(UTC)
        run_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-ui.{secrets.token_hex(6)}"
        self._write(
            {
                "event": "submitted",
                "run_id": run_id,
                "question": question,
                "submitted_at": now.isoformat(),
            }
        )
        return self._runs[run_id]

    def claim(self, agent: str) -> Submission | None:
        """Take the oldest submission no runner has taken, for `agent` to run; None when every one
        is taken or done."""
        waiting = next(iter(self.unclaimed()), None)
        if waiting is not None:
            self._write({"event": "claimed", "run_id": waiting.run_id, "agent": agent})
        return waiting

    def unclaimed(self) -> list[Submission]:
        """The submissions no runner has taken that have not ended, oldest first."""
        return [s for s in self._runs.values() if not s.claimed and not s.done]

    def give_up(self, run_id: str, reason: str) -> None:
        """End a submission no runner took, with why, in the asker's words."""
        self._write({"event": "done", "run_id": run_id, "reason": reason})

    def finish(self, run_id: str, exit: int | None, reason: str | None) -> Submission:
        """Record that a taken run is done, with its agent's exit status or why it has none;
        raise `KeyError` for an unknown run and `NotRunning` for one not taken or already done."""
        submission = self._runs[run_id]
        if not submission.claimed:
            raise NotRunning(f"run {run_id} was not taken by a runner")
        if submission.done:
            raise NotRunning(f"run {run_id} is already done")
        self._write({"event": "done", "run_id": run_id, "exit": exit, "reason": reason})
        return submission

    def get(self, run_id: str) -> Submission | None:
        return self._runs.get(run_id)

    def newest_first(self) -> list[Submission]:
        return list(reversed(self._runs.values()))

    def _write(self, event: dict[str, Any]) -> None:
        line = {**event, "at": datetime.now(UTC).isoformat()}
        with self.log.open("a", encoding="utf-8") as log:
            log.write(json.dumps(line, ensure_ascii=False) + "\n")
        self._apply(line)

    def _apply(self, event: dict[str, Any]) -> None:
        kind, run_id = event["event"], event["run_id"]
        if kind == "submitted":
            self._runs[run_id] = Submission(
                run_id=run_id, question=event["question"], submitted_at=event["submitted_at"]
            )
        elif kind == "claimed":
            submission = self._runs[run_id]
            submission.claimed = True
            submission.agent = event["agent"]
        elif kind == "done":
            submission = self._runs[run_id]
            submission.done = True
            submission.exit = event.get("exit")
            submission.reason = event.get("reason")
        else:
            raise ValueError(f"{self.log}: unknown event {kind!r}")
