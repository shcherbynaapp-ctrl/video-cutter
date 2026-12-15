"""Робочий процес ШІ. Запускається в окремому середовищі gpu_env (PyTorch):

    python ai_worker.py <команда> <job.json>

Команди: speakers | rewrite | tts | clean_subs. Кожна завантажує свою модель,
обробляє і завершується — пам'ять відеокарти звільняється між етапами.
Протокол виводу: «LOG текст», «PROGRESS i n». Результат — JSON у job["result"].
"""
import json
import os
import re
import subprocess
import sys
import time


def log(m):
    print("LOG " + str(m).replace("\n", " ")[:400], flush=True)


def prog(i, n):
    print(f"PROGRESS {i} {max(1, n)}", flush=True)


def patch_speechbrain():
    """speechbrain LazyModule + inspect у вбудованому Python Windows → нескінченна рекурсія.
    Їхня перевірка шукає '/inspect.py', а там шлях з '\\' або в zip. Перевіряємо за basename."""
    import speechbrain.utils.importutils as iu

    def wrap(cls):
        orig = cls.__dict__["ensure_module"]

        def ensure_module(self, stacklevel, _orig=orig):
            f = sys._getframe(1)
            for _ in range(8):
                if f is None:
                    break
                if os.path.basename(f.f_code.co_filename) == "inspect.py":
                    raise AttributeError("lazy module")
                f = f.f_back
            return _orig(self, stacklevel + 1)
        cls.ensure_module = ensure_module

    for v in list(vars(iu).values()):
        if isinstance(v, type) and issubclass(v, iu.LazyModule) and "ensure_module" in v.__dict__:
            wrap(v)


def device():
    import torch
    return "cuda" if torch.cuda.is_available() else "cpu"


