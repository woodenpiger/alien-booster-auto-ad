#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外星仔加速器 · 自动观看广告领时长脚本

用法：
    python run.py                 默认跑到今日上限或 rounds 上限
    python run.py --rounds 3      只跑 3 轮
    python run.py --dry           只读当前状态，不点击
    python run.py --verbose       打印每一步细节

流程（经实机校准，BeiZi 广告 SDK）：
  主页点「看广告 领时长」→ 广告加载中(最长~60s) → 激励视频播完(盲等45s)
  → 点右上「关闭广告」→ 若弹「提前领奖」挽留窗则点「残忍离开」→ 再点关闭
  → 回主页，进度+1，时长到账。落地页/下载弹窗一律 BACK 关闭。
"""
import argparse
import json
import random
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 基础设施
class Logger:
    def __init__(self, path: Path):
        self.f = open(path, "a", encoding="utf-8")
        self.verbose = False

    def log(self, msg: str, v: bool = False):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        print(line)
        if not v or self.verbose:
            self.f.write(line + "\n")
            self.f.flush()


LOG = None  # type: Logger


def adb(*args, timeout=15, check=True):
    env = {**__import__("os").environ, "MSYS_NO_PATHCONV": "1"}
    r = subprocess.run([CFG["adb_path"], "-s", CFG["adb_serial"], *args],
                       capture_output=True, timeout=timeout, env=env)
    if check and r.returncode != 0:
        raise RuntimeError(f"adb {args[0]} 失败: {r.stderr.decode('utf-8', 'replace')[:200]}")
    return r.stdout


def tap(x, y, jitter=True, v=False):
    j = CFG["tap_jitter_px"] if jitter else 0
    x += random.randint(-j, j)
    y += random.randint(-j, j)
    adb("shell", "input", "tap", str(x), str(y))
    LOG.log(f"  tap ({x},{y})", v=v)


def key(k):
    adb("shell", "input", "keyevent", k)


def sleep(seconds, note="", v=False):
    if note and LOG.verbose:
        LOG.log(f"  等待 {seconds}s（{note}）", v=True)
    time.sleep(seconds)


def rand_delay():
    time.sleep(random.uniform(0.8, 2.0))


# ---------------------------------------------------------------- 感知
AD_EXIT_KEYWORDS = ["跳过", "坚持退出", "残忍离开", "关闭广告", "跳过广告", "关闭"]


def foreground() -> str:
    """返回前台 Activity 描述（完整行）。"""
    out = adb("shell", "dumpsys", "activity", "activities", timeout=10).decode("utf-8", "replace")
    for line in out.splitlines():
        if "topResumedActivity" in line:
            return line.strip()
        if "mResumedActivity" in line:
            return line.strip()
    return ""


def screen_state() -> str:
    """把前台 Activity 归类为 MAIN / AD / LANDING / DOWNLOAD / OTHER。
    广告 SDK 的 Activity 都挂在加速器包名下，凡是非主页的都算广告。"""
    fg = foreground()
    pkg = CFG["app_package"]
    main_name = CFG["main_activity"].split("/")[-1]
    if pkg in fg or "beizi" in fg.lower() or "cj.mobile" in fg.lower():
        if main_name in fg and "beizi" not in fg.lower() and "cj.mobile" not in fg.lower():
            return "MAIN"
        if CFG["activity_landing"] in fg:
            return "LANDING"
        if CFG["activity_download"] in fg:
            return "DOWNLOAD"
        return "AD"  # 任意广告 SDK 的界面
    return "OTHER"


def dump_nodes(fast=False):
    """控件树。fast=True 单次尝试（广告页动画多，dump 慢，不重试）。
    返回节点列表；失败返回 None（与空列表区分）。"""
    attempts = 1 if fast else 3
    for attempt in range(attempts):
        out = adb("shell", "uiautomator", "dump", "/sdcard/ui_run.xml",
                  timeout=8 if fast else 15).decode("utf-8", "replace")
        if "dumped" in out.lower():
            try:
                xml = adb("exec-out", "cat", "/sdcard/ui_run.xml").decode("utf-8", "replace")
                root = ET.fromstring(xml)
                nodes = []
                for n in root.iter("node"):
                    a = n.attrib
                    b = a.get("bounds", "[0,0][0,0]")
                    nums = b.replace("[", " ").replace("]", " ").replace(",", " ").split()
                    try:
                        x1, y1, x2, y2 = map(int, nums[:4])
                    except ValueError:
                        continue
                    nodes.append({"text": a.get("text", ""), "desc": a.get("content-desc", ""),
                                  "clickable": a.get("clickable") == "true",
                                  "cx": (x1 + x2) // 2, "cy": (y1 + y2) // 2})
                return nodes
            except ET.ParseError:
                pass
        if not fast:
            time.sleep(1.2)
    return None


def read_main_page():
    """解析主页状态：按钮、阶段进度、剩余时长。"""
    nodes = dump_nodes()
    if not nodes:
        return None
    texts = [n["text"] for n in nodes if n["text"]]

    # 「看广告 领时长」按钮（找文字节点即可，点击其中心等于点按钮）
    btn = next((n for n in nodes
                if all(k in n["text"] for k in CFG["main_button_keywords"])), None)
    loading = any(CFG["loading_keyword"] in t for t in texts)
    finished = any(k in t for t in texts for k in CFG["finished_keywords"])

    progress = None
    for t in texts:
        m = re.match(r"^(\d+)\s*/\s*(\d+)$", t.strip())
        if m:
            progress = (int(m.group(1)), int(m.group(2)))
            break

    # 顶部剩余时长：找 时/分/秒 单位左侧最近的同行数字
    remain = None
    seq = [n for n in nodes if n["text"] in ("时", "分", "秒")]
    if len(seq) == 3:
        vals, ok = [], True
        for unit_node in seq:
            uy, ux = unit_node["cy"], unit_node["cx"]
            cand = [n for n in nodes
                    if n["text"].isdigit() and abs(n["cy"] - uy) < 60 and n["cx"] < ux]
            if cand:
                cand.sort(key=lambda n: n["cx"])
                vals.append(int(cand[-1]["text"]))  # 紧邻单位左侧的数字
            else:
                ok = False
                break
        if ok:
            remain = vals[0] * 3600 + vals[1] * 60 + vals[2]

    return {"btn": btn, "loading": loading, "finished": finished,
            "progress": progress, "remain_sec": remain, "texts": texts}


# ---------------------------------------------------------------- 恢复
def ensure_main(timeout=30):
    """确保回到主页；处理落地页/下载弹窗/其他界面。最后兜底强杀重启 App。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = screen_state()
        if st == "MAIN":
            return True
        if st in ("LANDING", "DOWNLOAD"):
            LOG.log(f"  出现 {st} 弹窗/落地页 → BACK")
            key("BACK")
            sleep(2)
        elif st == "AD":
            LOG.log("  还在广告页，走关闭流程")
            close_ad()
        else:
            adb("shell", "am", "start", "-n", CFG["main_activity"])
            sleep(4)
    # 兜底：强制结束 App 再拉起（该轮奖励可能损失，但不至于卡死）
    LOG.log("  常规恢复无效 → 强制重启 App")
    adb("shell", "am", "force-stop", CFG["app_package"])
    sleep(2)
    adb("shell", "am", "start", "-n", CFG["main_activity"])
    sleep(6)
    return screen_state() == "MAIN"


