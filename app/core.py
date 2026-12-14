"""Логіка Video Cutter: завантаження, транскрипція, нарізка. Без GUI."""
import json
import os
import re
import shutil
import subprocess
import sys
import time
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
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
         "-of", "json", str(path)],
        capture_output=True, creationflags=NO_WINDOW, check=True).stdout
    j = json.loads(out)
    info = {"duration": float(j["format"]["duration"]), "width": 0, "height": 0, "audio": False}
    for s in j.get("streams", []):
        if s.get("codec_type") == "video" and not info["width"]:
            info["width"], info["height"] = s.get("width", 0), s.get("height", 0)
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
                bonus = 0.6 if re.search(r"[.!?…]$", a.get("word", "").strip()) else 0.0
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


# ---------------------------------------------------------------- кодування частин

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


def encode_part(src, s, e, out_path: Path, idx, total_parts, src_info, opts, job: Job, progress):
    """opts: vertical(bool), label(bool), workdir(Path)."""
    wd = opts["workdir"]
    w, h = src_info["width"] or 1280, src_info["height"] or 720
    chain = []
    if opts.get("vertical"):
        chain.append("[0:v]split[a][b];"
                     "[a]scale=540:960:force_original_aspect_ratio=increase,crop=540:960,boxblur=20:2,"
                     "scale=1080:1920,setsar=1[bg];"
                     "[b]scale=1080:1920:force_original_aspect_ratio=decrease,setsar=1[fg];"
                     "[bg][fg]overlay=(W-w)/2:(H-h)/2[v0]")
        out_h = 1920
    else:
        chain.append("[0:v]scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1[v0]")
        out_h = h - h % 2
    last = "v0"
    if opts.get("label") and opts.get("font"):
        (wd / "_label.txt").write_text(f"Частина {idx}/{total_parts}", encoding="utf-8")
        fs = max(24, int(out_h * (0.04 if opts.get("vertical") else 0.06)))
        y = "h*0.09" if opts.get("vertical") else "h*0.05"
        chain.append(f"[v0]drawtext=fontfile=_font.ttf:textfile=_label.txt:fontsize={fs}:fontcolor=white:"
                     f"borderw={max(2, fs // 14)}:bordercolor=black@0.85:x=(w-tw)/2:y={y}[v1]")
        last = "v1"
    dur = e - s
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-progress", "pipe:1", "-nostats",
           "-ss", f"{s:.3f}", "-i", str(src), "-t", f"{dur:.3f}",
           "-filter_complex", ";".join(chain), "-map", f"[{last}]"]
    if src_info.get("audio"):
        cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "160k", "-ar", "48000"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(out_path)]
    job.run(cmd, cwd=str(wd), on_progress=progress, total=dur)


def make_cover(video: Path, out: Path, job: Job):
    job.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", "1", "-i", str(video),
             "-frames:v", "1", "-q:v", "2", str(out)])


# ---------------------------------------------------------------- тексти

def segments_in(segments, s, e):
    return [x for x in segments if x["start"] >= s - 0.5 and (x["start"] + x["end"]) / 2 < e]


def write_full_text(folder: Path, title, url, segments, parts):
    n = len(parts)
    lines = [title, url or "", ""]
    for k, (s, e) in enumerate(parts, 1):
        lines.append(f"===== Частина {k}/{n}  ({fmt_ts(s)} – {fmt_ts(e)}) =====")
        for x in segments_in(segments, s, e):
            who = {1: "Ч", 2: "Ж"}.get(x.get("speaker"), "")
            lines.append(f"[{fmt_ts(x['start'])}]{' ' + who + ':' if who else ''} {x['text']}")
        lines.append("")
    (folder / "Повний текст.txt").write_text("\n".join(lines), encoding="utf-8")


def write_part_texts(pdir: Path, title, k, n, s, e, segs, hashtags):
    body = [f"{title} — Частина {k}/{n}",
            f"В оригіналі: {fmt_ts(s)} – {fmt_ts(e)} (тривалість {fmt_ts(e - s, False)})", ""]
    for x in segs:
        who = {1: "Ч", 2: "Ж"}.get(x.get("speaker"), "")
        body.append(f"[{fmt_ts(x['start'] - s, False)}]{' ' + who + ':' if who else ''} {x['text']}")
    body += ["", "----- Лише текст -----", " ".join(x["text"] for x in segs)]
    (pdir / "Текст.txt").write_text("\n".join(body), encoding="utf-8")
    (pdir / "Опис для TikTok.txt").write_text(
        f"{title} | Частина {k}/{n}\n{hashtags.strip()}\n", encoding="utf-8")


