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


# ---------------------------------------------------------------- головний конвеєр

def process_item(item, opts, log, progress, job: Job) -> Path:
    """item: URL або шлях до файлу. progress(stage_text, fraction)."""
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
    work = folder / "_робоче"
    work.mkdir(exist_ok=True)

    sinfo = ffprobe_info(src)
    start = min(max(0.0, opts.get("trim_start", 0)), sinfo["duration"] - 1)
    end = max(start + 1, sinfo["duration"] - max(0.0, opts.get("trim_end", 0)))
    has_audio = sinfo["audio"]
    want_dub = bool(opts.get("dub", True) and has_audio and opts.get("transcribe", True))
    want_rewrite = bool(opts.get("rewrite", True) and has_audio and opts.get("transcribe", True))
    want_sep = bool((opts.get("separate", True) or want_dub) and has_audio)
    want_clean = bool(opts.get("clean_subs", True))

    ai_ok = False
    if want_dub or want_rewrite or want_clean or want_sep:
        progress("Підготовка модулів ШІ", 0)
        try:
            ai.ensure(log, lambda f: progress("Підготовка модулів ШІ", f), job)
            ai_ok = True
        except Cancelled:
            raise
        except Exception as e:
            log(f"Модулі ШІ недоступні: {str(e)[-400:]}")
            log("Продовжую без переозвучки/переписування (лише нарізка).")
            want_dub = want_rewrite = want_clean = False

    # 1. вшиті субтитри / ватермарки
    video = src
    if want_clean and ai_ok:
        progress("Прибираю вшиті субтитри", 0)
        try:
            res = ai.run("clean_subs", {"ffmpeg": shutil.which("ffmpeg") or "ffmpeg", "src": str(src),
                                        "out": str(work / "чисте.mp4"), "width": sinfo["width"],
                                        "height": sinfo["height"], "fps": sinfo["fps"],
                                        "duration": sinfo["duration"], "venc": dub.video_encoder()},
                         log, lambda f: progress("Прибираю вшиті субтитри", f), job)
            if not res.get("skipped"):
                video = work / "чисте.mp4"
        except Cancelled:
            raise
        except Exception as e:
            log(f"Не вдалося прибрати субтитри: {str(e)[-400:]}")

    # 2. розпізнавання
    segments, language = [], lang_hint(opts.get("lang"))
    if opts.get("transcribe", True) and has_audio:
        progress("Розпізнавання тексту", 0)
        segments, language = transcribe(src, start, end, opts["model"], opts["lang"], log,
                                        lambda f: progress("Розпізнавання тексту", f), job)
        log(f"Розпізнано фраз: {len(segments)}")
        _release_whisper()
    if not segments:
        want_dub = want_rewrite = False

    # 3. музика / голос (весь ролик одразу)
    vocals_full = music_full = None
    if want_sep:
        full = work / "_звук.wav"
        extract_audio(src, start, end, full, job)
        try:
            separation.separate([{"input": full, "vocals": work / "голос.wav", "instrumental": work / "музика.wav"}],
                                opts.get("sep_model"), log, lambda f: progress("Відділяю голос від музики", f), job)
            vocals_full, music_full = work / "голос.wav", work / "музика.wav"
        except Cancelled:
            raise
        except Exception as e:
            log(f"Не вдалося відділити голос: {str(e)[-500:]}")
            want_dub = False
        finally:
            full.unlink(missing_ok=True)

    # 4. хто говорить
    lines, genders = [], {}
    if segments:
        voice_src = vocals_full or src
        raw16 = work / "_голос16.f32"
        if vocals_full:
            extract_audio(vocals_full, 0, end - start, raw16, job, sr=16000, ch=1, fmt="f32")
        else:
            extract_audio(src, start, end, raw16, job, sr=16000, ch=1, fmt="f32")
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
        if labels is None:  # запасний шлях: стать за висотою тону по фразах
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
        log("Голоси: " + ", ".join(f"S{k} — {'жінка' if v == 'female' else 'чоловік'}" for k, v in genders.items()))
        for ln in lines:
            ln["orig"] = ln["text"]

    # 5. частини (розріз між репліками)
    parts = plan_parts(lines or segments, start, end, opts["mode"], opts["value"])
    n = len(parts)
    log(f"Частин: {n}")
    part_lines = [[ln for ln in lines if s - 0.01 <= ln["start"] < e] for s, e in parts]
    slot = {}
    for (s_, e_), pl in zip(parts, part_lines):
        slot.update(dub.slots(pl, s_, e_))
    rates = load_tts_rates()

    def voices_now():
        return dub.assign_voices(genders, opts.get("male_voice", ai.MALE_VOICES[0]),
                                 opts.get("female_voice", ai.FEMALE_VOICES[0]))

    def max_chars(ln, voices, k=1.0):
        rate = rates.get(voices.get(ln["speaker"], ""), DEFAULT_RATE)
        return max(6, int(slot.get(ln["id"], 2.0) * rate * dub.MAX_TEMPO * 0.97 * k))

    # 6. переписування тексту + SEO
    if lines:
        (folder / "Промпт для ШІ.txt").write_text(PROMPT_HEAD + dub.lines_text(lines, genders), encoding="utf-8")
    seo = [{} for _ in parts]
    if want_rewrite and ai_ok and lines:
        progress("Переписую текст", 0)
        try:
            spk = {str(k): v for k, v in genders.items()}
            vnow = voices_now()
            res = ai.run("rewrite", {
                "title": title, "language_name": LANG_NAMES.get(language, "Russian"), "speakers": spk,
                "lines": [{"id": ln["id"], "speaker": ln["speaker"], "text": ln["text"],
                           "max_chars": max_chars(ln, vnow)} for ln in lines],
                "parts": [{"n": k, "ids": [ln["id"] for ln in pl]} for k, pl in enumerate(part_lines, 1)],
                "small": opts.get("small_models", False)},
                log, lambda f: progress("Переписую текст", f), job)
            for ln in lines:
                r = res["lines"].get(str(ln["id"]))
                if r:
                    ln["text"], ln["speaker"] = r["text"], int(r["speaker"])
                    ln["emotion"] = r.get("emotion", "neutral")
            for k, v in (res.get("genders") or {}).items():
                if v in ("male", "female"):
                    genders[int(k)] = v
            seo = (res.get("seo") or []) + [{}] * n
            seo = seo[:n]
        except Cancelled:
            raise
        except Exception as e:
            log(f"Не вдалося переписати текст: {str(e)[-400:]}. Лишаю розпізнаний.")

    if lines and opts.get("review") and opts.get("review_cb"):
        rp = folder / "Перевірка тексту.txt"
        rp.write_text(dub.lines_text(lines, genders), encoding="utf-8")
        log("Очікую перевірку тексту…")
        opts["review_cb"](rp)
        job.check()
        dub.parse_lines_text(rp.read_text(encoding="utf-8"), lines)
        for k in {ln["speaker"] for ln in lines} - set(genders):
            genders[k] = "male"

    # 7. озвучка: емоції + підгонка тексту під час (без зупинки відео)
    tts = {}
    if want_dub and ai_ok and lines:
        voices = voices_now()
        log("Озвучка: " + ", ".join(f"S{k} → {v}" for k, v in voices.items()))
        tdir = work / "tts"
        tdir.mkdir(exist_ok=True)
        for ln in lines:
            tts[ln["id"]] = tdir / f"{ln['id']:05d}.wav"

        def speak(todo, label, fast_ids=()):
            items = [{"text": ln["text"], "voice": voices.get(ln["speaker"], ai.MALE_VOICES[0]),
                      "instruct": ai.instruct(ln.get("emotion"), ln["id"] in fast_ids),
                      "out": str(tts[ln["id"]])} for ln in todo]
            for it in items:
                Path(it["out"]).unlink(missing_ok=True)
            progress(label, 0)
            ai.run("tts", {"items": items, "language": language, "small": opts.get("small_models", False)},
                   log, lambda f: progress(label, f), job)

        try:
            speak(lines, "Озвучую")
            learn_tts_rates(lines, tts, voices, rates)
            for rnd in (1, 2):
                long_ = [ln for ln in lines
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

    # 8–10. підгонка, зведення, нарізка
    font = find_font()
    if font:
        shutil.copyfile(font, work / "_font.ttf")
    for k, ((s, e), pl) in enumerate(zip(parts, part_lines), 1):
        job.check()
        pdir = folder / f"Частина {k:02d}"
        pdir.mkdir(exist_ok=True)
        out = pdir / f"Частина {k:02d}.mp4"
        log(f"Частина {k}/{n}: {fmt_ts(s)} – {fmt_ts(e)}")
        hook = (seo[k - 1] or {}).get("title") if opts.get("title_hook", True) else None
        ropts = {"vertical": opts.get("vertical", True), "font": font, "has_audio": has_audio,
                 "label_text": f"Частина {k}/{n}" if opts.get("label") else None}
        if music_full:
            extract_audio(music_full, s - start, e - start, pdir / "Музика без голосу.wav", job)
            extract_audio(vocals_full, s - start, e - start, pdir / "Голос оригіналу.wav", job)
        audio_wav, freezes, total = None, [], e - s
        if tts and pl:
            voice, freezes, total = dub.fit_part(pl, s, e, tts, log)
            music = dub.read_audio(pdir / "Музика без голосу.wav", ch=2) if music_full else None
            mix = dub.stretch_music(music, freezes, total)
            mix[:, 0] += voice[:mix.shape[0]]
            mix[:, 1] += voice[:mix.shape[0]]
            dub.write_wav(pdir / "Нова озвучка.wav", voice)
            audio_wav = work / "_mix.wav"
            dub.write_wav(audio_wav, np.clip(mix, -1, 1))
        dub.render(video, s, e, out, work, ropts, job, lambda f, k=k: progress(f"Збираю частину {k}/{n}", f),
                   audio_wav=audio_wav, freezes=freezes, total=total, title=hook)
        if opts.get("covers", True):
            make_cover(out, pdir / "Обкладинка.jpg", job, at=1.0)
        write_part_texts(pdir, title, k, n, s, e, pl, genders, seo[k - 1], opts.get("hashtags", ""))
        if pl and opts.get("script", True):
            segs = [{"start": ln["start"], "end": ln["end"], "text": ln["text"],
                     "speaker": 2 if genders.get(ln["speaker"]) == "female" else 1} for ln in pl]
            voice_script.write_script(pdir / "Скрипт для озвучки.txt", title, k, n, segs, s, language)

    write_full_text(folder, title, url, lines, parts, genders)
    (folder / "_дані.json").write_text(json.dumps(
        {"title": title, "url": url, "language": language, "parts": parts, "genders": genders,
         "seo": seo, "lines": lines, "segments": segments}, ensure_ascii=False, indent=1), encoding="utf-8")
    if not opts.get("keep_work"):
        shutil.rmtree(work, ignore_errors=True)
    if opts.get("delete_original") and not is_file:
        src.unlink(missing_ok=True)
    progress("Готово", 1)
    return folder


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
