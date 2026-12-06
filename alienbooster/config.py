"""配置：加载 / 校验 / 保存。

设计要点：
  - 单一数据源，启动时校验，缺字段给明确报错而不是运行到一半炸；
  - 兼容 v2 的扁平 config.json（旧键自动映射到新结构）；
  - 所有超时/策略集中到 ``timeouts`` / ``policy``，避免散落在业务代码里。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any


def is_auto_serial(serial: str | None) -> bool:
    """判断 ADB 序列号是否为自动发现模式。"""
    return (serial or "").strip().lower() in ("", "auto", "自动", "自动识别")


def normalize_serial(raw: str | None) -> str:
    """规范化用户输入的 ADB 序列号：留空/auto 归一为 'auto'，纯端口号补全为 127.0.0.1:<port>。"""
    s = (raw or "").strip()
    if is_auto_serial(s):
        return "auto"
    if s.isdigit():
        return f"127.0.0.1:{s}"
    return s


def find_running_mumu_dirs() -> list[Path]:
    """通过 Windows 进程镜像路径反推运行中的 MuMu 安装目录（~5ms，不弹黑框，支持任意盘符）。"""
    dirs: list[Path] = []
    if sys.platform != "win32":
        return dirs
    try:
        import ctypes
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

        class _PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        targets = {
            "mumunxmain.exe",
            "mumunxdevice.exe",
            "mumuplayer.exe",
            "mumumanager.exe",
            "mumuvmmheadless.exe",
            "nemuplayer.exe",
        }
        seen: set[str] = set()
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == INVALID_HANDLE_VALUE:
            return dirs
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(pe)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                if pe.szExeFile.lower() in targets:
                    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pe.th32ProcessID)
                    if h:
                        try:
                            buf = ctypes.create_unicode_buffer(1024)
                            sz = wintypes.DWORD(len(buf))
                            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                                exe_p = Path(buf.value)
                                # 例：...\MuMu\nx_main\MuMuNxMain.exe 或 ...\MuMu\nx_device\15.0\shell\MuMuNxDevice.exe
                                cands = [exe_p.parent]
                                for ancestor in exe_p.parents[:4]:
                                    cands.append(ancestor)
                                for c in cands:
                                    key = str(c).lower()
                                    if key not in seen:
                                        seen.add(key)
                                        dirs.append(c)
                        finally:
                            k32.CloseHandle(h)
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        pass
    return dirs


def _iter_mumu_install_dirs() -> list[Path]:
    """收集运行中进程、Windows 注册表与常见盘符的 MuMu 候选根目录。"""
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        key = str(rp).lower()
        if key not in seen:
            seen.add(key)
            dirs.append(rp)

    for p in find_running_mumu_dirs():
        _add(p)

    if sys.platform == "win32":
        try:
            import winreg

            subkeys = (
                r"SOFTWARE\Netease\MuMuPlayer-12.0",
                r"SOFTWARE\Netease\MuMu",
                r"SOFTWARE\WOW6432Node\Netease\MuMuPlayer-12.0",
                r"SOFTWARE\WOW6432Node\Netease\MuMu",
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer",
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer-12.0",
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayerGlobal-12.0",
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMu",
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer",
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer-12.0",
            )
            for root_key in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for sk in subkeys:
                    try:
                        with winreg.OpenKey(root_key, sk) as k:
                            for val_name in ("InstallLocation", "InstallDir", "Path", "DisplayIcon"):
                                try:
                                    val, _ = winreg.QueryValueEx(k, val_name)
                                    if isinstance(val, str) and val.strip():
                                        raw = val.strip().strip('"').split(",")[0]
                                        rp = Path(raw)
                                        _add(rp if rp.is_dir() else rp.parent)
                                except FileNotFoundError:
                                    continue
                    except OSError:
                        continue
        except Exception:
            pass

    rel_bases = (
        "Program Files/Netease/MuMu",
        "Program Files/Netease/MuMuPlayer-12.0",
        "Program Files/Netease/MuMuPlayerGlobal-12.0",
        "Program Files (x86)/Netease/MuMu",
        "Program Files (x86)/Netease/MuMuPlayer-12.0",
        "Netease/MuMu",
        "Netease/MuMuPlayer-12.0",
        "MuMu",
        "MuMuPlayer-12.0",
    )
    for drive in ("C:", "D:", "E:", "F:", "G:", "H:"):
        if not Path(f"{drive}/").exists():
            continue
        for rel in rel_bases:
            cand = Path(f"{drive}/{rel}")
            if cand.is_dir():
                _add(cand)
    return dirs


def resolve_mumu_manager_path(adb_path: str = "") -> str:
    """自动定位本机 MuMuManager.exe：adb 同目录 -> 运行进程 -> 注册表 -> 常见盘符。"""
    bases: list[Path] = []
    if adb_path:
        ap = Path(adb_path)
        bases.extend([ap.parent, ap.parent.parent])
    bases.extend(_iter_mumu_install_dirs())
    seen: set[str] = set()
    for base in bases:
        for rel in ("MuMuManager.exe", "nx_main/MuMuManager.exe", "shell/MuMuManager.exe",
                    "../nx_main/MuMuManager.exe", "../shell/MuMuManager.exe"):
            try:
                cand = (base / rel).resolve()
            except Exception:
                continue
            key = str(cand).lower()
            if key in seen:
                continue
            seen.add(key)
            if cand.is_file():
                return str(cand)
    return ""


def resolve_adb_path(configured: str = "") -> str:
    """跨电脑自动解析可用 adb.exe：配置路径 -> 运行中 MuMu 进程 -> 注册表/常见盘符 -> PATH -> adbutils 内置。"""
    if configured:
        p = Path(configured)
        if p.is_file():
            return str(p)

    for base in _iter_mumu_install_dirs():
        for rel in ("nx_main/adb.exe", "shell/adb.exe", "adb.exe", "../nx_main/adb.exe", "../shell/adb.exe"):
            try:
                cand = (base / rel).resolve()
            except Exception:
                continue
            if cand.is_file():
                return str(cand)

    # 检查系统 PATH
    in_path = shutil.which("adb")
    if in_path and Path(in_path).is_file():
        return str(Path(in_path))

    # 最终兜底：随 EXE 打包的 adbutils 内置 adb.exe
    try:
        import adbutils

        bundled = adbutils.adb_path()
        if bundled and Path(bundled).is_file():
            return str(Path(bundled))
    except Exception:
        pass

    return configured or ""


def app_root() -> Path:
    """exe / 源码所在目录。PyInstaller 打包后 sys.executable 指向 exe。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


