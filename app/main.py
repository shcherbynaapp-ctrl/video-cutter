"""Video Cutter — вікно програми (CustomTkinter, темна тема)."""
import json
import os
import queue
import subprocess
import sys
import threading
import traceback
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

import core

APP_NAME = "Video Cutter"
VERSION = os.environ.get("VC_VERSION", "1.0")
try:
    VERSION = (core.app_dir() / "version.txt").read_text().strip() or VERSION
except OSError:
    pass

ACCENT, ACCENT_H = "#E8335A", "#C42548"
MUTED = "#9AA0AA"
CARD = ("#F2F2F4", "#1E1F24")

STAGES = [("Завантаження", ("Отримую", "Завантаження")),
          ("Субтитри", ("Прибираю вшиті",)),
          ("Розпізнавання", ("Розпізнавання",)),
          ("Голос і музика", ("Відділяю", "Підготовка")),
          ("Хто говорить", ("Визначаю",)),
          ("Текст", ("Переписую",)),
          ("Озвучка", ("Озвучую", "Скорочую", "Переозвучую")),
          ("Збірка", ("Збираю",))]

DEFAULTS = {
    "quality": "1080p", "model": list(core.MODELS)[0], "lang": "Авто",
    "mode": "len", "minutes": 3.0, "count": 5, "trim_start": 0, "trim_end": 0,
    "vertical": True, "label": False, "covers": True, "transcribe": True,
    "delete_original": False, "hashtags": "",
    "separate": True, "sep_model": "Якісно (Roformer)", "script": True,
    "dub": True, "rewrite": True, "clean_subs": True, "review": False, "title_hook": True,
    "male_voice": "Ryan", "female_voice": "Serena", "shutdown": False, "keep_work": False,
}


