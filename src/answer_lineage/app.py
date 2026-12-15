"""The browser pages the gate serves to the asker, and the routes the runner takes questions from.

The pages and the calls their script makes take no key: the gate listens on 127.0.0.1 only
(`ANSWER_LINEAGE_GATE_BIND`), and an agent has no tool that sends a request to it other than its
MCP connection. A request that changes something (asking, replying) is refused unless its Origin
is the gate's own, so a page of another site open in the same browser can do neither. The pages
reach only the runs asked here.

- `GET /`: the question box with the data's coverage, a card for each question whose agent waits
  for a reply, and every question asked here, newest first, with its status and when it was
  asked; with none yet, example questions that fill the box. `GET /?again={run id}` fills the box
  with that run's question. Its script reads `GET /api/runs/{run id}` every 2 seconds for each
  question still going and swaps in its new status, adding or removing its waiting card, and
  reads `GET /api/warehouse` to show a line about the warehouse while it is not running, every 5
  seconds until it runs.
- `GET /glossary`: the certified measures with their calculations, then the glossary's terms by
  group, each with its meaning, columns and sources; then the data's columns, each with the terms
  that name it. Its script hides what the find box and the group buttons leave out.
- `POST /runs`: holds a question for the runner and opens its page; an empty question gets the
  home page back with an error and status 400.
- `GET /runs/{run id}`: the question as a conversation: the question, each step the agent took,
  each question it asked you with your reply, and at the end its answer with the numbers checked
  against the final query's result highlighted, the question it is waiting on you for with its
  options, or why it did not finish with a button that asks it again. The bottom bar follows the
  state: a box for your own words while the agent waits, else a link home. A details panel holds
  what the answer rests on, the numbers and every step with its technical detail. Its script
  reads `GET /api/runs/{run id}?lines={n}` every 2 seconds while the question is live, reloads the
  page when its status or waiting question changes, swaps in the steps when their number differs
  from `n`, and sends a reply to `POST /api/runs/{run id}/questions/{question id}`.
- `GET /runs/{run id}/views/asker` and `/views/reviewer`: the run's two views; the question page
  links the reviewer view from an answered or declined run.
- `POST /runner/claim` and `POST /runner/{run id}/done`: scripts/serve_ui_runs.sh, holding the
  asker's token, takes the oldest question no runner has taken for the agent it runs
  (`{"agent": "claude"}` or `"codex"`; 204 when there is none, or while the warehouse is not
  running: the gate starts it, and fails the waiting questions when it cannot; see
  `warehouse.py`) and reports how its agent exited
  (`{"exit": n}`) or why it has no exit status (`{"reason": "..."}`). An agent's token opens
  neither.

Every value from a person, an agent or the dataset is escaped. The pages inline `style/` and a
little script; they load nothing from elsewhere.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route

from answer_lineage.asking import Question
from answer_lineage.glossary import Glossary
from answer_lineage.parts import (
    STATUS_WORDS,
    Line,
    answer_text_html,
    check_line,
    glossary_terms,
    numbers_html,
    rests_html,
    status_html,
    step_summary,
    steps_html,
    tags_html,
    time_html,
)
from answer_lineage.submissions import NotRunning, Submission
from answer_lineage.views import AGENT_NAMES
from answer_lineage.warehouse import describe

if TYPE_CHECKING:
    from answer_lineage.gate import AskerRoutes, Gate

_NO_FRAMING = {"Content-Security-Policy": "frame-ancestors 'self'"}
"""Lets only the gate's own pages frame a page, so another site cannot frame one and steer a click
onto its buttons."""
_STYLE_DIR = Path(__file__).parent / "style"
_KIT = "".join(
    (_STYLE_DIR / name).read_text(encoding="utf-8") for name in ("tokens.css", "app.css")
)

COVERAGE = (
    "Data: US airline flights, January 2025 to September 2026. Nothing live, no passenger counts."
)
"""What the data holds, shown under the question box and on a question the data can't answer. It
changes when the data is reloaded."""
_EXAMPLES = (
    "Someone said only about 70 percent of flights were on time this summer. Is that right?",
    "How's Delta doing compared to last year?",
    "What was the on-time rate last quarter?",
    "How many flights got cancelled last month?",
)
_PLACEHOLDER = "What share of flights arrived on time last summer?"

_SCRIPT = """
(() => {
  const LIVE = ['queued', 'starting', 'working', 'waiting'];
  const FORMS = {
    minute: {hour: '2-digit', minute: '2-digit'},
    second: {hour: '2-digit', minute: '2-digit', second: '2-digit'},
    day: {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'},
  };
  const localize = (root) => root.querySelectorAll('time[data-form]').forEach((t) => {
    const at = new Date(t.getAttribute('datetime'));
    const form = FORMS[t.dataset.form];
    if (!isNaN(at) && form) t.textContent = at.toLocaleString([], form);
  });
  localize(document);
  const state = (id, query) =>
    fetch('/api/runs/' + encodeURIComponent(id) + (query || ''), {cache: 'no-store'})
      .then((r) => (r.ok ? r.json() : null));

  // Home: the question box, the examples and each live question's status.
  const asking = document.querySelector('form.ask');
  if (asking) {
    const box = asking.querySelector('textarea');
    const go = asking.querySelector('.go');
    asking.addEventListener('submit', () => { go.disabled = true; });
    window.addEventListener('pageshow', () => { go.disabled = false; });
    document.querySelectorAll('[data-fill]').forEach((b) => b.addEventListener('click', () => {
      box.value = b.dataset.fill;
      box.focus();
    }));
  }
  // Home: a line about the warehouse while it is not running, read again every 5 seconds.
  const warehouse = document.getElementById('warehouse');
  const readWarehouse = () => fetch('/api/warehouse', {cache: 'no-store'})
    .then((r) => (r.ok ? r.json() : null))
    .then((w) => {
      if (!w) return;
      warehouse.textContent = w.text || '';
      warehouse.hidden = !w.text;
      if (!w.running) setTimeout(readWarehouse, 5000);
    }, () => setTimeout(readWarehouse, 5000));
  if (warehouse) readWarehouse();

  // Glossary: the find box and the group buttons hide what they leave out.
  const find = document.getElementById('gfind');
  if (find) {
    let shown = '';
    const sections = document.querySelectorAll('.gloss section');
    const filter = () => {
      const words = find.value.trim().toLowerCase();
      let any = false;
      sections.forEach((section) => {
        let hits = !words && 'whole' in section.dataset;
        section.querySelectorAll('[data-find]').forEach((entry) => {
          entry.hidden = !!words && !entry.dataset.find.includes(words);
          hits = hits || !entry.hidden;
        });
        section.hidden = !hits || (shown !== '' && section.dataset.group !== shown);
        any = any || !section.hidden;
      });
      document.getElementById('gnone').hidden = any;
    };
    find.addEventListener('input', filter);
    const buttons = document.querySelectorAll('[data-show]');
    buttons.forEach((button) => button.addEventListener('click', () => {
      shown = button.dataset.show;
      buttons.forEach((b) => b.setAttribute('aria-pressed', String(b === button)));
      filter();
    }));
  }

  const cards = document.getElementById('waiting');
  const card = (row, agent) => {
    const shown = document.createElement('div');
    shown.className = 'waitcard';
    shown.dataset.card = row.dataset.run;
    const text = document.createElement('div');
    const lead = document.createElement('b');
    lead.textContent = agent + ' is waiting for your reply';
    text.append(lead, document.createElement('br'), row.querySelector('.q').textContent);
    const link = document.createElement('a');
    link.href = row.getAttribute('href');
    link.textContent = 'Reply';
    shown.append(text, link);
    return shown;
  };
  const pollRows = () => {
    const live = Array.from(document.querySelectorAll('.list a[data-run]'))
      .filter((row) => LIVE.includes(row.dataset.status));
    if (!live.length) return;
    Promise.all(live.map((row) => state(row.dataset.run).then((s) => {
      if (!s || s.status === row.dataset.status) return;
      row.dataset.status = s.status;
      const st = row.querySelector('.st');
      st.className = 'st ' + s.status;
      st.textContent = s.label;
      row.classList.toggle('new', s.status === 'waiting');
      const shown = Array.from(cards.children).find((c) => c.dataset.card === row.dataset.run);
      if (s.status !== 'waiting') { if (shown) shown.remove(); }
      else if (!shown) cards.append(card(row, s.agent));
    }, () => {}))).then(() => setTimeout(pollRows, 2000));
  };
  if (cards) setTimeout(pollRows, 2000);

  // A question's page.
  const main = document.querySelector('.main[data-run]');
  if (!main) return;
  const id = main.dataset.run;
  const status = main.dataset.status;
  const waiting = main.dataset.waiting;
  let lines = main.dataset.lines;
  const thread = document.getElementById('thread');
  const steps = document.getElementById('steps');
  const panel = document.getElementById('panel');
  const toggle = document.querySelector('[data-toggle]');
  const toBottom = () => { thread.parentElement.scrollTop = thread.parentElement.scrollHeight; };
  toBottom();

  const clearHits = () => {
    panel.querySelectorAll('tr.hit').forEach((tr) => tr.classList.remove('hit'));
  };
  const setOpen = (open) => {
    main.classList.toggle('open', open);
    toggle.setAttribute('aria-expanded', String(open));
    if (!open) clearHits();
  };
  const goTo = (target) => {
    const el = document.getElementById(target);
    if (!el) return;
    const top = el.getBoundingClientRect().top - panel.getBoundingClientRect().top;
    panel.scrollTo({top: top + panel.scrollTop - 12, behavior: 'smooth'});
    const section = el.closest('section') || el;
    section.classList.add('flash');
    setTimeout(() => section.classList.remove('flash'), 900);
  };
  document.addEventListener('click', (e) => {
    const t = e.target.closest('[data-toggle],[data-close],[data-go],.n[data-num]');
    if (!t) return;
    if (t.hasAttribute('data-toggle')) { setOpen(!main.classList.contains('open')); return; }
    if (t.hasAttribute('data-close')) { setOpen(false); return; }
    clearHits();
    setOpen(true);
    if (t.dataset.num !== undefined) {
      const row = document.getElementById('num-' + t.dataset.num);
      if (row) row.classList.add('hit');
      goTo('num-' + t.dataset.num);
    } else if (t.dataset.go !== 'top') {
      goTo('sec-' + t.dataset.go);
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && main.classList.contains('open')) { setOpen(false); toggle.focus(); }
  });

  const since = Date.parse(main.dataset.since);
  const tick = () => {
    const shown = thread.querySelector('[data-elapsed]');
    if (!shown || isNaN(since)) return;
    const s = Math.max(0, Math.floor((Date.now() - since) / 1000));
    shown.textContent = Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
  };
  if (status === 'queued' || status === 'starting') { tick(); setInterval(tick, 1000); }

  const poll = () => state(id, '?lines=' + lines).then((s) => {
    if (s && (s.status !== status || (s.waiting || '') !== waiting)) { location.reload(); return; }
    if (s && s.thread !== undefined) {
      const open = Array.from(steps.querySelectorAll('details'), (d) => d.open);
      lines = String(s.lines);
      thread.innerHTML = s.thread;
      steps.innerHTML = s.steps;
      steps.querySelectorAll('details').forEach((d, i) => { d.open = Boolean(open[i]); });
      localize(thread);
      localize(steps);
      tick();
      toBottom();
    }
    setTimeout(poll, 2000);
  }, () => setTimeout(poll, 2000));
  if (LIVE.includes(status)) setTimeout(poll, 2000);

  // Replying to the question the agent waits on.
  const words = document.querySelector('form[data-words]');
  if (!words) return;
  const input = words.querySelector('input');
  const sendButton = words.querySelector('.send');
  const enable = (on) => {
    document.querySelectorAll('[data-option]').forEach((b) => { b.disabled = !on; });
    input.disabled = !on;
    sendButton.disabled = !on;
  };
  const fail = (text) => {
    const error = document.getElementById('reply-error');
    error.textContent = 'The reply was not sent. ' + text;
    error.hidden = false;
    enable(true);
  };
  const send = (body, said) => {
    const asked = document.querySelector('[data-reply]');
    if (!asked) return;
    document.getElementById('reply-error').hidden = true;
    enable(false);
    fetch(asked.dataset.reply, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
    }).then((r) => {
      if (r.ok) {
        const mine = document.createElement('div');
        mine.className = 'me';
        mine.textContent = said;
        thread.append(mine);
        input.value = '';
        toBottom();
        return;
      }
      if (r.status === 404) {
        fail(asked.dataset.agent + ' is no longer waiting on this question.');
        return;
      }
      return r.text().then(fail);
    }, () => {
      fail('Check your connection and send it again.');
    });
  };
  document.addEventListener('click', (e) => {
    const option = e.target.closest('[data-option]');
    if (!option || option.disabled) return;
    send({option: Number(option.dataset.option)}, option.textContent);
  });
  words.addEventListener('submit', (e) => {
    e.preventDefault();
    send({words: input.value}, input.value);
  });
})();
"""


@dataclass(frozen=True)
class Status:
    """Where a run stands, as its page and the home page show it."""

    key: str
    """queued, starting, working, waiting, answered, declined or failed."""
    reason: str | None = None
    """Why a failed run failed, as the runner or the gate recorded it."""
    cause: str | None = None
    """Why a failed run failed, in the asker's words."""

    def html(self) -> str:
        return status_html(self.key, STATUS_WORDS[self.key])


