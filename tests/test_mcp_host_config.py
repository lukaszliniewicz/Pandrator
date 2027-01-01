import json
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from pandrator_mcp.__main__ import main
from pandrator_mcp.credentials import CredentialReference
from pandrator_mcp.host_config import (
    HOST_IDS,
    HOST_PROGRAMS,
    HTTP_HOST_IDS,
    render_host_config,
    render_http_host_config,
)
from pandrator_mcp.network_policy import TargetMode
from pandrator_mcp.targets import TargetProfile, TargetStore


class HostConfigurationTests(unittest.TestCase):
    def test_all_host_templates_are_current_local_stdio_shapes(self):
        with tempfile.TemporaryDirectory() as directory:
            configuration = (Path(directory) / "targets.json").resolve()
            expected_command = [
                "pandrator-mcp",
                "stdio",
                "--target",
                "production",
                "--config",
                str(configuration),
            ]

            codex = render_host_config(
                "codex",
                target="production",
                configuration_path=configuration,
            )
            codex_payload = tomllib.loads(codex.content)
            self.assertEqual(
                expected_command[0],
                codex_payload["mcp_servers"]["pandrator-production"]["command"],
            )
            self.assertEqual(
                expected_command[1:],
                codex_payload["mcp_servers"]["pandrator-production"]["args"],
            )
            self.assertEqual(
                "writes",
                codex_payload["mcp_servers"]["pandrator-production"]["default_tools_approval_mode"],
            )

            claude = json.loads(
                render_host_config(
                    "claude-code",
                    target="production",
                    configuration_path=configuration,
                ).content
            )
            claude_server = claude["mcpServers"]["pandrator-production"]
            self.assertEqual("stdio", claude_server["type"])
            self.assertEqual(
                expected_command,
                [
                    claude_server["command"],
                    *claude_server["args"],
                ],
            )

            opencode = json.loads(
                render_host_config(
                    "opencode",
                    target="production",
                    configuration_path=configuration,
                ).content
            )
            opencode_server = opencode["mcp"]["pandrator-production"]
            self.assertEqual("local", opencode_server["type"])
            # OpenCode reads every tool at the start, so it gets those for the work itself.
            self.assertEqual(
                [*expected_command, "--toolsets", "work"],
                opencode_server["command"],
            )
            self.assertNotIn("enabled", opencode_server)

            antigravity = json.loads(
                render_host_config(
                    "antigravity",
                    target="production",
                    configuration_path=configuration,
                ).content
            )
            antigravity_server = antigravity["mcpServers"]["pandrator-production"]
            self.assertEqual(
                expected_command,
                [
                    antigravity_server["command"],
                    *antigravity_server["args"],
                ],
            )

    def test_cli_requires_existing_target_and_never_prints_references(self):
        with tempfile.TemporaryDirectory() as directory:
            configuration = Path(directory) / "targets.json"
            TargetStore(configuration).put(
                TargetProfile(
                    name="production",
                    mode=TargetMode.EXTERNAL_HTTPS,
                    application_origin="https://pandrator.example",
                    application_credential=CredentialReference(
                        backend="environment",
                        reference="PANDRATOR_PRIVATE_TOKEN",
                        audience="application",
                    ),
                )
            )

            output = StringIO()
            error = StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                result = main(
                    [
                        "host-config",
                        "antigravity",
                        "--target",
                        "production",
                        "--config",
                        str(configuration),
                    ]
                )
            self.assertEqual(0, result, error.getvalue())
            self.assertNotIn(
                "PANDRATOR_PRIVATE_TOKEN",
                output.getvalue(),
            )

            output = StringIO()
            error = StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                result = main(
                    [
                        "print-config",
                        "--config",
                        str(configuration),
                    ]
                )
            self.assertEqual(0, result, error.getvalue())
            public = json.loads(output.getvalue())
            self.assertTrue(public["targets"][0]["application_credential_configured"])
            self.assertNotIn(
                "PANDRATOR_PRIVATE_TOKEN",
                output.getvalue(),
            )

            output = StringIO()
            error = StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                result = main(
                    [
                        "host-config",
                        "codex",
                        "--target",
                        "missing",
                        "--config",
                        str(configuration),
                    ]
                )
            self.assertEqual(2, result)
            self.assertIn(
                "target does not exist",
                error.getvalue(),
            )

    def test_host_programs_list_names_files_and_transports(self):
        self.assertEqual(
            (
                "codex",
                "claude-code",
                "opencode",
                "antigravity",
                "claude-desktop",
                "cursor",
                "vscode",
            ),
            HOST_IDS,
        )
        names = {program.id: program.name for program in HOST_PROGRAMS}
        self.assertEqual("Claude Desktop", names["claude-desktop"])
        self.assertEqual("Cursor (now Grok Build)", names["cursor"])
        self.assertEqual("VS Code", names["vscode"])
        files = {program.id: program.file for program in HOST_PROGRAMS}
        self.assertEqual("claude_desktop_config.json", files["claude-desktop"])
        self.assertEqual(".cursor/mcp.json", files["cursor"])
        self.assertEqual(".vscode/mcp.json", files["vscode"])
        self.assertNotIn("claude-desktop", HTTP_HOST_IDS)
        self.assertIn("cursor", HTTP_HOST_IDS)
        self.assertIn("vscode", HTTP_HOST_IDS)

    def test_desktop_host_templates_match_the_three_programs(self):
        with tempfile.TemporaryDirectory() as directory:
            configuration = (Path(directory) / "targets.json").resolve()
            command = [
                "pandrator-mcp",
                "stdio",
                "--target",
                "production",
                "--config",
                str(configuration),
            ]

            claude = render_host_config(
                "claude-desktop",
                target="production",
                configuration_path=configuration,
                server_name="pandrator",
            )
            self.assertEqual("claude_desktop_config.json", claude.suggested_filename)
            self.assertEqual(
                {
                    "mcpServers": {
                        "pandrator": {
                            "command": command[0],
                            "args": command[1:],
                        }
                    }
                },
                json.loads(claude.content),
            )

            cursor = render_host_config(
                "cursor",
                target="production",
                configuration_path=configuration,
                server_name="pandrator",
            )
            self.assertEqual(".cursor/mcp.json", cursor.suggested_filename)
            self.assertEqual(
                {
                    "mcpServers": {
                        "pandrator": {
                            "type": "stdio",
                            "command": command[0],
                            "args": command[1:],
                        }
                    }
                },
                json.loads(cursor.content),
            )

            vscode = render_host_config(
                "vscode",
                target="production",
                configuration_path=configuration,
                server_name="pandrator",
            )
            self.assertEqual(".vscode/mcp.json", vscode.suggested_filename)
            self.assertEqual(
                {
                    "servers": {
                        "pandrator": {
                            "type": "stdio",
                            "command": command[0],
                            "args": command[1:],
                        }
                    }
                },
                json.loads(vscode.content),
            )

    def test_cursor_and_vscode_http_templates_and_claude_desktop_refusal(self):
        endpoint = "http://127.0.0.1:8099/mcp"
        token = "c" * 43
        authorization = f"Bearer {token}"

        cursor = json.loads(
            render_http_host_config(
                "cursor",
                endpoint=endpoint,
                bearer_token=token,
                server_name="pandrator",
            ).content
        )
        self.assertEqual(
            {
                "mcpServers": {
                    "pandrator": {
                        "url": endpoint,
                        "headers": {"Authorization": authorization},
                    }
                }
            },
            cursor,
        )

        vscode = json.loads(
            render_http_host_config(
                "vscode",
                endpoint=endpoint,
                bearer_token=token,
                server_name="pandrator",
            ).content
        )
        self.assertEqual(
            {
                "servers": {
                    "pandrator": {
                        "type": "http",
                        "url": endpoint,
                        "headers": {"Authorization": authorization},
                    }
                }
            },
            vscode,
        )

        with self.assertRaises(ValueError):
            render_http_host_config(
                "claude-desktop",
                endpoint=endpoint,
                bearer_token=token,
            )

    def test_manager_choices_match_the_shared_host_list(self):
        from pandrator_manager.cli import MCP_CONFIG_HOSTS

        self.assertEqual(HOST_IDS, MCP_CONFIG_HOSTS)

    def test_cli_host_config_accepts_the_new_programs(self):
        with tempfile.TemporaryDirectory() as directory:
            configuration = Path(directory) / "targets.json"
            TargetStore(configuration).put(
                TargetProfile(
                    name="production",
                    mode=TargetMode.EXTERNAL_HTTPS,
                    application_origin="https://pandrator.example",
                )
            )
            for host in ("claude-desktop", "cursor", "vscode"):
                output = StringIO()
                error = StringIO()
                with redirect_stdout(output), redirect_stderr(error):
                    result = main(
                        [
                            "host-config",
                            host,
                            "--target",
                            "production",
                            "--config",
                            str(configuration),
                        ]
                    )
                self.assertEqual(0, result, error.getvalue())
                self.assertIn(
                    "stdio",
                    json.loads(output.getvalue())["servers" if host == "vscode" else "mcpServers"][
                        "pandrator-production"
                    ]["args"],
                )
                file = "claude_desktop_config.json" if host == "claude-desktop" else "mcp.json"
                self.assertIn(file, error.getvalue())
                self.assertIn("beside what is there", error.getvalue())


if __name__ == "__main__":
    unittest.main()
