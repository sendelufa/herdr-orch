#!/usr/bin/env python3
"""Dispatch local interactive workers through Herdr Core. Requires Python 3.11+."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import tempfile
import time
import tomllib

DEFAULTS = Path(__file__).resolve().parents[1] / "defaults.toml"
USER_CONFIG = Path.home() / ".config/herdr-orch/config.toml"
ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
LOCAL = re.compile(r"t[a-z0-9]+")
LABEL = "orch.managed=1"


class CoreError(RuntimeError):
    def __init__(self, process):
        try:
            error = json.loads(process.stderr)["error"]
        except (ValueError, KeyError, TypeError):
            error = {"message": process.stderr.strip()}
        self.kind = error.get("kind")
        super().__init__(error.get("message") or f"hc exited {process.returncode}")


def hc(*args, raw=False):
    p = subprocess.run(["hc", *args], capture_output=True, text=True)
    if p.returncode:
        raise CoreError(p)
    return p.stdout if raw else json.loads(p.stdout or "{}")


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError(f"Invalid identifier: {value!r}")
    return value


def strings(value, field):
    if not isinstance(value, list) or not all(isinstance(s, str) and s for s in value):
        raise ValueError(f"Invalid argument list: {field}")
    return value


def config(path):
    try:
        with path.open("rb") as stream:
            c = tomllib.load(stream)
        for name, e in c["executors"].items():
            identifier(name)
            cmd = strings(e["command"], name)
            prompt_args = strings(e.get("prompt_args", ["{task}"]), name)
            if prompt_args.count("{task}") != 1:
                raise ValueError(f"{name}.prompt_args must contain one {{task}} argument")
            limit = e["limit"]
            if not cmd or "/" in cmd[0] or type(limit) is not int or limit < 1 or len(f"orch-{name}-{limit}") > 32:
                raise ValueError(f"Invalid command or slot limit: {name}")
        for name, profiles in c.get("presets", {}).items():
            if name not in c["executors"]:
                raise ValueError(f"Unknown preset executor: {name}")
            for profile, spec in profiles.items():
                identifier(profile)
                strings(spec.get("args", []), profile)
                for step in spec.get("after_start", []):
                    if ("send" in step) == ("keys" in step) or not step.get("expect"):
                        raise ValueError(f"Invalid mode step: {profile}")
                    if "keys" in step and not strings(step["keys"], profile):
                        raise ValueError(f"Empty keys: {profile}")
                    if "send" in step and not isinstance(step["send"], str):
                        raise ValueError(f"Invalid send: {profile}")
                    re.compile(step["expect"])
        for name, route in c["classes"].items():
            identifier(name)
            executor = route["executor"]
            if executor not in c["executors"] or not isinstance(route["intent"], str):
                raise ValueError(f"Invalid class: {name}")
            strings(route.get("args", []), name)
            strings(route.get("keywords", []), name)
            if "preset" in route:
                c["presets"][executor][route["preset"]]
        c["classes"][c["default_class"]]
    except (KeyError, TypeError, AttributeError, ValueError, re.error) as error:
        raise ValueError(f"{path}: {error}") from error
    return c


def parent_id():
    parent = os.getenv("HC_TERMINAL_ID", "")
    if not LOCAL.fullmatch(parent):
        raise ValueError("Run orch from its parent terminal in local Herdr Desktop")
    return parent


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        json.dump(value, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


@contextlib.contextmanager
def locked(path):
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def records(executor=None, task=None, all_states=False):
    args = ["ls", "--json", "--label", LABEL]
    if all_states:
        args.append("--all")
    for key, value in (("executor", executor), ("task", task)):
        if value:
            args.extend(["--label", f"orch.{key}={value}"])
    return [t for t in hc(*args)["terminals"] if LOCAL.fullmatch(t["address"])]


def probe_commands(commands):
    probe = "import json,shutil,sys; print(json.dumps({s:bool(shutil.which(s)) for s in sys.argv[1:]}))"
    return json.loads(hc("exec", "--", "python3", "-c", probe, *sorted(commands), raw=True))


def available(c, directory, *, require=None):
    commands = {e["command"][0] for e in c["executors"].values()}
    key = hashlib.sha256(json.dumps(sorted(commands)).encode()).hexdigest()[:16]
    cache = directory / f".available-{key}.json"
    if cache.exists():
        cached = json.loads(cache.read_text())
        if require is None or cached.get(require):
            return cached
    found = probe_commands(commands)
    write_json(cache, found)
    return found


def indicated(screen, pattern):
    # Inspect the mode bar below the current composer, never the chat transcript.
    lines = screen.rstrip().splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if re.match(r"^\s*[›❯>]($|\s)", lines[i]):
            return any(re.search(pattern, line) for line in lines[i + 1:])
    return False


def screen_text(terminal, lines=0):
    return hc("read", "--json", "--lines", str(lines), terminal)["text"]


def finish(terminal):
    current = hc("get", "--json", terminal)
    if current["state"] == "live":
        hc("kill", terminal, raw=True)
    hc("rm", terminal, raw=True)


def owned(terminal, parent, task):
    t = hc("get", "--json", terminal)
    if t.get("parent") != parent or t.get("labels", {}).get("orch.task") != task or t["labels"].get("orch.managed") != "1":
        raise ValueError("Terminal ownership changed")
    return t


def status(t):
    value = t.get("status")
    return value.get("state") if isinstance(value, dict) else value


def send_ready(terminal, text):
    deadline = time.monotonic() + 40
    while True:
        try:
            return hc("send", "--json", terminal, text)
        except CoreError as error:
            # This specific startup refusal is pre-delivery. Any other error may
            # have happened after submission and must be reconciled separately.
            if "still starting" not in str(error) or "not settled" not in str(error):
                raise
            if time.monotonic() >= deadline:
                raise ValueError("Core refused input throughout startup") from error
            hc("wait", "--json", "--timeout", "2", "--output", "Ready", terminal)


def prepare(terminal, steps):
    ready = hc("wait", "--json", "--timeout", "30", terminal)
    t = hc("get", "--json", terminal)
    if status(t) == "blocked":
        return False
    if ready.get("reason") == "timeout" or t["state"] != "live" or status(t) not in ("idle", "done"):
        raise ValueError("Agent did not reach a ready prompt")
    for step in steps:
        if indicated(screen_text(terminal), step["expect"]):
            continue
        if "send" in step:
            send_ready(terminal, step["send"])
        else:
            hc("keys", terminal, *step["keys"], raw=True)
        if not indicated(screen_text(terminal), step["expect"]):
            # Agent mode changes need not produce a new OSC status. Wait for output
            # with a bounded check-in, then verify only the current screen.
            hc("wait", "--json", "--timeout", "3", "--output", step.get("output", "mode"), terminal)
            if status(hc("get", "--json", terminal)) == "blocked":
                return False
            if not indicated(screen_text(terminal), step["expect"]):
                raise ValueError("Mode indicator did not confirm the requested preset")
    return True


def read_record(path):
    return json.loads(path.read_text()) if path.exists() else {}


def summary(record):
    keys = ("task", "terminal", "phase", "executor", "preset", "receipt", "reason")
    return {k: record[k] for k in keys if k in record}


def allocate(record, path, *, parent, limit, route_name, cwd, argv, prepare_first):
    executor = record["executor"]
    # Core reserves a name atomically among live terminals on this machine.
    # A list-before-run adds a round trip and can be stale by launch time.
    collisions = []
    for slot in range(1, limit + 1):
        name = f"orch-{executor}-{slot}"
        write_json(path, record)
        opts = ["run", "--json", "--bg", "--parent", parent, "--cwd", cwd, "--name", name]
        for label in (LABEL, f"orch.executor={executor}", f"orch.class={route_name}", f"orch.task={record['task']}"):
            opts.extend(["--label", label])
        try:
            child = hc(*opts, "--", *argv)
        except CoreError as error:
            if error.kind != "name_taken":
                # Core can fail to save the registry after spawning. The
                # launching record forces reconciliation on the next call.
                raise
            path.unlink()
            try:
                other = hc("get", "--json", name)
            except CoreError as lookup:
                if lookup.kind != "not_found":
                    raise
            else:
                if other.get("state") == "live" and other.get("labels", {}).get("orch.managed") != "1":
                    collisions.append(name)
            continue
        terminal = child["address"]
        record.update(terminal=terminal, phase="preparing" if prepare_first else "assigned")
        if (child.get("first_message") or {}).get("sent") is False:
            record["phase"] = "inspect"
        write_json(path, record)
        return summary(record)
    if collisions:
        raise ValueError(f"Reserved slot names occupied by unmanaged terminals: {collisions}")
    return {"phase": "waiting", "executor": executor}


def start(args, c, directory, parent):
    task = identifier(args.task)
    body = sys.stdin.read().strip()
    if not body:
        raise ValueError("Supply the task on stdin")
    explicit = getattr(args, "executor", None)
    fast = getattr(args, "action", "start") == "dispatch"
    route_name = args.route or c["default_class"]
    if fast and not explicit and not args.route:
        folded = body.casefold()
        matches = [k for k, v in c["classes"].items()
                   if any(term.casefold() in folded for term in v.get("keywords", []))]
        # A topic in the middle of a task may describe the code to change.
        # Only a leading routing phrase can select an executor automatically.
        if len(matches) == 1 and any(re.match(re.escape(term.casefold()) + r"(?!\w)", folded)
                                     for term in c["classes"][matches[0]]["keywords"]):
            route_name = matches[0]
        else:
            return {"phase": "choose_class", "routes": {k: v["intent"] for k, v in c["classes"].items()}}
    if explicit:
        if explicit not in c["executors"]:
            raise ValueError(f"Unknown executor {explicit}. Configured: {', '.join(c['executors'])}")
        route_name, route, executor = "direct", {}, explicit
    else:
        if route_name not in c["classes"]:
            choices = {k: v["intent"] for k, v in c["classes"].items()}
            raise ValueError(f"Unknown class {route_name}. Routes: {json.dumps(choices, ensure_ascii=False)}")
        route = c["classes"][route_name]
        executor = route["executor"]
    e = c["executors"][executor]
    preset = args.preset or route.get("preset")
    profile = c["presets"][executor][preset] if preset else {}
    command = e["command"] + route.get("args", []) + profile.get("args", [])
    steps = profile.get("after_start", [])
    prompt = (body + f"\nParent Herdr terminal: {parent}. Task ID: {task}. "
              "Report the final result and evidence to the parent via hc send if available, "
              "and include the result in your final answer. Delegate only if explicitly assigned the orchestrator role.")
    path = directory / f"{task}.json"
    cwd = str(Path(args.cwd).resolve())
    prompt_args = e.get("prompt_args", ["{task}"])
    assignment = [command, steps, cwd, prompt, executor, route_name]
    if prompt_args != ["{task}"] and not steps:
        assignment.append(prompt_args)
    signature = hashlib.sha256(json.dumps(assignment).encode()).hexdigest()
    if fast:
        # A concurrent feeder may hold the task lock while the TUI settles.
        snapshot = read_record(path)
        if snapshot.get("signature") == signature and snapshot.get("phase") in ("preparing", "sending"):
            return summary(snapshot)
    with locked(path):
        record = read_record(path)
        retry_unstarted = getattr(args, "retry_unstarted", False)
        if retry_unstarted and not record:
            raise ValueError("No previous launch for this task ID under this parent")
        if record and signature != record["signature"]:
            raise ValueError("Task ID already used with a different assignment")
        if record.get("phase") == "launching":
            matches = [t["address"] for t in records(task=task, all_states=True) if t.get("parent") == parent]
            if len(matches) == 1:
                record.update(terminal=matches[0], phase="inspect")
                write_json(path, record)
                return summary(record)
            if matches:
                return {**summary(record), "reason": f"Multiple matching terminals: {', '.join(matches)}. Check delivery before continuing."}
            if not retry_unstarted:
                return {**summary(record), "reason": "No matching terminal. If the original run ended without starting the task, repeat with --retry-unstarted."}
            # The caller confirmed the first run never started the task. The
            # check above includes finished children and runs under the task lock.
            record = {}
        if record:
            if record["phase"] not in ("blocked_setup", "preparing"):
                return summary(record)
            terminal = record["terminal"]
            owned(terminal, parent, task)
            record["phase"] = "preparing"
        else:
            if not available(c, directory, require=command[0])[command[0]]:
                raise ValueError(f"{command[0]} unavailable in Herdr Core PATH (run routes --refresh after installation)")
            record = dict(task=task, executor=executor, preset=preset, signature=signature, phase="launching")
            task_args = [prompt if arg == "{task}" else arg for arg in prompt_args]
            if steps:
                record["setup"] = {"steps": steps, "prompt": prompt}
            launch = allocate(record, path, parent=parent, limit=e["limit"], route_name=route_name,
                              cwd=cwd, argv=command if steps else [*command, *task_args], prepare_first=bool(steps))
            if launch["phase"] != "preparing":
                return launch
            terminal = record["terminal"]
        # Older synchronous journals can be resumed with the original start.
        record["setup"] = {"steps": steps, "prompt": prompt}
        write_json(path, record)
        if fast:
            # No inherited pipes: the caller gets the terminal ID immediately.
            # ready can also finish a preparation if the host reaps this helper.
            try:
                subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "ready", task],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError as error:
                record["reason"] = f"Run ready {task} to complete preparation: {error}"
                write_json(path, record)
            return summary(record)
        return deliver_setup(path, record)


def resume_setup(task, directory, parent):
    path = directory / f"{identifier(task)}.json"
    with locked(path):
        record = read_record(path)
        if not record:
            raise ValueError("No such task")
        if record["phase"] == "preparing" and "setup" in record:
            owned(record["terminal"], parent, task)
            return deliver_setup(path, record)
        return summary(record)


def deliver_setup(path, record):
    terminal = record["terminal"]
    steps = record["setup"]["steps"]
    prompt = record["setup"]["prompt"]
    try:
        if not prepare(terminal, steps):
            record["phase"] = "blocked_setup"
        else:
            record["phase"] = "sending"
            record["confirmed_modes"] = [step["expect"] for step in steps]
            write_json(path, record)
            sent = send_ready(terminal, prompt)
            record.update(phase="assigned", delivery=sent)
            record.pop("reason", None)
    except ValueError as error:
        record.update(phase="cleanup_setup", reason=str(error), screen=screen_text(terminal))
        write_json(path, record)
        finish(terminal)
        record["phase"] = "setup_failed"
    except CoreError as error:
        if status(hc("get", "--json", terminal)) == "blocked" and record["phase"] == "preparing":
            record["phase"] = "blocked_setup"
        else:
            record.update(phase="inspect", reason=str(error))
    if record["phase"] not in ("blocked_setup", "preparing"):
        record.pop("setup", None)
    write_json(path, record)
    return summary(record)


def collect(args, directory, parent):
    path = directory / f"{identifier(args.task)}.json"
    with locked(path):
        record = read_record(path)
        if not record or "terminal" not in record:
            raise ValueError("No known terminal for task")
        if record["phase"] in ("closed", "setup_failed"):
            return summary(record)
        terminal = record["terminal"]
        try:
            t = owned(terminal, parent, args.task)
        except CoreError as error:
            if record["phase"] in ("saved", "cleanup_setup") and error.kind == "not_found":
                record["phase"] = "setup_failed" if record["phase"] == "cleanup_setup" else "closed"
                write_json(path, record)
                return summary(record)
            raise
        if record["phase"] == "cleanup_setup":
            finish(terminal)
            record["phase"] = "setup_failed"
            write_json(path, record)
            return summary(record)
        if record["phase"] != "saved":
            report = sys.stdin.read().strip() if args.report else ""
            if args.report and not report:
                raise ValueError("Empty final report")
            baseline = record.get("delivery", {}).get("turn", 0)
            ended = t["state"] == "finished" or status(t) == "error"
            completed_turn = (record["phase"] == "assigned" and
                              status(t) in ("idle", "done") and t.get("turn", 0) > baseline)
            if not (report or ended or completed_turn or args.incomplete):
                return {**summary(record), "status": t.get("status"), "collected": False}
            output = screen_text(terminal, 150)
            receipt = directory / f"{args.task}.result.json"
            write_json(receipt, dict(task=args.task, terminal=terminal, parent=parent,
                                     report=report, screen=output, turn=t.get("turn"),
                                     status=t.get("status"), incomplete=bool(args.incomplete or (not report and not completed_turn))))
            record.update(phase="saved", receipt=str(receipt))
            write_json(path, record)
        finish(terminal)
        record["phase"] = "closed"
        write_json(path, record)
        return summary(record)


def wait_slot(executor, limit):
    cmd = ["hc", "events", "--json", "--label", LABEL, "--label", f"orch.executor={executor}"]
    deadline = time.monotonic() + 20
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as events:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(events.stdout, selectors.EVENT_READ)
                # The first line is hc's subscription acknowledgement + snapshot.
                # Only check capacity after that point; releases are now queued.
                while (remaining := deadline - time.monotonic()) > 0:
                    if not selector.select(remaining):
                        break
                    if not os.read(events.stdout.fileno(), 65536):
                        break
                    if len(records(executor)) < limit:
                        return {"executor": executor, "phase": "retry"}
            free = len(records(executor)) < limit
            return {"executor": executor, "phase": "retry" if free else "waiting"}
        finally:
            events.terminate()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    routes = sub.add_parser("routes")
    routes.add_argument("--refresh", action="store_true")
    for name in ("dispatch", "start"):
        launch = sub.add_parser(name)
        launch.add_argument("task")
        target = launch.add_mutually_exclusive_group()
        target.add_argument("--class", dest="route")
        target.add_argument("--executor")
        launch.add_argument("--preset")
        launch.add_argument("--retry-unstarted", action="store_true",
                            help="Retry an interrupted launch after confirming the original run ended without starting the task")
        launch.add_argument("--cwd", default=os.getcwd())
    ready = sub.add_parser("ready", help="Join or resume a dispatched agent's preparation")
    ready.add_argument("task")
    slots = sub.add_parser("wait-slot")
    slots.add_argument("executor")
    gather = sub.add_parser("collect")
    gather.add_argument("task")
    group = gather.add_mutually_exclusive_group()
    group.add_argument("--report", action="store_true", help="Read the child's final report from stdin")
    group.add_argument("--incomplete", action="store_true", help="Save partial output and end this attempt")
    args = parser.parse_args()
    parent = parent_id()
    core = hc("server", "status")["core"]["id"]
    directory = Path(os.getenv("XDG_STATE_HOME", Path.home() / ".local/state")) / "herdr-orch" / core / parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.action == "ready":
        return resume_setup(args.task, directory, parent)
    if args.action == "collect":
        return collect(args, directory, parent)
    path = USER_CONFIG if USER_CONFIG.exists() else DEFAULTS
    c = config(path)
    needs_setup = args.action == "dispatch" and path == DEFAULTS and not args.executor
    if args.action == "routes" or needs_setup:
        if getattr(args, "refresh", False):
            for file in directory.glob(".available-*.json"):
                file.unlink(missing_ok=True)
        found = available(c, directory)
        return {**({"phase": "configure", "skill": "orch-setup"} if needs_setup else {}), "source": "user" if path == USER_CONFIG else "bundled",
                "default": c["default_class"], "classes": c["classes"], "available": found}
    if args.action == "wait-slot":
        return wait_slot(args.executor, c["executors"][args.executor]["limit"])
    if hc("get", "--json", parent)["state"] != "live":
        raise ValueError(f"Parent {parent} is no longer live")
    return start(args, c, directory, parent)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
