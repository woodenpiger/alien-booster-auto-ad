#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外星仔加速器 · 自动观看广告领时长脚本 v2

底层基于开源框架 uiautomator2（github.com/openatx/uiautomator2，8.3k星，MIT协议）。
相比 v1（run.py 直接调 adb shell uiautomator dump）：
  - dump_hierarchy 走设备端 HTTP 服务且 waitForIdleTimeout=0，广告动画页也 0.1s 出结果
    （v1 在 BeiZi 弹窗页 dump 会卡 10 秒以上甚至失败）
  - app_current / click / screenshot 全部毫秒级
  - 业务逻辑（关键词、状态机、三层关闭策略、保底观看32s）沿用 v1 实机校准结果

用法：
    python run2.py                默认跑到今日上限或 rounds 上限
    python run2.py --rounds 3     只跑 3 轮
    python run2.py --dry          只读当前状态，不点击
    python run2.py --verbose      打印每一步细节
"""
import argparse
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from io import BytesIO
from pathlib import Path

if sys.stdout:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
# PyInstaller 打包后：config.json / logs 跟着 exe 走（exe 同目录）
ROOT = (Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__)).resolve().parent
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

# adbutils 从 PATH 找 adb；把 MuMu 自带 adb 放最前（必须在 import uiautomator2 之前）
_ADB_DIR = str(Path(CFG["adb_path"]).parent)
os.environ["PATH"] = _ADB_DIR + os.pathsep + os.environ.get("PATH", "")
os.environ.setdefault("ADBUTILS_ADB_PATH", CFG["adb_path"])

import uiautomator2 as u2

D = None  # 全局设备对象

# 外部停止信号（GUI「停止」按钮 / Ctrl+C 协作式取消）
STOP = threading.Event()


class StopRequested(Exception):
    """外部请求停止"""


# ---------------------------------------------------------------- 基础设施
class Logger:
    SINK = None  # 外部日志回调（GUI 用）：sink(line: str)

    def __init__(self, path: Path):
        self.f = open(path, "a", encoding="utf-8")
        self.verbose = False
        self._prune_old(path)

    @staticmethod
    def _prune_old(path: Path, keep: int = 15):
        """磁盘控制：只保留最近 keep 个运行日志，更旧的自动删除。"""
        try:
            logs = sorted(path.parent.glob("run2_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in logs[keep:]:
                old.unlink(missing_ok=True)
        except Exception:
            pass

    def log(self, msg: str, v: bool = False):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        if sys.stdout:
            print(line)
        if Logger.SINK:
            try:
                Logger.SINK(line)
            except Exception:
                pass
        if not v or self.verbose:
            self.f.write(line + "\n")
            self.f.flush()

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass


LOG = None  # type: Logger


def connect():
    global D
    D = u2.connect(CFG["adb_serial"])
    D.settings["wait_timeout"] = 3.0


def tap(x, y, jitter=True, v=False):
    j = CFG["tap_jitter_px"] if jitter else 0
    x += random.randint(-j, j)
    y += random.randint(-j, j)
    D.click(x, y)
    LOG.log(f"  tap ({x},{y})", v=v)


def key(k):
    D.press(k if isinstance(k, str) else int(k))


def sleep(seconds, note="", v=False):
    if note and LOG and LOG.verbose:
        LOG.log(f"  等待 {seconds}s（{note}）", v=True)
    # 分片睡眠：随时响应外部停止信号
    _end = time.time() + seconds
    while not STOP.is_set():
        _left = _end - time.time()
        if _left <= 0:
            return
        time.sleep(min(_left, 0.5))
    raise StopRequested()


def rand_delay():
    time.sleep(random.uniform(0.8, 2.0))


# ---------------------------------------------------------------- 感知
def screen_state():
    """前台 Activity 归类为 MAIN / AD / LANDING / DOWNLOAD / OTHER。
    广告 SDK 的 Activity 都挂在加速器包名下，凡非主页的都算广告。"""
    try:
        cur = D.app_current()
    except Exception:
        return "OTHER"
    pkg = cur.get("package") or ""
    act = cur.get("activity") or ""
    full = f"{pkg}/{act}"
    if CFG["app_package"] not in full and "beizi" not in full.lower() and "cj.mobile" not in full.lower():
        return "OTHER"
    low = full.lower()
    main_name = CFG["main_activity"].split("/")[-1]
    if main_name in full and "beizi" not in low and "cj.mobile" not in low:
        return "MAIN"
    if CFG["activity_landing"] in full:
        return "LANDING"
    if CFG["activity_download"] in full:
        return "DOWNLOAD"
    return "AD"


def dump_nodes(retry=2):
    """u2 控件树：0.1s 级，动画页也可读。失败返回 None（与空列表区分）。"""
    for i in range(retry + 1):
        try:
            xml = D.dump_hierarchy()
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
            time.sleep(0.5)
        except Exception as e:
            LOG.log(f"  dump异常({type(e).__name__})，重试", v=True)
            time.sleep(1.5)
            try:
                D.health_check()
            except Exception:
                try:
                    connect()
                except Exception:
                    pass
    return None


def read_main_page():
    """解析主页状态：按钮、阶段进度、剩余时长。"""
    nodes = dump_nodes()
    if not nodes:
        return None
    texts = [n["text"] for n in nodes if n["text"]]

    btn = next((n for n in nodes
                if all(k in n["text"] for k in CFG["main_button_keywords"])), None)
    retry = next((n for n in nodes
                  if any(k in n["text"] for k in CFG.get("retry_button_keywords", []))
                  and not any(l in n["text"] for l in AD_LURE_KEYWORDS)), None)
    loading = any(CFG["loading_keyword"] in t for t in texts)
    finished = any(k in t for t in texts for k in CFG["finished_keywords"])

    progress = None
    for t in texts:
        m = re.match(r"^(\d+)\s*/\s*(\d+)$", t.strip())
        if m:
            progress = (int(m.group(1)), int(m.group(2)))
            break

    # 顶部剩余时长：时/分/秒 单位左侧最近的同行数字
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
                vals.append(int(cand[-1]["text"]))
            else:
                ok = False
                break
        if ok:
            remain = vals[0] * 3600 + vals[1] * 60 + vals[2]

    return {"btn": btn, "retry": retry, "loading": loading, "finished": finished,
            "progress": progress, "remain_sec": remain, "texts": texts}


def watch_target(page):
    """本轮要点的目标：正常按钮或「点击重试」按钮。返回 (x, y, 描述) 或 None。"""
    if page.get("btn"):
        n = page["btn"]
        return n["cx"], n["cy"], "看广告领时长"
    if page.get("retry"):
        n = page["retry"]
        return n["cx"], n["cy"], "点击重试"
    return None


# ---------------------------------------------------------------- 恢复
def ensure_main(timeout=30):
    """确保回到主页；处理落地页/下载弹窗。最后兜底强杀重启 App。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = screen_state()
        if st == "MAIN":
            return True
        if st in ("LANDING", "DOWNLOAD", "OTHER"):
            LOG.log(f"  出现 {st} 弹窗/落地页 → BACK")
            key("back")
            sleep(2)
        elif st == "AD":
            LOG.log("  还在广告页，走关闭流程")
            close_ad()
    LOG.log("  常规恢复无效 → 强制重启 App")
    try:
        D.app_stop(CFG["app_package"])
        sleep(2)
        D.app_start(CFG["app_package"], CFG["main_activity"].split("/")[-1])
        sleep(6)
    except Exception as e:
        LOG.log(f"  重启App异常: {e}")
    return screen_state() == "MAIN"


