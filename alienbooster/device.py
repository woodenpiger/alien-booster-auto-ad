"""设备层：uiautomator2 会话 + 前台 Activity 归类 + 控件树解析。

与 v2 的差异：
  - 控件树解析结果带 clickable / bounds，一次解析多处复用，避免重复 dump；
  - ``screen_state`` 带短 TTL 缓存，同一轮内高频调用不再反复 ask 设备；
  - 所有异常收敛成返回值，一次 dump 失败不打断整轮。
"""
from __future__ import annotations

import os
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .adb import Adb
from .config import is_auto_serial, resolve_adb_path

MAIN, AD, LANDING, DOWNLOAD, OTHER = "MAIN", "AD", "LANDING", "DOWNLOAD", "OTHER"


@dataclass
class Node:
    text: str
    desc: str
    clickable: bool
    cx: int
    cy: int
    bounds: tuple[int, int, int, int]
    rid: str = ""

    @property
    def label(self) -> str:
        return (self.text or self.desc).strip()


def parse_nodes(xml: str) -> list[Node]:
    root = ET.fromstring(xml)
    out: list[Node] = []
    for n in root.iter("node"):
        a = n.attrib
        b = a.get("bounds", "[0,0][0,0]")
        nums = b.replace("[", " ").replace("]", " ").replace(",", " ").split()
        try:
            x1, y1, x2, y2 = map(int, nums[:4])
        except (ValueError, IndexError):
            continue
        out.append(Node(
            text=a.get("text", "") or "",
            desc=a.get("content-desc", "") or "",
            clickable=a.get("clickable") == "true",
            cx=(x1 + x2) // 2, cy=(y1 + y2) // 2,
            bounds=(x1, y1, x2, y2),
            rid=a.get("resource-id", "") or "",
        ))
    return out


