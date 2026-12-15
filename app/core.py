"""Логіка Video Cutter: завантаження, транскрипція, нарізка. Без GUI."""
import json
import os
import re
import shutil
import subprocess
import sys
import time

import numpy as np
from pathlib import Path

IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW

LANGS = {"Авто": None, "Українська": "uk", "Російська": "ru", "Англійська": "en"}
MODELS = {"Якісно (повільніше)": "large-v3-turbo", "Швидко": "small"}
QUALITIES = ["1080p", "720p", "Найкраща"]


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- шляхи

def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


def setup_env():
    """Додає вбудовані ffmpeg/deno у PATH і прибирає None-потоки віконного режиму."""
    for d in (app_dir() / "bin", app_dir() / "_internal" / "bin", app_dir()):
        if d.is_dir():
            os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
    log_path = data_dir() / "log.txt"
    if sys.stdout is None or sys.stderr is None:
        f = open(log_path, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = f
        if sys.stderr is None:
            sys.stderr = f
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    p = Path(base) / "VideoCutter"
    p.mkdir(parents=True, exist_ok=True)
    return p


def desktop_dir() -> Path:
    if IS_WIN:
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
            val, _ = winreg.QueryValueEx(key, "Desktop")
            p = Path(os.path.expandvars(val))
            if p.is_dir():
                return p
        except OSError:
            pass
    p = Path.home() / "Desktop"
    return p if p.is_dir() else Path.home()


def output_root() -> Path:
    p = desktop_dir() / "Нарізки"
    p.mkdir(parents=True, exist_ok=True)
    return p


def safe_name(s: str, maxlen: int = 70) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", s or "")
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    return (s[:maxlen].rstrip(". ") or "video")


def unique_dir(parent: Path, name: str) -> Path:
    p = parent / name
    i = 2
    while p.exists():
        p = parent / f"{name} ({i})"
        i += 1
    p.mkdir(parents=True)
    return p


def fmt_ts(sec: float, hours: bool = True) -> str:
    sec = max(0, int(round(sec)))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}" if hours or h else f"{m:02d}:{s:02d}"


# ---------------------------------------------------------------- процеси

class Job:
    """Спільний стан задачі: прапорець скасування і поточний процес."""

    def __init__(self):
        self.cancelled = False
        self.proc = None

    def cancel(self):
        self.cancelled = True
        p = self.proc
        if p and p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass

    def check(self):
        if self.cancelled:
            raise Cancelled()

    def run(self, cmd, cwd=None, on_progress=None, total=None):
        """Запускає ffmpeg; on_progress(частка) за -progress pipe:1."""
        self.check()
        self.proc = subprocess.Popen(
            cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        err_chunks = []
        import threading
        t = threading.Thread(target=lambda: err_chunks.append(self.proc.stderr.read()), daemon=True)
        t.start()
        for raw in self.proc.stdout:
            if on_progress and total:
                line = raw.decode("utf-8", "ignore").strip()
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    try:
                        us = int(line.split("=", 1)[1])
                        on_progress(min(1.0, us / 1e6 / total))
                    except ValueError:
                        pass
        rc = self.proc.wait()
        t.join(5)
        self.proc = None
        self.check()
        if rc != 0:
            err = b"".join(err_chunks).decode("utf-8", "ignore").strip()
            raise RuntimeError("ffmpeg: " + (err[-600:] or f"код {rc}"))


def ffprobe_info(path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height,r_frame_rate,avg_frame_rate",
         "-of", "json", str(path)],
        capture_output=True, creationflags=NO_WINDOW, check=True).stdout
    j = json.loads(out)
    info = {"duration": float(j["format"]["duration"]), "width": 0, "height": 0, "audio": False, "fps": 25.0}
    for s in j.get("streams", []):
        if s.get("codec_type") == "video" and not info["width"]:
            info["width"], info["height"] = s.get("width", 0), s.get("height", 0)
            for key in ("avg_frame_rate", "r_frame_rate"):
                try:
                    a, b = (s.get(key) or "0/0").split("/")
                    if float(b) > 0 and 5 < float(a) / float(b) < 121:
                        info["fps"] = float(a) / float(b)
                        break
                except ValueError:
                    pass
        if s.get("codec_type") == "audio":
            info["audio"] = True
    return info


# ---------------------------------------------------------------- завантаження

class _YtLogger:
    def __init__(self, log):
        self.log = log

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        if "JavaScript runtime" not in msg:
            self.log("Попередження: " + msg)

    def error(self, msg):
        self.log(msg)


def fetch_info(url, log):
    import yt_dlp
    with yt_dlp.YoutubeDL({"quiet": True, "noplaylist": True, "logger": _YtLogger(log)}) as ydl:
        return ydl.extract_info(url, download=False)