# ---------------------------------------------------------------- 奖励信号监听
# 用户需求：从后台监听（logcat 抓包）奖励发放事件，一到账就直接退出广告。
# 实测（2026-09-04）：BeiZi 在视频倒计时结束的瞬间回调
#   D/BeiZis: showBeiZiRewardedVideoAd onReward()
# 之后无论何时退出，奖励都已入账；界面还会出现「已经获得奖励 ｜ 关闭」按钮。
class RewardWatcher:
    KEYWORDS = ("onReward(", "已经获得奖励", "onRewardVerify", "rewardArrived")

    def __init__(self):
        self.seen = None  # 命中的日志行（None=尚未见到信号）
        self._proc = None

    def start(self):
        try:
            self._proc = subprocess.Popen(
                [CFG["adb_path"], "-s", CFG["adb_serial"], "logcat", "-v", "time", "-T", "1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            threading.Thread(target=self._read, daemon=True).start()
            return True
        except Exception as e:
            LOG.log(f"  logcat 奖励监听启动失败({e})，退回保底观看模式")
            return False

    def _read(self):
        try:
            for raw in self._proc.stdout:
                line = raw.decode("utf-8", "replace")
                if self.seen is None and any(k in line for k in self.KEYWORDS):
                    self.seen = line.strip()
                    return
        except Exception:
            pass

    def stop(self):
        try:
            if self._proc:
                self._proc.terminate()
                self._proc.wait(timeout=3)
        except Exception:
            pass


# ---------------------------------------------------------------- 广告关闭
# 退出类按钮（按优先级；点这些离开广告）
AD_EXIT_KEYWORDS = ["已经获得奖励", "残忍离开", "坚持退出", "放弃奖励", "跳过广告", "关闭广告", "跳过", "关闭", "退出", "离开"]
# 诱导类词（挽留陷阱页，这些按钮绝对不能点）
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
        img = D.screenshot()
        buf = BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return None


def screenshot_arr(scale=0.5):
    """快速截图 → 缩小后的 numpy(BGR) 图像：跳过 PNG 编解码，OCR 高频探测专用。
    半分辨率下按钮大字识别不受影响，det 推理快 3~4 倍。"""
    try:
        import numpy as np
        img = D.screenshot()
        if img is None:
            return None
        if scale != 1.0:
            w, h = img.size
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))))
        return np.asarray(img.convert("RGB"))[:, :, ::-1].copy()  # RGB→BGR
    except Exception:
        return None


