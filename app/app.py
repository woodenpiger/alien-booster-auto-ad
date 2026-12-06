# -*- coding: utf-8 -*-
"""外星仔刷时长 · 桌面版入口与 pywebview Bridge。"""
from __future__ import annotations

import gc
import json
import os
import re
import sys
import threading
import time
import traceback
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
if FROZEN:
    BASE = Path(sys.executable).resolve().parent
    _MEI = Path(getattr(sys, "_MEIPASS", BASE))
    UI_DIR = _MEI / "ui"
    sys.path.insert(0, str(_MEI))
else:
    BASE = Path(__file__).resolve().parent
    _MEI = BASE
    UI_DIR = BASE / "ui"
    sys.path.insert(0, str(BASE.parent))

# DPI 感知必须在 import webview 之前设置：pywebview 内部会降级调用 SetProcessDPIAware()
try:
    import ctypes as _ct
    try:
        _ct.windll.shcore.SetProcessDpiAwareness(2)  # Per-Monitor V2
    except Exception:
        _ct.windll.user32.SetProcessDPIAware()
except Exception:
    pass

# 平衡型 WebView2 参数：保留 GPU 硬件加速保证 60/144fps 液态玻璃流畅度，同时屏蔽无关后台服务并限制 V8 堆上限
if sys.platform == "win32":
    os.environ.setdefault(
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
        "--js-flags=--max-old-space-size=64 "
        "--disable-background-networking --no-pings "
        "--disable-features=msWebOOUI,msPdfOOUI,Translate,OptimizationHints",
    )

import webview  # noqa: E402

from alienbooster import ui as ui_mod  # noqa: E402
from alienbooster.adb import Adb  # noqa: E402
from alienbooster.balance import BalanceOracle  # noqa: E402
from alienbooster.config import app_root, is_auto_serial, load_config, normalize_serial  # noqa: E402
from alienbooster.device import Device  # noqa: E402
from alienbooster.logutil import Log, cleanup_run_artifacts, get_logs_summary  # noqa: E402
from alienbooster.proxy import (  # noqa: E402
    ManagedCapture,
    clear_android_proxy,
    discover_active_flows_path,
    extract_balance_template_from_flows,
    get_proxy_status,
    heal_dead_proxy,
    is_port_listening,
)
from alienbooster.mitm_embedded import get_per_pc_confdir  # noqa: E402
from alienbooster.runner import Runner  # noqa: E402

ROOT = app_root()
ACCOUNTS_PATH = ROOT / "accounts.json"
CONFIG_PATH = ROOT / "config.json"
BALANCE_REQ_PATH = ROOT / "balance_req.json"
LOGS_DIR = ROOT / "logs"

_LOG_TS_RE = re.compile(r"^\[\d{2}:\d{2}:\d{2}\]\s*")


def _resolve_icon() -> Path | None:
    for p in (
        _MEI / "assets" / "icon.ico",
        BASE / "assets" / "icon.ico",
        BASE / "app" / "assets" / "icon.ico",
        ROOT / "app" / "assets" / "icon.ico",
    ):
        if p.exists():
            return p
    return None


def _err(tag: str, exc: BaseException | None = None) -> None:
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOGS_DIR / "ui_error.log", "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {tag}\n")
            if exc is not None:
                f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
            f.write("\n")
    except Exception:
        pass


def _trim_process_memory() -> None:
    """触发 Python/.NET GC 并仅裁剪后端主进程冷工作集页；保留 WebView2 GPU/渲染页热驻留以确保前端丝滑流畅。"""
    try:
        gc.collect()
    except Exception:
        pass
    if sys.platform != "win32":
        return
    try:
        import ctypes as ct
        import ctypes.wintypes as wt

        try:
            import System  # type: ignore[import-not-found]
            System.GC.Collect()
            System.GC.WaitForPendingFinalizers()
            System.GC.Collect()
        except Exception:
            pass

        k32 = ct.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wt.HANDLE
        k32.SetProcessWorkingSetSize.argtypes = [wt.HANDLE, ct.c_size_t, ct.c_size_t]
        k32.SetProcessWorkingSetSize.restype = wt.BOOL
        k32.SetProcessWorkingSetSize(k32.GetCurrentProcess(), ct.c_size_t(-1), ct.c_size_t(-1))
    except Exception:
        pass


class _MemLog:
    """轻量无盘日志桩：避免探测设备/查余额时产生大量空 run_*.log 文件。"""

    def __init__(self, collect: list[str] | None = None):
        self._collect = collect

    def info(self, msg: str) -> None:
        if self._collect is not None:
            self._collect.append(msg)

    def debug(self, msg: str) -> None:
        pass

    def event(self, _event: str, **data) -> None:
        pass


