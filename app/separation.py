"""Розділення голосу і музики (рушій UVR: audio-separator).

Працює в окремому середовищі Python, яке програма один раз розгортає в
%LOCALAPPDATA%\\VideoCutter\\gpu_env: вбудований Python 3.12 + PyTorch (CUDA 12.8
для RTX 50xx, або CPU-версія) + audio-separator. Так основний інсталятор
лишається маленьким, а PyTorch з CUDA (~3 ГБ) завантажується лише за потреби.
"""
import json
import os
import subprocess
import urllib.request
import zipfile
from pathlib import Path

import core

PY_URL = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip"
GETPIP_URL = "https://bootstrap.pypa.io/get-pip.py"
TORCH_INDEX = {"cuda": "https://download.pytorch.org/whl/cu128", "cpu": "https://download.pytorch.org/whl/cpu"}
SEP_MODELS = {
    "Якісно (Roformer)": "model_bs_roformer_ep_317_sdr_12.9755.ckpt",
    "Швидко (MDX-Net)": "UVR-MDX-NET-Inst_HQ_3.onnx",
}
ENV_VERSION = "2"  # змінити, щоб примусово перевстановити середовище

RUNNER = r'''
import json, os, sys, shutil, glob
job = json.load(open(sys.argv[1], encoding="utf-8"))
import torch
print("DEVICE", "cuda" if torch.cuda.is_available() else "cpu",
      torch.cuda.get_device_name(0) if torch.cuda.is_available() else "", flush=True)
from audio_separator.separator import Separator
tmp = job["tmp_dir"]
os.makedirs(tmp, exist_ok=True)
sep = Separator(output_dir=tmp, output_format="WAV", model_file_dir=job["model_dir"])
sep.load_model(model_filename=job["model"])
n = len(job["items"])
for i, it in enumerate(job["items"], 1):
    outs = sep.separate(it["input"])
    for o in outs:
        p = o if os.path.isabs(o) else os.path.join(tmp, o)
        low = os.path.basename(p).lower()
        if "(vocals)" in low:
            shutil.move(p, it["vocals"])
        elif "(instrumental)" in low:
            shutil.move(p, it["instrumental"])
        else:
            os.remove(p)
    print("PROGRESS", i, n, flush=True)
print("DONE", flush=True)
'''


def env_dir() -> Path:
    return core.data_dir() / "gpu_env"


def python_exe() -> Path:
    return env_dir() / "python.exe"


def is_ready() -> bool:
    m = env_dir() / "ready.txt"
    return m.exists() and m.read_text(encoding="utf-8").strip().startswith(ENV_VERSION)


def _download(url, dest: Path, log, progress, job, label):
    with urllib.request.urlopen(url, timeout=60) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            job.check()
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total:
                progress(done / total)


def _run_logged(cmd, log, job, progress=None, cwd=None):
    """Запуск з виводом важливих рядків pip у журнал."""
    job.check()
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    job.proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=core.NO_WINDOW, env=env)
    tail = []
    for raw in job.proc.stdout:
        line = raw.decode("utf-8", "ignore").rstrip()
        tail = (tail + [line])[-40:]
        if line.startswith(("Collecting torch", "Downloading torch", "Successfully installed",
                            "Collecting audio-separator", "DEVICE", "ERROR")):
            log("  " + line[:160])
        if progress and line.startswith("PROGRESS"):
            try:
                _, i, n = line.split()
                progress(int(i) / int(n))
            except ValueError:
                pass
    rc = job.proc.wait()
    job.proc = None
    job.check()
    if rc != 0:
        raise RuntimeError("\n".join(tail[-12:]))
    return tail