def save(job, obj):
    with open(job["result"], "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


# ================================================================ хто говорить

def cmd_speakers(job):
    import numpy as np
    import torch
    sr = 16000
    x = np.fromfile(job["audio"], dtype=np.float32)
    words = job["words"]                       # [[start, end], ...] від початку аудіо
    spans = job["spans"]                       # [[start, end], ...] фрази
    win, hop = 1.5, 0.75
    wins = []
    for s, e in spans:
        if e - s < 0.5:
            continue
        t = s
        while True:
            a, b = t, min(t + win, e)
            if b - a >= 0.5:
                wins.append((a, b))
            if t + win >= e:
                break
            t += hop
    if len(wins) < 4:
        save(job, {"labels": [0] * len(words), "k": 1})
        return
    dev = device()
    import torchaudio
    if not hasattr(torchaudio, "list_audio_backends"):  # новий torchaudio без цієї функції
        torchaudio.list_audio_backends = lambda: ["soundfile"]
    patch_speechbrain()
    from speechbrain.inference.speaker import EncoderClassifier
    kw = {}
    try:
        from speechbrain.utils.fetching import LocalStrategy
        kw["local_strategy"] = LocalStrategy.COPY   # Windows: без символьних посилань
    except ImportError:
        pass
    log(f"Модель голосів (ECAPA), вікон: {len(wins)}, {dev}")
    enc = EncoderClassifier.from_hparams(source="speechbrain/spkrec-ecapa-voxceleb",
                                         savedir=os.path.join(job["model_dir"], "ecapa"),
                                         run_opts={"device": dev}, **kw)
    L = int(win * sr)
    embs = []
    bs = 64 if dev == "cuda" else 16
    for i in range(0, len(wins), bs):
        chunk = wins[i:i + bs]
        batch = np.zeros((len(chunk), L), dtype=np.float32)
        lens = np.zeros(len(chunk), dtype=np.float32)
        for j, (a, b) in enumerate(chunk):
            seg = x[int(a * sr):int(b * sr)][:L]
            batch[j, :seg.size] = seg
            lens[j] = max(seg.size, 1) / L
        with torch.no_grad():
            e = enc.encode_batch(torch.from_numpy(batch).to(dev), torch.from_numpy(lens).to(dev))
        embs.append(e.squeeze(1).float().cpu().numpy())
        prog(min(len(wins), i + bs), len(wins))
    E = np.concatenate(embs)
    E = E / (np.linalg.norm(E, axis=1, keepdims=True) + 1e-9)

    from sklearn.cluster import AgglomerativeClustering
    from sklearn.metrics import silhouette_score
    rng = np.random.default_rng(0)
    n = len(E)
    sub_idx = rng.choice(n, 2500, replace=False) if n > 2500 else np.arange(n)
    sub = E[sub_idx]
    best_k, best_s, best_lab = 1, -1.0, None
    for k in range(2, min(int(job.get("max_speakers", 4)), len(sub) - 1) + 1):
        lab = AgglomerativeClustering(n_clusters=k, metric="cosine", linkage="average").fit_predict(sub)
        if np.bincount(lab).min() < max(3, 0.03 * len(sub)):
            continue
        s = float(silhouette_score(sub, lab, metric="cosine"))
        log(f"  {k} голоси: якість поділу {s:.3f}")
        if s > best_s:
            best_k, best_s, best_lab = k, s, lab
    if best_lab is None or best_s < 0.08:
        labels = np.zeros(n, dtype=int)
        best_k = 1
    else:
        C = np.stack([sub[best_lab == c].mean(0) for c in range(best_k)])
        C = C / np.linalg.norm(C, axis=1, keepdims=True)
        labels = (E @ C.T).argmax(1)
        # згладжування: вікно 3 у межах однієї фрази
        sm = labels.copy()
        for i in range(1, n - 1):
            if labels[i - 1] == labels[i + 1] != labels[i] and wins[i + 1][0] - wins[i - 1][1] < 0.1:
                sm[i] = labels[i - 1]
        labels = sm
    # перенумерація за часом мовлення (0 — найбільше говорить)
    talk = np.bincount(labels, minlength=best_k)
    order = np.argsort(-talk)
    remap = {int(c): r for r, c in enumerate(order)}
    labels = np.array([remap[int(c)] for c in labels])
    centers = np.array([(a + b) / 2 for a, b in wins])
    starts = np.array([a for a, b in wins])
    ends = np.array([b for a, b in wins])
    out = []
    for ws, we in words:
        m = (ws + we) / 2
        inside = np.where((starts <= m) & (ends >= m))[0]
        if inside.size:
            j = inside[np.abs(centers[inside] - m).argmin()]
        else:
            j = int(np.abs(centers - m).argmin())
        out.append(int(labels[j]))
    log(f"Голосів знайдено: {best_k}")
    save(job, {"labels": out, "k": int(best_k)})


# ================================================================ переписування тексту

def load_llm(job):
    import torch
    import transformers
    from transformers import AutoModelForCausalLM, AutoTokenizer
    dev = device()
    if job.get("small"):
        mid = "Qwen/Qwen3-0.6B"
    elif dev == "cuda":
        mid = job.get("llm_model") or "unsloth/Qwen3-14B-bnb-4bit"
    else:
        mid = "Qwen/Qwen3-1.7B"
    log(f"Мовна модель: {mid} ({dev}). Перший раз — завантаження кількох ГБ…")
    tok = AutoTokenizer.from_pretrained(mid)
    dt = torch.bfloat16 if dev == "cuda" else torch.float32
    kw = {"device_map": "cuda:0" if dev == "cuda" else "cpu"}
    ver = tuple(int(v) for v in re.findall(r"\d+", transformers.__version__)[:2])
    kw["dtype" if ver >= (4, 56) else "torch_dtype"] = dt
    model = AutoModelForCausalLM.from_pretrained(mid, **kw)
    model.eval()
    return tok, model


def chat(tok, model, system, user, max_new):
    import torch
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    try:
        text = tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True, enable_thinking=False)
    except TypeError:
        text = tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
    ids = tok(text, return_tensors="pt").to(model.device)
    with torch.no_grad():
        out = model.generate(**ids, max_new_tokens=max_new, do_sample=True, temperature=0.7, top_p=0.8,
                             top_k=20, repetition_penalty=1.05, pad_token_id=tok.eos_token_id)
    ans = tok.decode(out[0][ids["input_ids"].shape[1]:], skip_special_tokens=True)
    return re.sub(r"<think>.*?</think>", "", ans, flags=re.S).strip()


