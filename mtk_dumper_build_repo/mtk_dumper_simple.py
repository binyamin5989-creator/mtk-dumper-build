# -*- coding: utf-8 -*-
"""
MTK One-Click ROM Dumper v2
=============================
כלי GUI לשאיבת ROM (Readback) ושחזור (Restore) באמצעות SP Flash Tool.

פיצ'רים:
  - פרופילים: שמירת כמה מכשירים שונים (כל אחד עם Scatter/SPFT/פלט משלו)
  - שאיבה בלחיצה אחת, עם תיקיית גיבוי מתוארכת (כדי שגיבויים ישנים לא נדרסים)
  - חישוב SHA256 לכל קובץ שנשאב (לבדיקת תקינות)
  - דחיסת כל הגיבוי ל-ZIP אחד בסיום
  - קובץ לוג קבוע שנשמר בדיסק לכל הרצה
  - פתיחת תיקיית הפלט אוטומטית + הודעת סיום
  - מצב שחזור (Restore): כתיבה חזרה של partition שגובה בעבר לאותו מכשיר
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from serial.tools import list_ports
    HAS_PYSERIAL = True
except ImportError:
    HAS_PYSERIAL = False

CONFIG_FILE = os.path.join(os.path.expanduser("~"), ".mtk_dumper_config.json")

# Vendor ID של MediaTek בממשק ה-USB במצב BROM/Preloader - משותף לכל השבבים,
# ה-PID (המזהה הספציפי) משתנה בין דגמים ולכן לא נבדק, רק ה-VID.
MEDIATEK_USB_VID = "0E8D"

COMMON_SPFT_LOCATIONS = [
    r"C:\Program Files\SP_Flash_Tool",
    r"C:\Program Files (x86)\SP_Flash_Tool",
    r"C:\SP_Flash_Tool",
    os.path.join(os.path.expanduser("~"), "Desktop", "SP_Flash_Tool"),
    os.path.join(os.path.expanduser("~"), "Downloads", "SP_Flash_Tool"),
]

DEFAULT_PROFILE_NAME = "המכשיר שלי"


# --------------------------------------------------------------------------
# עזרים כלליים
# --------------------------------------------------------------------------
def find_flash_tool_auto():
    search_roots = [
        r"C:\Program Files", r"C:\Program Files (x86)",
        os.path.expanduser("~") + r"\Desktop",
        os.path.expanduser("~") + r"\Downloads",
    ]
    for base in COMMON_SPFT_LOCATIONS:
        if os.path.isfile(os.path.join(base, "flash_tool.exe")):
            return base
    for root_dir in search_roots:
        if not os.path.isdir(root_dir):
            continue
        for name in os.listdir(root_dir):
            if any(k in name.lower() for k in ("flash", "spft", "sp_flash")):
                candidate_dir = os.path.join(root_dir, name)
                if os.path.isfile(os.path.join(candidate_dir, "flash_tool.exe")):
                    return candidate_dir
    return None


def _dir_has_mtk_entry(d):
    """בודק אם בתיקייה d יש mtk.exe (מקומפל, עדיף) או mtk.py (דורש Python)."""
    return os.path.isfile(os.path.join(d, "mtk.exe")) or os.path.isfile(os.path.join(d, "mtk.py"))


def find_mtkclient_auto():
    """מנסה לאתר תיקיית mtkclient (עם mtk.exe מקומפל, או mtk.py) במיקומים נפוצים."""
    search_roots = [
        os.path.expanduser("~") + r"\Desktop",
        os.path.expanduser("~") + r"\Downloads",
        os.path.expanduser("~") + r"\Documents",
        r"C:\\",
    ]
    for root_dir in search_roots:
        if not os.path.isdir(root_dir):
            continue
        try:
            for name in os.listdir(root_dir):
                candidate_dir = os.path.join(root_dir, name)
                if os.path.isdir(candidate_dir) and "mtkclient" in name.lower():
                    if _dir_has_mtk_entry(candidate_dir):
                        return candidate_dir
                    # לפעמים זה תיקיית ZIP שחולצה עם תת-תיקייה נוספת בפנים
                    for sub in os.listdir(candidate_dir):
                        sub_dir = os.path.join(candidate_dir, sub)
                        if os.path.isdir(sub_dir) and _dir_has_mtk_entry(sub_dir):
                            return sub_dir
        except OSError:
            continue
    return None


def resolve_mtk_command(mtkclient_dir, python_exe):
    """
    מחזיר רשימת פקודה (prefix) להרצת mtkclient, בהתאם למה שקיים בתיקייה:
      - אם יש mtk.exe מקומפל - מריצים אותו ישירות, בלי Python.
      - אחרת, אם יש mtk.py - מריצים עם python_exe.
    מחזיר None אם לא נמצא אף אחד מהם.
    """
    if not mtkclient_dir:
        return None
    exe_path = os.path.join(mtkclient_dir, "mtk.exe")
    py_path = os.path.join(mtkclient_dir, "mtk.py")
    if os.path.isfile(exe_path):
        return [exe_path]
    if os.path.isfile(py_path):
        return [python_exe or "python", py_path]
    return None


def find_scatter_near(path_hint):
    if not path_hint:
        return None
    folder = path_hint if os.path.isdir(path_hint) else os.path.dirname(path_hint)
    if not folder or not os.path.isdir(folder):
        return None
    for name in os.listdir(folder):
        if "scatter" in name.lower() and name.lower().endswith(".txt"):
            return os.path.join(folder, name)
    return None


def parse_scatter(scatter_path):
    """מחלץ partitions + שם פרויקט/מכשיר אם מצוין בקובץ."""
    with open(scatter_path, "r", encoding="utf-8", errors="ignore") as f:
        content = f.read()

    partitions = []
    blocks = re.split(r"-\s*partition_index\s*:", content)[1:]
    for block in blocks:
        name_m = re.search(r"partition_name\s*:\s*(\S+)", block)
        addr_m = re.search(r"linear_start_addr\s*:\s*(0x[0-9A-Fa-f]+)", block)
        size_m = re.search(r"partition_size\s*:\s*(0x[0-9A-Fa-f]+)", block)
        if name_m and addr_m and size_m:
            partitions.append({
                "name": name_m.group(1),
                "start_addr": addr_m.group(1),
                "length": size_m.group(1),
            })

    project_m = re.search(r"project\s*:\s*(\S+)", content, re.I)
    platform_m = re.search(r"platform\s*:\s*(\S+)", content, re.I)
    device_info = {
        "project": project_m.group(1) if project_m else "לא ידוע",
        "platform": platform_m.group(1) if platform_m else "לא ידוע",
        "partitions_count": len(partitions),
    }
    return partitions, device_info


def sha256_of_file(path, chunk_size=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def detect_mediatek_ports():
    """
    מחזיר סט של מזהי פורטים (hwid) שמשויכים כרגע להתקן MediaTek במצב
    BROM/Preloader (לפי VID 0E8D). אם pyserial לא מותקן, מחזיר סט ריק.
    """
    found = set()
    if not HAS_PYSERIAL:
        return found
    try:
        for port in list_ports.comports():
            hwid = (port.hwid or "").upper()
            if MEDIATEK_USB_VID in hwid:
                found.add(port.device + "|" + hwid)
    except Exception:
        pass
    return found


def open_in_explorer(path):
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)  # noqa
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


# --------------------------------------------------------------------------
# ניהול פרופילים (מצב קונפיגורציה)
# --------------------------------------------------------------------------
class ProfileStore:
    """כל פרופיל = מכשיר אחד: spft_dir / scatter_path / output_dir."""

    def __init__(self):
        self.cfg = load_config()
        if "profiles" not in self.cfg:
            legacy = {
                "spft_dir": self.cfg.get("spft_dir", ""),
                "scatter_path": self.cfg.get("scatter_path", ""),
                "output_dir": self.cfg.get("output_dir", "") or os.path.join(
                    os.path.expanduser("~"), "Desktop", "MTK_Dump"),
            }
            self.cfg["profiles"] = {DEFAULT_PROFILE_NAME: legacy}
            self.cfg["last_profile"] = DEFAULT_PROFILE_NAME
            self._save()

    def names(self):
        return list(self.cfg["profiles"].keys())

    def get(self, name):
        prof = self.cfg["profiles"].setdefault(name, {
            "engine": "spft",
            "spft_dir": "", "scatter_path": "",
            "mtkclient_dir": "", "python_exe": "python",
            "output_dir": os.path.join(os.path.expanduser("~"), "Desktop", f"MTK_Dump_{name}")
        })
        # השלמת שדות חסרים לפרופילים ישנים שנוצרו לפני תמיכת ה-engine
        prof.setdefault("engine", "spft")
        prof.setdefault("mtkclient_dir", "")
        prof.setdefault("python_exe", "python")
        return prof

    def set_field(self, name, field, value):
        self.get(name)[field] = value
        self._save()

    def add_profile(self, name):
        if name and name not in self.cfg["profiles"]:
            self.get(name)
            self._save()

    def remove_profile(self, name):
        if name in self.cfg["profiles"] and len(self.cfg["profiles"]) > 1:
            del self.cfg["profiles"][name]
            self._save()

    @property
    def last_profile(self):
        lp = self.cfg.get("last_profile")
        return lp if lp in self.cfg["profiles"] else self.names()[0]

    @last_profile.setter
    def last_profile(self, name):
        self.cfg["last_profile"] = name
        self._save()

    def _save(self):
        save_config(self.cfg)


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
class DumperApp:
    def __init__(self, root):
        self.root = root
        root.title("MTK ROM Dumper")
        root.geometry("560x560")

        self.store = ProfileStore()
        self.active_profile = tk.StringVar(value=self.store.last_profile)
        self.stop_flag = False
        self.proc = None
        self.is_dumping = False
        self._known_mtk_ports = set()
        self._watcher_stop = False

        self._build_ui()
        self._auto_setup_if_needed(initial=True)
        self._start_watcher_thread()

    def _start_watcher_thread(self):
        t = threading.Thread(target=self._watcher_loop, daemon=True)
        t.start()

    def _watcher_loop(self):
        """רץ ברקע כל הזמן: סורק פורטים, ומזהה חיבור חדש של מכשיר MediaTek."""
        self._known_mtk_ports = detect_mediatek_ports()
        while not self._watcher_stop:
            time.sleep(1.0)
            if not self.var_auto_detect.get():
                # עדיין נעדכן את הסט כדי לא "לתפוס" כחדש משהו שחובר בזמן שהמצב כבוי
                self._known_mtk_ports = detect_mediatek_ports()
                continue
            current = detect_mediatek_ports()
            new_ones = current - self._known_mtk_ports
            self._known_mtk_ports = current
            if new_ones and not self.is_dumping:
                self.root.after(0, self._on_auto_device_detected)

    def _on_auto_device_detected(self):
        self._log("🔌 זוהה חיבור מכשיר MediaTek - מתחיל שאיבה אוטומטית...")
        self._on_dump_clicked()

    # ---------------------------------------------------------------- UI --
    def _build_ui(self):
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=12, pady=(12, 0))
        ttk.Label(top, text="פרופיל (מכשיר):").pack(side="right", padx=(6, 0))
        self.profile_combo = ttk.Combobox(top, textvariable=self.active_profile,
                                           values=self.store.names(), state="readonly", width=24)
        self.profile_combo.pack(side="right")
        self.profile_combo.bind("<<ComboboxSelected>>", lambda e: self._on_profile_changed())
        ttk.Button(top, text="+ חדש", width=7, command=self._new_profile).pack(side="right", padx=6)
        ttk.Button(top, text="📖 הוראות שימוש", command=self._open_help).pack(side="left", padx=6)

        title = ttk.Label(self.root, text="שאיבת ROM מלאה בלחיצה אחת",
                           font=("Segoe UI", 14, "bold"))
        title.pack(pady=(14, 2))

        self.device_info_var = tk.StringVar(value="")
        ttk.Label(self.root, textvariable=self.device_info_var, foreground="#555").pack()

        self.status_var = tk.StringVar(value="מוכן.")
        ttk.Label(self.root, textvariable=self.status_var, foreground="gray").pack(pady=(0, 8))

        self.big_button = tk.Button(
            self.root, text="⚡ שאב עכשיו", font=("Segoe UI", 16, "bold"),
            bg="#2e7d32", fg="white", activebackground="#1b5e20",
            height=2, command=self._on_dump_clicked
        )
        self.big_button.pack(fill="x", padx=30, pady=6)

        auto_frame = ttk.Frame(self.root)
        auto_frame.pack(pady=(0, 4))
        self.var_auto_detect = tk.BooleanVar(value=HAS_PYSERIAL)
        auto_chk = ttk.Checkbutton(
            auto_frame,
            text="🔌 זיהוי אוטומטי - התחל שאיבה ברגע שהמכשיר מתחבר (בלי ללחוץ על כלום)",
            variable=self.var_auto_detect
        )
        auto_chk.pack()
        if not HAS_PYSERIAL:
            auto_chk.configure(state="disabled")
            ttk.Label(auto_frame, foreground="#b71c1c",
                      text="(לא זמין - יש להתקין: pip install pyserial)").pack()

        opts = ttk.Frame(self.root)
        opts.pack(pady=(0, 8))
        self.var_zip = tk.BooleanVar(value=True)
        self.var_checksum = tk.BooleanVar(value=True)
        self.var_open_after = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="דחוס ל-ZIP בסיום", variable=self.var_zip).pack(side="right", padx=6)
        ttk.Checkbutton(opts, text="חשב SHA256", variable=self.var_checksum).pack(side="right", padx=6)
        ttk.Checkbutton(opts, text="פתח תיקייה בסיום", variable=self.var_open_after).pack(side="right", padx=6)

        self.progress = ttk.Progressbar(self.root, mode="determinate")
        self.progress.pack(fill="x", padx=30, pady=(0, 8))

        btns = ttk.Frame(self.root)
        btns.pack(pady=(0, 6))
        ttk.Button(btns, text="⚙ הגדרות פרופיל", command=self._open_settings).pack(side="right", padx=4)
        ttk.Button(btns, text="↩ שחזור (Restore)", command=self._open_restore).pack(side="right", padx=4)

        log_frame = ttk.LabelFrame(self.root, text="יומן")
        log_frame.pack(fill="both", expand=True, padx=10, pady=10)
        self.log_text = tk.Text(log_frame, height=10, state="disabled")
        self.log_text.pack(fill="both", expand=True)

        self._refresh_device_info_label()

    def _log(self, msg, also_file=None):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        self.root.update_idletasks()
        if also_file:
            try:
                with open(also_file, "a", encoding="utf-8") as f:
                    f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
            except OSError:
                pass

    # ------------------------------------------------------------ profile --
    def _prof(self, field):
        return self.store.get(self.active_profile.get()).get(field, "")

    def _set_prof(self, field, value):
        self.store.set_field(self.active_profile.get(), field, value)

    def _on_profile_changed(self):
        self.store.last_profile = self.active_profile.get()
        self._auto_setup_if_needed(initial=False)
        self._refresh_device_info_label()

    def _new_profile(self):
        win = tk.Toplevel(self.root)
        win.title("פרופיל חדש")
        win.geometry("320x120")
        ttk.Label(win, text="שם המכשיר/פרופיל:").pack(pady=(16, 4))
        entry = ttk.Entry(win)
        entry.pack(pady=4, padx=20, fill="x")

        def confirm():
            name = entry.get().strip()
            if name:
                self.store.add_profile(name)
                self.profile_combo.configure(values=self.store.names())
                self.active_profile.set(name)
                self.store.last_profile = name
                win.destroy()
                self._open_settings()

        ttk.Button(win, text="צור", command=confirm).pack(pady=8)

    def _open_help(self):
        """חלון הוראות שימוש מלא, כתוב בתוך התוכנה עצמה."""
        win = tk.Toplevel(self.root)
        win.title("הוראות שימוש")
        win.geometry("620x560")

        container = ttk.Frame(win)
        container.pack(fill="both", expand=True, padx=8, pady=8)

        text = tk.Text(container, wrap="word", font=("Segoe UI", 10), padx=12, pady=10)
        vsb = ttk.Scrollbar(container, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)

        help_content = """לפני שמתחילים - מה צריך להיות מוכן מראש