def agent_name(agent: str | None) -> str:
    """The agent's name as the pages show it; empty for a run no runner has taken."""
    return "" if agent is None else AGENT_NAMES[agent]


def run_status(
    submission: Submission,
    lines: Sequence[Mapping[str, Any]],
    waiting: bool,
    warehouse_starting: bool,
) -> Status:
    """A run's status from its submission, its receipt lines, whether a question of it waits and
    whether questions wait for the warehouse to start.

    A run no runner has taken is queued, or starting while the warehouse starts; it fails when the
    warehouse cannot take it, with the reason the gate gave in the asker's words. A done run that
    recorded an answer is answered, or declined when its last answer declines, whatever the agent's
    exit status and even when the runner or a gate restart ended it; one that recorded none failed:
    the runner stopped or the gate restarted during it, its agent finished without answering, or
    its agent exited with an error."""
    if not submission.claimed and not submission.done:
        return Status("starting" if warehouse_starting else "queued")
    if not submission.done:
        return Status("waiting" if waiting else "working")
    answers = [line for line in lines if line["kind"] == "answer"]
    if answers:
        return Status("declined" if answers[-1].get("declined", False) else "answered")
    if not submission.claimed:
        reason = submission.reason or ""
        return Status("failed", reason, reason)
    if submission.reason is not None:
        return Status("failed", submission.reason, "The service stopped while this was running.")
    agent = agent_name(submission.agent)
    if submission.exit == 0:
        return Status(
            "failed",
            f"{agent} stopped without answering",
            f"{agent} finished without giving an answer.",
        )
    return Status(
        "failed",
        f"{agent} exited with status {submission.exit}",
        f"{agent} stopped with an error before answering.",
    )