def load_settings():
    p = core.data_dir() / "settings.json"
    s = dict(DEFAULTS)
    try:
        old = json.loads(p.read_text(encoding="utf-8"))
        if old.get("_v") == 2:
            s.update(old)
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    try:
        (core.data_dir() / "settings.json").write_text(json.dumps(dict(s, _v=2), ensure_ascii=False, indent=1),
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
    def __init__(self, root: ctk.CTk):
        import ai
        import separation
        self.ai, self.separation = ai, separation
        self.root = root
        self.q = queue.Queue()
        self.job = None
        self.last_folder = None
        self.review_event = None
        self.s = load_settings()
        root.title(f"{APP_NAME} {VERSION}")
        root.geometry("780x860")
        root.minsize(680, 600)
        ico = core.app_dir() / "icon.ico"
        if ico.exists() and core.IS_WIN:
            root.after(250, lambda: root.iconbitmap(str(ico)))
        self.F = lambda size=13, w="normal": ctk.CTkFont(family="Segoe UI", size=size, weight=w)
        self._build()
        root.after(100, self._poll)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------ інтерфейс
    def _switch(self, parent, text, key):
        v = tk.BooleanVar(value=bool(self.s[key]))
        setattr(self, "v_" + key, v)
        sw = ctk.CTkSwitch(parent, text=text, variable=v, progress_color=ACCENT, font=self.F(13))
        return sw

    def _check(self, parent, text, key):
        v = tk.BooleanVar(value=bool(self.s[key]))
        setattr(self, "v_" + key, v)
        return ctk.CTkCheckBox(parent, text=text, variable=v, fg_color=ACCENT, hover_color=ACCENT_H,
                               font=self.F(12), checkbox_width=20, checkbox_height=20)

    def _menu(self, parent, key, values, width=170):
        cur = self.s[key] if self.s[key] in values else values[0]
        v = tk.StringVar(value=cur)
        setattr(self, "v_" + key, v)
        return ctk.CTkOptionMenu(parent, variable=v, values=values, width=width, fg_color="#2B2D35",
                                 button_color="#34363F", button_hover_color=ACCENT_H, font=self.F(12),
                                 dropdown_font=self.F(12))

    def _build(self):
        main = ctk.CTkScrollableFrame(self.root, fg_color="transparent")
        main.pack(fill="both", expand=True, padx=8, pady=8)
        main.columnconfigure(0, weight=1)
        self.main = main
        r = 0
        # шапка
        head = ctk.CTkFrame(main, fg_color="transparent")
        head.grid(row=r, column=0, sticky="ew", padx=10, pady=(6, 2)); r += 1
        ctk.CTkLabel(head, text="▶", font=self.F(26, "bold"), text_color=ACCENT).pack(side="left")
        ctk.CTkLabel(head, text=f" {APP_NAME}", font=self.F(24, "bold")).pack(side="left")
        ctk.CTkLabel(head, text=f"  v{VERSION}", font=self.F(12), text_color=MUTED).pack(side="left", pady=(8, 0))
        ctk.CTkLabel(main, text="Вставте посилання → «Старт» → готові частини для TikTok з новим текстом і голосами",
                     font=self.F(12), text_color=MUTED, anchor="w").grid(row=r, column=0, sticky="ew", padx=12); r += 1

        # посилання
        card = ctk.CTkFrame(main, fg_color=CARD, corner_radius=14)
        card.grid(row=r, column=0, sticky="ew", padx=6, pady=(10, 6)); r += 1
        card.columnconfigure(0, weight=1)
        ctk.CTkLabel(card, text="Посилання YouTube / TikTok (кожне з нового рядка) або файли",
                     font=self.F(13, "bold"), anchor="w").grid(row=0, column=0, columnspan=4, sticky="ew",
                                                              padx=14, pady=(12, 4))
        self.links = ctk.CTkTextbox(card, height=110, font=self.F(13), corner_radius=10, border_width=1,
                                    border_color="#3A3C46", wrap="none")
        self.links.grid(row=1, column=0, columnspan=4, sticky="ew", padx=14)
        bb = ctk.CTkFrame(card, fg_color="transparent")
        bb.grid(row=2, column=0, columnspan=4, sticky="w", padx=10, pady=(6, 12))
        for txt, cmd in (("Вставити", self._paste), ("Файл…", self._add_file),
                         ("Очистити", lambda: self.links.delete("1.0", "end"))):
            ctk.CTkButton(bb, text=txt, command=cmd, width=96, height=30, fg_color="#2B2D35",
                          hover_color="#3A3C46", font=self.F(12)).pack(side="left", padx=4)

        # головні перемикачі
        sw = ctk.CTkFrame(main, fg_color=CARD, corner_radius=14)
        sw.grid(row=r, column=0, sticky="ew", padx=6, pady=6); r += 1
        sw.columnconfigure((0, 1), weight=1)
        items = [("Переозвучка новими голосами", "dub"), ("Переписати текст (ШІ)", "rewrite"),
                 ("Прибрати вшиті субтитри", "clean_subs"), ("Назва-гачок у перші 3 с", "title_hook"),
                 ("Вертикально 9:16", "vertical"), ("Зупинитись для перевірки тексту", "review")]
        for i, (t, k) in enumerate(items):
            self._switch(sw, t, k).grid(row=i // 2, column=i % 2, sticky="w", padx=16, pady=7)

        # старт
        go = ctk.CTkFrame(main, fg_color="transparent")
        go.grid(row=r, column=0, sticky="ew", padx=6, pady=(8, 4)); r += 1
        go.columnconfigure(0, weight=1)
        self.btn_start = ctk.CTkButton(go, text="▶   СТАРТ", command=self._start, height=54, corner_radius=14,
                                       fg_color=ACCENT, hover_color=ACCENT_H, font=self.F(19, "bold"))
        self.btn_start.grid(row=0, column=0, sticky="ew")
        self.btn_stop = ctk.CTkButton(go, text="■  Стоп", command=self._stop, height=54, width=110,
                                      corner_radius=14, fg_color="#2B2D35", hover_color="#3A3C46",
                                      font=self.F(14), state="disabled")
        self.btn_stop.grid(row=0, column=1, padx=(8, 0))

        # прогрес
        pc = ctk.CTkFrame(main, fg_color=CARD, corner_radius=14)
        pc.grid(row=r, column=0, sticky="ew", padx=6, pady=6); r += 1
        pc.columnconfigure(0, weight=1)
        self.status = ctk.CTkLabel(pc, text="Готово до роботи", font=self.F(13, "bold"), anchor="w")
        self.status.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        self.pbar = ctk.CTkProgressBar(pc, progress_color=ACCENT, height=10, corner_radius=5)
        self.pbar.set(0)
        self.pbar.grid(row=1, column=0, sticky="ew", padx=14)
        st = ctk.CTkFrame(pc, fg_color="transparent")
        st.grid(row=2, column=0, sticky="ew", padx=10, pady=(8, 10))
        self.stage_lbls = []
        for i, (name, _) in enumerate(STAGES):
            lb = ctk.CTkLabel(st, text="○ " + name, font=self.F(11), text_color=MUTED)
            lb.grid(row=i // 4, column=i % 4, sticky="w", padx=6, pady=1)
            st.columnconfigure(i % 4, weight=1)
            self.stage_lbls.append(lb)

        # додатково
        self.adv_btn = ctk.CTkButton(main, text="▸  Додатково", command=self._toggle_adv, fg_color="transparent",
                                     hover_color="#2B2D35", anchor="w", font=self.F(13, "bold"), height=30)
        self.adv_btn.grid(row=r, column=0, sticky="ew", padx=6, pady=(6, 0)); r += 1
        self.adv = ctk.CTkFrame(main, fg_color=CARD, corner_radius=14)
        self.adv_row = r; r += 1
        self._build_adv(self.adv)

        # журнал
        self.log_box = ctk.CTkTextbox(main, height=170, font=ctk.CTkFont(family="Consolas", size=11),
                                      corner_radius=10, state="disabled", wrap="word")
        self.log_box.grid(row=r, column=0, sticky="ew", padx=6, pady=(8, 4)); r += 1
        bot = ctk.CTkFrame(main, fg_color="transparent")
        bot.grid(row=r, column=0, sticky="ew", padx=6, pady=(0, 8)); r += 1
        ctk.CTkButton(bot, text="📁  Папка «Нарізки»", command=self._open_folder, fg_color="#2B2D35",
                      hover_color="#3A3C46", font=self.F(12), height=32).pack(side="left")
        ctk.CTkButton(bot, text="Скопіювати промпт для Claude / Gemini", command=self._copy_prompt,
                      fg_color="#2B2D35", hover_color="#3A3C46", font=self.F(12), height=32).pack(side="left", padx=8)

    def _build_adv(self, a):
        a.columnconfigure((1, 3), weight=1)
        L = lambda t, row, col: ctk.CTkLabel(a, text=t, font=self.F(12), text_color=MUTED).grid(
            row=row, column=col, sticky="w", padx=(14, 6), pady=5)
        L("Якість відео", 0, 0); self._menu(a, "quality", core.QUALITIES, 120).grid(row=0, column=1, sticky="w")
        L("Мова ролика", 0, 2); self._menu(a, "lang", list(core.LANGS), 130).grid(row=0, column=3, sticky="w")
        L("Розпізнавання", 1, 0); self._menu(a, "model", list(core.MODELS), 170).grid(row=1, column=1, sticky="w")
        L("Голос/музика", 1, 2)
        self._menu(a, "sep_model", list(self.separation.SEP_MODELS), 170).grid(row=1, column=3, sticky="w")
        L("Чоловічий голос", 2, 0); self._menu(a, "male_voice", self.ai.MALE_VOICES, 130).grid(row=2, column=1,
                                                                                                sticky="w")
        L("Жіночий голос", 2, 2); self._menu(a, "female_voice", self.ai.FEMALE_VOICES, 130).grid(row=2, column=3,
                                                                                                  sticky="w")
        # нарізка
        L("Довжина частини, хв", 3, 0)
        self.v_minutes = tk.StringVar(value=str(self.s["minutes"]))
        ctk.CTkEntry(a, textvariable=self.v_minutes, width=70).grid(row=3, column=1, sticky="w")
        L("Або рівно частин (0 = за довжиною)", 3, 2)
        self.v_count = tk.StringVar(value=str(self.s["count"] if self.s["mode"] == "count" else 0))
        ctk.CTkEntry(a, textvariable=self.v_count, width=70).grid(row=3, column=3, sticky="w")
        L("Обрізати початок, с", 4, 0)
        self.v_ts = tk.StringVar(value=str(self.s["trim_start"]))
        ctk.CTkEntry(a, textvariable=self.v_ts, width=70).grid(row=4, column=1, sticky="w")
        L("Обрізати кінець, с", 4, 2)
        self.v_te = tk.StringVar(value=str(self.s["trim_end"]))
        ctk.CTkEntry(a, textvariable=self.v_te, width=70).grid(row=4, column=3, sticky="w")
        L("Свої хештеги", 5, 0)
        self.v_hashtags = tk.StringVar(value=self.s["hashtags"])
        ctk.CTkEntry(a, textvariable=self.v_hashtags).grid(row=5, column=1, columnspan=3, sticky="ew", padx=(0, 14))
        chk = ctk.CTkFrame(a, fg_color="transparent")
        chk.grid(row=6, column=0, columnspan=4, sticky="ew", padx=10, pady=(6, 12))
        for i, (t, k) in enumerate([("Напис «Частина N/M»", "label"), ("Обкладинки", "covers"),
                                    ("Скрипт для AI Studio", "script"), ("Видаляти оригінал", "delete_original"),
                                    ("Зберігати робочі файли", "keep_work"),
                                    ("Вимкнути ПК після черги", "shutdown")]):
            self._check(chk, t, k).grid(row=i // 3, column=i % 3, sticky="w", padx=6, pady=4)

    def _toggle_adv(self):
        if self.adv.winfo_ismapped():
            self.adv.grid_forget()
            self.adv_btn.configure(text="▸  Додатково")
        else:
            self.adv.grid(row=self.adv_row, column=0, sticky="ew", padx=6, pady=(2, 6))
            self.adv_btn.configure(text="▾  Додатково")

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

    def _copy_prompt(self):
        cands = []
        if self.last_folder:
            cands.append(Path(self.last_folder) / "Промпт для ШІ.txt")
        cands += sorted(core.output_root().glob("*/Промпт для ШІ.txt"), key=lambda p: p.stat().st_mtime,
                        reverse=True)
        for p in cands:
            if p.exists():
                self.root.clipboard_clear()
                self.root.clipboard_append(p.read_text(encoding="utf-8"))
                messagebox.showinfo(APP_NAME, f"Промпт скопійовано ({p.parent.name}).\n"
                                              "Вставте його в Claude або Gemini, а відповідь — у «Перевірка тексту.txt».")
                return
        messagebox.showinfo(APP_NAME, "Промпт з'явиться після розпізнавання першого ролика.")

    def _collect(self):
        def num(var, default, cast=float):
            try:
                return cast(float(str(var.get()).replace(",", ".")))
            except (tk.TclError, ValueError):
                return default
        s = {k: getattr(self, "v_" + k).get() for k in DEFAULTS
             if hasattr(self, "v_" + k) and k not in ("minutes", "count", "trim_start", "trim_end", "hashtags")}
        cnt = num(self.v_count, 0, int)
        s.update({"minutes": max(0.5, num(self.v_minutes, 3.0)), "count": max(1, cnt) if cnt else 5,
                  "mode": "count" if cnt > 0 else "len", "trim_start": num(self.v_ts, 0, int),
                  "trim_end": num(self.v_te, 0, int), "hashtags": self.v_hashtags.get(), "transcribe": True})
        self.s = dict(DEFAULTS, **s)
        save_settings(self.s)
        return dict(self.s)

    def _start(self):
        items = [x.strip().strip('"') for x in self.links.get("1.0", "end").splitlines() if x.strip()]
        if not items:
            messagebox.showinfo(APP_NAME, "Вставте посилання на відео або виберіть файл.")
            return
        opts = self._collect()
        opts["value"] = opts["minutes"] if opts["mode"] == "len" else opts["count"]
        opts["review_cb"] = self._review_wait
        self.job = core.Job()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self._clear_log()
        self._stage(-1)
        threading.Thread(target=self._worker, args=(items, opts, self.job), daemon=True).start()

    def _stop(self):
        if self.job:
            self.job.cancel()
            if self.review_event:
                self.review_event.set()
            self.status.configure(text="Зупиняю…")

    def _review_wait(self, path):
        ev = threading.Event()
        self.review_event = ev
        self.q.put(("review", path, ev))
        ev.wait()
        self.review_event = None

    def _worker(self, items, opts, job):
        log = lambda m: self.q.put(("log", m))  # noqa
        done = []
        for i, item in enumerate(items, 1):
            prefix = f"[{i}/{len(items)}] " if len(items) > 1 else ""
            prog = lambda stage, frac, p=prefix: self.q.put(("prog", p, stage, frac))  # noqa
            log(f"{prefix}▶ {item}")
            try:
                folder = core.process_item(item, opts, log, prog, job)
                done.append(folder)
                self.q.put(("folder", folder))
                log(f"{prefix}✔ Готово: {folder}")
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
        if done and opts.get("shutdown") and core.IS_WIN and not job.cancelled:
            subprocess.Popen(["shutdown", "/s", "/t", "120"], creationflags=core.NO_WINDOW)
            log("Комп'ютер вимкнеться через 2 хв (скасувати: Win+R → shutdown /a).")
        self.q.put(("done", done))

    # ------------------------------------------------------------ черга подій
    def _stage(self, idx):
        for i, lb in enumerate(self.stage_lbls):
            name = STAGES[i][0]
            if i < idx:
                lb.configure(text="✓ " + name, text_color="#4CC38A")
            elif i == idx:
                lb.configure(text="● " + name, text_color=ACCENT)
            else:
                lb.configure(text="○ " + name, text_color=MUTED)

    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self._log(msg[1])
                elif kind == "prog":
                    _, prefix, stage, frac = msg
                    self.status.configure(text=f"{prefix}{stage}… {int(frac * 100)}%" if frac < 1
                                          else prefix + stage)
                    self.pbar.set(max(0.0, min(1.0, frac)))
                    for i, (_, keys) in enumerate(STAGES):
                        if stage.startswith(keys):
                            self._stage(i)
                            break
                    if stage == "Готово":
                        self._stage(len(STAGES))
                elif kind == "folder":
                    self.last_folder = msg[1]
                elif kind == "review":
                    _, path, ev = msg
                    open_path(path)
                    messagebox.showinfo(APP_NAME, "Перевірте й виправте текст у файлі, що відкрився "
                                                  "(можна вставити відповідь Claude/Gemini).\n"
                                                  "Збережіть файл і натисніть OK — продовжу озвучку.")
                    ev.set()
                elif kind == "done":
                    self.btn_start.configure(state="normal")
                    self.btn_stop.configure(state="disabled")
                    done = msg[1]
                    self.status.configure(text=f"Готово: оброблено {len(done)}" if done else "Готово до роботи")
                    if done and not self.s.get("shutdown"):
                        open_path(done[-1] if len(done) == 1 else core.output_root())
                    self.job = None
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _log(self, m):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", m + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _clear_log(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _on_close(self):
        if self.job and not messagebox.askyesno(APP_NAME, "Обробка ще йде. Зупинити й вийти?"):
            return
        if self.job:
            self._stop()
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


def make_root():
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    return ctk.CTk()


# ---------------------------------------------------------------- самоперевірки (CI)

def selftest(out_path):
    """Перевірка збірки: усі модулі й бінарники на місці."""
    lines, ok = [], True
    try:
        core.setup_env()
        import numpy as np
        import yt_dlp
        lines.append("yt_dlp " + yt_dlp.version.__version__)
        import yt_dlp_ejs  # noqa
        lines.append("ejs ok, customtkinter " + ctk.__version__)
        import ai
        import dub  # noqa
        lines.append("worker: " + str(ai.worker_path()))
        for b in ("ffmpeg", "ffprobe", "deno"):
            r = subprocess.run([b, "-version" if b != "deno" else "--version"], capture_output=True,
                               creationflags=core.NO_WINDOW)
            lines.append(f"{b}: " + r.stdout.decode(errors="ignore").splitlines()[0])
        m = core._get_model("tiny", "cpu", lines.append)
        segs, _ = m.transcribe(np.zeros(16000 * 3, dtype=np.float32), vad_filter=True, word_timestamps=True)
        list(segs)
        lines.append("whisper ok")
        for pkg, url, size in core.cuda_wheel_urls():
            lines.append(f"cuda wheel {pkg}: {url.rsplit('/', 1)[-1]} {size // 1_000_000} MB")
    except Exception:
        ok = False
        lines.append(traceback.format_exc())
    lines.append("SELFTEST " + ("OK" if ok else "FAIL"))
    Path(out_path).write_text("\n".join(lines), encoding="utf-8")


def selftest_ui(out_png):
    """Скріншот вікна (звичайний і з «Додатково») для перегляду без Windows."""
    from PIL import Image, ImageGrab
    core.setup_env()
    root = make_root()
    app = App(root)
    root.geometry("780x980+0+0")
    shots = []

    def grab(step=0):
        root.update()
        x, y = root.winfo_rootx(), root.winfo_rooty()
        w, h = root.winfo_width(), root.winfo_height()
        try:
            shots.append(ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True))
        except Exception:
            shots.append(ImageGrab.grab())
        if step == 0:
            app._log("Приклад журналу: усе гаразд.")
            app._stage(3)
            app.status.configure(text="Відділяю голос від музики… 42%")
            app.pbar.set(0.42)
            app._toggle_adv()
            root.after(1200, lambda: grab(1))
        else:
            W = sum(s.width for s in shots)
            img = Image.new("RGB", (W, max(s.height for s in shots)))
            xo = 0
            for s in shots:
                img.paste(s, (xo, 0))
                xo += s.width
            img.save(out_png)
            root.destroy()

    root.after(1500, grab)
    root.mainloop()


def selftest_ai(out_path):
    """CI (процесор): модулі ШІ + наскрізна обробка короткого ролика з малими моделями."""
    lines, ok = [], True
    try:
        core.setup_env()
        import ai
        import dub
        log = lambda m: lines.append(str(m))  # noqa
        tmp = core.data_dir() / "ai_test"
        tmp.mkdir(exist_ok=True)
        job = core.Job()
        ai.ensure(log, lambda f: None, job)
        # озвучка (вона ж дасть живу мову для наскрізного тесту)
        phrases = [("Ryan", "Привет! Я так долго тебя искал, где ты была всё это время?"),
                   ("Serena", "Я ждала тебя у старого моста, но ты так и не пришёл."),
                   ("Ryan", "Прости меня. Больше я тебя никогда не оставлю.")]
        items = [{"text": t, "voice": v, "instruct": ai.TTS_INSTRUCT, "out": str(tmp / f"p{i}.wav")}
                 for i, (v, t) in enumerate(phrases)]
        for it in items:
            Path(it["out"]).unlink(missing_ok=True)
        ai.run("tts", {"items": items, "language": "ru", "small": True}, log, lambda f: None, job)
        for it in items:
            lines.append(f"tts {Path(it['out']).name}: {Path(it['out']).stat().st_size} bytes")
        # тестове відео: фрази з паузами + вшитий субтитр
        speech = []
        for it in items:
            speech += [dub.read_audio(it["out"], sr=44100), __import__("numpy").zeros(44100, "float32")]
        import numpy as np
        dub.write_wav(tmp / "speech.wav", np.concatenate(speech), sr=44100)
        dur = sum(x.size for x in speech) / 44100
        font = core.find_font()
        import shutil
        shutil.copyfile(font, tmp / "_font.ttf")
        (tmp / "_sub.txt").write_text("Это вшитый субтитр для теста", encoding="utf-8")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=960x540:r=25:d={dur:.2f}",
                        "-f", "lavfi", "-i", f"sine=f=110:d={dur:.2f}", "-i", "speech.wav", "-filter_complex",
                        "[0:v]drawtext=fontfile=_font.ttf:textfile=_sub.txt:fontsize=34:fontcolor=white:"
                        "borderw=2:bordercolor=black:x=(w-tw)/2:y=h-70[v];[1:a]volume=0.15[m];"
                        "[2:a][m]amix=inputs=2:normalize=0[a]", "-map", "[v]", "-map", "[a]",
                        "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "test.mp4"],
                       check=True, cwd=str(tmp), creationflags=core.NO_WINDOW)
        opts = dict(DEFAULTS, model="Швидко", lang="Російська", mode="count", value=1, sep_model="Швидко (MDX-Net)",
                    small_models=True, keep_work=False)
        core.MODELS["Швидко"] = "tiny"
        folder = core.process_item(str(tmp / "test.mp4"), opts, log, lambda st, f: None, job)
        part = folder / "Частина 01"
        for p in sorted(part.iterdir()):
            lines.append(f"{p.name}: {p.stat().st_size}")
        info = core.ffprobe_info(part / "Частина 01.mp4")
        lines.append(f"final: {info}")
        lines.append((part / "Текст.txt").read_text(encoding="utf-8")[:1500])
        lines.append((part / "Опис для TikTok.txt").read_text(encoding="utf-8"))
        if not (info["height"] == 1920 and info["audio"] and (part / "Нова озвучка.wav").exists()):
            ok = False
        for img_t in (1.0, 5.0):
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(img_t), "-i", str(part / "Частина 01.mp4"),
                            "-frames:v", "1", "-vf", "scale=360:-1", str(Path(out_path).with_name(f"frame_{int(img_t)}.jpg"))],
                           creationflags=core.NO_WINDOW)
    except Exception:
        ok = False
        lines.append(traceback.format_exc())
    lines.append("AITEST " + ("OK" if ok else "FAIL"))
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
    tests = {"--selftest": selftest, "--selftest-sep": selftest_sep, "--selftest-ui": selftest_ui,
             "--selftest-ai": selftest_ai}
    if len(sys.argv) > 2 and sys.argv[1] in tests:
        tests[sys.argv[1]](sys.argv[2])
        return
    core.setup_env()
    root = make_root()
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