def extract_audio(src, s, e, out: Path, job: Job, sr=44100, ch=2):
    job.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{s:.3f}", "-i", str(src), "-t", f"{e - s:.3f}",
             "-vn", "-ac", str(ch), "-ar", str(sr), "-c:a", "pcm_s16le", str(out)])


# ---------------------------------------------------------------- головний конвеєр

def process_item(item, opts, log, progress, job: Job) -> Path:
    """item: URL або шлях до файлу. progress(stage_text, fraction)."""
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
        progress("Отримую інформацію…", 0)
        info = fetch_info(url, log)
        title = info.get("title") or "video"
        folder = unique_dir(root, safe_name(title))
        log(f"Завантажую: {title}")
        src = download(url, folder, opts["quality"], log, lambda f: progress("Завантаження", f), job)
    log(f"Папка: {folder}")

    sinfo = ffprobe_info(src)
    start = min(max(0.0, opts.get("trim_start", 0)), sinfo["duration"] - 1)
    end = max(start + 1, sinfo["duration"] - max(0.0, opts.get("trim_end", 0)))

    segments, language = [], lang_hint(opts.get("lang"))
    if opts.get("transcribe", True) and sinfo["audio"]:
        progress("Розпізнавання тексту", 0)
        segments, language = transcribe(src, start, end, opts["model"], opts["lang"], log,
                                        lambda f: progress("Розпізнавання тексту", f), job)
        log(f"Розпізнано фраз: {len(segments)}")

    parts = plan_parts(segments, start, end, opts["mode"], opts["value"])
    n = len(parts)
    log(f"Частин: {n}")

    font = find_font() if opts.get("label") else None
    if font:
        shutil.copyfile(font, folder / "_font.ttf")
    enc_opts = {"vertical": opts.get("vertical"), "label": bool(font), "font": font, "workdir": folder}
    pdirs = []
    for k, (s, e) in enumerate(parts, 1):
        job.check()
        pdir = folder / f"Частина {k:02d}"
        pdir.mkdir(exist_ok=True)
        pdirs.append(pdir)
        out = pdir / f"Частина {k:02d}.mp4"
        log(f"Частина {k}/{n}: {fmt_ts(s)} – {fmt_ts(e)}")
        encode_part(src, s, e, out, k, n, sinfo, enc_opts, job,
                    lambda f, k=k: progress(f"Нарізка {k}/{n}", f))
        if opts.get("covers"):
            make_cover(out, pdir / "Обкладинка.jpg", job)
    for tmp in ("_font.ttf", "_label.txt"):
        (folder / tmp).unlink(missing_ok=True)

    # прибрати голос
    separated = False
    if opts.get("separate") and sinfo["audio"]:
        import separation
        items = []
        for pdir, (s, e) in zip(pdirs, parts):
            wav = pdir / "_audio.wav"
            extract_audio(src, s, e, wav, job)
            items.append({"input": wav, "vocals": pdir / "Голос оригіналу.wav",
                          "instrumental": pdir / "Музика без голосу.wav"})
        try:
            separation.separate(items, opts.get("sep_model"), log,
                                lambda f: progress("Прибираю голос", f), job)
            separated = True
        except Cancelled:
            raise
        except Exception as e:
            log(f"Не вдалося прибрати голос: {str(e)[-500:]}")
        finally:
            for it in items:
                Path(it["input"]).unlink(missing_ok=True)

    # Ч/Ж і тексти
    for k, (pdir, (s, e)) in enumerate(zip(pdirs, parts), 1):
        job.check()
        segs = segments_in(segments, s, e)
        if segs and opts.get("script", True):
            progress("Скрипт для озвучки", k / n)
            vocals = pdir / "Голос оригіналу.wav"
            if separated and vocals.exists():
                audio = load_audio(vocals, 0, e - s, job)
            else:
                audio = load_audio(src, s, e, job)
            voice_script.assign_speakers(segs, audio, s)
            voice_script.write_script(pdir / "Скрипт для озвучки.txt", title, k, n, segs, s, language)
        write_part_texts(pdir, title, k, n, s, e, segs, opts.get("hashtags", ""))

    write_full_text(folder, title, url, segments, parts)
    (folder / "_дані.json").write_text(json.dumps(
        {"title": title, "url": url, "language": language, "parts": parts, "segments": segments},
        ensure_ascii=False, indent=1), encoding="utf-8")
    if opts.get("delete_original") and not is_file:
        src.unlink(missing_ok=True)
    progress("Готово", 1)
    return folder
