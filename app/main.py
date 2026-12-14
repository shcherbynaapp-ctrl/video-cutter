"""Video Cutter — вікно програми."""
import json
import os
import queue
import subprocess
import sys
import threading
import traceback
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import core

APP_NAME = "Video Cutter"
VERSION = os.environ.get("VC_VERSION", "1.0")
try:
    VERSION = (core.app_dir() / "version.txt").read_text().strip() or VERSION
except OSError:
    pass

DEFAULTS = {
    "quality": "1080p", "model": list(core.MODELS)[0], "lang": "Авто",
    "mode": "len", "minutes": 3.0, "count": 5, "trim_start": 0, "trim_end": 0,
    "vertical": False, "label": False, "covers": True, "transcribe": True,
    "delete_original": False, "hashtags": "#історія #fyp #рекомендації",
    "separate": True, "sep_model": "Якісно (Roformer)", "script": True,
}


def load_settings():
    p = core.data_dir() / "settings.json"
    s = dict(DEFAULTS)
    try:
        s.update(json.loads(p.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    try:
        (core.data_dir() / "settings.json").write_text(json.dumps(s, ensure_ascii=False, indent=1),
                                                         encoding="utf-8")
    except OSError:
        pass


def open_path(p):
    p = str(p)
    if core.IS_WIN:
        os.startfile(p)  # noqa
    else:
        subprocess.Popen(["xdg-open", p])


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.q = queue.Queue()
        self.job = None
        self.last_folder = None
        self.s = load_settings()
        root.title(f"{APP_NAME} {VERSION}")
        root.minsize(640, 620)
        try:
            ico = core.app_dir() / "icon.ico"
            if ico.exists():
                root.iconbitmap(str(ico))
        except tk.TclError:
            pass
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
        self._build()
        root.after(100, self._poll)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------ інтерфейс
    def _build(self):
        f = ttk.Frame(self.root, padding=12)
        f.pack(fill="both", expand=True)
        f.columnconfigure(0, weight=1)
        r = 0

        ttk.Label(f, text="Посилання на YouTube / TikTok (кожне з нового рядка) або файли:",
                  font=("Segoe UI", 10, "bold")).grid(row=r, column=0, sticky="w"); r += 1
        box = ttk.Frame(f); box.grid(row=r, column=0, sticky="nsew"); r += 1
        box.columnconfigure(0, weight=1)
        self.links = tk.Text(box, height=4, wrap="none", font=("Segoe UI", 10), undo=True)
        self.links.grid(row=0, column=0, sticky="nsew")
        bb = ttk.Frame(box); bb.grid(row=0, column=1, sticky="n", padx=(6, 0))
        ttk.Button(bb, text="Вставити", command=self._paste).pack(fill="x")
        ttk.Button(bb, text="Файл…", command=self._add_file).pack(fill="x", pady=3)
        ttk.Button(bb, text="Очистити", command=lambda: self.links.delete("1.0", "end")).pack(fill="x")

        # якість / розпізнавання
        g = ttk.LabelFrame(f, text="Налаштування", padding=8)
        g.grid(row=r, column=0, sticky="ew", pady=(10, 0)); r += 1
        self.v_quality = tk.StringVar(value=self.s["quality"])
        self.v_model = tk.StringVar(value=self.s["model"] if self.s["model"] in core.MODELS else DEFAULTS["model"])
        self.v_lang = tk.StringVar(value=self.s["lang"])
        self.v_transcribe = tk.BooleanVar(value=self.s["transcribe"])
        ttk.Label(g, text="Якість відео:").grid(row=0, column=0, sticky="w")
        ttk.Combobox(g, textvariable=self.v_quality, values=core.QUALITIES, state="readonly",
                     width=11).grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(g, text="Мова:").grid(row=0, column=2, sticky="w", padx=(12, 0))
        ttk.Combobox(g, textvariable=self.v_lang, values=list(core.LANGS), state="readonly",
                     width=12).grid(row=0, column=3, sticky="w", padx=4)
        ttk.Checkbutton(g, text="Розпізнавати текст:", variable=self.v_transcribe).grid(
            row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Combobox(g, textvariable=self.v_model, values=list(core.MODELS), state="readonly",
                     width=20).grid(row=1, column=1, columnspan=3, sticky="w", padx=4, pady=(6, 0))

        # нарізка
        c = ttk.LabelFrame(f, text="Нарізка", padding=8)
        c.grid(row=r, column=0, sticky="ew", pady=(8, 0)); r += 1
        self.v_mode = tk.StringVar(value=self.s["mode"])
        self.v_minutes = tk.DoubleVar(value=self.s["minutes"])
        self.v_count = tk.IntVar(value=self.s["count"])
        self.v_ts = tk.IntVar(value=self.s["trim_start"])
        self.v_te = tk.IntVar(value=self.s["trim_end"])
        ttk.Radiobutton(c, text="Частини по", variable=self.v_mode, value="len").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(c, from_=0.5, to=10, increment=0.5, textvariable=self.v_minutes, width=6).grid(row=0, column=1)
        ttk.Label(c, text="хв").grid(row=0, column=2, sticky="w")
        ttk.Radiobutton(c, text="Або рівно на", variable=self.v_mode, value="count").grid(
            row=0, column=3, sticky="w", padx=(16, 0))
        ttk.Spinbox(c, from_=1, to=50, textvariable=self.v_count, width=5).grid(row=0, column=4)
        ttk.Label(c, text="частин").grid(row=0, column=5, sticky="w")
        ttk.Label(c, text="Обрізати початок, с:").grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Spinbox(c, from_=0, to=3600, textvariable=self.v_ts, width=6).grid(row=1, column=1, pady=(6, 0))
        ttk.Label(c, text="кінець, с:").grid(row=1, column=3, sticky="e", pady=(6, 0))
        ttk.Spinbox(c, from_=0, to=3600, textvariable=self.v_te, width=5).grid(row=1, column=4, pady=(6, 0))
        ttk.Label(c, text="Розріз робиться на паузі в мові, а не посеред слова.",
                  foreground="#666").grid(row=2, column=0, columnspan=6, sticky="w", pady=(6, 0))

        # для TikTok
        t = ttk.LabelFrame(f, text="Для TikTok", padding=8)
        t.grid(row=r, column=0, sticky="ew", pady=(8, 0)); r += 1
        t.columnconfigure(1, weight=1)
        self.v_vertical = tk.BooleanVar(value=self.s["vertical"])
        self.v_label = tk.BooleanVar(value=self.s["label"])
        self.v_covers = tk.BooleanVar(value=self.s["covers"])
        self.v_delete = tk.BooleanVar(value=self.s["delete_original"])
        self.v_tags = tk.StringVar(value=self.s["hashtags"])
        row = ttk.Frame(t); row.grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(row, text="Вертикально 9:16", variable=self.v_vertical).pack(side="left")
        ttk.Checkbutton(row, text="Напис «Частина N/M»", variable=self.v_label).pack(side="left", padx=10)
        ttk.Checkbutton(row, text="Обкладинки", variable=self.v_covers).pack(side="left")
        ttk.Checkbutton(row, text="Видаляти оригінал", variable=self.v_delete).pack(side="left", padx=10)
        ttk.Label(t, text="Хештеги:").grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(t, textvariable=self.v_tags).grid(row=1, column=1, sticky="ew", padx=4, pady=(6, 0))

        # озвучка
        o = ttk.LabelFrame(f, text="Для переозвучки", padding=8)
        o.grid(row=r, column=0, sticky="ew", pady=(8, 0)); r += 1
        import separation
        self.v_sep = tk.BooleanVar(value=self.s["separate"])
        self.v_sep_model = tk.StringVar(value=self.s["sep_model"] if self.s["sep_model"] in separation.SEP_MODELS
                                        else list(separation.SEP_MODELS)[0])
        self.v_script = tk.BooleanVar(value=self.s["script"])
        ttk.Checkbutton(o, text="Прибрати голос (окремо музика і голос):", variable=self.v_sep).grid(
            row=0, column=0, sticky="w")
        ttk.Combobox(o, textvariable=self.v_sep_model, values=list(separation.SEP_MODELS), state="readonly",
                     width=20).grid(row=0, column=1, sticky="w", padx=4)
        ttk.Checkbutton(o, text="Скрипт для Google AI Studio (Чоловік / Жінка)", variable=self.v_script).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # кнопки
        b = ttk.Frame(f); b.grid(row=r, column=0, sticky="ew", pady=(10, 0)); r += 1
        self.btn_start = ttk.Button(b, text="▶  Старт", command=self._start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(b, text="■  Стоп", command=self._stop, state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        ttk.Button(b, text="Відкрити папку «Нарізки»", command=self._open_folder).pack(side="right")

        self.status = tk.StringVar(value="Готово до роботи")
        ttk.Label(f, textvariable=self.status).grid(row=r, column=0, sticky="w", pady=(10, 2)); r += 1
        self.pbar = ttk.Progressbar(f, maximum=1000)
        self.pbar.grid(row=r, column=0, sticky="ew"); r += 1
        self.log_box = tk.Text(f, height=10, state="disabled", wrap="word", font=("Consolas", 9),
                               background="#fafafa")
        self.log_box.grid(row=r, column=0, sticky="nsew", pady=(8, 0))
        f.rowconfigure(r, weight=1)

    # ------------------------------------------------------------ дії
    def _paste(self):
        try:
            txt = self.root.clipboard_get().strip()
        except tk.TclError:
            return
        if txt:
            cur = self.links.get("1.0", "end").strip()
            self.links.insert("end", ("\n" if cur else "") + txt)

    def _add_file(self):
        files = filedialog.askopenfilenames(
            title="Виберіть відео",
            filetypes=[("Відео", "*.mp4 *.mkv *.mov *.webm *.avi *.m4v"), ("Усі файли", "*.*")])
        for p in files:
            cur = self.links.get("1.0", "end").strip()
            self.links.insert("end", ("\n" if cur else "") + p)

    def _open_folder(self):
        open_path(self.last_folder or core.output_root())

    def _collect(self):
        def num(var, default, cast=float):
            try:
                return cast(var.get())
            except (tk.TclError, ValueError):
                return default
        s = {
            "quality": self.v_quality.get(), "model": self.v_model.get(), "lang": self.v_lang.get(),
            "mode": self.v_mode.get(), "minutes": num(self.v_minutes, 3.0),
            "count": num(self.v_count, 5, int), "trim_start": num(self.v_ts, 0, int),
            "trim_end": num(self.v_te, 0, int), "vertical": self.v_vertical.get(),
            "label": self.v_label.get(), "covers": self.v_covers.get(),
            "transcribe": self.v_transcribe.get(), "delete_original": self.v_delete.get(),
            "hashtags": self.v_tags.get(),
            "separate": self.v_sep.get(), "sep_model": self.v_sep_model.get(), "script": self.v_script.get(),
        }
        self.s = s
        save_settings(s)
        return s

    def _start(self):
        items = [x.strip().strip('"') for x in self.links.get("1.0", "end").splitlines() if x.strip()]
        if not items:
            messagebox.showinfo(APP_NAME, "Вставте посилання на відео або виберіть файл.")
            return
        s = self._collect()
        opts = dict(s)
        opts["value"] = s["minutes"] if s["mode"] == "len" else s["count"]
        self.job = core.Job()
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self._clear_log()
        threading.Thread(target=self._worker, args=(items, opts, self.job), daemon=True).start()

    def _stop(self):
        if self.job:
            self.job.cancel()
            self.status.set("Зупиняю…")

    def _worker(self, items, opts, job):
        log = lambda m: self.q.put(("log", m))
        done = []
        for i, item in enumerate(items, 1):
            prefix = f"[{i}/{len(items)}] " if len(items) > 1 else ""
            prog = lambda stage, frac, p=prefix: self.q.put(("prog", p + stage, frac))
            log(f"{prefix}▶ {item}")
            try:
                folder = core.process_item(item, opts, log, prog, job)
                done.append(folder)
                self.q.put(("folder", folder))
                log(f"{prefix}✔ Готово")
            except core.Cancelled:
                log("Зупинено.")
                break
            except Exception as e:
                tb = traceback.format_exc()
                try:
                    with open(core.data_dir() / "log.txt", "a", encoding="utf-8") as fh:
                        fh.write(f"\n--- {item}\n{tb}")
                except OSError:
                    pass
                log(f"{prefix}✖ Помилка: {friendly_error(e)}")
        self.q.put(("done", done))

    # ------------------------------------------------------------ черга подій
    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self._log(msg[1])
                elif kind == "prog":
                    self.status.set(f"{msg[1]}… {int(msg[2] * 100)}%" if msg[2] < 1 else msg[1])
                    self.pbar["value"] = msg[2] * 1000
                elif kind == "folder":
                    self.last_folder = msg[1]
                elif kind == "done":
                    self.btn_start.config(state="normal")
                    self.btn_stop.config(state="disabled")
                    self.pbar["value"] = 0
                    done = msg[1]
                    self.status.set(f"Готово: оброблено {len(done)}" if done else "Готово до роботи")
                    if done:
                        open_path(done[-1] if len(done) == 1 else core.output_root())
                    self.job = None
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _log(self, m):
        self.log_box.config(state="normal")
        self.log_box.insert("end", m + "\n")
        self.log_box.see("end")
        self.log_box.config(state="disabled")

    def _clear_log(self):
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.config(state="disabled")

    def _on_close(self):
        if self.job and not messagebox.askyesno(APP_NAME, "Обробка ще йде. Зупинити й вийти?"):
            return
        if self.job:
            self.job.cancel()
        self._collect()
        self.root.destroy()


def friendly_error(e):
    m = str(e)
    low = m.lower()
    if "private video" in low or "sign in" in low:
        return "відео приватне або потребує входу в акаунт."
    if "unsupported url" in low:
        return "це посилання не підтримується."
    if "unable to download" in low or "http error" in low or "getaddrinfo" in low:
        return "не вдалося завантажити (перевірте інтернет або посилання). " + m[:200]
    if "no space" in low:
        return "закінчилось місце на диску."
    return m[:400]


def selftest(out_path):
    """Перевірка збірки в CI: усі модулі й бінарники на місці."""
    lines, ok = [], True
    try:
        core.setup_env()
        import numpy as np
        import yt_dlp
        lines.append("yt_dlp " + yt_dlp.version.__version__)
        import yt_dlp_ejs  # noqa
        lines.append("ejs ok")
        for b in ("ffmpeg", "ffprobe", "deno"):
            r = subprocess.run([b, "-version" if b != "deno" else "--version"], capture_output=True,
                               creationflags=core.NO_WINDOW)
            lines.append(f"{b}: " + r.stdout.decode(errors="ignore").splitlines()[0])
        m = core._get_model("tiny", "cpu", lines.append)
        segs, _ = m.transcribe(np.zeros(16000 * 3, dtype=np.float32), vad_filter=True,
                               word_timestamps=True)
        list(segs)
        lines.append("whisper ok")
        for pkg, url, size in core.cuda_wheel_urls():
            lines.append(f"cuda wheel {pkg}: {url.rsplit('/', 1)[-1]} {size // 1_000_000} MB")
    except Exception:
        ok = False
        lines.append(traceback.format_exc())
    lines.append("SELFTEST " + ("OK" if ok else "FAIL"))
    Path(out_path).write_text("\n".join(lines), encoding="utf-8")


def selftest_sep(out_path):
    """CI: розгортає CPU-середовище UVR і розділяє коротку пробу."""
    lines, ok = [], True
    try:
        core.setup_env()
        import separation
        tmp = core.data_dir() / "sep_test"
        tmp.mkdir(exist_ok=True)
        wav = tmp / "in.wav"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=f=220:d=6", "-f", "lavfi",
                        "-i", "anoisesrc=d=6:a=0.05", "-filter_complex", "amix=2", "-ac", "2", "-ar", "44100",
                        str(wav)], check=True, creationflags=core.NO_WINDOW)
        job = core.Job()
        separation.setup(lines.append, lambda f: None, job, variant="cpu")
        items = [{"input": wav, "vocals": tmp / "v.wav", "instrumental": tmp / "i.wav"}]
        separation.separate(items, "Швидко (MDX-Net)", lines.append, lambda f: None, job)
        for p in ("v.wav", "i.wav"):
            sz = (tmp / p).stat().st_size
            lines.append(f"{p}: {sz} bytes")
            if sz < 10000:
                ok = False
    except Exception:
        ok = False
        lines.append(traceback.format_exc())
    lines.append("SEPTEST " + ("OK" if ok else "FAIL"))
    Path(out_path).write_text("\n".join(lines), encoding="utf-8")


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--selftest":
        selftest(sys.argv[2])
        return
    if len(sys.argv) > 2 and sys.argv[1] == "--selftest-sep":
        selftest_sep(sys.argv[2])
        return
    core.setup_env()
    root = tk.Tk()
    try:
        root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72.0)
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    if core.IS_WIN:
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    import multiprocessing
    multiprocessing.freeze_support()
    main()
