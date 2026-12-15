"""Video Cutter — вікно програми (CustomTkinter, темна тема).

Вкладки: «Нове відео» (завантажити й нарізати), «Бібліотека» (частини з галочками і статусами,
черга обробки), «Налаштування». Внизу — поточний етап, прогрес, черга, журнал.
"""
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

import core

APP_NAME = "Video Cutter"
VERSION = os.environ.get("VC_VERSION", "2.0")
try:
    VERSION = (core.app_dir() / "version.txt").read_text().strip() or VERSION
except OSError:
    pass

ACCENT, ACCENT_H = "#E8335A", "#C42548"
MUTED = "#9AA0AA"
CARD = ("#F2F2F4", "#1E1F24")
ROW = ("#E8E8EC", "#25262C")
BTN, BTN_H = "#2B2D35", "#3A3C46"
GREEN, YELLOW, RED = "#4CC38A", "#E0A43A", "#FF6B6B"

STAGES = [("Завантаження", ("Отримую", "Завантаження")),
          ("Розпізнавання", ("Розпізнавання",)),
          ("Голос і музика", ("Відділяю", "Підготовка")),
          ("Персонажі", ("Визначаю", "Нарізка")),
          ("Субтитри", ("Готую відео", "Прибираю вшиті")),
          ("Текст", ("Переписую",)),
          ("Озвучка", ("Озвучую", "Скорочую", "Переозвучую")),
          ("Збірка", ("Збираю",))]

STATUS = {"new": ("○ не оброблено", MUTED), "queued": ("⏳ в черзі", YELLOW), "working": ("● обробляється", ACCENT),
          "done": ("✅ готово", GREEN), "error": ("✖ помилка", RED)}

AUTO = {"Нічого — лише нарізати": 0, "Першу частину": 1, "Перші 2 частини": 2, "Перші 3 частини": 3,
        "Усі частини": 999}

DEFAULTS = {
    "quality": "1080p", "model": list(core.MODELS)[0], "lang": "Авто",
    "mode": "len", "minutes": 3.0, "count": 0, "trim_start": 0, "trim_end": 0,
    "vertical": True, "label": False, "covers": True, "hashtags": "",
    "sep_model": "Якісно (Roformer)", "script": True,
    "dub": True, "rewrite": True, "clean_subs": True, "review": False, "title_hook": True,
    "male_voice": "Ryan", "female_voice": "Serena", "shutdown": False, "keep_work": False,
    "auto": "Нічого — лише нарізати",
}

TIPS = {
    "links": "Вставте посилання на YouTube або TikTok — кожне з нового рядка. Можна кілька: вони стануть у чергу.",
    "paste": "Вставити посилання з буфера обміну.",
    "file": "Вибрати відеофайл з комп'ютера замість посилання.",
    "clear": "Очистити поле посилань.",
    "minutes": "Приблизна довжина однієї частини. Розріз завжди робиться на паузі між репліками, не посеред фрази.",
    "auto": "Що зробити одразу після нарізки.\n«Нічого» — ролик просто з'явиться в «Бібліотеці», і ви самі виберете частини.\n"
            "«Першу / перші N / усі» — ці частини одразу підуть на повну обробку (зручно на ніч).",
    "start": "Завантажити відео, розпізнати текст, відділити голос від музики, визначити персонажів і нарізати на частини.\n"
             "Це швидко (кілька хвилин). Важка обробка — потім, лише для вибраних частин.",
    "stop": "Зупинити поточну роботу й очистити чергу. Готові частини лишаються.",
    "shutdown": "Вимкнути комп'ютер через 2 хвилини після того, як черга закінчиться (скасувати: Win+R → shutdown /a).",
    "log": "Показати або сховати журнал — докладні повідомлення про роботу.",
    "process": "Повна обробка позначених частин: прибрати субтитри → переписати текст з емоціями → озвучити → підігнати → зібрати 9:16.\n"
               "Можна додавати нові частини в чергу, поки йде робота.",
    "sel_new": "Позначити всі ще не оброблені частини в усіх роликах.",
    "sel_none": "Зняти всі позначки.",
    "refresh": "Перечитати папку «Нарізки». Список і так оновлюється сам кожні кілька секунд.",
    "open_root": "Відкрити папку «Нарізки» на робочому столі.",
    "proj_folder": "Відкрити папку цього ролика.",
    "proj_prompt": "Скопіювати промпт з текстом ролика — щоб переписати текст вручну в Claude або Gemini.",
    "proj_delete": "Видалити ролик повністю (папку з усіма частинами). Без кошика — назавжди.",
    "proj_all": "Позначити всі необроблені частини цього ролика.",
    "part_check": "Позначити частину для обробки.",
    "part_play": "Відкрити готове відео частини.",
    "part_up": "Позначка «вже залито в TikTok» — щоб не плутатись. Натисніть ще раз, щоб зняти.",
    "dub": "Озвучити частини новими голосами замість оригінальних. Музика й звуки з оригіналу зберігаються.",
    "rewrite": "Локальна ШІ переписує розпізнаний текст живою мовою, виправляє помилки перекладу, "
               "ставить емоцію кожній репліці і вкладає текст у час оригіналу. Також пише назву, опис і хештеги.",
    "clean_subs": "Знайти й замалювати вшиті субтитри та ватермарки. Якщо тексту на відео немає — етап пропускається сам.",
    "title_hook": "Велика назва-гачок у перші 3 секунди відео (її пише ШІ).",
    "vertical": "Зробити відео 9:16 для TikTok (горизонтальне відео по центру, зверху й знизу розмитий фон). "
                "Вимкніть, щоб лишити оригінальний формат.",
    "review": "Перед озвучкою відкрити текст у Блокноті, щоб ви перевірили й виправили. Обробка чекає, поки ви натиснете OK.",
    "male_voice": "Голос для першого чоловічого персонажа (інші чоловіки отримають інші голоси). "
                  "У вже оброблених роликах голоси закріплені за персонажами й не зміняться.",
    "female_voice": "Голос для першого жіночого персонажа. У вже оброблених роликах голоси не зміняться.",
    "quality": "Якість завантаження відео.",
    "lang": "Мова ролика. «Авто» визначає сама.",
    "model": "Модель розпізнавання тексту. «Якісно» — точніше, на відеокарті все одно швидко.",
    "sep_model": "Модель відділення голосу від музики.",
    "count": "Різати рівно на стільки частин (0 — за довжиною частини з вкладки «Нове відео»).",
    "trim_start": "Скільки секунд відрізати на початку (заставка).",
    "trim_end": "Скільки секунд відрізати в кінці (титри).",
    "label": "Напис «Частина N/M» угорі відео.",
    "covers": "Зберігати обкладинку (кадр з назвою) для кожної частини.",
    "script": "Зберігати запасний скрипт для ручної озвучки в Google AI Studio.",
    "keep_work": "Не видаляти проміжні файли (для пошуку проблем). Займає багато місця.",
    "hashtags": "Ваші хештеги — додаються в «Опис для TikTok.txt» до тих, що придумає ШІ.",
}