@dataclass(frozen=True)
class _Run:
    """A run asked here, with its receipt lines and the question it waits on, if any."""

    submission: Submission
    lines: list[dict[str, Any]]
    asked: Question | None
    status: Status
    agent: str
    """The agent's name as pages show it; empty until a runner takes the run."""

    @property
    def final(self) -> Line | None:
        """The run's answer: its last answer line, once the run ended on one."""
        if self.status.key not in ("answered", "declined"):
            return None
        return [line for line in self.lines if line["kind"] == "answer"][-1]


def _sys(text: str, at: str | None = None, css: str = "") -> str:
    """A step line in the thread: its time when given, then what happened."""
    when = f"{time_html(at)} · " if at is not None else ""
    return f'<div class="sys{" " + css if css else ""}"><span>{when}{text}</span></div>'


def _bot(agent: str, body: str, css: str = "", attributes: str = "") -> str:
    return (
        f'<div class="bot{" " + css if css else ""}"{attributes}>'
        f'<div class="from">{escape(agent)}</div>{body}</div>'
    )


def _together(steps: Sequence[Line], glossary: Glossary, agent: str) -> str:
    """Steps between two messages of an ended run, said in one line: what was done, how often."""
    said: dict[str, str] = {}
    counts: dict[str, int] = {}
    for line in steps:
        kind = "replaced" if line["kind"] == "answer" else line["kind"]
        counts[kind] = counts.get(kind, 0) + 1
        if kind not in said:
            first = step_summary(line, glossary, agent, replaced=kind == "replaced")
            said[kind] = first[:1].lower() + first[1:]
    phrases = []
    for kind, n in counts.items():
        if n == 1:
            phrases.append(
                {"search": "searched the glossary", "query": "ran a query"}.get(kind, said[kind])
            )
        else:
            phrases.append(
                {
                    "search": f"searched the glossary {n} times",
                    "lookup": f"looked up {n} things",
                    "query": f"ran {n} queries",
                    "replaced": f"wrote {n} answers it later replaced",
                    "error": f"tried {n} calls the gate refused or that failed",
                    "asked": f"asked {n} questions no reply came to",
                }.get(kind, said[kind])
            )
    text = " · ".join(phrases)
    return _sys(text[:1].upper() + text[1:])