def download(url, folder: Path, quality, log, progress, job: Job) -> Path:
    import yt_dlp
    if quality == "Найкраща":
        sort = ["res", "vcodec:h264", "acodec:m4a"]
    else:
        sort = ["vcodec:h264", f"res:{quality.rstrip('p')}", "acodec:m4a"]

    def hook(d):
        if job.cancelled:
            raise Cancelled()
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                progress(d.get("downloaded_bytes", 0) / total)

    opts = {
        "format": "bv*+ba/b",
        "format_sort": sort,
        "merge_output_format": "mp4",
        "outtmpl": str(folder / "оригінал.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "noprogress": True,
        "progress_hooks": [hook],
        "logger": _YtLogger(log),
        "windowsfilenames": True,
        "retries": 10,
        "fragment_retries": 10,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Cancelled:
        raise
    except Exception:
        job.check()
        raise
    reqs = info.get("requested_downloads") or []
    if reqs and reqs[0].get("filepath") and Path(reqs[0]["filepath"]).exists():
        return Path(reqs[0]["filepath"])
    files = sorted(folder.glob("оригінал.*"))
    if not files:
        raise RuntimeError("Файл не знайдено після завантаження")
    return files[0]


# ---------------------------------------------------------------- транскрипція

_model_cache = {}


def _get_model(name, device, log):
    key = (name, device)
    if key not in _model_cache:
        from faster_whisper import WhisperModel
        mdir = data_dir() / "models"
        if not any(mdir.glob(f"*{name}*")):
            log("Перший запуск: завантажую модель розпізнавання (один раз, 0.5–1.6 ГБ)…")
        compute = "auto" if device == "cuda" else "int8"
        _model_cache[key] = WhisperModel(name, device=device, compute_type=compute,
                                         download_root=str(mdir),
                                         cpu_threads=os.cpu_count() or 4)
    return _model_cache[key]


def _cuda_available():
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


# Бібліотеки NVIDIA (cuBLAS + cuDNN) для розпізнавання на відеокарті.
# В інсталятор не вшиті (~1 ГБ): завантажуються один раз з PyPI, лише якщо є відеокарта NVIDIA.
CUDA_PACKAGES = ["nvidia-cublas-cu12", "nvidia-cudnn-cu12"]


def cuda_dir() -> Path:
    return data_dir() / "cuda"


def cuda_wheel_urls():
    """[(назва, url, розмір)] для Windows-wheel останніх версій."""
    import urllib.request
    out = []
    for pkg in CUDA_PACKAGES:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{pkg}/json", timeout=30) as r:
            j = json.load(r)
        files = [u for u in j["urls"] if u["filename"].endswith("win_amd64.whl")]
        if not files:  # остання версія без Windows-збірки → шукаємо в попередніх
            for ver in sorted(j["releases"], key=_ver_key, reverse=True):
                files = [u for u in j["releases"][ver] if u["filename"].endswith("win_amd64.whl")]
                if files:
                    break
        if not files:
            raise RuntimeError(f"Немає Windows-збірки {pkg}")
        out.append((pkg, files[0]["url"], files[0]["size"]))
    return out


def _ver_key(v):
    return [int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v)]


def _activate_cuda_dir():
    d = str(cuda_dir())
    if d not in os.environ.get("PATH", ""):
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
    if IS_WIN and hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(d)
        except OSError:
            pass


def ensure_cuda_libs(log, progress, job: Job) -> bool:
    import urllib.request
    import zipfile
    d = cuda_dir()
    marker = d / "ok.txt"
    if marker.exists():
        _activate_cuda_dir()
        return True
    d.mkdir(parents=True, exist_ok=True)
    try:
        wheels = cuda_wheel_urls()
    except Exception as e:
        log(f"Не вдалося отримати бібліотеки для відеокарти: {e}")
        return False
    total = sum(w[2] for w in wheels) or 1
    log(f"Відеокарта NVIDIA: один раз завантажую бібліотеки (~{total // 1_000_000} МБ)…")
    done, last_dec = 0, 0
    for pkg, url, size in wheels:
        tmp = d / (pkg + ".whl.part")
        with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
            while True:
                job.check()
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                progress(done / total)
                dec = int(done * 10 / total)
                if dec > last_dec:
                    last_dec = dec
                    log(f"  бібліотеки відеокарти: {dec * 10}%")
        with zipfile.ZipFile(tmp) as z:
            for name in z.namelist():
                if name.lower().endswith(".dll") and "/bin/" in name.replace("\\", "/"):
                    (d / Path(name).name).write_bytes(z.read(name))
        tmp.unlink(missing_ok=True)
    marker.write_text("ok", encoding="utf-8")
    _activate_cuda_dir()
    return True


def load_audio(path, start, end, job: Job):
    import numpy as np
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(path),
           "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"]
    job.check()
    job.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    data, err = job.proc.communicate()
    rc = job.proc.returncode
    job.proc = None
    job.check()
    if rc != 0:
        raise RuntimeError("Не вдалося прочитати звук: " + err.decode("utf-8", "ignore")[-400:])
    return np.frombuffer(data, dtype=np.float32).copy()


def lang_hint(lang_label):
    return LANGS.get(lang_label) or "ru"


