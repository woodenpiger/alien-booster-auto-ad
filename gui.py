#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外星仔加速器 · 自动刷时长 — 图形界面版（Tkinter）

用法：
    python gui.py          # 直接运行
    pyinstaller 打包后双击 exe 运行（config.json 需与 exe 同目录）
"""
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

try:
    import winreg
except ImportError:
    winreg = None

# exe/脚本同目录定位（PyInstaller 打包后 sys.executable 指向 exe）
BASE = (Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__)).resolve().parent
sys.path.insert(0, str(BASE))

try:
    import run2  # 载入即读取 config.json 并初始化 adb 环境
except Exception as e:
    root = tk.Tk()
    root.withdraw()
    messagebox.showerror("启动失败", f"加载核心脚本失败：\n{e!r}\n\n请确认 config.json 与本程序同目录。")
    sys.exit(1)

APP_TITLE = "外星仔加速器 · 自动刷时长 v1.0"


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title(APP_TITLE)
        root.geometry("820x600")
        root.minsize(720, 520)

        self.q: "queue.Queue" = queue.Queue()
        self.worker = None
        self.running = False
        self.gained_sec = 0
        self.ok_rounds = 0
        self.saw_finished = False      # 本次运行见到「今日已刷完」
        self.user_interacted = False   # 自启动倒计时期间用户有操作 → 取消自动
        self.today = datetime.now().strftime("%Y-%m-%d")

        self._build_ui()
        self._load_cfg_to_ui()
        self._show_today_state()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self.poll)
        if "--autostart" in sys.argv:
            root.after(800, self._autostart_sequence)

    # ---------------------------------------------------------------- 每日状态（借鉴点点精灵日期文件）
    def _state_path(self):
        return run2.ROOT / "state.json"

    def load_state(self):
        try:
            return json.loads(self._state_path().read_text(encoding="utf-8"))
        except Exception:
            return {}

    def save_state(self):
        try:
            old = self.load_state()
            if old.get("date") != self.today:
                old = {}  # 跨天重置，同一天则累计且不降级 done
            self._state_path().write_text(json.dumps({
                "date": self.today,
                "done": bool(old.get("done")) or self.saw_finished,
                "gained_min": int(old.get("gained_min", 0)) + self.gained_sec // 60,
                "rounds": int(old.get("rounds", 0)) + self.ok_rounds,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _show_today_state(self):
        st = self.load_state()
        if st.get("date") == self.today:
            if st.get("done"):
                self.var_state.set(f"今日已完成 ✅ +{st.get('gained_min', 0)}分钟")
                self.q.put(f"[GUI] 今日已刷完（+{st.get('gained_min', 0)}分钟），"
                           f"如需重查可直接点「开始刷」")
            else:
                self.var_state.set(f"今日已刷 {st.get('gained_min', 0)}分钟（未完）")

    # ---------------------------------------------------------------- 开机自启（注册表 Run 键）
    RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
    RUN_NAME = "外星仔刷时长"

    def _sync_autostart_registry(self, enabled: bool):
        if not winreg:
            return
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
                if enabled:
                    exe = sys.executable if getattr(sys, "frozen", False) else sys.argv[0]
                    exe = str(Path(exe).resolve())
                    winreg.SetValueEx(k, self.RUN_NAME, 0, winreg.REG_SZ, f'"{exe}" --autostart')
                else:
                    try:
                        winreg.DeleteValue(k, self.RUN_NAME)
                    except FileNotFoundError:
                        pass
        except Exception as e:
            self.q.put(f"[GUI][WARN] 注册表自启设置失败: {e!r}")

    def _autostart_sequence(self):
        """开机自启静默模式：已完成→静默退出；否则倒计时后最小化自动开刷（等模拟器启动）。"""
        st = self.load_state()
        if st.get("date") == self.today and st.get("done"):
            self.q.put("[GUI] 自启动：今日已完成，静默退出")
            self.root.after(3000, self.root.destroy)
            return
        self.q.put("[GUI] 自启动模式：15秒后自动开始刷（点任意按钮可取消自动）")
        self.root.bind("<Button-1>", lambda e: setattr(self, "user_interacted", True))
        self._autostart_countdown(15)

    def _autostart_countdown(self, n):
        if self.user_interacted or self.running:
            return
        if n <= 0:
            self.root.iconify()
            threading.Thread(target=self._autostart_connect_and_run, daemon=True).start()
            return
        self.q.put(f"[GUI] 自启动倒计时 {n}s…")
        self.root.after(1000, lambda: self._autostart_countdown(n - 1))

    def _autostart_connect_and_run(self):
        """等 MuMu 模拟器起来（最多20分钟），再触发开始。"""
        for i in range(40):
            if self.user_interacted:
                return
            try:
                run2.connect()
                self.q.put("[GUI] 设备已就绪，自动开始")
                self.q.put(("__auto_start__",))
                return
            except Exception:
                if i == 0:
                    self.q.put("[GUI] 等待模拟器启动（每30秒重试，最长20分钟）…")
                time.sleep(30)
        self.q.put("[GUI][WARN] 20分钟内未连上模拟器，自启动放弃")

    # ---------------------------------------------------------------- UI
    def _build_ui(self):
        pad = {"padx": 8, "pady": 4}

        top = ttk.LabelFrame(self.root, text=" 设置 ")
        top.pack(fill="x", **pad)
        ttk.Label(top, text="ADB序列号").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        self.var_serial = tk.StringVar()
        ttk.Entry(top, textvariable=self.var_serial, width=18).grid(row=0, column=1, padx=4)
        ttk.Label(top, text="轮数上限").grid(row=0, column=2, sticky="e", padx=6)
        self.var_rounds = tk.IntVar(value=30)
        ttk.Spinbox(top, from_=1, to=99, textvariable=self.var_rounds, width=5).grid(row=0, column=3, padx=4)
        ttk.Label(top, text="总时长上限(分)").grid(row=0, column=4, sticky="e", padx=6)
        self.var_maxmin = tk.IntVar(value=40)
        ttk.Spinbox(top, from_=5, to=240, textvariable=self.var_maxmin, width=5).grid(row=0, column=5, padx=4)
        ttk.Label(top, text="⚡奖励秒退").grid(row=0, column=6, sticky="e", padx=6)
        self.var_instant = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, variable=self.var_instant).grid(row=0, column=7, padx=2)
        ttk.Label(top, text="详细日志").grid(row=0, column=8, sticky="e", padx=6)
        self.var_verbose = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, variable=self.var_verbose).grid(row=0, column=9, padx=2)
        ttk.Label(top, text="开机自启").grid(row=0, column=10, sticky="e", padx=6)
        self.var_autostart = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, variable=self.var_autostart).grid(row=0, column=11, padx=2)

        ttk.Label(top, text="adb路径").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        self.var_adb = tk.StringVar()
        ttk.Entry(top, textvariable=self.var_adb).grid(row=1, column=1, columnspan=5, sticky="we", padx=4)
        ttk.Button(top, text="浏览…", command=self.on_browse_adb, width=7).grid(row=1, column=6, padx=4)
        ttk.Button(top, text="💾 保存配置", command=self.on_save_cfg).grid(row=1, column=7, padx=6)
        top.columnconfigure(1, weight=1)

        ctrl = ttk.Frame(self.root)
        ctrl.pack(fill="x", **pad)
        self.btn_test = ttk.Button(ctrl, text="🔌 测试连接", command=self.on_test)
        self.btn_test.pack(side="left", padx=6)
        self.btn_start = ttk.Button(ctrl, text="▶ 开始刷", command=self.on_start)
        self.btn_start.pack(side="left", padx=6)
        self.btn_stop = ttk.Button(ctrl, text="⏹ 停止", command=self.on_stop, state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        ttk.Button(ctrl, text="📁 打开日志", command=self.open_logs).pack(side="left", padx=6)
        self.var_state = tk.StringVar(value="就绪")
        ttk.Label(ctrl, textvariable=self.var_state, foreground="#0a7").pack(side="right", padx=10)

        stat = ttk.LabelFrame(self.root, text=" 状态 ")
        stat.pack(fill="x", **pad)
        self.var_progress = tk.StringVar(value="-")
        self.var_round = tk.StringVar(value="0")
        self.var_gain = tk.StringVar(value="0 分钟")
        for i, (label, var) in enumerate([("当前进度", self.var_progress), ("成功轮数", self.var_round),
                                          ("本次累计", self.var_gain)]):
            ttk.Label(stat, text=label).grid(row=0, column=i * 2, sticky="e", padx=(14, 2), pady=4)
            ttk.Label(stat, textvariable=var, font=("", 11, "bold"),
                      foreground="#1565c0").grid(row=0, column=i * 2 + 1, sticky="w")

        logf = ttk.LabelFrame(self.root, text=" 实时日志 ")
        logf.pack(fill="both", expand=True, **pad)
        self.txt = scrolledtext.ScrolledText(logf, wrap="none", state="disabled",
                                             font=("Consolas", 9), bg="#111", fg="#ddd")
        self.txt.pack(fill="both", expand=True, padx=4, pady=4)
        self.txt.tag_config("ok", foreground="#6f6")
        self.txt.tag_config("warn", foreground="#fc5")
        self.txt.tag_config("err", foreground="#f77")
        self.txt.tag_config("star", foreground="#5cf")

    def _load_cfg_to_ui(self):
        self.var_serial.set(run2.CFG.get("adb_serial", "127.0.0.1:16384"))
        self.var_adb.set(run2.CFG.get("adb_path", ""))
        self.var_rounds.set(run2.CFG.get("rounds", 30))
        self.var_maxmin.set(run2.CFG.get("max_total_minutes", 40))
        self.var_autostart.set(bool(run2.CFG.get("autostart", False)))
        self.var_instant.set(bool(run2.CFG.get("instant_exit", True)))

    # ---------------------------------------------------------------- 配置
    def on_browse_adb(self):
        p = filedialog.askopenfilename(title="选择 adb.exe", filetypes=[("adb.exe", "adb.exe")])
        if p:
            self.var_adb.set(p)

    def on_save_cfg(self):
        self.on_save_cfg_quiet()
        try:
            cfg_path = run2.ROOT / "config.json"
            cfg_path.write_text(json.dumps(run2.CFG, ensure_ascii=False, indent=2), encoding="utf-8")
            self._sync_autostart_registry(run2.CFG.get("autostart", False))
            messagebox.showinfo("已保存", f"配置已写入\n{cfg_path}\n"
                              + ("开机自启已开启（注册表 HKCU Run）" if run2.CFG.get("autostart") else ""))
        except Exception as e:
            messagebox.showerror("保存失败", repr(e))

    # ---------------------------------------------------------------- 任务
    def _set_running(self, yes: bool, state_text=""):
        self.running = yes
        self.btn_start.config(state="disabled" if yes else "normal")
        self.btn_stop.config(state="normal" if yes else "disabled")
        self.btn_test.config(state="disabled" if yes else "normal")
        if state_text:
            self.var_state.set(state_text)

    def on_test(self):
        if self.running:
            return
        self.on_save_cfg_quiet()
        self._set_running(True, "测试中…")
        threading.Thread(target=self._test_runner, daemon=True).start()

    def _test_runner(self):
        run2.Logger.SINK = self.q.put
        try:
            run2.connect()
            info = run2.D.info
            self.q.put(f"[GUI] 连接成功: {run2.CFG['adb_serial']} "
                       f"{info.get('displayWidth')}x{info.get('displayHeight')}")
            st = run2.screen_state()
            self.q.put(f"[GUI] 前台状态: {st}")
            if st != "MAIN":
                self.q.put("[GUI] 当前不在主页；测试连接为只读模式，不自动恢复")
            else:
                page = run2.read_main_page()
                if page:
                    prog = page.get("progress")
                    prog_s = f"{prog[0]}/{prog[1]}" if prog else "已刷完/读不到"
                    remain = page.get("remain_sec")
                    remain_s = f"{remain // 3600}小时{remain % 3600 // 60}分" if remain else "-"
                    self.q.put(f"[GUI] 主页读取成功 | 进度 {prog_s} | 剩余 {remain_s} | "
                               f"按钮 {'可点' if page.get('btn') else '无'}")
                    if prog:
                        self.q.put(("__progress__", prog_s))
                else:
                    self.q.put("[GUI] 主页控件树读取失败，请确认加速器停在其主页")
        except Exception as e:
            self.q.put(f"[GUI][ERR] 测试失败: {e!r}")
        finally:
            run2.Logger.SINK = None
            self.q.put(("__test_done__",))

    def on_save_cfg_quiet(self):
        run2.CFG["adb_serial"] = self.var_serial.get().strip()
        run2.CFG["adb_path"] = self.var_adb.get().strip()
        run2.CFG["rounds"] = int(self.var_rounds.get())
        run2.CFG["max_total_minutes"] = int(self.var_maxmin.get())
        run2.CFG["autostart"] = bool(self.var_autostart.get())
        run2.CFG["instant_exit"] = bool(self.var_instant.get())
        if run2.CFG["adb_path"]:
            os.environ["PATH"] = str(Path(run2.CFG["adb_path"]).parent) + os.pathsep + os.environ.get("PATH", "")
            os.environ["ADBUTILS_ADB_PATH"] = run2.CFG["adb_path"]

    def on_start(self):
        if self.running:
            return
        self.on_save_cfg_quiet()
        self.gained_sec = 0
        self.ok_rounds = 0
        self.saw_finished = False
        self.var_gain.set("0 分钟")
        self.var_round.set("0")
        argv = ["--rounds", str(int(self.var_rounds.get()))]
        if self.var_verbose.get():
            argv.append("--verbose")
        self.start_worker(argv)

    def start_worker(self, argv):
        self._set_running(True, "运行中")
        run2.STOP.clear()
        self.worker = threading.Thread(target=self._runner, args=(argv,), daemon=True)
        self.worker.start()

    def _runner(self, argv):
        run2.Logger.SINK = self.q.put
        try:
            run2.main(argv)
        except SystemExit:
            pass  # 连接失败时 main 里 sys.exit(1)
        except Exception as e:
            self.q.put(f"[GUI][ERR] 运行异常: {e!r}")
        finally:
            run2.Logger.SINK = None
            self.q.put(("__done__",))

    def on_stop(self):
        if not self.running:
            return
        run2.STOP.set()
        self.var_state.set("正在停止（等当前步骤结束）…")
        self.btn_stop.config(state="disabled")

    def open_logs(self):
        p = run2.ROOT / "logs"
        p.mkdir(exist_ok=True)
        try:
            os.startfile(p)
        except Exception as e:
            messagebox.showerror("打开失败", repr(e))

    # ---------------------------------------------------------------- 日志流
    def poll(self):
        try:
            while True:
                item = self.q.get_nowait()
                if isinstance(item, tuple):
                    if item[0] == "__auto_start__":
                        self.on_start()
                        continue
                    if item[0] == "__progress__":
                        self.var_progress.set(item[1])
                        continue
                    if item[0] == "__test_done__":
                        self._set_running(False, "就绪")
                        continue
                    self._set_running(False, "就绪")
                    self.save_state()
                    if self.saw_finished:
                        self.var_state.set(f"今日已完成 ✅ +{self.gained_sec // 60}分钟")
                    continue
                self.handle_line(item)
        except queue.Empty:
            pass
        self.root.after(120, self.poll)

    def handle_line(self, line: str):
        tag = None
        if "√" in line or "OK" in line:
            tag = "ok"
        elif "■" in line or "超时" in line or "失败" in line:
            tag = "warn"
        elif "ERR" in line or "✗" in line:
            tag = "err"
        elif "★" in line:
            tag = "star"
        self.txt.config(state="normal")
        self.txt.insert("end", line + "\n", tag or ())
        # 内存控制：日志面板只保留最近 2000 行，超出裁掉最旧的 200 行
        try:
            if int(self.txt.index("end-1c").split(".")[0]) > 2000:
                self.txt.delete("1.0", "200.0")
        except Exception:
            pass
        self.txt.see("end")
        self.txt.config(state="disabled")
        # 状态解析
        if "=== 开始" in line:
            self.gained_sec = 0
            self.ok_rounds = 0
            self.saw_finished = False
            self.var_gain.set("0 分钟")
            self.var_round.set("0")
        if "■" in line and ("今日已刷完" in line or "刷完" in line):
            self.saw_finished = True
        if "进度" in line:
            ms = re.findall(r"\((\d+),\s*(\d+)\)", line)
            if ms:  # 一行可能含「进度 (3,9) → (4,9)」，取最后一个=最新
                self.var_progress.set(f"{ms[-1][0]}/{ms[-1][1]}")
        m = re.search(r"第(\d+)轮完成", line)
        if m:
            self.ok_rounds = int(m.group(1))
            self.var_round.set(str(self.ok_rounds))
        m = re.search(r"本轮\+(\d+)s", line)
        if m:
            self.gained_sec += int(m.group(1))
            self.var_gain.set(f"{self.gained_sec // 60} 分钟")
        if "剩余" in line:
            m = re.search(r"剩余 (\d+)s", line)
            if m:
                s = int(m.group(1))
                self.var_state.set(f"剩余 {s // 3600}时{s % 3600 // 60}分")

    def on_close(self):
        if self.running:
            if not messagebox.askyesno("确认退出", "任务正在运行，停止并退出吗？"):
                return
            run2.STOP.set()
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except Exception:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
