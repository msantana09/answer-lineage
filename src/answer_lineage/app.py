"""The browser pages the gate serves to the asker, and the routes the runner takes questions from.

A person signs in by pasting the asker's token (`/sign-in`), for a session the gate keeps in an
HttpOnly cookie until sign-out or until the gate stops; every other page and route here needs
that session or the asker's token as a bearer header, through `AskerRoutes.is_asker`, so an
agent's token opens none of them.

- `GET /`: a question box with the agent to ask, and every question asked here, newest first,
  with where its run stands; its script reads `GET /api/runs/{run id}` every 2 seconds for each
  run still going and swaps in its new status.
- `POST /runs`: holds a question for the runner and opens its page.
- `GET /runs/{run id}`: the run's page: what the agent has done so far, the question it is waiting
  on you for, with its options and a box for your own words, and at the end the asker view, or
  why the run failed. Its script reads `GET /api/runs/{run id}` every 2 seconds and reloads the
  page when the run's state changes.
- `POST /runner/claim` and `POST /runner/{run id}/done`: scripts/serve_ui_runs.sh takes the oldest
  question no runner has taken (204 when there is none) and reports how its agent exited
  (`{"exit": n}`) or why it has no exit status (`{"reason": "..."}`).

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

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from answer_lineage.submissions import NotRunning, Submission

if TYPE_CHECKING:
    from answer_lineage.gate import AskerRoutes, Gate

AGENT_NAMES = {"claude": "Claude", "codex": "Codex"}
_STYLE_DIR = Path(__file__).parent / "style"
_KIT = "".join(
    (_STYLE_DIR / name).read_text(encoding="utf-8") for name in ("tokens.css", "app.css")
)

_STYLE = """
.col{width:100%;max-width:880px;margin:0 auto;display:flex;flex-direction:column;gap:16px}
.topbar .brand{color:var(--ink)}
.topbar .brand:hover{text-decoration:none}
.field{display:block;width:100%;min-height:76px;padding:8px 10px;resize:vertical;
  border:1px solid var(--border-strong);border-radius:var(--r-control);background:var(--surface);
  font:inherit;font-size:14px;color:var(--ink)}
