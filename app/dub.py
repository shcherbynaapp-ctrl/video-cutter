"""Переозвучка: репліки за мовцями, підгонка в такт, зведення, фінальне кодування."""
import re
import subprocess
import textwrap
from pathlib import Path

import numpy as np

import core
import voice_script

SR = 48000
FEMALE_HZ = 165.0

_venc_cache = []


def video_encoder():
    """Аргументи ffmpeg для кодування відео: NVENC, якщо працює, інакше libx264."""
    if not _venc_cache:
        nv = ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "21", "-b:v", "0",
              "-maxrate", "14M", "-bufsize", "28M"]
        try:
            r = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=320x240:d=0.2"] + nv +
                               ["-f", "null", "-"], capture_output=True, creationflags=core.NO_WINDOW, timeout=60)
            ok = r.returncode == 0
        except Exception:
            ok = False
        _venc_cache.append(nv if ok else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"])
    return list(_venc_cache[0])


def read_audio(path, sr=SR, ch=1, start=None, dur=None):
    cmd = ["ffmpeg", "-nostdin", "-v", "error"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path)]
    if dur is not None:
        cmd += ["-t", f"{dur:.3f}"]
    cmd += ["-vn", "-ac", str(ch), "-ar", str(sr), "-f", "f32le", "-"]
    r = subprocess.run(cmd, capture_output=True, creationflags=core.NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError("Не вдалося прочитати звук: " + r.stderr.decode("utf-8", "ignore")[-300:])
    a = np.frombuffer(r.stdout, dtype=np.float32).copy()
    return a.reshape(-1, ch) if ch > 1 else a


def write_wav(path, a, sr=SR):
    ch = 1 if a.ndim == 1 else a.shape[1]
    r = subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", str(ch),
                        "-i", "-", "-c:a", "pcm_s16le", str(path)],
                       input=np.ascontiguousarray(a, dtype=np.float32).tobytes(), capture_output=True,
                       creationflags=core.NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError("Не вдалося записати звук: " + r.stderr.decode("utf-8", "ignore")[-300:])


def atempo(a, tempo, sr=SR):
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", "-",
                        "-filter:a", f"atempo={tempo:.4f}", "-f", "f32le", "-"],
                       input=a.astype(np.float32).tobytes(), capture_output=True, creationflags=core.NO_WINDOW)
    return np.frombuffer(r.stdout, dtype=np.float32).copy() if r.returncode == 0 and r.stdout else a


# ---------------------------------------------------------------- репліки

def build_lines(segments, labels=None):
    """Слова → репліки: розріз при зміні голосу, на довгій паузі, після речення з паузою.
    labels — номер голосу (0..k-1) на кожне слово в порядку segments/words."""
    words = []
    for s in segments:
        ws = s.get("words") or [{"start": s["start"], "end": s["end"], "word": " " + s["text"]}]
        words.extend(ws)
    if labels is None or len(labels) != len(words):
        labels = [0] * len(words)
    lines = []
    for w, lab in zip(words, labels):
        txt = w["word"]
        if lines:
            ln = lines[-1]
            gap = w["start"] - ln["end"]
            sent_end = bool(re.search(r"[.!?…]$", ln["text"].strip()))
            new = (lab != ln["speaker"] or gap > 1.2 or (sent_end and gap > 0.5)
                   or (sent_end and ln["end"] - ln["start"] > 12) or ln["end"] - ln["start"] > 22)
            if not new:
                ln["text"] += txt
                ln["end"] = w["end"]
                continue
        lines.append({"speaker": lab, "start": w["start"], "end": w["end"], "text": txt})
    for i, ln in enumerate(lines, 1):
        ln["id"] = i
        ln["speaker"] = int(ln["speaker"]) + 1
        ln["text"] = re.sub(r"\s+", " ", ln["text"]).strip()
        ln["start"], ln["end"] = round(ln["start"], 3), round(ln["end"], 3)
    return [ln for ln in lines if ln["text"]]


_RU_STOP = {"пол", "стол", "дел", "мел", "зал", "мол", "тыл", "вол", "кол", "сал"}


