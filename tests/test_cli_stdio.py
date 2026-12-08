from __future__ import annotations

import json
import os
import queue
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, TextIO

import pytest

import google_ads_mcp.cli as cli_module
from google_ads_mcp.cli import main

_SAFE_ENVIRONMENT_KEYS = (
    "HOME",
    "PATH",
    "PYTHONPATH",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USERPROFILE",
    "WINDIR",
)


def _stdio_environment(config: Path) -> dict[str, str]:
    environment = {key: os.environ[key] for key in _SAFE_ENVIRONMENT_KEYS if key in os.environ}
    environment["GOOGLE_ADS_MCP_CONFIG"] = str(config)
    return environment


def _read_stdout(stream: TextIO, output: queue.Queue[str | None], lines: list[str]) -> None:
    try:
        for line in stream:
            lines.append(line)
            output.put(line)
    finally:
        output.put(None)


def _run_stdio_until(
    config: Path, messages: list[object], expected_ids: set[int]
) -> tuple[list[dict[str, Any]], str, str]:
    process = subprocess.Popen(
        [sys.executable, "-m", "google_ads_mcp", "serve", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_stdio_environment(config),
    )
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    output: queue.Queue[str | None] = queue.Queue()
    raw_lines: list[str] = []
    reader = threading.Thread(
        target=_read_stdout,
        args=(process.stdout, output, raw_lines),
        daemon=True,
    )
    reader.start()
    responses: list[dict[str, Any]] = []
    try:
        payload = "\n".join(
            message if isinstance(message, str) else json.dumps(message) for message in messages
        )
        process.stdin.write(payload + "\n")
        process.stdin.flush()
        deadline = time.monotonic() + 10
        while not expected_ids <= {item.get("id") for item in responses}:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                line = output.get(timeout=remaining)
            except queue.Empty:
                break
            if line is None:
                break
            responses.append(json.loads(line))
    finally:
        process.stdin.close()
        process.stdin = None
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=5)
        reader.join(timeout=5)
    stderr = process.stderr.read()
    if not expected_ids <= {item.get("id") for item in responses}:
        pytest.fail("MCP process ended before all expected response IDs were received")
    return [json.loads(line) for line in raw_lines], "".join(raw_lines), stderr


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    main(["version"])
    assert "0.2.1" in capsys.readouterr().out


def test_cli_config_init_validate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "accounts.json"
    main(["--config", str(config), "config", "init"])
    if os.name != "nt":
        assert stat.S_IMODE(config.stat().st_mode) == 0o600
    main(["--config", str(config), "config", "validate"])
    output = capsys.readouterr().out
    assert '"valid": true' in output


def test_cli_failure_is_stderr_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["--config", str(tmp_path / "missing.json"), "config", "validate"])
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "security_policy_violation" in captured.err


def _write_cli_config(path: Path, *, keyring: bool = True, profiles: int = 1) -> None:
    auth: dict[str, object] = {"type": "adc"}
    if keyring:
        auth["developerTokenKeyring"] = True
    else:
        auth["developerTokenEnv"] = "SYNTHETIC_TOKEN"
    path.write_text(
        json.dumps(
            {
                "profiles": [
                    {
                        "name": f"operator-{index}",
                        "loginCustomerId": "1111111111",
                        "defaultCustomerId": "2222222222",
                        "auth": auth,
                        "allowWrites": index == 0,
                    }
                    for index in range(profiles)
                ]
            }
        )
    )
    path.chmod(0o600)


def test_cli_onboard_secrets_profiles_and_client_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "accounts.json"
    _write_cli_config(config)
    stored: list[tuple[str, str]] = []
    monkeypatch.setattr(cli_module.getpass, "getpass", lambda _: "synthetic-token")
    monkeypatch.setattr(
        cli_module.SystemSecretStore,
        "set_developer_token",
        lambda self, profile, token: stored.append((profile, token)),
    )
    main(["--config", str(config), "onboard"])
    main(
        [
            "--config",
            str(config),
            "secrets",
            "set-developer-token",
            "--profile",
            "operator-0",
        ]
    )
    main(["--config", str(config), "profiles", "list"])
    main(["--config", str(config), "client", "install", "--target", "codex"])
    main(["--config", str(config), "client", "install", "--target", "claude"])
    output = capsys.readouterr().out
    assert stored == [("operator-0", "synthetic-token")] * 2
    assert '"secretValueReturned": false' in output
    assert '"allowWrites": true' in output
    assert '"target": "codex"' in output
    assert '"target": "claude"' in output
    assert "synthetic-token" not in output


