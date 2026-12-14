"""Визначення статі голосу (за висотою) і скрипт для Google AI Studio."""
import numpy as np

import core

SR = 16000
FEMALE_HZ = 165.0          # медіана F0 вище → жіночий/дитячий голос
BLOCK_SEC = 60.0           # довжина блоку для AI Studio (довше аудіо там спотворюється)
LANG_NAMES = {"ru": "Russian", "uk": "Ukrainian", "en": "English"}


def f0_track(x: np.ndarray, sr=SR, frame=1024, hop=256, fmin=65.0, fmax=420.0):
    """Груба оцінка висоти тону (автокореляція). Повертає (час_кадрів, f0 або 0)."""
    if x.size < frame:
        return np.zeros(0), np.zeros(0)
    n = 1 + (x.size - frame) // hop
    idx = np.arange(frame)[None, :] + hop * np.arange(n)[:, None]
    tmin, tmax = int(sr / fmax), int(sr / fmin)
    win = np.hanning(frame).astype(np.float32)
    times = (np.arange(n) * hop + frame / 2) / sr
    f0 = np.zeros(n, dtype=np.float32)
    energy_all = np.sqrt((x.astype(np.float32) ** 2).mean()) + 1e-9
    for a in range(0, n, 2000):
        fr = x[idx[a:a + 2000]].astype(np.float32)
        fr = fr - fr.mean(axis=1, keepdims=True)
        rms = np.sqrt((fr ** 2).mean(axis=1))
        spec = np.fft.rfft(fr * win, 2 * frame, axis=1)
        ac = np.fft.irfft(np.abs(spec) ** 2, axis=1)[:, :tmax + 2]
        ac = ac / (ac[:, :1] + 1e-9)
        seg = ac[:, tmin:tmax + 1]
        best = seg.argmax(axis=1)
        peak = seg[np.arange(seg.shape[0]), best]
        tau = best + tmin
        # захист від помилки октави: якщо на половині періоду теж сильний пік — беремо його
        half = tau // 2
        ok_half = half >= tmin
        hv = np.where(ok_half, ac[np.arange(ac.shape[0]), np.clip(half, 0, ac.shape[1] - 1)], 0)
        tau = np.where(ok_half & (hv > 0.95 * peak), half, tau)
        voiced = (peak > 0.45) & (rms > 0.25 * energy_all)
        f0[a:a + 2000] = np.where(voiced, sr / np.maximum(tau, 1), 0)
    return times, f0


def assign_speakers(segments, audio: np.ndarray, offset: float):
    """Додає кожному сегменту 'speaker' (1 чоловік / 2 жінка). audio починається з часу offset."""
    times, f0 = f0_track(audio)
    times = times + offset
    prev = 1
    for s in segments:
        m = (times >= s["start"]) & (times <= s["end"]) & (f0 > 0)
        vals = f0[m]
        if vals.size >= 8:
            med = float(np.median(vals))
            s["f0"] = round(med, 1)
            s["speaker"] = 2 if med > FEMALE_HZ else 1
        else:
            s["speaker"] = prev
        prev = s["speaker"]
    return segments


def build_lines(segments):
    """Об'єднує сусідні фрази одного спікера в репліки."""
    lines = []
    for s in segments:
        sp = s.get("speaker", 1)
        if lines and lines[-1]["speaker"] == sp and s["start"] - lines[-1]["end"] < 2.0 \
                and len(lines[-1]["text"]) < 400:
            lines[-1]["text"] += " " + s["text"]
            lines[-1]["end"] = s["end"]
        else:
            lines.append({"speaker": sp, "start": s["start"], "end": s["end"], "text": s["text"]})
    return lines


def build_blocks(lines, part_start):
    blocks, cur = [], []
    for ln in lines:
        if cur and ln["end"] - cur[0]["start"] > BLOCK_SEC:
            blocks.append(cur)
            cur = []
        cur.append(ln)
    if cur:
        blocks.append(cur)
    return blocks


def write_script(path, title, k, n, segments, part_start, language):
    lang = LANG_NAMES.get(language or "", "Russian")
    lines = build_lines(segments)
    blocks = build_blocks(lines, part_start)
    males = sum(1 for l in lines if l["speaker"] == 1)
    out = [
        f"СКРИПТ ДЛЯ GOOGLE AI STUDIO — {title}, частина {k}/{n}",
        "",
        "ЯК КОРИСТУВАТИСЬ:",
        "1. aistudio.google.com/generate-speech → режим Composer:",
        "   Speaker 1 = ЧОЛОВІЧИЙ голос, «+ Add speech block» → Speaker 2 = ЖІНОЧИЙ голос.",
        "   (Тримайте ті самі голоси для всіх частин ролика.)",
        "2. Перемкніться в режим Text.",
        "3. У поле Scene вставте рядок із розділу SCENE.",
        "4. Кожен БЛОК вставляйте в поле Text окремо → Run → завантажте WAV.",
        "   Назвіть файли «Блок 1.wav», «Блок 2.wav»… і покладіть у цю папку.",
        "5. Чоловік/жінка визначені автоматично за висотою голосу — перевірте.",
        "   Помилка? Просто поміняйте «Speaker 1» ↔ «Speaker 2» у потрібному рядку.",
        "",
        f"Реплік: {len(lines)} (Speaker 1 — {males}, Speaker 2 — {len(lines) - males}), блоків: {len(blocks)}",
        "",
        "SCENE:",
        f"Dramatic audio story narration in {lang}. Natural, expressive, emotional storytelling. "
        f"Read only the spoken lines; never read the speaker labels.",
        "",
    ]
    for b, blk in enumerate(blocks, 1):
        a, e = blk[0]["start"] - part_start, blk[-1]["end"] - part_start
        out.append(f"===== БЛОК {b}  ({core.fmt_ts(a, False)} – {core.fmt_ts(e, False)}) =====")
        for ln in blk:
            out.append(f"Speaker {ln['speaker']}: {ln['text']}")
        out.append("")
    path.write_text("\n".join(out), encoding="utf-8")
    return blocks
