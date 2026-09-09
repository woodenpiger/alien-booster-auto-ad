#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""奖励信号捕获实验：后台抓 logcat，跑一轮看广告，分析奖励发放的标志事件。
目的：找到「奖励已到账」的可监听信号 → 之后可以一到账就立刻退出广告。"""
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import run2

CFG = run2.CFG
ROOT = run2.ROOT
log_dir = ROOT / CFG["log_dir"]
log_dir.mkdir(exist_ok=True)
stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
cap_path = log_dir / f"sniff_{stamp}.logcat"
round_log = log_dir / f"sniff_{stamp}.round.log"

adb = CFG["adb_path"]
serial = CFG["adb_serial"]

subprocess.run([adb, "-s", serial, "logcat", "-c"], capture_output=True)
f = open(cap_path, "wb")
proc = subprocess.Popen([adb, "-s", serial, "logcat", "-v", "time"], stdout=f)
print(f"logcat 捕获中 → {cap_path.name}")

run2.LOG = run2.Logger(round_log)
run2.LOG.verbose = True
run2.connect()
try:
    r = run2.run_round(1)
    print("run_round 返回:", r)
finally:
    time.sleep(1.5)
    proc.terminate()
    proc.wait(timeout=5)
    f.close()

# 只看本轮时间窗内的关键事件
MARKERS = ["reward", "Reward", "REWARD", "奖励", "onReward", "beizi", "BeiZi",
           "时长", "grant", "Grant", "verify", "Verify", "发放",
           "videoComplete", "AdReward", "closeReward", "incentive"]
lines = cap_path.read_text(encoding="utf-8", errors="replace").splitlines()
hits = [l for l in lines if any(m in l for m in MARKERS)]
print(f"\n=== logcat 总行数 {len(lines)}，命中 {len(hits)} ===")
seen = set()
shown = 0
for l in hits:
    key = l[20:] if len(l) > 20 else l
    if key in seen:
        continue
    seen.add(key)
    print(l[:260])
    shown += 1
    if shown >= 150:
        print("…（截断，仅显示前150条去重）")
        break
