"""Questions an agent asks the asker, held by the gate until the asker replies.

An agent's question waits here with its options. The asker reads the waiting questions and
replies by picking an option or answering in their own words; the reply goes back to the agent
through the gate, so the agent can neither write nor reword it.
"""

from dataclasses import dataclass, field

import anyio
from pydantic import BaseModel, ConfigDict


class Question(BaseModel):
    """A question waiting for the asker."""

    model_config = ConfigDict(frozen=True)

    id: str
    run_id: str
    agent: str
    question: str
    options: tuple[str, ...]
    asked_at: str


class Reply(BaseModel):
    """The asker's reply: an option picked, or their own words."""

    model_config = ConfigDict(frozen=True)

    option: int | None
    """The picked option, counted from 1; None for an answer in the asker's own words."""
    words: str
    """The picked option's text, or the asker's own words."""


class RunEnded(Exception):
    """The question's run ended before the asker replied."""


class ReplyRefused(Exception):
    """A reply that names no option of the question and gives no words, or both; the message
    says which."""


@dataclass
class _Waiting:
    question: Question
    answered: anyio.Event = field(default_factory=anyio.Event)
    reply: Reply | None = None


class Questions:
    """The questions waiting for the asker, oldest first. Only the gate's event loop uses it."""

    def __init__(self) -> None:
        self._waiting: dict[str, _Waiting] = {}

    async def ask(self, asked: Question) -> Reply:
        """Wait for the asker's reply to `asked`, for as long as it takes, and return it; raise
        `RunEnded` when its run ends first (`end_run`). A call cancelled while waiting takes its
        question off the list."""
        waiting = _Waiting(asked)
        self._waiting[asked.id] = waiting
        try:
            await waiting.answered.wait()
        finally:
            self._waiting.pop(asked.id, None)
        if waiting.reply is None:
            raise RunEnded
        return waiting.reply

    def waiting(self) -> list[Question]:
        return [waiting.question for waiting in self._waiting.values()]

    def end_run(self, run_id: str) -> None:
        """Take a run's questions off the list and end their waits without a reply."""
        for question_id in [i for i, w in self._waiting.items() if w.question.run_id == run_id]:
            self._waiting.pop(question_id).answered.set()

    def answer(self, question_id: str, option: int | None, words: str | None) -> Reply:
        """Reply to a waiting question with an option, counted from 1, or with words; raise
        `KeyError` when no such question waits and `ReplyRefused` for anything else."""
        waiting = self._waiting[question_id]
        options = waiting.question.options
        if (option is None) == (words is None):
            raise ReplyRefused("reply with an option or with words, not both and not neither")
        if option is not None:
            if not 1 <= option <= len(options):
                raise ReplyRefused(f"option {option} is not one of 1 to {len(options)}")
            reply = Reply(option=option, words=options[option - 1])
        else:
            text = (words or "").strip()
            if not text:
                raise ReplyRefused("the words are empty")
            reply = Reply(option=None, words=text)
        waiting.reply = reply
        waiting.answered.set()
        return reply
