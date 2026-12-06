"""轮次编排：恢复主页 → 点按钮 → 看广告 → 回主页比对时长与阶段真值 → 冷却。

核心原则：
  - 广告内信号（reward_verify / onReward / balance 上涨）仅用于尽早触发退出广告；
  - 本轮是否真正成功到账，严格以回到 MainActivity 后屏幕上
    「可暂停时长」或「三阶段完成进度（0..21）」是否真实增长为唯一真值标准；
  - 未见真实增长绝不打 √，必须如实记录 ✗。
"""
from __future__ import annotations

import json
import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import ui
from .adb import Adb, LogcatReader
from .ad import AdSession
from .balance import BalanceOracle
from .config import app_root
from .device import AD, DOWNLOAD, LANDING, MAIN, OTHER, Device
from .flows import FlowMonitor
from .proxy import (
    ManagedCapture,
    clear_android_proxy,
    discover_active_flows_path,
    extract_balance_template_from_flows,
    get_android_proxy,
    heal_dead_proxy,
)


@dataclass
class RoundResult:
    index: int
    ok: bool = False
    stop: bool = False
    reason: str = ""
    gained: int = 0
    progress: tuple[int, int] | None = None
    remain: int | None = None
    duration: float = 0.0
    reward_latency: float = 0.0
    stages: list[dict] = field(default_factory=list)
    total_done: int | None = None
    stage_delta: int = 0
    ui_basis: str = ""
    wait_sec: int = 0