def text_gender_votes(lines):
    """Рід за мовою: «я искал/шукав» → чоловік, «я ждала/чекала» → жінка. {мовець: +чол / −жін}."""
    votes = {}
    pat = re.compile(r"\bя\s+(?:(?:так|уже|вже|же|ведь|не|ни|все|всё|тоже|теж|сама?|только|тільки|просто|"
                     r"давно|долго|довго|сегодня|сьогодні|вчера|вчора|ещё|ще|тебя|тебе|тобі|его|її|её|его)\s+){0,3}"
                     r"([а-яёіїєґ]{2,}?)(лась|лася|ла|лся|вся|л|в)\b", re.I)
    for ln in lines:
        for m in pat.finditer(ln["text"]):
            stem, end = m.group(1).lower(), m.group(2).lower()
            if (stem + end) in _RU_STOP:
                continue
            if end in ("в", "вся") and not re.search(r"[аяиуі]$", stem):
                continue  # укр. «шукав», «чекав»: перед «в» голосна
            v = -1 if end in ("ла", "лась", "лася") else 1
            votes[ln["speaker"]] = votes.get(ln["speaker"], 0) + v
    return votes


def speaker_genders(lines, audio16k, offset):
    """{номер: 'male'|'female'} за медіаною висоти тону всіх реплік мовця."""
    out, unsure = {}, set()
    for sp in sorted({ln["speaker"] for ln in lines}):
        mine = sorted([ln for ln in lines if ln["speaker"] == sp], key=lambda x: x["start"] - x["end"])[:60]
        chunks, tot = [], 0.0
        for ln in mine:
            a = int((ln["start"] - offset) * 16000)
            b = int((ln["end"] - offset) * 16000)
            if b > a > 0:
                chunks.append(audio16k[a:b])
                tot += (b - a) / 16000
            if tot > 90:
                break
        g = "male"
        sure = False
        if chunks:
            _, f0 = voice_script.f0_track(np.concatenate(chunks))
            v = f0[f0 > 0]
            if v.size > 20:
                sure = True
                g = "female" if float(np.median(v)) > FEMALE_HZ else "male"
        out[sp] = g
        if not sure:
            unsure.add(sp)
    for sp, v in text_gender_votes(lines).items():
        if abs(v) >= 2 or (v and sp in unsure):
            out[sp] = "male" if v > 0 else "female"
    return out


def assign_voices(genders, male_first, female_first):
    from ai import FEMALE_VOICES, MALE_VOICES
    males = [male_first] + [v for v in MALE_VOICES if v != male_first]
    fems = [female_first] + [v for v in FEMALE_VOICES if v != female_first]
    out, mi, fi = {}, 0, 0
    for sp in sorted(genders):
        if genders[sp] == "female":
            out[sp] = fems[fi % len(fems)]
            fi += 1
        else:
            out[sp] = males[mi % len(males)]
            mi += 1
    return out


def lines_text(lines, genders):
    g = {"male": "Ч", "female": "Ж"}
    return "\n".join(f"[{ln['id']}] S{ln['speaker']} ({g.get(genders.get(ln['speaker']), '?')})"
                     f"{' <' + ln['emotion'] + '>' if ln.get('emotion') else ''}: {ln['text']}" for ln in lines)


def parse_lines_text(txt, lines):
    """Зворотний розбір «[id] S1 (Ч): текст» після ручної перевірки."""
    by_id = {ln["id"]: ln for ln in lines}
    for row in txt.splitlines():
        m = re.match(r"\s*\[(\d+)\]\s*S(\d+)(?:\s*\([^)]*\))?(?:\s*<(\w+)>)?\s*:\s*(.*)$", row)
        if m and int(m.group(1)) in by_id:
            ln = by_id[int(m.group(1))]
            ln["speaker"] = int(m.group(2))
            if m.group(3):
                ln["emotion"] = m.group(3).lower()
            if m.group(4).strip():
                ln["text"] = m.group(4).strip()
    return lines


# ---------------------------------------------------------------- зведення частини