# ---------------------------------------------------------------- 广告关闭
# 退出类按钮（按优先级；点这些离开广告）
AD_EXIT_KEYWORDS = ["残忍离开", "坚持退出", "跳过广告", "关闭广告", "跳过", "关闭", "退出", "离开"]
# 诱导类词（出现说明是挽留陷阱页，这些按钮绝对不能点）
AD_LURE_KEYWORDS = ["提前领奖", "提前拿奖励", "直接拿奖励", "去领取", "领取奖励",
                    "立即领取", "去体验", "立即下载", "点击下载", "安装"]


def find_exit_button(nodes):
    """在控件树里找退出类按钮，返回 (x, y, 文字)。"""
    if not nodes:
        return None
    for kw in AD_EXIT_KEYWORDS:
        for n in nodes:
            label = n["text"] or n["desc"]
            if kw in label and n["clickable"] and not any(l in label for l in AD_LURE_KEYWORDS):
                return n["cx"], n["cy"], label.strip()
    return None


def screenshot_bytes():
    try:
        return adb("exec-out", "screencap", "-p", timeout=20)
    except Exception:
        return None


def find_exit_in_ocr(texts):
    """在 OCR 结果里找退出类文字，返回 (x, y, 文字)。"""
    if texts is None:
        return None
    for kw in AD_EXIT_KEYWORDS:
        for text, x, y in texts:
            if kw in text and not any(l in text for l in AD_LURE_KEYWORDS):
                return x, y, text
    return None


