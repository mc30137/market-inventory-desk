#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Start Menu / Start Screen Pin Helper (src/start_menu.py)
=========================================================
Zero-pip-dependency helper that:

1. creates a Start Menu shortcut (``.lnk``) for Steam AutoFlip in the **current
   user's** ``%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs`` folder, so the
   launch icon is always discoverable under 开始菜单 → 所有应用;
2. best-effort pins that shortcut to the Windows Start screen by invoking the
   localized shell verb (固定到"开始"屏幕 / Pin to Start) through
   ``Shell.Application``;
3. re-enumerates the shell verbs to *verify* the pin state and reports an
   honest result to the caller.

Why "best effort"
-----------------
Windows 11 (22H2 / 24H2 / 25H2 / 26H2) has **no documented API** for pinning an
item to the Start screen. The only automation path is invoking the shell verb,
which Microsoft restricts: depending on build, policy (「阻止用户自定义开始
屏幕」GPO) or third-party Start replacements (ExplorerPatcher / StartAllBack /
Open-Shell), ``DoIt()`` may silently do nothing, throw ``E_ACCESSDENIED``
(0x80070005) or block. Therefore:

* the shortcut itself is always created (guaranteed, no admin rights needed);
* the pin step runs in an isolated PowerShell process with a hard timeout, so a
  hanging ``DoIt()`` can never freeze the app;
* when the verb is unavailable the caller gets ``pinned=False`` plus a concrete
  manual instruction (右键 → 固定到"开始"屏幕).

All COM work happens inside a short-lived ``powershell.exe`` child process
(``-EncodedCommand``, UTF-16LE base64) so that no ``.ps1`` file is ever written
to disk and no quoting/encoding corruption can occur on non-ASCII paths.

Public API
----------
``is_supported()``            -> bool
``resolve_launch_target()``   -> Dict[str, str]
``get_start_menu_programs_dir()`` -> Optional[str]
``get_shortcut_path()``       -> Optional[str]
``select_start_verbs(names)`` -> Tuple[Optional[str], Optional[str]]
``pin_launch_icon()``         -> Dict[str, Any]
``unpin_launch_icon()``       -> Dict[str, Any]
``get_pin_status()``          -> Dict[str, Any]
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

SHORTCUT_BASENAME = "Steam AutoFlip"
SHORTCUT_FILE_NAME = SHORTCUT_BASENAME + ".lnk"
SHORTCUT_DESCRIPTION = "Steam AutoFlip — Steam 倒余额智能定价与批量上架客户端"

# %APPDATA%\Microsoft\Windows\Start Menu\Programs (current user, no admin needed)
START_MENU_PROGRAMS_PARTS = ("Microsoft", "Windows", "Start Menu", "Programs")

# Canonical (language-neutral) verb names, used only as a last-resort fallback
# after the localized verb enumeration failed to find a matching entry.
CANONICAL_PIN_VERBS = ("pintostartscreen", "startpin")
CANONICAL_UNPIN_VERBS = ("unpinfromstartscreen", "startunpin")

# Hard timeouts (seconds). The pin verb is known to block on some builds, so it
# always runs in its own child process and is killed on timeout.
TIMEOUT_CREATE_SEC = 25.0
TIMEOUT_ENUM_SEC = 20.0
TIMEOUT_VERB_SEC = 15.0

# Environment variable names used to hand parameters to the PowerShell child
# (avoids any quoting / escaping issues with spaces or non-ASCII characters).
ENV_ACTION = "SAF_PIN_ACTION"
ENV_DIR = "SAF_PIN_DIR"
ENV_NAME = "SAF_PIN_NAME"
ENV_TARGET = "SAF_PIN_TARGET"
ENV_ARGS = "SAF_PIN_ARGS"
ENV_WORKDIR = "SAF_PIN_WORKDIR"
ENV_ICON = "SAF_PIN_ICON"
ENV_DESC = "SAF_PIN_DESC"
ENV_VERB = "SAF_PIN_VERB"
ENV_CANONICAL = "SAF_PIN_CANONICAL"

