#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-click build pipeline for SteamAutoLister.exe.

Why this exists
---------------
The GUI is pure standard library, but it *does* need ``tkinter``. On machines
where the interpreter first on ``PATH`` is a stripped Python (e.g. the embeddable
build shipped with some toolchains), ``python -m PyInstaller`` fails with
``No module named tkinter``. This script therefore:

1. scans a list of candidate interpreters and picks the first one that can
   ``import tkinter`` **and** has PyInstaller available (installing it if needed);
2. runs the headless valuation self-test with that interpreter (build aborts on
   failure);
3. invokes PyInstaller on ``steam_autolister.spec`` to produce
   ``dist/SteamAutoLister.exe``;
4. sanity-checks the produced executable.

Usage:
    python build_exe.py            # full pipeline
    python build_exe.py --check    # only report which interpreter would be used
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys

PROJECT_ROOT = os.path.abspath(os.path.dirname(os.path.abspath(__file__)))
SPEC_FILE = os.path.join(PROJECT_ROOT, "steam_autolister.spec")
GUI_FILE = os.path.join(PROJECT_ROOT, "steam_autolister_gui.py")
DIST_EXE = os.path.join(PROJECT_ROOT, "dist", "SteamAutoLister.exe")

# Candidate interpreters, most specific first.
_LOCAL_PYTHON_ROOT = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), "Programs", "Python"
)
CANDIDATES = [
    sys.executable,
    "python",
    "python3",
    "py",
] + (
    [
        os.path.join(_LOCAL_PYTHON_ROOT, ver, "python.exe")
        for ver in ("Python312", "Python311", "Python310", "Python39", "Python38")
    ]
    if os.environ.get("LOCALAPPDATA")
    else []
) + [
    r"C:\Python38\python.exe",
    r"C:\Python311\python.exe",
    r"C:\Python312\python.exe",
    r"C:\Program Files\Python311\python.exe",
]


def _run(cmd, **kwargs):
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


def _has_tkinter(exe: str) -> bool:
    try:
        r = _run([exe, "-c", "import tkinter; print(tkinter.TkVersion)"])
    except OSError:
        return False
    return r.returncode == 0


def _version(exe: str) -> str:
    r = _run([exe, "-c", "import sys; print(sys.version.split()[0])"])
    return r.stdout.strip() if r.returncode == 0 else "?"


def find_interpreter() -> str:
    seen = set()
    for cand in CANDIDATES:
        exe = cand if os.path.isabs(cand) else shutil.which(cand)
        if not exe:
            continue
        exe = os.path.abspath(exe)
        if exe.lower() in seen or not os.path.exists(exe):
            continue
        seen.add(exe.lower())
        if _has_tkinter(exe):
            return exe
    raise SystemExit(
        "[!] 找不到带 tkinter 的 Python 解释器。\n"
        "    请安装官方 CPython（勾选 tcl/tk and IDLE），或手工指定：\n"
        "    python build_exe.py --python C:\\path\\to\\python.exe"
    )


def ensure_pyinstaller(exe: str) -> None:
    r = _run([exe, "-m", "PyInstaller", "--version"])
    if r.returncode == 0:
        print(f"[*] PyInstaller {r.stdout.strip()} 已就绪")
        return
    print("[*] 未检测到 PyInstaller，正在安装（清华镜像）...")
    subprocess.run(
        [exe, "-m", "pip", "install", "pyinstaller", "-i",
         "https://pypi.tuna.tsinghua.edu.cn/simple"],
        check=True,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", help="显式指定带 tkinter 的 Python 解释器")
    ap.add_argument("--check", action="store_true", help="仅检测环境，不打包")
    ap.add_argument("--skip-test", action="store_true", help="跳过打包前自检")
    args = ap.parse_args()

    exe = os.path.abspath(args.python) if args.python else find_interpreter()
    if not _has_tkinter(exe):
        raise SystemExit(f"[!] 指定解释器缺少 tkinter: {exe}")
    print(f"[1/4] 使用解释器: {exe}  (Python {_version(exe)})")
    if args.check:
        return 0

    if not args.skip_test:
        print("[2/4] 运行无头自检 (--headless-self-test)...")
        r = subprocess.run([exe, GUI_FILE, "--headless-self-test"], cwd=PROJECT_ROOT)
        if r.returncode != 0:
            print("[!] 自检失败，已中止打包。")
            return 1
    else:
        print("[2/4] 已跳过自检")

    ensure_pyinstaller(exe)

    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/IM", "SteamAutoLister.exe"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    print("[3/4] 编译 SteamAutoLister.exe ...")
    r = subprocess.run(
        [exe, "-m", "PyInstaller", "--clean", "--noconfirm", SPEC_FILE],
        cwd=PROJECT_ROOT,
    )
    if r.returncode != 0:
        print("[!] PyInstaller 编译失败。")
        return 1

    print("[4/4] 校验产物 ...")
    if not os.path.exists(DIST_EXE):
        print(f"[!] 未找到产物: {DIST_EXE}")
        return 1
    size_mb = os.path.getsize(DIST_EXE) / (1024 * 1024)
    print(f"[OK] 打包完成: {DIST_EXE}  ({size_mb:.2f} MB)")
    print("     双击即可启动；同级目录会自动生成 config.json / excluded_items.json /"
          " item_nameid_cache.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