def parse_json(ans):
    ans = re.sub(r"^```(?:json)?|```$", "", ans.strip(), flags=re.M).strip()
    a, b = ans.find("{"), ans.rfind("}")
    if a < 0 or b <= a:
        raise ValueError("немає JSON")
    return json.loads(ans[a:b + 1])


REWRITE_SYS = """You are a professional dialogue editor and dubbing script writer.
The input is a machine-translated, speech-recognized transcript of a {lang} dub of a drama.
Rewrite each line into natural, vivid, grammatically correct {lang} that a voice actor can read aloud.
Rules:
- Output ONLY JSON: {{"lines": [{{"id": <id>, "speaker": <number>, "emotion": "<emotion>", "text": "<new text>"}}]}}
- Exactly the same ids, same count, same order. Never merge, split, drop or add lines.
- Keep the meaning and plot. Fix recognition errors, clumsy translation, wrong genders and word forms.
- HARD LIMIT: each new text must have at most "max_chars" characters (spaces included), because it is
  dubbed into exactly the same time slot and the video must not stop. If the meaning does not fit,
  say it shorter in your own words (drop filler words, use shorter synonyms). Do not go far below the limit
  either: aim for 75-100% of max_chars.
- "emotion": how the actor should say this line, one of: {emotions}. Judge from the content and context.
- "speaker" is the voice number. Keep it, unless the content clearly shows the line belongs
  to another listed speaker (e.g. a man is addressed as "sister"). Use only listed speakers.
- No stage directions, no speaker names inside the text, no emojis. Write numbers as words."""

GENDER_SYS = """You get dialogue lines in {lang} grouped by voice number, plus a guess from voice pitch.
Decide for each voice whether the character is male or female, using grammar (gendered verb and adjective
forms about oneself), how others address them, and the pitch guess only as a weak hint.
Output ONLY JSON like {{"1": "male", "2": "female"}} with every voice number."""

SEO_SYS = """You write TikTok metadata in {lang} for parts of a drama series.
Output ONLY JSON: {{"title": "...", "description": "...", "hashtags": ["#...", "#..."]}}
- title: a short intriguing hook (max 60 characters), no hashtags, no quotes, no clickbait lies.
- description: 1-2 sentences about what happens in this part, with a question to viewers.
- hashtags: 3-5 narrow relevant hashtags (genre, theme), no generic #fyp."""


EMOTIONS = ["neutral", "angry", "shouting", "whisper", "sad", "crying", "happy", "laughing", "tender",
            "scared", "surprised", "cold", "excited", "pleading"]

SHORTEN_SYS = """You shorten dubbing lines in {lang}. Each line is too long for its time slot.
Rewrite each line so that it has at most "max_chars" characters (spaces included), keeping the meaning,
the tone and natural spoken {lang}. Drop filler words, use shorter synonyms, simplify.
Output ONLY JSON: {{"lines": [{{"id": <id>, "text": "<shorter text>"}}]}} with the same ids."""


def cmd_shorten(job):
    lang = job.get("language_name", "Russian")
    lines = job["lines"]           # [{id, text, max_chars, context}]
    tok, model = load_llm(job)
    out = {}
    CH = 15
    for i in range(0, len(lines), CH):
        ch = lines[i:i + CH]
        payload = {"lines": [{"id": l["id"], "max_chars": l["max_chars"], "text": l["text"]} for l in ch]}
        for attempt in range(2):
            try:
                j = parse_json(chat(tok, model, SHORTEN_SYS.format(lang=lang),
                                    json.dumps(payload, ensure_ascii=False),
                                    sum(len(l["text"]) for l in ch) + 40 * len(ch) + 100))
                for x in j["lines"]:
                    t = str(x.get("text", "")).strip()
                    lid = int(x["id"])
                    src = next((l for l in ch if l["id"] == lid), None)
                    if src and t and len(t) < len(src["text"]) and len(t) > 0.3 * len(src["text"]):
                        out[str(lid)] = t
                break
            except Exception as e:
                log(f"  скорочення: повтор ({e})")
        prog(min(len(lines), i + CH), len(lines))
    log(f"  скорочено реплік: {len(out)} з {len(lines)}")
    save(job, {"lines": out})