.field::placeholder{color:var(--ink-2)}
.field:focus{outline:0;border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.seg label{position:relative;padding:0 10px;height:28px;display:flex;align-items:center;
  color:var(--ink-2);font-weight:500;border-right:1px solid var(--border-strong);
  background:var(--surface);font-size:13px;cursor:pointer}
.seg label:last-child{border-right:0}
.seg input{position:absolute;opacity:0;pointer-events:none}
.seg label:has(input:checked){background:var(--accent-soft);color:var(--accent-ink)}
.seg label:has(input:focus-visible){outline:2px solid var(--accent);outline-offset:-2px}
.ask-row{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
.opts{display:flex;flex-direction:column;align-items:flex-start;gap:6px}
.opts .btn{height:auto;min-height:30px;padding:5px 12px;white-space:normal;text-align:left}
.reply{display:flex;gap:8px}
.reply .input{flex:1;width:auto}
.answer-frame{display:block;width:100%;min-height:320px;border:1px solid var(--border);
  border-radius:var(--r-surface);background:var(--surface)}
.trail li{color:var(--ink);align-items:flex-start;gap:12px}
.trail time{flex:none;width:76px;font-size:12px;color:var(--ink-2);
  font-variant-numeric:tabular-nums;padding-top:1px}
.trail code{font-size:12px}
.trail li.now{color:var(--ink-2);font-weight:400;align-items:center}
.hd-card .title .meta{align-self:center}
.tbl.runs{table-layout:fixed}
.tbl td a{color:var(--ink);font-weight:500}
.tbl time{white-space:nowrap}
.signin{margin:64px auto 0;width:100%;max-width:420px}
.signin .input{width:100%}
"""

_SCRIPT = """
(function () {
  function localize(root) {
    root.querySelectorAll('time[datetime]').forEach(function (t) {
      var d = new Date(t.getAttribute('datetime'));
      if (isNaN(d)) return;
      t.textContent = t.hasAttribute('data-day')
        ? d.toLocaleString([], {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'})
        : d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', second: '2-digit'});
    });
  }
  localize(document);
  var LIVE = ['queued', 'working', 'waiting'];
  function state(id) {
    return fetch('/api/runs/' + encodeURIComponent(id), {cache: 'no-store'}).then(function (r) {
      if (r.status === 401) { location.href = '/sign-in'; return null; }
      return r.ok ? r.json() : null;
    });
  }
  var asking = document.querySelector('form[action="/runs"]');
  if (asking) {
    asking.addEventListener('submit', function () {
      asking.querySelector('button[type=submit]').disabled = true;
    });
    window.addEventListener('pageshow', function () {
      asking.querySelector('button[type=submit]').disabled = false;
    });
  }
  function pollRows() {
    var live = Array.prototype.filter.call(document.querySelectorAll('[data-row]'), function (td) {
      return LIVE.indexOf(td.getAttribute('data-status')) >= 0;
    });
    if (!live.length) return;
    Promise.all(live.map(function (td) {
      return state(td.getAttribute('data-row')).then(function (s) {
        if (s && s.status !== td.getAttribute('data-status')) {
          td.innerHTML = s.badge;
          td.setAttribute('data-status', s.status);
        }
      }, function () {});
    })).then(function () { setTimeout(pollRows, 2000); });
  }
  setTimeout(pollRows, 2000);
  var run = document.querySelector('[data-run]');
  if (!run) return;
  var id = run.getAttribute('data-run');
  var status = run.getAttribute('data-status');
  var waiting = run.getAttribute('data-waiting') || '';
  var frame = document.querySelector('iframe.answer-frame');
  if (frame) {
    var fit = function () {
      try {
        var border = frame.offsetHeight - frame.clientHeight;
        var content = frame.contentDocument.documentElement.offsetHeight;
        frame.style.height = content + border + 'px';
      } catch (e) {}
    };
    frame.addEventListener('load', fit);
    window.addEventListener('resize', fit);
    fit();
  }
  var trail = document.getElementById('trail');
  function poll() {
    state(id).then(function (s) {
      var changed = s && (s.status !== status || (s.waiting || '') !== waiting);
      if (changed) { location.reload(); return; }
      if (s && trail) { trail.innerHTML = s.trail; localize(trail); }
      setTimeout(poll, 2000);
    }, function () { setTimeout(poll, 2000); });
  }
  if (LIVE.indexOf(status) >= 0) setTimeout(poll, 2000);
  var ask = document.querySelector('[data-question]');
  if (!ask) return;
  var error = ask.querySelector('.alert');
  function enable(on) {
    ask.querySelectorAll('button').forEach(function (b) { b.disabled = !on; });
  }
  function fail(text) {
    error.querySelector('p').textContent = text;
    error.hidden = false;
    enable(true);
  }
  function send(body) {
    enable(false);
    var url = '/questions/' + encodeURIComponent(ask.getAttribute('data-question'));
    fetch(url, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
    }).then(function (r) {
      if (r.ok) { ask.hidden = true; return; }
      if (r.status === 401) { location.href = '/sign-in'; return; }
      if (r.status === 404) {
        fail(ask.getAttribute('data-agent') + ' is no longer waiting on this question.');
        return;
      }
      return r.text().then(fail);
    }, function () {
      fail('The gate did not answer. Check that it is running, then send again.');
    });
  }
  ask.querySelectorAll('[data-option]').forEach(function (b) {
    b.addEventListener('click', function () {
      send({option: Number(b.getAttribute('data-option'))});
    });
  });
  ask.querySelector('form').addEventListener('submit', function (e) {
    e.preventDefault();
    send({words: ask.querySelector('input[name=words]').value});
  });
})();
"""

_ICONS = """<svg class="sprite" aria-hidden="true" focusable="false">
<symbol id="i-chev" viewBox="0 0 16 16"><path d="M6 3.5L10.5 8 6 12.5"/></symbol>
<symbol id="i-alert" viewBox="0 0 16 16"><circle cx="8" cy="8" r="5.5"/>
<path d="M8 5v3.6M8 10.8v.1"/></symbol>
<symbol id="i-info" viewBox="0 0 16 16"><circle cx="8" cy="8" r="5.5"/>
<path d="M8 7.2v3.6M8 5.2v.1"/></symbol>
</svg>"""

_MARK = (
    '<svg class="mark" viewBox="0 0 22 22" aria-hidden="true"><rect width="22" height="22" rx="5"/>'
    '<path d="M6.5 8h9M6.5 11.5h9M6.5 15h5"/></svg>'
)


def _icon(name: str) -> str:
    return f'<svg class="ic" aria-hidden="true"><use href="#i-{name}"/></svg>'


@dataclass(frozen=True)
class Status:
    """Where a run stands, as its page and the home page show it."""

    key: str
    """queued, working, waiting, answered, declined or failed."""
    label: str
    tone: str
    """The badge's tone: success, warning, danger, or empty for grey."""
    reason: str | None = None
    """Why a failed run failed."""

    def badge(self) -> str:
        return f'<span class="badge {self.tone}"><span class="dot"></span>{self.label}</span>'


def run_status(submission: Submission, lines: Sequence[Mapping[str, Any]], waiting: bool) -> Status:
    """A run's status from its submission, its receipt lines and whether a question of it waits.

    A done run that recorded an answer is answered, or declined when its last answer declines,
    whatever the agent's exit status and even when the runner or a gate restart ended it; one that
    recorded none failed."""
    if not submission.claimed:
        return Status("queued", "Queued", "")
    if not submission.done:
        if waiting:
            return Status("waiting", "Waiting for you", "warning")
        return Status("working", "Working", "")
    answers = [line for line in lines if line["kind"] == "answer"]
    if answers:
        if answers[-1].get("declined", False):
            return Status("declined", "Declined", "")
        return Status("answered", "Answered", "success")
    if submission.reason is not None:
        return Status("failed", "Failed", "danger", submission.reason)
    agent = AGENT_NAMES.get(submission.agent, submission.agent)
    if submission.exit == 0:
        return Status("failed", "Failed", "danger", f"{agent} stopped without answering")
    return Status("failed", "Failed", "danger", f"{agent} exited with status {submission.exit}")


def _time(at: str, day: bool = False) -> str:
    """A time element the page's script rewrites in the reader's own time zone; UTC until then."""
    try:
        moment = datetime.fromisoformat(at)
    except ValueError:
        return escape(at)
    shown = moment.strftime("%d %b %H:%M UTC" if day else "%H:%M:%S UTC")
    return f'<time datetime="{escape(at)}"{" data-day" if day else ""}>{shown}</time>'


def _trail_text(line: Mapping[str, Any]) -> str:
    kind = line["kind"]
    if kind == "search":
        found = ", ".join(line["entries"])
        result = f"found {escape(found)}" if found else "nothing found"
        return f"Searched the glossary for “{escape(line['words'])}”: {result}"
    if kind == "lookup":
        return f"Looked up <code>{escape(line['subject'])}</code>"
    if kind == "ask":
        question, reply = escape(line["question"]), escape(line["reply"]["words"])
        return f"Asked you “{question}”: you said “{reply}”"
    if kind == "query":
        purpose = (line.get("receipt") or {}).get("question") or "no purpose given"
        rows = line["row_count"]
        return f"Ran a query: {escape(purpose)} ({rows} row{'' if rows == 1 else 's'})"
    if kind == "answer":
        if line.get("declined", False):
            return "Declined: says the data cannot answer the question"
        return "Wrote the answer"
    return escape(kind)


def trail_html(lines: Sequence[Mapping[str, Any]], status: Status, agent: str) -> str:
    """The run's steps as list items, with a last item saying what is going on while it runs."""
    items = [f"<li>{_time(line['at'])}<span>{_trail_text(line)}</span></li>" for line in lines]
    now = {
        "queued": "Waiting for the runner to start it",
        "working": f"{AGENT_NAMES.get(agent, agent)} is working",
        "waiting": "Waiting for your reply",
    }.get(status.key)
    if now is not None:
        items.append(f'<li class="now"><span class="pend"></span><span>{now}</span></li>')
    elif not items:
        items.append('<li class="now"><span>It made no call to the gate.</span></li>')
    return "".join(items)


def _page(title: str, body: str, crumb: str | None = None, signed_in: bool = True) -> HTMLResponse:
    trail = (
        f'<a href="/">Questions</a>{_icon("chev")}<b>{escape(crumb)}</b>'
        if crumb is not None
        else "<b>Questions</b>"
    )
    sign_out = (
        '<form method="post" action="/sign-out"><button class="btn sm" type="submit">Sign out'
        "</button></form>"
        if signed_in
        else ""
    )
    home = f'<a class="brand" href="/">{_MARK}<span>answer-lineage</span></a>'
    crumbs = f"{home}{_icon('chev')}{trail}" if signed_in else home
    return HTMLResponse(
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light">'
        f"<title>{escape(title)}</title><style>{_KIT}{_STYLE}</style></head>"
        f'<body>{_ICONS}<div class="app"><header class="topbar"><div class="crumb">{crumbs}</div>'
        f'<div class="right">{sign_out}</div></header>'
        f'<main class="a-content"><div class="col">{body}</div></main></div>'
        f"<script>{_SCRIPT}</script></body></html>\n"
    )


def _alert(tone: str, title: str, text: str) -> str:
    icon = _icon("alert" if tone == "danger" else "info")
    heading = f"<b>{title}</b>" if title else ""
    return f'<div class="alert {tone}">{icon}<div>{heading}<p>{text}</p></div></div>'


class Ui:
    """The pages and the runner's routes, behind the asker check `AskerRoutes` owns."""

    def __init__(self, gate: Gate, asker: AskerRoutes) -> None:
        self.gate = gate
        self.asker = asker
        self.submissions = gate.submissions

    def routes(self) -> list[Route]:
        return [
            Route("/", self.home, methods=["GET"]),
            Route("/sign-in", self.sign_in_page, methods=["GET"]),
            Route("/sign-in", self.sign_in, methods=["POST"]),
            Route("/sign-out", self.sign_out, methods=["POST"]),
            Route("/runs", self.submit, methods=["POST"]),
            Route("/runs/{run_id}", self.run_page, methods=["GET"]),
            Route("/api/runs/{run_id}", self.run_state, methods=["GET"]),
            Route("/runner/claim", self.claim, methods=["POST"]),
            Route("/runner/{run_id}/done", self.done, methods=["POST"]),
        ]

    # Signing in

    async def sign_in_page(self, request: Request) -> Response:
        return self._sign_in_form()

    async def sign_in(self, request: Request) -> Response:
        form = await request.form()
        key = form.get("key")
        if not isinstance(key, str) or not self.asker.is_token(key.strip()):
            return self._sign_in_form(refused=True)
        response = RedirectResponse("/", status_code=303)
        session = self.asker.start_session()
        response.set_cookie(self.asker.cookie, session, path="/", httponly=True, samesite="strict")
        return response

    async def sign_out(self, request: Request) -> Response:
        response = RedirectResponse("/sign-in", status_code=303)
        if self.asker.is_own_page(request):
            self.asker.end_session(request)
            response.delete_cookie(self.asker.cookie, path="/", httponly=True, samesite="strict")
        return response

    def _sign_in_form(self, refused: bool = False) -> HTMLResponse:
        error = (
            _alert("danger", "That is not the asker's key.", "Copy it again and paste it whole.")
            if refused
            else ""
        )
        body = (
            '<form class="state signin" method="post" action="/sign-in">'
            "<h2>Sign in</h2>"
            "<p>Paste the asker's key: <code>ANSWER_LINEAGE_ASKER_TOKEN</code> in "
            "<code>.env.secrets</code>.</p>"
            f"{error}"
            '<label class="input"><input type="password" name="key" required '
            'autocomplete="current-password" aria-label="Asker\'s key"></label>'
            '<div class="acts"><button class="btn pri" type="submit">Sign in</button></div>'
            "</form>"
        )
        page = _page("Sign in", body, signed_in=False)
        if refused:
            page.status_code = 401
        return page

    # The home page and asking

    async def home(self, request: Request) -> Response:
        if not self.asker.is_asker(request):
            return RedirectResponse("/sign-in", status_code=303)
        return self._home()

    def _home(self, error: str = "", question: str = "", agent: str = "claude") -> HTMLResponse:
        choices = "".join(
            f'<label><input type="radio" name="agent" value="{name}"'
            f"{' checked' if name == agent else ''}>{label}</label>"
            for name, label in AGENT_NAMES.items()
        )
        form = (
            '<form class="hd-card" method="post" action="/runs">'
            '<h1><label for="question">Ask about US flights</label></h1>'
            f"{error}"
            '<textarea class="field" id="question" name="question" required '
            'placeholder="What share of flights arrived on time last summer?">'
            f"{escape(question)}</textarea>"
            '<div class="ask-row"><div class="seg" role="radiogroup" aria-label="Agent">'
            f"{choices}</div>"
            '<button class="btn pri" type="submit">Ask</button></div></form>'
        )
        submissions = self.submissions.newest_first()
        if not submissions:
            listing = '<p class="muted">No questions yet.</p>'
        else:
            by_run = self._lines_by_run()
            waiting = {question.run_id for question in self.gate.questions.waiting()}
            statuses = [
                (s, run_status(s, by_run.get(s.run_id, []), s.run_id in waiting))
                for s in submissions
            ]
            rows = "".join(
                "<tr>"
                f'<td><a class="cl" href="/runs/{escape(s.run_id)}">{escape(s.question)}</a></td>'
                f"<td>{AGENT_NAMES.get(s.agent, escape(s.agent))}</td>"
                f'<td data-row="{escape(s.run_id)}" data-status="{status.key}">'
                f"{status.badge()}</td>"
                f"<td>{_time(s.submitted_at, day=True)}</td>"
                "</tr>"
                for s, status in statuses
            )
            listing = (
                '<div class="tbox"><table class="tbl runs"><colgroup><col>'
                '<col style="width:80px"><col style="width:140px"><col style="width:130px">'
                "</colgroup><thead><tr><th>Question</th><th>Agent</th><th>Status</th>"
                f"<th>Asked</th></tr></thead><tbody>{rows}</tbody></table></div>"
            )
        body = f'{form}<h2 class="sect-t">Your questions</h2>{listing}'
        return _page("Questions", body)

    async def submit(self, request: Request) -> Response:
        if not self.asker.is_asker(request):
            return RedirectResponse("/sign-in", status_code=303)
        form = await request.form()
        question, agent = form.get("question"), form.get("agent")
        question = question.strip() if isinstance(question, str) else ""
        if not isinstance(agent, str) or agent not in AGENT_NAMES:
            agent = ""
        if not question or not agent:
            missing = "Write a question" if not question else "Pick an agent"
            error = _alert("danger", f"{missing}, then press Ask.", "Nothing was sent.")
            page = self._home(error, question, agent or "claude")
            page.status_code = 400
            return page
        submission = self.submissions.submit(question, agent)
        return RedirectResponse(f"/runs/{submission.run_id}", status_code=303)

    # A run

    async def run_page(self, request: Request) -> Response:
        if not self.asker.is_asker(request):
            return RedirectResponse("/sign-in", status_code=303)
        submission = self.submissions.get(request.path_params["run_id"])
        if submission is None:
            body = _alert("danger", "No question was asked here with that run.", "")
            page = _page("Not found", f'{body}<p><a href="/">All questions</a></p>', "Not found")
            page.status_code = 404
            return page
        run_id = submission.run_id
        lines = self.gate.run_lines(run_id)
        asked = [q for q in self.gate.questions.waiting() if q.run_id == run_id]
        status = run_status(submission, lines, bool(asked))
        agent = AGENT_NAMES.get(submission.agent, submission.agent)
        ended_on_answer = status.key in ("answered", "declined")
        if ended_on_answer:
            # The asker view below opens with the question, the run and the agent.
            parts = [
                '<section class="hd-card"><div class="title"><div class="meta">'
                f"{status.badge()}</div>"
                f'<div class="acts"><a class="btn" href="/runs/{escape(run_id)}/reviewer" '
                'target="_blank" rel="noopener">Reviewer view</a></div></div></section>'
            ]
        else:
            parts = [
                '<section class="hd-card"><div class="title"><div>'
                f"<h1>{escape(submission.question)}</h1></div></div>"
                f'<div class="meta">{status.badge()}<span>{agent}</span>'
                f'<span class="mono">{escape(run_id)}</span></div></section>'
            ]
        if status.key == "queued":
            parts.append(
                _alert(
                    "info",
                    "",
                    "Questions start once <code>scripts/serve_ui_runs.sh</code> is running.",
                )
            )
        if status.key == "waiting":
            parts.append(self._ask_card(asked[0].id, agent, asked[0].question, asked[0].options))
        if status.key == "failed":
            parts.append(
                _alert(
                    "danger",
                    f"The run failed: {escape(status.reason or '')}.",
                    'Ask it again from <a href="/">the questions page</a>.',
                )
            )
        steps = trail_html(lines, status, submission.agent)
        trail = f'<ol class="steps trail" id="trail">{steps}</ol>'
        if ended_on_answer:
            parts.append(
                f'<iframe class="answer-frame" src="/runs/{escape(run_id)}/asker" '
                'sandbox="allow-same-origin" title="The answer"></iframe>'
                f'<details class="tech"><summary>{_icon("chev")}What the agent did · '
                f"{len(lines)} steps</summary>{trail}</details>"
            )
        else:
            parts.append(f'<h2 class="sect-t">What the agent did</h2>{trail}')
        body = (
            f'<div class="col" data-run="{escape(run_id)}" data-status="{status.key}" '
            f'data-waiting="{escape(asked[0].id) if asked else ""}">{"".join(parts)}</div>'
        )
        return _page(submission.question, body, submission.question)

    def _ask_card(self, question_id: str, agent: str, question: str, options: Sequence[str]) -> str:
        buttons = "".join(
            f'<button class="btn" type="button" data-option="{number}">{escape(option)}</button>'
            for number, option in enumerate(options, start=1)
        )
        return (
            f'<section class="hd-card" data-question="{escape(question_id)}" '
            f'data-agent="{escape(agent)}">'
            f'<span class="sect-t">{agent} asks you</span>'
            f'<p class="rq">{escape(question)}</p><div class="opts">{buttons}</div>'
            '<form class="reply"><label class="input"><input name="words" required '
            'placeholder="Or answer in your own words" aria-label="Your own words"></label>'
            '<button class="btn pri" type="submit">Send</button></form>'
            f'<div class="alert danger" hidden>{_icon("alert")}<div><b>The reply was not sent.</b>'
            "<p></p></div></div></section>"
        )

    async def run_state(self, request: Request) -> Response:
        if not self.asker.is_asker(request):
            return JSONResponse({"error": "the asker's token is required"}, status_code=401)
        submission = self.submissions.get(request.path_params["run_id"])
        if submission is None:
            return JSONResponse({"error": "no question was asked with that run"}, status_code=404)
        lines = self.gate.run_lines(submission.run_id)
        asked = [q for q in self.gate.questions.waiting() if q.run_id == submission.run_id]
        status = run_status(submission, lines, bool(asked))
        return JSONResponse(
            {
                "status": status.key,
                "badge": status.badge(),
                "reason": status.reason,
                "waiting": asked[0].id if asked else None,
                "trail": trail_html(lines, status, submission.agent),
            }
        )

    # The runner

    async def claim(self, request: Request) -> Response:
        if not self.asker.is_asker(request):
            return JSONResponse({"error": "the asker's token is required"}, status_code=401)
        submission = self.submissions.claim()
        if submission is None:
            return Response(status_code=204)
        return JSONResponse(
            {
                "run_id": submission.run_id,
                "question": submission.question,
                "agent": submission.agent,
            }
        )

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