def setup(log, progress, job: core.Job, variant=None):
    """Розгортає середовище один раз. variant: 'cuda' | 'cpu' | None (авто)."""
    if is_ready():
        return
    if variant is None:
        variant = "cuda" if core._cuda_available() else "cpu"
    d = env_dir()
    if d.exists():
        import shutil
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    size = "~3 ГБ" if variant == "cuda" else "~1 ГБ"
    log(f"Прибирання голосу: один раз встановлюю рушій UVR ({'відеокарта' if variant == 'cuda' else 'процесор'}, {size}). "
        f"Це займе 5–15 хвилин…")

    zp = d / "python.zip"
    _download(PY_URL, zp, log, lambda f: progress(f * 0.05), job, "python")
    with zipfile.ZipFile(zp) as z:
        z.extractall(d)
    zp.unlink()
    for pth in d.glob("python3*._pth"):
        txt = pth.read_text(encoding="utf-8").replace("#import site", "import site")
        if "Lib\\site-packages" not in txt:
            txt += "\nLib\\site-packages\n"
        pth.write_text(txt, encoding="utf-8")
    gp = d / "get-pip.py"
    _download(GETPIP_URL, gp, log, lambda f: None, job, "pip")
    py = str(python_exe())
    _run_logged([py, str(gp), "--no-warn-script-location"], log, job, cwd=str(d))
    progress(0.1)

    log("  Встановлюю PyTorch…")
    _run_logged([py, "-m", "pip", "install", "--no-warn-script-location", "torch", "torchvision",
                 "--index-url", TORCH_INDEX[variant]], log, job, cwd=str(d))
    # фіксуємо версії, щоб audio-separator не замінив CUDA-версію torch на звичайну з PyPI
    ver = subprocess.run([py, "-c", "import torch, torchvision; print(torch.__version__); print(torchvision.__version__)"],
                         capture_output=True, cwd=str(d), creationflags=core.NO_WINDOW).stdout.decode().split()
    torch_ver = ver[0] if ver else ""
    cons = d / "constraints.txt"
    cons.write_text(f"torch=={ver[0]}\ntorchvision=={ver[1]}\n" if len(ver) >= 2 else "", encoding="utf-8")
    log(f"  PyTorch {torch_ver}")
    progress(0.7)
    log("  Встановлюю audio-separator…")
    extra = "gpu" if variant == "cuda" else "cpu"
    try:
        _run_logged([py, "-m", "pip", "install", "--no-warn-script-location", "--prefer-binary",
                     "-c", str(cons), f"audio-separator[{extra}]"], log, job, cwd=str(d))
    except RuntimeError as e:
        # запасний шлях: без пакетів, що потребують компіляції (diffq потрібен лише для Demucs)
        log("  Повторюю встановлення без необов'язкових пакетів…")
        _run_logged([py, "-m", "pip", "install", "--no-warn-script-location", "--no-deps", "audio-separator"],
                    log, job, cwd=str(d))
        deps = ["requests", "numpy", "scipy", "librosa", "samplerate", "six", "tqdm", "pydub", "onnx",
                "onnx2torch", "einops", "julius", "ml_collections", "resampy", "beartype",
                "rotary-embedding-torch", "soundfile", "pyyaml", "packaging",
                "onnxruntime-gpu" if variant == "cuda" else "onnxruntime"]
        _run_logged([py, "-m", "pip", "install", "--no-warn-script-location", "--prefer-binary",
                     "-c", str(cons)] + deps, log, job, cwd=str(d))
    # дотягуємо модулі, яких бракує після встановлення (напр. audioread у нових librosa)
    _run_logged([py, "-m", "pip", "install", "--no-warn-script-location", "--prefer-binary",
                 "-c", str(cons), "audioread"],
                log, job, cwd=str(d))
    _fix_missing_modules(py, log, job, d)
    after = subprocess.run([py, "-c", "import torch; print(torch.__version__, torch.cuda.is_available())"],
                           capture_output=True, cwd=str(d), creationflags=core.NO_WINDOW).stdout.decode().strip()
    log(f"  Перевірка: torch {after}")
    if torch_ver and not after.startswith(torch_ver):
        raise RuntimeError(f"torch замінено ({torch_ver} → {after})")
    (d / "runner.py").write_text(RUNNER, encoding="utf-8")
    (d / "ready.txt").write_text(f"{ENV_VERSION} {variant}", encoding="utf-8")
    progress(1.0)
    log("  Рушій UVR встановлено.")


PIP_NAMES = {"yaml": "pyyaml", "sklearn": "scikit-learn", "ml_collections": "ml_collections",
             "soundfile": "soundfile", "samplerate": "samplerate"}


def _fix_missing_modules(py, log, job, d):
    """Імпортує audio_separator; якщо бракує модуля — доставляє його (до 6 спроб)."""
    import re
    check = ("import audio_separator.separator, audio_separator.separator.architectures.mdx_separator, "
             "audio_separator.separator.architectures.mdxc_separator")
    for _ in range(6):
        r = subprocess.run([py, "-c", check], capture_output=True, cwd=str(d), creationflags=core.NO_WINDOW)
        err = r.stderr.decode("utf-8", "ignore")
        if r.returncode == 0:
            return
        m = re.search(r"No module named '([\w\.]+)'", err)
        if not m:
            raise RuntimeError(err[-800:])
        mod = m.group(1).split(".")[0]
        pkg = PIP_NAMES.get(mod, mod.replace("_", "-"))
        log(f"  Доставляю модуль {pkg}…")
        _run_logged([py, "-m", "pip", "install", "--no-warn-script-location", "--prefer-binary",
                     "-c", str(d / "constraints.txt"), pkg], log, job, cwd=str(d))
    raise RuntimeError("Не вдалося підготувати audio-separator")


def separate(items, model_label, log, progress, job: core.Job):
    """items: [{'input':wav, 'vocals':path, 'instrumental':path}]."""
    setup(log, lambda f: progress(f * 0.5), job)
    d = env_dir()
    runner = d / "runner.py"
    runner.write_text(RUNNER, encoding="utf-8")
    jfile = d / "job.json"
    jfile.write_text(json.dumps({
        "model": SEP_MODELS.get(model_label, list(SEP_MODELS.values())[0]),
        "model_dir": str(core.data_dir() / "uvr_models"),
        "tmp_dir": str(d / "tmp"),
        "items": [{k: str(v) for k, v in it.items()} for it in items],
    }, ensure_ascii=False), encoding="utf-8")
    log("Розділяю голос і музику…")
    _run_logged([str(python_exe()), str(runner), str(jfile)], log, job,
                progress=lambda f: progress(0.5 + f * 0.5), cwd=str(d))
