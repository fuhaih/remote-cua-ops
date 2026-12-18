"""Safety guardrails for remote ops commands."""

from __future__ import annotations

import ntpath
import re

REMOVE_ITEM_REASON = "Forced/recursive PowerShell deletion"
SENSITIVE_PATH_REASON = "Protected VM credential or infrastructure path"

# Protected VM directories/files that must not be overwritten or exfiltrated via file tools.
_PROTECTED_VM_PREFIXES: tuple[tuple[str, str], ...] = (
    (r"c:\cua_worker", "VM Worker daemon directory (stage updates in C:\\cua_tmp first)"),
    (r"c:\cua_chrome_profile", "CDP browser profile & session cookies"),
    (r"c:\windows\system32\config", "Windows SAM/SYSTEM registry hives"),
    (r"c:\windows\ntds", "Active Directory NTDS database"),
    (r"c:\windows\repair", "Windows registry backup hives"),
)

_PROTECTED_VM_SUBSTRINGS: tuple[tuple[str, str], ...] = (
    (r"\appdata\local\google\chrome\user data", "Chrome user profile data"),
    (r"\appdata\local\microsoft\edge\user data", "Edge user profile data"),
    (r"\appdata\roaming\mozilla\firefox\profiles", "Firefox user profile data"),
    ("\\.ssh\\", "SSH private key directory"),
)

_PROTECTED_VM_FILENAMES: set[str] = {
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
}

# Explicitly allowed VM local staging prefixes for Remove-Item -Recurse / -Force.
# Must match either:
#   - C:\cua_tmp or C:\cua_tmp\<subpath>
#   - C:\deploy_<id> or C:\deploy_<id>\<subpath>  (where <id> is [A-Za-z0-9_-]+)
_ALLOWED_STAGING_PATH_RE = re.compile(
    r"^c:\\(?:cua_tmp|deploy_[a-z0-9_-]+)(?:\\.*)?$",
    re.IGNORECASE,
)

# Switches for Remove-Item that consume a following non-path argument value.
_REMOVE_ITEM_VALUE_FLAGS = {
    "-filter",
    "-include",
    "-exclude",
    "-stream",
    "-erroraction",
    "-ea",
    "-warningaction",
    "-wa",
    "-informationaction",
    "-infa",
    "-errorvariable",
    "-ev",
    "-warningvariable",
    "-wv",
    "-outvariable",
    "-ov",
    "-outbuffer",
    "-ob",
    "-pipelinevariable",
    "-pv",
    "-credential",
}

_REMOVE_ITEM_PATH_FLAGS = {"-path", "-literalpath"}