def _answer(run: _Run, final: Line) -> str:
    """The run's answer as the agent's message, its numbers marked, with what it rests on."""
    agent = run.agent
    views = f"/runs/{escape(run.submission.run_id)}/views"
    declined = run.status.key == "declined"
    lead = (
        f'<div class="lead">{escape(agent)} says this data can\'t answer the question.</div>'
        if declined
        else ""
    )
    coverage = f'<p class="note">{COVERAGE}</p>' if declined else ""
    body = (
        f"{lead}{answer_text_html(final['text'], final['prose'])}"
        f"{check_line(final['prose'], agent)}{coverage}"
        f"{tags_html(final, run.lines, agent)}"
        '<div class="acts"><button type="button" class="btn" data-go="top">Details</button>'
        f'<a class="btn" href="{views}/reviewer">Review</a></div>'
    )
    return _bot(agent, body)


def _failed(run: _Run) -> str:
    body = (
        '<div class="lead">This question did not finish.</div>'
        f"{escape(run.status.cause or '')}"
        '<div class="acts"><form method="post" action="/runs">'
        f'<input type="hidden" name="question" value="{escape(run.submission.question)}">'
        '<button type="submit" class="btn pri">Ask again</button></form>'
        '<button type="button" class="btn" data-go="top">Details</button></div>'
    )
    return f'<div class="bot bad"><div class="from">Something went wrong</div>{body}</div>'


def _waiting_on(run: _Run, asked: Question) -> str:
    """The question the agent waits on, with its options as buttons; the reply goes to the
    route in `data-reply`."""
    reply = f"/api/runs/{escape(run.submission.run_id)}/questions/{escape(asked.id)}"
    chips = "".join(
        f'<button type="button" class="chip" data-option="{number}">{escape(option)}</button>'
        for number, option in enumerate(asked.options, start=1)
    )
    body = escape(asked.question) + (f'<div class="chips">{chips}</div>' if chips else "")
    attributes = f' data-reply="{reply}" data-agent="{escape(run.agent)}"'
    return (
        _bot(run.agent, body, attributes=attributes)
        + '<p class="alert" role="alert" id="reply-error" hidden></p>'
    )


def _thread(run: _Run, glossary: Glossary) -> str:
    """The conversation: the question, each step, each question the agent asked with the reply,
    then the answer, the question waiting on the asker, why it did not finish or what is going on.
    An ended run says the steps between two messages in one line; a live or failed one shows each
    step with its time."""
    items = [f'<div class="me">{escape(run.submission.question)}</div>']
    final = run.final
    answers = [line for line in run.lines if line["kind"] == "answer"]
    last = answers[-1] if answers else None
    pending: list[Line] = []

    def flush() -> None:
        if final is not None:
            if pending:
                items.append(_together(pending, glossary, run.agent))
        else:
            for line in pending:
                replaced = line["kind"] == "answer" and line is not last
                items.append(
                    _sys(step_summary(line, glossary, run.agent, replaced=replaced), line["at"])
                )
        pending.clear()

    for line in run.lines:
        if line["kind"] == "ask":
            flush()
            items.append(_bot(run.agent, escape(line["question"])))
            items.append(f'<div class="me">{escape(line["reply"]["words"])}</div>')
        elif line is final:
            flush()
            items.append(_answer(run, line))
        else:
            pending.append(line)
    flush()
    key = run.status.key
    if key == "queued":
        items.append(_sys("Not picked up yet · <span data-elapsed>0:00</span>", css="idle"))
    elif key == "starting":
        items.append(
            _sys(
                "Starting the data warehouse. Your question starts once it's running · "
                "<span data-elapsed>0:00</span>",
                css="live",
            )
        )
    elif key == "working":
        dots = '<span class="dots" aria-label="working"><i></i><i></i><i></i></span>'
        items.append(_sys(f"{escape(run.agent)} is working {dots}", css="live"))
    elif key == "waiting" and run.asked is not None:
        items.append(_waiting_on(run, run.asked))
    elif key == "failed":
        items.append(_failed(run))
    return "".join(items)


