# -*- mode: python ; coding: utf-8 -*-
"""净痕 Studio · PureTrace v4.0.0 单文件独立版打包配置"""
import os
import sys

SPEC_DIR = os.path.abspath(SPECPATH)
VENDOR_DIR = os.path.abspath(os.path.join(SPEC_DIR, "..", "vendor_runtime"))
if os.path.isdir(VENDOR_DIR) and VENDOR_DIR not in sys.path:
    sys.path.insert(0, VENDOR_DIR)

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

datas = [
    ("static", "static"),
    ("samples/ai_sample.txt", "samples"),
    ("samples/ai_sample.cpp", "samples"),
    ("icon.ico", "."),
]
binaries = []
hiddenimports = [
    "webview",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "webview.platforms.win32",
    "clr",
    "pythonnet",
    "clr_loader",
    "bottle",
    "proxy_tools",
    "pypdf",
    "PIL.AvifImagePlugin",
]

for pkg in ("webview", "pythonnet", "clr_loader"):
    try:
        for src, dst in collect_data_files(pkg):
            low = src.replace("\\", "/").lower()
            if any(s in low for s in ("pywebview-android.jar", "/android/", "/cocoa", "/gtk", "/qt", "/cef")):
                continue
            datas.append((src, dst))
        for src, dst in collect_dynamic_libs(pkg):
            low = src.replace("\\", "/").lower()
            if any(s in low for s in ("/android/", "/cocoa", "/gtk", "/qt", "/cef")):
                continue
            binaries.append((src, dst))
    except Exception:
        pass

for pkg in ("webview", "clr_loader"):
    try:
        for sub in collect_submodules(pkg):
            if any(s in sub for s in ("android", "cocoa", "gtk", "qt", "cef", "mshtml", "__pyinstaller")):
                continue
            if sub not in hiddenimports:
                hiddenimports.append(sub)
    except Exception:
        pass

EXCLUDES = [
    "tkinter", "_tkinter", "unittest", "pdb", "doctest", "pydoc", "pydoc_data",
    "setuptools", "pkg_resources", "PyInstaller", "pefile", "altgraph",
    "xmlrpc", "ftplib", "test", "lib2to3", "venv",
    "ensurepip", "pip", "wheel", "curses",
    "PIL.ImageQt", "PIL.ImageTk",
    "cryptography", "OpenSSL", "psutil",
]

pathex = [SPEC_DIR] + ([VENDOR_DIR] if os.path.isdir(VENDOR_DIR) else [])

a = Analysis(
    ["gui.py"],
    pathex=pathex,
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=1,
)

_DROP_DATA_SUBSTR = ("python.runtime.xml", "pywebview-android.jar", "lorem ipsum.txt")
a.datas = [
    d for d in a.datas
    if not any(s in d[0].replace("\\", "/").lower() for s in _DROP_DATA_SUBSTR)
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="PureTrace",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version="version_info.txt",
    icon=["icon.ico"],
)