def cmd_rewrite(job):
    lang = job.get("language_name", "Russian")
    lines = job["lines"]           # [{id, speaker, text}]
    speakers = job["speakers"]     # {"1": "male", ...}
    tok, model = load_llm(job)
    # стать мовців за змістом (дієслова, звертання) — надійніше за висоту голосу
    glines = job.get("gender_lines") or lines
    if job.get("decide_genders", True) and len(glines) >= 4:
        sample = {}
        for l in glines:
            if len(sample.setdefault(str(l["speaker"]), [])) < 25:
                sample[str(l["speaker"])].append(l["text"])
        try:
            j = parse_json(chat(tok, model, GENDER_SYS.format(lang=lang),
                                json.dumps({"voice_pitch_guess": speakers, "lines_by_speaker": sample},
                                           ensure_ascii=False), 200))
            for k, v in j.items():
                if str(k) in speakers and str(v).lower() in ("male", "female"):
                    if speakers[str(k)] != str(v).lower():
                        log(f"  голос {k}: за змістом — {v}")
                    speakers[str(k)] = str(v).lower()
        except Exception as e:
            log(f"  стать за змістом не визначено ({e})")
    spk_desc = ", ".join(f"{k} = {v}" for k, v in speakers.items())
    sys_rw = REWRITE_SYS.format(lang=lang, emotions=", ".join(EMOTIONS))
    out = {}
    CH = 20
    chunks = [lines[i:i + CH] for i in range(0, len(lines), CH)]
    total = len(chunks) + len(job.get("parts", []))
    done = 0
    prev = []
    for ch in chunks:
        payload = {"title": job.get("title", ""), "speakers": spk_desc,
                   "previous_lines_for_context": prev[-4:],
                   "lines": [{"id": l["id"], "speaker": l["speaker"], "max_chars": l.get("max_chars", 200),
                              "text": l["text"]} for l in ch]}
        chars = sum(len(l["text"]) for l in ch)
        max_new = int(chars * 0.9) + 40 * len(ch) + 200
        res = None
        for attempt in range(2):
            try:
                ans = chat(tok, model, sys_rw, json.dumps(payload, ensure_ascii=False), max_new)
                j = parse_json(ans)
                got = {int(x["id"]): x for x in j["lines"]}
                if set(got) != {l["id"] for l in ch}:
                    raise ValueError(f"інші id ({len(got)} з {len(ch)})")
                res = got
                break
            except Exception as e:
                log(f"  повтор блоку ({e})")
        valid_spk = {int(k) for k in speakers}
        for l in ch:
            new = (res or {}).get(l["id"])
            txt = str(new.get("text", "")).strip() if new else ""
            if not txt or len(txt) < 0.3 * len(l["text"]):
                txt = l["text"]
            emo = str((new or {}).get("emotion", "neutral")).strip().lower()
            if emo not in EMOTIONS:
                emo = "neutral"
            spk = l["speaker"]
            try:
                if new and int(new.get("speaker")) in valid_spk:
                    spk = int(new.get("speaker"))
            except (TypeError, ValueError):
                pass
            out[l["id"]] = {"text": txt, "speaker": spk, "emotion": emo}
            prev.append({"speaker": spk, "text": txt})
        done += 1
        prog(done, total)
    seo = []
    sys_seo = SEO_SYS.format(lang=lang)
    for p in job.get("parts", []):
        body = " ".join(out[i]["text"] for i in p["ids"] if i in out)[:2500]
        item = {}
        for attempt in range(2):
            try:
                j = parse_json(chat(tok, model, sys_seo,
                                    json.dumps({"series": job.get("title", ""), "part": p["n"],
                                                "text": body}, ensure_ascii=False), 300))
                tags = [("#" + re.sub(r"[#\s]+", "", t)) for t in j.get("hashtags", []) if str(t).strip("# ")]
                item = {"title": str(j.get("title", "")).strip().strip('"«»')[:70],
                        "description": str(j.get("description", "")).strip(), "hashtags": tags[:5]}
                if item["title"]:
                    break
            except Exception as e:
                log(f"  опис частини {p['n']}: повтор ({e})")
        seo.append(item)
        done += 1
        prog(done, total)
    save(job, {"lines": {str(k): v for k, v in out.items()}, "seo": seo, "genders": speakers})


