# -*- mode: python ; coding: utf-8 -*-

import glob
import os
import site
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules

# Explicitly expand files for PyInstaller datas to guarantee Windows path resolution
datas = [
    ('icon.ico', '.'),
    ('settings.json', '.'),
]

for f in glob.glob('ffmpeg_engine/bin/*', recursive=True):
    if os.path.isfile(f):
        datas.append((f, 'ffmpeg_engine/bin'))

for f in glob.glob('ffmpeg_engine/presets/*', recursive=True):
    if os.path.isfile(f):
        datas.append((f, 'ffmpeg_engine/presets'))

binaries = []
hiddenimports = [
    'PIL',
    'PIL.Image',
    'PIL.ImageDraw',
    'PIL.ImageFont',
    'PIL.ImageFilter',
    'PIL.ImageEnhance',
    'PIL.ImageOps',
    'pygame',
    'pygame.mixer',
    'yt_dlp',
    'curl_cffi',
    'gui',
    'gui.theme',
    'gui.icons',
    'gui.queue_cards',
    'gui.watermark_widget',
    'gui.online_trimmer_widget',
    'gui.viral_clipper_widget',
    'gui.cutter_widget',
    'gui.subtitle_widget',
    'gui.raselkhit_batch_view',
    'gui.bg_remover_widget',
    'gui.vocal_isolation_widget',
    'core',
    'core.watermark_renderer',
    'core.video_preview',
    'core.watermark_worker',
    'core.online_trimmer',
    'core.viral_clipper',
    'core.srt_extractor',
    'core.raselkhit_batch',
    'core._raselkhit_batch_prepare',
    'core.viral_export_worker',
    'core.worker',
    'core.downloader',
    'core.download_worker',
    'core.ai_worker',
    'google.genai',
    'pydantic',
    'dotenv',
    'httpx',
    'ffmpeg_engine',
    'ffmpeg_engine.engine',
    'utils',
    'utils.config',
    'utils.logger',
    'utils.validators',
]

# Collect customtkinter assets/themes/windows
ctk_datas, ctk_binaries, ctk_hidden = collect_all('customtkinter')
datas += ctk_datas
binaries += ctk_binaries
hiddenimports += ctk_hidden

# Collect tkinterdnd2 tkdnd native binaries and support files
dnd_datas, dnd_binaries, dnd_hidden = collect_all('tkinterdnd2')
datas += dnd_datas
binaries += dnd_binaries
hiddenimports += dnd_hidden

# Collect yt_dlp & google.genai submodules
hiddenimports += collect_submodules('yt_dlp')
hiddenimports += collect_submodules('google.genai')
hiddenimports += collect_submodules('pydantic')

# Collect faster-whisper, onnxruntime (Silero VAD), ctranslate2, tokenizers, and av
for _pkg in ('onnxruntime', 'faster_whisper', 'ctranslate2', 'tokenizers', 'av'):
    _pkg_datas, _pkg_bins, _pkg_hidden = collect_all(_pkg)
    datas += _pkg_datas
    binaries += _pkg_bins
    hiddenimports += _pkg_hidden

# Bundle core NVIDIA CUDA runtime DLLs (cuBLAS + cuDNN 9) into _internal/nvidia_bins
# so standalone .exe runs with CUDA GPU acceleration without external Python installs.
_core_cuda_dlls = {
    'cublas64_12.dll',
    'cublaslt64_12.dll',
    'cudnn64_9.dll',
    'cudnn_ops64_9.dll',
    'cudnn_graph64_9.dll',
}
_nv_site_roots = []
try:
    _nv_site_roots.extend(site.getsitepackages())
except Exception:
    pass
_nv_site_roots.append(os.path.join(sys.prefix, 'Lib', 'site-packages'))
_seen_nv_dlls = set()
for _sp in _nv_site_roots:
    _nv_root = os.path.join(_sp, 'nvidia')
    if not os.path.isdir(_nv_root):
        continue
    for _root, _dirs, _files in os.walk(_nv_root):
        if os.path.basename(_root).lower() == 'bin':
            for _fn in _files:
                _key = _fn.lower()
                if _key in _core_cuda_dlls and _key not in _seen_nv_dlls:
                    _seen_nv_dlls.add(_key)
                    datas.append((os.path.join(_root, _fn), 'nvidia_bins'))

a = Analysis(
    ['main.py'],
    pathex=['.'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'torch',
        'torchaudio',
        'scipy',
        'matplotlib',
        'gradio',
        'fastapi',
        'uvicorn',
        'tensorboard',
        'IPython',
        'notebook',
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='AudioMorph',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='icon.ico',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='AudioMorph',
)