class Bridge:
    """pywebview js_api.

    注意：所有实例属性必须以下划线 `_` 开头。pywebview 绑定 js_api 时会递归
    反射公开属性，若暴露 Window / Runner 等复杂对象会造成 WinForms 死锁。
    公开成员仅保留供前端调用的方法。
    """

    def __init__(self):
        self._window = None
        self._runner = None
        self._log_obj = None
        self._thread = None
        self._stop = threading.Event()
        self._status_stop = threading.Event()
        self._status_thread = None
        self._lock = threading.Lock()
        self._lines: list[str] = []
        self._dirty = True
        self._evt = threading.Event()
        self._ready = threading.Event()
        self._alive = True
        self._init_probed = False
        self._capture = ManagedCapture()
        self._state = self._make_default_state()
        threading.Thread(target=self._ui_loop, name="ui-push", daemon=True).start()

    @staticmethod
    def _make_default_state() -> dict:
        return {
            "running": False,
            "phase": "空闲",
            "ok": 0,
            "fail": 0,
            "round": 0,
            "target_rounds": 40,
            "gained": 0,
            "balance": None,
            "remain_sec": None,
            "duration_source": "未获取",
            "duration_note": "",
            "cap": 0,
            "bal": 0,
            "done": False,
            "uid": "",
            "nick": "",
            "account_name": "",
            "today_rounds": 0,
            "first_seen": "",
            "last_seen": "",
            "serial": "",
            "stages": [],
            "total_done": None,
            "total_cap": 21,
            "daily_remaining_min": None,
            "stage_summary": "—",
            "started_at": None,
            "precheck_ok": None,
            "precheck_summary": "未检测",
            "proxy_mode": "unknown",
            "proxy_label": "未检测",
            "proxy_detail": "等待检测代理链路",
            "rate_limit_opt": False,
        }

    # ---------------- 窗口生命周期与节流推送 ----------------
    def _bind(self, window) -> None:
        self._window = window
        try:
            window.events.loaded += self._on_loaded
        except Exception as e:
            _err("bind_loaded", e)
        try:
            window.events.closed += self._on_closed
        except Exception as e:
            _err("bind_closed", e)
        threading.Timer(12.0, self._ready.set).start()

    def _on_loaded(self, *args) -> None:
        self._ready.set()
        self._push()
        threading.Timer(4.0, _trim_process_memory).start()

    def _on_closed(self, *args) -> None:
        self._alive = False
        self._stop.set()
        self._status_stop.set()
        self._evt.set()
        t = self._thread
        if t is not None and t.is_alive():
            try:
                t.join(timeout=3.0)
            except Exception:
                pass
        r = self._runner
        if r is not None:
            try:
                r.shutdown()
            except Exception:
                pass
        try:
            cfg = self._load_cfg_safe()
            self._capture.disable(cfg, ROOT)
        except Exception:
            cfg = None
            try:
                self._capture.cleanup()
            except Exception:
                pass
        try:
            if self._log_obj is not None:
                self._log_obj.close()
                self._log_obj = None
        except Exception:
            pass
        try:
            cleanup_run_artifacts(ROOT, cfg, LOGS_DIR)
        except Exception:
            pass

    def _exec(self, code: str) -> None:
        w = self._window
        if w is None or not self._alive or not self._ready.is_set():
            return
        try:
            w.evaluate_js(code)
        except Exception as e:
            if self._alive:
                _err("evaluate_js", e)

    def _ui_loop(self) -> None:
        while self._alive and not self._ready.wait(0.2):
            pass
        while self._alive:
            self._evt.wait()
            self._evt.clear()
            if not self._alive:
                break
            time.sleep(0.10)
            while self._alive:
                with self._lock:
                    lines = self._lines[:40]
                    del self._lines[:40]
                    state = dict(self._state) if self._dirty else None
                    self._dirty = False
                    more = bool(self._lines)
                if state is not None:
                    self._exec(
                        "window.App&&App.setStatus(%s)"
                        % json.dumps(state, ensure_ascii=False)
                    )
                for line in lines:
                    self._exec(
                        "window.App&&App.onLine(%s)"
                        % json.dumps(line, ensure_ascii=False)
                    )
                if not more:
                    break
            time.sleep(0.05)

    def _push(self) -> None:
        with self._lock:
            self._dirty = True
        self._evt.set()

    def _emit_log(self, line: str) -> None:
        try:
            self._parse(line)
        except Exception as e:
            _err("parse", e)
        with self._lock:
            if len(self._lines) >= 400:
                del self._lines[: len(self._lines) - 399]
            self._lines.append(line)
            self._dirty = True
        self._evt.set()

    def _parse(self, line: str) -> None:
        body = _LOG_TS_RE.sub("", line).strip()
        m = re.search(r"◇\s*第(\d+)轮", body)
        if m:
            rnum = int(m.group(1))
            with self._lock:
                self._state["round"] = rnum
                self._state["phase"] = f"第 {rnum} 轮准备中"
        if "▶ 广告已打开" in body:
            with self._lock:
                cur_r = self._state.get("round") or 1
                self._state["phase"] = f"第 {cur_r} 轮观看中"
        if "广告加载中" in body:
            with self._lock:
                self._state["phase"] = "广告加载中"
        if "防频繁限制" in body or "防频繁冷却" in body:
            with self._lock:
                self._state["phase"] = "防频繁冷却中"
        if "白屏卡死" in body:
            with self._lock:
                self._state["phase"] = "白屏卡死·提前退出"
        if "广告加载失败" in body or "广告未填充" in body or "点击重试" in body:
            with self._lock:
                self._state["phase"] = "加载失败·重试中"
        if "自动重启外星仔" in body:
            with self._lock:
                self._state["phase"] = "重启刷新广告池"
        if "非激励广告" in body or "插屏广告已跳过" in body:
            with self._lock:
                self._state["phase"] = "跳过插屏·重试"
        if "余额预言机就绪：当前" in body or "自动对齐当前账号额度接口" in body:
            bm = re.search(r"(?:当前|余额)\s+(\d+)s", body)
            if bm:
                with self._lock:
                    if self._state.get("remain_sec") is None:
                        self._state["balance"] = int(bm.group(1))
                        self._state["duration_source"] = "余额接口"
        if "√ 第" in body and "到账" in body:
            rm = re.search(r"√\s*第(\d+)轮", body)
            g = re.search(r"\+(\d+)s", body)
            gained_s = int(g.group(1)) if g else 0
            with self._lock:
                if rm:
                    self._state["phase"] = f"第 {int(rm.group(1))} 轮已到账"
                self._state["ok"] += 1
                self._state["gained"] += gained_s
                self._state["today_rounds"] = int(self._state.get("today_rounds", 0)) + 1
                if self._state.get("balance") is not None and gained_s > 0:
                    # 仅在没有最新主页读数前做临时推进，后续由 _on_page_update 主页真值覆盖
                    cur_rem = self._state.get("remain_sec")
                    if cur_rem is None or cur_rem == self._state.get("balance"):
                        self._state["balance"] = int(self._state["balance"]) + gained_s
                bal_now = self._state.get("balance")
            self._snap(add_round=1, balance=bal_now)
        if "抓包确认奖励校验" in body:
            with self._lock:
                self._state["cap"] += 1
        if "余额上涨" in body:
            with self._lock:
                self._state["bal"] += 1
            bm2 = re.search(r"余额上涨\s+\d+\s*->\s*(\d+)", body)
            if bm2:
                with self._lock:
                    if self._state.get("remain_sec") is None:
                        self._state["balance"] = int(bm2.group(1))
                        self._state["duration_source"] = "余额接口"
        if "今日已刷完" in body:
            with self._lock:
                self._state["done"] = True
                self._state["phase"] = "今日已刷完"
        if "■ 已请求停止" in body or "■ 已停止" in body:
            with self._lock:
                if self._state.get("running"):
                    self._state["phase"] = "正在安全停止"
        if (
            (body.startswith("✗") or "未到账" in body)
            and "广告未填充" not in body
            and "广告加载失败" not in body
            and "防频繁" not in body
            and "点击重试" not in body
            and "自动重启外星仔" not in body
            and "插屏" not in body
            and "抓包监控:" not in body
        ):
            with self._lock:
                self._state["fail"] += 1

    # ---------------- 工具辅助 ----------------
    @staticmethod
    def _today() -> str:
        return time.strftime("%Y-%m-%d")

    def _acc_load(self) -> dict:
        try:
            if ACCOUNTS_PATH.exists():
                data = json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("current", "")
                    data.setdefault("accounts", {})
                    return data
        except Exception as e:
            _err("acc_load", e)
        return {"current": "", "accounts": {}}

    def _acc_save(self, d: dict) -> None:
        ACCOUNTS_PATH.write_text(
            json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _load_cfg_safe(self):
        return load_config(CONFIG_PATH)

    def _snap(
        self,
        progress=None,
        remain_sec=None,
        balance=None,
        stages=None,
        total_done=None,
        total_cap=None,
        daily_remaining_min=None,
        stage_summary: str | None = None,
        finished: bool | None = None,
        add_round: int = 0,
        uid_override: str | None = None,
    ) -> None:
        """写入当前账号当日快照（保留最近 30 天记录）。"""
        try:
            d = self._acc_load()
            uid = uid_override or d.get("current", "")
            acc = (d.get("accounts") or {}).get(uid)
            if not acc:
                return
            now = time.time()
            acc.setdefault("first_seen", now)
            acc["last_seen"] = now
            days = acc.setdefault("days", {})
            day = days.setdefault(self._today(), {"first_seen": now, "rounds": 0})
            day.setdefault("first_seen", now)
            if progress:
                day["progress"] = [[int(a), int(b)] for a, b in progress]
            if stages is not None:
                day["stages"] = stages
            if total_done is not None:
                day["total_done"] = int(total_done)
            if total_cap is not None:
                day["total_cap"] = int(total_cap)
            if daily_remaining_min is not None:
                day["daily_remaining_min"] = int(daily_remaining_min)
            if stage_summary is not None:
                day["stage_summary"] = stage_summary
            if finished is not None:
                day["finished"] = bool(finished)
            if remain_sec is not None:
                day["remain_sec"] = int(remain_sec)
                if balance is None and day.get("balance") is not None:
                    if abs(int(day["balance"]) - int(remain_sec)) > 180:
                        day.pop("balance", None)
            if balance is not None:
                day["balance"] = int(balance)
            if add_round:
                day["rounds"] = int(day.get("rounds", 0)) + int(add_round)
            day["updated"] = now
            if len(days) > 30:
                for k in sorted(days)[:-30]:
                    days.pop(k, None)
            self._acc_save(d)
        except Exception as e:
            _err("snap", e)

    def _extract_page_info(self, page: ui_mod.MainPage | None) -> dict:
        if page is None:
            return {
                "uid": "",
                "nick": "",
                "duration_note": "",
                "stages": [],
                "progress": None,
                "remain": None,
                "total_done": None,
                "total_cap": 21,
                "daily_remaining_min": None,
                "stage_summary": "—",
                "finished": False,
            }
        stages = [s.to_dict() for s in page.stages]
        pairs = [
            [int(s.done), int(s.total)]
            for s in page.stages
            if s.done is not None and s.total is not None
        ]
        if not pairs and page.progress is not None:
            pairs = [[int(page.progress[0]), int(page.progress[1])]]
        return {
            "uid": page.uid,
            "nick": page.nick,
            "duration_note": page.duration_title,
            "stages": stages,
            "progress": pairs or None,
            "remain": int(page.remain_sec) if page.remain_sec is not None else None,
            "total_done": page.total_done,
            "total_cap": page.total_cap,
            "daily_remaining_min": page.daily_remaining_min,
            "stage_summary": page.stage_summary(),
            "finished": bool(page.finished),
        }

    def _on_page_update(self, page: ui_mod.MainPage) -> None:
        info = self._extract_page_info(page)
        if not info["uid"] and not info["stages"] and info["remain"] is None:
            return
        with self._lock:
            if info["uid"]:
                self._state["uid"] = info["uid"]
            if info["nick"]:
                self._state["nick"] = info["nick"]
            if info["stages"]:
                self._state["stages"] = info["stages"]
                self._state["stage_summary"] = info["stage_summary"]
            if info["total_done"] is not None:
                self._state["total_done"] = info["total_done"]
            self._state["total_cap"] = info["total_cap"]
            if info["daily_remaining_min"] is not None:
                self._state["daily_remaining_min"] = info["daily_remaining_min"]
            if info["remain"] is not None:
                self._state["remain_sec"] = info["remain"]
                self._state["balance"] = info["remain"]
                self._state["duration_source"] = "模拟器主页"
                self._state["duration_note"] = info["duration_note"] or "主页实时时长"
            if info["finished"]:
                self._state["done"] = True
                self._state["phase"] = "今日已刷完"
            self._dirty = True
        self._snap(
            progress=info["progress"],
            remain_sec=info["remain"],
            stages=info["stages"] or None,
            total_done=info["total_done"],
            total_cap=info["total_cap"],
            daily_remaining_min=info["daily_remaining_min"],
            stage_summary=info["stage_summary"] if info["stages"] else None,
            finished=info["finished"] if info["stages"] else None,
            uid_override=info["uid"] or None,
        )
        self._evt.set()

    def _on_round_done(self, rr) -> None:
        if rr is None:
            return
        stages = getattr(rr, "stages", None) or None
        remain = getattr(rr, "remain", None)
        total_done = getattr(rr, "total_done", None)
        with self._lock:
            if remain is not None:
                self._state["remain_sec"] = int(remain)
                self._state["balance"] = int(remain)
                self._state["duration_source"] = "模拟器主页"
            if stages:
                self._state["stages"] = stages
            if total_done is not None:
                self._state["total_done"] = int(total_done)
            self._dirty = True
        self._evt.set()

    def _read_device(self, timeout: float = 5.5) -> dict:
        """读取模拟器当前外星仔主页信息（UID、昵称、可暂停时长、三阶段进度）。"""
        box = {
            "connected": False,
            "on_main": False,
            "uid": "",
            "nick": "",
            "progress": None,
            "stages": [],
            "remain": None,
            "total_done": None,
            "total_cap": 21,
            "daily_remaining_min": None,
            "stage_summary": "—",
            "duration_note": "",
            "finished": False,
            "err": "",
        }

        def work():
            try:
                cfg = self._load_cfg_safe()
                adb = Adb(cfg.adb_path, cfg.adb_serial)
                discovered = adb.ensure_server(getattr(cfg, "adb_serials", None))
                if discovered and discovered != cfg.adb_serial:
                    cfg.adb_serial = discovered
                    with self._lock:
                        self._state["serial"] = discovered
                        self._dirty = True
                dev = Device(cfg, _MemLog())
                if not dev.connect():
                    hint = cfg.adb_serial if not is_auto_serial(cfg.adb_serial) else "自动识别"
                    box["err"] = f"模拟器未连接（当前：{hint}，请确认 MuMu 已启动或点击顶部 ↻ 重新扫描）"
                    return
                if dev.cfg.adb_serial and dev.cfg.adb_serial != self._state.get("serial"):
                    with self._lock:
                        self._state["serial"] = dev.cfg.adb_serial
                        self._dirty = True
                box["serial"] = dev.cfg.adb_serial
                box["connected"] = True
                st = dev.screen_state(use_cache=False)
                box["on_main"] = st == "MAIN"
                nodes = dev.dump(retry=0) or []
                if not nodes:
                    box["err"] = "未读取到界面节点（请确认外星仔在前台）"
                    return
                page = ui_mod.parse_main_page(nodes, cfg)
                info = self._extract_page_info(page)
                if not box["on_main"] and not info["uid"]:
                    box["err"] = f"当前不在外星仔主页（状态: {st}）"
                    return
                box.update(info)
                if not box["uid"] and not box["on_main"]:
                    box["err"] = f"当前不在外星仔主页（状态: {st}）"
            except Exception as e:
                box["err"] = str(e)
                _err("read_device", e)

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive() and not box["err"]:
            box["err"] = "读取设备超时（请确认 MuMu 模拟器已启动）"
        return box

    def _format_account(self, acc_id: str, acc: dict) -> dict:
        today = self._today()
        days = acc.get("days") or {}
        day = days.get(today) or {}
        prog = day.get("progress") or []
        stages = day.get("stages") or []
        remain = day.get("remain_sec")
        bal = day.get("balance")
        rounds = int(day.get("rounds", 0) or 0)

        total_done = day.get("total_done")
        total_cap = int(day.get("total_cap", 21) or 21)
        daily_rem = day.get("daily_remaining_min")
        stage_summary = day.get("stage_summary") or ""

        if stages:
            if total_done is None and len(stages) == 3 and all(s.get("done") is not None for s in stages):
                total_done = sum(int(s["done"]) for s in stages)
            if total_cap == 21 and all(s.get("total") is not None for s in stages):
                total_cap = sum(int(s["total"]) for s in stages)
            if daily_rem is None and len(stages) == 3 and all(
                s.get("done") is not None and s.get("total") is not None for s in stages
            ):
                daily_rem = sum(
                    max(0, int(s["total"]) - int(s["done"])) * int(s.get("reward_minutes", 0) or 0)
                    for s in stages
                )
            if not stage_summary:
                active = next((s for s in stages if s.get("state") == "active"), None)
                if active:
                    st_txt = active.get("status") or "—"
                    stage_summary = (
                        f"{active.get('name', '当前')} {st_txt}"
                        + (f" (总 {total_done}/{total_cap})" if total_done is not None else "")
                    )
                elif len(stages) == 3 and all(s.get("state") == "done" or s.get("completed") for s in stages):
                    stage_summary = f"全部完成 ({total_done or total_cap}/{total_cap})"

        full_stages = bool(
            len(stages) == 3
            and all(s.get("state") == "done" or bool(s.get("completed")) for s in stages)
        )
        done = (
            bool(day.get("finished"))
            or full_stages
            or (total_done is not None and int(total_done) >= total_cap)
        )

        fs = acc.get("first_seen")
        ls = acc.get("last_seen")
        upd = day.get("updated")
        return {
            "id": acc_id,
            "uid": acc.get("uid", acc_id),
            "name": acc.get("name", "") or f"账号 {acc_id}",
            "nick": acc.get("nick", ""),
            "serial": acc.get("serial", ""),
            "has_token": bool(acc.get("balance_req") and acc["balance_req"].get("url")),
            "today_rounds": rounds,
            "remain_sec": remain,
            "balance": int(bal) if bal is not None else None,
            "progress": prog,
            "stages": stages,
            "total_done": total_done,
            "total_cap": total_cap,
            "daily_remaining_min": daily_rem,
            "stage_summary": stage_summary or "—",
            "done": done,
            "has_days": len(days),
            "first_seen": time.strftime("%Y-%m-%d %H:%M", time.localtime(fs)) if fs else "",
            "first_seen_date": time.strftime("%Y-%m-%d", time.localtime(fs)) if fs else "",
            "last_seen": time.strftime("%m-%d %H:%M", time.localtime(ls)) if ls else "",
            "updated": time.strftime("%H:%M:%S", time.localtime(upd)) if upd else "",
        }

    def _sync_state_from_account(self, d: dict | None = None) -> dict | None:
        if d is None:
            d = self._acc_load()
        uid = d.get("current", "")
        acc = (d.get("accounts") or {}).get(uid)
        cfg = None
        try:
            cfg = self._load_cfg_safe()
        except Exception:
            pass
        if not acc:
            with self._lock:
                self._state["uid"] = ""
                self._state["nick"] = ""
                self._state["account_name"] = ""
                self._state["today_rounds"] = 0
                self._state["first_seen"] = ""
                self._state["last_seen"] = ""
                self._state["stages"] = []
                self._state["total_done"] = None
                self._state["total_cap"] = 21
                self._state["daily_remaining_min"] = None
                self._state["stage_summary"] = "—"
                self._state["done"] = False
                if not self._state["running"]:
                    self._state["balance"] = None
                    self._state["remain_sec"] = None
                    self._state["duration_source"] = "未获取"
                    self._state["duration_note"] = ""
                    self._state["phase"] = "空闲"
                if cfg:
                    if not is_auto_serial(cfg.adb_serial):
                        self._state["serial"] = cfg.adb_serial
                    elif not self._state.get("serial"):
                        self._state["serial"] = "auto"
                    if not self._state["running"]:
                        self._state["target_rounds"] = cfg.policy.rounds
            return None
        info = self._format_account(uid, acc)
        best_dur = info["remain_sec"] if info["remain_sec"] is not None else info["balance"]
        source = (
            "模拟器主页"
            if info["remain_sec"] is not None
            else ("本地档案" if info["balance"] is not None else "未获取")
        )
        with self._lock:
            self._state["uid"] = info["uid"]
            self._state["nick"] = info["nick"]
            self._state["account_name"] = info["name"]
            self._state["today_rounds"] = info["today_rounds"]
            self._state["first_seen"] = info["first_seen"]
            self._state["last_seen"] = info["last_seen"]
            if not self._state.get("serial") or is_auto_serial(self._state.get("serial")):
                self._state["serial"] = (
                    (cfg.adb_serial if (cfg and not is_auto_serial(cfg.adb_serial)) else "")
                    or (info["serial"] if not is_auto_serial(info.get("serial")) else "")
                    or "auto"
                )
            self._state["stages"] = info["stages"]
            self._state["total_done"] = info["total_done"]
            self._state["total_cap"] = info["total_cap"]
            self._state["daily_remaining_min"] = info["daily_remaining_min"]
            self._state["stage_summary"] = info["stage_summary"]
            if info["remain_sec"] is not None:
                self._state["remain_sec"] = info["remain_sec"]
            if best_dur is not None:
                self._state["balance"] = best_dur
                if self._state.get("duration_source") in ("未获取", "", "本地档案"):
                    self._state["duration_source"] = source
            elif not self._state["running"]:
                self._state["balance"] = None
                self._state["remain_sec"] = None
                self._state["duration_source"] = "未获取"
            self._state["done"] = bool(info["done"])
            if not self._state["running"]:
                self._state["phase"] = "今日已刷完" if info["done"] else "空闲"
                if cfg:
                    self._state["target_rounds"] = cfg.policy.rounds
        return info

    def _query_oracle(self, tpl: dict | None = None):
        if tpl is not None:
            o = BalanceOracle(_MemLog())
            o._tpl = tpl
            try:
                return o.query()
            finally:
                o.close()
        o = BalanceOracle(_MemLog(), template_path=BALANCE_REQ_PATH)
        try:
            if not o.load_template():
                return None
            return o.query()
        finally:
            o.close()

    def _apply_proxy_state(self, st: dict) -> None:
        with self._lock:
            self._state["proxy_mode"] = st.get("mode", "unknown")
            self._state["proxy_label"] = st.get("label", "未检测")
            self._state["proxy_detail"] = st.get("detail", "")
            self._dirty = True

    def _resolve_verified_token(
        self,
        cfg,
        uid: str,
        existing_acc: dict | None,
        dev_remain: int | None,
        matched_device: bool,
    ) -> tuple[dict | None, int | None, int, str]:
        """校验并获取真正归属于目标账号的余额模板（防止串号显示旧账号时长）。"""
        cand_tpl = (existing_acc or {}).get("balance_req")
        if cand_tpl:
            r = self._query_oracle(cand_tpl)
            if r is not None and r.ok and r.remain is not None:
                if dev_remain is not None and abs(int(r.remain) - int(dev_remain)) > 180:
                    cand_tpl = None
                else:
                    return cand_tpl, int(r.remain), int(r.latency * 1000), "已校验"

        if matched_device:
            flows_path = discover_active_flows_path(ROOT, getattr(cfg, "mitm_flows", ""))
            if flows_path is not None and dev_remain is not None:
                tpl, live_rem = extract_balance_template_from_flows(
                    flows_path, expected_remain=int(dev_remain), tolerance=180
                )
                if tpl is not None and live_rem is not None:
                    return tpl, int(live_rem), 0, "已从抓包匹配"

            if BALANCE_REQ_PATH.exists() and dev_remain is not None:
                try:
                    root_tpl = json.loads(BALANCE_REQ_PATH.read_text(encoding="utf-8"))
                except Exception:
                    root_tpl = None
                if root_tpl:
                    r = self._query_oracle(root_tpl)
                    if (
                        r is not None
                        and r.ok
                        and r.remain is not None
                        and abs(int(r.remain) - int(dev_remain)) <= 180
                    ):
                        return root_tpl, int(r.remain), int(r.latency * 1000), "已对齐"

        return None, None, 0, ""

    def _status_loop(self) -> None:
        try:
            cfg = self._load_cfg_safe()
        except Exception:
            cfg = None
        last_snap = 0.0
        tick = 0
        while not self._status_stop.is_set() and self._alive:
            try:
                tick += 1
                if cfg is not None and tick % 2 == 1:
                    pst = heal_dead_proxy(cfg, ROOT, managed=self._capture)
                    self._apply_proxy_state(pst)
                    if pst.get("healed"):
                        self._emit_log("⚠ " + pst.get("heal_msg", "已清理失效代理"))
                r = self._runner
                oracle = getattr(r, "oracle", None) if r is not None else None
                # 仅通过只读余额接口刷新后台状态；不在后台线程并发访问 r.dev (uiautomator2 非线程安全)
                if oracle is not None and getattr(oracle, "available", False):
                    q = oracle.query()
                    if q.ok and q.remain is not None:
                        with self._lock:
                            self._state["balance"] = int(q.remain)
                            if self._state.get("remain_sec") is None:
                                self._state["duration_source"] = "余额接口"
                            self._state["duration_note"] = f"接口延迟 {int(q.latency * 1000)}ms"
                            self._dirty = True
                        self._evt.set()
                        if time.time() - last_snap > 20:
                            last_snap = time.time()
                            self._snap(balance=q.remain)
            except Exception as e:
                _err("status_loop", e)
            self._status_stop.wait(6.0)

    def _apply_page_light(self, page: ui_mod.MainPage) -> None:
        info = self._extract_page_info(page)
        if not info["uid"] and not info["stages"] and info["remain"] is None:
            return
        with self._lock:
            if info["stages"]:
                self._state["stages"] = info["stages"]
                self._state["stage_summary"] = info["stage_summary"]
            if info["total_done"] is not None:
                self._state["total_done"] = info["total_done"]
            self._state["total_cap"] = info["total_cap"]
            if info["daily_remaining_min"] is not None:
                self._state["daily_remaining_min"] = info["daily_remaining_min"]
            if info["remain"] is not None:
                self._state["remain_sec"] = info["remain"]
                self._state["balance"] = info["remain"]
                self._state["duration_source"] = "模拟器主页"
                self._state["duration_note"] = info["duration_note"] or "主页实时时长"
            if info["finished"]:
                self._state["done"] = True
                self._state["phase"] = "今日已刷完"
            self._dirty = True
        self._evt.set()

    # ---------------- 供前端调用的 JS API（严格仅公开方法） ----------------
    def get_initial_state(self) -> dict:
        try:
            d = self._acc_load()
            acc_info = self._sync_state_from_account(d)
            cfg_res = self.get_config()
            if cfg_res.get("ok"):
                with self._lock:
                    self._state["rate_limit_opt"] = bool(cfg_res["config"].get("rate_limit_opt", False))

            if not self._init_probed:
                self._init_probed = True

                def bg_probe():
                    try:
                        cfg = self._load_cfg_safe()
                        pst = heal_dead_proxy(cfg, ROOT, managed=self._capture)
                        if cfg.adb_serial and not is_auto_serial(cfg.adb_serial):
                            with self._lock:
                                self._state["serial"] = cfg.adb_serial
                                self._dirty = True
                        self._apply_proxy_state(pst)

                        d_now = self._acc_load()
                        cur_uid = d_now.get("current", "")
                        acc = (d_now.get("accounts") or {}).get(cur_uid) or {}

                        dev_info = self._read_device(timeout=4.5)
                        dev_uid = dev_info.get("uid", "")
                        dev_rem = dev_info.get("remain")

                        if dev_uid and (not cur_uid or dev_uid == cur_uid):
                            matched_uid = dev_uid
                            acc_obj = (d_now.get("accounts") or {}).get(matched_uid)
                            tpl, live_bal, lat_ms, _ = self._resolve_verified_token(
                                cfg, matched_uid, acc_obj, dev_rem, True
                            )
                            if acc_obj is not None:
                                if tpl is not None:
                                    acc_obj["balance_req"] = tpl
                                    BALANCE_REQ_PATH.write_text(
                                        json.dumps(tpl, ensure_ascii=False, indent=2),
                                        encoding="utf-8",
                                    )
                                elif acc_obj.get("balance_req") and dev_rem is not None:
                                    acc_obj["balance_req"] = None
                                self._acc_save(d_now)
                                self._snap(
                                    progress=dev_info.get("progress"),
                                    remain_sec=dev_rem,
                                    balance=live_bal,
                                    stages=dev_info.get("stages"),
                                    total_done=dev_info.get("total_done"),
                                    total_cap=dev_info.get("total_cap"),
                                    daily_remaining_min=dev_info.get("daily_remaining_min"),
                                    stage_summary=dev_info.get("stage_summary"),
                                    finished=dev_info.get("finished"),
                                    uid_override=matched_uid,
                                )
                                self._sync_state_from_account(self._acc_load())
                            with self._lock:
                                self._state["uid"] = matched_uid
                                if dev_info.get("nick"):
                                    self._state["nick"] = dev_info["nick"]
                                if dev_info.get("stages"):
                                    self._state["stages"] = dev_info["stages"]
                                    self._state["stage_summary"] = dev_info.get("stage_summary", "—")
                                if dev_info.get("total_done") is not None:
                                    self._state["total_done"] = dev_info["total_done"]
                                self._state["total_cap"] = dev_info.get("total_cap", 21)
                                if dev_info.get("daily_remaining_min") is not None:
                                    self._state["daily_remaining_min"] = dev_info["daily_remaining_min"]
                                if dev_rem is not None:
                                    self._state["remain_sec"] = int(dev_rem)
                                    self._state["balance"] = int(dev_rem)
                                    self._state["duration_source"] = "模拟器主页"
                                    self._state["duration_note"] = (
                                        f"已对齐主页与接口 · {lat_ms}ms" if (live_bal is not None and lat_ms)
                                        else (dev_info.get("duration_note") or "已读取设备主页")
                                    )
                                elif live_bal is not None:
                                    self._state["balance"] = int(live_bal)
                                    self._state["duration_source"] = "余额接口"
                                    self._state["duration_note"] = (
                                        f"已对齐设备 · {lat_ms}ms" if lat_ms else "已从抓包同步"
                                    )
                                if dev_info.get("finished"):
                                    self._state["done"] = True
                                    self._state["phase"] = "今日已刷完"
                                self._dirty = True
                            self._evt.set()
                            return

                        # 设备未处于同一账号或未连接时：仅使用当前账号自己的已保存模板
                        tpl = acc.get("balance_req") if cur_uid else None
                        r = self._query_oracle(tpl) if (tpl or not cur_uid) else None
                        if r is not None and r.ok and r.remain is not None:
                            with self._lock:
                                self._state["balance"] = int(r.remain)
                                self._state["duration_source"] = "余额接口"
                                self._state["duration_note"] = f"已同步 · {int(r.latency * 1000)}ms"
                                self._dirty = True
                            self._snap(balance=r.remain)
                        self._evt.set()
                    except Exception as e:
                        _err("bg_probe", e)

                threading.Thread(target=bg_probe, name="init-oracle", daemon=True).start()

            with self._lock:
                st = dict(self._state)
            return {
                "ok": True,
                "status": st,
                "account": acc_info,
                "accounts_count": len(d.get("accounts") or {}),
                "config": cfg_res.get("config", {}),
            }
        except Exception as e:
            _err("get_initial_state", e)
            return {"ok": False, "msg": repr(e)}

    def fetch_account_by_uid(self, uid: str = "") -> dict:
        """按 UID 获取账号初始信息，并结合模拟器主页/余额接口同步真实状态。"""
        try:
            target_uid = re.sub(r"\s+", "", str(uid or ""))
            d = self._acc_load()
            accounts = d.setdefault("accounts", {})
            cfg = self._load_cfg_safe()

            dev_info = self._read_device(timeout=5.0)
            dev_uid = dev_info.get("uid", "")

            if not target_uid:
                if not dev_uid:
                    return {
                        "ok": False,
                        "msg": dev_info.get("err") or "请输入 UID，或打开模拟器停在外星仔主页后再试",
                        "device": dev_info,
                    }
                target_uid = dev_uid

            matched_device = bool(dev_uid and dev_uid == target_uid)
            existing = accounts.get(target_uid)
            remain_sec = dev_info.get("remain") if matched_device else None

            tpl, live_bal, lat_ms, _ = self._resolve_verified_token(
                cfg, target_uid, existing, remain_sec, matched_device
            )

            now = time.time()
            if existing is None:
                existing = {
                    "name": f"账号 {target_uid}",
                    "uid": target_uid,
                    "serial": cfg.adb_serial,
                    "balance_req": tpl,
                    "first_seen": now,
                    "last_seen": now,
                    "days": {},
                }
                accounts[target_uid] = existing
                created_new = True
            else:
                created_new = False
                existing.setdefault("uid", target_uid)
                existing.setdefault("first_seen", now)
                existing["last_seen"] = now
                if tpl is not None:
                    existing["balance_req"] = tpl
                elif matched_device and remain_sec is not None:
                    existing["balance_req"] = None

            if matched_device:
                if dev_info.get("nick"):
                    existing["nick"] = dev_info["nick"]
                existing["serial"] = cfg.adb_serial

            d["current"] = target_uid
            self._acc_save(d)

            if (
                existing.get("serial")
                and not is_auto_serial(existing["serial"])
                and existing["serial"] != cfg.adb_serial
                and Adb._loopback_port_open(existing["serial"])
            ):
                cfg.adb_serial = existing["serial"]
                cfg.save(CONFIG_PATH)
            if existing.get("balance_req"):
                BALANCE_REQ_PATH.write_text(
                    json.dumps(existing["balance_req"], ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            elif matched_device and remain_sec is not None and BALANCE_REQ_PATH.exists():
                r_root = self._query_oracle(None)
                if r_root is not None and r_root.ok and r_root.remain is not None:
                    if abs(int(r_root.remain) - int(remain_sec)) > 180:
                        BALANCE_REQ_PATH.unlink(missing_ok=True)

            stages = dev_info.get("stages") if matched_device else None
            progress = dev_info.get("progress") if matched_device else None
            if matched_device and (live_bal is not None or remain_sec is not None or stages):
                self._snap(
                    progress=progress,
                    remain_sec=remain_sec,
                    balance=live_bal,
                    stages=stages,
                    total_done=dev_info.get("total_done"),
                    total_cap=dev_info.get("total_cap"),
                    daily_remaining_min=dev_info.get("daily_remaining_min"),
                    stage_summary=dev_info.get("stage_summary"),
                    finished=dev_info.get("finished"),
                    uid_override=target_uid,
                )

            d2 = self._acc_load()
            acc_fmt = self._sync_state_from_account(d2)
            with self._lock:
                if matched_device and remain_sec is not None:
                    self._state["remain_sec"] = int(remain_sec)
                    self._state["balance"] = int(remain_sec)
                    self._state["duration_source"] = "模拟器主页"
                    self._state["duration_note"] = (
                        f"已对齐主页与接口 · {lat_ms}ms"
                        if (live_bal is not None and lat_ms)
                        else (dev_info.get("duration_note") or "已读取设备主页")
                    )
                elif live_bal is not None:
                    self._state["balance"] = int(live_bal)
                    self._state["duration_source"] = "余额接口"
                    self._state["duration_note"] = (
                        f"已对齐设备 · {lat_ms}ms"
                        if matched_device
                        else f"云端余额 · {lat_ms}ms"
                    )
                elif acc_fmt and acc_fmt.get("remain_sec") is not None:
                    self._state["remain_sec"] = acc_fmt["remain_sec"]
                    self._state["balance"] = acc_fmt["remain_sec"]
                    self._state["duration_source"] = "本地档案"
                    self._state["duration_note"] = f"上次记录 {acc_fmt.get('updated') or '今日'}"
                elif acc_fmt and acc_fmt.get("balance") is not None and not matched_device:
                    self._state["balance"] = acc_fmt["balance"]
                    self._state["duration_source"] = "本地档案"
                    self._state["duration_note"] = f"上次记录 {acc_fmt.get('updated') or '今日'}"
                else:
                    self._state["balance"] = None
                    self._state["remain_sec"] = None
                    self._state["duration_source"] = "未获取"
                    self._state["duration_note"] = (
                        dev_info.get("duration_note")
                        or ("请先在模拟器登录该 UID 并停在主页" if not matched_device else "主页暂未显示时长")
                    )
                st_copy = dict(self._state)
            self._push()

            if matched_device and live_bal is not None:
                source = "device+oracle"
                msg = f"已同步 UID {target_uid}（主页 {dev_info.get('stage_summary', '—')} · {ui_mod.format_hms(remain_sec)}）"
            elif matched_device:
                source = "device"
                msg = f"已读取 UID {target_uid} 主页（{dev_info.get('stage_summary', '—')} · {ui_mod.format_hms(remain_sec)}）"
            elif live_bal is not None:
                source = "oracle+archive"
                msg = f"已从档案与余额接口获取 UID {target_uid} 实时时长"
            elif not created_new:
                source = "archive"
                msg = f"已切换至历史档案 UID {target_uid}（设备未登录该账号）"
            else:
                source = "created"
                msg = (
                    f"已登记 UID {target_uid}；当前设备"
                    f"{'登录的是 ' + dev_uid if dev_uid else '未连接'}，请在模拟器登录该号后点「读设备」"
                )

            return {
                "ok": True,
                "uid": target_uid,
                "matched_device": matched_device,
                "device_uid": dev_uid,
                "device_err": dev_info.get("err", ""),
                "source": source,
                "account": acc_fmt,
                "status": st_copy,
                "balance": st_copy.get("balance"),
                "remain_sec": remain_sec,
                "stages": st_copy.get("stages") or [],
                "msg": msg,
            }
        except Exception as e:
            _err("fetch_account_by_uid", e)
            return {"ok": False, "msg": repr(e)}

    def read_device_account(self, name: str = "") -> dict:
        return self.save_account(name=name)

    def save_account(self, name: str = "") -> dict:
        try:
            info = self._read_device(6.0)
            uid = info.get("uid", "")
            if not uid:
                return {
                    "ok": False,
                    "msg": info.get("err") or "读不到 UID（请确认模拟器中游戏停在主页）",
                }

            cfg = self._load_cfg_safe()
            d = self._acc_load()
            accounts = d.setdefault("accounts", {})
            existing = accounts.get(uid) or {}
            remain_sec = info.get("remain")

            tpl, live_bal, lat_ms, _ = self._resolve_verified_token(
                cfg, uid, existing, remain_sec, True
            )

            now = time.time()
            alias = (name or "").strip() or existing.get("name") or (info.get("nick") or "").strip() or f"账号 {uid}"
            merged = {
                **existing,
                "name": alias,
                "uid": uid,
                "serial": cfg.adb_serial,
                "balance_req": tpl,
                "first_seen": existing.get("first_seen", now),
                "last_seen": now,
                "days": existing.get("days") or {},
            }
            if info.get("nick"):
                merged["nick"] = info["nick"]
            accounts[uid] = merged
            d["current"] = uid
            self._acc_save(d)

            if tpl is not None:
                BALANCE_REQ_PATH.write_text(
                    json.dumps(tpl, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

            self._snap(
                progress=info.get("progress"),
                remain_sec=remain_sec,
                balance=live_bal,
                stages=info.get("stages"),
                total_done=info.get("total_done"),
                total_cap=info.get("total_cap"),
                daily_remaining_min=info.get("daily_remaining_min"),
                stage_summary=info.get("stage_summary"),
                finished=info.get("finished"),
                uid_override=uid,
            )

            acc_fmt = self._sync_state_from_account(self._acc_load())
            with self._lock:
                if remain_sec is not None:
                    self._state["remain_sec"] = int(remain_sec)
                    self._state["balance"] = int(remain_sec)
                    self._state["duration_source"] = "模拟器主页"
                    self._state["duration_note"] = (
                        f"已对齐主页与接口 · {lat_ms}ms"
                        if (live_bal is not None and lat_ms)
                        else (info.get("duration_note") or "已读取设备主页")
                    )
                elif live_bal is not None:
                    self._state["balance"] = int(live_bal)
                    self._state["duration_source"] = "余额接口"
                    self._state["duration_note"] = (
                        f"已对齐设备 · {lat_ms}ms" if lat_ms else "已从抓包同步"
                    )
                else:
                    self._state["balance"] = None
                    self._state["remain_sec"] = None
                    self._state["duration_source"] = "未获取"
                    self._state["duration_note"] = info.get("duration_note") or "主页暂未显示时长"
                st_copy = dict(self._state)
            self._push()

            dur_show = ui_mod.format_hms(remain_sec if remain_sec is not None else live_bal)
            stage_txt = info.get("stage_summary") or "—"
            rem_min = info.get("daily_remaining_min")
            rem_part = f" · 可刷余 {rem_min}分" if rem_min is not None else ""
            msg = f"已保存 {alias} · UID {uid} · 进度 {stage_txt}{rem_part} · 时长 {dur_show}"

            return {
                "ok": True,
                "id": uid,
                "uid": uid,
                "name": alias,
                "nick": merged.get("nick", ""),
                "progress": info.get("progress"),
                "stages": info.get("stages") or [],
                "total_done": info.get("total_done"),
                "total_cap": info.get("total_cap", 21),
                "daily_remaining_min": info.get("daily_remaining_min"),
                "stage_summary": stage_txt,
                "remain_sec": remain_sec,
                "balance": st_copy.get("balance"),
                "account": acc_fmt,
                "status": st_copy,
                "msg": msg,
            }
        except Exception as e:
            _err("save_account", e)
            return {"ok": False, "msg": repr(e)}

    def get_accounts(self) -> dict:
        try:
            d = self._acc_load()
            cur = d.get("current", "")
            lst = [
                self._format_account(k, v)
                for k, v in (d.get("accounts") or {}).items()
            ]
            lst.sort(key=lambda x: (0 if x["id"] == cur else 1, x["id"]))
            return {
                "ok": True,
                "current": cur,
                "accounts": lst,
                "uid": (d.get("accounts") or {}).get(cur, {}).get("uid", ""),
            }
        except Exception as e:
            _err("get_accounts", e)
            return {"ok": False, "msg": repr(e), "current": "", "accounts": [], "uid": ""}

    def account_info(self) -> dict:
        try:
            d = self._acc_load()
            cur = d.get("current", "")
            acc = (d.get("accounts") or {}).get(cur)
            if not acc:
                return {"ok": True, "uid": "", "name": "", "rounds": 0, "done": False}
            info = self._format_account(cur, acc)
            return {
                "ok": True,
                "today": self._today(),
                "days": info["has_days"],
                "rounds": info["today_rounds"],
                **info,
            }
        except Exception as e:
            _err("account_info", e)
            return {"ok": False, "msg": repr(e)}

    def switch_account(self, acc_id: str) -> dict:
        try:
            d = self._acc_load()
            acc = (d.get("accounts") or {}).get(acc_id)
            if not acc:
                return {"ok": False, "msg": "账号不存在"}
            cfg = self._load_cfg_safe()
            acc_ser = acc.get("serial") or ""
            if (
                acc_ser
                and not is_auto_serial(acc_ser)
                and acc_ser != cfg.adb_serial
                and Adb._loopback_port_open(acc_ser)
            ):
                cfg.adb_serial = acc_ser
                cfg.save(CONFIG_PATH)
                with self._lock:
                    self._state["serial"] = acc_ser
                    self._dirty = True
            if acc.get("balance_req"):
                BALANCE_REQ_PATH.write_text(
                    json.dumps(acc["balance_req"], ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            else:
                BALANCE_REQ_PATH.unlink(missing_ok=True)
            d["current"] = acc_id
            self._acc_save(d)

            oracle_res = self._query_oracle(acc.get("balance_req")) if acc.get("balance_req") else None
            if oracle_res and oracle_res.ok and oracle_res.remain is not None:
                self._snap(balance=oracle_res.remain, uid_override=acc_id)

            acc_fmt = self._sync_state_from_account(self._acc_load())
            with self._lock:
                if oracle_res and oracle_res.ok and oracle_res.remain is not None:
                    self._state["balance"] = int(oracle_res.remain)
                    self._state["duration_source"] = "余额接口"
                    self._state["duration_note"] = f"已同步 · {int(oracle_res.latency * 1000)}ms"
                elif acc_fmt and acc_fmt.get("remain_sec") is not None:
                    self._state["remain_sec"] = acc_fmt["remain_sec"]
                    self._state["balance"] = acc_fmt["remain_sec"]
                    self._state["duration_source"] = "本地档案"
                elif acc_fmt and acc_fmt.get("balance") is not None:
                    self._state["balance"] = acc_fmt["balance"]
                    self._state["duration_source"] = "本地档案"
                else:
                    self._state["balance"] = None
                    self._state["remain_sec"] = None
                    self._state["duration_source"] = "未获取"
                    self._state["duration_note"] = "无余额令牌，请读设备"
            self._push()
            return {
                "ok": True,
                "id": acc_id,
                "name": acc.get("name", ""),
                "uid": acc.get("uid", acc_id),
                "account": acc_fmt,
                "balance": self._state.get("balance"),
            }
        except Exception as e:
            _err("switch_account", e)
            return {"ok": False, "msg": repr(e)}

    def rename_account(self, acc_id: str, name: str = "") -> dict:
        try:
            d = self._acc_load()
            acc = (d.get("accounts") or {}).get(acc_id)
            if not acc:
                return {"ok": False, "msg": "账号不存在"}
            clean = (name or "").strip()
            acc["name"] = clean or acc.get("name") or f"账号 {acc_id}"
            self._acc_save(d)
            if d.get("current") == acc_id:
                with self._lock:
                    self._state["account_name"] = acc["name"]
                self._push()
            return {"ok": True, "name": acc["name"]}
        except Exception as e:
            _err("rename_account", e)
            return {"ok": False, "msg": repr(e)}

    def delete_account(self, acc_id: str) -> dict:
        try:
            d = self._acc_load()
            accs = d.get("accounts") or {}
            if acc_id not in accs:
                return {"ok": False, "msg": "账号不存在"}
            accs.pop(acc_id, None)
            if d.get("current") == acc_id:
                d["current"] = next(iter(accs), "")
            self._acc_save(d)
            self._sync_state_from_account(d)
            self._push()
            return {"ok": True, "current": d.get("current", "")}
        except Exception as e:
            _err("delete_account", e)
            return {"ok": False, "msg": repr(e)}

    def refresh_balance(self) -> dict:
        try:
            cfg = self._load_cfg_safe()
            d = self._acc_load()
            cur_uid = d.get("current", "")
            acc = (d.get("accounts") or {}).get(cur_uid) or {}
            tpl = acc.get("balance_req")

            dev_info = self._read_device(timeout=4.5)
            dev_uid = dev_info.get("uid", "")
            dev_rem = dev_info.get("remain")
            matched = bool(dev_uid and (not cur_uid or dev_uid == cur_uid))

            if cur_uid and not tpl:
                tpl, live_bal, lat_ms, _ = self._resolve_verified_token(
                    cfg, cur_uid, acc, dev_rem, matched
                )
                if tpl is not None and live_bal is not None:
                    acc["balance_req"] = tpl
                    self._acc_save(d)
                    BALANCE_REQ_PATH.write_text(
                        json.dumps(tpl, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    val = int(dev_rem if (matched and dev_rem is not None) else live_bal)
                    with self._lock:
                        self._state["balance"] = val
                        if matched and dev_rem is not None:
                            self._state["remain_sec"] = int(dev_rem)
                            self._state["duration_source"] = "模拟器主页"
                        else:
                            self._state["duration_source"] = "余额接口"
                        if matched and dev_info.get("stages"):
                            self._state["stages"] = dev_info["stages"]
                            self._state["total_done"] = dev_info.get("total_done")
                            self._state["daily_remaining_min"] = dev_info.get("daily_remaining_min")
                            self._state["stage_summary"] = dev_info.get("stage_summary", "—")
                        self._state["duration_note"] = (
                            f"已刷新 · {lat_ms}ms" if lat_ms else "已从抓包匹配"
                        )
                        self._dirty = True
                    self._evt.set()
                    self._snap(
                        progress=dev_info.get("progress") if matched else None,
                        balance=live_bal,
                        remain_sec=dev_rem if matched else None,
                        stages=dev_info.get("stages") if matched else None,
                        total_done=dev_info.get("total_done") if matched else None,
                        total_cap=dev_info.get("total_cap") if matched else None,
                        daily_remaining_min=dev_info.get("daily_remaining_min") if matched else None,
                        stage_summary=dev_info.get("stage_summary") if matched else None,
                        finished=dev_info.get("finished") if matched else None,
                    )
                    self._emit_log(f"[{time.strftime('%H:%M:%S')}] ↻ 余额 {val}s")
                    return {"ok": True, "balance": val, "latency_ms": lat_ms}
                if matched and dev_rem is not None:
                    val = int(dev_rem)
                    with self._lock:
                        self._state["remain_sec"] = val
                        self._state["balance"] = val
                        self._state["duration_source"] = "模拟器主页"
                        self._state["duration_note"] = "已读取主页时长（无独立令牌）"
                        if dev_info.get("stages"):
                            self._state["stages"] = dev_info["stages"]
                            self._state["total_done"] = dev_info.get("total_done")
                            self._state["daily_remaining_min"] = dev_info.get("daily_remaining_min")
                            self._state["stage_summary"] = dev_info.get("stage_summary", "—")
                        self._dirty = True
                    self._evt.set()
                    self._snap(
                        progress=dev_info.get("progress"),
                        remain_sec=val,
                        stages=dev_info.get("stages"),
                        total_done=dev_info.get("total_done"),
                        total_cap=dev_info.get("total_cap"),
                        daily_remaining_min=dev_info.get("daily_remaining_min"),
                        stage_summary=dev_info.get("stage_summary"),
                        finished=dev_info.get("finished"),
                    )
                    self._emit_log(f"[{time.strftime('%H:%M:%S')}] ↻ 余额 {val}s")
                    return {"ok": True, "balance": val, "latency_ms": 0}
                return {"ok": False, "error": "当前账号暂无余额令牌，请回主页后点「读设备」或「刷新令牌」"}

            r = self._query_oracle(tpl) if tpl else self._query_oracle(None)
            if r is None or not r.ok or r.remain is None:
                if matched and dev_rem is not None:
                    val = int(dev_rem)
                    with self._lock:
                        self._state["remain_sec"] = val
                        self._state["balance"] = val
                        self._state["duration_source"] = "模拟器主页"
                        self._state["duration_note"] = "已读取设备主页时长"
                        if dev_info.get("stages"):
                            self._state["stages"] = dev_info["stages"]
                            self._state["total_done"] = dev_info.get("total_done")
                            self._state["daily_remaining_min"] = dev_info.get("daily_remaining_min")
                            self._state["stage_summary"] = dev_info.get("stage_summary", "—")
                        self._dirty = True
                    self._evt.set()
                    self._snap(
                        progress=dev_info.get("progress"),
                        remain_sec=val,
                        stages=dev_info.get("stages"),
                        total_done=dev_info.get("total_done"),
                        total_cap=dev_info.get("total_cap"),
                        daily_remaining_min=dev_info.get("daily_remaining_min"),
                        stage_summary=dev_info.get("stage_summary"),
                        finished=dev_info.get("finished"),
                    )
                    self._emit_log(f"[{time.strftime('%H:%M:%S')}] ↻ 余额 {val}s")
                    return {"ok": True, "balance": val, "latency_ms": 0}
                err_msg = (r.error if r is not None else "缺少 balance_req.json 余额模板") or "查询失败"
                return {"ok": False, "error": err_msg}

            val = int(dev_rem if (matched and dev_rem is not None) else r.remain)
            with self._lock:
                self._state["balance"] = val
                if matched and dev_rem is not None:
                    self._state["remain_sec"] = int(dev_rem)
                    self._state["duration_source"] = "模拟器主页"
                else:
                    self._state["duration_source"] = "余额接口"
                if matched and dev_info.get("stages"):
                    self._state["stages"] = dev_info["stages"]
                    self._state["total_done"] = dev_info.get("total_done")
                    self._state["daily_remaining_min"] = dev_info.get("daily_remaining_min")
                    self._state["stage_summary"] = dev_info.get("stage_summary", "—")
                self._state["duration_note"] = f"已刷新 · {int(r.latency * 1000)}ms"
                self._dirty = True
            self._evt.set()
            self._snap(
                progress=dev_info.get("progress") if matched else None,
                balance=r.remain,
                remain_sec=dev_rem if matched else None,
                stages=dev_info.get("stages") if matched else None,
                total_done=dev_info.get("total_done") if matched else None,
                total_cap=dev_info.get("total_cap") if matched else None,
                daily_remaining_min=dev_info.get("daily_remaining_min") if matched else None,
                stage_summary=dev_info.get("stage_summary") if matched else None,
                finished=dev_info.get("finished") if matched else None,
            )
            self._emit_log(f"[{time.strftime('%H:%M:%S')}] ↻ 余额 {val}s")
            return {
                "ok": True,
                "balance": val,
                "latency_ms": int(r.latency * 1000),
            }
        except Exception as e:
            _err("refresh_balance", e)
            return {"ok": False, "error": repr(e)}

    def proxy_status(self) -> dict:
        try:
            cfg = self._load_cfg_safe()
            st = get_proxy_status(cfg, ROOT, managed_proc=self._capture._proc, managed=self._capture)
            self._apply_proxy_state(st)
            self._push()
            return {"ok": True, "status": st}
        except Exception as e:
            _err("proxy_status", e)
            return {"ok": False, "msg": repr(e)}

    def fix_proxy(self) -> dict:
        try:
            cfg = self._load_cfg_safe()
            res = self._capture.disable(cfg, ROOT)
            if res.get("status"):
                self._apply_proxy_state(res["status"])
                self._push()
            _trim_process_memory()
            return res
        except Exception as e:
            _err("fix_proxy", e)
            return {"ok": False, "msg": repr(e)}

    def toggle_capture(self, enable=None) -> dict:
        try:
            cfg = self._load_cfg_safe()
            if enable is None:
                cur = get_proxy_status(cfg, ROOT, managed_proc=self._capture._proc, managed=self._capture)
                enable = cur.get("mode") != "capture_ok"
            if enable:
                res = self._capture.enable(cfg, ROOT)
            else:
                res = self._capture.disable(cfg, ROOT)
            if res.get("status"):
                self._apply_proxy_state(res["status"])
                self._push()
            _trim_process_memory()
            return res
        except Exception as e:
            _err("toggle_capture", e)
            return {"ok": False, "msg": repr(e)}

    def refresh_account_token(self) -> dict:
        """读取当前模拟器账号并从抓包自动捕获/更新该账号的余额令牌。"""
        started_temp = False
        try:
            cfg = self._load_cfg_safe()
            dev_info = self._read_device(timeout=5.0)
            uid = dev_info.get("uid", "")
            dev_rem = dev_info.get("remain")
            if not uid:
                return {
                    "ok": False,
                    "msg": dev_info.get("err") or "未读到模拟器当前 UID，请先停在外星仔主页",
                }

            flows_path = discover_active_flows_path(ROOT, getattr(cfg, "mitm_flows", ""))
            tpl, live_rem = (
                extract_balance_template_from_flows(flows_path, expected_remain=dev_rem)
                if flows_path is not None and dev_rem is not None
                else (None, None)
            )

            if tpl is None:
                cur_pst = get_proxy_status(cfg, ROOT, managed_proc=self._capture._proc, managed=self._capture)
                if cur_pst.get("mode") != "capture_ok":
                    en = self._capture.enable(cfg, ROOT)
                    if not en.get("ok"):
                        return {"ok": False, "msg": en.get("msg") or "开启抓包失败"}
                    started_temp = True
                adb = Adb(cfg.adb_path, cfg.adb_serial)
                discovered = adb.ensure_server(getattr(cfg, "adb_serials", None))
                if discovered:
                    cfg.adb_serial = discovered
                adb.shell("am", "force-stop", cfg.app_package, timeout=15)
                time.sleep(1.0)
                launch_act = getattr(cfg, "launch_activity", "") or cfg.main_activity
                try:
                    adb.shell("am", "start", "-n", launch_act, timeout=15)
                except Exception:
                    adb.shell("am", "start", "-n", cfg.main_activity, timeout=15)

                deadline = time.time() + 18.0
                while time.time() < deadline:
                    time.sleep(1.2)
                    flows_path = discover_active_flows_path(ROOT, getattr(cfg, "mitm_flows", ""))
                    if flows_path is not None:
                        tpl, live_rem = extract_balance_template_from_flows(
                            flows_path, expected_remain=dev_rem
                        )
                        if tpl is not None:
                            break

            if tpl is None:
                return {"ok": False, "msg": "未能抓到该账号的余额接口请求，请确认模拟器网络与证书正常"}

            d = self._acc_load()
            accounts = d.setdefault("accounts", {})
            acc = accounts.setdefault(
                uid,
                {
                    "name": (dev_info.get("nick") or "").strip() or f"账号 {uid}",
                    "uid": uid,
                    "serial": cfg.adb_serial,
                    "first_seen": time.time(),
                    "days": {},
                },
            )
            acc["balance_req"] = tpl
            acc["last_seen"] = time.time()
            if dev_info.get("nick"):
                acc["nick"] = dev_info["nick"]
            d["current"] = uid
            self._acc_save(d)
            BALANCE_REQ_PATH.write_text(
                json.dumps(tpl, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self._snap(
                progress=dev_info.get("progress"),
                balance=live_rem,
                remain_sec=dev_rem,
                stages=dev_info.get("stages"),
                total_done=dev_info.get("total_done"),
                total_cap=dev_info.get("total_cap"),
                daily_remaining_min=dev_info.get("daily_remaining_min"),
                stage_summary=dev_info.get("stage_summary"),
                finished=dev_info.get("finished"),
                uid_override=uid,
            )
            acc_fmt = self._sync_state_from_account(self._acc_load())
            with self._lock:
                self._state["balance"] = int(dev_rem if dev_rem is not None else live_rem)
                if dev_rem is not None:
                    self._state["remain_sec"] = int(dev_rem)
                    self._state["duration_source"] = "模拟器主页"
                else:
                    self._state["duration_source"] = "余额接口"
                self._state["duration_note"] = "已刷新账号令牌"
            self._push()
            return {
                "ok": True,
                "uid": uid,
                "balance": int(live_rem),
                "account": acc_fmt,
                "msg": f"已更新 UID {uid} 的余额令牌",
            }
        except Exception as e:
            _err("refresh_account_token", e)
            return {"ok": False, "msg": repr(e)}
        finally:
            if started_temp:
                try:
                    cfg2 = self._load_cfg_safe()
                    res = self._capture.disable(cfg2, ROOT)
                    if res.get("status"):
                        self._apply_proxy_state(res["status"])
                        self._push()
                except Exception:
                    pass

    def _on_token_captured(self, uid: str, tpl: dict, live_rem: int) -> None:
        """Runner 自动抓包捕获新账号余额模板后，同步落盘到 accounts.json 与界面状态。"""
        try:
            d = self._acc_load()
            target_uid = uid or d.get("current", "")
            if not target_uid:
                return
            accounts = d.setdefault("accounts", {})
            now = time.time()
            acc = accounts.setdefault(
                target_uid,
                {
                    "name": f"账号 {target_uid}",
                    "uid": target_uid,
                    "serial": self._state.get("serial", ""),
                    "first_seen": now,
                    "days": {},
                },
            )
            acc["balance_req"] = tpl
            acc["last_seen"] = now
            d["current"] = target_uid
            self._acc_save(d)
            self._snap(balance=live_rem, uid_override=target_uid)
            with self._lock:
                if self._state.get("remain_sec") is None:
                    self._state["balance"] = int(live_rem)
                    self._state["duration_source"] = "余额接口"
                self._state["duration_note"] = "抓包已自动对齐额度接口"
                self._dirty = True
            self._evt.set()
        except Exception as e:
            _err("on_token_captured", e)

    # ---------------- 刷广告执行控制 ----------------
    def start(self, rounds: int = 40) -> dict:
        if self._thread is not None and self._thread.is_alive():
            return {"ok": False, "msg": "任务已在运行中"}
        try:
            cfg = self._load_cfg_safe()
            if is_auto_serial(cfg.adb_serial):
                st_ser = self._state.get("serial") or ""
                if not is_auto_serial(st_ser):
                    cfg.adb_serial = st_ser
            target = max(1, int(rounds))
            cfg.policy.rounds = target
            log = Log(LOGS_DIR, verbose=True)
            log.sink = self._emit_log
            self._log_obj = log
            self._stop = threading.Event()
            self._runner = Runner(
                cfg,
                log,
                self._stop,
                on_page_update=self._on_page_update,
                on_round_done=self._on_round_done,
                capture=self._capture,
                on_token_captured=self._on_token_captured,
            )
        except Exception as e:
            _err("start", e)
            return {"ok": False, "msg": repr(e)}

        with self._lock:
            self._state.update(
                {
                    "running": True,
                    "phase": "正在连接设备",
                    "ok": 0,
                    "fail": 0,
                    "round": 0,
                    "target_rounds": target,
                    "gained": 0,
                    "cap": 0,
                    "bal": 0,
                    "done": False,
                    "started_at": time.time(),
                }
            )
            self._dirty = True
        self._evt.set()

        def run():
            try:
                if not self._runner.start():
                    with self._lock:
                        self._state["phase"] = "设备连接失败"
                    self._emit_log(f"[{time.strftime('%H:%M:%S')}] ✗ 设备连接失败，请确认 MuMu 模拟器与 ADB 已就绪")
                    return
                try:
                    self._apply_proxy_state(
                        get_proxy_status(cfg, ROOT, managed_proc=self._capture._proc, managed=self._capture)
                    )
                except Exception:
                    pass
                with self._lock:
                    if cfg.adb_serial and not is_auto_serial(cfg.adb_serial):
                        self._state["serial"] = cfg.adb_serial
                    self._state["phase"] = "执行中"
                    self._dirty = True
                self._evt.set()
                self._status_stop.clear()
                self._status_thread = threading.Thread(target=self._status_loop, daemon=True)
                self._status_thread.start()
                summary = self._runner.run(cfg.policy.rounds) or {}
                stop_reason = summary.get("stop_reason", "")
                with self._lock:
                    if self._state.get("done") or stop_reason == "finished":
                        self._state["phase"] = "今日已刷完"
                    elif self._stop.is_set() or stop_reason == "stopped":
                        self._state["phase"] = "空闲"
                    elif stop_reason == "load_fail_exhausted":
                        self._state["phase"] = "广告持续无填充，已暂停"
                    elif stop_reason == "no_progress":
                        self._state["phase"] = "连续未到账，已暂停"
                    elif stop_reason == "timeout":
                        self._state["phase"] = "达到时长上限"
                    else:
                        self._state["phase"] = "本轮次已完成"
            except Exception as e:
                _err("runner", e)
                with self._lock:
                    self._state["phase"] = "运行异常"
                self._emit_log(f"[{time.strftime('%H:%M:%S')}] ✗ 运行异常：" + repr(e))
            finally:
                with self._lock:
                    self._state["running"] = False
                    self._dirty = True
                self._evt.set()
                self._status_stop.set()
                try:
                    self._runner.shutdown()
                    self._runner = None
                except Exception:
                    pass
                try:
                    self._apply_proxy_state(
                        get_proxy_status(cfg, ROOT, managed_proc=self._capture._proc, managed=self._capture)
                    )
                    self._push()
                except Exception:
                    pass
                try:
                    if self._log_obj is not None:
                        self._log_obj.close()
                        self._log_obj = None
                except Exception:
                    pass
                try:
                    cleaned = cleanup_run_artifacts(ROOT, cfg, LOGS_DIR)
                    if any(cleaned.values()):
                        self._emit_log(
                            f"[{time.strftime('%H:%M:%S')}] ✓ 已自动清理本次运行日志与抓包缓存"
                        )
                    elif not getattr(cfg.policy, "auto_clean_logs", False) or os.environ.get("ALIEN_KEEP_LOGS") == "1":
                        self._emit_log(
                            f"[{time.strftime('%H:%M:%S')}] ✓ 运行日志已保留至 logs 文件夹（代理已恢复直连，请定期清理旧日志）"
                        )
                except Exception:
                    pass
                _trim_process_memory()
                self._exec("window.App&&App.onDone()")

        self._thread = threading.Thread(target=run, name="runner-worker", daemon=True)
        self._thread.start()
        return {"ok": True, "target_rounds": target}

    def stop(self) -> dict:
        try:
            was_running = bool(
                (self._thread is not None and self._thread.is_alive())
                or self._state.get("running")
            )
            self._stop.set()
            with self._lock:
                if self._state.get("running"):
                    self._state["phase"] = "正在安全停止"
            if was_running:
                self._emit_log(f"[{time.strftime('%H:%M:%S')}] ■ 已请求停止")
            self._push()
        except Exception:
            pass
        return {"ok": True}

    # ---------------- 预检与配置 ----------------
    def selfcheck(self) -> dict:
        lines: list[str] = []
        checks: list[dict] = []
        overall = True
        try:
            cfg = self._load_cfg_safe()
            pst = heal_dead_proxy(cfg, ROOT, managed=self._capture)
            self._apply_proxy_state(pst)
            adb = Adb(cfg.adb_path, cfg.adb_serial)
            discovered = adb.ensure_server(getattr(cfg, "adb_serials", None))
            if discovered and discovered != cfg.adb_serial:
                cfg.adb_serial = discovered
                with self._lock:
                    self._state["serial"] = discovered
                    self._dirty = True
            dev = Device(cfg, _MemLog())
            page_remain = None
            dev_uid = ""
            page = None
            if dev.connect():
                lines.append("✓ ADB 连接正常")
                checks.append({"key": "adb", "label": "ADB 连接", "ok": True, "detail": cfg.adb_serial})
                st = dev.screen_state(use_cache=False)
                on_main = st == "MAIN"
                lines.append(f"  前台状态: {st}")
                checks.append(
                    {
                        "key": "screen",
                        "label": "前台页面",
                        "ok": on_main,
                        "detail": "位于外星仔主页" if on_main else f"当前状态 {st}",
                    }
                )
                nodes = dev.dump(retry=0) or []
                page = ui_mod.parse_main_page(nodes, cfg)
                if page and (on_main or page.uid):
                    dev_uid = page.uid
                    page_remain = page.remain_sec
                    detail = (
                        f"{page.stage_summary()} · 时长 {ui_mod.format_hms(page.remain_sec)}"
                        f" · 按钮{'可点' if page.target else '不可点'}"
                    )
                    lines.append("✓ 主页解析: " + detail)
                    checks.append({"key": "page", "label": "主页控件", "ok": True, "detail": detail})
                    self._on_page_update(page)
                else:
                    lines.append("✗ 主页控件解析失败")
                    checks.append({"key": "page", "label": "主页控件", "ok": False, "detail": "未能解析节点"})
                    overall = False
            else:
                lines.append("✗ ADB 连接失败")
                checks.append({"key": "adb", "label": "ADB 连接", "ok": False, "detail": f"无法连接 {cfg.adb_serial}"})
                checks.append({"key": "screen", "label": "前台页面", "ok": False, "detail": "设备离线"})
                checks.append({"key": "page", "label": "主页控件", "ok": False, "detail": "设备离线"})
                overall = False

            d = self._acc_load()
            cur_uid = dev_uid or d.get("current", "")
            acc = (d.get("accounts") or {}).get(cur_uid)
            tpl, live_bal, lat_ms, _ = self._resolve_verified_token(
                cfg, cur_uid, acc, page_remain, bool(dev_uid)
            )
            if tpl is not None and live_bal is not None:
                detail = f"{live_bal}s ({lat_ms}ms)" if lat_ms else f"{live_bal}s (抓包已对齐)"
                lines.append("✓ 余额预言机: " + detail)
                checks.append({"key": "oracle", "label": "余额接口", "ok": True, "detail": detail})
                if acc is not None:
                    acc["balance_req"] = tpl
                    self._acc_save(d)
                BALANCE_REQ_PATH.write_text(
                    json.dumps(tpl, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                with self._lock:
                    if page_remain is None:
                        self._state["balance"] = int(live_bal)
                        self._state["duration_source"] = "余额接口"
            else:
                o = BalanceOracle(_MemLog(), template_path=BALANCE_REQ_PATH)
                try:
                    loaded_tpl = o.load_template()
                    r = o.query() if loaded_tpl else None
                finally:
                    o.close()
                if loaded_tpl and r is not None:
                    if r.ok and r.remain is not None:
                        if page_remain is not None and abs(int(r.remain) - int(page_remain)) > 180:
                            lines.append(
                                f"✗ 余额模板({r.remain}s)与当前主页({page_remain}s)不匹配（仍可按主页真值运行）"
                            )
                            checks.append({"key": "oracle", "label": "余额接口", "ok": False, "detail": "与当前账号不匹配，请刷新令牌"})
                            overall = False
                        else:
                            detail = f"{r.remain}s ({int(r.latency * 1000)}ms)"
                            lines.append("✓ 余额预言机: " + detail)
                            checks.append({"key": "oracle", "label": "余额接口", "ok": True, "detail": detail})
                            with self._lock:
                                if page_remain is None:
                                    self._state["balance"] = int(r.remain)
                                    self._state["duration_source"] = "余额接口"
                    else:
                        lines.append(f"✗ 余额接口异常: {r.error}（可改用主页时长真值校验运行）")
                        checks.append({"key": "oracle", "label": "余额接口", "ok": False, "detail": r.error or "请求失败"})
                        overall = False
                else:
                    lines.append("· 余额接口未固化（首次启动刷取将自动抓包对齐，不影响运行）")
                    checks.append({"key": "oracle", "label": "余额接口", "ok": True, "detail": "启动后将自动抓包对齐"})
        except Exception as e:
            _err("selfcheck", e)
            lines.append("✗ 预检异常: " + repr(e))
            checks.append({"key": "error", "label": "系统异常", "ok": False, "detail": repr(e)})
            overall = False

        summary = "预检 通过" if overall else "预检 未通过"
        lines.append(f"=== {summary} ===")
        ts = time.strftime("%H:%M:%S")
        for ln in lines:
            self._emit_log(f"[{ts}] {ln}")
        with self._lock:
            self._state["precheck_ok"] = overall
            self._state["precheck_summary"] = "通过" if overall else "需检查"
        self._push()
        return {"ok": overall, "checks": checks, "lines": lines, "summary": summary}

    def get_config(self) -> dict:
        try:
            cfg = self._load_cfg_safe()
            return {
                "ok": True,
                "config": {
                    "adb_path": cfg.adb_path,
                    "adb_serial": cfg.adb_serial,
                    "adb_serials": list(getattr(cfg, "adb_serials", None) or []),
                    "rounds": int(cfg.policy.rounds),
                    "max_total_minutes": int(cfg.policy.max_total_minutes),
                    "instant_exit": bool(cfg.policy.instant_exit),
                    "rate_limit_opt": bool(getattr(cfg.policy, "rate_limit_opt", False)),
                    "auto_clean_logs": bool(getattr(cfg.policy, "auto_clean_logs", False)),
                },
            }
        except Exception as e:
            _err("get_config", e)
            return {"ok": False, "msg": repr(e), "config": {}}

    def save_config(self, patch: dict | None = None) -> dict:
        try:
            patch = patch or {}
            cfg = self._load_cfg_safe()
            if "adb_serial" in patch:
                norm_ser = normalize_serial(str(patch["adb_serial"]))
                cfg.adb_serial = norm_ser
                if not is_auto_serial(norm_ser):
                    serials = [
                        normalize_serial(s)
                        for s in (getattr(cfg, "adb_serials", None) or [])
                        if not is_auto_serial(s)
                    ]
                    if norm_ser not in serials:
                        serials.append(norm_ser)
                    cfg.adb_serials = serials
            if "adb_path" in patch and str(patch["adb_path"]).strip():
                cfg.adb_path = str(patch["adb_path"]).strip()
            if "rounds" in patch:
                cfg.policy.rounds = max(1, min(200, int(patch["rounds"])))
            if "max_total_minutes" in patch:
                cfg.policy.max_total_minutes = max(5, min(240, int(patch["max_total_minutes"])))
            if "instant_exit" in patch:
                cfg.policy.instant_exit = bool(patch["instant_exit"])
            if "rate_limit_opt" in patch:
                cfg.policy.rate_limit_opt = bool(patch["rate_limit_opt"])
            if "auto_clean_logs" in patch:
                cfg.policy.auto_clean_logs = bool(patch["auto_clean_logs"])
            errs = cfg.validate()
            if errs:
                return {"ok": False, "msg": "；".join(errs)}
            cfg.save(CONFIG_PATH)
            with self._lock:
                self._state["serial"] = cfg.adb_serial
                self._state["rate_limit_opt"] = bool(cfg.policy.rate_limit_opt)
                if not self._state["running"]:
                    self._state["target_rounds"] = cfg.policy.rounds
            if "rate_limit_opt" in patch and self._runner is not None and self._thread is not None and self._thread.is_alive():
                try:
                    self._runner.set_rate_limit_opt(cfg.policy.rate_limit_opt)
                    self._emit_log(
                        f"[{time.strftime('%H:%M:%S')}] ↻ 防频繁优化已{'开启' if cfg.policy.rate_limit_opt else '关闭'}"
                    )
                except Exception:
                    pass
            self._push()
            return {"ok": True, "config": self.get_config()["config"], "msg": "配置已保存"}
        except Exception as e:
            _err("save_config", e)
            return {"ok": False, "msg": repr(e)}

    def list_devices(self) -> dict:
        """四层自动发现本机全部 MuMu 多开实例、已连 ADB 设备与用户自定义端口。"""
        try:
            cfg = self._load_cfg_safe()
            serials = [
                normalize_serial(s)
                for s in (getattr(cfg, "adb_serials", None) or [])
                if not is_auto_serial(s)
            ]
            active_hint = cfg.adb_serial
            if is_auto_serial(active_hint):
                st_ser = self._state.get("serial") or ""
                if not is_auto_serial(st_ser):
                    active_hint = st_ser
            adb = Adb(cfg.adb_path, active_hint)
            items = adb.probe_devices(serials, preferred_package=cfg.app_package)
            rec = adb.recommend_serial(
                items,
                current_serial=active_hint,
                configured_serials=serials,
                preferred_package=cfg.app_package,
            )
            current = rec or ("" if is_auto_serial(active_hint) else active_hint)
            if current and current != self._state.get("serial"):
                with self._lock:
                    self._state["serial"] = current
                    self._dirty = True
                self._evt.set()
            return {
                "ok": True,
                "current": current or "auto",
                "configured": cfg.adb_serial,
                "online_count": sum(1 for x in items if x.get("online")),
                "devices": items,
            }
        except Exception as e:
            _err("list_devices", e)
            return {
                "ok": False,
                "msg": repr(e),
                "current": self._state.get("serial") or "auto",
                "configured": "auto",
                "online_count": 0,
                "devices": [],
            }

    def switch_device(self, serial: str) -> dict:
        """切换当前控制的模拟器端口（支持具体端口/序列号或 'auto' 自动发现），并立即刷新状态。"""
        try:
            if self._state.get("running") or (self._thread is not None and self._thread.is_alive()):
                return {"ok": False, "msg": "任务运行中暂不可切换模拟器端口，请先停止"}
            target = normalize_serial(serial)
            cfg = self._load_cfg_safe()
            serials = [
                normalize_serial(s)
                for s in (getattr(cfg, "adb_serials", None) or [])
                if not is_auto_serial(s)
            ]
            if is_auto_serial(target):
                cfg.adb_serial = "auto"
                cfg.save(CONFIG_PATH)
                adb = Adb(cfg.adb_path, "auto")
                items = adb.probe_devices(serials, preferred_package=cfg.app_package)
                resolved = adb.recommend_serial(
                    items,
                    current_serial="auto",
                    configured_serials=serials,
                    preferred_package=cfg.app_package,
                )
                active = resolved or "auto"
                if resolved:
                    cfg.adb_serial = resolved
                with self._lock:
                    self._state["serial"] = active
                    self._dirty = True
                pst = heal_dead_proxy(cfg, ROOT, managed=self._capture)
                self._apply_proxy_state(pst)
                self._push()
                cur_item = next((x for x in items if x["serial"] == resolved), None)
                online = bool(cur_item and cur_item.get("online"))
                ver = f" · Android {cur_item['android']}" if (cur_item and cur_item.get("android")) else ""
                name = f"{cur_item['label']} " if (cur_item and cur_item.get("label")) else ""
                msg = (
                    f"已自动连接 {name}({resolved}{ver})"
                    if online
                    else "已切回自动识别模式（当前未检测到在线模拟器）"
                )
                return {
                    "ok": True,
                    "serial": active,
                    "configured": "auto",
                    "online": online,
                    "devices": items,
                    "status": dict(self._state),
                    "msg": msg,
                }

            cfg.adb_serial = target
            if target not in serials:
                serials.append(target)
            cfg.adb_serials = serials
            cfg.save(CONFIG_PATH)
            with self._lock:
                self._state["serial"] = target
                self._dirty = True
            pst = heal_dead_proxy(cfg, ROOT, managed=self._capture)
            self._apply_proxy_state(pst)
            self._push()
            adb = Adb(cfg.adb_path, target)
            items = adb.probe_devices(serials, preferred_package=cfg.app_package)
            cur_item = next((x for x in items if x["serial"] == target), None)
            online = bool(cur_item and cur_item.get("online"))
            ver = f" · Android {cur_item['android']}" if (cur_item and cur_item.get("android")) else ""
            name = f"{cur_item['label']} " if (cur_item and cur_item.get("label")) else ""
            msg = (
                f"已切换至 {name}({target}{ver})"
                if online
                else f"已切换端口至 {target}（当前未检测到该模拟器在线）"
            )
            return {
                "ok": True,
                "serial": target,
                "configured": target,
                "online": online,
                "devices": items,
                "status": dict(self._state),
                "msg": msg,
            }
        except Exception as e:
            _err("switch_device", e)
            return {"ok": False, "msg": repr(e)}

    def get_logs_info(self) -> dict:
        try:
            cfg = self._load_cfg_safe()
            info = get_logs_summary(ROOT, cfg, LOGS_DIR)
            info["ok"] = True
            info["auto_clean_logs"] = bool(getattr(cfg.policy, "auto_clean_logs", False))
            return info
        except Exception as e:
            _err("get_logs_info", e)
            return {"ok": False, "msg": repr(e), "dir": str(LOGS_DIR), "files": 0, "bytes": 0}

    def open_logs_dir(self) -> dict:
        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(LOGS_DIR))
            return {"ok": True, "dir": str(LOGS_DIR), "msg": "已打开 logs 日志文件夹"}
        except Exception as e:
            _err("open_logs_dir", e)
            return {"ok": False, "msg": repr(e)}

    def clean_logs_disk(self) -> dict:
        try:
            if self._state.get("running") or (self._thread is not None and self._thread.is_alive()):
                return {"ok": False, "msg": "任务运行中暂不可清理磁盘日志，请先停止"}
            cfg = self._load_cfg_safe()
            cleaned = cleanup_run_artifacts(ROOT, cfg, LOGS_DIR, force=True)
            total = int(cleaned.get("logs", 0)) + int(cleaned.get("flows", 0)) + int(cleaned.get("shots", 0))
            info = get_logs_summary(ROOT, cfg, LOGS_DIR)
            msg = (
                f"已清理 {total} 个日志文件与快照"
                if total > 0
                else "logs 目录暂无可清理的运行日志"
            )
            return {"ok": True, "cleaned": cleaned, "total": total, "info": info, "msg": msg}
        except Exception as e:
            _err("clean_logs_disk", e)
            return {"ok": False, "msg": repr(e)}


def _run_frozen_self_verify(report_path: Path) -> int:
    """冻结 EXE 实机抓包与自动清理全链路自检入口（无 GUI 弹窗，供发布验收）。"""
    report: dict = {
        "frozen": FROZEN,
        "root": str(ROOT),
        "all_ok": False,
        "error": "",
    }
    cap = ManagedCapture()
    cfg = None
    try:
        cfg = load_config(CONFIG_PATH)
        report["adb_path"] = cfg.adb_path
        report["adb_path_ok"] = bool(cfg.adb_path and Path(cfg.adb_path).is_file())
        report["adb_serial"] = cfg.adb_serial
        try:
            from alienbooster.config import resolve_mumu_manager_path

            report["mumu_manager_path"] = resolve_mumu_manager_path(cfg.adb_path)
            report["discovered_devices"] = Adb(cfg.adb_path, cfg.adb_serial).probe_devices(
                getattr(cfg, "adb_serials", None)
            )
        except Exception as _de:
            report["discovered_devices_err"] = repr(_de)

        log = _MemLog()
        en = cap.enable(cfg, ROOT, log=log, port=8080)
        report["enable_ok"] = bool(en.get("ok"))
        report["enable_msg"] = en.get("msg", "")
        report["capture_port"] = int(en.get("port") or 8080)
        report["allow_hosts"] = list(en.get("allow_hosts") or [])
        report["adb_serial_after"] = cfg.adb_serial

        ca_pem = get_per_pc_confdir() / "mitmproxy-ca-cert.pem"
        report["per_pc_ca_path"] = str(ca_pem)
        report["per_pc_ca_exists"] = ca_pem.exists()

        pre_st = get_proxy_status(cfg, ROOT, managed=cap)
        report["android_proxy_on"] = pre_st.get("android_proxy", "")

        https_hits = 0
        tls_fails = 0
        if report["enable_ok"]:
            adb = Adb(cfg.adb_path, cfg.adb_serial)
            adb.shell("am", "force-stop", cfg.app_package, timeout=15)
            time.sleep(0.8)
            launch_act = getattr(cfg, "launch_activity", "") or cfg.main_activity
            adb.shell("am", "start", "-n", launch_act, timeout=15)

            flows_p = Path(en.get("flows_path") or (LOGS_DIR / "flows.jsonl"))
            deadline = time.time() + 12.0
            while time.time() < deadline:
                time.sleep(0.5)
                if not flows_p.exists():
                    continue
                hits = 0
                tfails = 0
                for ln in flows_p.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not ln.strip():
                        continue
                    try:
                        rec = json.loads(ln)
                    except Exception:
                        continue
                    if rec.get("tls_fail"):
                        tfails += 1
                    elif rec.get("status") == 200 and "remain/duration" in (rec.get("path") or ""):
                        hits += 1
                https_hits = hits
                tls_fails = tfails
                if https_hits >= 1:
                    break

        report["https_remain_hits"] = https_hits
        report["tls_fails"] = tls_fails

        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        shots_dir = ROOT / "shots"
        shots_dir.mkdir(parents=True, exist_ok=True)
        (LOGS_DIR / "run_verify_dummy.log").write_text("verify\n", encoding="utf-8")
        (LOGS_DIR / "events_verify_dummy.jsonl").write_text("{}\n", encoding="utf-8")
        (shots_dir / "stuck_verify_dummy.png").write_bytes(b"png")

        # 1) 验证默认策略：关闭代理恢复直连，但按 auto_clean_logs=false 保留日志到 logs/ 目录
        cap.disable(cfg, ROOT, log=_MemLog())
        cleanup_run_artifacts(ROOT, cfg, LOGS_DIR)
        report["auto_clean_logs_default"] = bool(getattr(cfg.policy, "auto_clean_logs", False))
        report["default_logs_preserved"] = bool(
            (LOGS_DIR / "run_verify_dummy.log").exists()
            and (LOGS_DIR / "events_verify_dummy.jsonl").exists()
            and (LOGS_DIR / "flows.jsonl").exists()
        )

        # 2) 验证手动强制清理：可一键清干净自检测试样本，不给测试目录留垃圾
        cleanup_run_artifacts(ROOT, cfg, LOGS_DIR, force=True)

        post_st = get_proxy_status(cfg, ROOT, managed=cap)
        used_port = int(report.get("capture_port") or 8080)
        report["post_proxy_mode"] = post_st.get("mode", "")
        report["post_android_proxy"] = post_st.get("android_proxy", "")
        report["post_port_open"] = is_port_listening(used_port, timeout=0.3)
        report["post_port_8080"] = is_port_listening(8080, timeout=0.3)
        report["post_flows_exists"] = (LOGS_DIR / "flows.jsonl").exists()
        report["post_logs_left"] = [p.name for p in LOGS_DIR.iterdir()] if LOGS_DIR.exists() else []
        report["post_shots_left"] = [p.name for p in shots_dir.iterdir()] if shots_dir.exists() else []

        report["all_ok"] = bool(
            report["adb_path_ok"]
            and report["enable_ok"]
            and report["per_pc_ca_exists"]
            and https_hits >= 1
            and tls_fails == 0
            and (report["default_logs_preserved"] if not report["auto_clean_logs_default"] else True)
            and report["post_proxy_mode"] == "direct"
            and not report["post_android_proxy"]
            and not report["post_port_open"]
            and not report["post_flows_exists"]
            and report["post_logs_left"] == []
            and report["post_shots_left"] == []
        )
    except Exception as e:
        report["error"] = repr(e)
        report["traceback"] = traceback.format_exc()
    finally:
        try:
            if cfg is not None:
                cap.disable(cfg, ROOT, clean_flows=True)
                cleanup_run_artifacts(ROOT, cfg, LOGS_DIR, force=True)
            else:
                cap.cleanup(clean_flows=True)
        except Exception:
            pass
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report.get("all_ok") else 1


def main() -> None:
    if "--verify-capture-and-cleanup" in sys.argv:
        idx = sys.argv.index("--verify-capture-and-cleanup")
        rep = (
            Path(sys.argv[idx + 1])
            if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith("-")
            else (ROOT / "verify_report.json")
        )
        raise SystemExit(_run_frozen_self_verify(rep))

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        import faulthandler
        fh = open(LOGS_DIR / "faulthandler.log", "a", encoding="utf-8")
        faulthandler.enable(file=fh, all_threads=True)
    except Exception:
        pass
    try:
        bridge = Bridge()
        icon_path = _resolve_icon()
        window = webview.create_window(
            "外星仔刷时长",
            str(UI_DIR / "index.html"),
            js_api=bridge,
            width=780,
            height=512,
            min_size=(720, 484),
            background_color="#E8EEF6",
            text_select=False,
            easy_drag=False,
        )
        bridge._bind(window)
        # private_mode=True 清空 WebView2 缓存，http_server=True 保证 ES Module 正常加载
        webview.start(
            debug=False,
            private_mode=True,
            http_server=True,
            icon=str(icon_path) if icon_path else None,
        )
    except Exception as e:
        _err("main", e)
        raise


if __name__ == "__main__":
    main()