# ================================================================ озвучка

LANG_TTS = {"ru": "Russian", "en": "English", "uk": "Russian", "de": "German", "fr": "French",
            "es": "Spanish", "it": "Italian", "pt": "Portuguese", "ja": "Japanese", "ko": "Korean",
            "zh": "Chinese"}


def cmd_tts(job):
    import numpy as np
    import soundfile as sf
    import torch
    from qwen_tts import Qwen3TTSModel
    dev = device()
    mid = ("Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice" if job.get("small") or dev == "cpu"
           else "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice")
    log(f"Модель озвучки: {mid} ({dev}). Перший раз — завантаження…")
    kw = {"device_map": "cuda:0" if dev == "cuda" else "cpu",
          "dtype": torch.bfloat16 if dev == "cuda" else torch.float32, "attn_implementation": "sdpa"}
    try:
        model = Qwen3TTSModel.from_pretrained(mid, **kw)
    except TypeError:
        kw["torch_dtype"] = kw.pop("dtype")
        model = Qwen3TTSModel.from_pretrained(mid, **kw)
    lang = LANG_TTS.get(job.get("language", "ru"), "Russian")
    items = [it for it in job["items"] if not os.path.exists(it["out"])]
    n_all = len(job["items"])
    done = n_all - len(items)
    bs = int(job.get("batch", 4 if dev == "cuda" else 1))
    t0 = time.time()
    for i in range(0, len(items), bs):
        b = items[i:i + bs]
        try:
            wavs, sr = model.generate_custom_voice(
                text=[x["text"] for x in b], language=[lang] * len(b),
                speaker=[x["voice"] for x in b], instruct=[x["instruct"] for x in b])
        except Exception as e:
            if len(b) == 1:
                raise
            log(f"  пакет не вдався ({e}), по одній")
            wavs = []
            for x in b:
                w, sr = model.generate_custom_voice(text=x["text"], language=lang, speaker=x["voice"],
                                                    instruct=x["instruct"])
                wavs.append(w[0])
        for x, w in zip(b, wavs):
            sf.write(x["out"], np.asarray(w, dtype=np.float32).reshape(-1), sr)
        done += len(b)
        prog(done, n_all)
        if i == 0:
            log(f"  перша репліка за {time.time() - t0:.1f} с")
    save(job, {"ok": True})


# ================================================================ прибрати субтитри / ватермарки

def _boxes(ocr, img):
    import numpy as np
    res, _ = ocr(img, use_det=True, use_cls=False, use_rec=False)
    out = []
    for r in res or []:
        try:  # лише рамка [[x,y]*4] або [рамка, текст, оцінка]
            p = np.asarray(r, dtype=np.float32).reshape(-1, 2)
        except (ValueError, TypeError):
            p = np.asarray(r[0], dtype=np.float32).reshape(-1, 2)
        x0, y0 = p.min(0)
        x1, y1 = p.max(0)
        out.append((float(x0), float(y0), float(x1), float(y1)))
    return out


def _make_ocr():
    """RapidOCR (лише детекція) — на відеокарті, якщо onnxruntime бачить CUDA."""
    from rapidocr_onnxruntime import RapidOCR
    try:
        import onnxruntime as ort
        if "CUDAExecutionProvider" in ort.get_available_providers():
            try:
                o = RapidOCR(det_use_cuda=True)
                log("Пошук тексту: відеокарта")
                return o
            except TypeError:
                pass
    except Exception:
        pass
    log("Пошук тексту: процесор")
    return RapidOCR()