class Tip:
    """Підказка при наведенні мишки."""

    def __init__(self, widget, text):
        self.w, self.text, self.win, self.job = widget, text, None, None
        for seq, fn in (("<Enter>", self._enter), ("<Leave>", self._leave), ("<ButtonPress>", self._leave)):
            try:
                widget.bind(seq, fn, add="+")
            except Exception:
                pass

    def _enter(self, _=None):
        self._cancel()
        self.job = self.w.after(450, self._show)

    def _leave(self, _=None):
        self._cancel()
        if self.win:
            self.win.destroy()
            self.win = None

    def _cancel(self):
        if self.job:
            try:
                self.w.after_cancel(self.job)
            except Exception:
                pass
            self.job = None

    def _show(self):
        if self.win:
            return
        x, y = self.w.winfo_pointerx() + 14, self.w.winfo_pointery() + 18
        self.win = tw = tk.Toplevel(self.w)
        tw.wm_overrideredirect(True)
        try:
            tw.attributes("-topmost", True)
        except tk.TclError:
            pass
        tk.Label(tw, text=self.text, justify="left", bg="#2B2D35", fg="#F2F2F4", wraplength=360, padx=10, pady=7,
                 font=("Segoe UI", 10), relief="solid", bd=1).pack()
        tw.geometry(f"+{x}+{y}")


def tip(widget, key_or_text):
    Tip(widget, TIPS.get(key_or_text, key_or_text))
    return widget


