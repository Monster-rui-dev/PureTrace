# -*- mode: python ; coding: utf-8 -*-
"""净痕 Studio · PureTrace v2.0.0 目录版（精简去冗余）"""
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
    "bottle",
]

for src, dst in collect_data_files("webview"):
    low = src.replace("\\", "/").lower()
    if any(skip in low for skip in (
        "pywebview-android.jar", "/android/", "/win-x86/", "/win-arm64/",
        "/cocoa", "/gtk", "/qt", "/cef",
    )):
        continue
    datas.append((src, dst))

for src, dst in collect_dynamic_libs("webview"):
    low = src.replace("\\", "/").lower()
    if any(skip in low for skip in ("/win-x86/", "/win-arm64/", "android")):
        continue
    binaries.append((src, dst))

for sub in collect_submodules("webview"):
    if any(skip in sub for skip in ("android", "cocoa", "gtk", "qt", "cef", "mshtml", "__pyinstaller")):
        continue
    hiddenimports.append(sub)

EXCLUDES = [
    "tkinter", "_tkinter", "unittest", "pdb", "doctest", "pydoc", "pydoc_data",
    "setuptools", "pkg_resources", "PyInstaller", "pefile", "altgraph",
    "xmlrpc", "ftplib", "test", "lib2to3", "venv",
    "ensurepip", "pip", "wheel", "curses",
    "PIL.ImageQt", "PIL.ImageTk", "PIL.AvifImagePlugin",
]

a = Analysis(
    ["gui.py"],
    pathex=["."],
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

_DROP_BIN_SUBSTR = ("_avif", "win-x86", "win-arm64", "libavif")
_DROP_DATA_SUBSTR = (
    "python.runtime.xml", "pywebview-android.jar", "win-x86", "win-arm64",
    "lorem ipsum.txt",
)
a.binaries = [
    b for b in a.binaries
    if not any(s in b[0].replace("\\", "/").lower() for s in _DROP_BIN_SUBSTR)
]
a.datas = [
    d for d in a.datas
    if not any(s in d[0].replace("\\", "/").lower() for s in _DROP_DATA_SUBSTR)
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PureTrace",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version="version_info.txt",
    icon=["icon.ico"],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="PureTrace",
)