class Device:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.d: Any = None
        self._state_cache: tuple[float, str] = (0.0, "")
        self._state_ttl = 0.25

    # ------------------------------------------------------------ 连接
    def connect(self) -> bool:
        """连接 uiautomator2；自动解析 ADB 路径与模拟器端口，失败返回 False。"""
        try:
            resolved = resolve_adb_path(getattr(self.cfg, "adb_path", ""))
            if resolved:
                self.cfg.adb_path = resolved
            if self.cfg.adb_path:
                adb_dir = str(Path(self.cfg.adb_path).parent)
                if adb_dir not in os.environ.get("PATH", ""):
                    os.environ["PATH"] = adb_dir + os.pathsep + os.environ.get("PATH", "")
                os.environ["ADBUTILS_ADB_PATH"] = self.cfg.adb_path
            import uiautomator2 as u2  # 延迟导入

            # 自动模式或目标端口未监听时先快筛并自动发现活跃模拟器端口，
            # 避免直接 u2.connect("auto") 或离线端口卡死 6~10s 触发界面超时。
            if self.cfg.adb_path and (
                is_auto_serial(self.cfg.adb_serial)
                or not Adb._loopback_port_open(self.cfg.adb_serial)
            ):
                discovered = Adb(self.cfg.adb_path, self.cfg.adb_serial).ensure_server(
                    getattr(self.cfg, "adb_serials", None)
                )
                if discovered:
                    self.cfg.adb_serial = discovered

            if is_auto_serial(self.cfg.adb_serial):
                self.log.info("✗ 未检测到在线模拟器（自动发现无可用端口）")
                return False

            try:
                self.d = u2.connect(self.cfg.adb_serial)
                _ = self.d.info
            except Exception:
                if self.cfg.adb_path:
                    discovered = Adb(self.cfg.adb_path, self.cfg.adb_serial).ensure_server(
                        getattr(self.cfg, "adb_serials", None)
                    )
                    if discovered:
                        self.cfg.adb_serial = discovered
                if is_auto_serial(self.cfg.adb_serial):
                    self.log.info("✗ 未检测到在线模拟器（自动发现无可用端口）")
                    return False
                self.d = u2.connect(self.cfg.adb_serial)
                _ = self.d.info
            self.d.settings["wait_timeout"] = 3.0
            info = self.d.info
            self.log.debug(
                f"已连接 {self.cfg.adb_serial} "
                f"{info.get('displayWidth')}x{info.get('displayHeight')}"
            )
            return True
        except Exception as e:
            self.log.info(f"✗ 连接失败: {e!r}")
            return False

    def health(self) -> bool:
        try:
            _ = self.d.info
            return True
        except Exception:
            return self.connect()

    # ------------------------------------------------------------ 前台
    _FOCUS_WIN_RE = re.compile(
        r"mCurrentFocus=Window\{[^\}]*\s+(?P<package>[^\s/]+)/(?P<activity>[^\s\}]+)\}"
    )
    _FOCUS_APP_RE = re.compile(
        r"mFocusedApp=ActivityRecord\{[^\}]*\s+(?P<package>[^\s/]+)/(?P<activity>[^\s\}]+)"
    )
    _RESUMED_ACT_RE = re.compile(
        r"(?:topResumedActivity|mResumedActivity)[=:]\s*ActivityRecord\{[^\}]*\s+(?P<package>[^\s/]+)/(?P<activity>[^\s\}]+)"
    )

    @classmethod
    def _parse_focus_output(cls, out: str) -> dict:
        if not out:
            return {}
        for pat in (cls._FOCUS_WIN_RE, cls._FOCUS_APP_RE, cls._RESUMED_ACT_RE):
            m = pat.search(out)
            if m:
                return {"package": m.group("package"), "activity": m.group("activity")}
        return {}

    def app_current(self) -> dict:
        """快速获取当前前台包名与 Activity（兼容 Android 12–15，避免 adbutils 在 Android 15 退化到 5s 的 dumpsys activity top）。"""
        d = self.d
        if d is None:
            return {}
        adb_dev = getattr(d, "adb_device", None)
        if adb_dev is not None:
            try:
                out = adb_dev.shell(["dumpsys", "window", "displays"])
                parsed = self._parse_focus_output(out)
                if parsed:
                    return parsed
            except Exception:
                pass
            try:
                out2 = adb_dev.shell(["dumpsys", "activity", "activities"])
                parsed2 = self._parse_focus_output(out2)
                if parsed2:
                    return parsed2
            except Exception:
                pass
        try:
            return d.app_current() or {}
        except Exception:
            return {}


    def activity_full(self) -> str:
        cur = self.app_current()
        return f"{cur.get('package') or ''}/{cur.get('activity') or ''}"

    # 外星仔包内明确属于广告/开屏的 Activity 关键字（用于区分广告页与 PCSettingActivity 等普通内部页）
    _AD_ACTIVITY_TOKENS = (
        "adactivity",
        "reward",
        "beizi",
        "sigmob",
        "pangle",
        "bytedance",
        "toutiao",
        "ksad",
        "gdt",
        "mbridge",
        "stub_standard",
        "wmportrait",
        "portraitad",
        "interstitial",
        "splash",
        "cj.mobile",
    )

    def screen_state(self, use_cache: bool = True) -> str:
        """前台归类：MAIN / AD / LANDING / DOWNLOAD / OTHER。"""
        if use_cache:
            ts, st = self._state_cache
            if st and time.time() - ts < self._state_ttl:
                return st
        cur = self.app_current()
        pkg = cur.get("package") or ""
        act = cur.get("activity") or ""
        full = f"{pkg}/{act}"
        low = full.lower()
        act_low = act.lower()
        if self.cfg.app_package not in full and "beizi" not in low and "cj.mobile" not in low:
            st = OTHER
        elif self.cfg.main_activity.split("/")[-1] in full \
                and "beizi" not in low and "cj.mobile" not in low:
            st = MAIN
        elif "Landing" in full or "BZDp" in full:
            st = LANDING
        elif "Download" in full:
            st = DOWNLOAD
        elif (
            self.cfg.app_package in pkg
            and not any(tok in act_low for tok in self._AD_ACTIVITY_TOKENS)
            and (
                ".ui." in act_low
                or any(k in act_low for k in ("setting", "login", "pay", "recharge", "order", "profile", "about", "help", "mine", "account"))
            )
        ):
            # 外星仔自身设置页/登录页/充值页等（如 PCSettingActivity）绝不当作广告页
            st = OTHER
        else:
            st = AD
        self._state_cache = (time.time(), st)
        return st

    def invalidate_state(self) -> None:
        self._state_cache = (0.0, "")

    # ------------------------------------------------------------ 控件树
    def dump(self, retry: int = 1) -> list[Node] | None:
        for i in range(retry + 1):
            try:
                return parse_nodes(self.d.dump_hierarchy())
            except ET.ParseError:
                time.sleep(0.4)
            except Exception as e:
                self.log.debug(f"dump 异常({type(e).__name__})，重试")
                time.sleep(1.0)
                if i == retry:
                    self.health()
        return None

    def dump_xml(self) -> str:
        """原始控件树 XML（用于卡死现场存档）。"""
        try:
            return self.d.dump_hierarchy() or ""
        except Exception:
            return ""

    def click(self, x: int, y: int, jitter: bool = False) -> None:
        if jitter and self.cfg.policy.tap_jitter_px:
            import random
            j = self.cfg.policy.tap_jitter_px
            x += random.randint(-j, j)
            y += random.randint(-j, j)
        self.d.click(int(x), int(y))
        self.invalidate_state()

    def key(self, k: str | int) -> None:
        self.d.press(k if isinstance(k, str) else int(k))
        self.invalidate_state()

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.15) -> None:
        try:
            self.d.swipe(int(x1), int(y1), int(x2), int(y2), duration=float(duration))
        except Exception as e:
            self.log.debug(f"swipe 异常: {e!r}")
        self.invalidate_state()

    def screenshot_png(self) -> bytes | None:
        try:
            from io import BytesIO
            img = self.d.screenshot()
            buf = BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()
        except Exception:
            return None