# ---------------------------------------------------------------------------
# PowerShell payloads (executed via -EncodedCommand, never written to disk)
# ---------------------------------------------------------------------------

_PS_PREPARE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$action = $env:SAF_PIN_ACTION
$dir = $env:SAF_PIN_DIR
$name = $env:SAF_PIN_NAME
$lnk = Join-Path $dir $name
$result = [ordered]@{
  ok = $false
  shortcut_path = $lnk
  shortcut_exists = $false
  verbs = @()
  error = ''
}
try {
  if (-not (Test-Path -LiteralPath $dir)) {
    if ($action -eq 'pin') { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
  }
  if ($action -eq 'pin') {
    $ws = New-Object -ComObject WScript.Shell
    $sc = $ws.CreateShortcut($lnk)
    $sc.TargetPath = $env:SAF_PIN_TARGET
    if ($env:SAF_PIN_ARGS) { $sc.Arguments = $env:SAF_PIN_ARGS }
    if ($env:SAF_PIN_WORKDIR) { $sc.WorkingDirectory = $env:SAF_PIN_WORKDIR }
    if ($env:SAF_PIN_ICON) { $sc.IconLocation = $env:SAF_PIN_ICON }
    if ($env:SAF_PIN_DESC) { $sc.Description = $env:SAF_PIN_DESC }
    $sc.Save()
  }
  $result.shortcut_exists = Test-Path -LiteralPath $lnk
  if ($result.shortcut_exists) {
    $sh = New-Object -ComObject Shell.Application
    $folder = $sh.Namespace($dir)
    if ($null -ne $folder) {
      $item = $folder.ParseName($name)
      if ($null -ne $item) {
        $names = @()
        foreach ($v in $item.Verbs()) { $names += (($v.Name -replace '&', '').Trim()) }
        $result.verbs = $names
      }
    }
  }
  $result.ok = $true
} catch {
  $result.error = $_.Exception.Message
}
$result | ConvertTo-Json -Compress
"""

_PS_INVOKE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$dir = $env:SAF_PIN_DIR
$name = $env:SAF_PIN_NAME
$verbName = $env:SAF_PIN_VERB
$canonical = $env:SAF_PIN_CANONICAL
$result = [ordered]@{ ok = $false; invoked = $false; method = ''; error = '' }
try {
  $sh = New-Object -ComObject Shell.Application
  $folder = $sh.Namespace($dir)
  if ($null -eq $folder) { throw 'shell namespace not available' }
  $item = $folder.ParseName($name)
  if ($null -eq $item) { throw 'shortcut item not found' }
  $target = $null
  foreach ($v in $item.Verbs()) {
    if ((($v.Name -replace '&', '').Trim()) -eq $verbName) { $target = $v; break }
  }
  if ($null -ne $target) {
    $target.DoIt()
    $result.invoked = $true
    $result.method = 'verb'
  } elseif ($canonical) {
    $item.InvokeVerb($canonical)
    $result.invoked = $true
    $result.method = 'canonical'
  } else {
    throw 'verb not found'
  }
  $result.ok = $true
} catch {
  $result.error = $_.Exception.Message
}
$result | ConvertTo-Json -Compress
"""


# ---------------------------------------------------------------------------
# Platform / path helpers
# ---------------------------------------------------------------------------

def is_supported() -> bool:
    """True only on Windows, where the Start Menu shortcut + verbs exist."""
    return sys.platform == "win32"


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_icon_path() -> str:
    """Locate ``assets/app_icon.ico`` for both source runs and PyInstaller."""
    rel = os.path.join("assets", "app_icon.ico")
    bases: List[str] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bases.append(str(meipass))
    bases.append(_project_root())
    bases.append(os.path.dirname(os.path.abspath(__file__)))
    for base in bases:
        cand = os.path.join(base, rel)
        if os.path.exists(cand):
            return cand
    return ""


def resolve_launch_target() -> Dict[str, str]:
    """
    Resolve what the pinned shortcut should actually launch.

    * PyInstaller build (``sys.frozen``) -> the ``.exe`` itself (icon embedded).
    * Source run -> ``pythonw.exe`` (console-less) + ``steam_autolister_gui.py``.
    """
    if _is_frozen():
        exe = os.path.abspath(sys.executable)
        return {
            "mode": "frozen",
            "target": exe,
            "arguments": "",
            "working_dir": os.path.dirname(exe),
            "icon": exe,
        }
    root = _project_root()
    script = os.path.join(root, "steam_autolister_gui.py")
    python_exe = os.path.abspath(sys.executable)
    pythonw = os.path.join(os.path.dirname(python_exe), "pythonw.exe")
    if os.path.exists(pythonw):
        python_exe = pythonw
    return {
        "mode": "source",
        "target": python_exe,
        "arguments": '"%s"' % script,
        "working_dir": root,
        "icon": resolve_icon_path(),
    }


def get_start_menu_programs_dir() -> Optional[str]:
    """Current-user Start Menu ``Programs`` folder (no admin rights required)."""
    appdata = os.environ.get("APPDATA") or ""
    if not appdata:
        return None
    return os.path.join(appdata, *START_MENU_PROGRAMS_PARTS)


def get_shortcut_path() -> Optional[str]:
    programs = get_start_menu_programs_dir()
    if not programs:
        return None
    return os.path.join(programs, SHORTCUT_FILE_NAME)


# ---------------------------------------------------------------------------
# Shell verb classification (pure function — unit tested)
# ---------------------------------------------------------------------------

def clean_verb_name(raw: Any) -> str:
    """Strip the ``&`` accelerator marker and surrounding whitespace."""
    return str(raw or "").replace("&", "").strip()


def classify_start_verb(raw: Any) -> str:
    """
    Classify one shell verb display name.

    Returns ``"pin"``, ``"unpin"`` or ``""`` (not Start-related).

    Handles the localized variants seen in the wild:
      * 固定到"开始"屏幕 / 固定到“开始”屏幕 / 固定到开始菜单
      * 从"开始"屏幕取消固定 / 取消固定到开始屏幕
      * Pin to Start / Pin to Start menu / Unpin from Start
    """
    name = clean_verb_name(raw)
    if not name:
        return ""
    low = name.lower()
    has_start = ("开始" in name) or ("start" in low)
    if not has_start:
        return ""
    is_unpin = (
        "unpin" in low
        or "取消固定" in name
        or "移除" in name
        or ("从" in name and "取消" in name)
    )
    if is_unpin:
        return "unpin"
    if "pin" in low or "固定" in name:
        return "pin"
    return ""


def select_start_verbs(verb_names: Any) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(pin_verb_name, unpin_verb_name)`` from a verb name list."""
    if isinstance(verb_names, str):
        verb_names = [verb_names]
    pin_verb: Optional[str] = None
    unpin_verb: Optional[str] = None
    for raw in verb_names or []:
        name = clean_verb_name(raw)
        kind = classify_start_verb(name)
        if kind == "unpin" and unpin_verb is None:
            unpin_verb = name
        elif kind == "pin" and pin_verb is None:
            pin_verb = name
    return pin_verb, unpin_verb


# ---------------------------------------------------------------------------
# PowerShell bridge
# ---------------------------------------------------------------------------

def _powershell_exe() -> Optional[str]:
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    sys32_ps = os.path.join(
        system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    if os.path.exists(sys32_ps):
        return sys32_ps
    for cand in ("powershell.exe", "pwsh.exe"):
        found = shutil.which(cand)
        if found:
            return found
    return None


def build_powershell_command(script: str) -> List[str]:
    """Build the ``-EncodedCommand`` argv for a PowerShell payload."""
    exe = _powershell_exe() or "powershell.exe"
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [
        exe,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded,
    ]


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _run_powershell(
    script: str, env_extra: Dict[str, str], timeout_sec: float
) -> Tuple[bool, Dict[str, Any], str]:
    """
    Run a PowerShell payload in a child process.

    Returns ``(ok, payload_dict, error_message)``. Never raises; a blocked or
    hanging child is killed via ``subprocess`` timeout handling.
    """
    if not is_supported():
        return False, {}, "当前系统不是 Windows，无法操作开始菜单"
    exe = _powershell_exe()
    if not exe:
        return False, {}, "未找到 powershell.exe，无法操作开始菜单"
    env = dict(os.environ)
    env.update({k: str(v) for k, v in env_extra.items() if v is not None})
    cmd = build_powershell_command(script)
    cmd[0] = exe
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout_sec,
            env=env,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired:
        return False, {}, "PowerShell 执行超时（开始菜单动词被系统阻塞）"
    except OSError as exc:
        return False, {}, "无法启动 PowerShell: %s" % exc
    stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    data = _extract_json(stdout)
    if data is None:
        detail = (stderr or stdout or "").strip()
        return False, {}, "PowerShell 未返回有效结果: %s" % (detail[:200] or "未知错误")
    if not data.get("ok"):
        return False, data, str(data.get("error") or "PowerShell 报告失败")
    return True, data, ""


def _base_env(action: str, programs_dir: str) -> Dict[str, str]:
    return {
        ENV_ACTION: action,
        ENV_DIR: programs_dir,
        ENV_NAME: SHORTCUT_FILE_NAME,
    }


def _normalize_verbs(payload: Dict[str, Any]) -> List[str]:
    verbs = payload.get("verbs")
    if isinstance(verbs, str):
        return [verbs]
    if isinstance(verbs, list):
        return [str(v) for v in verbs]
    return []


def _prepare(action: str, programs_dir: str, target: Optional[Dict[str, str]] = None) -> Tuple[bool, Dict[str, Any], str]:
    env = _base_env(action, programs_dir)
    if action == "pin" and target:
        env.update(
            {
                ENV_TARGET: target.get("target", ""),
                ENV_ARGS: target.get("arguments", ""),
                ENV_WORKDIR: target.get("working_dir", ""),
                ENV_ICON: target.get("icon", ""),
                ENV_DESC: SHORTCUT_DESCRIPTION,
            }
        )
    timeout = TIMEOUT_CREATE_SEC if action == "pin" else TIMEOUT_ENUM_SEC
    return _run_powershell(_PS_PREPARE, env, timeout)


def _invoke_verb(
    programs_dir: str, verb_name: Optional[str], canonical: str
) -> Tuple[bool, Dict[str, Any], str]:
    env = _base_env("invoke", programs_dir)
    env[ENV_VERB] = verb_name or ""
    env[ENV_CANONICAL] = canonical if not verb_name else ""
    return _run_powershell(_PS_INVOKE, env, TIMEOUT_VERB_SEC)


# ---------------------------------------------------------------------------
# Public actions
# ---------------------------------------------------------------------------

def _unsupported_result() -> Dict[str, Any]:
    return {
        "ok": False,
        "supported": False,
        "pinned": False,
        "shortcut_path": "",
        "shortcut_exists": False,
        "message": "当前系统不是 Windows，无法将图标固定到开始屏幕。",
    }


def get_pin_status() -> Dict[str, Any]:
    """Report whether the Start Menu shortcut exists and is pinned."""
    if not is_supported():
        return _unsupported_result()
    programs = get_start_menu_programs_dir()
    if not programs:
        return {
            "ok": False,
            "supported": True,
            "pinned": False,
            "shortcut_path": "",
            "shortcut_exists": False,
            "message": "未找到当前用户的开始菜单目录（APPDATA 缺失）。",
        }
    ok, payload, err = _prepare("status", programs)
    shortcut_path = os.path.join(programs, SHORTCUT_FILE_NAME)
    if not ok:
        return {
            "ok": False,
            "supported": True,
            "pinned": False,
            "shortcut_path": shortcut_path,
            "shortcut_exists": os.path.exists(shortcut_path),
            "message": err or "读取开始菜单状态失败。",
        }
    exists = bool(payload.get("shortcut_exists"))
    verbs = _normalize_verbs(payload)
    pin_verb, unpin_verb = select_start_verbs(verbs)
    pinned = unpin_verb is not None
    if not exists:
        message = "尚未创建开始菜单启动图标。"
    elif pinned:
        message = "启动图标已固定到开始屏幕。"
    else:
        message = (
            "启动图标已在「开始菜单 → 所有应用」中，但尚未固定到开始屏幕；"
            "可点击「固定到开始屏幕」或手动右键该图标选择「固定到\"开始\"屏幕」。"
        )
    return {
        "ok": True,
        "supported": True,
        "pinned": pinned,
        "shortcut_path": shortcut_path,
        "shortcut_exists": exists,
        "pin_verb": pin_verb or "",
        "unpin_verb": unpin_verb or "",
        "verbs": verbs,
        "message": message,
    }


def pin_launch_icon() -> Dict[str, Any]:
    """
    Create the Start Menu shortcut and best-effort pin it to the Start screen.

    Never raises; the returned dict always carries ``ok`` / ``pinned`` /
    ``shortcut_path`` / ``message`` so the UI can render an honest state.
    """
    if not is_supported():
        return _unsupported_result()
    programs = get_start_menu_programs_dir()
    if not programs:
        return {
            "ok": False,
            "supported": True,
            "pinned": False,
            "shortcut_path": "",
            "shortcut_exists": False,
            "message": "未找到当前用户的开始菜单目录（APPDATA 缺失）。",
        }
    shortcut_path = os.path.join(programs, SHORTCUT_FILE_NAME)
    target = resolve_launch_target()

    ok, payload, err = _prepare("pin", programs, target)
    if not ok or not payload.get("shortcut_exists"):
        return {
            "ok": False,
            "supported": True,
            "pinned": False,
            "shortcut_path": shortcut_path,
            "shortcut_exists": bool(payload.get("shortcut_exists")),
            "target": target,
            "message": err or "创建开始菜单快捷方式失败。",
        }

    verbs = _normalize_verbs(payload)
    pin_verb, unpin_verb = select_start_verbs(verbs)
    if unpin_verb and not pin_verb:
        return {
            "ok": True,
            "supported": True,
            "pinned": True,
            "already_pinned": True,
            "shortcut_path": shortcut_path,
            "shortcut_exists": True,
            "target": target,
            "message": "启动图标已固定在开始屏幕（无需重复固定）。",
        }
    if not pin_verb:
        return {
            "ok": True,
            "supported": True,
            "pinned": False,
            "shortcut_path": shortcut_path,
            "shortcut_exists": True,
            "target": target,
            "verbs": verbs,
            "message": (
                "已在「开始菜单 → 所有应用」创建启动图标，但系统未提供「固定到开始屏幕」动词"
                "（可能被策略或第三方开始菜单接管）。请打开开始菜单，右键 Steam AutoFlip "
                "选择「固定到\"开始\"屏幕」。"
            ),
        }

    invoked_ok, _inv_payload, inv_err = _invoke_verb(
        programs, pin_verb, CANONICAL_PIN_VERBS[0]
    )
    if not invoked_ok:
        return {
            "ok": True,
            "supported": True,
            "pinned": False,
            "shortcut_path": shortcut_path,
            "shortcut_exists": True,
            "target": target,
            "verbs": verbs,
            "message": (
                "已创建开始菜单启动图标，但自动固定被系统拒绝（%s）。"
                "请打开开始菜单，右键 Steam AutoFlip 选择「固定到\"开始\"屏幕」。"
                % (inv_err or "未知错误")
            ),
        }

    # Verify by re-enumerating the verbs: once pinned, the item exposes the
    # "从开始屏幕取消固定 / Unpin from Start" verb instead of the pin verb.
    verify = get_pin_status()
    pinned = bool(verify.get("pinned"))
    return {
        "ok": True,
        "supported": True,
        "pinned": pinned,
        "shortcut_path": shortcut_path,
        "shortcut_exists": True,
        "target": target,
        "verbs": verbs,
        "message": (
            "已成功将启动图标固定到开始屏幕。"
            if pinned
            else "已创建开始菜单启动图标并已发出固定指令，但系统未确认固定状态；"
            "若开始屏幕未出现图标，请右键该图标选择「固定到\"开始\"屏幕」。"
        ),
    }


def unpin_launch_icon() -> Dict[str, Any]:
    """
    Best-effort unpin from the Start screen.

    The Start Menu shortcut itself is intentionally **kept** (nothing is
    deleted); only the Start screen pin is removed.
    """
    if not is_supported():
        return _unsupported_result()
    programs = get_start_menu_programs_dir()
    if not programs:
        return {
            "ok": False,
            "supported": True,
            "pinned": False,
            "shortcut_path": "",
            "shortcut_exists": False,
            "message": "未找到当前用户的开始菜单目录（APPDATA 缺失）。",
        }
    shortcut_path = os.path.join(programs, SHORTCUT_FILE_NAME)
    ok, payload, err = _prepare("status", programs)
    if not ok:
        return {
            "ok": False,
            "supported": True,
            "pinned": False,
            "shortcut_path": shortcut_path,
            "shortcut_exists": os.path.exists(shortcut_path),
            "message": err or "读取开始菜单状态失败。",
        }
    if not payload.get("shortcut_exists"):
        return {
            "ok": True,
            "supported": True,
            "pinned": False,
            "shortcut_path": shortcut_path,
            "shortcut_exists": False,
            "message": "尚未创建开始菜单启动图标，无需取消固定。",
        }
    verbs = _normalize_verbs(payload)
    pin_verb, unpin_verb = select_start_verbs(verbs)
    if not unpin_verb:
        return {
            "ok": True,
            "supported": True,
            "pinned": False,
            "shortcut_path": shortcut_path,
            "shortcut_exists": True,
            "verbs": verbs,
            "message": "启动图标当前未固定在开始屏幕（开始菜单快捷方式保留）。",
        }
    invoked_ok, _inv_payload, inv_err = _invoke_verb(
        programs, unpin_verb, CANONICAL_UNPIN_VERBS[0]
    )
    if not invoked_ok:
        return {
            "ok": False,
            "supported": True,
            "pinned": True,
            "shortcut_path": shortcut_path,
            "shortcut_exists": True,
            "verbs": verbs,
            "message": "自动取消固定被系统拒绝（%s）。请在开始屏幕右键图标选择「从\"开始\"屏幕取消固定」。"
            % (inv_err or "未知错误"),
        }
    verify = get_pin_status()
    if not verify.get("ok"):
        return {
            "ok": False,
            "supported": True,
            "pinned": True,
            "shortcut_path": shortcut_path,
            "shortcut_exists": True,
            "verbs": verbs,
            "message": "已发出取消固定指令，但复核状态失败（%s）。请在开始屏幕确认。"
            % (verify.get("message") or "未知错误"),
        }
    still_pinned = bool(verify.get("pinned"))
    return {
        "ok": not still_pinned,
        "supported": True,
        "pinned": still_pinned,
        "shortcut_path": shortcut_path,
        "shortcut_exists": True,
        "verbs": verify.get("verbs") or verbs,
        "message": (
            "已取消开始屏幕固定（开始菜单快捷方式保留）。"
            if not still_pinned
            else "已发出取消固定指令，但系统仍显示为已固定；请在开始屏幕手动右键取消固定。"
        ),
    }


__all__ = [
    "SHORTCUT_BASENAME",
    "SHORTCUT_FILE_NAME",
    "SHORTCUT_DESCRIPTION",
    "is_supported",
    "resolve_icon_path",
    "resolve_launch_target",
    "get_start_menu_programs_dir",
    "get_shortcut_path",
    "clean_verb_name",
    "classify_start_verb",
    "select_start_verbs",
    "build_powershell_command",
    "pin_launch_icon",
    "unpin_launch_icon",
    "get_pin_status",
]
