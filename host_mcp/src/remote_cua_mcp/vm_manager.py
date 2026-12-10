"""VMware Workstation lifecycle manager via vmrun.exe."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass


@dataclass
class VMManager:
    vmrun_path: str
    vmx_path: str

    def _run(self, *args: str, timeout: int = 60) -> tuple[int, str, str]:
        proc = subprocess.run(
            [self.vmrun_path, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    def is_running(self) -> bool:
        code, out, _ = self._run("list")
        if code != 0:
            return False
        norm_target = self.vmx_path.lower().replace("/", "\\")
        return any(norm_target == line.strip().lower().replace("/", "\\") for line in out.splitlines())

    def start_nogui(self) -> dict:
        if self.is_running():
            return {"ok": True, "message": "VM is already running", "ip": self.get_ip()}
        code, out, err = self._run("start", self.vmx_path, "nogui", timeout=90)
        return {"ok": code == 0, "stdout": out, "stderr": err, "ip": self.get_ip() if code == 0 else None}

    def open_gui(self) -> dict:
        code, out, err = self._run("start", self.vmx_path, "gui", timeout=60)
        return {"ok": code == 0, "stdout": out, "stderr": err}

    def suspend(self) -> dict:
        code, out, err = self._run("suspend", self.vmx_path, timeout=90)
        return {"ok": code == 0, "stdout": out, "stderr": err}

    def snapshot(self, name: str) -> dict:
        code, out, err = self._run("snapshot", self.vmx_path, name, timeout=120)
        return {"ok": code == 0, "snapshot": name, "stdout": out, "stderr": err}

    def get_ip(self, wait: bool = False) -> str | None:
        args = ["getGuestIPAddress", self.vmx_path]
        if wait:
            args.append("-wait")
        code, out, _ = self._run(*args, timeout=60)
        if code == 0 and out:
            return out.splitlines()[-1].strip()
        return None