def transcribe(path, start, end, model_label, lang_label, log, progress, job: Job) -> list:
    """Повертає список сегментів {start,end,text,words:[{start,end,word}]} в абсолютному часі."""
    audio = load_audio(path, start, end, job)
    if audio.size < 16000:
        return [], lang_hint(lang_label)
    name = MODELS.get(model_label, "large-v3-turbo")
    lang = LANGS.get(lang_label)
    devices = ["cpu"]
    if _cuda_available():
        try:
            if ensure_cuda_libs(log, progress, job):
                devices = ["cuda", "cpu"]
        except Cancelled:
            raise
        except Exception as e:
            log(f"Бібліотеки для відеокарти не завантажились ({e}), працюю на процесорі.")
    last_err = None
    for device in devices:
        try:
            model = _get_model(name, device, log)
            log(f"Розпізнаю текст ({'відеокарта' if device == 'cuda' else 'процесор'})…")
            segs, info = model.transcribe(audio, language=lang, vad_filter=True, beam_size=5,
                                          word_timestamps=True, condition_on_previous_text=False)
            dur = max(1.0, audio.size / 16000)
            out = []
            for s in segs:
                job.check()
                words = [{"start": round(w.start + start, 3), "end": round(w.end + start, 3), "word": w.word}
                         for w in (s.words or [])]
                text = s.text.strip()
                if text:
                    out.append({"start": round(s.start + start, 3), "end": round(s.end + start, 3),
                                "text": text, "words": words})
                progress(min(1.0, s.end / dur))
            if lang is None:
                log(f"Мова: {info.language}")
            return out, (lang or info.language)
        except Cancelled:
            raise
        except Exception as e:  # напр. немає CUDA-бібліотек → пробуємо процесор
            last_err = e
            if device == "cuda":
                log("Відеокарта недоступна, перемикаюсь на процесор…")
                _model_cache.pop((name, device), None)
                continue
            raise
    raise last_err


# ---------------------------------------------------------------- план нарізки

def _gaps(segments, lo, hi):
    """Кандидати на розріз: середини пауз між словами/сегментами (час, довжина паузи)."""
    words = [w for s in segments for w in s.get("words", [])] or \
            [{"start": s["start"], "end": s["end"]} for s in segments]
    words = sorted(words, key=lambda w: w["start"])
    out = []
    for a, b in zip(words, words[1:]):
        g = b["start"] - a["end"]
        if g > 0.15:
            c = (a["end"] + b["start"]) / 2
            if lo < c < hi:
                # пауза між реченнями цінніша
                bonus = 0.6 if re.search(r"[.!?…]$", (a.get("word") or a.get("text") or "").strip()) else 0.0
                out.append((c, g + bonus))
    return out


def _snap(t, gaps, window):
    best, score = t, None
    for c, g in gaps:
        d = abs(c - t)
        if d <= window:
            sc = d / window - min(g, 2.0)
            if score is None or sc < score:
                best, score = c, sc
    return best


def plan_parts(segments, start, end, mode, value):
    """mode='len' (value хвилин) або 'count' (value частин). Повертає [(s,e), ...]."""
    total = end - start
    gaps = _gaps(segments, start, end)
    cuts = []
    if mode == "count":
        n = max(1, int(value))
        step = total / n
        window = min(25.0, step * 0.15)
        prev = start
        for k in range(1, n):
            c = _snap(start + k * step, gaps, window)
            if c - prev > 5:
                cuts.append(c)
                prev = c
    else:
        target = max(10.0, float(value) * 60)
        window = min(25.0, target * 0.15)
        prev = start
        while end - prev > target * 1.3:
            c = _snap(prev + target, gaps, window)
            cuts.append(c)
            prev = c
    bounds = [start] + cuts + [end]
    return [(round(a, 3), round(b, 3)) for a, b in zip(bounds, bounds[1:])]




# ---------------------------------------------------------------- допоміжне

def find_font() -> Path | None:
    cands = []
    if IS_WIN:
        wf = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        cands += [wf / "arialbd.ttf", wf / "segoeuib.ttf", wf / "arial.ttf"]
    cands += [Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
              Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf")]
    for c in cands:
        if c.exists():
            return c
    return None


def make_cover(video: Path, out: Path, job: Job, at=1.0):
    job.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(video),
             "-frames:v", "1", "-q:v", "2", str(out)])


def extract_audio(src, s, e, out: Path, job: Job, sr=44100, ch=2, fmt=None):
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{s:.3f}", "-i", str(src), "-t", f"{e - s:.3f}",
           "-vn", "-ac", str(ch), "-ar", str(sr)]
    cmd += ["-f", "f32le"] if fmt == "f32" else ["-c:a", "pcm_s16le"]
    job.run(cmd + [str(out)])


G_LABEL = {"male": "Ч", "female": "Ж"}