1. SP Flash Tool מותקן במחשב (תיקייה שבתוכה הקובץ flash_tool.exe).
2. קובץ Scatter (טקסט בשם דומה ל-MT6765_Android_scatter.txt) ששייך
   בדיוק לדגם/שבב של המכשיר שלך. הקובץ הזה בדרך כלל מגיע יחד עם קובץ
   ה-ROM/Firmware המקורי של היצרן.
3. חיבור USB תקין בין המכשיר למחשב.

ללא שני הפריטים הראשונים - התוכנה לא יכולה לדעת איזה מכשיר זה ומה
המבנה הפנימי שלו, ולכן לא תוכל לשאוב ממנו.


שלב 1: הגדרה ראשונית (פעם אחת בלבד)

בהפעלה הראשונה התוכנה מנסה לאתר אוטומטית את תיקיית SP Flash Tool ואת
קובץ ה-Scatter במיקומים נפוצים במחשב. אם היא לא מוצאת אותם לבד,
ייפתח דיאלוג שמבקש מכם לבחור אותם ידנית - בחרו את התיקייה/קובץ
המתאימים ולחצו אישור.

ניתן לשנות את ההגדרות האלו בכל שלב דרך הכפתור "⚙ הגדרות פרופיל".

בחלון ההגדרות יש גם בחירת "מנוע שאיבה":
  • SP Flash Tool - המנוע המקורי, דורש Scatter תואם מראש.
  • mtkclient (קוד פתוח) - מנוע חלופי שלא תמיד דורש Scatter, ושיודע
    לזהות את מבנה הזיכרון ישירות מהמכשיר. דורש תיקיית mtkclient
    מותקנת בנפרד (ראו README להתקנה), ו-Python זמין במחשב.
  הערה: תיבת הסימון "🔌 זיהוי אוטומטי" מבוססת על זיהוי פורט COM, וייתכן
  שלא תפעל עבור מכשיר שמוגדר עם דרייבר WinUSB (כפי שנדרש לרוב ב-mtkclient).
  במקרה כזה - לחצו "⚡ שאב עכשיו" פעם אחת לפני חיבור המכשיר: mtkclient
  עצמו ימתין לחיבור ויתחיל אוטומטית ברגע שיזהה אותו.