def test_cli_onboard_requires_profile_and_keyring(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "accounts.json"
    _write_cli_config(config, profiles=2)
    with pytest.raises(SystemExit):
        main(["--config", str(config), "onboard"])
    _write_cli_config(config, keyring=False)
    with pytest.raises(SystemExit):
        main(["--config", str(config), "onboard", "--profile", "operator-0"])
    assert "profile_required" in capsys.readouterr().err


@pytest.mark.skipif(
    os.name == "nt", reason="policy writes fail closed without Windows ACL verification"
)
def test_cli_policy_lifecycle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "empty-policies.json"
    main(["--policies", str(empty), "policies", "init"])
    main(["--policies", str(empty), "policies", "validate"])
    main(["--policies", str(empty), "policies", "status"])
    policy = tmp_path / "write-policies.json"
    policy.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "policies": [
                    {
                        "policyId": "safe",
                        "profile": "operator-0",
                        "customerId": "2222222222",
                        "currencyCode": "USD",
                        "permissions": ["campaign_status"],
                        "allowCampaignEnable": False,
                        "campaignIds": [],
                        "limits": {
                            "maxAggregateDailyBudgetMicros": "10000000",
                            "maxCampaignDailyBudgetMicros": "5000000",
                            "maxSpendChangeMicrosPerOperation": "1000000",
                            "maxBidMicros": "500000",
                        },
                        "approval": {
                            "status": "pending",
                            "approvedAt": None,
                            "expiresAt": None,
                            "policyFingerprint": None,
                        },
                    }
                ],
            }
        )
    )
    policy.chmod(0o600)
    main(["--policies", str(policy), "policies", "approve", "--policy-id", "safe"])
    main(["--policies", str(policy), "policies", "revoke", "--policy-id", "safe"])
    assert '"status": "approved"' in capsys.readouterr().out


def test_cli_operations_auth_accounts_and_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "accounts.json"
    _write_cli_config(config)

    class FakeService:
        async def auth_check(self, profile: str, customer_id: str) -> dict[str, object]:
            return {"status": "ok", "profile": profile, "customerId": customer_id}

        async def customers_list(self, profile: str) -> dict[str, object]:
            return {"status": "ok", "profile": profile}

    class FakeOperator:
        async def list(self, profile: str | None, limit: int) -> dict[str, object]:
            return {"status": "ok", "action": "list", "limit": limit}

        async def inspect(self, operation_id: str) -> dict[str, object]:
            return {"status": "ok", "action": "inspect", "id": operation_id}

        async def verify(self, operation_id: str) -> dict[str, object]:
            return {"status": "ok", "action": "verify", "id": operation_id}

    monkeypatch.setattr(cli_module, "GoogleAdsReadAdapter", lambda: object())
    monkeypatch.setattr(cli_module, "GoogleAdsService", lambda *args: FakeService())
    monkeypatch.setattr(cli_module, "_service", lambda _: FakeService())
    monkeypatch.setattr(cli_module, "_operator", lambda *args: FakeOperator())
    served: list[tuple[str | None, bool, str | None, str | None]] = []
    monkeypatch.setattr(
        cli_module,
        "serve_stdio",
        lambda path, allow_writes=False, policy_path=None, state_dir_path=None: served.append(
            (path, allow_writes, policy_path, state_dir_path)
        ),
    )
    main(["--config", str(config), "auth", "doctor", "--profile", "operator-0"])
    main(["--config", str(config), "accounts", "discover", "--profile", "operator-0"])
    main(["--config", str(config), "operations", "list", "--limit", "7"])
    main(["--config", str(config), "operations", "inspect", "--operation-id", "op-1"])
    main(["--config", str(config), "operations", "verify", "--operation-id", "op-1"])
    policy_path = str(tmp_path / "policies.json")
    state_path = str(tmp_path / "state")
    main(
        [
            "--config",
            str(config),
            "--policies",
            policy_path,
            "--state-dir",
            state_path,
            "serve",
            "--stdio",
            "--allow-writes",
        ]
    )
    output = capsys.readouterr().out
    assert '"action": "list"' in output
    assert '"action": "inspect"' in output
    assert '"action": "verify"' in output
    assert served == [(str(config), True, policy_path, state_path)]


def test_black_box_stdio_initialize_and_tools_list(tmp_path: Path) -> None:
    config = tmp_path / "accounts.json"
    config.write_text('{"profiles": []}\n')
    config.chmod(0o600)
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "black-box-test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    lines, stdout, stderr = _run_stdio_until(config, messages, {1, 2})
    assert {line.get("id") for line in lines} == {1, 2}
    tools = next(line["result"]["tools"] for line in lines if line.get("id") == 2)
    assert len(tools) == 46
    assert all(line.startswith("{") for line in stdout.splitlines())
    assert "starting Google Ads MCP" in stderr


def test_black_box_malformed_cancel_and_bounded_auth_failure(tmp_path: Path) -> None:
    config = tmp_path / "accounts.json"
    config.write_text(
        json.dumps(
            {
                "profiles": [
                    {
                        "name": "test-read-only",
                        "defaultCustomerId": "2222222222",
                        "auth": {"type": "adc", "developerTokenEnv": "ABSENT_TEST_TOKEN"},
                        "allowWrites": False,
                    }
                ]
            }
        )
    )
    config.chmod(0o600)
    messages = [
        "not-json",
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "black-box-test", "version": "1"},
                },
            }
        ),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 999, "reason": "synthetic"},
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "auth_check",
                    "arguments": {
                        "profile": "test-read-only",
                        "customerId": "2222222222",
                    },
                },
            }
        ),
    ]
    lines, stdout, stderr = _run_stdio_until(config, messages, {1, 2})
    result = next(line["result"] for line in lines if line.get("id") == 2)
    assert result["structuredContent"]["error"]["code"] == "developer_token_missing"
    assert len(result["content"]) == 2
    assert result["content"][0]["type"] == "text"
    assert result["content"][0]["text"].startswith("unavailable:")
    assert len(result["content"][0]["text"]) < 160
    assert result["content"][1]["type"] == "text"
    assert json.loads(result["content"][1]["text"]) == result["structuredContent"]
    assert any(line.get("method") == "notifications/message" for line in lines)
    assert all(line.startswith("{") for line in stdout.splitlines())
    assert "not-json" not in stderr