@dataclass
class Timeouts:
    button_wait: int = 240      # 主页按钮暂不可见时的最长轮询
    loading: int = 60           # 「广告加载中」最长等待
    ad_open: int = 60           # 点按钮后等广告 Activity 出现
    reward: int = 110           # 等 onReward 的最长观看时间
    close: int = 180            # 单轮关闭流程硬上限
    recover: int = 30           # ensure_main 常规恢复


@dataclass
class Policy:
    rounds: int = 40
    max_total_minutes: int = 40
    round_gap_min: float = 0.25
    round_gap_max: float = 0.50
    close_attempts: int = 12
    load_fail_max: int = 3
    no_progress_rounds_stop: int = 5
    tap_jitter_px: int = 18
    instant_exit: bool = True       # 关掉则退回"只等 onReward，不提前探测"
    auto_clean_logs: bool = False   # 默认保留运行与抓包日志至 logs/ 文件夹（开启 true 则刷完自动删除）
    rate_limit_opt: bool = False    # 每日50次后防频繁优化开关（用的时候打开）
    dry_run: bool = False
    verbose: bool = False


@dataclass
class Coords:
    watch_button: tuple[int, int] = (540, 1078)
    give_up: tuple[int, int] = (540, 1101)
    close: tuple[int, int] = (990, 120)
    leave: tuple[int, int] = (540, 1332)