שלב 2: שאיבת ROM (הפעולה המרכזית)

יש שתי דרכים להתחיל, ואפשר להשתמש בכל אחת מהן:

א. זיהוי אוטומטי (הכי מהיר): אם תיבת הסימון "🔌 זיהוי אוטומטי" מסומנת,
   כל מה שצריך זה לחבר את המכשיר למחשב במצב BROM/Preloader - התוכנה
   תזהה את החיבור בעצמה ותתחיל לשאוב מיד, בלי ללחוץ על שום כפתור.

ב. ידני: לחצו על הכפתור הגדול הירוק "⚡ שאב עכשיו" בעצמכם, אחרי שהמכשיר
   כבר מחובר במצב הנכון.

בשני המקרים:
1. התוכנה יוצרת תיקייה חדשה עם תאריך ושעה (כך שגיבויים קודמים אף פעם
   לא נדרסים), ושואבת את כל חלקי הזיכרון (partitions) בזה אחר זה.
2. ההתקדמות מוצגת בפס ההתקדמות וביומן בתחתית המסך.
3. בסיום תופיע הודעה עם מספר ההצלחות/כשלונות, והתיקייה עם כל הקבצים
   תיפתח אוטומטית (אם תיבת הסימון "פתח תיקייה בסיום" מסומנת).

