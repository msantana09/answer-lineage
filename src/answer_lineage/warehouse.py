"""Whether the SQL warehouse can take a question, and starting it when it is stopped.

Before the gate hands a browser question to a runner it reads the warehouse's state through the
Databricks API, as the same service principal the queries use. A running warehouse takes the
question at once. A stopped one is started, and started again if it stops before it runs, while
the question waits; a question that has waited `START_WAIT` for the warehouse fails, as does every
waiting question when Databricks refuses the start or the warehouse is gone. Once no question
waits, the gate forgets the start, so the next question that finds the warehouse stopped starts
it. When the state cannot be read, the question goes ahead as it would without this check: its
queries reach the warehouse or fail on their own.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from databricks.sdk import WorkspaceClient
from databricks.sdk.core import Config

START_WAIT = timedelta(minutes=5)
"""How long a question waits for the warehouse to start before it fails."""


@dataclass(frozen=True)
class State:
    """The warehouse's state as Databricks names it (RUNNING, STARTING, STOPPED, STOPPING,
    DELETING or DELETED), with Databricks' own words on its health when it gives any."""

    name: str
    health: str | None = None


class Warehouse(Protocol):
    """The warehouse's state, and a way to start it; both raise whatever the API raised."""

    def state(self) -> State: ...

    def start(self) -> None: ...


class DatabricksWarehouse:
    """The SQL warehouse through the Databricks API, signed in to as the service principal."""

    def __init__(self, host: str, warehouse_id: str, client_id: str, client_secret: str) -> None:
        self._id = warehouse_id
        self._client = WorkspaceClient(
            config=Config(host=f"https://{host}", client_id=client_id, client_secret=client_secret)
        )

    def state(self) -> State:
        found = self._client.warehouses.get(self._id)
        health = found.health
        words = (health.summary or health.message) if health is not None else None
        return State(found.state.name if found.state is not None else "UNKNOWN", words)

    def start(self) -> None:
        """Asks Databricks to start the warehouse; returns once the request is taken, without
        waiting for the warehouse to run."""
        self._client.warehouses.start(self._id)


Verdict = Literal["ready", "starting", "refused"]


@dataclass(frozen=True)
class Readiness:
    """What a waiting question should do now: go to a runner (`ready`), keep waiting while the
    warehouse starts (`starting`, since `since`), or fail with `cause` (`refused`)."""

    verdict: Verdict
    since: datetime | None = None
    cause: str | None = None


class Gatekeeper:
    """Decides, each time a runner asks for a question, whether the warehouse can take one, and
    starts it when it is stopped. Safe to call from several threads."""

    def __init__(
        self, warehouse: Warehouse, now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._warehouse = warehouse
        self._now = now
        self._lock = threading.Lock()
        self._since: datetime | None = None
        """When the gate first found the warehouse not running, while it still is not."""
        self._started = False
        """Whether the gate asked Databricks to start the warehouse since `_since`."""
        self._last: str | None = None
        """The state the last check read, while questions wait."""
        self._health: str | None = None
        """Databricks' words on the warehouse's health when it was last found not running."""

    @property
    def starting_since(self) -> datetime | None:
        """When questions began waiting for the warehouse; None when none wait for it."""
        return self._since

    def idle(self) -> None:
        """No question waits: forget the start in progress, so the next question that finds the
        warehouse stopped starts it again."""
        with self._lock:
            self._reset()

    def check(self) -> Readiness:
        """Read the state and act on it, and say what a waiting question should do. A stopped
        warehouse is started when the gate has not asked for a start yet, or when it stopped again
        after starting."""
        with self._lock:
            try:
                state = self._warehouse.state()
            except Exception:
                self._reset()
                return Readiness("ready")
            if state.name == "RUNNING":
                self._reset()
                return Readiness("ready")
            if state.name in ("DELETING", "DELETED"):
                self._reset()
                return Readiness("refused", cause="The data warehouse was deleted in Databricks.")
            self._health = state.health
            if self._since is None:
                self._since = self._now()
            stopped_again = self._last == "STARTING"
            self._last = state.name
            if state.name == "STOPPED" and (not self._started or stopped_again):
                try:
                    self._warehouse.start()
                except Exception as error:
                    self._reset()
                    return Readiness(
                        "refused", cause=f"Databricks refused to start the data warehouse: {error}"
                    )
                self._started = True
            return Readiness("starting", since=self._since)

    def _reset(self) -> None:
        self._since, self._started, self._last = None, False, None

    def timed_out(self, submitted_at: datetime, since: datetime) -> bool:
        """Whether a question asked at `submitted_at` has waited `START_WAIT` for a warehouse
        that began starting at `since`."""
        return self._now() - max(submitted_at, since) >= START_WAIT

    def timeout_cause(self) -> str:
        """Why a question that waited `START_WAIT` failed, with Databricks' words on the
        warehouse's health when it gave any."""
        minutes = int(START_WAIT.total_seconds() // 60)
        cause = f"The data warehouse didn't start within {minutes} minutes."
        return f"{cause} Databricks says: {self._health}" if self._health else cause


def describe(state: State) -> str | None:
    """The line the home page shows about the warehouse; None while it runs."""
    lines = {
        "RUNNING": None,
        "STARTING": "The data warehouse is starting.",
        "STOPPED": "The data warehouse is stopped. Asking a question starts it.",
        "STOPPING": "The data warehouse is stopping. Asking a question starts it again.",
        "DELETING": "The data warehouse was deleted in Databricks. Questions can't run.",
        "DELETED": "The data warehouse was deleted in Databricks. Questions can't run.",
    }
    if state.name not in lines:
        return f"The data warehouse is in a state the app doesn't know: {state.name}."
    return lines[state.name]
