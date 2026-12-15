"""Модулі ШІ в окремому середовищі gpu_env: встановлення і запуск ai_worker.py."""
import json
import os
import subprocess
import sys
from pathlib import Path

import core
import separation

EXTRAS_VERSION = "1"

MALE_VOICES = ["Ryan", "Aiden", "Uncle_Fu", "Eric", "Dylan"]
FEMALE_VOICES = ["Serena", "Vivian", "Ono_Anna", "Sohee"]
TTS_INSTRUCT = "Speak naturally and expressively, like a professional voice actor dubbing a drama."
EMOTION_INSTRUCT = {
    "neutral": "Speak naturally in a calm conversational tone, like a voice actor dubbing a drama.",
    "angry": "Speak angrily, tense and sharp, with irritation in the voice.",
    "shouting": "Shout loudly with intense emotion.",
    "whisper": "Whisper softly and secretively.",
    "sad": "Speak sadly, quietly, with a heavy heart.",
    "crying": "Speak while crying, with a trembling, broken voice.",
    "happy": "Speak happily and warmly, with a smile in the voice.",
    "laughing": "Speak with laughter in the voice, amused.",
    "tender": "Speak tenderly and lovingly, soft and warm.",
    "scared": "Speak fearfully, anxious and shaky.",
    "surprised": "Speak with surprise and astonishment.",
    "cold": "Speak coldly and arrogantly, detached and dismissive.",
    "excited": "Speak excitedly and energetically.",
    "pleading": "Speak pleadingly, begging, with desperation.",
}
FASTER = " Speak at a brisk, slightly faster pace."


def instruct(emotion, fast=False):
    return EMOTION_INSTRUCT.get(emotion or "neutral", EMOTION_INSTRUCT["neutral"]) + (FASTER if fast else "")


def worker_path() -> Path:
    cands = [Path(getattr(sys, "_MEIPASS", "")) / "ai_worker.py", core.app_dir() / "_internal" / "ai_worker.py",
             core.app_dir() / "ai_worker.py", Path(__file__).resolve().with_name("ai_worker.py")]
    for c in cands:
        if c.is_file():
            return c
    raise RuntimeError("ai_worker.py не знайдено")


def local_worker() -> Path:
    """Копія воркера в gpu_env: запуск з папки програми підхопив би її бібліотеки (tokenizers, numpy…)."""
    import shutil
    dst = separation.env_dir() / "ai_worker.py"
    shutil.copyfile(worker_path(), dst)
    return dst


def _variant():
    try:
        return (separation.env_dir() / "ready.txt").read_text(encoding="utf-8").split()[1]
    except (OSError, IndexError):
        return "cpu"


def extras_ready() -> bool:
    m = separation.env_dir() / "extras.txt"
    return m.exists() and m.read_text(encoding="utf-8").strip() == EXTRAS_VERSION


def ensure(log, progress, job: core.Job):
    """Середовище UVR + модулі для голосів, тексту, озвучки, субтитрів."""
    separation.setup(log, lambda f: progress(f * 0.6), job)
    if extras_ready():
        return
    d = separation.env_dir()
    py = str(separation.python_exe())
    variant = _variant()
    cons = d / "constraints.txt"
    log("Один раз встановлюю модулі ШІ (голоси, текст, озвучка, субтитри), ~1–2 ГБ…")
    pip = [py, "-m", "pip", "install", "--no-warn-script-location", "--prefer-binary", "-c", str(cons)]
    run = lambda args: separation._run_logged(pip + args, log, job, cwd=str(d))  # noqa
    # torchaudio тієї ж збірки, що й torch (CUDA)
    run(["torchaudio", "--index-url", separation.TORCH_INDEX[variant]])
    ta = subprocess.run([py, "-c", "import torchaudio; print(torchaudio.__version__)"], capture_output=True,
                        cwd=str(d), creationflags=core.NO_WINDOW).stdout.decode().strip()
    if ta and "torchaudio" not in cons.read_text(encoding="utf-8"):
        with open(cons, "a", encoding="utf-8") as f:
            f.write(f"torchaudio=={ta}\n")
    progress(0.7)
    # qwen-tts без gradio/onnxruntime (onnxruntime-gpu вже є від UVR — не перезаписувати)
    run(["--no-deps", "qwen-tts", "rapidocr-onnxruntime"])
    deps = ["transformers==4.57.3", "tokenizers>=0.22.0,<=0.23.0", "accelerate==1.12.0", "librosa", "soundfile", "sox", "einops",
            "speechbrain", "scikit-learn", "huggingface_hub", "sentencepiece", "safetensors",
            "pyclipper", "shapely", "opencv-python-headless", "pillow", "pyyaml", "six"]
    if variant == "cuda":
        deps.append("bitsandbytes")
    run(deps)
    progress(0.9)
    local_worker()
    chk = subprocess.run([py, "-c", "import sys; sys.path.append(r'" + str(d) + "'); "
                                    "import torch, torchaudio, sklearn, transformers, qwen_tts, cv2, rapidocr_onnxruntime; "
                                    "import ai_worker; ai_worker.patch_speechbrain(); "
                                    "from speechbrain.inference.speaker import EncoderClassifier; "
                                    "print(torch.__version__, torch.cuda.is_available())"],
                         capture_output=True, cwd=str(d), creationflags=core.NO_WINDOW,
                         env=dict(os.environ, PYTHONNOUSERSITE="1"))
    if chk.returncode != 0:
        raise RuntimeError("Модулі ШІ: " + chk.stderr.decode("utf-8", "ignore")[-800:])
    log("  Перевірка: torch " + chk.stdout.decode().strip())
    (d / "extras.txt").write_text(EXTRAS_VERSION, encoding="utf-8")
    progress(1.0)


def run(cmd, payload: dict, log, progress, job: core.Job) -> dict:
    d = separation.env_dir()
    jf = d / f"job_{cmd}.json"
    rf = d / f"result_{cmd}.json"
    rf.unlink(missing_ok=True)
    payload = dict(payload, result=str(rf), model_dir=str(core.data_dir() / "ai_models"))
    jf.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    env = dict(os.environ)
    env.update({"PYTHONUTF8": "1", "PYTHONNOUSERSITE": "1", "HF_HOME": str(core.data_dir() / "hf"),
                "HF_HUB_DISABLE_SYMLINKS_WARNING": "1", "TOKENIZERS_PARALLELISM": "false",
                "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True"})
    job.check()
    job.proc = subprocess.Popen([str(separation.python_exe()), str(local_worker()), cmd, str(jf)], cwd=str(d),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                creationflags=core.NO_WINDOW, env=env)
    tail = []
    for raw in job.proc.stdout:
        line = raw.decode("utf-8", "ignore").rstrip()
        tail = (tail + [line])[-30:]
        if line.startswith("LOG "):
            log("  " + line[4:])
        elif line.startswith("PROGRESS"):
            try:
                _, i, n = line.split()
                progress(min(1.0, int(i) / int(n)))
            except ValueError:
                pass
    rc = job.proc.wait()
    job.proc = None
    job.check()
    if rc != 0 or not rf.exists():
        err = [t for t in tail if t and not t.startswith(("PROGRESS", "LOG "))]
        raise RuntimeError("\n".join(err[-10:]) or f"код {rc}")
    return json.loads(rf.read_text(encoding="utf-8"))