הערה: הכניסה של המכשיר למצב BROM/Preloader עצמו (ברוב המקרים: כיבוי +
החזקת כפתור ספציפי בזמן חיבור הכבל) היא פעולת חומרה שתלויה בדגם הספציפי,
ולא ניתן לבצע אותה מתוך התוכנה - זו מגבלה של השבב עצמו.

תיבות הסימון שמעל כפתור השאיבה:
  • "דחוס ל-ZIP בסיום" - יוצר קובץ ZIP אחד עם כל הגיבוי, לנוחות אחסון.
  • "חשב SHA256" - יוצר קובץ עם חתימות דיגיטליות לכל קובץ, כדי שתוכלו
    לוודא בעתיד שהקובץ לא השתבש או נפגם.
  • "פתח תיקייה בסיום" - פותח אוטומטית את תיקיית הגיבוי כשהתהליך נגמר.


שלב 3: עבודה עם כמה מכשירים (פרופילים)

אם יש לכם כמה מכשירים שונים, אין צורך להגדיר הכל מחדש בכל פעם:
1. לחצו "+ חדש" למעלה, תנו שם למכשיר (לדוגמה: "טלפון עבודה").
2. הגדירו עבורו Scatter/SPFT/תיקיית פלט משלו (ייפתח אוטומטית חלון
   ההגדרות עבור הפרופיל החדש).
3. בכל פעם שרוצים לעבור בין מכשירים - פשוט בוחרים מהתפריט הנפתח
   "פרופיל (מכשיר)" בראש המסך. כל פרופיל זוכר את ההגדרות שלו בנפרד.


שלב 4: שחזור (Restore) - החזרת גיבוי קודם למכשיר

זוהי פעולה הפוכה לשאיבה: לקיחת קובץ .img שגובה בעבר, וכתיבתו בחזרה
לאותו partition במכשיר (למשל במקרה שרוצים לשחזר מצב קודם).

1. לחצו "↩ שחזור (Restore)".
2. בחרו את קובץ ה-.img הרצוי (מתוך תיקיית dump שנוצרה בעבר).
3. שם ה-partition היעד יתמלא אוטומטית לפי שם הקובץ - אפשר לשנות אם צריך.
4. תופיע אזהרה ובקשת אישור מפורשת, כי הפעולה מחליפה את התוכן הקיים
   במכשיר. יש לוודא שמדובר באותו מכשיר שממנו בוצעה השאיבה המקורית
   לפני שמאשרים.


שאלות נפוצות

- "למה התוכנה לא מזהה את המכשיר שלי אוטומטית?"
  כי לכל שבב/דגם יש Scatter שונה - זה חלק מהפרוטוקול של היצרן, ואין
  דרך גנרית לזהות הכל בלי קובץ זה.

- "התהליך נכשל עם שגיאה"
  בדקו ביומן (בתחתית המסך, ונשמר גם כקובץ dump_log.txt בתוך תיקיית
  הגיבוי) מה בדיוק כתוב בשגיאה. לרוב זה קשור לחיבור USB, גרסת Driver,
  או התאמה בין ה-Scatter למכשיר בפועל.

- "איפה הקבצים שנשאבו?"
  בתיקיית הפלט שהוגדרה בפרופיל (ברירת מחדל: שולחן העבודה), בתוך
  תת-תיקייה עם התאריך והשעה של אותה הרצה.