def _composer(run: _Run) -> str:
    """The bottom bar: a box for the asker's own words while the agent waits on them, a link
    home once the question has ended."""
    key = run.status.key
    run_id = escape(run.submission.run_id)
    if key in ("queued", "starting", "working"):
        placeholder = (
            f"{escape(run.agent)} is working on it" if key == "working" else "Not started yet"
        )
        return (
            f'<div><input disabled placeholder="{placeholder}" aria-label="Your answer">'
            '<button type="button" class="send" disabled>Send</button></div>'
        )
    if key == "waiting":
        return (
            '<form data-words><input name="words" required autocomplete="off" '
            'placeholder="Or answer in your own words" aria-label="Your answer">'
            '<button type="submit" class="send">Send</button></form>'
        )
    if key == "declined":
        return f'<div><a class="newq" href="/?again={run_id}">Ask a different question</a></div>'
    return '<div><a class="newq" href="/">Ask another question</a></div>'


def _steps(run: _Run, glossary: Glossary) -> str:
    """The body of "What <agent> did": every step, opening in place to its detail."""
    if run.lines:
        return (
            '<p class="hint">Open a step for the technical detail.</p>'
            f"{steps_html(run.lines, glossary, run.agent)}"
        )
    empty = {
        "queued": "Nothing yet: the question hasn't been picked up.",
        "starting": "Nothing yet: the question hasn't been picked up.",
        "failed": "It stopped before its first step.",
    }.get(run.status.key, "Nothing yet.")
    return f'<p class="empty">{empty}</p>'


def _panel(run: _Run, glossary: Glossary) -> str:
    """The details panel: where the question stands, what the answer rests on, its numbers and
    every step."""
    final = run.final
    agent = run.agent
    if final is not None:
        rests = rests_html(final, run.lines, glossary, agent)
        numbers = numbers_html(final["prose"], agent)
    else:
        none = (
            "No answer: the question did not finish."
            if run.status.key == "failed"
            else "Shows once there is an answer."
        )
        rests = numbers = f'<p class="empty">{none}</p>'
    named = f"<span>{escape(agent)}</span>" if agent else ""
    review = (
        '<div class="pfoot">'
        f'<a class="btn" href="/runs/{escape(run.submission.run_id)}/views/reviewer">Review</a>'
        "</div>"
        if final is not None
        else ""
    )
    did = f"What {escape(agent)} did" if agent else "Steps"
    return (
        '<aside class="panel" id="panel" aria-label="Details"><div>'
        '<div class="ph"><h2>Details</h2>'
        '<button type="button" class="x" data-close aria-label="Close details">×</button></div>'
        f'<div class="meta">{run.status.html()}'
        f"<span>Asked {time_html(run.submission.submitted_at)}</span>{named}</div>"
        f'<section id="sec-rests"><h3>What this answer rests on</h3>{rests}</section>'
        f'<section id="sec-nums"><h3>The numbers</h3>{numbers}</section>'
        f'<section id="sec-steps"><h3>{did}</h3><div id="steps">{_steps(run, glossary)}</div>'
        f"</section>{review}</div></aside>"
    )


def _page(title: str, top: str, main: str) -> HTMLResponse:
    return HTMLResponse(
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light">'
        f"<title>{escape(title)}</title><style>{_KIT}</style></head>"
        f'<body><div class="app"><header class="top">{top}</header>{main}</div>'
        f"<script>{_SCRIPT}</script></body></html>\n",
        headers=_NO_FRAMING,
    )


_BACK = '<a class="back" href="/">← Your questions</a>'


def _same_origin(request: Request) -> bool:
    """Whether a request comes from a page of the gate's own origin, as a browser's Origin header
    says on every POST. A page of another site, or of another port of 127.0.0.1, sends its own."""
    return request.headers.get("origin") == f"http://{request.headers.get('host')}"


_OTHER_ORIGIN = "refused: the request did not come from the gate's own pages"