class Runner:
    def __init__(
        self,
        cfg,
        log,
        stop_event=None,
        on_page_update=None,
        on_round_done=None,
        capture: ManagedCapture | None = None,
        on_token_captured=None,
    ):
        self.cfg = cfg
        self.log = log
        self.stop = stop_event
        self.on_page_update = on_page_update
        self.on_round_done = on_round_done
        self.on_token_captured = on_token_captured
        self._capture = capture
        self._auto_captured = False
        self.adb = Adb(cfg.adb_path, cfg.adb_serial)
        self.dev = Device(cfg, log)
        self.logcat = LogcatReader(self.adb)
        flows_path = discover_active_flows_path(app_root(), cfg.mitm_flows)
        if flows_path is None and cfg.mitm_flows:
            flows_path = app_root() / cfg.mitm_flows
        self.oracle = BalanceOracle(
            log,
            template_path=app_root() / "balance_req.json",
            flows_path=flows_path,
        )
        self.flows = FlowMonitor(flows_path, log) if flows_path else None
        self.session = AdSession(
            self.dev,
            cfg,
            log,
            self.logcat,
            self.oracle,
            stop_event,
            adb=self.adb,
            flows=self.flows,
        )
        self._last_ad_req_ts: float = 0.0
        self._rate_limit_active: bool = False
        self._rate_limit_until: float = 0.0
        self._last_cooldown_restart_ts: float = 0.0
        self._cold_start_ts: float = 0.0
        self._cold_start_seq: int = 0
        self._prev_loading_stuck: bool = False
        self._recent_loading_stucks: list[float] = []
        self._last_round_verified: bool = False
        self._last_main_page: ui.MainPage | None = None

    def _rate_limit_enabled(self) -> bool:
        return bool(getattr(self.cfg.policy, "rate_limit_opt", False))

    def set_rate_limit_opt(self, enabled: bool) -> None:
        """运行期热切换防频繁保护开关。"""
        flag = bool(enabled)
        self.cfg.policy.rate_limit_opt = flag
        if not flag:
            self._rate_limit_active = False
            self._rate_limit_until = 0.0

    def _sleep(self, sec: float) -> bool:
        """可中断休眠：响应 stop_event，停止时立即返回 False。"""
        if sec <= 0:
            return not (self.stop is not None and self.stop.is_set())
        if self.stop is None:
            time.sleep(sec)
            return True
        end = time.time() + sec
        while True:
            if self.stop.is_set():
                return False
            left = end - time.time()
            if left <= 0:
                return True
            if self.stop.wait(min(0.2, left)):
                return False

    def _emit_page(self, page: ui.MainPage | None) -> None:
        if page is None or self.on_page_update is None:
            return
        try:
            self.on_page_update(page)
        except Exception as e:
            self.log.debug(f"on_page_update 异常: {e!r}")

    def _emit_round(self, rr: RoundResult) -> None:
        if self.on_round_done is None:
            return
        try:
            self.on_round_done(rr)
        except Exception as e:
            self.log.debug(f"on_round_done 异常: {e!r}")

    def _emit_token(self, uid: str, tpl: dict, live_rem: int) -> None:
        if self.on_token_captured is None:
            return
        try:
            self.on_token_captured(uid, tpl, int(live_rem))
        except Exception as e:
            self.log.debug(f"on_token_captured 异常: {e!r}")

    def _save_and_bind_oracle(
        self,
        tpl: dict,
        live_rem: int,
        uid: str = "",
        source: str = "抓包",
    ) -> None:
        try:
            (app_root() / "balance_req.json").write_text(
                json.dumps(tpl, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            self.log.debug(f"保存 balance_req.json 异常: {e!r}")
        self.oracle.close()
        self.oracle._tpl = tpl
        q = self.oracle.query()
        lat_part = f"，延迟 {q.latency*1000:.0f}ms" if q.ok else ""
        self.log.info(
            f"✓ {source}自动对齐当前账号额度接口：UID {uid or '—'} · 余额 {live_rem}s"
            f"（{ui.format_hms(live_rem)}{lat_part}）"
        )
        self._emit_token(uid, tpl, live_rem)

    def _auto_capture_balance_template(
        self,
        flows_path: Path | None,
        ui_remain: int | None,
        ui_uid: str = "",
    ) -> bool:
        """当本地余额模板缺失或与当前账号不匹配时，通过托管抓包自动捕获当前账号的 remain/duration。"""
        if flows_path is None:
            return False

        # 先检查已有流文件里是否已有匹配当前账号的新鲜记录
        if flows_path.exists() and ui_remain is not None:
            tpl, live_rem = extract_balance_template_from_flows(
                flows_path, expected_remain=ui_remain, tolerance=180
            )
            if tpl is not None and live_rem is not None:
                self._save_and_bind_oracle(tpl, live_rem, uid=ui_uid, source="抓包")
                return True

        # App 启动早于代理设置时，okhttp 连接池仍走直连；重启一次 App 让其经 mitmdump 发出 remain/duration
        if self.flows is None or not self.flows.available:
            return False

        pre_offset = self.flows.mark()
        self.log.info(
            f"↻ 当前账号（UID {ui_uid or '—'}）尚无匹配额度模板，重启 App 自动抓包对齐…"
        )
        if not self._restart_app("对齐新账号抓包额度接口"):
            return False

        deadline = time.time() + 10.0
        cur_remain = ui_remain
        cur_uid = ui_uid
        while time.time() < deadline:
            if self.stop is not None and self.stop.is_set():
                return False
            if cur_remain is None and self.dev.screen_state(use_cache=False) == MAIN:
                p = ui.parse_main_page(self.dev.dump(retry=0), self.cfg)
                if p is not None:
                    cur_remain = p.remain_sec
                    if p.uid:
                        cur_uid = p.uid
                    self._emit_page(p)
            tpl, live_rem = extract_balance_template_from_flows(
                flows_path,
                expected_remain=cur_remain,
                tolerance=180,
                start_offset=pre_offset,
            )
            if tpl is not None and live_rem is not None:
                self._save_and_bind_oracle(tpl, live_rem, uid=cur_uid, source="抓包")
                return True
            if not self._sleep(0.4):
                return False
        return False

    def start(self) -> bool:
        discovered = self.adb.ensure_server(getattr(self.cfg, "adb_serials", None))
        if discovered and discovered != self.cfg.adb_serial:
            self.cfg.adb_serial = discovered
            self.adb.serial = discovered
        pst = heal_dead_proxy(self.cfg, app_root(), self.log, managed=self._capture)
        ca_freshly_mounted = False
        # 默认启用后台抓包通道（若为直连或 8080 被外部程序占用，均由托管抓包接管并自动选空闲端口）
        if (
            pst.get("mode") in ("direct", "foreign_proxy")
            and self.cfg.mitm_flows
            and not os.environ.get("ALIEN_NO_CAPTURE")
        ):
            if self._capture is None:
                self._capture = ManagedCapture()
            cap_res = self._capture.enable(self.cfg, app_root(), log=self.log)
            if cap_res.get("ok"):
                self._auto_captured = True
                ca_freshly_mounted = bool(cap_res.get("ca_freshly_mounted"))
                fp = cap_res.get("flows_path")
                if fp:
                    flows_p = Path(fp)
                    self.flows = FlowMonitor(flows_p, self.log)
                    self.oracle.flows_path = flows_p
                    self.session.flows = self.flows
            else:
                self.log.info(
                    f"⚠ 后台抓包未启用（{cap_res.get('msg', '未知原因')}），改用余额接口与 logcat 通道"
                )

        if not self.dev.connect():
            return False
        if not self.logcat.start():
            self.log.info("⚠ logcat 启动失败，将使用主页真值与余额/抓包轮询")

        # 首次向模拟器挂载系统 CA 后，此前已在运行的外星仔进程仍沿用旧 TrustManager，
        # 必须冷重启一次让其从已挂证书的 zygote 重新拉起，避免首轮后连续 TLS 失败与校验=0。
        if ca_freshly_mounted:
            try:
                pid_out = self.adb.shell("pidof", self.cfg.app_package, timeout=5)
            except Exception:
                pid_out = ""
            if (pid_out or "").strip():
                self._restart_app("首次挂载系统抓包证书，重启外星仔使证书立即生效")

        flows_path = discover_active_flows_path(app_root(), self.cfg.mitm_flows)
        if flows_path is not None and (
            self.flows is None or not self.flows.available or self.flows.path != flows_path
        ):
            self.flows = FlowMonitor(flows_path, self.log)
            self.oracle.flows_path = flows_path
            self.session.flows = self.flows

        ui_remain = None
        ui_uid = ""
        if self.dev.screen_state(use_cache=False) == MAIN:
            page = ui.parse_main_page(self.dev.dump(retry=0), self.cfg)
            if page is not None:
                ui_remain = page.remain_sec
                ui_uid = page.uid
                self._emit_page(page)

        oracle_ready = False
        if self.oracle.load_template():
            r = self.oracle.query()
            if r.ok and r.remain is not None:
                if ui_remain is not None and abs(r.remain - ui_remain) > 180:
                    self.log.info(
                        f"⚠ 本地余额模板({r.remain}s)与当前账号主页时长({ui_remain}s)不匹配，尝试自动抓包对齐新账号"
                    )
                    self.oracle.close()
                    self.oracle._tpl = None
                else:
                    self.log.info(f"余额预言机就绪：当前 {r.remain}s（查询 {r.latency*1000:.0f}ms）")
                    oracle_ready = True
            else:
                self.log.info(f"⚠ 余额查询失败：{r.error}，尝试通过抓包刷新当前账号模板")
                self.oracle.close()
                self.oracle._tpl = None

        if not oracle_ready:
            if not self._auto_capture_balance_template(flows_path, ui_remain, ui_uid):
                self.log.info("⚠ 暂未匹配余额接口模板，改用主页时长/阶段真值与抓包/logcat 模式")

        if self.flows is not None:
            self.log.info(f"抓包监控: {'✓ ' + str(self.flows.path) if self.flows.available else '✗ 文件不存在'}")
        return True

    def shutdown(self) -> None:
        self.oracle.close()
        self.logcat.stop()
        clean_flows = (
            bool(getattr(self.cfg.policy, "auto_clean_logs", False))
            and os.environ.get("ALIEN_KEEP_LOGS") != "1"
        )
        if self._auto_captured and self._capture is not None:
            try:
                self._capture.disable(self.cfg, app_root(), log=self.log, clean_flows=clean_flows)
            except Exception as e:
                self.log.debug(f"关闭托管抓包异常: {e!r}")
            self._auto_captured = False
        elif self._capture is not None:
            try:
                self._capture.disable(self.cfg, app_root(), log=self.log, clean_flows=clean_flows)
            except Exception:
                pass
        else:
            try:
                if get_android_proxy(self.adb):
                    if clear_android_proxy(self.adb):
                        self.log.info("✓ 已清理 Android 全局代理，恢复直连网络")
            except Exception:
                pass

    def ensure_main(self, timeout: float | None = None) -> bool:
        timeout = timeout or self.cfg.timeouts.recover
        t0 = time.time()
        other_hits = 0
        while time.time() - t0 < timeout:
            if self.stop is not None and self.stop.is_set():
                return False
            st = self.dev.screen_state(use_cache=False)
            if st == MAIN:
                return True
            if st == OTHER:
                other_hits += 1
                if other_hits == 1:
                    self.dev.key("back")
                    if not self._sleep(0.6):
                        return False
                else:
                    self.session._escape_external_app(to_main=True)
                    if self.dev.screen_state(use_cache=False) == MAIN:
                        return True
                    if not self._sleep(0.5):
                        return False
            elif st in (LANDING, DOWNLOAD):
                other_hits = 0
                self.dev.key("back")
                if not self._sleep(0.8):
                    return False
            elif st == AD:
                other_hits = 0
                self.session.close(time.time() + 20)
                if not self._sleep(0.5):
                    return False
        self.log.info("  常规恢复无效 → 重启 App")
        try:
            self.adb.shell("am", "force-stop", self.cfg.app_package, timeout=20)
            if not self._sleep(1.0):
                return False
            self._launch_app_cold()
            self._last_ad_req_ts = 0.0
            self._rate_limit_until = 0.0
            self._last_round_verified = False
            deadline = time.time() + 12.0
            while time.time() < deadline:
                if self.stop is not None and self.stop.is_set():
                    return False
                if self.dev.screen_state(use_cache=False) == MAIN:
                    return True
                if not self._sleep(0.4):
                    return False
        except Exception as e:
            self.log.info(f"  重启异常: {e!r}")
        return self.dev.screen_state(use_cache=False) == MAIN

    def _launch_app_cold(self) -> None:
        """经由正常 SplashActivity 入口冷启动 App（确保执行 ETApp.sensitiveInit/OAID/日志树初始化）。"""
        self._cold_start_seq = self.logcat.seq if self.logcat is not None else 0
        self._cold_start_ts = time.time()
        launch_act = getattr(self.cfg, "launch_activity", "") or self.cfg.main_activity
        try:
            self.adb.shell("am", "start", "-n", launch_act, timeout=20)
        except Exception:
            if launch_act != self.cfg.main_activity:
                self.adb.shell("am", "start", "-n", self.cfg.main_activity, timeout=20)
            else:
                raise

    def _wait_cold_sdk_ready(self, max_total: float = 8.5, min_total: float = 6.0) -> bool:
        """冷重启后等待外星仔广告 SDK（MainActivity$initData$3 + GroMore 底层 ADN）初始化就绪。

        热启动与常规第 2~21 轮（_cold_start_ts == 0）直接跳过，零额外开销；
        仅在刚经过 _restart_app / ensure_main 冷重启后的首轮触发，避免抢点撞上 30s 瀑布流总超时。
        """
        if self._cold_start_ts <= 0.0:
            return True
        start_ts = self._cold_start_ts
        start_seq = self._cold_start_seq
        try:
            elapsed = time.time() - start_ts
            if elapsed >= max_total:
                return True
            self.log.info("  ⏳ 等待冷启动广告 SDK 初始化就绪…")
            sdk_seen_at: float = 0.0
            while True:
                if self.stop is not None and self.stop.is_set():
                    return False
                now = time.time()
                elapsed = now - start_ts
                if elapsed >= max_total:
                    self.log.info(f"  · 冷启动广告 SDK 已就绪（冷启 +{elapsed:.1f}s）")
                    return True
                if sdk_seen_at <= 0.0 and self.logcat is not None:
                    try:
                        for ln in self.logcat.lines_since(start_seq):
                            raw = getattr(ln, "raw", "")
                            if (
                                "KSAdSDK start call" in raw
                                or "初始化激励视频完成" in raw
                                or "TTAdSdk.start success" in raw
                            ):
                                sdk_seen_at = now
                                break
                    except Exception:
                        pass
                if sdk_seen_at > 0.0 and (now - sdk_seen_at) >= 1.8 and elapsed >= min_total:
                    self.log.info(f"  · 冷启动广告 SDK 已就绪（冷启 +{elapsed:.1f}s）")
                    return True
                if not self._sleep(0.25):
                    return False
        finally:
            self._cold_start_ts = 0.0

    def _restart_app(self, reason: str) -> bool:
        """重启外星仔加速器以刷新广告池并清零内部加载锁与冷却计时。"""
        self.log.info(f"  ↻ {reason} → 自动重启外星仔刷新广告池")
        try:
            self.adb.shell("am", "force-stop", self.cfg.app_package, timeout=20)
        except Exception as e:
            self.log.debug(f"force-stop 异常: {e!r}")
        if not self._sleep(0.45):
            return False
        try:
            self._launch_app_cold()
        except Exception as e:
            self.log.info(f"  重启异常: {e!r}")
            return False
        self._last_ad_req_ts = 0.0
        self._rate_limit_until = 0.0
        self._prev_loading_stuck = False
        self._last_round_verified = False
        self._last_main_page = None
        deadline = time.time() + 16.0
        while time.time() < deadline:
            if self.stop is not None and self.stop.is_set():
                return False
            if self.dev.screen_state(use_cache=False) == MAIN:
                page = ui.parse_main_page(self.dev.dump(retry=0), self.cfg)
                if page is not None and (
                    page.target is not None or page.loading or page.finished or page.uid
                ):
                    self._emit_page(page)
                    return True
            if not self._sleep(0.5):
                return False
        return self.dev.screen_state(use_cache=False) == MAIN

    def _wait_main_ui_growth(
        self,
        before_page: ui.MainPage,
        timeout: float = 7.5,
        ad_rewarded: bool = False,
    ) -> tuple[ui.MainPage | None, bool, int, int, str]:
        """回到主页后轮询 UI，严格检测时长或三阶段进度是否真实增长。

        速度与 SSV 容错平衡：
          - PcHomeFragment.onResume 延迟 200ms 拉取接口，先等 0.22s 再按 0.30s 高频轮询；
          - 若极速切回早于 SSV 落库（2.0s 仍未见刷新，或保活余额接口已见上涨但主页未刷），
            主动下拉刷新一次主页，避免白等整段超时。
        """
        t_start = time.time()
        deadline = t_start + timeout
        last_page: ui.MainPage | None = None
        refreshed = False
        oracle_checked = False
        if not self._sleep(0.22):
            return None, False, 0, 0, "stopped"
        while time.time() < deadline:
            if self.stop is not None and self.stop.is_set():
                break
            after = ui.parse_main_page(self.dev.dump(retry=0), self.cfg)
            if after is not None:
                last_page = after
                grew, dur_delta, stage_delta, basis = ui.check_ui_growth(before_page, after)
                if grew:
                    if dur_delta == 0 and stage_delta > 0:
                        # 阶段数已先变化时，短等 0.45s 复查顶部时长
                        if not self._sleep(0.45):
                            return after, True, dur_delta, stage_delta, basis
                        latest = ui.parse_main_page(self.dev.dump(retry=0), self.cfg)
                        if latest is not None:
                            g2, d2, s2, b2 = ui.check_ui_growth(before_page, latest)
                            if g2:
                                return latest, True, d2, s2, b2
                    return after, True, dur_delta, stage_delta, basis
            elapsed = time.time() - t_start
            if ad_rewarded and not refreshed:
                need_pull = False
                if (
                    not oracle_checked
                    and elapsed >= 1.1
                    and self.oracle.available
                    and before_page.remain_sec is not None
                ):
                    oracle_checked = True
                    q = self.oracle.query()
                    if q.ok and q.remain is not None and q.remain > before_page.remain_sec:
                        need_pull = True
                if not need_pull and elapsed >= 2.0:
                    need_pull = True
                if need_pull and self.dev.screen_state(use_cache=False) == MAIN:
                    refreshed = True
                    self.log.debug("  主页暂未刷新到账数值，触发下拉刷新")
                    self.dev.swipe(540, 480, 540, 1260, duration=0.15)
                    if not self._sleep(0.45):
                        break
                    continue
            left = deadline - time.time()
            if left <= 0:
                break
            if not self._sleep(min(0.30, left)):
                break
        return last_page, False, 0, 0, "no_ui_growth"

    def run_round(self, idx: int) -> RoundResult:
        rr = RoundResult(index=idx)
        t0 = time.time()

        # 若上一轮主页终验已确认今日三阶段全部刷完，直接结束，不再白等防频繁冷却
        prev_page = self._last_main_page
        if prev_page is not None and prev_page.finished and prev_page.target is None and not prev_page.loading:
            rr.reason = "finished"
            rr.stop = True
            rr.stages = [s.to_dict() for s in prev_page.stages]
            rr.total_done = prev_page.total_done
            rr.remain = prev_page.remain_sec
            return rr

        # 进入前防频繁冷却（仅当开启「防频繁优化」且已探测到频控周期时生效）
        now = time.time()
        wait_rem = 0.0
        if self._rate_limit_enabled():
            if self._rate_limit_until > now:
                wait_rem = self._rate_limit_until - now
            elif self._rate_limit_active and self._last_ad_req_ts > 0:
                since_last = now - self._last_ad_req_ts
                if since_last < 30.15:
                    wait_rem = 30.15 - since_last
        if wait_rem > 0.25:
            can_restart_clear = (
                self._rate_limit_enabled()
                and wait_rem >= 16.0
                and (now - self._last_cooldown_restart_ts >= 25.0)
            )
            if can_restart_clear:
                self._last_cooldown_restart_ts = time.time()
                if not self._restart_app(f"防频繁剩余冷却 {int(wait_rem + 0.99)}s（重启外星仔清零30s限制）"):
                    if self.stop is not None and self.stop.is_set():
                        rr.reason = "stopped"
                        rr.stop = True
                        return rr
            else:
                self.log.info(f"  ⏳ 防频繁冷却中，等待 {int(wait_rem + 0.99)}s 后继续…")
                if not self._sleep(wait_rem):
                    rr.reason = "stopped"
                    rr.stop = True
                    return rr
            self._rate_limit_until = 0.0

        already_opened = False
        page: ui.MainPage | None = None
        if (
            self._prev_loading_stuck
            and self._last_main_page is not None
            and self.dev.screen_state(use_cache=False) == AD
            and self.session._ad_kind(self.dev.activity_full()) == "rewarded"
        ):
            # 上一轮 loading_stuck 退避期间延迟激励广告恰好弹出：直接接管观看，避免被 ensure_main 误关
            already_opened = True
            self._prev_loading_stuck = False
            page = self._last_main_page
            self.log.info("  检测到延迟弹出的激励广告，直接接管观看")

        if not already_opened:
            if not self.ensure_main():
                if self.stop is not None and self.stop.is_set():
                    rr.reason = "stopped"
                    rr.stop = True
                    return rr
                rr.reason = "cannot_reach_main"
                rr.duration = time.time() - t0
                self.log.info(f"✗ 第{idx}轮未到账（无法进入主页）")
                self._emit_round(rr)
                return rr

            page = ui.parse_main_page(self.dev.dump(), self.cfg)
            if page is None:
                rr.reason = "main_parse_fail"
                rr.duration = time.time() - t0
                self.log.info(f"✗ 第{idx}轮未到账（主页控件树解析失败）")
                self._emit_round(rr)
                return rr

            self._last_main_page = page
            self._emit_page(page)
            if page.finished and page.target is None and not page.loading:
                rr.reason = "finished"
                rr.stop = True
                rr.stages = [s.to_dict() for s in page.stages]
                rr.total_done = page.total_done
                rr.remain = page.remain_sec
                return rr

        force_target: tuple[int, int, str] | None = None
        waited_loading = False

        # 广告加载中：耐心等，同时识别自动切入广告或假死 loading
        if not already_opened and page.loading:
            if self._prev_loading_stuck and page.submit_node is not None:
                self._prev_loading_stuck = False
                self.log.info("  上次「广告加载中」疑似假死，直接点击按钮重新触发加载")
                force_target = (
                    page.submit_node.cx,
                    page.submit_node.cy,
                    page.submit_node.label or "广告加载中",
                )
            else:
                waited_loading = True
                self.log.info("  广告加载中，等待…")
                t_load = time.time()
                loading_cap = min(32, self.cfg.timeouts.loading)
                while time.time() - t_load < loading_cap:
                    if self.stop is not None and self.stop.is_set():
                        rr.reason = "stopped"
                        rr.stop = True
                        return rr
                    if not self._sleep(1.5):
                        rr.reason = "stopped"
                        rr.stop = True
                        return rr
                    st_now = self.dev.screen_state(use_cache=False)
                    if st_now in (AD, LANDING):
                        already_opened = True
                        break
                    page = ui.parse_main_page(self.dev.dump(), self.cfg) or page
                    if not page.loading:
                        break
                self._emit_page(page)
                if not already_opened and page.loading:
                    if page.submit_node is not None:
                        self.log.info(f"  「广告加载中」超过 {loading_cap}s，尝试点击按钮触发恢复")
                        force_target = (
                            page.submit_node.cx,
                            page.submit_node.cy,
                            page.submit_node.label or "广告加载中",
                        )
                    else:
                        self._last_round_verified = False
                        rr.reason = "loading_timeout"
                        rr.duration = time.time() - t0
                        return rr
                elif not already_opened:
                    self.log.info(f"  加载结束：按钮 {'可点' if page.target else '无'}")
                    if page.finished and page.target is None:
                        rr.reason = "finished"
                        rr.stop = True
                        return rr
                    if page.target is None:
                        self._last_round_verified = False
                        rr.reason = "no_fill"
                        rr.duration = time.time() - t0
                        return rr

        if not already_opened and page.target is None and force_target is None and not page.loading:
            wait = self.cfg.timeouts.button_wait
            self.log.info(f"  按钮暂不可见，等待最多 {wait}s")
            tw = time.time()
            while time.time() - tw < wait:
                if self.stop is not None and self.stop.is_set():
                    rr.reason = "stopped"
                    rr.stop = True
                    return rr
                if not self._sleep(3.0):
                    rr.reason = "stopped"
                    rr.stop = True
                    return rr
                if self.dev.screen_state(use_cache=False) in (AD, LANDING):
                    already_opened = True
                    break
                page = ui.parse_main_page(self.dev.dump(), self.cfg) or page
                if page.target is not None or page.loading:
                    break
            self._emit_page(page)
            if not already_opened and page.target is None and not page.loading:
                rr.reason = "button_timeout"
                rr.stop = True
                return rr

        before_page = page
        ui_baseline = before_page.remain_sec
        baseline = None
        if self.oracle.available:
            flows_on = bool(self.flows is not None and self.flows.available)
            # 抓包通道在线 / 首轮 / 上轮已做主页终验时，免除 wait_stable(12, 2)（省 3.5~5.5s/轮），
            # 仅做 1 次保活快查（~80ms）校准精准基线；仅在无抓包且上轮未核实时短等排空
            if already_opened or flows_on or self._last_round_verified or idx == 1:
                b = self.oracle.query()
                if b.ok:
                    baseline = b.remain
                elif ui_baseline is not None:
                    baseline = ui_baseline
            else:
                baseline = self.oracle.wait_stable(timeout=6, quiet=1.5)
                if baseline is None:
                    b = self.oracle.query()
                    if b.ok:
                        baseline = b.remain
            if ui_baseline is not None and baseline is not None and abs(baseline - ui_baseline) > 180:
                self.log.info(f"⚠ 余额模板({baseline}s)与主页时长({ui_baseline}s)偏差过大，已停用错配模板")
                self.oracle.close()
                self.oracle._tpl = None
                baseline = None

        rr.remain = ui_baseline
        rr.progress = before_page.progress
        rr.total_done = before_page.total_done
        rr.stages = [s.to_dict() for s in before_page.stages]
        self._emit_page(before_page)

        self.log.info(
            f"◇ 第{idx}轮 | 进度 {before_page.stage_summary()} | 主页时长 {ui.format_hms(ui_baseline)}"
        )

        if not already_opened and self._cold_start_ts > 0.0:
            if not self._wait_cold_sdk_ready():
                rr.reason = "stopped"
                rr.stop = True
                return rr

        round_flow_mark = (
            self.flows.mark() if (self.flows is not None and self.flows.available) else -1
        )
        if already_opened:
            self._last_ad_req_ts = time.time()
            ad = self.session.run(baseline, already_opened=True)
        else:
            target = force_target or before_page.target
            if target is None:
                self._last_round_verified = False
                rr.reason = "no_target"
                rr.duration = time.time() - t0
                return rr
            if before_page.is_retry:
                if self._last_round_verified and not waited_loading:
                    self.log.debug("早退回主页按钮复位态，直接点击进入下一轮")
                else:
                    self.log.info("  检测到「广告加载失败，点击重试」，自动点击重试")
            x, y, label = target
            pre_tap_seq = self.logcat.seq
            req_ts = time.time()
            self.dev.click(x, y, jitter=True)
            self.log.event("tap_target", label=label, x=x, y=y)

            ad = self.session.run(baseline, pre_tap_seq=pre_tap_seq)
            if ad.reward_req_sent or ad.rewarded or ad.loading_seen or (
                ad.opened and ad.reason != "non_rewarded_ad"
            ):
                self._last_ad_req_ts = req_ts

        rr.reward_latency = ad.t_reward - ad.t_open if ad.opened else 0.0
        rr.duration = time.time() - t0
        fs_ts = getattr(self.session, "last_force_stopped_at", 0.0)
        if isinstance(fs_ts, (int, float)) and fs_ts > t0:
            self._cold_start_ts = float(fs_ts)
            self._cold_start_seq = self.logcat.seq if self.logcat is not None else 0

        if ad.reason == "stopped":
            rr.ok = False
            rr.stop = True
            rr.reason = "stopped"
            return rr

        if ad.reason == "finished":
            rr.ok = False
            rr.stop = True
            rr.reason = "finished"
            return rr

        if ad.reason == "rate_limited":
            wait_s = max(2, int(ad.wait_sec or 15))
            rr.ok = False
            rr.reason = "rate_limited"
            rr.wait_sec = wait_s
            if self._rate_limit_enabled():
                self._rate_limit_active = True
                # APK 用整数截断 (30000 - dt) / 1000，+1.15s 覆盖整秒小数与微小抖动
                self._rate_limit_until = time.time() + wait_s + 1.15
            rr.duration = time.time() - t0
            return rr

        # 非激励/未打开/加载失败：回主页并交由外层重试/重启，不计为伪到账也不误计失败
        if (
            ad.reason in (
                "ad_load_failed",
                "ad_blank_stuck",
                "tap_no_response",
                "loading_stuck",
                "ad_not_open",
                "external_jump",
                "non_rewarded_ad",
            )
            and not ad.rewarded
        ):
            rr.ok = False
            rr.reason = ad.reason
            self._prev_loading_stuck = ad.reason == "loading_stuck"
            self._last_round_verified = False
            if (
                ad.reason in ("loading_stuck", "ad_load_failed", "ad_blank_stuck", "ad_not_open")
                and round_flow_mark >= 0
                and self.flows is not None
            ):
                tfails = self.flows.scan_tls_fails(round_flow_mark)
                if tfails:
                    bad_hosts = sorted({str(r.get("host") or "").strip() for r in tfails if r.get("host")})
                    if bad_hosts:
                        self.log.info(
                            f"  ⚠ 检测到白名单域名 TLS 握手失败（{', '.join(bad_hosts[:4])}），"
                            "请确认模拟器已开启 Root 且重启模拟器后再试"
                        )
            if self.ensure_main(timeout=8):
                latest = ui.parse_main_page(self.dev.dump(retry=0), self.cfg)
                if latest is not None:
                    self._last_main_page = latest
                    self._emit_page(latest)
            rr.duration = time.time() - t0
            return rr

        # 无论广告内部触发何种信号，最终必须回到主页并对比UI时长与三阶段进度真实增长
        if not self.ensure_main():
            self._last_round_verified = False
            rr.ok = False
            rr.gained = 0
            rr.reason = "post_recover_fail"
            rr.duration = time.time() - t0
            self.log.info(f"✗ 第{idx}轮未到账（无法返回主页）")
            self._emit_round(rr)
            return rr

        expect_reward = bool(ad.rewarded or ad.reason == "ad_endcard_ready")
        after, grew, dur_delta, stage_delta, basis = self._wait_main_ui_growth(
            before_page,
            timeout=7.5 if expect_reward else 4.5,
            ad_rewarded=expect_reward,
        )
        rr.duration = time.time() - t0
        if after is not None:
            self._last_main_page = after
            self._emit_page(after)
            rr.stages = [s.to_dict() for s in after.stages]
            rr.progress = after.progress
            rr.total_done = after.total_done
            rr.remain = after.remain_sec
            # 若启动时暂未拿到余额模板，回主页 onResume 后抓包已产出 remain/duration 时自动热对齐
            if (
                not self.oracle.available
                and self.flows is not None
                and self.flows.available
                and after.remain_sec is not None
            ):
                tpl, live_rem = extract_balance_template_from_flows(
                    self.flows.path, expected_remain=after.remain_sec, tolerance=180
                )
                if tpl is not None and live_rem is not None:
                    self._save_and_bind_oracle(tpl, live_rem, uid=after.uid, source="抓包热同步")

        if grew and after is not None:
            self._last_round_verified = True
            rr.ok = True
            rr.gained = dur_delta
            rr.stage_delta = stage_delta
            rr.ui_basis = basis
            rr.reason = f"ui_verified:{basis}"
            self.log.info(
                f"√ 第{idx}轮到账 +{rr.gained}s | 进度 {before_page.stage_summary()} → {after.stage_summary()}"
                f" | 主页时长 {ui.format_hms(ui_baseline)} → {ui.format_hms(after.remain_sec)}"
                f" | 用时 {rr.duration:.1f}s"
            )
            self.log.event(
                "round_verified",
                index=idx,
                dur_delta=dur_delta,
                stage_delta=stage_delta,
                basis=basis,
                ad_reason=ad.reason,
                before_remain=ui_baseline,
                after_remain=after.remain_sec,
                before_done=before_page.total_done,
                after_done=after.total_done,
            )
            self._emit_round(rr)
            return rr

        self._last_round_verified = False

        rr.ok = False
        rr.gained = 0
        rr.stage_delta = 0
        rr.ui_basis = "no_ui_growth"
        rr.reason = "no_ui_growth" if ad.rewarded else (ad.reason or "no_ui_growth")
        if ad.rewarded:
            self.log.info(
                f"✗ 第{idx}轮未到账（广告信号 {ad.reason} 但主页时长 {ui.format_hms(ui_baseline)}"
                f" 与进度 {before_page.stage_summary()} 均未增长）"
            )
        else:
            self.log.info(f"✗ 第{idx}轮未到账（{rr.reason}，主页时长与进度均未增长）")
        self.log.event(
            "round_no_growth",
            index=idx,
            ad_rewarded=ad.rewarded,
            ad_reason=ad.reason,
            before_remain=ui_baseline,
            after_remain=after.remain_sec if after else None,
            before_done=before_page.total_done,
            after_done=after.total_done if after else None,
        )
        self._emit_round(rr)
        return rr

    def run(self, rounds: int | None = None) -> dict:
        rounds = rounds or self.cfg.policy.rounds
        ok = gained = fails = no_progress = 0
        t0 = time.time()
        load_fail_limit = max(1, int(getattr(self.cfg.policy, "load_fail_max", 3) or 3))
        max_restart_cycles = 4
        restart_cycles = 0
        stop_reason = "completed"
        self.log.info(
            f"=== 开始 | 目标 {rounds} 轮 | 设备 {self.cfg.adb_serial} "
            f"| 防频繁 {'开' if self._rate_limit_enabled() else '关'} ==="
        )
        attempt = 0
        load_fails = 0
        max_attempts = max(rounds * 8, rounds + 40)
        while ok < rounds and attempt < max_attempts:
            attempt += 1
            if self.stop is not None and self.stop.is_set():
                stop_reason = "stopped"
                self.log.info("■ 已停止")
                break
            if (time.time() - t0) / 60 > self.cfg.policy.max_total_minutes:
                stop_reason = "timeout"
                self.log.info("■ 达到总时长上限")
                break
            rr = self.run_round(attempt)
            if rr.stop:
                stop_reason = rr.reason or "stopped"
                if rr.reason == "finished":
                    self.log.info("■ 今日已刷完")
                elif rr.reason == "stopped":
                    self.log.info("■ 已停止")
                break
            if rr.ok:
                ok += 1
                gained += rr.gained
                no_progress = 0
                load_fails = 0
                restart_cycles = 0
                self._prev_loading_stuck = False
            elif rr.reason == "rate_limited":
                attempt -= 1
                if self._rate_limit_enabled():
                    now_rl = time.time()
                    rem_rl = max(1.0, min(32.0, self._rate_limit_until - now_rl))
                    if rem_rl >= 16.0 and (now_rl - self._last_cooldown_restart_ts >= 25.0):
                        self._last_cooldown_restart_ts = now_rl
                        if not self._restart_app(f"触发App防频繁限制（请{rr.wait_sec}秒后再试，重启外星仔清零30s限制）"):
                            if self.stop is not None and self.stop.is_set():
                                stop_reason = "stopped"
                                self.log.info("■ 已停止")
                                break
                        self._rate_limit_until = 0.0
                        continue
                    self.log.info(
                        f"  ⏳ 触发App防频繁限制（请{rr.wait_sec}秒后再试），等待 {int(rem_rl + 0.99)}s 后自动重试…"
                    )
                    if not self._sleep(rem_rl):
                        stop_reason = "stopped"
                        self.log.info("■ 已停止")
                        break
                    self._rate_limit_until = 0.0
                    continue
                wait_s = min(32.0, max(2.0, float(rr.wait_sec or 15) + 1.15))
                self.log.info(
                    f"  ⏳ App防频繁限制（请{rr.wait_sec}秒后再试｜可打开「防频繁」优化），本次等待 {int(wait_s + 0.99)}s…"
                )
                if not self._sleep(wait_s):
                    stop_reason = "stopped"
                    self.log.info("■ 已停止")
                    break
                continue
            elif rr.reason in (
                "loading_timeout",
                "loading_stuck",
                "no_fill",
                "no_target",
                "ad_not_open",
                "external_jump",
                "ad_load_failed",
                "ad_blank_stuck",
                "tap_no_response",
            ):
                load_fails += 1
                is_loading_stuck = rr.reason in ("loading_stuck", "loading_timeout")
                recent_stuck_restart = False
                if is_loading_stuck:
                    now_st = time.time()
                    self._recent_loading_stucks = [
                        ts for ts in self._recent_loading_stucks if now_st - ts <= 300.0
                    ]
                    self._recent_loading_stucks.append(now_st)
                    # 仅在 5 分钟内累计满 4 次 32s 超时或连续达到 load_fail_limit(默认3次) 时重启，
                    # 避免短时间频繁 force-stop 制造「请求未曝光」加重风控。
                    if len(self._recent_loading_stucks) >= 4:
                        recent_stuck_restart = True

                if load_fails >= load_fail_limit or recent_stuck_restart:
                    restart_cycles += 1
                    if restart_cycles > max_restart_cycles:
                        stop_reason = "load_fail_exhausted"
                        self.log.info(
                            f"■ 经 {max_restart_cycles} 次自动重启仍连续广告加载失败，停止（避免空转）"
                        )
                        break
                    restart_reason = (
                        f"5分钟内第 {len(self._recent_loading_stucks)} 次卡在「广告加载中」({rr.reason})"
                        if recent_stuck_restart
                        else f"连续 {load_fails} 次广告加载失败({rr.reason})"
                    )
                    if not self._restart_app(restart_reason):
                        if self.stop is not None and self.stop.is_set():
                            stop_reason = "stopped"
                            self.log.info("■ 已停止")
                            break
                    load_fails = 0
                    self._recent_loading_stucks.clear()
                    self._prev_loading_stuck = False
                    if not self._sleep(4.0):
                        stop_reason = "stopped"
                        self.log.info("■ 已停止")
                        break
                    continue
                if is_loading_stuck:
                    backoff = 3.0 if load_fails == 1 else 10.0
                else:
                    backoff = min(15, 4 * load_fails)
                self.log.info(
                    f"  广告加载失败（{rr.reason}）第{load_fails}/{load_fail_limit}次 → {int(backoff)}s 后重试"
                )
                if not self._sleep(backoff):
                    stop_reason = "stopped"
                    self.log.info("■ 已停止")
                    break
                continue
            elif rr.reason == "non_rewarded_ad":
                self.log.info("  插屏广告已跳过，继续下一轮")
                continue
            else:
                fails += 1
                no_progress += 1
                if no_progress >= self.cfg.policy.no_progress_rounds_stop:
                    stop_reason = "no_progress"
                    self.log.info(f"■ 连续 {no_progress} 轮未到账，停止")
                    break
            if self._rate_limit_enabled():
                gap = random.uniform(
                    max(1.2, self.cfg.policy.round_gap_min),
                    max(1.8, self.cfg.policy.round_gap_max),
                )
            else:
                gap = random.uniform(self.cfg.policy.round_gap_min, self.cfg.policy.round_gap_max)
            self.log.debug(f"冷却 {gap:.1f}s")
            if not self._sleep(gap):
                stop_reason = "stopped"
                self.log.info("■ 已停止")
                break
        summary = {
            "ok": ok,
            "fails": fails,
            "gained": gained,
            "minutes": round((time.time() - t0) / 60, 1),
            "stop_reason": stop_reason,
        }
        self.log.info(
            f"=== 结束 | 成功 {ok} 轮 | 失败 {fails} | 累计 +{gained}s "
            f"| 用时 {summary['minutes']}min ==="
        )
        self.log.event("summary", **summary)
        return summary