def _gpu_fill(img, hole):
    """Заповнення дір «push-pull» на відеокарті. img (B,3,H,W) 0..1, hole (B,1,H,W) 1 = замалювати."""
    import torch.nn.functional as F
    known = 1.0 - hole
    pyr = [(img * known, known)]
    x, w = pyr[0]
    while min(x.shape[-2:]) > 4:
        x = F.avg_pool2d(x, 2, ceil_mode=True)
        w = F.avg_pool2d(w, 2, ceil_mode=True)
        pyr.append((x, w))
    x, w = pyr[-1]
    cur = x / (w + 1e-6)
    for x, w in reversed(pyr[:-1]):
        up = F.interpolate(cur, size=x.shape[-2:], mode="bilinear", align_corners=False)
        a = (w * 1.5).clamp(0, 1)
        cur = (x / (w + 1e-6)) * a + up * (1 - a)
    return img * known + cur * hole


def cmd_clean_subs(job):
    import numpy as np
    import torch
    import torch.nn.functional as F
    ff, src, dst = job["ffmpeg"], job["src"], job["out"]
    W, H, fps, dur = int(job["width"]), int(job["height"]), float(job["fps"]), float(job["duration"])
    NW = 0x08000000 if os.name == "nt" else 0
    dev = device()
    ocr = _make_ocr()
    AW = 960
    sc = AW / W
    AH = int(round(H * sc / 2) * 2)
    # ---- прохід 1: вибірка кадрів — де є текст
    n_s = int(min(240, max(24, dur / 1.5)))
    gh, gw = AH // 8 + 1, AW // 8 + 1
    occ = np.zeros((gh, gw), np.float32)
    hits = 0
    for i in range(n_s):
        t = dur * (i + 0.5) / n_s
        raw = subprocess.run([ff, "-v", "error", "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1",
                              "-vf", f"scale={AW}:{AH}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                             capture_output=True, creationflags=NW).stdout
        if len(raw) < AW * AH * 3:
            continue
        img = np.frombuffer(raw[:AW * AH * 3], np.uint8).reshape(AH, AW, 3)
        bx = [b for b in _boxes(ocr, img) if 0.012 * AH < b[3] - b[1] < 0.15 * AH]
        if bx:
            hits += 1
        for x0, y0, x1, y1 in bx:
            occ[int(y0) // 8:int(y1) // 8 + 1, int(x0) // 8:int(x1) // 8 + 1] += 1
        if i % 6 == 0:
            prog(i + 1, n_s * 5)
    frac = occ / max(1, n_s)
    static = frac > 0.45
    dyn = (frac > 0.04) & ~static
    dyn[: int(gh * 0.5)] = False       # субтитри шукаємо в нижній половині
    if not static.any() and (dyn.sum() < 3 or hits < n_s * 0.08):
        log("Вшитого тексту не знайдено — пропускаю.")
        save(job, {"skipped": True})
        return
    static_mask = torch.zeros((1, 1, H, W), device=dev)
    if static.any():
        sm = torch.from_numpy(static.astype(np.float32))[None, None].to(dev)
        sm = F.interpolate(sm, size=(gh * 8, gw * 8), mode="nearest")[..., :AH, :AW]
        static_mask = (F.interpolate(sm, size=(H, W), mode="nearest") > 0).float()
        static_mask = F.max_pool2d(static_mask, 9, 1, 4)
        log("Знайдено ватермарку/постійний текст.")
    band = None
    if dyn.any():
        ys, _ = np.where(dyn)
        band = (int(max(0, (ys.min() - 2) * 8) / sc), int(min(AH, (ys.max() + 3) * 8) / sc))
        log(f"Смуга субтитрів: {band[0]}–{band[1]} з {H} пікс.")
    rows = np.where(static_mask[0, 0].any(1).cpu().numpy())[0] if static.any() else np.zeros(0, int)
    ys_all = list(band) if band else []
    if rows.size:
        ys_all += [int(rows.min()), int(rows.max()) + 1]
    y_lo, y_hi = max(0, min(ys_all) - 16), min(H, max(ys_all) + 16)   # обробляємо лише цю смугу кадру
    # ---- прохід 2: усі кадри (декодування на відеокарті, якщо вдасться)
    def reader(hw):
        return subprocess.Popen([ff, "-v", "error"] + (["-hwaccel", "cuda"] if hw else []) +
                                ["-i", src, "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NW)
    fsz = W * H * 3
    rd = reader(dev == "cuda")
    first = rd.stdout.read(fsz)
    if len(first) < fsz and dev == "cuda":
        rd.kill()
        rd = reader(False)
        first = rd.stdout.read(fsz)
    venc = job.get("venc") or ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    wr = subprocess.Popen([ff, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}",
                           "-r", f"{fps:.5f}", "-i", "-", "-i", src, "-map", "0:v", "-map", "1:a?",
                           "-c:a", "copy"] + venc + ["-pix_fmt", "yuv420p", dst],
                          stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NW)
    total = max(1, int(dur * fps))
    K = 8
    st_roi = static_mask[..., y_lo:y_hi, :]

    def detect(frame):
        m = torch.zeros((1, 1, y_hi - y_lo, W), device=dev)
        if band is None:
            return m
        b0, b1 = band
        crop = frame[b0:b1]
        cs = min(1.0, 640 / W)
        small = np.ascontiguousarray(crop[::max(1, int(round(1 / cs))), ::max(1, int(round(1 / cs)))])
        ry, rx = crop.shape[0] / small.shape[0], crop.shape[1] / small.shape[1]
        for x0, by0, x1, by1 in _boxes(ocr, small):
            ya, yb = int(by0 * ry) + b0 - y_lo - 5, int(by1 * ry) + b0 - y_lo + 5
            xa, xb = int(x0 * rx) - 5, int(x1 * rx) + 5
            m[..., max(0, ya):max(0, yb), max(0, xa):max(0, xb)] = 1
        return m

    def clean(frames, mask):
        if not bool(mask.any()):
            return frames
        roi = np.stack([f[y_lo:y_hi] for f in frames])
        t = torch.from_numpy(roi).to(dev).permute(0, 3, 1, 2).float() / 255.0
        hole = F.max_pool2d(mask, 7, 1, 3).expand(t.shape[0], 1, -1, -1)
        filled = _gpu_fill(t, hole)
        soft = F.avg_pool2d(hole, 9, 1, 4)
        out = t * (1 - soft) + filled * soft
        out = (out.clamp(0, 1) * 255).round().byte().permute(0, 2, 3, 1).cpu().numpy()
        res = []
        for f, o in zip(frames, out):
            f = f.copy()
            f[y_lo:y_hi] = o
            res.append(f)
        return res

    buf, idx, prev_m, pending = [], 0, None, first
    t0 = time.time()
    try:
        while True:
            raw = pending if pending is not None else rd.stdout.read(fsz)
            pending = None
            end = len(raw) < fsz
            if not end:
                buf.append(np.frombuffer(raw, np.uint8).reshape(H, W, 3))
            if len(buf) == K or (end and buf):
                cur_m = detect(buf[-1])
                if prev_m is None:
                    prev_m = detect(buf[0])
                mask = torch.maximum(torch.maximum(prev_m, cur_m), st_roi)
                for f in clean(buf, mask):
                    wr.stdin.write(f.tobytes())
                idx += len(buf)
                prev_m = cur_m
                buf = []
                if idx % (K * 25) == 0:
                    prog(total // 4 + idx, total + total // 4)
            if end:
                break
    finally:
        rd.stdout.close()
        rd.wait()
        wr.stdin.close()
        rc = wr.wait()
    log(f"  субтитри: {idx} кадрів за {time.time() - t0:.0f} с ({idx / max(1e-3, time.time() - t0):.0f} к/с)")
    if rc != 0 or not os.path.exists(dst):
        raise RuntimeError(f"кодування не вдалося (код {rc})")
    save(job, {"skipped": False})


def main():
    cmd, jf = sys.argv[1], sys.argv[2]
    with open(jf, encoding="utf-8") as f:
        job = json.load(f)
    {"speakers": cmd_speakers, "rewrite": cmd_rewrite, "shorten": cmd_shorten, "tts": cmd_tts, "clean_subs": cmd_clean_subs}[cmd](job)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
