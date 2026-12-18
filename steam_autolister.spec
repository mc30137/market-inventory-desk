# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build spec for SteamAutoLister.exe (windowed, no console).

Build with:
    python -m PyInstaller --clean --noconfirm steam_autolister.spec
or simply run build_exe.bat
"""

import os
import sys

block_cipher = None

# Absolute project root so the spec works no matter where PyInstaller is invoked.
# PyInstaller injects SPECPATH = directory containing this .spec file.
PROJECT_ROOT = os.path.abspath(SPECPATH) if 'SPECPATH' in globals() else os.path.abspath(os.getcwd())

a = Analysis(
    [os.path.join(PROJECT_ROOT, 'steam_autolister_gui.py')],
    pathex=[PROJECT_ROOT],
    binaries=[],
    datas=[
        (os.path.join(PROJECT_ROOT, 'ui', 'apple_stocks_ui.html'), 'ui'),
        (os.path.join(PROJECT_ROOT, 'assets', 'app_icon.ico'), 'assets'),
        (os.path.join(PROJECT_ROOT, 'assets', 'app_icon.png'), 'assets'),
    ],
    hiddenimports=[
        'src.models',
        'src.pricing',
        'src.storage',
        'src.steam_client',
        'src.buff_sync',
        'src.cdp_auto_auth',
        'src.listing_patrol_mixin',
        'src.batch_sell_flow',
        'src.batch_relist_flow',
        'src.inventory_sync_flow',
        'src.apple_server',
        'src.start_menu',
        'src.tk_legacy_gui',
        'tkinter',
        'tkinter.ttk',
        'tkinter.messagebox',
        'tkinter.simpledialog',
        'tkinter.font',
        'tkinter.constants',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'matplotlib',
        'numpy',
        'pandas',
        'scipy',
        'PIL',
        'PyQt5',
        'PySide6',
        'pytest',
        'unittest',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='SteamAutoLister',
    icon=os.path.join(PROJECT_ROOT, 'assets', 'app_icon.ico'),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
