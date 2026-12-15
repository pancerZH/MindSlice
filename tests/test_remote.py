"""A workspace on another machine (``-w ssh://host/path``): the CLI relays the command through ``ssh``.

The end-to-end tests put a stand-in ``ssh`` on PATH that runs the remote command string with ``sh -c`` in
a separate home directory, so quoting, stdin, exit codes and the session directory travel as they would
between two machines.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path

from mindslice.errors import InvalidArgumentsError, RemoteWorkspaceError
from mindslice.interfaces.remote import Remote, _local_inputs, _strip_workspace
from mindslice.storage.config import MountTable, load_mounts, save_mounts

from .helpers import WorkspaceTestCase
from .test_always_loaded import always_card

REPO = Path(__file__).resolve().parents[1]

FAKE_SSH = """#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["FAKE_SSH_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if os.environ.get("FAKE_SSH_FAIL"):
    sys.stderr.write("ssh: connect to host example port 22: Connection refused\\n")
    sys.exit(255)
os.chdir(os.environ["HOME"])  # a session on the host starts in its home directory
sys.exit(subprocess.call(["sh", "-c", args[args.index("--") + 2]]))
"""


class RemoteURLTests(unittest.TestCase):
    def test_parse(self):
        r = Remote.parse("ssh://me@server:2222/home/me/mindslice")
        self.assertEqual((r.destination, r.port, r.path, r.engine), ("me@server", 2222, "/home/me/mindslice", "mindslice"))
        self.assertEqual(Remote.parse("ssh://server/~/mindslice").path, "~/mindslice")
        self.assertEqual(Remote.parse("ssh://server/srv/my%20memory?engine=/opt/ms/bin/mindslice").engine,
                         "/opt/ms/bin/mindslice")
        self.assertEqual(Remote.parse("ssh://server/srv/my%20memory").path, "/srv/my memory")
        for bad in ("ssh://server", "ssh://server/", "ssh:///path", "ssh://-oProxyCommand=x/path",
                    "ssh://server:port/path", "ssh://server/path?shell=bash"):
            with self.assertRaises(RemoteWorkspaceError, msg=bad):
                Remote.parse(bad)

    def test_ssh_command_quotes_every_argument(self):
        cmd = Remote.parse("ssh://me@server:2222/home/me/ws").ssh_command(["search", "it's; rm -rf ~", "--cwd", "C:\\x y"])
        self.assertEqual(cmd[:2], ["ssh", "-T"])
        self.assertIn("BatchMode=yes", cmd)
        self.assertEqual(cmd[cmd.index("-p") + 1], "2222")
        self.assertEqual(cmd[-3:-1], ["--", "me@server"])
        self.assertEqual(cmd[-1], "sh -lc 'exec \"$0\" \"$@\"' mindslice search 'it'\"'\"'s; rm -rf ~' --cwd 'C:\\x y'")

    def test_workspace_options_are_replaced(self):
        argv = ["-w", "ssh://a/b", "--workspace=ssh://a/b", "-wssh://a/b", "--works", "ssh://a/b", "--json",
                "search", "q", "--", "-w"]
        self.assertEqual(_strip_workspace(argv), ["--json", "search", "q", "--", "-w"])

    def test_local_inputs_travel_on_stdin(self):
        self.assertEqual(_local_inputs(["write", "x", "--content-file", "-"], "-", None), (["write", "x", "--content-file", "-"], None))
        with self.assertRaises(InvalidArgumentsError):
            _local_inputs(["write", "x", "--content-f", "a.md"], "a.md", None)
        with self.assertRaises(InvalidArgumentsError):
            _local_inputs(["write", "x", "--content-file", "-", "--also", "-"], "-", "-")


@unittest.skipIf(os.name == "nt", "the stand-in ssh and the host side need a POSIX shell")
class RemoteCLITests(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.mount_slice("persona", {"tone": always_card("Persona: Mira", "You are Mira.", ["Answer briefly."])},
                         "@persona", 10, "baseline")
        self.mount_slice("game", {"rules": always_card("Game rules", "Judge by fitness only.", ["No traps."])},
                         "@game", 50, "baseline")
        self.client = self.tmp / "client" / "proj"
        (self.client / "src").mkdir(parents=True)
        table = load_mounts(self.root)
        save_mounts(self.root, MountTable(table.overlay, [
            replace(m, projects=(str(self.client), "C:\\Users\\me\\proj")) if m.alias == "@game" else m
            for m in table.mounts]))
        self.ws.close()
        bin_dir, home = self.tmp / "bin", self.tmp / "host-home"
        bin_dir.mkdir()
        home.mkdir()
        ssh = bin_dir / "ssh"
        ssh.write_text(FAKE_SSH, encoding="utf-8")
        engine = bin_dir / "engine"
        engine.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m mindslice "$@"\n', encoding="utf-8")
        for f in (ssh, engine):
            f.chmod(0o755)
        self.log = self.tmp / "ssh.log"
        self.url = f"ssh://me@server:2222{self.root}?engine={engine}"
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", HOME=str(home),
                        PYTHONPATH=str(REPO), FAKE_SSH_LOG=str(self.log))
        self.env.pop("MINDSLICE_WORKSPACE", None)

    def cli(self, *args, cwd=None, stdin=None, env=None, workspace=True):
        argv = [sys.executable, "-m", "mindslice", *(["-w", self.url] if workspace else []), *args]
        done = subprocess.run(argv, cwd=cwd or self.client, input=stdin, capture_output=True, text=True,
                              encoding="utf-8", env=dict(self.env, **(env or {})), timeout=60)
        return done.returncode, done.stdout, done.stderr

    def ssh_calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_boot_loads_the_cards_of_the_client_directory(self):
        code, out, err = self.cli("boot", cwd=self.client / "src")
        self.assertEqual(code, 0, err)
        self.assertIn("## Game rules (@game/rules)", out)
        code, out, _ = self.cli("boot", cwd=self.tmp)
        self.assertIn("Persona: Mira", out)
        self.assertNotIn("Game rules", out)
        code, out, _ = self.cli("boot", "--cwd", "c:\\users\\me\\PROJ\\src", cwd=self.tmp)
        self.assertIn("## Game rules (@game/rules)", out, "a Windows client's directory matches its Windows path")
        [call] = self.ssh_calls()[-1:]
        self.assertEqual(call[call.index("-p") + 1], "2222")
        self.assertIn("me@server", call)

    def test_write_search_read_round_trip(self):
        (self.client / "body.md").write_text("- 远程写入的条目，带 'quotes' 和 $HOME。\n", encoding="utf-8")
        code, out, err = self.cli("--json", "write", "notes/remote", "--summary", "从 PC 写入的卡片。",
                                  "--content-file", "body.md", "--reason", "remote test")
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["staged"])
        code, out, err = self.cli("--json", "search", "远程写入")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["results"][0]["address"], "@overlay/notes/remote")
        code, out, err = self.cli("read", "@overlay/notes/remote")
        self.assertIn("带 'quotes' 和 $HOME", out)
        code, out, err = self.cli("--json", "write", "notes/piped", "--summary", "Piped.", "--content-file", "-",
                                  stdin="- From stdin.\n")
        self.assertEqual(code, 0, err)
        self.assertIn("From stdin", (self.root / "overlay" / "notes" / "piped.md").read_text(encoding="utf-8"))

    def test_mcp_over_ssh(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search", "arguments": {"query": "fitness"}}},
        ]
        code, out, err = self.cli("mcp", cwd=self.client, stdin="".join(json.dumps(r) + "\n" for r in requests))
        self.assertEqual(code, 0, err)
        replies = {r["id"]: r for r in map(json.loads, out.splitlines())}
        self.assertIn("Game rules", replies[1]["result"]["instructions"])
        self.assertIn("@game/rules", replies[2]["result"]["content"][0]["text"])

    def test_host_only_commands_are_refused_before_connecting(self):
        for command in (["apply"], ["discard"], ["review"], ["bake", "--dry-run"], ["gc"], ["rollback", "@game"]):
            code, _, err = self.cli("--json", *command)
            self.assertEqual(code, 1, command)
            self.assertEqual(json.loads(err)["code"], "remote_workspace")
            self.assertIn("runs only on me@server", err)
        self.assertEqual(self.ssh_calls(), [], "nothing reached the host")

    def test_workspace_from_the_environment_and_ssh_failure(self):
        code, out, err = self.cli("--json", "status", workspace=False, env={"MINDSLICE_WORKSPACE": self.url})
        self.assertEqual(code, 0, err)
        self.assertIn("@game", out)
        code, _, err = self.cli("status", env={"FAKE_SSH_FAIL": "1"})
        self.assertEqual(code, 255)
        self.assertIn("Connection refused", err)
        self.assertIn("could not run the engine on me@server", err)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