class Ui:
    """The pages, which take no key, and the runner's routes, behind the asker's token."""

    def __init__(self, gate: Gate, asker: AskerRoutes) -> None:
        self.gate = gate
        self.asker = asker
        self.submissions = gate.submissions

    def routes(self) -> list[Route]:
        return [
            Route("/", self.home, methods=["GET"]),
            Route("/runs", self.submit, methods=["POST"]),
            Route("/runs/{run_id}", self.run_page, methods=["GET"]),
            Route("/runs/{run_id}/views/{view}", self.view, methods=["GET"]),
            Route("/api/runs/{run_id}", self.run_state, methods=["GET"]),
            Route("/api/runs/{run_id}/questions/{question_id}", self.reply, methods=["POST"]),
            Route("/api/warehouse", self.warehouse, methods=["GET"]),
            Route("/glossary", self.glossary, methods=["GET"]),
            Route("/runner/claim", self.claim, methods=["POST"]),
            Route("/runner/{run_id}/done", self.done, methods=["POST"]),
        ]

    def _starting(self) -> bool:
        """Whether questions wait for the warehouse to start."""
        return self.gate.gatekeeper.starting_since is not None

    # The home page and asking

    async def home(self, request: Request) -> Response:
        again = self.submissions.get(request.query_params.get("again", ""))
        return self._home(question=again.question if again is not None else "")

    def _home(self, error: bool = False, question: str = "") -> HTMLResponse:
        alert = (
            '<p class="alert" role="alert">Write a question, then press Ask.</p>' if error else ""
        )
        focus = " autofocus" if question else ""
        form = (
            '<h1><label for="question">Ask about US flights</label></h1>'
            f'{alert}<form class="ask{" err" if error else ""}" method="post" action="/runs">'
            f'<textarea id="question" name="question" rows="2" placeholder="{_PLACEHOLDER}"{focus}>'
            f"{escape(question)}</textarea>"
            f'<div class="askrow"><span class="scope">{COVERAGE}</span>'
            '<button type="submit" class="go">Ask</button></div></form>'
        )
        submissions = self.submissions.newest_first()
        if not submissions:
            examples = "".join(
                f'<button type="button" data-fill="{escape(example)}">{escape(example)}</button>'
                for example in _EXAMPLES
            )
            listing = f'<h2>Try one of these</h2><div class="ex">{examples}</div>'
        else:
            by_run = self._lines_by_run()
            asked = {s.run_id: s for s in submissions}
            waiting = [q for q in self.gate.questions.waiting() if q.run_id in asked]
            waiting_runs = {q.run_id for q in waiting}
            cards = "".join(
                f'<div class="waitcard" data-card="{escape(q.run_id)}"><div>'
                f"<b>{escape(agent_name(asked[q.run_id].agent))} is waiting for your reply</b>"
                f'<br>{escape(asked[q.run_id].question)}</div><a href="/runs/{escape(q.run_id)}">'
                "Reply</a></div>"
                for q in {q.run_id: q for q in waiting}.values()
            )
            rows = []
            starting = self._starting()
            for s in submissions:
                status = run_status(s, by_run.get(s.run_id, []), s.run_id in waiting_runs, starting)
                new = ' class="new"' if status.key == "waiting" else ""
                rows.append(
                    f'<a href="/runs/{escape(s.run_id)}"{new} data-run="{escape(s.run_id)}" '
                    f'data-status="{status.key}"><span class="q">{escape(s.question)}</span>'
                    f'<span class="when">{time_html(s.submitted_at, "day")}</span>'
                    f"{status.html()}</a>"
                )
            listing = (
                f'<div id="waiting">{cards}</div><h2>Your questions</h2>'
                f'<div class="list">{"".join(rows)}</div>'
            )
        top = (
            '<a class="brand" href="/">answer-lineage</a>'
            '<a class="toplink" href="/glossary">Glossary</a>'
        )
        line = '<p class="whline" id="warehouse" role="status" hidden></p>'
        main = f'<main class="home"><div>{line}{form}{listing}</div></main>'
        return _page("Ask about US flights", top, main)

    async def submit(self, request: Request) -> Response:
        if not _same_origin(request):
            return PlainTextResponse(_OTHER_ORIGIN, status_code=403)
        form = await request.form()
        question = form.get("question")
        question = question.strip() if isinstance(question, str) else ""
        if not question:
            page = self._home(error=True)
            page.status_code = 400
            return page
        submission = self.submissions.submit(question)
        return RedirectResponse(f"/runs/{submission.run_id}", status_code=303)

    # A run

    def _run(self, submission: Submission) -> _Run:
        asked = next(
            (q for q in self.gate.questions.waiting() if q.run_id == submission.run_id), None
        )
        # The question still waiting shows with its reply box, not as a step with no reply.
        lines = [
            line
            for line in self.gate.run_lines(submission.run_id)
            if asked is None or line["kind"] != "asked" or line["question_id"] != asked.id
        ]
        return _Run(
            submission,
            lines,
            asked,
            run_status(submission, lines, asked is not None, self._starting()),
            agent_name(submission.agent),
        )

    async def run_page(self, request: Request) -> Response:
        submission = self.submissions.get(request.path_params["run_id"])
        if submission is None:
            main = (
                '<main class="nf"><div><b>No question at this link.</b>'
                '<a class="btn" href="/">All questions</a></div></main>'
            )
            page = _page("Not found", _BACK, main)
            page.status_code = 404
            return page
        run = self._run(submission)
        glossary = self.gate.glossary
        question = escape(submission.question)
        top = (
            f'{_BACK}<span class="ttl">{question}</span>{run.status.html()}'
            '<button type="button" class="dbtn" data-toggle aria-expanded="false" '
            'aria-controls="panel">Details</button>'
        )
        main = (
            f'<main class="main" data-run="{escape(submission.run_id)}" '
            f'data-status="{run.status.key}" '
            f'data-waiting="{escape(run.asked.id) if run.asked else ""}" '
            f'data-lines="{len(run.lines)}" data-since="{escape(submission.submitted_at)}">'
            f'<div class="conv"><div class="thread"><div id="thread">{_thread(run, glossary)}'
            f'</div></div><div class="composer">{_composer(run)}</div></div>'
            f'<div class="scrim" data-close></div>{_panel(run, glossary)}</main>'
        )
        shown = (
            f"{run.agent} asks you" if run.status.key == "waiting" else STATUS_WORDS[run.status.key]
        )
        return _page(f"{shown} · {submission.question}", top, main)

    async def view(self, request: Request) -> Response:
        run_id = request.path_params["run_id"]
        if self.submissions.get(run_id) is None:
            return PlainTextResponse("no question was asked here with that run", status_code=404)
        response = self.asker.view_page(run_id, request.path_params["view"], asked_here=True)
        response.headers.update(_NO_FRAMING)
        return response

    async def run_state(self, request: Request) -> Response:
        """Where a run stands. With `?lines=n` and a run that has other than n receipt lines, also
        the thread and the steps, as the question page shows them."""
        submission = self.submissions.get(request.path_params["run_id"])
        if submission is None:
            return JSONResponse({"error": "no question was asked with that run"}, status_code=404)
        run = self._run(submission)
        state: dict[str, Any] = {
            "status": run.status.key,
            "label": STATUS_WORDS[run.status.key],
            "reason": run.status.reason,
            "agent": run.agent or None,
            "waiting": run.asked.id if run.asked else None,
            "lines": len(run.lines),
        }
        known = request.query_params.get("lines")
        if known is not None and known != str(len(run.lines)):
            state["thread"] = _thread(run, self.gate.glossary)
            state["steps"] = _steps(run, self.gate.glossary)
        return JSONResponse(state)

    async def reply(self, request: Request) -> Response:
        """A reply to the agent's waiting question, as `POST /questions/{id}` takes it, for a
        question of a run asked here."""
        if not _same_origin(request):
            return PlainTextResponse(_OTHER_ORIGIN, status_code=403)
        run_id, question_id = request.path_params["run_id"], request.path_params["question_id"]
        waiting = {(q.run_id, q.id) for q in self.gate.questions.waiting()}
        if self.submissions.get(run_id) is None or (run_id, question_id) not in waiting:
            return PlainTextResponse("no such question is waiting", status_code=404)
        return await self.asker.reply(request, question_id)

    # The runner

    async def claim(self, request: Request) -> Response:
        if not self.asker.is_asker(request):
            return JSONResponse({"error": "the asker's token is required"}, status_code=401)
        try:
            body = await request.json()
        except ValueError:
            body = None
        agent = body.get("agent") if isinstance(body, dict) else None
        if not isinstance(body, dict) or len(body) != 1 or agent not in AGENT_NAMES:
            names = " or ".join(f'"{name}"' for name in AGENT_NAMES)
            return JSONResponse({"error": f'send {{"agent": {names}}}'}, status_code=400)
        gatekeeper = self.gate.gatekeeper
        if not self.submissions.unclaimed():
            gatekeeper.idle()
            return Response(status_code=204)
        readiness = await anyio.to_thread.run_sync(gatekeeper.check)
        if readiness.cause is not None:
            for waiting in self.submissions.unclaimed():
                self.submissions.give_up(waiting.run_id, readiness.cause)
            return Response(status_code=204)
        if readiness.since is not None:
            for waiting in self.submissions.unclaimed():
                submitted_at = datetime.fromisoformat(waiting.submitted_at)
                if gatekeeper.timed_out(submitted_at, readiness.since):
                    self.submissions.give_up(waiting.run_id, gatekeeper.timeout_cause())
            if not self.submissions.unclaimed():
                gatekeeper.idle()
            return Response(status_code=204)
        submission = self.submissions.claim(agent)
        if submission is None:
            return Response(status_code=204)
        return JSONResponse(
            {
                "run_id": submission.run_id,
                "question": submission.question,
                "agent": submission.agent,
            }
        )

    # The warehouse and the glossary

    async def warehouse(self, request: Request) -> Response:
        """Whether the warehouse runs, with the line the home page shows while it does not."""
        try:
            state = await anyio.to_thread.run_sync(self.gate.warehouse.state)
        except Exception as error:
            text = f"The app couldn't check the data warehouse: {error}"
            return JSONResponse({"running": False, "text": text})
        return JSONResponse({"running": state.name == "RUNNING", "text": describe(state)})

    async def glossary(self, request: Request) -> Response:
        """The glossary as one list: a find box and a button per group over the certified
        measures, each with its calculation and sources, then each group of terms, every term
        with its meaning, columns and sources; then the data's columns, each with the terms that
        name it. The page's script hides what the find box and the group buttons leave out."""
        glossary = self.gate.glossary
        sources = glossary.sources

        def cited(keys: Sequence[str]) -> str:
            return "; ".join(
                f'<a href="{escape(sources[key].url or "")}" rel="noreferrer">'
                f"{escape(sources[key].title)}</a>"
                if sources[key].url
                else escape(sources[key].title)
                for key in keys
            )

        def codes(names: Sequence[str]) -> str:
            return "".join(f"<code>{escape(name)}</code>" for name in names)

        def findable(*texts: str) -> str:
            return escape(" ".join(texts).lower())

        measures = "".join(
            f'<div class="gm" '
            f'data-find="{findable(m.name, m.definition, *m.calculation.columns())}">'
            f'<div class="gn">{escape(m.name)}<span class="cert">Certified</span></div>'
            f"<p>{escape(m.definition)}</p><dl>"
            f"<dt>Counted on top</dt><dd><code>{escape(m.calculation.top)}</code></dd>"
            "<dt>Counted underneath</dt><dd>"
            + (
                f"<code>{escape(m.calculation.bottom)}</code>"
                if m.calculation.bottom
                else "every flight"
            )
            + f"</dd><dt>Period</dt><dd><code>{escape(m.calculation.period)}</code>"
            + (
                f" or {', '.join(f'<code>{escape(p)}</code>' for p in m.calculation.period_parts)}"
                if m.calculation.period_parts
                else ""
            )
            + f"</dd><dt>Sources</dt><dd>{cited(m.sources)}</dd></dl></div>"
            for m in glossary.measures
        )
        groups: dict[str, list[str]] = {}
        for term in glossary.terms:
            groups.setdefault(term.group, []).append(
                f'<div class="gt" '
                f'data-find="{findable(term.name, term.definition, *term.columns)}">'
                f'<div class="gn">{escape(term.name)}</div><div><p>{escape(term.definition)}</p>'
                f'<div class="gx">{codes(term.columns)}<span>Source: {cited(term.sources)}</span>'
                "</div></div></div>"
            )
        terms = "".join(
            f'<section data-group="{escape(group)}"><h2>{escape(group)}</h2>'
            f'<div class="gl">{"".join(entries)}</div></section>'
            for group, entries in groups.items()
        )
        tables = "".join(
            f"<details><summary>The {escape(table)} table: {len(columns)} columns</summary>"
            '<table class="data"><thead><tr><th>Column</th><th>Type</th><th>Glossary term</th>'
            "</tr></thead><tbody>"
            + "".join(
                f"<tr><td><code>{escape(column)}</code></td><td>{escape(kind)}</td>"
                f"<td>{escape(', '.join(glossary_terms([f'{table}.{column}'], glossary)))}</td>"
                "</tr>"
                for column, kind in columns.items()
            )
            + "</tbody></table></details>"
            for table, columns in self.gate.schema.tables.items()
        )
        buttons = "".join(
            f'<button type="button" data-show="{escape(group)}" aria-pressed="false">'
            f"{escape(group)}</button>"
            for group in ("Measures", *groups)
        )
        main = (
            '<main class="home gloss"><div><h1>Glossary</h1>'
            '<p class="lede">The terms the data defines. Use them in a question and the agent '
            "reads them as written here.</p>"
            '<div class="gbar"><input type="search" id="gfind" autocomplete="off" '
            'placeholder="Find a term, meaning or column" aria-label="Find a term, meaning or '
            'column"><div class="seg" role="group" aria-label="Show">'
            '<button type="button" data-show="" aria-pressed="true">All</button>'
            f"{buttons}</div></div>"
            f'<section data-group="Measures"><div class="gms">{measures}</div></section>{terms}'
            f'<section data-group="" data-whole><h2>The data</h2><div class="gl tables">{tables}'
            '</div></section><p class="gnone" id="gnone" hidden>No term matches.</p></div></main>'
        )
        return _page("Glossary", _BACK, main)

    async def done(self, request: Request) -> Response:
        if not self.asker.is_asker(request):
            return JSONResponse({"error": "the asker's token is required"}, status_code=401)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "the body is not JSON"}, status_code=400)
        exit_status = body.get("exit") if isinstance(body, dict) else None
        reason = body.get("reason") if isinstance(body, dict) else None
        valid_exit = isinstance(exit_status, int) and not isinstance(exit_status, bool)
        valid_reason = isinstance(reason, str) and reason.strip() != ""
        if not isinstance(body, dict) or len(body) != 1 or not (valid_exit or valid_reason):
            return JSONResponse({"error": 'send {"exit": n} or {"reason": "..."}'}, status_code=400)
        try:
            self.submissions.finish(
                request.path_params["run_id"],
                exit_status if valid_exit else None,
                reason.strip() if valid_reason and isinstance(reason, str) else None,
            )
        except KeyError:
            return JSONResponse({"error": "no question was asked with that run"}, status_code=404)
        except NotRunning as refused:
            return JSONResponse({"error": str(refused)}, status_code=409)
        return JSONResponse({"run_id": request.path_params["run_id"]})

    def _lines_by_run(self) -> dict[str, list[dict[str, Any]]]:
        """The receipt log's lines, by run, read once."""
        by_run: dict[str, list[dict[str, Any]]] = {}
        if self.gate.receipt_log.exists():
            with self.gate.receipt_log.open(encoding="utf-8") as log:
                for text in log:
                    line = json.loads(text)
                    by_run.setdefault(line.get("run_id"), []).append(line)
        return by_run
