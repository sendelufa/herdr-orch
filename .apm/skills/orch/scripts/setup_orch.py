#!/usr/bin/env python3
"""Inspect and save machine-local Herdr Orch settings without launching agents."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

import orch


def revision(path):
    if path.exists():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    return "new"


def menu_commands():
    app_home = Path(os.environ.get("HERDR_APP_HOME", Path.home() / ".config/herdr-app"))
    path = app_home / "programs.json"
    if not path.is_file():
        return set()
    programs = json.loads(path.read_text()).get("programs", {})
    commands = set()
    for entry in programs.values():
        argv = entry.get("run") if isinstance(entry, dict) else None
        if isinstance(argv, list) and argv and isinstance(argv[0], str) and argv[0]:
            commands.add(Path(argv[0]).name)
    return commands


def inspect(path, extra):
    version = revision(path)
    source = path if version != "new" else orch.DEFAULTS
    c = orch.config(source)
    defaults = orch.config(orch.DEFAULTS)
    if any(not name or Path(name).name != name for name in extra):
        raise ValueError("Supply executable names as they appear in PATH")
    commands = set(extra) | menu_commands()
    for conf in (c, defaults):
        commands.update(e["command"][0] for e in conf["executors"].values())
    return {
        "config": str(path), "source": str(source), "revision": version,
        "commands_in_core": orch.probe_commands(commands),
        "executors": {name: {"cli": e["command"][0], "limit": e["limit"]}
                      for name, e in c["executors"].items()},
        "routes": {name: {"intent": r["intent"], "executor": r["executor"]}
                   for name, r in c["classes"].items()},
    }


def save(path, expected, content):
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with orch.locked(path):
        if revision(path) != expected:
            raise ValueError("Config changed since inspect. Read the current settings before applying your changes.")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            draft = Path(out.name)
        try:
            draft.write_bytes(content)
            c = orch.config(draft)
            selected = {c["executors"][r["executor"]]["command"][0] for r in c["classes"].values()}
            missing = [k for k, found in orch.probe_commands(selected).items() if not found]
            if missing:
                raise ValueError(f"Executables missing in Herdr Core PATH: {', '.join(missing)}")
            if expected != "new":
                old = orch.config(path)
                for name, e in old["executors"].items():
                    if e != c["executors"].get(name) and orch.records(name):
                        raise ValueError(f"Wait for active {name} workers before changing that executor")
            if revision(draft) != expected:
                os.replace(draft, path)
        finally:
            draft.unlink(missing_ok=True)
    return {"config": str(path), "routes": {k: r["executor"] for k, r in c["classes"].items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    scan = commands.add_parser("inspect", help="Check configured, menu and named executables in Herdr Core")
    scan.add_argument("names", nargs="*", help="Additional executable names to probe")
    apply = commands.add_parser("save", help="Validate and apply a complete TOML draft")
    apply.add_argument("--revision", required=True, help="Revision from inspect")
    apply.add_argument("--from", dest="source", required=True, type=Path)
    args = parser.parse_args()
    if args.action == "inspect":
        return inspect(orch.USER_CONFIG, args.names)
    return save(orch.USER_CONFIG, args.revision, args.source.read_bytes())


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