def _norm(w, target_db=-19.0):
    rms = float(np.sqrt(np.mean(w ** 2))) if w.size else 0
    if rms < 1e-5:
        return w
    w = w * (10 ** (target_db / 20) / rms)
    pk = float(np.abs(w).max())
    return w * (0.97 / pk) if pk > 0.97 else w


def wav_seconds(path):
    import wave
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return 0.0


def slots(plines, s, e):
    """Скільки секунд є на кожну репліку частини: до початку наступної (або кінця частини)."""
    out = {}
    for i, ln in enumerate(plines):
        nxt = plines[i + 1]["start"] if i + 1 < len(plines) else e
        out[ln["id"]] = max(0.4, nxt - ln["start"] - 0.08)
    return out


MAX_TEMPO = 1.1      # непомітне прискорення
HARD_TEMPO = 1.25    # лише якщо інакше не влазить зовсім


def fit_part(plines, s, e, tts_wavs, log):
    """Розставляє репліки на місця оригіналу без зупинки відео.
    Повертає (голос[mono], [], тривалість) — відео не заморожується."""
    total = e - s
    places, cursor, late, fast = [], 0.0, 0, 0
    for i, ln in enumerate(plines):
        p = tts_wavs.get(ln["id"])
        if not p or not Path(p).exists():
            continue
        w = _norm(read_audio(p))
        rel = max(0.0, ln["start"] - s)
        start = max(rel, cursor + 0.04)
        if start - rel > 0.25:
            late += 1
        nxt = (plines[i + 1]["start"] - s) if i + 1 < len(plines) else total
        avail = max(0.3, min(nxt, total) - start - 0.06)
        d = w.size / SR
        if d > avail * 1.01:
            tempo = min(MAX_TEMPO, d / avail)
            if d / tempo > avail + 0.35:   # не влазить навіть з паузою → трохи швидше
                tempo = min(HARD_TEMPO, d / avail)
                fast += 1
            w = atempo(w, tempo)
            d = w.size / SR
        if start + d > total:              # кінець частини: не обрізати слова
            tempo = min(1.35, d / max(0.3, total - start))
            if tempo > 1.01:
                w = atempo(w, tempo)
            fade = min(w.size, int(0.08 * SR))
            w = w[:int(max(0.0, total - start) * SR)]
            if w.size > fade:
                w[-fade:] *= np.linspace(1, 0, fade, dtype=np.float32)
            d = w.size / SR
        places.append((start, w))
        cursor = start + d
    voice = np.zeros(int(total * SR) + SR, dtype=np.float32)
    for t, w in places:
        a = int(t * SR)
        b = min(voice.size, a + w.size)
        voice[a:b] += w[:b - a]
    if late or fast:
        log(f"  підгонка: зсунуто {late}, прискорено понад {MAX_TEMPO}× — {fast}")
    return voice[:int(total * SR)], [], total


def stretch_music(music, freezes, total):
    """Вставляє тишу з плавними краями в місця заморозок."""
    if music is None:
        return np.zeros((int(total * SR), 2), np.float32)
    if not freezes:
        out = music
    else:
        pieces, prev = [], 0
        fade = int(0.06 * SR)
        for t, d in freezes:
            a = min(music.shape[0], int(t * SR))
            seg = music[prev:a].copy()
            if seg.shape[0] > fade:
                seg[-fade:] *= np.linspace(1, 0, fade, dtype=np.float32)[:, None]
            if prev > 0 and seg.shape[0] > fade:
                seg[:fade] *= np.linspace(0, 1, fade, dtype=np.float32)[:, None]
            pieces += [seg, np.zeros((int(d * SR), 2), np.float32)]
            prev = a
        last = music[prev:].copy()
        if last.shape[0] > fade:
            last[:fade] *= np.linspace(0, 1, fade, dtype=np.float32)[:, None]
        pieces.append(last)
        out = np.concatenate(pieces)
    n = int(total * SR)
    if out.shape[0] < n:
        out = np.concatenate([out, np.zeros((n - out.shape[0], 2), np.float32)])
    return out[:n]