def write_full_text(folder: Path, title, url, lines, parts, genders):
    n = len(parts)
    out = [title, url or "", ""]
    for k, (s, e) in enumerate(parts, 1):
        out.append(f"===== Частина {k}/{n}  ({fmt_ts(s)} – {fmt_ts(e)}) =====")
        for ln in lines:
            if s - 0.01 <= ln["start"] < e:
                who = G_LABEL.get(genders.get(ln["speaker"]), "")
                out.append(f"[{fmt_ts(ln['start'])}] S{ln['speaker']}{' ' + who if who else ''}: {ln['text']}")
        out.append("")
    (folder / "Повний текст.txt").write_text("\n".join(out), encoding="utf-8")


def write_part_texts(pdir: Path, title, k, n, s, e, plines, genders, seo, hashtags):
    body = [f"{title} — Частина {k}/{n}",
            f"В оригіналі: {fmt_ts(s)} – {fmt_ts(e)} (тривалість {fmt_ts(e - s, False)})", ""]
    for ln in plines:
        who = G_LABEL.get(genders.get(ln["speaker"]), "")
        body.append(f"[{fmt_ts(ln['start'] - s, False)}] S{ln['speaker']}{' ' + who if who else ''}: {ln['text']}")
    if any(ln.get("orig") and ln["orig"] != ln["text"] for ln in plines):
        body += ["", "----- Оригінальний (розпізнаний) текст -----"]
        body += [f"[{fmt_ts(ln['start'] - s, False)}] {ln.get('orig', ln['text'])}" for ln in plines]
    (pdir / "Текст.txt").write_text("\n".join(body), encoding="utf-8")
    seo = seo or {}
    head = seo.get("title") or f"{title} | Частина {k}/{n}"
    tags = " ".join(seo.get("hashtags") or [])
    extra = " ".join(t for t in (hashtags or "").split() if t not in tags)
    desc = [head, "", seo.get("description", ""), "", f"Частина {k}/{n}", (tags + " " + extra).strip()]
    (pdir / "Опис для TikTok.txt").write_text("\n".join(x for x in desc if x is not None).strip() + "\n",
                                              encoding="utf-8")


PROMPT_HEAD = """Ти — редактор діалогів для дубляжу. Нижче — розпізнаний текст ролика (поганий машинний переклад).
Перепиши кожну репліку природною, живою мовою оригіналу (тією ж мовою, що й текст), виправ помилки розпізнавання,
роди і відмінки. Правила: той самий формат «[номер] S<голос> (Ч/Ж): текст», та сама кількість і порядок реплік,
довжина кожної репліки ±15% від оригіналу (озвучується в той самий час). Голос S міняй лише якщо зі змісту
очевидно, що репліку каже інший персонаж. Без ремарок і емодзі. Відповідь — лише рядки у цьому форматі.
Готовий результат вставте у файл «Перевірка тексту.txt» (якщо увімкнено перевірку тексту).

"""


# ---------------------------------------------------------------- проєкт ролика

PROJECT = "project.json"
_plock = __import__("threading").Lock()


def load_project(folder) -> dict:
    return json.loads((Path(folder) / PROJECT).read_text(encoding="utf-8"))


def save_project(folder, p):
    with _plock:
        tmp = Path(folder) / (PROJECT + ".tmp")
        tmp.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, Path(folder) / PROJECT)


def update_part(folder, n, **kw):
    with _plock:
        p = json.loads((Path(folder) / PROJECT).read_text(encoding="utf-8"))
        for part in p["parts"]:
            if part["n"] == n:
                part.update(kw)
        tmp = Path(folder) / (PROJECT + ".tmp")
        tmp.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, Path(folder) / PROJECT)


def part_dir(folder, n) -> Path:
    return Path(folder) / f"Частина {n:02d}"


def part_video(folder, n) -> Path:
    return part_dir(folder, n) / f"Частина {n:02d}.mp4"


def list_projects():
    """[(папка, проєкт)] з «Нарізок», новіші зверху. Видалені папки просто зникають."""
    out = []
    root = output_root()
    for d in root.iterdir():
        f = d / PROJECT
        if d.is_dir() and f.exists():
            try:
                p = json.loads(f.read_text(encoding="utf-8"))
                out.append((d, p))
            except (OSError, ValueError):
                pass
    out.sort(key=lambda x: x[1].get("created", ""), reverse=True)
    return out


def part_status(folder, part):
    st = part.get("status", "new")
    if st == "done" and not part_video(folder, part["n"]).exists():
        return "new"
    if st == "working":   # обробку перервано (програму закрили)
        return "new"
    return st


def project_source(folder, p) -> Path:
    s = Path(p["source"])
    return s if s.is_absolute() else Path(folder) / s


# ---------------------------------------------------------------- етап 1: завантаження і нарізка

