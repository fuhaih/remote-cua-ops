"""Unit tests for safety.py guardrails and Remove-Item staging allowlist."""

from __future__ import annotations

import pytest

from remote_cua_mcp.safety import (
    REMOVE_ITEM_REASON,
    SENSITIVE_PATH_REASON,
    check_command_safety,
    check_vm_file_path,
)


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


@pytest.mark.parametrize(
    "vm_path",
    [
        r"C:\cua_tmp\deploy_pkg.tar.gz",
        r"C:\cua_tmp\downloads\report.txt",
        r"C:\deploy_23033\app.zip",
        r"C:\Users\HermanServer25\Desktop\diag.ps1",
        r"C:\xshell_logs\session_01.log",
    ],
)
def test_safe_vm_file_paths_allowed(vm_path: str) -> None:
    ok, reason = check_vm_file_path(vm_path)
    assert ok is True, f"Expected allowed VM path, got blocked ({reason}): {vm_path}"
    assert reason is None


@pytest.mark.parametrize(
    "vm_path",
    [
        "",
        "   ",
        r"C:\cua_worker\worker.ps1",
        r"c:/cua_worker/worker.ps1.bak",
        r"C:\cua_tmp\..\cua_worker\worker.ps1",
        r"C:\cua_chrome_profile\Default\Network\Cookies",
        r"C:\Windows\System32\config\SAM",
        r"C:\Users\Admin\AppData\Local\Google\Chrome\User Data\Local State",
        r"C:\Users\Admin\AppData\Local\Microsoft\Edge\User Data\Default\Login Data",
        r"C:\Users\Admin\.ssh\config",
        r"C:\cua_tmp\keys\id_rsa",
        r"\\10.0.0.99\share\payload.bin",
    ],
)
def test_sensitive_vm_file_paths_blocked(vm_path: str) -> None:
    ok, reason = check_vm_file_path(vm_path)
    assert ok is False, f"Expected sensitive VM path to be blocked: {vm_path}"
    assert reason is not None
    assert SENSITIVE_PATH_REASON.lower() in reason.lower()