def parse_countdown(texts):
    """从 OCR 文字里解析剩余观看秒数：观看N秒 → N；「观看完毕」→ 0；无 → None。"""
    if texts is None:
        return None
    joined = " ".join(t for t, _, _ in texts)
    if "观看完毕" in joined or "已完毕" in joined:
        return 0
    m = re.search(r"观看\s*(\d+)\s*秒", joined)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*[sS]\s*后?可?(?:跳过|关闭)", joined)
    if m:
        return int(m.group(1))
    return None


def close_ad():
    """通用广告关闭（自动学习界面）：
    第一层：控件树找「残忍离开/跳过/坚持退出/关闭」文字按钮（精确，CJ 等原生界面）
    第二层：OCR 截图找同类文字（BeiZi WebView 等控件树不可读的界面），
            并识别「观看N秒」倒计时，没看完先等
    第三层：校准过的 BeiZi 坐标组合拳（关闭(990,120) / 残忍离开(540,1332)）+ ESC 跳过试玩广告
    落地页/下载弹窗 → BACK。绝点「提前领奖/直接拿奖励」类诱导按钮。"""
    cx, cy = CFG["ad_close_xy"]
    lx, ly = CFG["ad_leave_xy"]
    t0 = time.time()
    ocr = None  # 懒加载
    for i in range(CFG["close_attempt_max"]):
        if time.time() - t0 > 240:  # 单轮广告最多纠缠4分钟
            LOG.log("  关闭流程超时（4分钟）")
            break
        st = screen_state()
        if st == "MAIN":
            return True
        if st in ("LANDING", "DOWNLOAD"):
            LOG.log(f"  关闭流程: {st} → BACK")
            key("BACK")
            sleep(2.5)
            continue
        if st == "OTHER":
            LOG.log("  关闭流程: 未知界面 → BACK")
            key("BACK")
            sleep(2.5)
            continue
        # AD：第一层，控件树（快速单次）
        nodes = dump_nodes(fast=True)
        btn = find_exit_button(nodes)
        if btn:
            x, y, label = btn
            LOG.log(f"  关闭第{i + 1}次: 控件树→「{label}」({x},{y})")
            tap(x, y, jitter=False)
            sleep(2.5)
            continue
        if nodes:
            # 控件树可读但没有退出按钮：视频播放中
            LOG.log(f"  关闭第{i + 1}次: 控件树可读但无退出按钮（播放中）", v=True)
            sleep(6)
            continue
        # 第二层：OCR 截图识别
        if ocr is None:
            import ocr as ocr_mod
            ocr = ocr_mod.ocr_texts
        png = screenshot_bytes()
        texts = ocr(png) if png else None
        if texts is not None:
            countdown = parse_countdown(texts)
            btn = find_exit_in_ocr(texts)
            lure = any(any(l in t for l in AD_LURE_KEYWORDS) for t, _, _ in texts)
            LOG.log(f"  关闭第{i + 1}次: OCR识别={[t for t, _, _ in texts][:8]} 倒计时={countdown} 诱导弹窗={lure}", v=True)
            if countdown and countdown > 0:
                LOG.log(f"  视频还需{countdown}秒，先看完")
                sleep(min(countdown + 3, 35))
                continue
            if btn:
                x, y, label = btn
                LOG.log(f"  关闭第{i + 1}次: OCR→「{label}」({x},{y})")
                tap(x, y, jitter=False)
                sleep(2.5)
                continue
            if lure:
                # 有诱导词但没识别到退出按钮：用校准坐标点「残忍离开」
                LOG.log(f"  识别到挽留弹窗 → 点残忍离开坐标({lx},{ly})")
                tap(lx, ly, jitter=False)
                sleep(2.5)
                continue
        # 第三层：BeiZi 坐标组合拳
        LOG.log(f"  关闭第{i + 1}次: 识别失败 → 点关闭广告坐标({cx},{cy})")
        tap(cx, cy)
        sleep(2.5)
        st2 = screen_state()
        if st2 == "MAIN":
            return True
        if st2 in ("LANDING", "DOWNLOAD"):
            key("BACK")
            sleep(2)
            continue
        if st2 == "AD":
            LOG.log(f"  仍在广告页 → 点残忍离开坐标({lx},{ly})")
            tap(lx, ly, jitter=False)
            sleep(2.5)
            st3 = screen_state()
            if st3 == "MAIN":
                return True
            if st3 == "DOWNLOAD":
                LOG.log("  触发下载弹窗 → BACK")
                key("BACK")
                sleep(2)
                continue
            if st3 == "AD":
                LOG.log("  点击无效，疑似试玩广告 → 按 ESC")
                key("111")  # ESCAPE
                sleep(3)
                if screen_state() == "MAIN":
                    return True
                LOG.log("  ESC 后等待视频继续播放…")
                sleep(CFG.get("esc_resume_wait", 22))
    return screen_state() == "MAIN"