def prepare_item(item, opts, log, progress, job: Job) -> Path:
    """Завантажує, розпізнає, відділяє голос/музику, визначає персонажів і планує частини.
    Важке (субтитри, текст, озвучка) — потім, у process_parts для вибраних частин."""
    import ai
    import dub
    import separation
    import voice_script
    is_file = Path(item).is_file()
    root = output_root()
    if is_file:
        src = Path(item)
        title = src.stem
        folder = unique_dir(root, safe_name(title))
        url = ""
    else:
        url = item
        progress("Отримую інформацію", 0)
        info = fetch_info(url, log)
        title = info.get("title") or "video"
        folder = unique_dir(root, safe_name(title))
        log(f"Завантажую: {title}")
        src = download(url, folder, opts["quality"], log, lambda f: progress("Завантаження", f), job)
    log(f"Папка: {folder}")
    sinfo = ffprobe_info(src)
    start = min(max(0.0, opts.get("trim_start", 0)), sinfo["duration"] - 1)
    end = max(start + 1, sinfo["duration"] - max(0.0, opts.get("trim_end", 0)))
    proj = {"v": 2, "title": title, "url": url, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source": src.name if src.parent == folder else str(src), "duration": sinfo["duration"],
            "start": start, "end": end, "width": sinfo["width"], "height": sinfo["height"], "fps": sinfo["fps"],
            "has_audio": sinfo["audio"], "language": lang_hint(opts.get("lang")), "state": "preparing",
            "genders": {}, "genders_locked": False, "voices": {}, "lines": [], "parts": [], "audio": None}
    save_project(folder, proj)
    snd = folder / "_звук"
    snd.mkdir(exist_ok=True)

    segments, language = [], proj["language"]
    if sinfo["audio"]:
        progress("Розпізнавання тексту", 0)
        segments, language = transcribe(src, start, end, opts["model"], opts["lang"], log,
                                        lambda f: progress("Розпізнавання тексту", f), job)
        log(f"Розпізнано фраз: {len(segments)}")
        _release_whisper()
    ai_ok = False
    if sinfo["audio"]:
        progress("Підготовка модулів ШІ", 0)
        try:
            ai.ensure(log, lambda f: progress("Підготовка модулів ШІ", f), job)
            ai_ok = True
        except Cancelled:
            raise
        except Exception as e:
            log(f"Модулі ШІ недоступні: {str(e)[-400:]}. Буде лише нарізка.")

    # голос / музика (весь ролик — це швидко на відеокарті; потрібно для персонажів)
    vocals = music = None
    if ai_ok:
        full = snd / "_звук.wav"
        extract_audio(src, start, end, full, job)
        try:
            separation.separate([{"input": full, "vocals": snd / "голос.wav", "instrumental": snd / "музика.wav"}],
                                opts.get("sep_model"), log, lambda f: progress("Відділяю голос від музики", f), job)
            for name in ("голос", "музика"):   # FLAC — удвічі менше місця
                job.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(snd / f"{name}.wav"),
                         "-c:a", "flac", str(snd / f"{name}.flac")])
                (snd / f"{name}.wav").unlink(missing_ok=True)
            vocals, music = snd / "голос.flac", snd / "музика.flac"
            proj["audio"] = {"vocals": "_звук/голос.flac", "music": "_звук/музика.flac"}
        except Cancelled:
            raise
        except Exception as e:
            log(f"Не вдалося відділити голос: {str(e)[-500:]}")
        finally:
            full.unlink(missing_ok=True)

    # персонажі
    lines, genders = [], {}
    if segments:
        raw16 = snd / "_голос16.f32"
        extract_audio(vocals or src, 0 if vocals else start, (end - start) if vocals else end, raw16, job,
                      sr=16000, ch=1, fmt="f32")
        words = [w for s in segments for w in (s.get("words") or [{"start": s["start"], "end": s["end"]}])]
        labels = None
        if ai_ok:
            progress("Визначаю, хто говорить", 0)
            try:
                res = ai.run("speakers", {"audio": str(raw16),
                                          "words": [[w["start"] - start, w["end"] - start] for w in words],
                                          "spans": [[s["start"] - start, s["end"] - start] for s in segments],
                                          "max_speakers": 4},
                             log, lambda f: progress("Визначаю, хто говорить", f), job)
                labels = res["labels"]
            except Cancelled:
                raise
            except Exception as e:
                log(f"Голоси не розділено ({str(e)[-300:]}), визначаю лише стать.")
        audio16 = np.memmap(raw16, dtype=np.float32, mode="r")
        if labels is None:
            labels = []
            for s in segments:
                a, b = int((s["start"] - start) * 16000), int((s["end"] - start) * 16000)
                tmp = [dict(s)]
                voice_script.assign_speakers(tmp, np.array(audio16[max(0, a):max(a, b)]), s["start"])
                labels += [tmp[0]["speaker"] - 1] * len(s.get("words") or [1])
        lines = dub.build_lines(segments, labels)
        genders = dub.speaker_genders(lines, audio16, start)
        del audio16
        raw16.unlink(missing_ok=True)
        for ln in lines:
            ln["orig"] = ln["text"]
        log("Персонажі: " + ", ".join(f"S{k} — {'жінка' if v == 'female' else 'чоловік'}"
                                      for k, v in genders.items()))

    progress("Нарізка на частини", 0.5)
    parts = plan_parts(lines or segments, start, end, opts["mode"], opts["value"])
    proj.update({"language": language, "lines": lines, "genders": {str(k): v for k, v in genders.items()},
                 "parts": [{"n": k, "start": a, "end": b, "status": "new", "uploaded": False, "error": ""}
                           for k, (a, b) in enumerate(parts, 1)], "state": "ready"})
    save_project(folder, proj)
    write_full_text(folder, title, url, lines, parts, genders)
    if lines:
        (folder / "Промпт для ШІ.txt").write_text(PROMPT_HEAD + dub.lines_text(lines, genders), encoding="utf-8")
    log(f"Готово до обробки: {len(parts)} частин")
    progress("Нарізка на частини", 1)
    return folder


