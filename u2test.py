#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""uiautomator2 连接测试：info / app_current / dump_hierarchy 耗时。"""
import os
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

# adbutils 从 PATH 找 adb，把 MuMu 自带 adb 放最前
os.environ["PATH"] = r"D:\Program Files\Netease\MuMu\nx_main" + os.pathsep + os.environ["PATH"]
# 也设置 adbutils 专用环境变量（双保险）
os.environ["ADBUTILS_ADB_PATH"] = r"D:\Program Files\Netease\MuMu\nx_main\adb.exe"

import uiautomator2 as u2

t0 = time.time()
d = u2.connect("127.0.0.1:16384")
print(f"connect: {time.time()-t0:.1f}s  serial={d.serial}")

t0 = time.time()
info = d.info
print(f"info: {time.time()-t0:.2f}s  pkg={info.get('currentPackageName')}  size={info.get('displayWidth')}x{info.get('displayHeight')}")

t0 = time.time()
cur = d.app_current()
print(f"app_current: {time.time()-t0:.2f}s  {cur}")

t0 = time.time()
xml = d.dump_hierarchy()
texts = []
import re
for m in re.finditer(r'text="([^"]+)"', xml):
    t = m.group(1).strip()
    if t:
        texts.append(t)
print(f"dump_hierarchy: {time.time()-t0:.2f}s  xml={len(xml)}B  texts={len(texts)}")
print("前25个文字:", " | ".join(texts[:25]))

t0 = time.time()
png = d.screenshot(format="raw")
print(f"screenshot(raw): {time.time()-t0:.2f}s  {len(png)}B")
