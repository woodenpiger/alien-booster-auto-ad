#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调试小工具：截图 / 控件树 / 点击 / 按键，用于校准和排错。

用法：
    python probe.py screenshot [保存路径]     截图保存到 shots/ 目录
    python probe.py dump                      拉取控件树保存到 shots/ui.xml
    python probe.py tree                      打印当前界面的可交互元素
    python probe.py tap 540 1078              点击指定坐标
    python probe.py key BACK                  按键(BACK/HOME/MENU)
    python probe.py front                     查看前台应用
    python probe.py watch 秒数                每秒截图一次，用于校准广告流程
"""
import json
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

ADB = CONFIG["adb_path"]
SERIAL = CONFIG["adb_serial"]
MSYS_NO_PATHCONV_ENV = {"MSYS_NO_PATHCONV": "1"}


def adb(*args, timeout=15):
    """执行 adb 命令并返回 stdout（文本）。"""
    cmd = [ADB, "-s", SERIAL, *args]
    r = subprocess.run(cmd, capture_output=True, timeout=timeout, env={**__import__("os").environ, **MSYS_NO_PATHCONV_ENV})
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"adb {args[0]} 失败: {err}")
    return r.stdout


def screenshot(path=None):
    """截图。默认保存到 shots/ 下，文件名带时间戳。"""
    shots = ROOT / "shots"
    shots.mkdir(exist_ok=True)
    if path is None:
        path = shots / time.strftime("shot_%H%M%S.png")
    data = adb("exec-out", "screencap", "-p", timeout=20)
    Path(path).write_bytes(data)
    return str(path)


def dump(path=None):
    """uiautomator dump 拉取控件树 XML。"""
    shots = ROOT / "shots"
    shots.mkdir(exist_ok=True)
    if path is None:
        path = shots / "ui.xml"
    for attempt in range(3):
        out = adb("shell", "uiautomator", "dump", "/sdcard/ui_probe.xml").decode("utf-8", "replace")
        if "dumped" in out.lower():
            data = adb("exec-out", "cat", "/sdcard/ui_probe.xml")
            Path(path).write_bytes(data)
            return str(path)
        time.sleep(1)
    raise RuntimeError("uiautomator dump 连续 3 次失败")


def parse_nodes(xml_path=None):
    """解析控件树，返回 [(text, desc, clickable, bounds_str, center_xy), ...]。"""
    xml_path = xml_path or dump()
    tree = ET.parse(xml_path)

    def center(b):
        # bounds 格式: [x1,y1][x2,y2]
        nums = b.replace("[", " ").replace("]", " ").replace(",", " ").split()
        x1, y1, x2, y2 = map(int, nums[:4])
        return (x1 + x2) // 2, (y1 + y2) // 2

    result = []
    for n in tree.iter("node"):
        a = n.attrib
        text, desc = a.get("text", ""), a.get("content-desc", "")
        if text or desc or a.get("clickable") == "true":
            result.append((text, desc, a.get("clickable") == "true",
                           a.get("bounds", ""), center(a.get("bounds", "[0,0][0,0]"))))
    return result


def tree():
    """打印当前界面所有可交互元素。"""
    for text, desc, clickable, bounds, c in parse_nodes():
        label = text or desc
        flag = "可点击" if clickable else "      "
        print(f"[{flag}] ({c[0]:>4},{c[1]:>4}) {bounds:<24} {label}")


def tap(x, y):
    adb("shell", "input", "tap", str(int(x)), str(int(y)))


def key(k):
    adb("shell", "input", "keyevent", k)


def foreground():
    out = adb("shell", "dumpsys", "activity", "activities").decode("utf-8", "replace")
    for line in out.splitlines():
        if "topResumedActivity" in line or "mResumedActivity" in line:
            print(line.strip())
            return
    print("(未找到)")


def watch(seconds):
    """校准模式：每秒截图一张，共 seconds 张，同时打印前台应用。"""
    shots_dir = ROOT / "shots"
    shots_dir.mkdir(exist_ok=True)
    for i in range(int(seconds)):
        p = screenshot(shots_dir / time.strftime(f"watch_%H%M%S_{i:02d}.png"))
        fg = "广告" if b"etalien" not in adb("shell", "dumpsys", "activity", "activities") else "App"
        print(f"[{i:>3}s] {p}  前台={fg}")
        time.sleep(1)


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    cmd = sys.argv[1]
    if cmd == "screenshot":
        print("已保存:", screenshot(sys.argv[2] if len(sys.argv) > 2 else None))
    elif cmd == "dump":
        print("已保存:", dump(sys.argv[2] if len(sys.argv) > 2 else None))
    elif cmd == "tree":
        tree()
    elif cmd == "tap":
        tap(int(sys.argv[2]), int(sys.argv[3]))
        print(f"已点击 ({sys.argv[2]},{sys.argv[3]})")
    elif cmd == "key":
        key(sys.argv[2])
        print(f"已按键 {sys.argv[2]}")
    elif cmd == "front":
        foreground()
    elif cmd == "watch":
        watch(sys.argv[2])
    else:
        print(__doc__)


if __name__ == "__main__":
    # 保证 Windows 控制台输出不乱码
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
