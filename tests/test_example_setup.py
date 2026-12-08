"""Exercise the installed stdio service using the documented host configurations."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def run_example(config, workspace, working_directory, *requests):
    env = {**os.environ, "HOME": str(working_directory),
           "USERPROFILE": str(working_directory), **config["env"]}
    args = [
        str(workspace) if arg == "/ABSOLUTE/PATH/TO/PROJECT/research-workspace" else arg
        for arg in config["args"]
    ]
    proc = subprocess.run(
        [sys.executable, *args],
        cwd=working_directory,
        env=env,
        input="\n".join(map(json.dumps, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            *requests,
        ])) + "\n",
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return [json.loads(line) for line in proc.stdout.splitlines()][1:]


def call(name, **arguments):
    return {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}


class InstalledExampleTests(unittest.TestCase):
    def test_examples_select_workspace_and_resume_only_its_tasks(self):
        configs = {
            "aria": json.loads((EXAMPLES / "aria-mcp.json").read_text(encoding="utf-8"))["servers"][0],
            "codex": tomllib.loads((EXAMPLES / "codex.toml").read_text(encoding="utf-8"))["mcp_servers"]["aria-healthcare"],
            "generic": json.loads((EXAMPLES / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["aria-healthcare"],
        }
        for client, config in configs.items():
            with self.subTest(client=client), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                self.assertEqual(config["env"]["ARIA_HEALTH_ALLOW_NETWORK"], "0")
                first, second = project / "project A", project / "project B"
                created, = run_example(config, first, project, call(
                    "health_create_task", question="Synthetic draft",
                    inclusion=["Include example records"], exclusion=["Exclude private records"],
                ))
                self.assertFalse(created["result"]["isError"], created)
                record = json.loads(created["result"]["content"][0]["text"])

                for workspace, expected in ((first, [record["task_id"]]), (second, [])):
                    listed, = run_example(config, workspace, project, call("health_list_records", kind="task"))
                    self.assertFalse(listed["result"]["isError"], listed)
                    result = json.loads(listed["result"]["content"][0]["text"])
                    self.assertEqual(result["records"], expected)