def test_black_box_errors_do_not_echo_credential_shaped_identifiers(tmp_path: Path) -> None:
    config = tmp_path / "accounts.json"
    config.write_text('{"profiles": []}\n')
    config.chmod(0o600)
    raw_profile = "synthetic_SECRET_PROFILE_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    raw_customer = "synthetic_SECRET_CUSTOMER_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "black-box-test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "auth_check",
                "arguments": {"profile": raw_profile, "customerId": raw_customer},
            },
        },
    ]
    _, stdout, stderr = _run_stdio_until(config, messages, {1, 2})
    assert raw_profile not in stdout
    assert raw_profile not in stderr
    assert raw_customer not in stdout
    assert raw_customer not in stderr


def test_black_box_schema_errors_do_not_echo_credential_shaped_input(tmp_path: Path) -> None:
    config = tmp_path / "accounts.json"
    config.write_text('{"profiles": []}\n')
    config.chmod(0o600)
    raw_profile = "GOC" + "SPX-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
    raw_customer = "sk_" + "live_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "black-box-test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "auth_check",
                "arguments": {"profile": [raw_profile], "customerId": [raw_customer]},
            },
        },
    ]
    lines, stdout, stderr = _run_stdio_until(config, messages, {1, 2})
    assert raw_profile not in stdout
    assert raw_profile not in stderr
    assert raw_customer not in stdout
    assert raw_customer not in stderr
    result = next(line["result"] for line in lines if line.get("id") == 2)
    assert result["structuredContent"]["error"]["code"] == "invalid_request"
    assert len(result["content"]) == 2
    assert result["content"][0]["text"].startswith("unavailable:")
    assert len(result["content"][0]["text"]) < 160
    assert json.loads(result["content"][1]["text"]) == result["structuredContent"]


def test_black_box_stdio_success_mirrors_structured_content_to_text(tmp_path: Path) -> None:
    config = tmp_path / "accounts.json"
    config.write_text(
        json.dumps(
            {
                "profiles": [
                    {
                        "name": "test-read-only",
                        "defaultCustomerId": "2222222222",
                        "auth": {"type": "adc", "developerTokenEnv": "ABSENT_TEST_TOKEN"},
                        "allowWrites": False,
                    }
                ]
            }
        )
    )
    config.chmod(0o600)
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "black-box-test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "server_info", "arguments": {}},
        },
    ]
    lines, _, stderr = _run_stdio_until(config, messages, {1, 2})
    result = next(line["result"] for line in lines if line.get("id") == 2)
    assert result["structuredContent"]["status"] == "ok"
    assert len(result["content"]) == 2
    assert result["content"][0]["type"] == "text"
    assert result["content"][0]["text"].startswith("ok:")
    assert len(result["content"][0]["text"]) < 160
    assert result["content"][1]["type"] == "text"
    assert "\n" not in result["content"][1]["text"]
    assert json.loads(result["content"][1]["text"]) == result["structuredContent"]
    assert "Traceback" not in stderr


def test_black_box_active_cancellation_stops_adapter(tmp_path: Path) -> None:
    marker = tmp_path / "operation"
    environment = _stdio_environment(tmp_path / "unused.json")
    environment["GOOGLE_ADS_MCP_CANCELLATION_MARKER"] = str(marker)
    process = subprocess.Popen(
        [sys.executable, "tests/stdio_cancellation_server.py"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    assert process.stdin is not None
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "black-box-test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "customers_list",
                "arguments": {"profile": "test-read-only"},
            },
        },
    ]
    try:
        process.stdin.write("\n".join(json.dumps(message) for message in messages) + "\n")
        process.stdin.flush()
        deadline = time.monotonic() + 5
        while not marker.with_suffix(".started").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.with_suffix(".started").exists()
        process.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": 2, "reason": "synthetic"},
                }
            )
            + "\n"
        )
        process.stdin.flush()
        deadline = time.monotonic() + 5
        while not marker.with_suffix(".cancelled").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.with_suffix(".cancelled").exists()
        process.stdin.close()
        process.stdin = None
        stdout, stderr = process.communicate(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    lines = [json.loads(line) for line in stdout.splitlines() if line]
    assert not any(
        line.get("id") == 2
        and line.get("result", {}).get("structuredContent", {}).get("status") == "ok"
        for line in lines
    )
    assert all(line.startswith("{") for line in stdout.splitlines())
    assert "Traceback" not in stderr
