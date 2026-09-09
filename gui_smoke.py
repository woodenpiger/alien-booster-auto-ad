# -*- coding: utf-8 -*-
"""gui.py 无头冒烟测试：不进 mainloop，用 update() 驱动事件循环。
1) 构建界面 2) 状态解析断言 3) 跑一次真实 dry 通路（不点击）4) 停止按钮协作取消验证
"""
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")
import tkinter as tk

import gui

root = tk.Tk()
app = gui.App(root)
root.update()
print("[1] UI 构建OK")

# ---- 状态解析断言 ----
app.handle_line("[18:00:00] === 开始 v2(uiautomator2) | 目标轮数 1 ===")
app.handle_line("[18:00:01] ◇ 第1轮 开始 | 进度 (3, 9) | 剩余 40000s")
app.handle_line("[18:00:40] √ 第1轮完成 | 进度 (3, 9) → (4, 9) | 剩余 40600s (本轮+600s)")
assert app.var_progress.get() == "4/9", app.var_progress.get()
assert app.ok_rounds == 1, app.ok_rounds
assert app.gained_sec == 600, app.gained_sec
assert app.var_gain.get() == "10 分钟", app.var_gain.get()
app.handle_line("[18:00:41] √ 第2轮完成 | 进度 (4, 9) → (5, 9) | 剩余 41200s (本轮+600s)")
assert app.gained_sec == 1200 and app.ok_rounds == 2
print("[2] 状态解析断言OK")

# ---- 停止信号验证：睡眠可中断 ----
import run2
run2.STOP.set()
t0 = time.time()
try:
    run2.sleep(30)
    print("[4] ERR: sleep 未被停止信号打断")
    sys.exit(1)
except run2.StopRequested:
    dt = time.time() - t0
    assert dt < 2, dt
    print(f"[4] 停止信号OK（sleep(30) 在 {dt:.2f}s 内被打断）")
finally:
    run2.STOP.clear()

# ---- 每日状态记忆（state.json）----
app._state_path().unlink(missing_ok=True)  # 状态用例需要从空状态开始
app.handle_line("[19:00:00] ■ 无可点按钮且有完成文案，今日已刷完")
assert app.saw_finished, "刷完标记未置位"
app.gained_sec = 3600
app.ok_rounds = 21
app.save_state()
st = app.load_state()
assert st.get("done") is True and st.get("gained_min") == 60 and st.get("rounds") == 21, st
assert st.get("date") == app.today
app.saw_finished = False
app.gained_sec = 600
app.ok_rounds = 1
app.save_state()
st2 = app.load_state()
assert st2.get("done") is True and st2.get("gained_min") == 70 and st2.get("rounds") == 22, st2
# 跨天后应整体重置
app.today = "2000-01-01"
app.save_state()
st3 = app.load_state()
assert st3.get("done") is False and st3.get("gained_min") == 10 and st3.get("rounds") == 1, st3
print("[5] 每日状态记忆OK（同日累计、done不降级、跨天重置）")

# ---- 自启注册表同步（不实际开启，验证函数可调用不崩）----
app._sync_autostart_registry(False)
print("[6] 注册表同步函数OK（关闭态调用无异常）")

# ---- dry 通路（真实连接设备，只读不点击；设备离线则跳过）----
import socket
sock = socket.socket()
sock.settimeout(2)
online = sock.connect_ex(("127.0.0.1", 16384)) == 0
sock.close()
if online:
    app.on_save_cfg_quiet()
    app.start_worker(["--dry"])
    deadline = time.time() + 60
    while time.time() < deadline and app.running:
        root.update()
        time.sleep(0.05)
    root.update()
    assert not app.running, "dry worker 未结束"
    assert "连接成功" in app.txt.get("1.0", "end")
    print("[7] dry 通路OK（已连接设备并读到状态）")
else:
    print("[7] SKIP dry 通路（模拟器未开机）")

root.destroy()
print("SMOKE_ALL_OK")
