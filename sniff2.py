# -*- coding: utf-8 -*-
"""sniff2 — 零部署全量 logcat 捕获：跑 N 轮广告，整轮 logcat 全量存档供离线分析。

用法:
    python sniff2.py            # 跑 1 轮并全量捕获
    python sniff2.py 2          # 跑 2 轮
"""
import glob
import json
import os
import subprocess
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
CFG = json.load(open("config.json", encoding="utf-8"))
ADB = CFG["adb_path"]
SERIAL = CFG["adb_serial"]


def adb(*args, timeout=30):
    return subprocess.run([ADB, "-s", SERIAL, *args], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def main():
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    os.makedirs("logs", exist_ok=True)
    stamp = time.strftime("%H%M%S")
    cap_path = os.path.join("logs", f"full_{stamp}.logcat")

    # 1) 清空 logcat 缓冲
    adb("logcat", "-c")
    print(f"[sniff2] logcat 已清空，全量捕获 -> {cap_path}")

    # 2) 后台全量捕获（无过滤，-v time 带时间戳）
    cap_f = open(cap_path, "w", encoding="utf-8", errors="replace")
    cap = subprocess.Popen([ADB, "-s", SERIAL, "logcat", "-v", "time"],
                           stdout=cap_f, stderr=subprocess.STDOUT,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    # 3) 跑真实广告轮次（run2 自己会写 logs/run2_*.log，控制台同步输出）
    rc = -1
    try:
        rc = subprocess.call([sys.executable, os.path.join(HERE, "run2.py"),
                              "--rounds", str(rounds)])
    except KeyboardInterrupt:
        print("[sniff2] 手动中断")
    finally:
        time.sleep(2)
        cap.terminate()
        try:
            cap.wait(timeout=5)
        except Exception:
            cap.kill()
        cap_f.close()

    run_logs = sorted(glob.glob("logs/run2_*.log"), key=os.path.getmtime)
    print(f"[sniff2] 捕获完成: {cap_path} ({os.path.getsize(cap_path)/1024:.0f} KB) | run2 退出码 {rc}")
    if run_logs:
        print(f"[sniff2] 运行日志: {run_logs[-1]}")
    print("[sniff2] 下一步: 按奖励时间窗分析 logcat 特征")


if __name__ == "__main__":
    main()