# ---------------------------------------------------------------- етап 2: обробка вибраних частин

def process_parts(folder, nums, opts, log, progress, job: Job, on_status=None):
    """Повна обробка частин nums: субтитри → текст і емоції → озвучка → підгонка → збірка."""
    import ai
    import dub
    folder = Path(folder)
    proj = load_project(folder)
    title, language = proj["title"], proj.get("language", "ru")
    src = project_source(folder, proj)
    if not src.exists():
        raise RuntimeError("Немає оригінального відео (оригінал.mp4) у папці ролика.")
    parts = [p for p in proj["parts"] if p["n"] in set(nums)]
    if not parts:
        return
    total_n = len(proj["parts"])
    genders = {int(k): v for k, v in proj.get("genders", {}).items()}
    lines = proj.get("lines", [])
    has_audio = proj.get("has_audio", True)
    audio = proj.get("audio") or {}
    vocals = folder / audio["vocals"] if audio.get("vocals") else None
    music = folder / audio["music"] if audio.get("music") else None
    if vocals and not vocals.exists():
        vocals = music = None

    def status(n, st, err=""):
        update_part(folder, n, status=st, error=err)
        if on_status:
            on_status(folder, n, st, err)

    for p in parts:
        status(p["n"], "working")
    want_dub = bool(opts.get("dub", True) and lines and music)
    want_rewrite = bool(opts.get("rewrite", True) and lines)
    want_clean = bool(opts.get("clean_subs", True))
    ai_ok = False
    if want_dub or want_rewrite or want_clean:
        try:
            ai.ensure(log, lambda f: progress("Підготовка модулів ШІ", f), job)
            ai_ok = True
        except Cancelled:
            raise
        except Exception as e:
            log(f"Модулі ШІ недоступні: {str(e)[-300:]}")
            want_dub = want_rewrite = want_clean = False

    work = folder / "_робоче"
    work.mkdir(exist_ok=True)
    venc = dub.video_encoder()
    part_lines = {p["n"]: [ln for ln in lines if p["start"] - 0.01 <= ln["start"] < p["end"]] for p in parts}
    slot = {}
    for p in parts:
        slot.update(dub.slots(part_lines[p["n"]], p["start"], p["end"]))
    clips = {}

    # 1. відрізок відео кожної частини + прибирання субтитрів
    for i, p in enumerate(parts):
        job.check()
        n, s, e = p["n"], p["start"], p["end"]
        clip = work / f"p{n:02d}.mp4"
        progress(f"Готую відео частини {n}", 0)
        job.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-progress", "pipe:1", "-nostats",
                 "-ss", f"{s:.3f}", "-i", str(src), "-t", f"{e - s:.3f}", "-map", "0:v:0", "-map", "0:a:0?"]
                + venc + ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", str(clip)],
                on_progress=lambda f, n=n: progress(f"Готую відео частини {n}", f), total=e - s)
        clips[n] = clip
        if want_clean and ai_ok:
            ci = ffprobe_info(clip)
            label = f"Прибираю вшиті субтитри ({i + 1}/{len(parts)})"
            progress(label, 0)
            try:
                res = ai.run("clean_subs", {"ffmpeg": shutil.which("ffmpeg") or "ffmpeg", "src": str(clip),
                                            "out": str(work / f"p{n:02d}_clean.mp4"), "width": ci["width"],
                                            "height": ci["height"], "fps": ci["fps"], "duration": ci["duration"],
                                            "venc": venc}, log, lambda f: progress(label, f), job)
                if not res.get("skipped"):
                    clips[n] = work / f"p{n:02d}_clean.mp4"
            except Cancelled:
                raise
            except Exception as e:
                log(f"Частина {n}: субтитри не прибрано ({str(e)[-300:]})")

    # 2. стать персонажів (один раз на ролик) і голоси — закріплюються назавжди
    def voices_now():
        v = {int(k): x for k, x in proj.get("voices", {}).items()}
        fresh = dub.assign_voices(genders, opts.get("male_voice", ai.MALE_VOICES[0]),
                                  opts.get("female_voice", ai.FEMALE_VOICES[0]))
        used = set(v.values())
        for k, x in fresh.items():
            if k not in v:
                if x in used:   # не дублювати голос іншого персонажа
                    pool = ai.FEMALE_VOICES if genders.get(k) == "female" else ai.MALE_VOICES
                    x = next((c for c in pool if c not in used), x)
                v[k] = x
                used.add(x)
        return v

    rates = load_tts_rates()

    def max_chars(ln, voices, k=1.0):
        rate = rates.get(voices.get(ln["speaker"], ""), DEFAULT_RATE)
        return max(6, int(slot.get(ln["id"], 2.0) * rate * dub.MAX_TEMPO * 0.97 * k))

    todo = [ln for p in parts for ln in part_lines[p["n"]]]
    seo = {}
    if want_rewrite and ai_ok and todo:
        progress("Переписую текст", 0)
        try:
            for ln in todo:
                ln["text"] = ln.get("orig", ln["text"])
            vnow = voices_now()
            res = ai.run("rewrite", {
                "title": title, "language_name": LANG_NAMES.get(language, "Russian"),
                "speakers": {str(k): v for k, v in genders.items()},
                "decide_genders": not proj.get("genders_locked"),
                "gender_lines": [{"speaker": ln["speaker"], "text": ln.get("orig", ln["text"])} for ln in lines],
                "lines": [{"id": ln["id"], "speaker": ln["speaker"], "text": ln["text"],
                           "max_chars": max_chars(ln, vnow)} for ln in todo],
                "parts": [{"n": p["n"], "ids": [ln["id"] for ln in part_lines[p["n"]]]} for p in parts],
                "small": opts.get("small_models", False)},
                log, lambda f: progress("Переписую текст", f), job)
            for ln in todo:
                r = res["lines"].get(str(ln["id"]))
                if r:
                    ln["text"], ln["speaker"], ln["emotion"] = r["text"], int(r["speaker"]), r.get("emotion", "neutral")
            if not proj.get("genders_locked"):
                for k, v in (res.get("genders") or {}).items():
                    if v in ("male", "female"):
                        genders[int(k)] = v
            for p, item in zip(parts, res.get("seo") or []):
                seo[p["n"]] = item or {}
        except Cancelled:
            raise
        except Exception as e:
            log(f"Не вдалося переписати текст: {str(e)[-400:]}. Лишаю розпізнаний.")

    if todo and opts.get("review") and opts.get("review_cb"):
        rp = folder / "Перевірка тексту.txt"
        rp.write_text(dub.lines_text(todo, genders), encoding="utf-8")
        log("Очікую перевірку тексту…")
        opts["review_cb"](rp)
        job.check()
        dub.parse_lines_text(rp.read_text(encoding="utf-8"), todo)
        for k in {ln["speaker"] for ln in todo} - set(genders):
            genders[k] = "male"

    voices = voices_now()
    proj["genders"] = {str(k): v for k, v in genders.items()}
    proj["voices"] = {str(k): v for k, v in voices.items()}
    if want_rewrite or want_dub:
        proj["genders_locked"] = True
    proj = _merge_save(folder, proj, lines)

    # 3. озвучка з емоціями; довгі репліки скорочуються й переозвучуються
    tts = {}
    if want_dub and ai_ok and todo:
        log("Голоси: " + ", ".join(f"S{k} → {v}" for k, v in sorted(voices.items())))
        tdir = work / "tts"
        tdir.mkdir(exist_ok=True)
        for ln in todo:
            tts[ln["id"]] = tdir / f"{ln['id']:05d}.wav"

        def speak(group, label, fast_ids=()):
            items = [{"text": ln["text"], "voice": voices.get(ln["speaker"], ai.MALE_VOICES[0]),
                      "instruct": ai.instruct(ln.get("emotion"), ln["id"] in fast_ids),
                      "out": str(tts[ln["id"]])} for ln in group]
            for it in items:
                Path(it["out"]).unlink(missing_ok=True)
            progress(label, 0)
            ai.run("tts", {"items": items, "language": language, "small": opts.get("small_models", False)},
                   log, lambda f: progress(label, f), job)

        try:
            speak(todo, "Озвучую")
            learn_tts_rates(todo, tts, voices, rates)
            for rnd in (1, 2):
                long_ = [ln for ln in todo
                         if dub.wav_seconds(tts[ln["id"]]) > slot.get(ln["id"], 99) * dub.MAX_TEMPO + 0.05]
                if not long_:
                    break
                log(f"Не влазить у свій час реплік: {len(long_)} — скорочую (спроба {rnd})")
                if want_rewrite:
                    k = 0.9 if rnd == 1 else 0.8
                    res = ai.run("shorten", {
                        "language_name": LANG_NAMES.get(language, "Russian"), "small": opts.get("small_models", False),
                        "lines": [{"id": ln["id"], "text": ln["text"],
                                   "max_chars": max(6, min(len(ln["text"]) - 1, int(
                                       len(ln["text"]) * slot.get(ln["id"], 2.0) * dub.MAX_TEMPO * k
                                       / max(0.1, dub.wav_seconds(tts[ln["id"]])))))} for ln in long_]},
                        log, lambda f: progress("Скорочую довгі репліки", f), job)
                    for ln in long_:
                        if str(ln["id"]) in res.get("lines", {}):
                            ln["text"] = res["lines"][str(ln["id"])]
                speak(long_, f"Переозвучую довгі репліки ({rnd})", fast_ids={ln["id"] for ln in long_})
                if not want_rewrite:
                    break
        except Cancelled:
            raise
        except Exception as e:
            log(f"Озвучка не вдалася: {str(e)[-500:]}. Частини будуть з оригінальним звуком.")
            tts = {}
    _merge_save(folder, proj, lines)

    # 4. збірка кожної частини
    font = find_font()
    if font:
        shutil.copyfile(font, work / "_font.ttf")
    for p in parts:
        job.check()
        n, s, e = p["n"], p["start"], p["end"]
        pl = part_lines[n]
        try:
            pdir = part_dir(folder, n)
            pdir.mkdir(exist_ok=True)
            out = part_video(folder, n)
            log(f"Частина {n}/{total_n}: {fmt_ts(s)} – {fmt_ts(e)}")
            hook = seo.get(n, {}).get("title") if opts.get("title_hook", True) else None
            ropts = {"vertical": opts.get("vertical", True), "font": font, "has_audio": has_audio,
                     "label_text": f"Частина {n}/{total_n}" if opts.get("label") else None}
            st0 = proj["start"]
            if music:
                extract_audio(music, s - st0, e - st0, pdir / "Музика без голосу.wav", job)
                extract_audio(vocals, s - st0, e - st0, pdir / "Голос оригіналу.wav", job)
            audio_wav, total = None, e - s
            if tts and pl:
                voice, _, total = dub.fit_part(pl, s, e, tts, log)
                mus = dub.read_audio(pdir / "Музика без голосу.wav", ch=2) if music else None
                mix = dub.stretch_music(mus, [], total)
                mix[:, 0] += voice[:mix.shape[0]]
                mix[:, 1] += voice[:mix.shape[0]]
                dub.write_wav(pdir / "Нова озвучка.wav", voice)
                audio_wav = work / "_mix.wav"
                dub.write_wav(audio_wav, np.clip(mix, -1, 1))
            dub.render(clips[n], 0, e - s, out, work, ropts, job,
                       lambda f, n=n: progress(f"Збираю частину {n}", f), audio_wav=audio_wav, total=total,
                       title=hook)
            if opts.get("covers", True):
                make_cover(out, pdir / "Обкладинка.jpg", job, at=1.0)
            write_part_texts(pdir, title, n, total_n, s, e, pl, genders, seo.get(n), opts.get("hashtags", ""))
            if pl and opts.get("script", True):
                import voice_script
                segs = [{"start": ln["start"], "end": ln["end"], "text": ln["text"],
                         "speaker": 2 if genders.get(ln["speaker"]) == "female" else 1} for ln in pl]
                voice_script.write_script(pdir / "Скрипт для озвучки.txt", title, n, total_n, segs, s, language)
            status(n, "done")
        except Cancelled:
            raise
        except Exception as e:
            log(f"✖ Частина {n}: {str(e)[-400:]}")
            status(n, "error", str(e)[-300:])
    if not opts.get("keep_work"):
        shutil.rmtree(work, ignore_errors=True)
    progress("Готово", 1)


