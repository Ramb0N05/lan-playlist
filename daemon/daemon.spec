# PyInstaller onefile spec for the Windows daemon (ANF-100).
# Build: pyinstaller daemon.spec  (run on windows-latest in CI)
# -*- mode: python ; coding: utf-8 -*-

block_cipher = None

# D-524: librosa pulls in numba/llvmlite/scipy/soundfile/soxr/audioread/pooch - collect them
# whole (data files + submodules + binaries), otherwise the onefile exe misses them at runtime
from PyInstaller.utils.hooks import collect_all

_datas, _binaries, _hidden = [], [], [
    "uvicorn", "fastapi", "psutil", "httpx", "sounddevice", "_sounddevice",
    "numpy", "numpy.core", "numpy.fft", "numpy.linalg",
]
for _pkg in ("librosa", "numba", "llvmlite", "scipy", "soundfile", "soxr", "audioread", "pooch", "lazy_loader", "msgpack", "decorator"):
    try:
        _d, _b, _h = collect_all(_pkg)
        _datas += _d
        _binaries += _b
        _hidden += _h
    except Exception:
        pass

a = Analysis(
    ["daemon/main.py"],
    pathex=["."],
    binaries=_binaries,
    # PLG-ANF-013: ship the builtin detector plugins read-only; _load_builtin_detectors
    # resolves them at parents[2]/plugins/builtin inside the onefile exe
    datas=[("VERSION", "."), ("../plugins/builtin", "plugins/builtin")] + _datas,
    hiddenimports=_hidden,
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
