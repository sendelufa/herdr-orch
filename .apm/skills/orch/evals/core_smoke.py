"""Run an isolated Herdr Core smoke test: python3 .apm/skills/orch/evals/core_smoke.py"""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch


SKILL = Path(__file__).resolve().parents[1]


def parent_run(directory):
    sys.path.insert(0, str(SKILL / "scripts"))
    import orch

    # Use the normal CLI parser and journal with a deterministic local worker.
    orch.USER_CONFIG = directory / "fixture.toml"
    orch.USER_CONFIG.write_text(
        'default_class = "implement"\n[executors.fixture]\n'
        'command = ["python3", "-c", "print(\'ORCH_EVAL_DONE\')"]\nlimit = 1\n'
        '[classes.implement]\nexecutor = "fixture"\nintent = "Change code"\n'
        '[classes.ops]\nexecutor = "fixture"\nintent = "Check pipeline"\nkeywords = ["pipeline"]\n'
    )
    body = "Исправь расчёт статуса pipeline в обработчике. Верни патч."

    def invoke(*args, stdin=body):
        with patch.object(sys, "argv", ["orch.py", *args]), patch.object(sys, "stdin", io.StringIO(stdin)):
            return orch.main()

    assert invoke("dispatch", "check")["phase"] == "choose_class"
    launch = ["dispatch", "check", "--class", "implement"]
    core = orch.hc

    def interrupt_before_run(*args, **kwargs):
        if args[0] == "run":
            raise InterruptedError("simulated interruption before submission")
        return core(*args, **kwargs)

    with patch.object(orch, "hc", side_effect=interrupt_before_run):
        try:
            invoke(*launch)
        except InterruptedError:
            pass
        else:
            raise AssertionError("Expected a pre-submission interruption")
    assert invoke(*launch)["phase"] == "launching"
    child = invoke(*launch, "--retry-unstarted")
    terminal = child["terminal"]
    assert child["phase"] == "assigned" and invoke(*launch)["terminal"] == terminal
    assert orch.owned(terminal, orch.parent_id(), "check")["labels"]["orch.class"] == "implement"
    assert len(orch.records(task="check", all_states=True)) == 1
    core("wait", "--json", "--timeout", "10", terminal)
    assert "ORCH_EVAL_DONE" in orch.screen_text(terminal, 150)
    result = invoke("collect", "check", "--report", stdin="ORCH_EVAL_DONE")
    receipt = json.loads(Path(result["receipt"]).read_text())
    assert result["phase"] == "closed" and receipt["report"] == "ORCH_EVAL_DONE" and not receipt["incomplete"]
    assert not orch.records(task="check", all_states=True)
    (directory / "passed").write_text("ok")


def smoke():
    with tempfile.TemporaryDirectory(prefix="orch-eval-", dir="/tmp") as temp:
        root = Path(temp)
        socket = root / "hc.sock"
        env = os.environ.copy()
        env.pop("HC_TERMINAL_ID", None)
        env.update(HC_SESSION=root.name, HC_SOCKET=str(socket), PYTHONDONTWRITEBYTECODE="1")
        for key in ("STATE_HOME", "CONFIG_HOME", "DATA_HOME", "CACHE_HOME", "RUNTIME_DIR"):
            path = root / key.lower()
            path.mkdir(mode=0o700)
            env["XDG_" + key] = str(path)

        def hc(*args):
            return subprocess.check_output(["hc", *args], env=env, text=True, timeout=40)

        try:
            status = json.loads(hc("server", "status"))
            if not socket.is_socket() or status["live"] or status["finished"]:
                raise RuntimeError("Expected a fresh Core on the private test socket")
            parent = json.loads(hc("run", "--json", "--bg", "--no-parent", "--cwd", temp, "--",
                                   sys.executable, "-B", str(Path(__file__).resolve()), "--parent", temp))["address"]
            hc("wait", "--json", "--timeout", "25", parent)
            if not (root / "passed").is_file():
                raise RuntimeError(hc("read", "--json", "--lines", "60", parent))
            print(f"PASS on Herdr Core {status['version']}: routing, recovery, one child, receipt and cleanup")
        finally:
            if socket.is_socket():
                hc("server", "stop")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--parent":
        parent_run(Path(sys.argv[2]))
    else:
        smoke()
