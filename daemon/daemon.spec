# PyInstaller onefile spec for the Windows daemon (ANF-100).
# Build: pyinstaller daemon.spec  (run on windows-latest in CI)
# -*- mode: python ; coding: utf-8 -*-

block_cipher = None

a = Analysis(
    ["daemon/main.py"],
    pathex=["."],
    binaries=[],
    datas=[("VERSION", ".")],
    hiddenimports=["uvicorn", "fastapi", "psutil", "httpx", "sounddevice", "_sounddevice", "numpy", "numpy.core", "numpy.fft", "numpy.linalg"],
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    cipher=block_cipher,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="lan-playlist-daemon",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
)