def _merge_save(folder, proj, lines):
    """Зберігає текст/голоси, не затираючи статуси частин, які могли змінитись з інтерфейсу."""
    with _plock:
        cur = json.loads((Path(folder) / PROJECT).read_text(encoding="utf-8"))
    cur.update({k: proj[k] for k in ("genders", "voices", "genders_locked") if k in proj})
    cur["lines"] = lines
    save_project(folder, cur)
    return cur


def reset_interrupted():
    """Після перезапуску програми частини «обробляється» знову стають «не оброблено»."""
    for d, p in list_projects():
        if any(x.get("status") == "working" for x in p.get("parts", [])):
            for x in p["parts"]:
                if x.get("status") == "working":
                    x["status"] = "new"
            save_project(d, p)


DEFAULT_RATE = 14.0   # символів за секунду (оцінка до першого заміру)


def load_tts_rates():
    try:
        return json.loads((data_dir() / "tts_rates.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def learn_tts_rates(lines, tts, voices, rates):
    """Запам'ятовує реальний темп кожного голосу (символів/с) для точнішого ліміту тексту."""
    acc = {}
    for ln in lines:
        d = __import__("dub").wav_seconds(tts[ln["id"]])
        if d > 0.8:
            v = voices.get(ln["speaker"])
            c, t = acc.get(v, (0, 0.0))
            acc[v] = (c + len(ln["text"]), t + d)
    for v, (c, t) in acc.items():
        if t > 5:
            r = c / t
            rates[v] = round(0.5 * rates[v] + 0.5 * r, 2) if v in rates else round(r, 2)
    try:
        (data_dir() / "tts_rates.json").write_text(json.dumps(rates), encoding="utf-8")
    except OSError:
        pass


LANG_NAMES = {"ru": "Russian", "uk": "Ukrainian", "en": "English", "de": "German", "fr": "French",
              "es": "Spanish", "it": "Italian", "pt": "Portuguese"}


def _release_whisper():
    """Звільняє відеопам'ять після розпізнавання — далі працюють інші моделі."""
    _model_cache.clear()
    import gc
    gc.collect()
