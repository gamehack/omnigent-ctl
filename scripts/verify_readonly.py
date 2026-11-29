#!/usr/bin/env python3
"""Run the installed CLI's read-only checks and print a restricted summary."""

import argparse
import json
import os
import subprocess
from pathlib import Path


class VerificationError(Exception):
    pass


def verify(launcher):
    def cli(*args):
        result = subprocess.run([launcher, *args], capture_output=True, text=True, timeout=25)
        if result.returncode:
            name = args[2] if args[0] == '--auth-loader' else args[0]
            raise VerificationError(f"{name} check failed")
        return result.stdout

    def read(command, *params):
        return json.loads(cli("--auth-loader", "cli", command, *params))

    def count(data):
        value = data.get("count")
        if type(value) is not int:
            raise VerificationError("unexpected list output")
        return value

    def flag(data, key):
        value = data.get(key)
        if value is not None and type(value) is not bool:
            raise VerificationError("unexpected boolean metadata")
        return value

    for command in ("hosts", "agents", "sessions", "session", "plan"):
        cli(command, "--help")
    print("read-only help: ok")

    hosts = read("hosts")
    agents = read("agents", "--limit", "1000")
    page = read("sessions", "--visibility", "mine", "--limit", "1")
    print("hosts:", count(hosts), "agents:", count(agents))
    print("sessions:", count(page), "has_more:", flag(page, "has_more"))
    if count(page) and (sid := page["sessions"][0].get("session_id")):
        summary = read("session", sid)
        if set(summary) != {"session_id", "status", "created_at", "updated_at", "archived", "runner_ready"}:
            raise VerificationError("unexpected session metadata fields")
        status = summary.get("status")
        if status not in ("idle", "running", "waiting", "failed", "unknown"):
            raise VerificationError("unexpected session state")
        print("session:", status, "runner_ready:", flag(summary, "runner_ready"))
    else:
        print("session: no owned session identifier available")

    # Exercise plan against a compatible catalog pair for this read-only check.
    pair = next(
        ((host["host_id"], agent["agent_id"])
         for host in hosts["hosts"]
         for agent in agents["agents"]
         if host["host_id"] and agent["agent_id"] and host["status"] == "online"
         and host["harnesses"].get(agent["harness"]) == "configured"),
        None,
    )
    if pair:
        plan = read("plan", "--host-id", pair[0], "--agent-id", pair[1],
                    "--workspace", "/workspace/verification")["plan"]
        if any(flag(plan, key) is not False for key in (
            "model_cost_confirmed", "event_protocol_verified", "will_create_session"
        )):
            raise VerificationError("unexpected plan authorization state")
        print("plan: ok (read-only, cost and event protocol unverified)")
    else:
        print("plan: no compatible catalog pair available")

    help_result = subprocess.run([launcher, "result", "--help"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)
    print("result help:", "available" if help_result.returncode == 0 else "unavailable")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", default=str(Path.home() / ".local/bin/omnigent-ctl"))
    args = parser.parse_args()
    if not os.environ.get("OMNIGENT_CTL_SERVER"):
        parser.exit(1, "set OMNIGENT_CTL_SERVER for verification\n")
    try:
        verify(args.launcher)
    except VerificationError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        parser.exit(1, "read-only verification failed\n")


if __name__ == "__main__":
    main()