# ---------------------------------------------------------------- 单轮
def run_round(round_no):
    """跑一轮看广告。返回 True=进度正常推进, False=本轮无进展, None=应停止。"""
    # 1) 确保主页
    if not ensure_main():
        LOG.log("✗ 无法回到主页，跳过本轮")
        return False
    page = read_main_page()
    if page is None:
        LOG.log("✗ 主页控件树读取失败")
        return False
    if page["finished"]:
        LOG.log("■ 检测到完成文案，今日已刷完")
        return None
    if page["btn"] is None and not page["loading"]:
        LOG.log("■ 找不到「看广告 领时长」按钮（可能已刷完）")
        return None

    before_progress = page["progress"]
    before_remain = page["remain_sec"]
    LOG.log(f"◇ 第{round_no}轮 开始 | 进度 {before_progress} | 剩余 {before_remain}s")

    # 2) 若正在加载中，等广告打开
    load_fail = 0
    while True:
        if page["loading"]:
            LOG.log("  广告加载中…")
            t0 = time.time()
            while time.time() - t0 < CFG["loading_timeout"]:
                st = screen_state()
                if st in ("AD", "LANDING"):
                    break
                pg = read_main_page()
                if pg and not pg["loading"] and pg["btn"] is not None:
                    break  # 加载失败回到可点击状态
                time.sleep(3)
            if screen_state() not in ("AD", "LANDING"):
                load_fail += 1
                if load_fail >= CFG["load_fail_max"]:
                    LOG.log("■ 广告连续加载失败，停止")
                    return None
                LOG.log(f"  广告加载失败({load_fail}/{CFG['load_fail_max']})，重试")
                rand_delay()
                page = read_main_page() or page
                continue
            break
        # 3) 点按钮（优先用控件树找到的实际坐标，布局变化也不怕）
        bx, by = CFG["watch_button_xy"]
        if page.get("btn"):
            bx, by = page["btn"]["cx"], page["btn"]["cy"]
        LOG.log(f"  点击「看广告 领时长」({bx},{by})")
        tap(bx, by)
        rand_delay()
        # 4) 等广告打开
        t0 = time.time()
        opened = False
        while time.time() - t0 < CFG["ad_open_timeout"]:
            st = screen_state()
            if st in ("AD", "LANDING"):
                opened = True
                break
            pg = read_main_page()
            if pg and pg["loading"]:
                continue  # 回到加载等待循环
            if pg and pg["btn"] is not None and not pg["loading"]:
                break  # 又变回可点击 = 本次点击没拉起广告
            time.sleep(2.5)
        if opened:
            break
        load_fail += 1
        if load_fail >= CFG["load_fail_max"]:
            LOG.log("■ 广告连续拉起失败，停止")
            return None
        LOG.log(f"  广告未拉起({load_fail}/{CFG['load_fail_max']})，重试")
        rand_delay()

    # 5) 最短观看保护：广告打开后先看满 min_ad_watch 秒再退出
    #    （退出太快可能被广告平台判定无效观看，导致奖励丢失）
    min_watch = CFG.get("min_ad_watch", 32)
    LOG.log(f"  广告已打开，观看保底 {min_watch}s…")
    t_open = time.time()
    while time.time() - t_open < min_watch:
        if screen_state() == "MAIN":
            LOG.log("  广告自行结束，已回主页")
            break
        time.sleep(4)
    LOG.log("  进入关闭流程（自动识别界面）")

    # 6) 关闭序列
    if not close_ad():
        LOG.log("✗ 关闭广告失败，尝试恢复")
        ensure_main()
        return False
    sleep(2)

    # 7) 验证收益
    if not ensure_main():
        return False
    after = read_main_page()
    if after is None:
        return False
    gained = None
    if before_remain is not None and after["remain_sec"] is not None:
        gained = after["remain_sec"] - before_remain
    LOG.log(f"√ 第{round_no}轮完成 | 进度 {before_progress} → {after['progress']} | "
            f"剩余 {after['remain_sec']}s (本轮+{gained}s)")
    progressed = (after["progress"] is not None and before_progress is not None
                  and after["progress"][0] > before_progress[0]) or (gained or 0) > 0
    return progressed