def load_settings():
    p = core.data_dir() / "settings.json"
    s = dict(DEFAULTS)
    try:
        old = json.loads(p.read_text(encoding="utf-8"))
        if old.get("_v") in (2, 3):
            s.update({k: v for k, v in old.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    try:
        (core.data_dir() / "settings.json").write_text(json.dumps(dict(s, _v=3), ensure_ascii=False, indent=1),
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
        self.q = queue.Queue()          # події від робочого потоку → інтерфейс
        self.tasks = queue.Queue()      # черга завдань
        self.pending = 0
        self.job = None
        self.did_work = False
        self.review_event = None
        self.live = {}                  # (папка, n) → queued / working
        self.sel = set()                # позначені частини (папка, n)
        self.expanded = set()
        self.lib_sig = None
        self.s = load_settings()
        self.F = lambda size=13, w="normal": ctk.CTkFont(family="Segoe UI", size=size, weight=w)
        root.title(f"{APP_NAME} {VERSION}")
        root.geometry("860x960")
        root.minsize(720, 640)
        ico = core.app_dir() / "icon.ico"
        if ico.exists() and core.IS_WIN:
            root.after(250, lambda: root.iconbitmap(str(ico)))
        try:
            core.reset_interrupted()
        except Exception:
            pass
        self._build()
        threading.Thread(target=self._loop, daemon=True).start()
        root.after(100, self._poll)
        root.after(500, self._lib_tick)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ============================================================ віджети-помічники
    def _var(self, key, kind=tk.StringVar):
        v = kind(value=self.s[key] if kind is not tk.StringVar else str(self.s[key]))
        setattr(self, "v_" + key, v)
        return v

    def _switch(self, parent, text, key):
        return tip(ctk.CTkSwitch(parent, text=text, variable=self._var(key, tk.BooleanVar), progress_color=ACCENT,
                                 font=self.F(13)), key)

    def _check(self, parent, text, key):
        return tip(ctk.CTkCheckBox(parent, text=text, variable=self._var(key, tk.BooleanVar), fg_color=ACCENT,
                                   hover_color=ACCENT_H, font=self.F(12), checkbox_width=20, checkbox_height=20), key)

    def _menu(self, parent, key, values, width=170):
        if self.s[key] not in values:
            self.s[key] = values[0]
        return tip(ctk.CTkOptionMenu(parent, variable=self._var(key), values=values, width=width, fg_color=BTN,
                                     button_color="#34363F", button_hover_color=ACCENT_H, font=self.F(12),
                                     dropdown_font=self.F(12)), key)

    def _entry(self, parent, key, width=70):
        return tip(ctk.CTkEntry(parent, textvariable=self._var(key), width=width), key)

    def _btn(self, parent, text, cmd, tipkey, **kw):
        kw.setdefault("fg_color", BTN)
        kw.setdefault("hover_color", BTN_H)
        kw.setdefault("font", self.F(12))
        kw.setdefault("height", 30)
        return tip(ctk.CTkButton(parent, text=text, command=cmd, **kw), tipkey)

    # ============================================================ побудова
    def _build(self):
        r = self.root
        r.columnconfigure(0, weight=1)
        r.rowconfigure(1, weight=1)
        head = ctk.CTkFrame(r, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=16, pady=(10, 0))
        ctk.CTkLabel(head, text="▶", font=self.F(26, "bold"), text_color=ACCENT).pack(side="left")
        ctk.CTkLabel(head, text=f" {APP_NAME}", font=self.F(24, "bold")).pack(side="left")
        ctk.CTkLabel(head, text=f"  v{VERSION}", font=self.F(12), text_color=MUTED).pack(side="left", pady=(8, 0))
        self._btn(head, "📁 Нарізки", lambda: open_path(core.output_root()), "open_root", width=110).pack(side="right")

        self.tabs = ctk.CTkTabview(r, segmented_button_selected_color=ACCENT,
                                   segmented_button_selected_hover_color=ACCENT_H, corner_radius=14,
                                   command=self._on_tab)
        self.tabs.grid(row=1, column=0, sticky="nsew", padx=10, pady=(4, 0))
        self.T_NEW, self.T_LIB, self.T_SET = "➕  Нове відео", "📚  Бібліотека", "⚙  Налаштування"
        for t in (self.T_NEW, self.T_LIB, self.T_SET):
            self.tabs.add(t)
        try:
            self.tabs._segmented_button.configure(font=self.F(14, "bold"))
        except Exception:
            pass
        self._build_new(self.tabs.tab(self.T_NEW))
        self._build_lib(self.tabs.tab(self.T_LIB))
        self._build_set(self.tabs.tab(self.T_SET))
        self._build_progress(r)

    def _build_new(self, t):
        t.columnconfigure(0, weight=1)
        card = ctk.CTkFrame(t, fg_color=CARD, corner_radius=14)
        card.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 8))
        card.columnconfigure(0, weight=1)
        ctk.CTkLabel(card, text="Посилання YouTube / TikTok (кожне з нового рядка) або файли",
                     font=self.F(13, "bold"), anchor="w").grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        self.links = tip(ctk.CTkTextbox(card, height=150, font=self.F(13), corner_radius=10, border_width=1,
                                        border_color="#3A3C46", wrap="none"), "links")
        self.links.grid(row=1, column=0, sticky="ew", padx=14)
        bb = ctk.CTkFrame(card, fg_color="transparent")
        bb.grid(row=2, column=0, sticky="w", padx=10, pady=(6, 12))
        for txt, cmd, k in (("Вставити", self._paste, "paste"), ("Файл…", self._add_file, "file"),
                            ("Очистити", lambda: self.links.delete("1.0", "end"), "clear")):
            self._btn(bb, txt, cmd, k, width=96).pack(side="left", padx=4)

        opt = ctk.CTkFrame(t, fg_color=CARD, corner_radius=14)
        opt.grid(row=1, column=0, sticky="ew", padx=4, pady=4)
        ctk.CTkLabel(opt, text="Довжина частини, хв", font=self.F(13)).grid(row=0, column=0, padx=(16, 6), pady=12)
        self._entry(opt, "minutes", 60).grid(row=0, column=1, sticky="w")
        ctk.CTkLabel(opt, text="Після нарізки:", font=self.F(13)).grid(row=0, column=2, padx=(24, 6))
        self._menu(opt, "auto", list(AUTO), 210).grid(row=0, column=3, sticky="w", padx=(0, 14))

        self.btn_start = tip(ctk.CTkButton(t, text="▶   СТАРТ", command=self._start, height=56, corner_radius=14,
                                           fg_color=ACCENT, hover_color=ACCENT_H, font=self.F(19, "bold")), "start")
        self.btn_start.grid(row=2, column=0, sticky="ew", padx=4, pady=(10, 4))
        ctk.CTkLabel(t, text="1) Вставте посилання → «Старт»: відео завантажиться й поріжеться на частини (кілька хвилин).\n"
                             "2) У «Бібліотеці» позначте частини → «Обробити»: субтитри, новий текст, озвучка, збірка.\n"
                             "Можна додавати ще посилання, поки йде робота, — вони стануть у чергу.",
                     font=self.F(12), text_color=MUTED, justify="left", anchor="w").grid(
            row=3, column=0, sticky="ew", padx=10, pady=(6, 0))

    def _build_lib(self, t):
        t.columnconfigure(0, weight=1)
        t.rowconfigure(1, weight=1)
        top = ctk.CTkFrame(t, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=2, pady=(2, 6))
        self._btn(top, "Позначити необроблені", self._sel_new, "sel_new").pack(side="left", padx=2)
        self._btn(top, "Зняти позначки", self._sel_none, "sel_none").pack(side="left", padx=4)
        self._btn(top, "⟳", lambda: self._refresh_lib(force=True), "refresh", width=36).pack(side="right")
        self.lib = ctk.CTkScrollableFrame(t, fg_color="transparent")
        self.lib.grid(row=1, column=0, sticky="nsew")
        self.lib.columnconfigure(0, weight=1)
        self.btn_process = tip(ctk.CTkButton(t, text="▶   Обробити позначені", command=self._process_selected,
                                             height=50, corner_radius=14, fg_color=ACCENT, hover_color=ACCENT_H,
                                             font=self.F(17, "bold")), "process")
        self.btn_process.grid(row=2, column=0, sticky="ew", padx=2, pady=(8, 2))

    def _build_set(self, t):
        t.columnconfigure(0, weight=1)
        t.rowconfigure(0, weight=1)
        sf = ctk.CTkScrollableFrame(t, fg_color="transparent")
        sf.grid(row=0, column=0, sticky="nsew")
        sf.columnconfigure(0, weight=1)

        def section(title, row):
            ctk.CTkLabel(sf, text=title, font=self.F(14, "bold"), anchor="w").grid(
                row=row, column=0, sticky="ew", padx=8, pady=(10, 2))
            c = ctk.CTkFrame(sf, fg_color=CARD, corner_radius=14)
            c.grid(row=row + 1, column=0, sticky="ew", padx=4, pady=2)
            c.columnconfigure((0, 1), weight=1)
            return c

        c = section("Обробка частин", 0)
        for i, (txt, k) in enumerate([("Переозвучка новими голосами", "dub"), ("Переписати текст і емоції (ШІ)", "rewrite"),
                                      ("Прибрати вшиті субтитри", "clean_subs"), ("Назва-гачок у перші 3 с", "title_hook"),
                                      ("Вертикально 9:16", "vertical"), ("Зупинитись для перевірки тексту", "review")]):
            self._switch(c, txt, k).grid(row=i // 2, column=i % 2, sticky="w", padx=16, pady=7)

        c = section("Голоси", 2)
        L = lambda cc, txt, row, col: ctk.CTkLabel(cc, text=txt, font=self.F(12), text_color=MUTED).grid(  # noqa
            row=row, column=col, sticky="w", padx=(16, 6), pady=6)
        c.columnconfigure((0, 1, 2, 3), weight=1)
        L(c, "Чоловічий", 0, 0)
        self._menu(c, "male_voice", self.ai.MALE_VOICES, 130).grid(row=0, column=1, sticky="w")
        L(c, "Жіночий", 0, 2)
        self._menu(c, "female_voice", self.ai.FEMALE_VOICES, 130).grid(row=0, column=3, sticky="w")
        ctk.CTkLabel(c, text="Голоси закріплюються за персонажами ролика — у всіх його частинах звучать однаково.",
                     font=self.F(11), text_color=MUTED, anchor="w").grid(row=1, column=0, columnspan=4, sticky="ew",
                                                                          padx=16, pady=(0, 8))

        c = section("Завантаження і нарізка", 4)
        c.columnconfigure((0, 1, 2, 3), weight=1)
        L(c, "Якість відео", 0, 0)
        self._menu(c, "quality", core.QUALITIES, 120).grid(row=0, column=1, sticky="w")
        L(c, "Мова ролика", 0, 2)
        self._menu(c, "lang", list(core.LANGS), 130).grid(row=0, column=3, sticky="w")
        L(c, "Розпізнавання", 1, 0)
        self._menu(c, "model", list(core.MODELS), 170).grid(row=1, column=1, sticky="w")
        L(c, "Голос / музика", 1, 2)
        self._menu(c, "sep_model", list(self.separation.SEP_MODELS), 170).grid(row=1, column=3, sticky="w")
        L(c, "Рівно частин (0 = за хв)", 2, 0)
        self._entry(c, "count").grid(row=2, column=1, sticky="w")
        L(c, "Обрізати початок, с", 3, 0)
        self._entry(c, "trim_start").grid(row=3, column=1, sticky="w")
        L(c, "Обрізати кінець, с", 3, 2)
        self._entry(c, "trim_end").grid(row=3, column=3, sticky="w", pady=(0, 8))

        c = section("Додатково", 6)
        for i, (txt, k) in enumerate([("Напис «Частина N/M»", "label"), ("Обкладинки", "covers"),
                                      ("Скрипт для AI Studio", "script"), ("Зберігати робочі файли", "keep_work")]):
            self._check(c, txt, k).grid(row=i // 2, column=i % 2, sticky="w", padx=16, pady=6)
        ctk.CTkLabel(c, text="Свої хештеги", font=self.F(12), text_color=MUTED).grid(row=2, column=0, sticky="w",
                                                                                   padx=16, pady=(4, 10))
        self._entry(c, "hashtags", 360).grid(row=2, column=1, sticky="w", pady=(4, 10))

    def _build_progress(self, r):
        pc = ctk.CTkFrame(r, fg_color=CARD, corner_radius=14)
        pc.grid(row=2, column=0, sticky="ew", padx=14, pady=(8, 4))
        pc.columnconfigure(0, weight=1)
        top = ctk.CTkFrame(pc, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 2))
        top.columnconfigure(0, weight=1)
        self.status = ctk.CTkLabel(top, text="Готово до роботи", font=self.F(13, "bold"), anchor="w")
        self.status.grid(row=0, column=0, sticky="ew")
        self.queue_lbl = ctk.CTkLabel(top, text="", font=self.F(12), text_color=YELLOW)
        self.queue_lbl.grid(row=0, column=1, padx=8)
        self._check(top, "Вимкнути ПК після черги", "shutdown").grid(row=0, column=2, padx=6)
        self.btn_stop = self._btn(top, "■  Стоп", self._stop, "stop", width=90, state="disabled")
        self.btn_stop.grid(row=0, column=3)
        self.pbar = ctk.CTkProgressBar(pc, progress_color=ACCENT, height=10, corner_radius=5)
        self.pbar.set(0)
        self.pbar.grid(row=1, column=0, sticky="ew", padx=14, pady=(4, 0))
        st = ctk.CTkFrame(pc, fg_color="transparent")
        st.grid(row=2, column=0, sticky="ew", padx=10, pady=(6, 4))
        self.stage_lbls = []
        for i, (name, _) in enumerate(STAGES):
            lb = ctk.CTkLabel(st, text="○ " + name, font=self.F(11), text_color=MUTED)
            lb.grid(row=i // 4, column=i % 4, sticky="w", padx=6)
            st.columnconfigure(i % 4, weight=1)
            self.stage_lbls.append(lb)
        self.log_btn = self._btn(pc, "▾ Журнал", self._toggle_log, "log", fg_color="transparent", width=90, height=24)
        self.log_btn.grid(row=3, column=0, sticky="w", padx=8)
        self.log_box = ctk.CTkTextbox(pc, height=130, font=ctk.CTkFont(family="Consolas", size=11), corner_radius=10,
                                      state="disabled", wrap="word")
        self.log_box.grid(row=4, column=0, sticky="ew", padx=10, pady=(0, 10))

    def _toggle_log(self):
        if self.log_box.winfo_ismapped():
            self.log_box.grid_forget()
            self.log_btn.configure(text="▸ Журнал")
        else:
            self.log_box.grid(row=4, column=0, sticky="ew", padx=10, pady=(0, 10))
            self.log_btn.configure(text="▾ Журнал")

    # ============================================================ бібліотека
    def _on_tab(self):
        if self.tabs.get() == self.T_LIB:
            self._refresh_lib(force=True)

    def _lib_tick(self):
        try:
            if self.tabs.get() == self.T_LIB:
                self._refresh_lib()
        except Exception:
            traceback.print_exc()
        self.root.after(3000, self._lib_tick)

    def _status_of(self, folder, part):
        return self.live.get((str(folder), part["n"])) or core.part_status(folder, part)

    def _refresh_lib(self, force=False):
        projs = core.list_projects()
        sig = tuple((str(d), p.get("state"), tuple((x["n"], self._status_of(d, x), x.get("uploaded")) for x in p["parts"]))
                    for d, p in projs)
        if sig == self.lib_sig and not force:
            return
        self.lib_sig = sig
        valid = {(str(d), x["n"]) for d, p in projs for x in p["parts"]}
        self.sel &= valid
        for w in self.lib.winfo_children():
            w.destroy()
        if not projs:
            ctk.CTkLabel(self.lib, text="Тут з'являться ваші ролики.\nДодайте посилання на вкладці «Нове відео».",
                         font=self.F(14), text_color=MUTED).grid(row=0, column=0, pady=60)
        for i, (d, p) in enumerate(projs):
            self._project_card(i, d, p)
        self._update_process_btn()

    def _project_card(self, row, d, p):
        key = str(d)
        card = ctk.CTkFrame(self.lib, fg_color=CARD, corner_radius=12)
        card.grid(row=row, column=0, sticky="ew", padx=2, pady=4)
        card.columnconfigure(1, weight=1)
        parts = p.get("parts", [])
        sts = [self._status_of(d, x) for x in parts]
        done, up = sts.count("done"), sum(1 for x in parts if x.get("uploaded"))
        busy = any(s in ("working", "queued") for s in sts)
        if p.get("state") == "ready" and (busy or key in self.expanded or not self.expanded and row == 0):
            self.expanded.add(key)
        opened = key in self.expanded
        arrow = ctk.CTkButton(card, text="▾" if opened else "▸", width=30, height=30, fg_color="transparent",
                              hover_color=BTN_H, font=self.F(15), command=lambda: self._toggle_proj(key))
        arrow.grid(row=0, column=0, padx=(6, 0), pady=6)
        title = p.get("title", d.name)
        lbl = ctk.CTkLabel(card, text=title if len(title) < 60 else title[:57] + "…", font=self.F(14, "bold"),
                           anchor="w", cursor="hand2")
        lbl.grid(row=0, column=1, sticky="ew", padx=6)
        lbl.bind("<Button-1>", lambda e: self._toggle_proj(key))
        if p.get("state") != "ready":
            info, col = ("⏳ готується…" if self.job else "⚠ нарізку перервано — видаліть і додайте знову"), YELLOW
        else:
            info, col = f"✅ {done}/{len(parts)}   📤 {up}", (GREEN if done == len(parts) and parts else MUTED)
        ctk.CTkLabel(card, text=info, font=self.F(12), text_color=col).grid(row=0, column=2, padx=6)
        bb = ctk.CTkFrame(card, fg_color="transparent")
        bb.grid(row=0, column=3, padx=(0, 6))
        self._btn(bb, "☑", lambda: self._sel_project(d, p), "proj_all", width=32).pack(side="left", padx=2)
        self._btn(bb, "📝", lambda: self._copy_prompt(d), "proj_prompt", width=32).pack(side="left", padx=2)
        self._btn(bb, "📁", lambda: open_path(d), "proj_folder", width=32).pack(side="left", padx=2)
        self._btn(bb, "🗑", lambda: self._delete_project(d, p), "proj_delete", width=32,
                  hover_color="#7A2433").pack(side="left", padx=2)
        if not opened or p.get("state") != "ready":
            return
        lines = p.get("lines", [])
        box = ctk.CTkFrame(card, fg_color="transparent")
        box.grid(row=1, column=0, columnspan=4, sticky="ew", padx=8, pady=(0, 8))
        box.columnconfigure(3, weight=1)
        for j, part in enumerate(parts):
            n = part["n"]
            st = sts[j]
            k = (key, n)
            v = tk.BooleanVar(value=k in self.sel)
            cb = ctk.CTkCheckBox(box, text=f"Частина {n:02d}", variable=v, fg_color=ACCENT, hover_color=ACCENT_H,
                                 font=self.F(12, "bold"), checkbox_width=20, checkbox_height=20, width=120,
                                 command=lambda k=k, v=v: self._toggle_sel(k, v.get()))
            cb.grid(row=j, column=0, sticky="w", pady=2)
            tip(cb, "part_check")
            if st in ("working", "queued"):
                cb.configure(state="disabled")
            ctk.CTkLabel(box, text=f"{core.fmt_ts(part['start'], False)}–{core.fmt_ts(part['end'], False)}",
                         font=self.F(12), text_color=MUTED).grid(row=j, column=1, padx=8)
            txt, colr = STATUS.get(st, STATUS["new"])
            sl = ctk.CTkLabel(box, text=txt, font=self.F(12), text_color=colr, width=130, anchor="w")
            sl.grid(row=j, column=2, padx=4)
            if st == "error" and part.get("error"):
                tip(sl, "Помилка: " + part["error"])
            first = next((ln.get("orig", ln["text"]) for ln in lines if part["start"] - 0.01 <= ln["start"] < part["end"]), "")
            ctk.CTkLabel(box, text=(first[:48] + "…") if len(first) > 48 else first, font=self.F(11),
                         text_color=MUTED, anchor="w").grid(row=j, column=3, sticky="ew", padx=6)
            play = self._btn(box, "▶", lambda n=n: open_path(core.part_video(d, n)), "part_play", width=32, height=26)
            play.grid(row=j, column=4, padx=2)
            if st != "done":
                play.configure(state="disabled")
            upl = part.get("uploaded")
            self._btn(box, "📤 залито" if upl else "📤", lambda n=n, u=upl: self._set_uploaded(d, n, not u),
                      "part_up", width=86 if upl else 32, height=26, fg_color="#2E6B4F" if upl else BTN
                      ).grid(row=j, column=5, padx=2)

    def _toggle_proj(self, key):
        if key in self.expanded:
            self.expanded.discard(key)
        else:
            self.expanded.add(key)
        self._refresh_lib(force=True)

    def _toggle_sel(self, k, on):
        (self.sel.add if on else self.sel.discard)(k)
        self._update_process_btn()

    def _update_process_btn(self):
        n = len(self.sel)
        self.btn_process.configure(text=f"▶   Обробити позначені ({n})" if n else "Позначте частини для обробки",
                                   state="normal" if n else "disabled")

    def _sel_new(self):
        for d, p in core.list_projects():
            for x in p.get("parts", []):
                if self._status_of(d, x) in ("new", "error"):
                    self.sel.add((str(d), x["n"]))
                    self.expanded.add(str(d))
        self._refresh_lib(force=True)

    def _sel_none(self):
        self.sel.clear()
        self._refresh_lib(force=True)

    def _sel_project(self, d, p):
        keys = {(str(d), x["n"]) for x in p.get("parts", []) if self._status_of(d, x) in ("new", "error")}
        if keys and keys <= self.sel:
            self.sel -= keys
        else:
            self.sel |= keys
        self.expanded.add(str(d))
        self._refresh_lib(force=True)

    def _set_uploaded(self, d, n, val):
        try:
            core.update_part(d, n, uploaded=val)
        except Exception as e:
            messagebox.showerror(APP_NAME, str(e))
        self._refresh_lib(force=True)

    def _delete_project(self, d, p):
        if any(self._status_of(d, x) in ("working", "queued") for x in p.get("parts", [])):
            messagebox.showinfo(APP_NAME, "Цей ролик зараз у черзі або обробляється. Спершу натисніть «Стоп».")
            return
        if not messagebox.askyesno(APP_NAME, f"Видалити ролик «{p.get('title', d.name)}» з усіма частинами?\n"
                                             "Це назавжди."):
            return
        shutil.rmtree(d, ignore_errors=True)
        self._refresh_lib(force=True)

    def _copy_prompt(self, d):
        p = Path(d) / "Промпт для ШІ.txt"
        if not p.exists():
            messagebox.showinfo(APP_NAME, "Для цього ролика промпту немає (текст не розпізнано).")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(p.read_text(encoding="utf-8"))
        messagebox.showinfo(APP_NAME, "Промпт скопійовано. Вставте його в Claude або Gemini.\n"
                                      "Відповідь можна вставити у «Перевірка тексту.txt», якщо увімкнено перевірку тексту.")

    # ============================================================ дії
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

    def _collect(self):
        def num(key, default, cast=float):
            try:
                return cast(float(str(getattr(self, "v_" + key).get()).replace(",", ".")))
            except (tk.TclError, ValueError, AttributeError):
                return default
        s = dict(self.s)
        for k in DEFAULTS:
            v = getattr(self, "v_" + k, None)
            if v is not None and k not in ("minutes", "count", "trim_start", "trim_end"):
                s[k] = v.get()
        cnt = num("count", 0, int)
        s.update({"minutes": max(0.5, num("minutes", 3.0)), "count": max(0, cnt),
                  "mode": "count" if cnt > 0 else "len", "trim_start": num("trim_start", 0, int),
                  "trim_end": num("trim_end", 0, int)})
        self.s = s
        save_settings(s)
        o = dict(s, transcribe=True, value=s["count"] if cnt > 0 else s["minutes"])
        o["review_cb"] = self._review_wait
        return o

    def _enqueue(self, task):
        self.pending += 1
        self.tasks.put(task)
        self._update_queue()

    def _start(self):
        items = [x.strip().strip('"') for x in self.links.get("1.0", "end").splitlines() if x.strip()]
        if not items:
            messagebox.showinfo(APP_NAME, "Вставте посилання на відео або виберіть файл.")
            return
        opts = self._collect()
        for it in items:
            self._enqueue({"kind": "prepare", "item": it, "opts": opts, "auto": AUTO.get(opts.get("auto"), 0)})
        self.links.delete("1.0", "end")
        self._log(f"Додано в чергу: {len(items)} відео")

    def _process_selected(self):
        if not self.sel:
            return
        opts = self._collect()
        by = {}
        for f, n in sorted(self.sel):
            by.setdefault(f, []).append(n)
        for f, nums in by.items():
            for n in nums:
                self.live[(f, n)] = "queued"
            self._enqueue({"kind": "parts", "folder": f, "nums": nums, "opts": opts})
        self.sel.clear()
        self._refresh_lib(force=True)

    def _stop(self):
        dropped = 0
        while True:
            try:
                t = self.tasks.get_nowait()
                dropped += 1
                if t.get("kind") == "parts":
                    for n in t["nums"]:
                        self.live.pop((t["folder"], n), None)
            except queue.Empty:
                break
        self.pending -= dropped
        if self.job:
            self.job.cancel()
        if self.review_event:
            self.review_event.set()
        self.status.configure(text="Зупиняю…")
        self._update_queue()
        self.lib_sig = None

    def _review_wait(self, path):
        ev = threading.Event()
        self.review_event = ev
        self.q.put(("review", path, ev))
        ev.wait()
        self.review_event = None

    # ============================================================ робочий потік
    def _loop(self):
        while True:
            t = self.tasks.get()
            job = self.job = core.Job()
            self.q.put(("busy",))
            log = lambda m: self.q.put(("log", m))  # noqa
            prog = lambda stage, frac: self.q.put(("prog", stage, frac))  # noqa
            try:
                if t["kind"] == "prepare":
                    log(f"▶ {t['item']}")
                    folder = core.prepare_item(t["item"], t["opts"], log, prog, job)
                    self.q.put(("refresh",))
                    p = core.load_project(folder)
                    nums = [x["n"] for x in p["parts"]][:t["auto"]]
                    if nums:
                        for n in nums:
                            self.q.put(("live", str(folder), n, "queued"))
                        self.q.put(("enqueue", {"kind": "parts", "folder": str(folder), "nums": nums,
                                                "opts": t["opts"]}))
                    log(f"✔ Нарізано: {folder.name}")
                else:
                    log(f"▶ Обробка: {Path(t['folder']).name}, частини {', '.join(map(str, t['nums']))}")
                    core.process_parts(t["folder"], t["nums"], t["opts"], log, prog, job,
                                       on_status=lambda f, n, st, err: self.q.put(("live", str(f), n, st)))
                    log("✔ Готово")
                self.did_work = True
            except core.Cancelled:
                log("Зупинено.")
                if t["kind"] == "parts":
                    for n in t["nums"]:
                        try:
                            core.update_part(t["folder"], n, status="new")
                        except Exception:
                            pass
            except Exception as e:
                tb = traceback.format_exc()
                try:
                    with open(core.data_dir() / "log.txt", "a", encoding="utf-8") as fh:
                        fh.write(f"\n--- {t.get('item') or t.get('folder')}\n{tb}")
                except OSError:
                    pass
                log(f"✖ Помилка: {friendly_error(e)}")
                if t["kind"] == "parts":
                    for n in t["nums"]:
                        try:
                            core.update_part(t["folder"], n, status="error", error=str(e)[-300:])
                        except Exception:
                            pass
            finally:
                self.job = None
                self.q.put(("task_done", t, job.cancelled))

    # ============================================================ події
    def _stage(self, idx):
        for i, lb in enumerate(self.stage_lbls):
            name = STAGES[i][0]
            if i < idx:
                lb.configure(text="✓ " + name, text_color=GREEN)
            elif i == idx:
                lb.configure(text="● " + name, text_color=ACCENT)
            else:
                lb.configure(text="○ " + name, text_color=MUTED)

    def _update_queue(self):
        busy = self.pending > 0
        waiting = max(0, self.pending - (1 if self.job else 0))
        self.queue_lbl.configure(text=f"у черзі: {waiting}" if waiting else "")
        self.btn_stop.configure(state="normal" if busy else "disabled")

    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self._log(msg[1])
                elif kind == "prog":
                    _, stage, frac = msg
                    self.status.configure(text=f"{stage}… {int(frac * 100)}%" if frac < 1 else stage)
                    self.pbar.set(max(0.0, min(1.0, frac)))
                    for i, (_, keys) in enumerate(STAGES):
                        if stage.startswith(keys):
                            self._stage(i)
                            break
                elif kind == "busy":
                    self._stage(-1)
                    self._update_queue()
                elif kind == "live":
                    _, f, n, st = msg
                    if st in ("queued", "working"):
                        self.live[(f, n)] = st
                    else:
                        self.live.pop((f, n), None)
                    self.lib_sig = None
                elif kind == "enqueue":
                    self._enqueue(msg[1])
                elif kind == "refresh":
                    self.lib_sig = None
                elif kind == "review":
                    _, path, ev = msg
                    open_path(path)
                    messagebox.showinfo(APP_NAME, "Перевірте й виправте текст у файлі, що відкрився "
                                                  "(можна вставити відповідь Claude/Gemini).\n"
                                                  "Збережіть файл і натисніть OK — продовжу озвучку.")
                    ev.set()
                elif kind == "task_done":
                    _, t, cancelled = msg
                    self.pending = max(0, self.pending - 1)
                    if t["kind"] == "parts":
                        for n in t["nums"]:
                            self.live.pop((t["folder"], n), None)
                    self.lib_sig = None
                    self._update_queue()
                    if self.pending == 0:
                        self.pbar.set(0)
                        self.status.configure(text="Черга виконана" if self.did_work and not cancelled
                                              else "Готово до роботи")
                        if self.did_work and not cancelled and self.v_shutdown.get() and core.IS_WIN:
                            subprocess.Popen(["shutdown", "/s", "/t", "120"], creationflags=core.NO_WINDOW)
                            self._log("Комп'ютер вимкнеться через 2 хв (скасувати: Win+R → shutdown /a).")
                        self.did_work = False
                    if self.tabs.get() == self.T_LIB:
                        self._refresh_lib()
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _log(self, m):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", time.strftime("%H:%M ") + m + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _on_close(self):
        if self.pending and not messagebox.askyesno(APP_NAME, "Обробка ще йде. Зупинити й вийти?"):
            return
        if self.pending:
            self._stop()
        self._collect()
        self.root.destroy()


def make_root():
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    return ctk.CTk()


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


def _demo_project():
    """Демо-ролик для скріншота інтерфейсу в CI."""
    d = core.output_root() / "Демо — Наречена генерала"
    d.mkdir(parents=True, exist_ok=True)
    parts = []
    for i, st in enumerate(["done", "done", "error", "new", "new"], 1):
        parts.append({"n": i, "start": (i - 1) * 185.0, "end": i * 185.0, "status": st, "uploaded": i == 1,
                      "error": "приклад помилки" if st == "error" else ""})
        if st == "done":
            core.part_dir(d, i).mkdir(exist_ok=True)
            core.part_video(d, i).write_bytes(b"0")
    lines = [{"id": i, "speaker": 1, "start": (i - 1) * 185.0 + 1, "end": (i - 1) * 185.0 + 3,
              "text": t, "orig": t} for i, t in enumerate(["Ты правда думала, что я тебя не найду?",
                                                           "Генерал вернулся раньше, чем все ждали.",
                                                           "Эта свадьба не состоится!", "Кто прислал это письмо?",
                                                           "Я всё помню, сестра."], 1)]
    core.save_project(d, {"v": 2, "title": "Наречена генерала — серія 1", "created": "2099-01-01 00:00:00",
                          "state": "ready", "parts": parts, "lines": lines, "source": "оригінал.mp4"})
    return d


def selftest_ui(out_png):
    """Скріншоти трьох вкладок для перегляду без Windows."""
    from PIL import Image, ImageGrab
    core.setup_env()
    demo = _demo_project()
    root = make_root()
    app = App(root)
    root.geometry("860x960+0+0")
    shots = []
    steps = [lambda: None,
             lambda: (app.tabs.set(app.T_LIB), app._on_tab(), app.live.__setitem__((str(demo), 4), "working"),
                      app.sel.add((str(demo), 5)), app._refresh_lib(force=True),
                      app.status.configure(text="Озвучую… 42%"), app.pbar.set(0.42), app._stage(6)),
             lambda: app.tabs.set(app.T_SET)]

    def grab(i=0):
        root.update()
        if i > 0:
            x, y = root.winfo_rootx(), root.winfo_rooty()
            w, h = root.winfo_width(), root.winfo_height()
            try:
                shots.append(ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True))
            except Exception:
                shots.append(ImageGrab.grab())
        if i < len(steps):
            steps[i]()
            root.after(1200, lambda: grab(i + 1))
        else:
            W = sum(s.width for s in shots)
            img = Image.new("RGB", (W, max(s.height for s in shots)))
            xo = 0
            for s in shots:
                img.paste(s, (xo, 0))
                xo += s.width
            img.save(out_png)
            shutil.rmtree(demo, ignore_errors=True)
            root.destroy()

    root.after(1500, grab)
    root.mainloop()


def selftest_ai(out_path):
    """CI (процесор): модулі ШІ + наскрізна обробка: нарізка → частина 1 з малими моделями."""
    lines, ok = [], True
    try:
        import numpy as np
        core.setup_env()
        import ai
        import dub
        log = lambda m: lines.append(str(m))  # noqa
        tmp = core.data_dir() / "ai_test"
        tmp.mkdir(exist_ok=True)
        job = core.Job()
        ai.ensure(log, lambda f: None, job)
        phrases = [("Ryan", "Привет! Я так долго тебя искал, где ты была всё это время?"),
                   ("Serena", "Я ждала тебя у старого моста, но ты так и не пришёл."),
                   ("Ryan", "Прости меня. Больше я тебя никогда не оставлю.")]
        items = [{"text": t, "voice": v, "instruct": ai.instruct("neutral"), "out": str(tmp / f"p{i}.wav")}
                 for i, (v, t) in enumerate(phrases)]
        for it in items:
            Path(it["out"]).unlink(missing_ok=True)
        ai.run("tts", {"items": items, "language": "ru", "small": True}, log, lambda f: None, job)
        speech = []
        for it in items:
            speech += [dub.read_audio(it["out"], sr=44100), np.zeros(44100, "float32")]
        dub.write_wav(tmp / "speech.wav", np.concatenate(speech), sr=44100)
        dur = sum(x.size for x in speech) / 44100
        shutil.copyfile(core.find_font(), tmp / "_font.ttf")
        (tmp / "_sub.txt").write_text("Это вшитый субтитр для теста", encoding="utf-8")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=960x540:r=25:d={dur:.2f}",
                        "-f", "lavfi", "-i", f"sine=f=110:d={dur:.2f}", "-i", "speech.wav", "-filter_complex",
                        "[0:v]drawtext=fontfile=_font.ttf:textfile=_sub.txt:fontsize=34:fontcolor=white:"
                        "borderw=2:bordercolor=black:x=(w-tw)/2:y=h-70[v];[1:a]volume=0.15[m];"
                        "[2:a][m]amix=inputs=2:normalize=0[a]", "-map", "[v]", "-map", "[a]",
                        "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "test.mp4"],
                       check=True, cwd=str(tmp), creationflags=core.NO_WINDOW)
        core.MODELS["Швидко"] = "tiny"
        opts = dict(DEFAULTS, model="Швидко", lang="Російська", mode="count", value=1,
                    sep_model="Швидко (MDX-Net)", small_models=True)
        folder = core.prepare_item(str(tmp / "test.mp4"), opts, log, lambda st, f: None, job)
        p = core.load_project(folder)
        lines.append(f"parts: {[(x['n'], x['status']) for x in p['parts']]}, lines: {len(p['lines'])}")
        core.process_parts(folder, [1], opts, log, lambda st, f: None, job)
        p = core.load_project(folder)
        lines.append(f"after: {[(x['n'], x['status'], x.get('error')) for x in p['parts']]} voices={p.get('voices')}")
        part = core.part_dir(folder, 1)
        for f in sorted(part.iterdir()):
            lines.append(f"{f.name}: {f.stat().st_size}")
        info = core.ffprobe_info(core.part_video(folder, 1))
        lines.append(f"final: {info}")
        lines.append((part / "Текст.txt").read_text(encoding="utf-8")[:1500])
        lines.append("emotions: " + ", ".join(str(ln.get("emotion")) for ln in p["lines"]))
        if not (info["height"] == 1920 and info["audio"] and (part / "Нова озвучка.wav").exists()
                and p["parts"][0]["status"] == "done"):
            ok = False
        for img_t in (1.0, 5.0):
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(img_t), "-i", str(core.part_video(folder, 1)),
                            "-frames:v", "1", "-vf", "scale=360:-1",
                            str(Path(out_path).with_name(f"frame_{int(img_t)}.jpg"))], creationflags=core.NO_WINDOW)
        shutil.copyfile(core.part_video(folder, 1), Path(out_path).with_name("part1.mp4"))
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
