"""广告会话状态机：打开 → 观看（余额轮询到账即退）→ 关闭。

核心策略（相对 v2 的提速点）：
  - **余额轮询**：广告一打开就每 0.5s 查一次 ``remain/duration``，余额一涨立刻判定到账，
    不等 onReward、不等视频播完、不等"挽留窗"；
  - **双保险**：余额不可用时退回 logcat ``onReward()``；
  - **快速关闭**：到账后直接 BACK + 控件树退出按钮，不再走六层 OCR 盲试。
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field

from . import ui
from .adb import LogcatReader
from .balance import BalanceOracle
from .device import AD, DOWNLOAD, LANDING, MAIN, OTHER, Device
from .flows import FlowMonitor


@dataclass
class AdResult:
    opened: bool = False
    rewarded: bool = False
    closed: bool = False
    gained: int = 0
    reason: str = ""
    t_open: float = 0.0
    t_reward: float = 0.0
    t_close: float = 0.0
    wait_sec: int = 0
    loading_seen: bool = False
    reward_req_sent: bool = False
    events: list[str] = field(default_factory=list)


class AdSession:
    # 只有这些 Activity 会发激励奖励（含 GroMore / 穿山甲插件 Stub_Standard_Portrait_Activity）
    REWARDED_ACTIVITIES = (
        "BeiZiNewRewardVideoActivity",
        "WMPortraitActivity",
        "Stub_Standard_Portrait_Activity",
        "Stub_Standard_Activity",
        "TTRewardVideoActivity",
        "RewardVideoActivity",
        "RewardVideoPortraitActivity",
        "PortraitAdActivity",
        "KsRewardVideoActivity",
        "GDTRewardVideoActivity",
    )
    # 这些是插屏/透明/开屏，不给奖励，应立即关闭重试
    INSTANT_NON_REWARDED_ACTIVITIES = (
        "PortraitTransparentAdActivity",
        "SplashActivity",
        "InterstitialActivity",
    )
    NON_REWARDED_ACTIVITIES = (
        "PortraitTransparentAdActivity",
        "SplashActivity",
        "InterstitialActivity",
        "BZDpActivity",
        "BeiZiLandingPageActivity",
        "DownloadAppInfoActivity",
    )
    RATE_LIMIT_RE = re.compile(
        r"(?:频繁请求[，,\s]*请|时间间隔限制[，,\s]*还需等待)\s*(\d+)\s*秒"
    )
    LOAD_FAIL_RE = re.compile(
        r"(?:激励视频(?: ADN)?\s*加载失败|etADFlow\s*设置为\s*NoReward|adSlot为空|detect toast:\[[^\]]*(?:广告加载失败|加载失败|暂无广告))"
    )
    LOADING_BUSY_RE = re.compile(r"激励视频正在加载中")
    AD_REQ_SENT_RE = re.compile(r"开始加载激励视频")
    BLANK_COUNTDOWN_RE = re.compile(
        r"\d+\s*(?:秒|s\b)|\b\d{1,2}:\d{2}\b|奖励将于|观看.*领", re.IGNORECASE
    )
    BLANK_ERROR_WORDS = ("网页无法打开", "无法访问此网站", "net::ERR_", "加载失败", "页面出错", "证书错误")
    BLANK_CONTENT_WORDS = ("下载", "立即", "查看", "详情", "跳过", "继续", "免费", "打开", "领取", "安装", "购买", "进入")
    REWARD_EARNED_WORDS = ("已获得奖励", "已经获得奖励", "奖励已领取", "已领取奖励", "奖励已发放", "恭喜获得奖励")
    REWARD_PENDING_WORDS = ("再看", "还需", "即可获得", "后获得", "后可领", "后领", "秒后")
    BROWSER_PKG_TOKENS = (
        "chrome",
        "browser",
        "chromium",
        "ucmobile",
        "quark",
        "sogou",
        "mtt",
        "via",
        "opera",
        "firefox",
        "edge",
    )
    SYSTEM_KEEP_PKGS = (
        "android",
        "com.android.systemui",
        "com.android.launcher",
        "com.android.launcher3",
        "com.netease.mumu.launcher",
        "com.android.permissioncontroller",
        "com.android.packageinstaller",
    )

    def __init__(self, dev: Device, cfg, log, logcat: LogcatReader, oracle: BalanceOracle,
                 stop_event=None, adb=None, flows: FlowMonitor | None = None):
        self.dev = dev
        self.cfg = cfg
        self.log = log
        self.logcat = logcat
        self.oracle = oracle
        self.stop = stop_event
        self.adb = adb
        self.flows = flows
        self.last_activity = ""
        self.last_open_reason = ""
        self.last_wait_sec = 0
        self.last_loading_seen = False
        self.last_reward_req_sent = False
        self.last_force_stopped_at: float = 0.0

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

    @classmethod
    def _is_browser_pkg(cls, pkg: str) -> bool:
        low = (pkg or "").strip().lower()
        if not low or low in cls.SYSTEM_KEEP_PKGS or "launcher" in low:
            return False
        return any(tok in low for tok in cls.BROWSER_PKG_TOKENS)

    def _escape_external_app(self, to_main: bool = False) -> str:
        """从浏览器/微信中转页/外部应用或外星仔设置页快速切回广告或主页，避免死按 BACK 卡死。"""
        self.dev.key(4)
        if not self._sleep(0.35):
            return self.dev.screen_state(use_cache=False)
        st = self.dev.screen_state(use_cache=False)
        if st == MAIN or (not to_main and st == AD):
            return st

        cur = self.dev.app_current()
        pkg = (cur.get("package") or "").strip()

        if pkg == self.cfg.app_package:
            # 位于外星仔内部非广告页（如 PCSettingActivity）
            if to_main and self.adb is not None:
                try:
                    self.adb.shell(
                        "am", "start", "-n", self.cfg.main_activity,
                        "--activity-clear-top", timeout=10,
                    )
                except Exception:
                    self.dev.key(4)
            else:
                self.dev.key(4)
            self._sleep(0.35)
            return self.dev.screen_state(use_cache=False)

        if self.adb is not None:
            # 1) 若跳进了系统浏览器/Chrome（多标签重定向按 BACK 退不出），直接强停该浏览器立刻露回底层广告页
            if self._is_browser_pkg(pkg):
                try:
                    self.adb.shell("am", "force-stop", pkg, timeout=8)
                except Exception as e:
                    self.log.debug(f"关闭外部浏览器({pkg})异常: {e!r}")
                if not self._sleep(0.35):
                    return self.dev.screen_state(use_cache=False)
                st = self.dev.screen_state(use_cache=False)
                if st == MAIN or (not to_main and st == AD):
                    return st

            # 2) 拉回外星仔：to_main=True 清栈回主页；观看广告中途则仅将外星仔任务栈唤回前台（保留底层广告）
            try:
                if to_main:
                    self.adb.shell(
                        "am", "start", "-n", self.cfg.main_activity,
                        "--activity-clear-top", timeout=10,
                    )
                else:
                    self.adb.shell(
                        "monkey", "-p", self.cfg.app_package,
                        "-c", "android.intent.category.LAUNCHER", "1",
                        timeout=8,
                    )
            except Exception as e:
                self.log.debug(f"唤回外星仔异常: {e!r}")
            self._sleep(0.4)
        return self.dev.screen_state(use_cache=False)

    def _scan_open_logcat(self, seq0: int) -> tuple[str, int]:
        """扫描点击后的新增 logcat，识别防频繁冷却 Toast、整轮加载失败与加载中状态。"""
        if self.logcat is None:
            return "", 0
        try:
            lines = self.logcat.lines_since(seq0)
        except Exception:
            return "", 0
        age_fn = getattr(self.logcat, "_age_seconds", None)
        rate_wait = 0
        load_failed = False
        loading_busy = False
        for ln in lines:
            dev_time = getattr(ln, "device_time", "")
            if callable(age_fn) and dev_time:
                try:
                    if age_fn(dev_time) > 15.0:
                        continue
                except Exception:
                    pass
            raw = getattr(ln, "raw", str(ln))
            rm = self.RATE_LIMIT_RE.search(raw)
            if rm:
                rate_wait = max(rate_wait, max(1, int(rm.group(1))))
                continue
            if self.AD_REQ_SENT_RE.search(raw):
                self.last_reward_req_sent = True
            if self.LOAD_FAIL_RE.search(raw):
                load_failed = True
                continue
            if self.LOADING_BUSY_RE.search(raw):
                loading_busy = True
        if rate_wait > 0:
            return "rate_limited", rate_wait
        if load_failed:
            return "ad_load_failed", 0
        if loading_busy:
            return "loading_busy", 0
        return "", 0

    # ------------------------------------------------------------ 打开
    def wait_open(self, timeout: float, pre_tap_seq: int | None = None) -> bool:
        """等广告 Activity 出现，并在停留在 MainActivity 时尽早识别防频繁拦截与加载失败。

        优先识别激励类 Activity；如果先看到落地页/下载页，最多再等 2s，
        看它是否跳回激励视频（避免把"落地页 -> 激励视频"误判成非激励）。
        """
        self.last_open_reason = ""
        self.last_wait_sec = 0
        self.last_loading_seen = False
        self.last_reward_req_sent = False
        self.last_force_stopped_at = 0.0
        seq0 = pre_tap_seq if pre_tap_seq is not None else self.logcat.seq
        t0 = time.time()
        fallback = ""
        fallback_since: float | None = None
        loading_since: float | None = None
        other_since: float | None = None
        other_escapes = 0
        last_ui_check = 0.0
        not_loading_after_loading = 0
        # 穿山甲 GroMore 聚合瀑布流（PC 激励位 103334281）总超时为 30000ms；
        # 设为 32s：正常秒开（~2s）零影响，慢广告（15~28s）不被拦腰掐死，
        # 且全源失败导致 App UI 假死转圈时刚好在底层 30s 自动解锁后再原地重试，避免无效补点撞锁。
        loading_stuck_sec = 32.0

        while time.time() - t0 < timeout:
            if self.stop is not None and self.stop.is_set():
                self.last_open_reason = "stopped"
                return False
            now = time.time()
            st = self.dev.screen_state(use_cache=False)
            if st in (AD, LANDING):
                other_since = None
                self._scan_open_logcat(seq0)
                act = self.dev.activity_full()
                if any(k in act for k in self.REWARDED_ACTIVITIES):
                    self.last_activity = act
                    self.last_open_reason = "opened"
                    return True
                # 透明插屏/开屏绝不会跳回激励视频，直接秒切出重试（省 2.0s 空等）
                if any(k in act for k in self.INSTANT_NON_REWARDED_ACTIVITIES):
                    self.last_activity = act
                    self.last_open_reason = "opened"
                    return True
                if not fallback:
                    fallback = act
                    fallback_since = now
                if fallback_since is not None and now - fallback_since >= 2.0:
                    self.last_activity = fallback
                    self.last_open_reason = "opened"
                    return True
            else:
                fallback = ""
                fallback_since = None
                if st == OTHER:
                    if other_since is None:
                        other_since = now
                    elif now - other_since >= 1.2:
                        other_escapes += 1
                        cur_pkg = (self.dev.app_current().get("package") or "").strip()
                        self.log.info(
                            f"  ⚠ 检测到跳转外部页面/浏览器（{cur_pkg or 'OTHER'}，第{other_escapes}次），自动切回外星仔"
                        )
                        st_after = self._escape_external_app(to_main=False)
                        other_since = None
                        if st_after in (AD, LANDING):
                            continue
                        if other_escapes >= 2 and st_after == OTHER:
                            self._escape_external_app(to_main=True)
                            self.last_open_reason = "external_jump"
                            return False
                else:
                    other_since = None
                sig, wait_s = self._scan_open_logcat(seq0)
                if sig == "rate_limited":
                    self.last_open_reason = "rate_limited"
                    self.last_wait_sec = wait_s
                    return False
                if sig == "ad_load_failed":
                    self.last_open_reason = "ad_load_failed"
                    return False
                if sig == "loading_busy":
                    self.last_loading_seen = True
                    loading_since = loading_since or now

                ui_interval = 1.0 if not_loading_after_loading > 0 else 1.3
                should_check_main = (
                    st == MAIN
                    and now - t0 >= 1.2
                    and (
                        now - last_ui_check >= ui_interval
                        or (not self.last_loading_seen and now - t0 >= 4.0)
                    )
                )
                if should_check_main:
                    last_ui_check = now
                    cur_page = ui.parse_main_page(self.dev.dump(retry=0), self.cfg)
                    if cur_page is not None:
                        if cur_page.finished and cur_page.target is None and not cur_page.loading:
                            self.last_open_reason = "finished"
                            return False
                        if cur_page.loading:
                            self.last_loading_seen = True
                            loading_since = loading_since or now
                            not_loading_after_loading = 0
                            stuck_for = now - loading_since
                            if stuck_for >= loading_stuck_sec:
                                self.last_open_reason = "loading_stuck"
                                self.snapshot("loading_stuck")
                                return False
                        else:
                            if self.last_loading_seen:
                                not_loading_after_loading += 1
                                if not_loading_after_loading >= 2:
                                    self.last_open_reason = "ad_load_failed"
                                    return False
                            elif now - t0 >= 4.0:
                                sig2, wait_s2 = self._scan_open_logcat(seq0)
                                if sig2 == "rate_limited":
                                    self.last_open_reason = "rate_limited"
                                    self.last_wait_sec = wait_s2
                                    return False
                                if sig2 == "ad_load_failed":
                                    self.last_open_reason = "ad_load_failed"
                                    return False
                                self.last_open_reason = "tap_no_response"
                                return False

            if not self._sleep(0.2):
                self.last_open_reason = "stopped"
                return False

        if fallback:
            self.last_activity = fallback
            self.last_open_reason = "opened"
            return True
        self.last_open_reason = "ad_not_open"
        self.snapshot("ad_not_open")
        return False

    # ------------------------------------------------------------ 观看（到账即退）
    def _ad_kind(self, activity: str) -> str:
        """按 Activity 归类：rewarded / non_rewarded / unknown。"""
        act = activity or ""
        if any(k in act for k in self.REWARDED_ACTIVITIES):
            return "rewarded"
        if any(k in act for k in self.NON_REWARDED_ACTIVITIES):
            return "non_rewarded"
        return "unknown"

    def watch_until_reward(self, baseline: int | None, timeout: float) -> tuple[bool, int, str]:
        """等待奖励到账。

        三类信号（按可信度）：
          1) 新鲜 onReward()（设备时间 15s 内）—— 权威
          2) 余额上涨，但必须满足：基线已稳定(开广告前静默 2s) + 已观看 >= 8s
             （防"上一轮延迟到账"被误算到本轮）
          3) 广告自然关闭 + 余额确实上涨
        绝不在不满足上述条件时因为余额变动而提前退出。
        """
        t0 = time.time()
        seq0 = self.logcat.seq
        flow_start = -1
        if self.flows is not None and self.flows.available:
            flow_start = self.flows.mark()
        patterns = self.cfg.reward_logcat_patterns
        flows_active = flow_start >= 0 and self.flows is not None
        min_balance_elapsed = 12.0 if flows_active else 10.0
        balance_poll_interval = 2.0 if flows_active else 1.2
        last_balance_poll = 0.0
        last_seen = baseline
        consec_detours = 0
        total_detours = 0
        ad_stable_since: float | None = None
        hint_logged = False
        last_priv_check = 0.0
        last_priv_dismiss = 0.0
        priv_dismisses = 0
        last_blank_check = 0.0
        blank_hits = 0
        endcard_hits = 0
        instant_exit = bool(getattr(self.cfg.policy, "instant_exit", True))
        is_beizi = "BeiZi" in (self.last_activity or "")
        self.log.debug(f"开始观看：baseline={baseline}s，最长 {timeout:.0f}s")

        while time.time() - t0 < timeout:
            if self.stop is not None and self.stop.is_set():
                return False, 0, "stopped"
            now = time.time()
            elapsed = now - t0

            # 探针与拦截窗治理：仅对 BeiZi 广告在 6.5s 后定期 dump 检查「浏览5秒 提前领奖」弹窗
            # 实测弹窗在 8.3~9.1s 弹出，0~6s 不做无意义 dump；非 BeiZi 不做 dump（防止阻塞 20s+）
            if (
                is_beizi
                and elapsed >= 6.5
                and now - last_priv_check >= 2.0
                and (priv_dismisses == 0 or now - last_priv_dismiss >= 6.0)
            ):
                last_priv_check = now
                _nodes = self.dev.dump(retry=0)
                if _nodes:
                    if not hint_logged:
                        _h = ui.has_reward_hint(_nodes, self.cfg)
                        if _h:
                            hint_logged = True
                            self.log.event("hint_seen", elapsed=round(time.time() - t0, 2), hint=_h)
                            self.log.debug(f"挽留窗「{_h}」出现 @ {time.time() - t0:.1f}s")
                    if priv_dismisses < 3 and now - last_priv_dismiss >= 6.0:
                        priv_btn = self._find_privilege_cancel(_nodes)
                        if priv_btn:
                            priv_dismisses += 1
                            last_priv_dismiss = now
                            self.log.info(f"  关闭「提前领奖」拦截窗继续播放（第{priv_dismisses}次 @ {time.time() - t0:.1f}s）")
                            self.log.event("privilege_dismissed", elapsed=round(time.time() - t0, 2),
                                           count=priv_dismisses, x=priv_btn[0], y=priv_btn[1])
                            self.dev.click(priv_btn[0], priv_btn[1])
                            if not self._sleep(0.3):
                                return False, 0, "stopped"

            # 0) 抓包：本轮的 reward_video/reward 校验（最早、最干净，无需再阻塞查余额，直接退回主页终验）
            if flows_active and self.flows is not None:
                rec = self.flows.scan(flow_start)
                if rec is not None:
                    el_now = time.time() - t0
                    self.log.event("reward_verify", elapsed=round(el_now, 2),
                                   path=(rec.get("path") or "")[:90])
                    self.log.info(f"  ★ 抓包确认奖励校验 @ {el_now:.1f}s")
                    return True, 0, "reward_verify"

            # 1) 权威信号（直接退出，回主页做时长与阶段真值终验）
            hit = self.logcat.wait_for(patterns, seq0, timeout=0.12, max_age=15)
            if hit is not None:
                el_now = time.time() - t0
                self.log.event("on_reward", elapsed=round(el_now, 2), raw=hit.raw[:120])
                self.log.info(f"  ★ 回调确认 onReward @ {el_now:.1f}s")
                return True, 0, "onReward"

            # 2) 余额上涨（节流轮询，绝不阻塞抓包/logcat 秒级触发；仍须回主页 UI 终验）
            now2 = time.time()
            if (
                instant_exit
                and self.oracle.available
                and baseline is not None
                and (now2 - t0) >= min_balance_elapsed
                and (now2 - last_balance_poll) >= balance_poll_interval
            ):
                last_balance_poll = now2
                r = self.oracle.query()
                if r.ok:
                    el_now = time.time() - t0
                    if r.remain > baseline:
                        self.log.event("balance_up", elapsed=round(el_now, 2),
                                       baseline=baseline, now=r.remain)
                        self.log.info(f"  余额上涨 {baseline} -> {r.remain} @ {el_now:.1f}s")
                        return True, r.remain - baseline, "balance"
                    if last_seen is not None and r.remain != last_seen:
                        self.log.debug(f"余额波动 {last_seen} -> {r.remain} @ {el_now:.1f}s（不退出）")
                        last_seen = r.remain

            st = self.dev.screen_state()

            # 2.5) 非贝兹广告（如 Sigmob PortraitAdActivity）白屏/错误页卡死提前脱离 + 结束页自动触发关闭结算：
            # 仅在前台仍处于 AD、已观看 >=26s 时每 5s 做一次控件检查（零额外 dump 开销）。
            if st != AD:
                blank_hits = 0
                endcard_hits = 0
            elif not is_beizi and elapsed >= 26.0 and time.time() - last_blank_check >= 5.0:
                if self.oracle.available and baseline is not None:
                    rb = self.oracle.query()
                    if rb.ok and rb.remain is not None and rb.remain > baseline:
                        el_now = time.time() - t0
                        self.log.event("balance_up", elapsed=round(el_now, 2),
                                       baseline=baseline, now=rb.remain)
                        self.log.info(f"  余额上涨 {baseline} -> {rb.remain} @ {el_now:.1f}s")
                        return True, rb.remain - baseline, "balance"
                _bnodes = self.dev.dump(retry=0)
                last_blank_check = time.time()
                if self._is_blank_ad_ui(_bnodes):
                    endcard_hits = 0
                    blank_hits += 1
                    if blank_hits >= 2:
                        # dump 耗时期间可能刚好完成发奖，退出前复核所有权威信号
                        if flows_active and self.flows is not None:
                            rec2 = self.flows.scan(flow_start)
                            if rec2 is not None:
                                el_now = time.time() - t0
                                self.log.event("reward_verify", elapsed=round(el_now, 2),
                                               path=(rec2.get("path") or "")[:90])
                                self.log.info(f"  ★ 抓包确认奖励校验 @ {el_now:.1f}s")
                                return True, 0, "reward_verify"
                        hit2 = self.logcat.wait_for(patterns, seq0, timeout=0.05, max_age=15)
                        if hit2 is not None:
                            el_now = time.time() - t0
                            self.log.event("on_reward", elapsed=round(el_now, 2), raw=hit2.raw[:120])
                            self.log.info(f"  ★ 回调确认 onReward @ {el_now:.1f}s")
                            return True, 0, "onReward"
                        if self.oracle.available and baseline is not None:
                            rb2 = self.oracle.query()
                            if rb2.ok and rb2.remain is not None and rb2.remain > baseline:
                                el_now = time.time() - t0
                                self.log.event("balance_up", elapsed=round(el_now, 2),
                                               baseline=baseline, now=rb2.remain)
                                self.log.info(f"  余额上涨 {baseline} -> {rb2.remain} @ {el_now:.1f}s")
                                return True, rb2.remain - baseline, "balance"
                        el_now = time.time() - t0
                        self.snapshot("blank_ad", {"elapsed": round(el_now, 1), "activity": self.last_activity})
                        self.log.info(f"  ⚠ 检测到广告页白屏卡死（@ {el_now:.1f}s），提前退出重试")
                        self.log.event("ad_blank_stuck", elapsed=round(el_now, 2), activity=self.last_activity)
                        return False, 0, "ad_blank_stuck"
                else:
                    blank_hits = 0
                    # Sigmob 等无 reward_video/reward 渠道：检测到「已获得奖励」或 36s+ 无倒计时结束页（连续 2 次确认）
                    # 提前走 close() 点击真实关闭按钮触发结算上报，避免白等满 110s 超时
                    earned_ui = self._has_reward_earned_ui(_bnodes)
                    endcard_ui = (not earned_ui) and elapsed >= 36.0 and self._is_finished_endcard_ui(_bnodes)
                    if earned_ui:
                        endcard_hits = 2
                    elif endcard_ui:
                        endcard_hits += 1
                    else:
                        endcard_hits = 0
                    if endcard_hits >= 2:
                        if flows_active and self.flows is not None:
                            rec3 = self.flows.scan(flow_start)
                            if rec3 is not None:
                                el_now = time.time() - t0
                                self.log.event("reward_verify", elapsed=round(el_now, 2),
                                               path=(rec3.get("path") or "")[:90])
                                self.log.info(f"  ★ 抓包确认奖励校验 @ {el_now:.1f}s")
                                return True, 0, "reward_verify"
                        hit3 = self.logcat.wait_for(patterns, seq0, timeout=0.05, max_age=15)
                        if hit3 is not None:
                            el_now = time.time() - t0
                            self.log.event("on_reward", elapsed=round(el_now, 2), raw=hit3.raw[:120])
                            self.log.info(f"  ★ 回调确认 onReward @ {el_now:.1f}s")
                            return True, 0, "onReward"
                        if self.oracle.available and baseline is not None:
                            rb3 = self.oracle.query()
                            if rb3.ok and rb3.remain is not None and rb3.remain > baseline:
                                el_now = time.time() - t0
                                self.log.event("balance_up", elapsed=round(el_now, 2),
                                               baseline=baseline, now=rb3.remain)
                                self.log.info(f"  余额上涨 {baseline} -> {rb3.remain} @ {el_now:.1f}s")
                                return True, rb3.remain - baseline, "balance"
                        el_now = time.time() - t0
                        tag_msg = "检测到广告页「已获得奖励」" if earned_ui else "广告播放完毕停留在结束页"
                        self.log.info(f"  ★ {tag_msg}（@ {el_now:.1f}s），执行关闭触发结算")
                        self.log.event("ad_endcard_ready", elapsed=round(el_now, 2),
                                       earned_ui=earned_ui, activity=self.last_activity)
                        return False, 0, "ad_endcard_ready"

            # 3) 广告中途跳落地页/下载页/外部浏览器 -> 快速关闭/强停浏览器切回广告（不再对着浏览器死按 BACK）
            if st in (LANDING, DOWNLOAD, OTHER):
                ad_stable_since = None
                consec_detours += 1
                total_detours += 1
                if consec_detours <= 5 and total_detours <= 10:
                    if st == OTHER:
                        cur_pkg = (self.dev.app_current().get("package") or "").strip()
                        self.log.info(
                            f"  ⚠ 广告中途跳转外部应用/浏览器（{cur_pkg or 'OTHER'}，第{total_detours}次），自动切回广告"
                        )
                        self._escape_external_app(to_main=False)
                        continue
                    self.log.debug(
                        f"中途跳转 {st} -> 返回广告（连续{consec_detours}/累计{total_detours}）"
                    )
                    if st == DOWNLOAD:
                        db = self._find_download_close(self.dev.dump(retry=0))
                        if db:
                            self.dev.click(db[0], db[1])
                        else:
                            self.dev.key(4)
                    else:
                        self.dev.key(4)
                    if not self._sleep(0.25):
                        return False, 0, "stopped"
                    wait_ad_end = time.time() + 0.85
                    while time.time() < wait_ad_end:
                        if self.dev.screen_state(use_cache=False) in (AD, MAIN):
                            break
                        if not self._sleep(0.15):
                            return False, 0, "stopped"
                    continue
                self.snapshot("detour_loop", {"consec_detours": consec_detours, "total_detours": total_detours, "state": st})
                return False, 0, "detour_loop"

            if st == AD:
                if ad_stable_since is None:
                    ad_stable_since = now
                elif now - ad_stable_since >= 4.0:
                    consec_detours = 0

            # 4) 广告自己关闭
            if st == MAIN:
                if self.oracle.available and baseline is not None:
                    r = self.oracle.query()
                    if r.ok and r.remain > baseline:
                        self.log.event("auto_close_balance", elapsed=round(elapsed, 2),
                                       gained=r.remain - baseline)
                        return True, r.remain - baseline, "auto_closed+balance"
                return False, 0, "auto_closed_no_gain"

            if not self._sleep(0.15):
                return False, 0, "stopped"
        self.snapshot("watch_timeout", {"elapsed": round(time.time() - t0, 1)})
        return False, 0, "timeout"

    # ------------------------------------------------------------ 关闭
    # 安全退出词：这些是"真退出"按钮；「残忍离开」单独放最后，因为实测它会先跳落地页。
    SAFE_EXIT = ("已经获得奖励", "放弃奖励", "坚持退出", "跳过广告", "跳过")
    AD_WORDS = ("广告", "奖励", "领奖", "残忍", "坚持", "放弃", "关闭", "退出", "离开", "跳过")

    # 逆向自 BeiZiNewRewardVideoActivity 的真实关闭控件 ID（按优先级）
    CLOSE_IDS = (
        "close_btn",                                   # Sigmob 互动广告的右上 X
        "beizi_reward_video_ad_end_car_close_tv",      # 顶栏关闭 -> q() -> c() -> finish()
        "beizi_reward_video_quit_dialog_close_ad_tv",  # 挽留弹窗关闭广告 -> p() -> o() -> h() -> c()
        "beizi_reward_video_ad_get_rewards_close_tv",  # 领奖弹窗关闭
    )

    def _is_blank_ad_ui(self, nodes) -> bool:
        """判定广告页是否卡在纯白 WebView（过滤系统状态栏噪声，避开纯数字倒计时）。"""
        if not nodes:
            return False
        app_nodes = [n for n in nodes if not ui._is_system_noise(n)]
        labels = [n.label.replace("\n", "").strip() for n in app_nodes if (n.label or "").strip()]
        joined = " ".join(labels)
        if self.BLANK_COUNTDOWN_RE.search(joined) or any(re.fullmatch(r"\d{1,2}", t) for t in labels):
            return False
        if any(err in joined for err in self.BLANK_ERROR_WORDS):
            return True
        if len(labels) <= 4:
            has_shell = any(
                ("反馈" in t or "关闭" in t or "×" in t or t.lower() == "x")
                for t in labels
            ) or any(
                n.rid.endswith(cid) or "close" in n.rid.lower() or "feedback" in n.rid.lower()
                for n in app_nodes for cid in self.CLOSE_IDS
            )
            has_body = any(w in joined for w in self.BLANK_CONTENT_WORDS)
            if has_shell and not has_body:
                return True
        return False

    def _has_active_countdown_ui(self, nodes) -> bool:
        if not nodes:
            return False
        app_nodes = [n for n in nodes if not ui._is_system_noise(n)]
        labels = [n.label.replace("\n", "").strip() for n in app_nodes if (n.label or "").strip()]
        joined = " ".join(labels)
        if self.BLANK_COUNTDOWN_RE.search(joined):
            return True
        if any(re.fullmatch(r"\d{1,2}", t) for t in labels):
            return True
        if any(w in joined for w in self.REWARD_PENDING_WORDS):
            return True
        return False

    def _has_reward_earned_ui(self, nodes) -> bool:
        """检测 Sigmob 等渠道已出现明确的「已获得奖励」提示且已无倒计时。"""
        if not nodes or self._has_active_countdown_ui(nodes):
            return False
        app_nodes = [n for n in nodes if not ui._is_system_noise(n)]
        joined = " ".join(n.label.replace("\n", "").strip() for n in app_nodes if (n.label or "").strip())
        return any(w in joined for w in self.REWARD_EARNED_WORDS)

    def _is_finished_endcard_ui(self, nodes) -> bool:
        """检测非贝兹广告已无任何倒计时且右上角出现可点关闭按钮（静默结束页）。"""
        if not nodes or self._has_active_countdown_ui(nodes):
            return False
        return self._find_close_button(nodes) is not None

    def _find_privilege_cancel(self, nodes):
        """仅匹配「浏览5秒 提前领奖」拦截弹窗的取消按钮（继续播放广告，不点提前领奖）。"""
        if not nodes:
            return None
        for n in nodes:
            if n.rid.endswith("beizi_reward_video_cancel_privilege_dialog_tv"):
                return n.cx, n.cy, n.label or "cancel_privilege"
        return None

    def _find_close_x(self, nodes):
        """找右上角关闭 X。

        实测广告顶栏是一个复合文本节点：``观看20秒广告领取奖励 ｜ 关闭广告``，
        ``clickable=false``，中心点落在文字上。真正的 X 在这个节点的**右端**，
        所以用 (x2 - 40, cy) 作为点击点。
        """
        if not nodes:
            return None
        for n in nodes:
            label = (n.text or n.desc).replace("\n", "")
            if "关闭广告" in label and n.bounds[2] > n.bounds[0]:
                x1, y1, x2, y2 = n.bounds
                if (y2 - y1) < 200:          # 排除整屏大节点
                    return max(x1 + 20, x2 - 40), n.cy, label.strip()
        return None

    def _find_close_button(self, nodes):
        """按 resource-id 精确找关闭按钮，并保留几何与顶栏文本兜底。

        静态逆向结论（BeiZiNewRewardVideoActivity）：
          onKeyDown 吞掉 BACK(4)/HOME(3)          -> 按键永远关不掉
          quit_dialog_quit_tv（残忍离开）没绑监听 -> 点了是空操作
          ad_end_car_close_tv -> r.onClick -> q() -> c() -> finish()   <- 唯一稳妥出口
        """
        if not nodes:
            return None
        for want in self.CLOSE_IDS:
            for n in nodes:
                if n.rid.endswith(want):
                    return n.cx, n.cy, want
        # 几何兜底：右上角小尺寸可点击节点 = 关闭 X（无 ID 的广告）
        W = max((n.bounds[2] for n in nodes), default=1080) or 1080
        H = max((n.bounds[3] for n in nodes), default=1920) or 1920
        for n in nodes:
            if not n.clickable:
                continue
            x1, y1, x2, y2 = n.bounds
            if (x1 >= W * 0.6 and y2 <= H * 0.16
                    and (x2 - x1) <= W * 0.3 and (y2 - y1) <= H * 0.12):
                return n.cx, n.cy, n.rid or "top-right-x"

        # 文本兜底（不同广告模板 ID 可能不同），优先选最靠上的顶栏节点
        best = None
        for n in nodes:
            label = (n.text or n.desc).replace("\n", "")
            if "关闭广告" not in label:
                continue
            x1, y1, x2, y2 = n.bounds
            w, h = x2 - x1, y2 - y1
            if w < 40 or h > 260:
                continue
            if w > 300:
                px, py = max(x1 + 20, x2 - 70), (y1 + y2) // 2
            else:
                px, py = (x1 + x2) // 2, (y1 + y2) // 2
            if best is None or y1 < best[2]:
                best = (px, py, y1, label.strip())
        if best:
            return best[0], best[1], best[3]
        return None

    def _find_safe_exit(self, nodes):
        """已经获得奖励 / 放弃奖励 / 坚持退出 —— 真退出按钮。"""
        if not nodes:
            return None
        for kw in self.SAFE_EXIT:
            for n in nodes:
                label = n.text or n.desc
                if kw in label and not any(l in label for l in self.cfg.ad_lure_keywords):
                    return n.cx, n.cy, label.strip()
        return None

    # ------------------------------------------------------------ 卡死现场
    def snapshot(self, tag: str, extra: dict | None = None) -> str:
        """卡死现场抓取：截图 + 原始控件树 + 元信息，供离线逆向。"""
        try:
            import json
            from datetime import datetime
            from .config import app_root
            out_dir = app_root() / "shots"
            out_dir.mkdir(parents=True, exist_ok=True)
            base = out_dir / f"stuck_{tag}_{datetime.now():%Y%m%d_%H%M%S}"
            try:
                png = self.dev.screenshot_png()
                if png:
                    base.with_suffix(".png").write_bytes(png)
            except Exception:
                pass
            try:
                xml = self.dev.dump_xml()
                if xml:
                    base.with_suffix(".xml").write_text(xml, encoding="utf-8")
            except Exception:
                pass
            nodes = self.dev.dump(retry=0)
            labels = [n.label.replace("\n", "")[:40] for n in nodes if n.label][:20] if nodes else []
            meta = {
                "tag": tag,
                "ts": round(time.time(), 3),
                "activity": self.dev.activity_full(),
                "state": self.dev.screen_state(use_cache=False),
                "labels": labels,
                **(extra or {}),
            }
            base.with_suffix(".json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            self.log.event("stuck_snapshot", tag=tag, activity=meta["activity"],
                           state=meta["state"], labels=labels[:8])
            return str(base)
        except Exception as e:
            self.log.debug(f"snapshot 失败: {e!r}")
            return ""

    def _classify(self, nodes) -> str:
        """页面归类：CLOSE / RETENTION / BLANK / UNKNOWN。

        CLOSE      有「关闭广告」按钮（截图里的正确出口）
        RETENTION  有「已经获得奖励/放弃奖励/坚持退出」
        BLANK      空白页（点残忍离开后出现，只有状态栏，ESC 可退）
        """
        if not nodes:
            return "EMPTY"
        labels = [n.label.replace("\n", "") for n in nodes if n.label]
        joined = " ".join(labels)
        if any(n.rid.endswith(rid) for n in nodes for rid in self.CLOSE_IDS):
            return "CLOSE"
        if "关闭广告" in joined:
            return "CLOSE"
        if any(k in joined for k in ("已经获得奖励", "放弃奖励", "坚持退出")):
            return "RETENTION"
        if not any(w in joined for w in self.AD_WORDS) and len(labels) <= 8:
            return "BLANK"
        return "UNKNOWN"

    # 下载页/落地页的真实关闭控件（逆向所得）
    DOWNLOAD_CLOSE_IDS = ("beizi_download_appinfo_back", "dp_close_iv")

    def _find_download_close(self, nodes):
        if not nodes:
            return None
        for want in self.DOWNLOAD_CLOSE_IDS:
            for n in nodes:
                if n.rid.endswith(want):
                    return n.cx, n.cy, want
        return None

    def close(self, deadline: float) -> bool:
        """按页面类型分别处理（全部来自静态逆向）。

        页面        正确退出方式
        ----------  ---------------------------------------------
        AD          beizi_reward_video_ad_end_car_close_tv -> q()->c()->finish()
                    （BACK/HOME 被 onKeyDown 吞掉，ESC 无处理）
        DOWNLOAD    beizi_download_appinfo_back -> finish()
                    （DownloadAppInfoActivity 未重写 onBackPressed，BACK 可用）
        BZDp        dp_close_iv -> a()->finish()；BACK 会先 goBack
        LANDING     BACK

        防绕圈：点位导致跳下载页就拉黑；累计 2 次下载页 / 连续 3 次同状态 -> fast_return。
        """
        attempts = self.cfg.policy.close_attempts
        history = []
        banned = set()
        click_counts: dict[tuple[int, int], int] = {}
        download_hits = 0

        for i in range(attempts):
            if self.stop is not None and self.stop.is_set():
                return False
            if time.time() > deadline:
                break
            st = self.dev.screen_state(use_cache=False)
            if st == MAIN:
                return True

            # ---------- 下载页 / 落地页 / 外部浏览器 ----------
            if st in (LANDING, DOWNLOAD, OTHER):
                download_hits += 1
                if st == OTHER:
                    self.log.debug(f"关闭{i+1}: 跳至外部页/浏览器 -> 切回")
                    st_esc = self._escape_external_app(to_main=False)
                    if st_esc == MAIN:
                        return True
                    history.append(st)
                    if download_hits >= 2 or st_esc == OTHER:
                        self.snapshot("external_close_loop", {"download_hits": download_hits, "state": st_esc})
                        self.log.info("  关闭时跳外部浏览器 -> 快速回主页")
                        return self.fast_return()
                    continue
                nodes = self.dev.dump(retry=0)
                db = self._find_download_close(nodes)
                if db:
                    self.log.debug(f"关闭{i+1}: {st} 点「{db[2]}」")
                    self.dev.click(db[0], db[1])
                else:
                    # 这些页面没有吞 BACK，用 BACK(4) 而不是 ESC(111)
                    self.log.debug(f"关闭{i+1}: {st} -> BACK")
                    self.dev.key(4)
                if not self._sleep(0.45):
                    return False
                history.append(st)
                if download_hits >= 2:
                    self.snapshot("download_loop", {"download_hits": download_hits, "state": st})
                    self.log.info("  两次跳下载页 -> 快速回主页")
                    return self.fast_return()
                continue

            # ---------- 广告页 ----------
            nodes = self.dev.dump(retry=0)
            kind = self._classify(nodes)
            history.append(kind)
            if len(history) >= 3 and len(set(history[-3:])) == 1:
                self.snapshot("close_stuck", {"kind": kind, "history": history[-6:]})
                self.log.info(f"  关闭连续3次卡在 {kind} -> 快速回主页")
                return self.fast_return()

            if kind == "CLOSE":
                btn = self._find_close_button(nodes)
                if btn:
                    pkey = (round(btn[0] / 20), round(btn[1] / 20))
                    if pkey not in banned:
                        click_counts[pkey] = click_counts.get(pkey, 0) + 1
                        self.log.debug(f"关闭{i+1}: 点关闭广告({btn[0]},{btn[1]})")
                        self.dev.click(btn[0], btn[1])
                        if not self._sleep(0.45):
                            return False
                        st_after = self.dev.screen_state(use_cache=False)
                        if st_after == MAIN:
                            return True
                        if st_after in (LANDING, DOWNLOAD, OTHER):
                            banned.add(pkey)
                            self.log.debug(f"  点位{pkey} 跳{st_after} -> 拉黑")
                            if st_after == OTHER:
                                if self._escape_external_app(to_main=False) == MAIN:
                                    return True
                        elif click_counts[pkey] >= 2:
                            banned.add(pkey)
                            self.log.debug(f"  点位{pkey} 连点2次无效 -> 拉黑")
                        continue
                # 按钮被拉黑或不存在 -> 直接快速回主页（别在 WebView 上乱点）
                self.log.info("  关闭按钮不可用 -> 快速回主页")
                return self.fast_return()

            if kind == "RETENTION":
                btn = self._find_safe_exit(nodes)
                if btn:
                    pkey = (round(btn[0] / 20), round(btn[1] / 20))
                    if pkey not in banned:
                        self.log.debug(f"关闭{i+1}: 点「{btn[2]}」")
                        self.dev.click(btn[0], btn[1])
                        if not self._sleep(0.45):
                            return False
                        if self.dev.screen_state() in (LANDING, DOWNLOAD):
                            banned.add(pkey)
                        continue
                self.dev.key(111)
                if not self._sleep(0.35):
                    return False
                continue

            if kind == "BLANK":
                self.dev.key(4)
                if not self._sleep(0.4):
                    return False
                continue

            self.dev.key("back")
            if not self._sleep(0.3):
                return False
        return self.dev.screen_state() == MAIN

    def _force_stop(self) -> None:
        try:
            self.adb.shell("am", "force-stop", self.cfg.app_package, timeout=20)
            if not self._sleep(1.2):
                return
            launch_act = getattr(self.cfg, "launch_activity", "") or self.cfg.main_activity
            self.last_force_stopped_at = time.time()
            try:
                self.adb.shell("am", "start", "-n", launch_act, timeout=20)
            except Exception:
                if launch_act != self.cfg.main_activity:
                    self.adb.shell("am", "start", "-n", self.cfg.main_activity, timeout=20)
                else:
                    raise
            self._sleep(4.5)
        except Exception as e:
            self.log.debug(f"强杀失败: {e!r}")

    def fast_return(self) -> bool:
        """到账后最快回主页：直接把 MainActivity 拉回前台并清掉其上的广告 Activity。

        奖励已由服务端记账（或校验已提交），广告页关不关都不影响收益，
        短轮询确认回到 MainActivity 即返回（约 0.3s，避免任何误杀冷重启）。
        """
        try:
            self.adb.shell("am", "start", "-n", self.cfg.main_activity,
                           "--activity-clear-top", timeout=15)
            if not self._sleep(0.22):
                return False
            deadline = time.time() + 2.5
            while time.time() < deadline:
                if self.dev.screen_state(use_cache=False) == MAIN:
                    return True
                if not self._sleep(0.15):
                    return False
            # 强杀前最后复核一次，绝不误杀已回到主页的 App
            if self.dev.screen_state(use_cache=False) == MAIN:
                return True
            # 兜底：强杀重启
            self._force_stop()
            return self.dev.screen_state(use_cache=False) == MAIN
        except Exception as e:
            self.log.debug(f"fast_return 失败: {e!r}")
            return False

    # ------------------------------------------------------------ 主流程
    def run(
        self,
        baseline: int | None,
        pre_tap_seq: int | None = None,
        already_opened: bool = False,
    ) -> AdResult:
        res = AdResult()
        res.t_open = time.time()

        if already_opened:
            self.last_activity = self.dev.activity_full()
            self.last_open_reason = "opened"
            self.last_wait_sec = 0
            self.last_loading_seen = True
            self.last_reward_req_sent = True
        elif not self.wait_open(self.cfg.timeouts.ad_open, pre_tap_seq=pre_tap_seq):
            res.reason = self.last_open_reason or "ad_not_open"
            res.wait_sec = self.last_wait_sec
            res.loading_seen = self.last_loading_seen
            res.reward_req_sent = self.last_reward_req_sent
            return res
        res.opened = True
        res.loading_seen = self.last_loading_seen
        res.reward_req_sent = self.last_reward_req_sent
        kind = self._ad_kind(self.last_activity)
        self.log.event("ad_open", baseline=baseline, activity=self.last_activity, kind=kind)

        short = self.last_activity.split("/")[-1].split(".")[-1]
        # 插屏/透明/下载页 -> 不发奖励，立即关掉重试
        if kind == "non_rewarded":
            self.log.info(f"  非激励广告（{short}）-> 立即关闭重试")
            res.reason = "non_rewarded_ad"
            res.closed = self.fast_return() or self.close(time.time() + 8)
            return res

        self.log.info(f"  ▶ 广告已打开（{short}），开始观看")

        # 未知类型给较短窗口，避免白等 110s
        timeout = self.cfg.timeouts.reward if kind == "rewarded" else min(40, self.cfg.timeouts.reward)
        rewarded, gained, reason = self.watch_until_reward(baseline, timeout)
        res.rewarded = rewarded
        res.gained = gained
        res.reason = reason
        res.t_reward = time.time()
        self.log.event("reward", rewarded=rewarded, gained=gained, reason=reason,
                       elapsed=round(res.t_reward - res.t_open, 2))

        if not rewarded:
            if reason == "stopped":
                return res
            # 白屏卡死优先 fast_return 秒退回主页；结束页就绪走短窗口关闭点击触发结算；其他走标准关闭
            if reason == "ad_blank_stuck":
                res.closed = self.fast_return() or self.close(time.time() + 12)
            elif reason == "ad_endcard_ready":
                res.closed = self.close(time.time() + 18) or self.fast_return()
            else:
                res.closed = self.close(time.time() + self.cfg.timeouts.close)
            return res

        # 到账 → 走快速回主页通道，不再逐层点挽留弹窗
        if os.environ.get("ALIEN_NO_FAST_RETURN"):
            res.closed = self.close(time.time() + self.cfg.timeouts.close)
        else:
            res.closed = self.fast_return()
            if not res.closed and not (self.stop is not None and self.stop.is_set()):
                res.closed = self.close(time.time() + self.cfg.timeouts.close)
        res.t_close = time.time()
        self.log.event("ad_closed", closed=res.closed,
                       close_ms=int((res.t_close - res.t_reward) * 1000))
        return res