def _wrap_title(title, width):
    lines = textwrap.wrap(title, width=width)[:3]
    return lines or [title[:width]]


def render(src, s, e, out_path: Path, workdir: Path, opts, job, progress, audio_wav=None, freezes=(),
           total=None, title=None):
    """Кодує частину: заморозки кадру, 9:16, назва-гачок у перші 3 с, звук з audio_wav (з loudnorm)."""
    dur = e - s
    total = total or dur
    vertical = opts.get("vertical", True)
    chain = []
    if freezes:
        pts = [0.0] + [f[0] for f in freezes] + [dur]
        n = len(pts) - 1
        chain.append("[0:v]split=%d%s" % (n, "".join(f"[s{i}]" for i in range(n))))
        for i in range(n):
            pad = f",tpad=stop_mode=clone:stop_duration={freezes[i][1]:.3f}" if i < len(freezes) else ""
            chain.append(f"[s{i}]trim=start={pts[i]:.3f}:end={pts[i + 1]:.3f},setpts=PTS-STARTPTS{pad}[p{i}]")
        chain.append("".join(f"[p{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vc]")
        vin = "[vc]"
    else:
        vin = "[0:v]"
    if vertical:
        chain.append(f"{vin}split[a][b];"
                     "[a]scale=540:960:force_original_aspect_ratio=increase,crop=540:960,boxblur=20:2,"
                     "scale=1080:1920,setsar=1[bg];"
                     "[b]scale=1080:1920:force_original_aspect_ratio=decrease,setsar=1[fg];"
                     "[bg][fg]overlay=(W-w)/2:(H-h)/2[v0]")
        out_h = 1920
    else:
        chain.append(f"{vin}scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1[v0]")
        out_h = 720
    last = "v0"
    font = opts.get("font")
    if font:
        labels = []
        if title:
            rows = _wrap_title(title.upper(), 16 if vertical else 32)
            span = 1000 if vertical else 1200
            fs = min(84 if vertical else max(28, int(out_h * 0.07)),
                     int(span / (max(len(r) for r in rows) * 0.85)))
            y0 = int(out_h * 0.13)
            for i, row in enumerate(rows):
                (workdir / f"_t{i}.txt").write_text(row, encoding="utf-8")
                labels.append(f"drawtext=fontfile=_font.ttf:textfile=_t{i}.txt:fontsize={fs}:fontcolor=#FFE14D:"
                              f"borderw={max(3, fs // 12)}:bordercolor=black:box=1:boxcolor=black@0.45:boxborderw={fs // 5}:"
                              f"x=(w-tw)/2:y={y0 + i * int(fs * 1.18)}:enable='lt(t,3)'")
        if opts.get("label_text"):
            (workdir / "_label.txt").write_text(opts["label_text"], encoding="utf-8")
            fs2 = max(24, int(out_h * (0.03 if vertical else 0.05)))
            labels.append(f"drawtext=fontfile=_font.ttf:textfile=_label.txt:fontsize={fs2}:fontcolor=white:"
                          f"borderw={max(2, fs2 // 14)}:bordercolor=black@0.85:x=(w-tw)/2:y=h*0.06")
        if labels:
            chain.append(f"[v0]{','.join(labels)}[v1]")
            last = "v1"
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-progress", "pipe:1", "-nostats",
           "-ss", f"{s:.3f}", "-t", f"{dur:.3f}", "-i", str(src)]
    if audio_wav:
        cmd += ["-i", str(audio_wav)]
        chain.append("[1:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[aout]")
        amap = ["-map", "[aout]"]
    elif opts.get("has_audio", True):
        chain.append("[0:a:0]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[aout]")
        amap = ["-map", "[aout]"]
    else:
        amap = []
    cmd += ["-filter_complex", ";".join(chain), "-map", f"[{last}]"] + amap
    if amap:
        cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    cmd += video_encoder() + ["-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out_path)]
    job.run(cmd, cwd=str(workdir), on_progress=progress, total=total)
    for p in list(workdir.glob("_t?.txt")) + [workdir / "_label.txt"]:
        p.unlink(missing_ok=True)