"""

        text.insert("1.0", help_content)
        text.configure(state="disabled")

        ttk.Button(win, text="סגור", command=win.destroy).pack(pady=8)

    def _refresh_device_info_label(self):
        if self._prof("engine") == "mtkclient":
            mtkclient_dir = self._prof("mtkclient_dir")
            if mtkclient_dir and os.path.isfile(os.path.join(mtkclient_dir, "mtk.exe")):
                self.device_info_var.set("מנוע: mtkclient (EXE מקומפל, בלי Python) | זיהוי מכשיר אוטומטי בזמן חיבור")
            elif mtkclient_dir and os.path.isfile(os.path.join(mtkclient_dir, "mtk.py")):
                self.device_info_var.set("מנוע: mtkclient (דורש Python) | זיהוי מכשיר אוטומטי בזמן חיבור")
            else:
                self.device_info_var.set("מנוע: mtkclient | לא נמצאה תיקיית mtkclient עדיין")
            return

        scatter = self._prof("scatter_path")
        if scatter and os.path.isfile(scatter):
            try:
                _, info = parse_scatter(scatter)
                self.device_info_var.set(
                    f'מנוע: SP Flash Tool | מכשיר: {info["project"]} | שבב: {info["platform"]} | '
                    f'{info["partitions_count"]} partitions'
                )
                return
            except Exception:
                pass
        self.device_info_var.set("מנוע: SP Flash Tool | לא נטען מידע על מכשיר עדיין")

    # ------------------------------------------------------ setup/config --
    def _auto_setup_if_needed(self, initial=False):
        changed = False
        engine = self._prof("engine")

        if engine == "mtkclient":
            mtkclient_dir = self._prof("mtkclient_dir")
            if not mtkclient_dir or not _dir_has_mtk_entry(mtkclient_dir):
                auto = find_mtkclient_auto()
                if auto:
                    self._set_prof("mtkclient_dir", auto)
                    self._log(f"זוהתה אוטומטית תיקיית mtkclient: {auto}")
                    changed = True
                elif initial:
                    messagebox.showinfo("הגדרה ראשונית",
                                         "לא אותרה תיקיית mtkclient אוטומטית.\nיש לבחור אותה ידנית (התיקייה שבה הקובץ mtk.py).")
                    self._pick_mtkclient_dir()
                    changed = True
            if changed:
                self._refresh_device_info_label()
            return

        spft_dir = self._prof("spft_dir")
        scatter_path = self._prof("scatter_path")

        if not spft_dir or not os.path.isfile(os.path.join(spft_dir, "flash_tool.exe")):
            auto = find_flash_tool_auto()
            if auto:
                self._set_prof("spft_dir", auto)
                self._log(f"זוהתה אוטומטית תיקיית SP Flash Tool: {auto}")
                changed = True
            elif initial:
                messagebox.showinfo("הגדרה ראשונית",
                                     "לא אותרה תיקיית SP Flash Tool אוטומטית.\nיש לבחור אותה ידנית.")
                self._pick_spft_dir()
                changed = True

        if not scatter_path or not os.path.isfile(scatter_path):
            auto = find_scatter_near(self._prof("spft_dir"))
            if auto:
                self._set_prof("scatter_path", auto)
                self._log(f"זוהה אוטומטית קובץ Scatter: {auto}")
                changed = True
            elif initial:
                messagebox.showinfo("הגדרה ראשונית",
                                     "לא אותר קובץ Scatter תואם למכשיר.\nיש לבחור אותו ידנית.")
                self._pick_scatter()
                changed = True

        if changed:
            self._refresh_device_info_label()

    def _pick_mtkclient_dir(self):
        d = filedialog.askdirectory(title="בחר את תיקיית mtkclient (עם mtk.exe או mtk.py)")
        if d:
            self._set_prof("mtkclient_dir", d)
            self._refresh_device_info_label()

    def _pick_spft_dir(self):
        d = filedialog.askdirectory(title="בחר את תיקיית SP Flash Tool")
        if d:
            self._set_prof("spft_dir", d)

    def _pick_scatter(self):
        f = filedialog.askopenfilename(title="בחר קובץ Scatter",
                                        filetypes=[("Scatter txt", "*.txt"), ("All files", "*.*")])
        if f:
            self._set_prof("scatter_path", f)
            self._refresh_device_info_label()

    def _pick_output_dir(self):
        d = filedialog.askdirectory(title="בחר תיקיית פלט בסיסית")
        if d:
            self._set_prof("output_dir", d)

    def _open_settings(self):
        name = self.active_profile.get()
        win = tk.Toplevel(self.root)
        win.title(f"הגדרות - {name}")
        win.geometry("520x420")

        engine_var = tk.StringVar(value=self._prof("engine") or "spft")
        engine_frame = ttk.LabelFrame(win, text="מנוע שאיבה")
        engine_frame.pack(fill="x", padx=10, pady=(10, 4))

        engine_fields_container = ttk.Frame(win)
        engine_fields_container.pack(fill="x")
        spft_fields_frame = ttk.Frame(engine_fields_container)
        mtkclient_fields_frame = ttk.Frame(engine_fields_container)

        output_frame = ttk.Frame(win)

        def on_engine_change():
            self._set_prof("engine", engine_var.get())
            spft_fields_frame.pack_forget()
            mtkclient_fields_frame.pack_forget()
            if engine_var.get() == "spft":
                spft_fields_frame.pack(fill="x")
            else:
                mtkclient_fields_frame.pack(fill="x")
            self._refresh_device_info_label()

        ttk.Radiobutton(engine_frame, text="SP Flash Tool", variable=engine_var,
                        value="spft", command=on_engine_change).pack(side="right", padx=10, pady=4)
        ttk.Radiobutton(engine_frame, text="mtkclient (קוד פתוח)", variable=engine_var,
                        value="mtkclient", command=on_engine_change).pack(side="right", padx=10, pady=4)

        def row(parent, label, field, is_dir=False, filetypes=None):
            ttk.Label(parent, text=label).pack(anchor="w", padx=10, pady=(10, 0))
            fr = ttk.Frame(parent); fr.pack(fill="x", padx=10)
            e = ttk.Entry(fr); e.insert(0, self._prof(field)); e.pack(side="left", fill="x", expand=True)

            def browse():
                if is_dir:
                    v = filedialog.askdirectory(title=label)
                else:
                    v = filedialog.askopenfilename(title=label, filetypes=filetypes or [("All", "*.*")])
                if v:
                    self._set_prof(field, v)
                    e.delete(0, "end"); e.insert(0, v)
                    self._refresh_device_info_label()

            ttk.Button(fr, text="...", width=3, command=browse).pack(side="left")

        # שדות SP Flash Tool
        row(spft_fields_frame, "תיקיית SP Flash Tool:", "spft_dir", is_dir=True)
        row(spft_fields_frame, "קובץ Scatter:", "scatter_path", is_dir=False,
            filetypes=[("Scatter txt", "*.txt"), ("All", "*.*")])

        # שדות mtkclient
        row(mtkclient_fields_frame, "תיקיית mtkclient (עם mtk.exe או mtk.py):", "mtkclient_dir", is_dir=True)
        ttk.Label(mtkclient_fields_frame,
                  text="(אם יש mtk.exe מקומפל בתיקייה - הוא ישמש ישירות, בלי צורך ב-Python)",
                  foreground="#555").pack(anchor="w", padx=10)
        row(mtkclient_fields_frame, "נתיב ל-Python (רק אם אין mtk.exe מקומפל):", "python_exe", is_dir=False,
            filetypes=[("Executable", "*.exe"), ("All", "*.*")])

        # תיקיית פלט - משותפת לשני המנועים, מופיעה תמיד אחרי שדות המנוע
        output_frame.pack(fill="x")
        row(output_frame, "תיקיית פלט בסיסית:", "output_dir", is_dir=True)

        # הצגת קבוצת השדות המתאימה למנוע שנבחר כרגע
        if engine_var.get() == "spft":
            spft_fields_frame.pack(fill="x")
        else:
            mtkclient_fields_frame.pack(fill="x")

        ttk.Button(win, text="מחק פרופיל זה", command=lambda: self._delete_profile(win)).pack(pady=(14, 4))
        ttk.Button(win, text="סגור", command=win.destroy).pack()

    def _delete_profile(self, win):
        name = self.active_profile.get()
        if len(self.store.names()) <= 1:
            messagebox.showwarning("לא ניתן", "חייב להישאר לפחות פרופיל אחד.")
            return
        if messagebox.askyesno("אישור מחיקה", f'למחוק את הפרופיל "{name}"?'):
            self.store.remove_profile(name)
            self.profile_combo.configure(values=self.store.names())
            self.active_profile.set(self.store.names()[0])
            self.store.last_profile = self.active_profile.get()
            win.destroy()
            self._refresh_device_info_label()

    # ------------------------------------------------------------- dump --
    def _on_dump_clicked(self):
        if self.is_dumping:
            return
        self._auto_setup_if_needed(initial=False)

        if self._prof("engine") == "mtkclient":
            self._on_dump_clicked_mtkclient()
            return

        spft_dir = self._prof("spft_dir")
        scatter_path = self._prof("scatter_path")
        base_output = self._prof("output_dir") or os.path.join(os.path.expanduser("~"), "Desktop", "MTK_Dump")

        flash_tool_exe = os.path.join(spft_dir, "flash_tool.exe") if spft_dir else ""
        if not os.path.isfile(flash_tool_exe):
            messagebox.showerror("חסרה הגדרה", "לא נמצא flash_tool.exe. יש להגדיר דרך '⚙ הגדרות פרופיל'.")
            self._open_settings()
            return
        if not scatter_path or not os.path.isfile(scatter_path):
            messagebox.showerror("חסרה הגדרה", "לא נמצא קובץ Scatter. יש להגדיר דרך '⚙ הגדרות פרופיל'.")
            self._open_settings()
            return

        try:
            partitions, device_info = parse_scatter(scatter_path)
        except Exception as e:
            messagebox.showerror("שגיאה בקריאת Scatter", str(e))
            return
        if not partitions:
            messagebox.showwarning("אין partitions", "לא נמצאו partitions בקובץ ה-Scatter.")
            return

        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        run_dir = os.path.join(base_output, f"dump_{stamp}")
        os.makedirs(run_dir, exist_ok=True)
        log_file = os.path.join(run_dir, "dump_log.txt")

        self.is_dumping = True
        self.big_button.configure(state="disabled", text="מבצע שאיבה...")
        self.progress.configure(maximum=len(partitions), value=0)
        self.status_var.set(f"שואב {len(partitions)} partitions אל {run_dir} ...")

        t = threading.Thread(
            target=self._dump_worker,
            args=(flash_tool_exe, scatter_path, run_dir, log_file, partitions,
                  self.var_checksum.get(), self.var_zip.get(), self.var_open_after.get()),
            daemon=True
        )
        t.start()

    def _dump_worker(self, flash_tool_exe, scatter, run_dir, log_file, partitions,
                      do_checksum, do_zip, do_open):
        self._log(f"=== התחלת שאיבה מלאה ({len(partitions)} partitions) -> {run_dir} ===", log_file)
        ok, failed = 0, 0
        checksums = {}

        for idx, p in enumerate(partitions, start=1):
            out_file = os.path.join(run_dir, f'{p["name"]}.img')
            self._log(f'[{idx}/{len(partitions)}] {p["name"]} -> {out_file}', log_file)

            cmd = [
                flash_tool_exe,
                "-c", "readback",
                "-i", scatter,
                "-b", p["start_addr"],
                "-len", p["length"],
                "-o", out_file,
            ]
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                              stderr=subprocess.STDOUT, universal_newlines=True)
                for line in self.proc.stdout:
                    self._log("    " + line.rstrip(), log_file)
                self.proc.wait()
                if self.proc.returncode == 0:
                    ok += 1
                    if do_checksum and os.path.isfile(out_file):
                        digest = sha256_of_file(out_file)
                        checksums[p["name"] + ".img"] = digest
                        self._log(f"    SHA256: {digest}", log_file)
                else:
                    failed += 1
                    self._log(f'  -> שגיאה ({p["name"]}), קוד {self.proc.returncode}', log_file)
            except Exception as e:
                failed += 1
                self._log(f'  -> חריגה ({p["name"]}): {e}', log_file)

            self.progress.configure(value=idx)

        if do_checksum and checksums:
            checksum_file = os.path.join(run_dir, "checksums_sha256.txt")
            with open(checksum_file, "w", encoding="utf-8") as f:
                for fname, digest in checksums.items():
                    f.write(f"{digest}  {fname}\n")
            self._log(f"קובץ checksums נשמר: {checksum_file}", log_file)

        zip_path = None
        if do_zip:
            zip_path = run_dir.rstrip(os.sep) + ".zip"
            self._log("דוחס את כל הגיבוי ל-ZIP...", log_file)
            try:
                with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
                    for fname in os.listdir(run_dir):
                        zf.write(os.path.join(run_dir, fname), arcname=fname)
                self._log(f"נוצר ZIP: {zip_path}", log_file)
            except Exception as e:
                self._log(f"שגיאה בדחיסה ל-ZIP: {e}", log_file)

        self._log(f"=== סיום: {ok} הצליחו, {failed} נכשלו ===", log_file)
        self.status_var.set(f"הסתיים: {ok} הצליחו, {failed} נכשלו.")
        self.big_button.configure(state="normal", text="⚡ שאב עכשיו")
        self.is_dumping = False

        messagebox.showinfo("הושלם", f"השאיבה הסתיימה.\n{ok} הצליחו, {failed} נכשלו.\n\nנשמר ב:\n{run_dir}")
        if do_open:
            open_in_explorer(run_dir)

    # ----------------------------------------------------- mtkclient dump --
    def _on_dump_clicked_mtkclient(self):
        mtkclient_dir = self._prof("mtkclient_dir")
        python_exe = self._prof("python_exe") or "python"
        base_output = self._prof("output_dir") or os.path.join(os.path.expanduser("~"), "Desktop", "MTK_Dump")

        mtk_cmd_prefix = resolve_mtk_command(mtkclient_dir, python_exe)
        if not mtk_cmd_prefix:
            messagebox.showerror("חסרה הגדרה",
                                  "לא נמצא mtk.exe/mtk.py. יש להגדיר את תיקיית mtkclient דרך '⚙ הגדרות פרופיל'.")
            self._open_settings()
            return

        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        run_dir = os.path.join(base_output, f"dump_{stamp}")
        os.makedirs(run_dir, exist_ok=True)
        log_file = os.path.join(run_dir, "dump_log.txt")

        self.is_dumping = True
        self.big_button.configure(state="disabled", text="מבצע שאיבה...")
        self.progress.configure(mode="indeterminate")
        self.progress.start(80)
        self.status_var.set(f"ממתין למכשיר ושואב (mtkclient) אל {run_dir} ...")

        t = threading.Thread(
            target=self._dump_worker_mtkclient,
            args=(mtk_cmd_prefix, mtkclient_dir, run_dir, log_file,
                  self.var_checksum.get(), self.var_zip.get(), self.var_open_after.get()),
            daemon=True
        )
        t.start()

    def _dump_worker_mtkclient(self, mtk_cmd_prefix, mtkclient_dir, run_dir, log_file,
                                do_checksum, do_zip, do_open):
        self._log("=== מתחיל שאיבה מלאה דרך mtkclient ===", log_file)
        self._log("ממתין לחיבור המכשיר במצב BROM/Preloader (mtkclient מזהה זאת בעצמו)...", log_file)

        # "rl" = read all partitions לתיקייה; mtkclient עצמו ממתין לחיבור המכשיר
        # ומזהה את מבנה הזיכרון, בלי צורך ב-Scatter שסופק מראש.
        cmd = mtk_cmd_prefix + ["rl", run_dir]
        ok = False
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          universal_newlines=True, cwd=mtkclient_dir)
            for line in self.proc.stdout:
                self._log("    " + line.rstrip(), log_file)
            self.proc.wait()
            ok = (self.proc.returncode == 0)
            if not ok:
                self._log(f"=== mtkclient הסתיים עם קוד שגיאה {self.proc.returncode} ===", log_file)
        except FileNotFoundError:
            self._log(f'=== שגיאה: לא נמצא Python בנתיב "{python_exe}" ===', log_file)
        except Exception as e:
            self._log(f"=== חריגה בהרצת mtkclient: {e} ===", log_file)

        dumped_files = [f for f in os.listdir(run_dir) if f.lower().endswith((".img", ".bin"))] \
            if os.path.isdir(run_dir) else []

        checksums = {}
        if do_checksum:
            for fname in dumped_files:
                fpath = os.path.join(run_dir, fname)
                try:
                    digest = sha256_of_file(fpath)
                    checksums[fname] = digest
                    self._log(f"SHA256 {fname}: {digest}", log_file)
                except OSError:
                    pass
            if checksums:
                checksum_file = os.path.join(run_dir, "checksums_sha256.txt")
                with open(checksum_file, "w", encoding="utf-8") as f:
                    for fname, digest in checksums.items():
                        f.write(f"{digest}  {fname}\n")
                self._log(f"קובץ checksums נשמר: {checksum_file}", log_file)

        if do_zip and dumped_files:
            zip_path = run_dir.rstrip(os.sep) + ".zip"
            self._log("דוחס את כל הגיבוי ל-ZIP...", log_file)
            try:
                with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
                    for fname in os.listdir(run_dir):
                        zf.write(os.path.join(run_dir, fname), arcname=fname)
                self._log(f"נוצר ZIP: {zip_path}", log_file)
            except Exception as e:
                self._log(f"שגיאה בדחיסה ל-ZIP: {e}", log_file)

        self._log(f"=== סיום: {'הצליח' if ok else 'נכשל'}, {len(dumped_files)} קבצים ===", log_file)
        self.status_var.set(f"הסתיים: {len(dumped_files)} קבצים, {'הצליח' if ok else 'נכשל'}.")
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.big_button.configure(state="normal", text="⚡ שאב עכשיו")
        self.is_dumping = False

        if ok:
            messagebox.showinfo("הושלם", f"השאיבה הסתיימה.\n{len(dumped_files)} קבצים.\n\nנשמר ב:\n{run_dir}")
            if do_open:
                open_in_explorer(run_dir)
        else:
            messagebox.showerror("נכשל", "השאיבה נכשלה. פרטים ביומן.")

    # ---------------------------------------------------------- restore --
    def _open_restore(self):
        engine = self._prof("engine")

        if engine == "mtkclient":
            mtkclient_dir = self._prof("mtkclient_dir")
            mtk_cmd_prefix = resolve_mtk_command(mtkclient_dir, self._prof("python_exe"))
            if not mtk_cmd_prefix:
                messagebox.showerror("חסרה הגדרה", "יש להגדיר תיקיית mtkclient תחת '⚙ הגדרות פרופיל' קודם.")
                return
        else:
            scatter_path = self._prof("scatter_path")
            spft_dir = self._prof("spft_dir")
            flash_tool_exe = os.path.join(spft_dir, "flash_tool.exe") if spft_dir else ""
            if not os.path.isfile(flash_tool_exe) or not scatter_path or not os.path.isfile(scatter_path):
                messagebox.showerror("חסרה הגדרה", "יש להגדיר SP Flash Tool ו-Scatter תחת '⚙ הגדרות פרופיל' קודם.")
                return

        win = tk.Toplevel(self.root)
        win.title("שחזור Partition")
        win.geometry("480x220")

        ttk.Label(win, text="קובץ .img לשחזור (מתוך גיבוי קודם):").pack(anchor="w", padx=10, pady=(14, 0))
        row = ttk.Frame(win); row.pack(fill="x", padx=10)
        img_entry = ttk.Entry(row)
        img_entry.pack(side="left", fill="x", expand=True)

        def browse_img():
            f = filedialog.askopenfilename(title="בחר קובץ .img", filetypes=[("IMG files", "*.img"), ("All", "*.*")])
            if f:
                img_entry.delete(0, "end")
                img_entry.insert(0, f)
                base = os.path.splitext(os.path.basename(f))[0]
                part_entry.delete(0, "end")
                part_entry.insert(0, base)

        ttk.Button(row, text="...", width=3, command=browse_img).pack(side="left")

        ttk.Label(win, text="שם Partition יעד (לפי שם הקובץ כברירת מחדל):").pack(anchor="w", padx=10, pady=(10, 0))
        part_entry = ttk.Entry(win)
        part_entry.pack(fill="x", padx=10)

        warn = ttk.Label(
            win,
            text="שימו לב: שחזור כותב ישירות למכשיר ומחליף את תוכן ה-partition.\n"
                 "יש לוודא שזהו אותו מכשיר שממנו בוצעה השאיבה המקורית.",
            foreground="#b71c1c", justify="right"
        )
        warn.pack(padx=10, pady=(14, 4))

        def do_restore():
            img_file = img_entry.get().strip()
            part_name = part_entry.get().strip()
            if not img_file or not os.path.isfile(img_file):
                messagebox.showerror("שגיאה", "יש לבחור קובץ .img תקין.")
                return
            if not part_name:
                messagebox.showerror("שגיאה", "יש לציין שם partition יעד.")
                return
            if not messagebox.askyesno(
                "אישור אחרון",
                f'לכתוב את "{os.path.basename(img_file)}" בחזרה ל-partition "{part_name}"?\n'
                "פעולה זו תחליף את התוכן הקיים במכשיר."
            ):
                return
            win.destroy()
            if engine == "mtkclient":
                self._run_restore_mtkclient(mtk_cmd_prefix, mtkclient_dir, img_file, part_name)
            else:
                self._run_restore(flash_tool_exe, scatter_path, img_file, part_name)

        ttk.Button(win, text="בצע שחזור", command=do_restore).pack(pady=8)

    def _run_restore(self, flash_tool_exe, scatter, img_file, part_name):
        self._log(f'=== מתחיל שחזור "{part_name}" מתוך {img_file} ===')

        cmd = [
            flash_tool_exe,
            "-c", "writeflash",
            "-i", scatter,
            "-part", part_name,
            "-file", img_file,
        ]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, universal_newlines=True)
            for line in proc.stdout:
                self._log("    " + line.rstrip())
            proc.wait()
            if proc.returncode == 0:
                self._log("=== שחזור הושלם בהצלחה ===")
                messagebox.showinfo("הושלם", "השחזור הסתיים בהצלחה.")
            else:
                self._log(f"=== שחזור נכשל, קוד {proc.returncode} ===")
                messagebox.showerror("נכשל", f"השחזור נכשל (קוד {proc.returncode}). פרטים ביומן.")
        except Exception as e:
            self._log(f"חריגה בשחזור: {e}")
            messagebox.showerror("שגיאה", str(e))

    def _run_restore_mtkclient(self, mtk_cmd_prefix, mtkclient_dir, img_file, part_name):
        self._log(f'=== מתחיל שחזור (mtkclient) "{part_name}" מתוך {img_file} ===')
        cmd = mtk_cmd_prefix + ["w", part_name, img_file]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     universal_newlines=True, cwd=mtkclient_dir)
            for line in proc.stdout:
                self._log("    " + line.rstrip())
            proc.wait()
            if proc.returncode == 0:
                self._log("=== שחזור הושלם בהצלחה ===")
                messagebox.showinfo("הושלם", "השחזור הסתיים בהצלחה.")
            else:
                self._log(f"=== שחזור נכשל, קוד {proc.returncode} ===")
                messagebox.showerror("נכשל", f"השחזור נכשל (קוד {proc.returncode}). פרטים ביומן.")
        except Exception as e:
            self._log(f"חריגה בשחזור: {e}")
            messagebox.showerror("שגיאה", str(e))


def main():
    root = tk.Tk()
    try:
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
    except Exception:
        pass
    DumperApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