DANGEROUS_PATTERNS: list[tuple[str, str]] = [
    (r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\b", "Recursive/forced file deletion (rm -rf)"),
    (r"\b(shutdown|reboot|poweroff|halt|init\s+[06])\b", "System shutdown or reboot"),
    (r"\b(mkfs|fdisk|parted|dd\s+if=|Format-Volume|Clear-Disk)\b", "Disk/filesystem formatting or overwrite"),
    (r"\b(DROP\s+(DATABASE|TABLE|SCHEMA)|TRUNCATE\s+TABLE)\b", "Destructive SQL operation"),
    (r"\bDELETE\s+FROM\b(?!.*\bWHERE\b)", "SQL DELETE without WHERE clause"),
    (
        r"\b(systemctl\s+(stop|disable|mask)|service\s+(?:stop|disable|mask|\S+\s+(?:stop|disable|mask)))\b",
        "Stopping or disabling a system service",
    ),
    (r"\b(kill\s+-9|killall|pkill\s+-9|Stop-Process\s+-Force)\b", "Force-killing processes"),
    (r"\b(iptables\s+-F|ufw\s+disable|firewall-cmd\s+.*--remove)\b", "Firewall rule removal/flush"),
    (r"\b(chmod\s+-R\s+777|chown\s+-R)\b", "Recursive permission/ownership change"),
    (r"\b(kubectl\s+delete|docker\s+rm\s+-f|docker\s+system\s+prune)\b", "Container/K8s resource deletion"),
]


def _tokenize_ps_segment(segment: str) -> list[str] | None:
    """Quote-aware PowerShell tokenizer splitting on whitespace and unquoted commas.

    Returns None if quotes are unbalanced or unsafe subexpression syntax is present.
    """
    tokens: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
            i += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch in ("`", "(", ")", "{", "}"):
            return None
        if ch.isspace() or ch == ",":
            if buf:
                tokens.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1

    if quote is not None:
        return None
    if buf:
        tokens.append("".join(buf))
    return tokens


def _is_allowed_staging_target(raw_path: str) -> bool:
    """Validate that a single Remove-Item target explicitly resides under VM staging prefixes."""
    path = raw_path.strip()
    if not path:
        return False
    # Reject dynamic variables, env vars, backticks, or traversal
    if any(marker in path for marker in ("$", "%", "`", "..")):
        return False

    norm = path.replace("/", "\\")
    # Collapse duplicate backslashes only after checking drive prefix
    while "\\\\" in norm:
        norm = norm.replace("\\\\", "\\")

    # Reject root or bare drive
    if norm.lower() in ("c:", "c:\\", "\\", "*"):
        return False

    # Wildcards must never appear before the first subpath delimiter after staging folder
    parts = norm.split("\\")
    if len(parts) < 2:
        return False
    # parts[0] must be 'c:', parts[1] must be 'cua_tmp' or 'deploy_<id>' without wildcards
    if any(w in parts[0] or w in parts[1] for w in ("*", "?", "[")):
        return False

    return bool(_ALLOWED_STAGING_PATH_RE.match(norm))


def _check_remove_item_segment(segment: str) -> bool:
    """Return True if a command segment containing Remove-Item is safe, False if dangerous."""
    if not re.search(r"\bRemove-Item\b", segment, re.IGNORECASE):
        return True
    if not re.search(r"(?:^|\s)-(?:Recurse|Force)\b", segment, re.IGNORECASE):
        return True

    # Reject any pipeline/redirection or dynamic expansion we cannot verify statically
    if "`" in segment:
        return False

    tokens = _tokenize_ps_segment(segment)
    if not tokens:
        return False

    # Locate Remove-Item token (case-insensitive)
    try:
        idx = next(i for i, t in enumerate(tokens) if t.lower() == "remove-item")
    except StopIteration:
        return False

    args = tokens[idx + 1 :]
    targets: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        low = tok.lower()

        # Handle -Flag:Value syntax
        if low.startswith("-") and ":" in low:
            flag_name, flag_val = low.split(":", 1)
            if flag_name in _REMOVE_ITEM_PATH_FLAGS:
                # Preserve original case for value
                orig_val = tok.split(":", 1)[1]
                targets.append(orig_val)
            elif flag_name in ("-confirm", "-whatif", "-recurse", "-force", "-verbose", "-debug"):
                if flag_val not in ("$true", "$false", "true", "false", "0", "1"):
                    return False
            elif flag_name not in _REMOVE_ITEM_VALUE_FLAGS:
                return False
            i += 1
            continue

        if low in _REMOVE_ITEM_PATH_FLAGS:
            if i + 1 >= len(args):
                return False
            i += 1
            # Consume one or more consecutive non-flag path targets (from comma-separated list)
            consumed = False
            while i < len(args) and not args[i].startswith("-"):
                targets.append(args[i])
                consumed = True
                i += 1
            if not consumed:
                return False
            continue

        if low in _REMOVE_ITEM_VALUE_FLAGS:
            if i + 1 >= len(args):
                return False
            i += 2
            continue

        if low.startswith("-"):
            # Known boolean switches
            if low in ("-recurse", "-force", "-confirm", "-whatif", "-verbose", "-debug", "-passthru"):
                i += 1
                continue
            # Unknown switch -> fail closed
            return False

        targets.append(tok)
        i += 1

    # Must have at least one explicit target path, and every target must be allowed
    if not targets:
        return False
    return all(_is_allowed_staging_target(t) for t in targets)


def check_command_safety(command: str) -> tuple[bool, str | None]:
    """Return (is_safe, reason_if_dangerous)."""
    for pattern, reason in DANGEROUS_PATTERNS:
        if re.search(pattern, command, re.IGNORECASE):
            return False, reason

    # Inspect Remove-Item -Recurse / -Force per statement segment
    if re.search(r"\bRemove-Item\b", command, re.IGNORECASE) and re.search(
        r"(-Recurse|-Force)", command, re.IGNORECASE
    ):
        segments = re.split(r"[;\r\n|&{}]+", command)
        for seg in segments:
            if not _check_remove_item_segment(seg):
                return False, REMOVE_ITEM_REASON

    return True, None


def check_vm_file_path(vm_path: str) -> tuple[bool, str | None]:
    """Validate that a VM file path does not target protected VM infrastructure or credentials."""
    raw = (vm_path or "").strip()
    if not raw:
        return False, f"{SENSITIVE_PATH_REASON}: empty path"
    if "\x00" in raw:
        return False, f"{SENSITIVE_PATH_REASON}: NUL byte in path"

    norm = ntpath.normpath(raw.replace("/", "\\")).lower()
    if norm.startswith("\\\\") and not norm.startswith("\\\\?\\"):
        return False, f"{SENSITIVE_PATH_REASON}: remote UNC network path is not allowed"
    if norm.startswith("\\\\?\\"):
        norm = norm[4:]

    # Block unresolved parent traversal
    parts = [p for p in norm.split("\\") if p]
    if ".." in parts:
        return False, f"{SENSITIVE_PATH_REASON}: path traversal"

    for prefix, desc in _PROTECTED_VM_PREFIXES:
        if norm == prefix or norm.startswith(prefix + "\\"):
            return False, f"{SENSITIVE_PATH_REASON} ({desc})"

    padded = norm if norm.endswith("\\") else norm + "\\"
    for marker, desc in _PROTECTED_VM_SUBSTRINGS:
        if marker.endswith("\\"):
            if marker in padded:
                return False, f"{SENSITIVE_PATH_REASON} ({desc})"
        elif marker + "\\" in padded or norm.endswith(marker):
            return False, f"{SENSITIVE_PATH_REASON} ({desc})"

    leaf = ntpath.basename(norm)
    if leaf in _PROTECTED_VM_FILENAMES:
        return False, f"{SENSITIVE_PATH_REASON} (SSH private key: {leaf})"

    return True, None
