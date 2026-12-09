import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Bash sources BASH_ENV before the script, so these functions stand in for the commands of the
# same names; a sourced file needs no exec permission where the temp dir has none.
STUBS = """
curl() { printf 401; }
claude() {
  echo '{"type":"result","subtype":"error_during_execution","is_error":true}'
  return 3
}
"""


def test_a_failed_claude_run_prints_its_events_and_exit_status(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    for script in ("ask.sh", "agents.sh"):
        shutil.copy(ROOT / "scripts" / script, checkout / "scripts" / script)
    shutil.copy(ROOT / "gate.json", checkout / "gate.json")
    (checkout / ".env").write_text(
        "ANSWER_LINEAGE_GATE_HOST=127.0.0.1\nANSWER_LINEAGE_GATE_PORT=8471\n"
    )
    (checkout / ".env.secrets").write_text("ANSWER_LINEAGE_CLAUDE_TOKEN=token\n")
    stubs = tmp_path / "stubs.sh"
    stubs.write_text(STUBS)

    done = subprocess.run(
        ["bash", str(checkout / "scripts" / "ask.sh"), "How many reports?"],
        env={**os.environ, "BASH_ENV": str(stubs)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 3
    assert "claude exited 3" in done.stderr
    assert '"subtype":"error_during_execution"' in done.stderr