@dataclass
class Config:
    adb_path: str = ""
    adb_serial: str = "auto"
    adb_serials: list[str] = field(default_factory=list)
    app_package: str = "com.etalien.booster"
    launch_activity: str = "com.etalien.booster/.ui.SplashActivity"
    main_activity: str = "com.etalien.booster/.ui.MainActivity"
    ad_activity_markers: list[str] = field(
        default_factory=lambda: ["BeiZiNewRewardVideoActivity", "BeiZiLandingPageActivity",
                                 "BeiZiDownloadDialogActivity", "WMPortraitActivity"])
    main_button_keywords: list[str] = field(default_factory=lambda: ["看广告", "领时长"])
    retry_button_keywords: list[str] = field(default_factory=lambda: ["点击重试", "重新加载"])
    loading_keyword: str = "广告加载中"
    finished_keywords: list[str] = field(
        default_factory=lambda: ["已完成", "明日再来", "今日已满", "已达上限", "全部完成"])
    # 奖励信号（logcat 正则，命中任一即视为到账）
    reward_logcat_patterns: list[str] = field(
        default_factory=lambda: [r"onReward\(\)", r"onRewardVerify", r"rewardArrived"])
    # 仅作"提示"，绝不作为退出依据（见模块文档）
    reward_hints: list[str] = field(
        default_factory=lambda: ["残忍离开", "坚持退出", "已经获得奖励", "放弃奖励"])
    ad_exit_keywords: list[str] = field(
        default_factory=lambda: ["已经获得奖励", "残忍离开", "坚持退出", "放弃奖励",
                                 "跳过广告", "关闭广告", "跳过", "关闭", "退出", "离开"])
    ad_lure_keywords: list[str] = field(
        default_factory=lambda: ["提前领奖", "提前拿奖励", "直接拿奖励", "去领取", "领取奖励",
                                 "立即领取", "去体验", "立即下载", "点击下载", "安装"])
    timeouts: Timeouts = field(default_factory=Timeouts)
    policy: Policy = field(default_factory=Policy)
    coords: Coords = field(default_factory=Coords)
    log_dir: str = "logs"
    state_file: str = "state.json"
    # 可选：让 mitmproxy 把 flows.jsonl 写在这里，用于抓包监控与 API 级余额校验
    mitm_flows: str = "logs/flows.jsonl"

    # ------------------------------------------------------------ 加载
    @classmethod
    def load(cls, path: Path) -> "Config":
        raw = json.loads(path.read_text(encoding="utf-8"))
        cfg = cls.from_dict(raw)
        if not cfg.adb_path or not Path(cfg.adb_path).is_file():
            resolved = resolve_adb_path(cfg.adb_path)
            if resolved:
                cfg.adb_path = resolved
        return cfg

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Config":
        """兼容 v2 扁平配置：旧键名自动映射。"""
        raw = dict(raw)
        t = raw.pop("timeouts", {}) or {}
        p = raw.pop("policy", {}) or {}
        c = raw.pop("coords", {}) or {}

        # v2 扁平键 → 新结构
        v2_map = {
            "button_wait_timeout": ("timeouts", "button_wait"),
            "loading_timeout": ("timeouts", "loading"),
            "ad_open_timeout": ("timeouts", "ad_open"),
            "close_attempt_max": ("timeouts", "close_attempts"),
            "max_ad_watch": ("timeouts", "reward"),
            "rounds": ("policy", "rounds"),
            "max_total_minutes": ("policy", "max_total_minutes"),
            "round_gap": ("policy", "round_gap"),
            "load_fail_max": ("policy", "load_fail_max"),
            "no_progress_rounds_stop": ("policy", "no_progress_rounds_stop"),
            "tap_jitter_px": ("policy", "tap_jitter_px"),
            "instant_exit": ("policy", "instant_exit"),
            "watch_button_xy": ("coords", "watch_button"),
            "ad_giveup_xy": ("coords", "give_up"),
            "ad_close_xy": ("coords", "close"),
            "ad_leave_xy": ("coords", "leave"),
        }
        for old, (sec, key) in v2_map.items():
            if old in raw:
                val = raw.pop(old)
                if key == "round_gap" and isinstance(val, list) and len(val) == 2:
                    p.setdefault("round_gap_min", val[0])
                    p.setdefault("round_gap_max", val[1])
                else:
                    {"timeouts": t, "policy": p, "coords": c}[sec].setdefault(key, val)

        known = {f for f in cls.__dataclass_fields__}
        extra = {k: v for k, v in raw.items() if k not in known}
        base = {k: v for k, v in raw.items() if k in known}
        cfg = cls(
            **base,
            timeouts=Timeouts(**{k: v for k, v in t.items() if k in Timeouts.__dataclass_fields__}),
            policy=Policy(**{k: v for k, v in p.items() if k in Policy.__dataclass_fields__}),
            coords=Coords(**{k: (tuple(v) if isinstance(v, list) else v)
                             for k, v in c.items() if k in Coords.__dataclass_fields__}),
        )
        # coords 也允许从 v2 扁平键来
        for old, key in (("watch_button_xy", "watch_button"), ("ad_giveup_xy", "give_up"),
                         ("ad_close_xy", "close"), ("ad_leave_xy", "leave")):
            if old in raw:
                setattr(cfg.coords, key, tuple(raw.pop(old)))
        if extra:
            cfg._extra = extra  # type: ignore[attr-defined]
        return cfg

    def validate(self) -> list[str]:
        errs = []
        if not self.adb_path or not Path(self.adb_path).is_file():
            resolved = resolve_adb_path(self.adb_path)
            if resolved:
                self.adb_path = resolved
        if not self.adb_path:
            errs.append("adb_path 为空且未自动找到可用 adb.exe")
        elif not Path(self.adb_path).exists():
            errs.append(f"adb_path 不存在: {self.adb_path}")
        self.adb_serial = normalize_serial(self.adb_serial)
        if not self.adb_serial:
            self.adb_serial = "auto"
        if self.policy.rounds < 1:
            errs.append("policy.rounds 必须 >= 1")
        if self.policy.round_gap_min < 0 or self.policy.round_gap_max < self.policy.round_gap_min:
            errs.append("policy.round_gap 区间非法")
        if self.timeouts.reward < 5:
            errs.append("timeouts.reward 过短（<5s），等不到 onReward")
        return errs

    def save(self, path: Path) -> None:
        d = asdict(self)
        d.get("_extra", None)
        path.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def load_config(path: Path | None = None) -> Config:
    p = path or (app_root() / "config.json")
    if not p.exists():
        cfg = Config(adb_path=resolve_adb_path(""))
        try:
            cfg.save(p)
        except Exception:
            pass
        return cfg
    return Config.load(p)
