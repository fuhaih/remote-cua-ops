"""Unit tests for safety.py guardrails and Remove-Item staging allowlist."""

from __future__ import annotations

import pytest

from remote_cua_mcp.safety import REMOVE_ITEM_REASON, check_command_safety


@pytest.mark.parametrize(
    "cmd",
    [
        r"Remove-Item -Force C:\deploy_23033\ws_v2.dat",
        r"Remove-Item -Recurse -Force C:\deploy_23033",
        r'Remove-Item -Recurse -Force "C:\cua_tmp\pkg\*"',
        r"Remove-Item -Path 'C:\cua_tmp\a.zip', 'C:\deploy_100\b.dat' -Force",
        r"Remove-Item -LiteralPath C:\cua_tmp\test.log -Force -ErrorAction SilentlyContinue",
        r"Remove-Item -Force -Confirm:$false C:\deploy_23033\ws_v2.dat",
        r"Remove-Item -Path:C:\deploy_99\old.zip -Force",
        r"Remove-Item -Force C:\cua_tmp/sub/file.txt",
        r"Remove-Item -Force C:\deploy_23033\a.dat | Out-Null",
        r"if (Test-Path C:\deploy_23033\ws_v2.dat) { Remove-Item -Force C:\deploy_23033\ws_v2.dat }",
        r"Remove-Item -Recurse -Force C:\cua_tmp\old -Exclude *.keep",
        r"DELETE FROM orders WHERE id = 123",
        r"Get-Process | Select-Object -First 5",
    ],
)
def test_safe_commands_allowed(cmd: str) -> None:
    is_safe, reason = check_command_safety(cmd)
    assert is_safe is True, f"Expected safe, got blocked ({reason}): {cmd}"
    assert reason is None


@pytest.mark.parametrize(
    "cmd",
    [
        r"Remove-Item -Recurse -Force C:\deploy_23033\..\Windows\System32",
        r"Remove-Item -Recurse -Force C:\*",
        r"Remove-Item -Recurse -Force C:\\",
        r"Remove-Item -Recurse -Force C:\Windows\Temp\a.txt",
        r"Remove-Item -Recurse -Force D:\prod\app",
        r"Remove-Item -Recurse -Force C:\deploy_*",
        r"Remove-Item -Recurse -Force C:\cua_tmp*",
        r"Remove-Item -Recurse -Force $target",
        r'Remove-Item -Recurse -Force "C:\cua_tmp\$name"',
        r"Remove-Item -Recurse -Force %TEMP%\foo",
        r"Remove-Item -Recurse -Force (Get-Location)",
        r"Get-ChildItem C:\ | Remove-Item -Recurse -Force",
        r"Remove-Item -Force C:\deploy_23033\a.dat; Remove-Item -Force C:\inetpub\wwwroot\web.config",
        r"Remove-Item -Force C:\deploy_23033\a.dat, C:\Users\Admin\Desktop",
        r"Remove-Item -Force C:\deploy_23033`..`Windows",
    ],
)
def test_dangerous_remove_item_still_blocked(cmd: str) -> None:
    is_safe, reason = check_command_safety(cmd)
    assert is_safe is False, f"Expected blocked, got safe: {cmd}"
    assert reason == REMOVE_ITEM_REASON


@pytest.mark.parametrize(
    "cmd,expected_fragment",
    [
        ("rm -rf /tmp/demo", "rm -rf"),
        ("shutdown -h now", "shutdown"),
        ("reboot", "shutdown"),
        ("Format-Volume -DriveLetter D", "formatting"),
        ("DROP TABLE patients;", "SQL"),
        ("TRUNCATE TABLE audit_log;", "SQL"),
        ("DELETE FROM audit_log;", "WHERE"),
        ("systemctl stop nginx", "service"),
        ("service mysql stop", "service"),
        ("kill -9 1234", "Force-killing"),
        ("Stop-Process -Force -Name nginx", "Force-killing"),
        (r"Remove-Item -Force C:\cua_tmp\a.txt; Stop-Process -Force -Name nginx", "Force-killing"),
        ("iptables -F", "Firewall"),
        ("chmod -R 777 /var/www", "permission"),
        ("docker rm -f mycontainer", "deletion"),
        ("docker system prune", "Container/K8s"),
        ("kubectl delete pod web-1", "Container/K8s"),
    ],
)
def test_other_high_risk_rules_unchanged(cmd: str, expected_fragment: str) -> None:
    is_safe, reason = check_command_safety(cmd)
    assert is_safe is False
    assert reason is not None
    assert expected_fragment.lower() in reason.lower()