# ---------------------------------------------------------------- 主流程
def main():
    global LOG
    parser = argparse.ArgumentParser(description="外星仔加速器自动看广告领时长")
    parser.add_argument("--rounds", type=int, default=CFG["rounds"])
    parser.add_argument("--dry", action="store_true", help="只读状态不点击")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    log_dir = ROOT / CFG["log_dir"]
    log_dir.mkdir(exist_ok=True)
    LOG = Logger(log_dir / f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
    LOG.verbose = args.verbose

    LOG.log(f"=== 开始 | 目标轮数 {args.rounds} | 设备 {CFG['adb_serial']} ===")

    # 先确认 adb 可连
    try:
        adb("get-state")
    except Exception as e:
        LOG.log(f"✗ 设备不可达: {e}")
        sys.exit(1)

    if screen_state() != "MAIN":
        LOG.log(f"当前不在主页（{screen_state()}），先恢复")
        ensure_main()

    page = read_main_page()
    if page:
        LOG.log(f"当前状态: 进度 {page['progress']} | 剩余 {page['remain_sec']}s | "
                f"按钮 {'可点' if page['btn'] else '无'} | 加载中 {page['loading']}")

    if args.dry:
        return

    no_progress = 0
    ok_rounds = 0
    t0 = time.time()
    for i in range(1, args.rounds + 1):
        if (time.time() - t0) / 60 > CFG["max_total_minutes"]:
            LOG.log("■ 达到总时长上限，停止")
            break
        try:
            r = run_round(i)
        except KeyboardInterrupt:
            LOG.log("■ 手动中断")
            break
        except Exception as e:
            LOG.log(f"✗ 第{i}轮异常: {e}")
            r = False
        if r is None:
            break
        if r:
            ok_rounds += 1
            no_progress = 0
        else:
            no_progress += 1
            if no_progress >= CFG["no_progress_rounds_stop"]:
                LOG.log("■ 连续多轮无进展，停止")
                break
        rand_delay()

    # 收尾统计
    final = read_main_page()
    if final:
        LOG.log(f"=== 结束 | 成功 {ok_rounds} 轮 | 最终进度 {final['progress']} | "
                f"剩余 {final['remain_sec']}s ===")
    else:
        LOG.log(f"=== 结束 | 成功 {ok_rounds} 轮 ===")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