def ocr_fast():
    """快车道：半分辨率截图+OCR，返回 [(文字, x, y)]（坐标已换算回全分辨率），失败返回 None。
    单周期约 0.6~1.2s（旧全分辨率 PNG 链路要 2.5~4s）。"""
    try:
        import ocr as ocr_mod
        arr = screenshot_arr(0.5)
        if arr is None:
            return None
        return ocr_mod.ocr_array(arr, scale=0.5)
    except Exception as e:
        LOG.log(f"  快速OCR异常: {e}", v=True)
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


def parse_countdown_nodes(nodes):
    """从控件树解析剩余观看秒数（防连续退出：没看完绝不退出）。"""
    if not nodes:
        return None
    joined = " ".join((n["text"] or n["desc"]).strip() for n in nodes if (n["text"] or n["desc"]).strip())
    if not joined:
        return None
    if "观看完毕" in joined or "已完毕" in joined:
        return 0
    m = re.search(r"观看\s*(\d+)\s*秒", joined)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*[sS]\s*后?可?(?:跳过|关闭|领取)", joined)
    if m:
        return int(m.group(1))
    return None


def parse_countdown(texts):
    """从 OCR 文字解析剩余观看秒数：观看N秒 → N；「观看完毕」→ 0；无 → None。"""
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


def close_ad(t_open=None, latched0=False):
    """通用广告关闭（自动学习界面 + 奖励锁存提速）：
    奖励锁存：点过挽留类按钮（残忍离开/坚持退出）或见过「已经获得奖励」或 logcat onReward
    = 主视频已播完、奖励已发 → 之后无视一切倒计时（第二段视频与奖励无关），光速退出。
    latched0：观看段已拿到奖励信号（logcat/挽留窗）直接传入 → 开局即锁存，跳过全部判断直出手。
    未锁存前：倒计时守卫（递减的「观看N秒」等它走完）+ 主视频保护（<45s 不做激进点击）。
    识别：控件树 → 快速OCR（半分辨率）→ BeiZi 校准坐标+ESC。绝不点诱导按钮。"""
    cx, cy = CFG["ad_close_xy"]
    lx, ly = CFG["ad_leave_xy"]
    t0 = time.time()
    latched = latched0           # 奖励锁存（观看段信号可直接带入）
    if latched0:
        LOG.log("  开局已锁存（观看段奖励信号）→ 跳过判断直走快车道")
    # 位置级拉黑：同一物理点位无论从控件树/OCR/校准坐标点都算同一个。
    # 一跳落地页 → 暂避8s（多半是弹窗没浮现完就点了，位置本身未必坏）；3次落地页 → 永久拉黑
    pos_land, pos_tap, pos_ban_until = {}, {}, {}
    last_pos = None              # 上一次点击的点位（因果判定：一点就落地页=暂避）
    blind_giveup = 0             # 盲点校准坐标最多碰2次，失败后交给按键路径

    def banned(p):
        return pos_land.get(p, 0) >= 3 or pos_ban_until.get(p, 0) > time.time()

    def land_strike(p):
        pos_land[p] = pos_land.get(p, 0) + 1
        pos_ban_until[p] = max(pos_ban_until.get(p, 0), time.time() + 8)
        n = pos_land[p]
        if n >= 3:
            LOG.log(f"  点位{p} 第{n}次跳落地页 → 永久拉黑")
        else:
            LOG.log(f"  点位{p} 跳落地页（第{n}次）→ 暂避8s等弹窗重新浮现")

    cd_prev, cd_since = None, 0.0
    for i in range(CFG["close_attempt_max"]):
        if STOP.is_set():
            raise StopRequested()
        if time.time() - t0 > 180:  # 单轮广告最多纠缠3分钟
            LOG.log("  关闭流程超时（3分钟）")
            break
        st = screen_state()
        if st == "MAIN":
            return True
        if st in ("LANDING", "DOWNLOAD", "OTHER"):
            if last_pos:
                land_strike(last_pos)
                last_pos = None
            LOG.log(f"  关闭流程: {st} → BACK")
            key("back")
            sleep(1.5)
            continue
        elapsed = time.time() - t_open if t_open else 999
        # 第一层：控件树
        nodes = dump_nodes(retry=1)
        btn = find_exit_button(nodes)
        if btn and not latched and any(k in btn[2] for k in ("残忍离开", "坚持退出", "已经获得奖励")):
            latched = True
            LOG.log(f"  ★ 奖励锁存：「{btn[2]}」出现 = 主视频已完，之后无视倒计时快速退出")
        if btn:
            x, y, label = btn
            pk = (round(x / 10), round(y / 10))
            if banned(pk):
                LOG.log(f"  「{label}」({x},{y}) 点位拉黑/暂避中 → 改走按键路径")
            else:
                LOG.log(f"  关闭第{i + 1}次: 控件树→「{label}」({x},{y})")
                tap(x, y, jitter=False)
                last_pos = pk
                pos_tap[pk] = pos_tap.get(pk, 0) + 1
                if pos_tap[pk] >= 5:
                    pos_land[pk] = max(pos_land.get(pk, 0), 3)
                    LOG.log(f"  「{label}」点过{pos_tap[pk]}次仍无进展 → 永久拉黑")
                sleep(0.7 if latched else 2.0)
                continue
        countdown = parse_countdown_nodes(nodes)
        if countdown and countdown > 0 and not latched:
            if countdown == cd_prev:
                if time.time() - cd_since > 20:
                    LOG.log(f"  倒计时{countdown}s超20s未变（卡住）→ ESC 恢复尝试")
                    key(111)
                    sleep(8)
                    cd2 = parse_countdown_nodes(dump_nodes(retry=1))
                    if cd2 is None or cd2 != countdown:
                        cd_prev, cd_since = cd2, time.time()
                        continue
                    if elapsed < 45:
                        continue  # 主视频保护期内，继续等
                    LOG.log("  ESC 后仍卡住且已过主视频期 → 转主动退出")
                else:
                    sleep(4)
                    continue
            else:
                cd_prev, cd_since = countdown, time.time()
                LOG.log(f"  观看倒计时剩余{countdown}s，等播完（守卫）")
                sleep(min(countdown + 2, 25))
                continue
        if nodes:
            if not latched and elapsed < 45:
                # 主视频保护期内：无按钮无倒计时=还在播。但「放弃奖励」类挽留窗常是 WebView 画的、
                # 控件树看不见 → 快速OCR（半分辨率，~1s/周期）探测强特征，一出现立即锁存并直接点
                hit = None
                texts = ocr_fast()
                if texts:
                    for t, x, y in texts:
                        if any(k in t for k in ("放弃奖励", "残忍离开", "坚持退出", "已经获得奖励")):
                            hit = (x, y, t.strip())
                            break
                if hit is None:
                    LOG.log(f"  保护期({elapsed:.0f}s) OCR未见挽留窗，继续等播完", v=True)
                    sleep(0.4)
                    continue
                latched = True
                LOG.log(f"  ★ OCR提前发现「{hit[2]}」({elapsed:.0f}s，不等45s) → 奖励锁存，立即点击")
                tap(hit[0], hit[1], jitter=False)
                last_pos = (round(hit[0] / 10), round(hit[1] / 10))
                sleep(0.7)
                continue
            LOG.log(f"  关闭第{i + 1}次: 无按钮{'(已锁存→证据优先)' if latched else '(过保护期→按键优先)'}")
            gx, gy = CFG.get("ad_giveup_xy", [540, 1101])
            gpos = (round(gx / 10), round(gy / 10))
            texts = None
            if latched:
                # ① 证据优先：快速OCR确认挽留窗已真实浮现并拿到位置再点——
                #    盲点常在弹窗没显示完时点穿到广告内容上 → 跳落地页白绕一圈
                texts = ocr_fast()
                hit = None
                if texts:
                    for t, x, y in texts:
                        if (any(k in t for k in ("放弃奖励", "残忍离开", "坚持退出", "已经获得奖励", "跳过"))
                                and not any(l in t for l in AD_LURE_KEYWORDS)):
                            hit = (x, y, t.strip())
                            break
                if hit is not None:
                    p = (round(hit[0] / 10), round(hit[1] / 10))
                    if not banned(p):
                        LOG.log(f"  OCR证据→「{hit[2]}」({hit[0]},{hit[1]})")
                        tap(hit[0], hit[1], jitter=False)
                        last_pos = p
                        pos_tap[p] = pos_tap.get(p, 0) + 1
                        sleep(0.9)
                        continue
                    LOG.log(f"  OCR→「{hit[2]}」点位暂避中 → 先走按键")
                elif texts is not None and blind_giveup < 2 and not banned(gpos):
                    # ② OCR明确看不到挽留窗 = 结尾卡/二段视频 → 盲点校准「放弃奖励」碰一次运气
                    tap(gx, gy, jitter=False)
                    blind_giveup += 1
                    last_pos = gpos
                    pos_tap[gpos] = pos_tap.get(gpos, 0) + 1
                    sleep(0.6)
                    if screen_state() == "MAIN":
                        LOG.log("  放弃奖励坐标后已回主页")
                        return True
            # ③ 按键：不会误触广告内容（挽留弹窗/结尾卡实测 ESC 可退；连按应对 弹窗→结尾卡 两层）
            for k, kn in ((111, "ESC"), (111, "ESC2"), (4, "BACK")):
                key(k)
                sleep(0.6)
                if screen_state() == "MAIN":
                    LOG.log(f"  {kn} 后已回主页")
                    return True
            # ④ 未锁存时才轮到的「放弃奖励」校准坐标
            if not latched and not banned(gpos):
                tap(gx, gy, jitter=False)
                last_pos = gpos
                sleep(0.8)
                if screen_state() == "MAIN":
                    return True
            # ⑤ OCR 通用识别（未锁存宽词表；锁存态只点强特征防「关闭广告」陷阱）
            if texts is None:
                texts = ocr_fast()
            if texts:
                obtn = find_exit_in_ocr(texts)
                if obtn and latched:
                    _, _, lbl = obtn
                    # 锁存态只点强特征：顶栏「关闭广告」一点就重触发"再看12秒"弹窗，是陷阱
                    if not any(k in lbl for k in ("放弃奖励", "残忍离开", "坚持退出", "已经获得奖励", "跳过")):
                        LOG.log(f"  OCR→「{lbl}」非强特征，锁存态跳过（防再触发弹窗）")
                        obtn = None
                if obtn and not banned((round(obtn[0] / 10), round(obtn[1] / 10))):
                    x, y, label = obtn
                    LOG.log(f"  OCR→「{label}」({x},{y})")
                    tap(x, y, jitter=False)
                    last_pos = (round(x / 10), round(y / 10))
                    sleep(0.9)
                    continue
            # ⑥ 固定坐标兜底（可能误触"再看12秒"类陷阱，放最后）
            tap(cx, cy)
            last_pos = (round(cx / 10), round(cy / 10))
            sleep(0.8)
            if screen_state() == "MAIN":
                return True
            tap(lx, ly, jitter=False)
            last_pos = (round(lx / 10), round(ly / 10))
            sleep(0.8)
            if screen_state() == "MAIN":
                return True
            sleep(1.0)
            continue
        # 第二层：快速OCR 截图识别（半分辨率）
        texts = ocr_fast()
        if texts is not None:
            countdown = parse_countdown(texts)
            btn = find_exit_in_ocr(texts)
            lure = any(any(l in t for l in AD_LURE_KEYWORDS) for t, _, _ in texts)
            LOG.log(f"  关闭第{i + 1}次: OCR识别={[t for t, _, _ in texts][:8]} 倒计时={countdown} 诱导弹窗={lure}", v=True)
            if countdown and countdown > 0 and not latched:
                LOG.log(f"  视频还需{countdown}秒，先看完")
                sleep(min(countdown + 2, 25))
                continue
            if btn:
                x, y, label = btn
                LOG.log(f"  关闭第{i + 1}次: OCR→「{label}」({x},{y})")
                tap(x, y, jitter=False)
                sleep(0.9)
                continue
            if lure:
                LOG.log(f"  识别到挽留弹窗 → 点残忍离开坐标({lx},{ly})")
                tap(lx, ly, jitter=False)
                sleep(0.9)
                continue
        # 第三层：BeiZi 坐标组合拳
        LOG.log(f"  关闭第{i + 1}次: 识别失败 → 点关闭广告坐标({cx},{cy})")
        tap(cx, cy)
        sleep(1.5)
        st2 = screen_state()
        if st2 == "MAIN":
            return True
        if st2 in ("LANDING", "DOWNLOAD"):
            key("back")
            sleep(1.5)
            continue
        if st2 == "AD":
            LOG.log(f"  仍在广告页 → 点残忍离开坐标({lx},{ly})")
            tap(lx, ly, jitter=False)
            sleep(1.5)
            st3 = screen_state()
            if st3 == "MAIN":
                return True
            if st3 == "DOWNLOAD":
                LOG.log("  触发下载弹窗 → BACK")
                key("back")
                sleep(1.5)
                continue
            if st3 == "AD":
                LOG.log("  点击无效，疑似试玩广告 → ESC+BACK 连击")
                key(111)  # ESCAPE
                sleep(1.5)
                if screen_state() == "MAIN":
                    return True
                key(4)  # BACK
                sleep(1.5)
                if screen_state() == "MAIN":
                    return True
                LOG.log("  ESC+BACK 后等待…")
                sleep(3)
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
    # 完成文案 + 按钮还在 → 只是某个阶段完成（如阶段一9/9），继续刷下一阶段；
    # 只有「完成文案且无可点按钮」才算今日全局刷完
    if page["finished"] and watch_target(page) is None and not page["loading"]:
        LOG.log("■ 无可点按钮且有完成文案，今日已刷完")
        return None
    # 按钮暂时不可见（冷却中/加载失败已恢复前）→ 轮询等待，而不是直接放弃
    if watch_target(page) is None and not page["loading"]:
        wait_total = 60 if page["finished"] else CFG.get("button_wait_timeout", 240)
        LOG.log(f"  按钮暂不可见，轮询等待最长{wait_total}s…")
        t0 = time.time()
        while time.time() - t0 < wait_total:
            sleep(10)
            if STOP.is_set():
                raise StopRequested()
            page = read_main_page() or page
            if watch_target(page) is not None or page["loading"]:
                break
        if watch_target(page) is None and not page["loading"]:
            LOG.log("■ 等待超时，按钮仍未出现")
            return None

    before_progress = page["progress"]
    before_remain = page["remain_sec"]
    LOG.log(f"◇ 第{round_no}轮 开始 | 进度 {before_progress} | 剩余 {before_remain}s")

    # 2) 点按钮/重试 → 等加载 → 等广告打开（每轮刷新状态；loading 是正常过程，不算失败）
    load_fail = 0
    # 单轮拉起广告的硬上限：兜底防止「加载中→按钮恢复」死循环
    open_deadline = time.time() + max(
        600,
        (CFG["loading_timeout"] + CFG["ad_open_timeout"]) * (CFG["load_fail_max"] + 1),
    )
    while True:
        if STOP.is_set():
            raise StopRequested()
        if time.time() > open_deadline:
            LOG.log("■ 单轮拉起广告超时，跳过本轮")
            return False
        page = read_main_page() or page
        if screen_state() in ("AD", "LANDING"):
            break
        if page["finished"] and watch_target(page) is None and not page["loading"]:
            LOG.log("■ 无可点按钮且有完成文案，今日已刷完")
            return None
        if page["loading"]:
            LOG.log("  广告加载中…")
            t0 = time.time()
            recovered = False
            while time.time() - t0 < CFG["loading_timeout"]:
                if screen_state() in ("AD", "LANDING"):
                    break
                pg = read_main_page()
                if pg and not pg["loading"] and watch_target(pg) is not None:
                    recovered = True
                    break
                sleep(3)
            if screen_state() in ("AD", "LANDING"):
                break
            # 超时仍在加载、或加载结束但按钮恢复（广告没拉起）都算一次填充失败
            load_fail += 1
            if load_fail >= CFG["load_fail_max"]:
                LOG.log("■ 广告连续加载失败，停止")
                return None
            reason = "广告加载超时" if not recovered else "加载结束但广告未打开"
            LOG.log(f"  {reason}({load_fail}/{CFG['load_fail_max']})，重试")
            rand_delay()
            continue
        target = watch_target(page)
        if target is None:
            sleep(8)  # 按钮暂不可见，短等后重读
            continue
        bx, by, tname = target
        LOG.log(f"  点击「{tname}」({bx},{by})")
        tap(bx, by)
        rand_delay()
        # 等广告打开：loading → 交回外层耐心等待；持续可点击15s → 点击无效
        t0 = time.time()
        outcome = None
        idle_clicks = 0
        while time.time() - t0 < CFG["ad_open_timeout"]:
            if STOP.is_set():
                raise StopRequested()
            if screen_state() in ("AD", "LANDING"):
                outcome = "open"
                break
            pg = read_main_page()
            if pg and pg["loading"]:
                outcome = "loading"
                break
            if pg and watch_target(pg) is not None:
                idle_clicks += 1
                if idle_clicks >= 6:  # ~15s 一直可点击 = 没拉起
                    outcome = "back"
                    break
            else:
                idle_clicks = 0
            time.sleep(1.2)
        if outcome == "open":
            break
        if outcome == "loading":
            continue
        load_fail += 1
        if load_fail >= CFG["load_fail_max"]:
            LOG.log("■ 广告连续拉起失败，停止")
            return None
        LOG.log(f"  广告未拉起({load_fail}/{CFG['load_fail_max']})，重试")
        rand_delay()

    # 5) 观看阶段：每1.5s轮询控件树——挽留窗（残忍离开/坚持退出/已获奖励/放弃奖励）一出现
    #    就意味着主视频播完=奖励已发（今日 BeiZi/wm 双验证），立即进关闭流程，不傻等 min_watch；
    #    logcat onReward 信号同理即时退。真正的保护仍在关闭流程（锁存+倒计时守卫）
    # ⚡奖励秒退模式 = instant_exit（GUI 可关）：关掉后只凭 min_watch 保底时长退出（最保守）
    min_watch = CFG.get("min_ad_watch", 12)
    max_watch = CFG.get("max_ad_watch", 110)
    instant = CFG.get("instant_exit", True)
    watcher = RewardWatcher()
    watcher_ok = watcher.start()
    LOG.log(f"  广告已打开（logcat监听{'开' if watcher_ok else '失败'}，"
            f"{'⚡秒退：轮询挽留窗见即退' if instant else '保守：仅保底时长'}，{min_watch}s保底）")
    t_open = time.time()
    reward_seen = False   # 拿到过奖励证明信号（logcat / 挽留窗）→ 直通 close_ad 开局锁存
    RETAIN = ("残忍离开", "坚持退出", "已经获得奖励", "放弃奖励")
    try:
        while time.time() - t_open < max_watch:
            if STOP.is_set():
                raise StopRequested()
            elapsed = time.time() - t_open
            if screen_state() == "MAIN":
                LOG.log("  广告自行结束，已回主页")
                break
            if watcher.seen:
                LOG.log(f"  ★ logcat奖励信号 → 退出（{elapsed:.0f}s）: {watcher.seen[:90]}")
                reward_seen = True
                break
            if instant:
                nodes = dump_nodes(retry=0)
                if nodes and any(k in ((n["text"] or "") + (n["desc"] or "")) for n in nodes for k in RETAIN):
                    LOG.log(f"  ★ 挽留窗已现（主视频播完=奖励已发）→ 提前进关闭（{elapsed:.0f}s）")
                    reward_seen = True
                    break
            if elapsed >= min_watch:
                break
            sleep(0.8)
    finally:
        watcher.stop()
    LOG.log("  进入关闭流程（自动识别界面）")

    # 6) 关闭序列（reward_seen 直通锁存：开局跳过判断，0.6s 内点出口）
    if not close_ad(t_open, latched0=reward_seen):
        LOG.log("✗ 首次关闭未回主页，尝试恢复")
        if not ensure_main():
            return False
    sleep(1.2)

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
def main(argv=None):
    global LOG
    parser = argparse.ArgumentParser(description="外星仔加速器自动看广告领时长 v2 (uiautomator2)")
    parser.add_argument("--rounds", type=int, default=CFG["rounds"])
    parser.add_argument("--dry", action="store_true", help="只读状态不点击")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    log_dir = ROOT / CFG["log_dir"]
    log_dir.mkdir(exist_ok=True)
    if LOG is not None:
        LOG.close()  # GUI 里可多次点击「开始」，避免旧日志句柄泄漏
    LOG = Logger(log_dir / f"run2_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
    LOG.verbose = args.verbose

    LOG.log(f"=== 开始 v2(uiautomator2) | 目标轮数 {args.rounds} | 设备 {CFG['adb_serial']} ===")
    try:
        connect()
        LOG.log(f"连接成功: {D.serial} {D.info.get('displayWidth')}x{D.info.get('displayHeight')}")
        # 后台预热 OCR 模型（首次加载 1~2s），首条广告的探测就不会卡顿
        threading.Thread(target=lambda: __import__("ocr").warm(), daemon=True).start()
    except Exception as e:
        LOG.log(f"✗ 设备连接失败: {e}")
        sys.exit(1)

    if args.dry:
        page = read_main_page()
        if page:
            LOG.log(f"当前状态: 进度 {page['progress']} | 剩余 {page['remain_sec']}s | "
                    f"按钮 {'可点' if page['btn'] else '无'} | 加载中 {page['loading']}")
        if screen_state() != "MAIN":
            LOG.log(f"当前不在主页（{screen_state()}），dry 模式只读、不自动恢复")
        return

    if screen_state() != "MAIN":
        LOG.log(f"当前不在主页（{screen_state()}），先恢复")
        ensure_main()

    page = read_main_page()
    if page:
        LOG.log(f"当前状态: 进度 {page['progress']} | 剩余 {page['remain_sec']}s | "
                f"按钮 {'可点' if page['btn'] else '无'} | 加载中 {page['loading']}")

    no_progress = 0
    ok_rounds = 0
    t0 = time.time()
    for i in range(1, args.rounds + 1):
        if STOP.is_set():
            LOG.log("■ 已手动停止")
            break
        if (time.time() - t0) / 60 > CFG["max_total_minutes"]:
            LOG.log("■ 达到总时长上限，停止")
            break
        try:
            r = run_round(i)
        except KeyboardInterrupt:
            LOG.log("■ 手动中断")
            break
        except StopRequested:
            LOG.log("■ 已手动停止")
            break
        except Exception as e:
            LOG.log(f"✗ 第{i}轮异常: {type(e).__name__}: {e}")
            r = False
            try:
                connect()
            except Exception:
                pass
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
        gap = CFG.get("round_gap", [6, 14])
        try:
            sleep(random.uniform(gap[0], gap[1]), note="轮间冷却，防止连续快速退出广告")
        except StopRequested:
            LOG.log("■ 已手动停止")
            break
        except KeyboardInterrupt:
            LOG.log("■ 手动中断")
            break

    final = read_main_page()
    if final:
        LOG.log(f"=== 结束 | 成功 {ok_rounds} 轮 | 最终进度 {final['progress']} | "
                f"剩余 {final['remain_sec']}s ===")
    else:
        LOG.log(f"=== 结束 | 成功 {ok_rounds} 轮 ===")


if __name__ == "__main__":
    main()
