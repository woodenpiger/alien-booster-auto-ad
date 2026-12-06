"""adb 封装 + 常驻 logcat 读取器。

设计要点：
  - logcat 只起一个进程，整个运行期复用（v2 每轮起新进程，白白浪费 1~2s）；
  - 读取线程把行写进带序号的环形缓冲，业务侧用 ``wait_for`` 等待正则命中；
  - 进程意外退出自动重启，避免"监听突然失效"这种静默故障。
"""
from __future__ import annotations

import json
import re
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor

CREATE_NO_WINDOW = 0x08000000
import threading
import time
from collections import deque
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Pattern

from .config import is_auto_serial, normalize_serial, resolve_mumu_manager_path


class AdbError(RuntimeError):
    pass


class Adb:
    def __init__(self, adb_path: str, serial: str):
        self.adb = str(adb_path)
        self.serial = serial

    def _base(self) -> list[str]:
        return [self.adb, "-s", self.serial]

    def shell(self, *args: str, timeout: float = 15) -> str:
        r = subprocess.run(self._base() + ["shell", *args], capture_output=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0:
            raise AdbError(r.stderr.decode("utf-8", "replace").strip() or f"adb {args[0]} failed")
        return r.stdout.decode("utf-8", "replace")

    def key(self, keycode: str | int) -> None:
        self.shell("input", "keyevent", str(keycode), timeout=10)

    def tap(self, x: int, y: int) -> None:
        self.shell("input", "tap", str(int(x)), str(int(y)), timeout=10)

    def push(self, local_path: str | Path, remote_path: str, timeout: float = 15) -> None:
        r = subprocess.run(
            self._base() + ["push", str(local_path), str(remote_path)],
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode != 0:
            raise AdbError(
                r.stderr.decode("utf-8", "replace").strip()
                or r.stdout.decode("utf-8", "replace").strip()
                or f"adb push {local_path} failed"
            )

    def list_online_devices(self) -> list[str]:
        try:
            r = subprocess.run(
                [self.adb, "devices"],
                capture_output=True,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode != 0:
                return []
            out: list[str] = []
            for line in r.stdout.decode("utf-8", "replace").splitlines():
                line = line.strip()
                if not line or line.startswith("List of devices"):
                    continue
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "device":
                    out.append(parts[0])
            return out
        except Exception:
            return []

    @staticmethod
    def _loopback_port_open(target: str, timeout: float = 0.15) -> bool:
        """对 127.0.0.1/localhost 端口做 150ms 快筛，避免离线时 adb connect 串行空等 8~10 秒。"""
        s = (target or "").strip()
        if is_auto_serial(s):
            return False
        if ":" not in s:
            return True
        host, _, port_str = s.rpartition(":")
        if host not in ("127.0.0.1", "localhost"):
            return True
        try:
            port = int(port_str)
        except ValueError:
            return True
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    # MuMu 12 / MuMu 5 默认按 16384 + 32*n 分配多开端口（覆盖前 16 个多开槽位）
    MUMU_SLOT_PORTS: tuple[int, ...] = tuple(16384 + 32 * i for i in range(16))
    # MuMu 6 / 雷电 / 蓝叠 / 夜神 / 逍遥 常见兼容端口
    OTHER_EMU_PORTS: tuple[int, ...] = (7555, 5555, 5557, 5559, 62001, 21503)
    # MuMu 5/12 在运行 16384+32*n 时同时开放的旧版兼容别名端口（避免重复连接同一实例）
    _MUMU_COMPAT_ALIAS_PORTS: frozenset[int] = frozenset({7555, 5557})

    DEFAULT_CANDIDATES: tuple[str, ...] = tuple(
        f"127.0.0.1:{p}" for p in (16384, 16416, 16448, 16480, 16512, 16544, 7555, 5555)
    )

    @staticmethod
    def _short_android_version(ver: str) -> str:
        s = (ver or "").strip()
        if s.endswith(".0") and s.count(".") == 1:
            return s[:-2]
        return s

    @classmethod
    def parse_mumu_manager_output(cls, raw: str) -> list[dict]:
        """解析 MuMuManager.exe info -v all 的 JSON 输出（兼容多开字典、单实例平铺对象与列表格式）。"""
        txt = (raw or "").strip()
        if not txt:
            return []
        data = None
        try:
            data = json.loads(txt)
        except Exception:
            # 容忍 stdout 前后混入提示日志，提取最外层 JSON 对象或数组
            first_obj = txt.find("{")
            last_obj = txt.rfind("}")
            if first_obj != -1 and last_obj > first_obj:
                try:
                    data = json.loads(txt[first_obj : last_obj + 1])
                except Exception:
                    data = None
        if data is None:
            return []

        raw_items: list[tuple[int, dict]] = []
        if isinstance(data, list):
            for pos, vm in enumerate(data):
                if isinstance(vm, dict):
                    raw_items.append((pos, vm))
        elif isinstance(data, dict):
            # 旧版 MuMu 12 单实例可能直接返回平铺字典（含 index / name / adb_port / is_android_started）
            if any(k in data for k in ("is_android_started", "is_process_started", "adb_port", "player_state")):
                raw_items.append((0, data))
            else:
                for k, vm in data.items():
                    if not isinstance(vm, dict):
                        continue
                    try:
                        idx = int(vm.get("index", k))
                    except (TypeError, ValueError):
                        idx = 999
                    raw_items.append((idx, vm))

        vms: list[dict] = []
        seen_serials: set[str] = set()
        for fallback_idx, vm in sorted(raw_items, key=lambda x: x[0]):
            try:
                idx = int(vm.get("index", fallback_idx))
            except (TypeError, ValueError):
                idx = fallback_idx
            name = str(vm.get("name") or "").strip() or f"MuMu 模拟器 {idx}"
            android_ver = cls._short_android_version(str(vm.get("android_version") or ""))
            raw_port = vm.get("adb_port")
            port_num: int | None = None
            try:
                if raw_port is not None and int(raw_port) > 0:
                    port_num = int(raw_port)
            except (TypeError, ValueError):
                port_num = None
            host = str(vm.get("adb_host_ip") or "127.0.0.1").strip() or "127.0.0.1"
            started = bool(
                vm.get("is_android_started")
                or (vm.get("is_process_started") and port_num is not None)
                or vm.get("player_state") == "start_finished"
            )
            if port_num is not None:
                serial = f"{host}:{port_num}"
                inferred = False
            elif idx >= 0:
                port_num = 16384 + 32 * idx
                serial = f"127.0.0.1:{port_num}"
                inferred = True
            else:
                continue
            if serial in seen_serials:
                continue
            seen_serials.add(serial)
            vms.append(
                {
                    "vm_index": idx,
                    "label": name,
                    "android": android_ver,
                    "started": started,
                    "serial": serial,
                    "port": str(port_num),
                    "inferred_port": inferred,
                    "source": "mumu",
                }
            )
        return vms

    def discover_mumu_vms(self) -> list[dict]:
        """第 1 层发现：调用本机 MuMuManager.exe 获取全部多开实例的真实动态端口与版本。"""
        mgr = resolve_mumu_manager_path(self.adb)
        if not mgr:
            return []
        try:
            r = subprocess.run(
                [mgr, "info", "-v", "all"],
                capture_output=True,
                timeout=4,
                creationflags=CREATE_NO_WINDOW,
            )
            out = (r.stdout or b"").decode("utf-8", "replace")
            if not out.strip() and r.stderr:
                out = r.stderr.decode("utf-8", "replace")
            return self.parse_mumu_manager_output(out)
        except Exception:
            return []

    def _connect_serials(self, serials: Iterable[str], timeout: float = 2.5) -> None:
        targets: list[str] = []
        for s in serials:
            t = normalize_serial(s)
            if not is_auto_serial(t) and t not in targets:
                targets.append(t)
        if not targets:
            return

        def _one(cand: str) -> None:
            if not self._loopback_port_open(cand):
                return
            try:
                subprocess.run(
                    [self.adb, "connect", cand],
                    capture_output=True,
                    timeout=timeout,
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception:
                pass

        if len(targets) == 1:
            _one(targets[0])
            return
        with ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
            list(pool.map(_one, targets))

    def _scan_fallback_ports(self, already_online: set[str] | None = None) -> list[str]:
        """第 2 层兜底：150ms 并发扫描 MuMu 16 个多开槽位与常见第三方模拟器端口，并过滤兼容别名防重连。"""
        online = already_online or set()
        all_ports = list(self.MUMU_SLOT_PORTS) + list(self.OTHER_EMU_PORTS)

        def _check(port: int) -> int | None:
            return port if self._loopback_port_open(f"127.0.0.1:{port}", timeout=0.15) else None

        with ThreadPoolExecutor(max_workers=16) as pool:
            open_ports = [p for p in pool.map(_check, all_ports) if p is not None]

        has_mumu_slot = any(p in self.MUMU_SLOT_PORTS for p in open_ports) or any(
            s.startswith("127.0.0.1:") and s.rpartition(":")[2].isdigit() and int(s.rpartition(":")[2]) in self.MUMU_SLOT_PORTS
            for s in online
        )
        cands: list[str] = []
        for p in open_ports:
            if has_mumu_slot and p in self._MUMU_COMPAT_ALIAS_PORTS:
                continue
            ser = f"127.0.0.1:{p}"
            if ser not in online and ser not in cands:
                cands.append(ser)
        return cands

    def _package_priority(self, serial: str, package: str) -> int:
        """判断目标设备上外星仔的活跃度：2=前台显示，1=后台运行，0=未运行。"""
        if not package or is_auto_serial(serial):
            return 0
        try:
            r = subprocess.run(
                [self.adb, "-s", serial, "shell", "dumpsys", "window", "displays"],
                capture_output=True,
                timeout=2.0,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0:
                out = r.stdout.decode("utf-8", "replace")
                if f"{package}/" in out:
                    for ln in out.splitlines():
                        if ("mCurrentFocus=" in ln or "mFocusedApp=" in ln) and f"{package}/" in ln:
                            return 2
        except Exception:
            pass
        try:
            r = subprocess.run(
                [self.adb, "-s", serial, "shell", "pidof", package],
                capture_output=True,
                timeout=2.0,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0 and r.stdout.decode("utf-8", "replace").strip():
                return 1
        except Exception:
            pass
        return 0

    def _pick_best_online(
        self,
        online: list[str],
        preferred_serial: str = "",
        configured_serials: Iterable[str] | None = None,
        preferred_package: str = "com.etalien.booster",
    ) -> str:
        """第 3 层智能选线：指定端口在线则沿用；单设备直连；多设备优先选正在跑外星仔的那台。"""
        if not online:
            return ""
        pref = normalize_serial(preferred_serial)
        if not is_auto_serial(pref) and pref in online:
            return pref
        if len(online) == 1:
            return online[0]

        cfg_order = [normalize_serial(s) for s in (configured_serials or []) if not is_auto_serial(s)]
        scores: dict[str, int] = {}
        if preferred_package:
            try:
                with ThreadPoolExecutor(max_workers=min(6, len(online))) as pool:
                    res = list(pool.map(lambda s: self._package_priority(s, preferred_package), online))
                scores = dict(zip(online, res))
            except Exception:
                scores = {}

        def _rank(ser: str) -> tuple[int, int, int]:
            pkg_score = scores.get(ser, 0)
            cfg_bonus = 1 if ser in cfg_order else 0
            idx_neg = -online.index(ser)
            return (pkg_score, cfg_bonus, idx_neg)

        return max(online, key=_rank)

    def _query_device_boot_id(self, serial: str) -> str:
        """读取 Android 内核唯一启动 UUID（/proc/sys/kernel/random/boot_id），用于识别同一模拟器的重复 ADB 别名（如 16416 与 emulator-5556）。"""
        if is_auto_serial(serial):
            return ""
        try:
            r = subprocess.run(
                [self.adb, "-s", serial, "shell", "cat /proc/sys/kernel/random/boot_id"],
                capture_output=True,
                timeout=2.0,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0:
                bid = r.stdout.decode("utf-8", "replace").strip().splitlines()
                if bid and len(bid[0].strip()) >= 8 and "no such file" not in bid[0].lower():
                    return bid[0].strip().lower()
        except Exception:
            pass
        return ""

    @classmethod
    def _serial_canonical_rank(cls, serial: str, mumu_serials: set[str] | None = None) -> tuple[int, int]:
        """同一台物理/虚拟设备出现多个 ADB 入口时的保留优先级：MuMuManager 主端口 > MuMu 16384+32n > 其他 IP:端口 > emulator-*/7555 别名。"""
        mumu = mumu_serials or set()
        if serial in mumu:
            return (4, 0)
        if ":" in serial:
            host, _, port_str = serial.rpartition(":")
            if host in ("127.0.0.1", "localhost") and port_str.isdigit():
                port = int(port_str)
                if port in cls.MUMU_SLOT_PORTS:
                    return (3, -port)
                if port in cls._MUMU_COMPAT_ALIAS_PORTS:
                    return (0, -port)
                return (2, -port)
            return (2, 0)
        if serial.startswith("emulator-"):
            return (0, 0)
        return (1, 0)

    def _dedup_online_serials(
        self,
        online: Iterable[str],
        mumu_serials: set[str] | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """按内核 boot_id 去重同一模拟器的多端口别名，返回 (去重后在线列表, {被隐藏别名: 主序列号})。"""
        serials = list(dict.fromkeys(online))
        if len(serials) <= 1:
            return serials, {}

        with ThreadPoolExecutor(max_workers=min(6, len(serials))) as pool:
            boot_ids = dict(zip(serials, pool.map(self._query_device_boot_id, serials)))

        groups: dict[str, list[str]] = {}
        for ser in serials:
            bid = boot_ids.get(ser, "")
            if bid:
                groups.setdefault(bid, []).append(ser)

        alias_to_canonical: dict[str, str] = {}
        for bid, members in groups.items():
            if len(members) <= 1:
                continue
            winner = max(
                members,
                key=lambda s: (self._serial_canonical_rank(s, mumu_serials), -serials.index(s)),
            )
            for m in members:
                if m != winner:
                    alias_to_canonical[m] = winner

        deduped = [s for s in serials if s not in alias_to_canonical]
        return deduped, alias_to_canonical

    def _query_device_props(self, serial: str) -> tuple[str, str]:
        """并发轻量查询在线设备的安卓版本与机型名（用于非 MuMu 模拟器或真机展示）。"""
        ver = ""
        model = ""
        try:
            r = subprocess.run(
                [self.adb, "-s", serial, "shell", "getprop ro.build.version.release && echo ___ && getprop ro.product.model"],
                capture_output=True,
                timeout=2.5,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0:
                raw = r.stdout.decode("utf-8", "replace")
                if "___" in raw:
                    v_part, _, m_part = raw.partition("___")
                    ver = self._short_android_version(v_part.strip())
                    model = m_part.strip()
                else:
                    ver = self._short_android_version(raw.strip())
        except Exception:
            pass
        return ver, model

    def _build_candidates(self, extra: Iterable[str] | None = None) -> list[str]:
        out: list[str] = []
        for s in (list(extra or []) + list(self.DEFAULT_CANDIDATES)):
            t = normalize_serial(s)
            if not is_auto_serial(t) and t not in out:
                out.append(t)
        return out

    def probe_devices(
        self,
        configured_serials: Iterable[str] | None = None,
        preferred_package: str = "com.etalien.booster",
    ) -> list[dict]:
        """四层自动发现全部 MuMu 多开实例、已连接 ADB 设备与用户自定义端口。"""
        customs: list[str] = []
        for s in list(configured_serials or []):
            t = normalize_serial(s)
            if not is_auto_serial(t) and t not in customs:
                customs.append(t)
        cur = normalize_serial(self.serial)
        if not is_auto_serial(cur) and cur not in customs:
            customs.append(cur)

        # 第 1 层：MuMu 官方管理器直接读取真实多开实例（端口 / 名称 / 安卓版本 / 运行状态）
        mumu_vms = self.discover_mumu_vms()
        mumu_by_serial: dict[str, dict] = {vm["serial"]: vm for vm in mumu_vms}

        online_set = set(self.list_online_devices())
        to_connect: list[str] = []
        for vm in mumu_vms:
            if vm["started"] and vm["serial"] not in online_set:
                to_connect.append(vm["serial"])
        for cand in customs:
            if cand not in online_set and cand not in to_connect:
                to_connect.append(cand)
        if to_connect:
            self._connect_serials(to_connect)
            online_set = set(self.list_online_devices())

        # 第 2 层：无 MuMuManager 或尚无在线设备时，150ms 并发扫描 16 个 MuMu 槽位及第三方端口
        if not online_set and not any(vm["started"] for vm in mumu_vms):
            scanned = self._scan_fallback_ports(online_set)
            if scanned:
                self._connect_serials(scanned)
                online_set = set(self.list_online_devices())

        # 内核 boot_id 去重：自动折叠 MuMu 兼容端口（如 adb 自动附带的 emulator-5556 / 7555），
        # 同时保留真正独立的第三方模拟器（如同时开的雷电/AVD 拥有不同 boot_id）
        deduped_online, alias_map = self._dedup_online_serials(
            online_set, mumu_serials=set(mumu_by_serial.keys())
        )
        online_set = set(deduped_online)
        if alias_map:
            customs = [alias_map.get(s, s) for s in customs]
            customs = list(dict.fromkeys(customs))

        # 合并去重：MuMu 实例 -> 其他在线 ADB 设备（雷电/蓝叠/USB 真机）-> 用户手动保存端口
        ordered_serials: list[str] = []
        for vm in mumu_vms:
            if vm["serial"] not in ordered_serials:
                ordered_serials.append(vm["serial"])
        for s in sorted(online_set):
            if s not in ordered_serials:
                ordered_serials.append(s)
        for s in customs:
            if s not in ordered_serials:
                ordered_serials.append(s)

        # 仅对缺少安卓版本信息的在线设备补查 getprop（MuMuManager 已有版本则零额外耗时）
        need_props = [
            s for s in ordered_serials
            if s in online_set and (s not in mumu_by_serial or not mumu_by_serial[s].get("android"))
        ]
        props_map: dict[str, tuple[str, str]] = {}
        if need_props:
            with ThreadPoolExecutor(max_workers=min(6, len(need_props))) as pool:
                props_map = dict(zip(need_props, pool.map(self._query_device_props, need_props)))

        items: list[dict] = []
        for ser in ordered_serials:
            is_on = ser in online_set
            port = ser.rpartition(":")[2] if ":" in ser else ser
            vm = mumu_by_serial.get(ser)
            if vm is not None:
                android_ver = vm.get("android") or (props_map.get(ser, ("", ""))[0])
                label = vm.get("label") or f"MuMu {port}"
                source = "mumu"
                vm_index = vm.get("vm_index")
            else:
                android_ver, model = props_map.get(ser, ("", ""))
                label = model or (f"模拟器 {port}" if ":" in ser else ser)
                source = "adb" if is_on else "custom"
                vm_index = None
            items.append(
                {
                    "serial": ser,
                    "port": port,
                    "label": label,
                    "online": is_on,
                    "android": android_ver,
                    "source": source,
                    "vm_index": vm_index,
                }
            )

        # 在线设备排前面，组内保持 MuMu 实例索引顺序
        items.sort(key=lambda x: (0 if x["online"] else 1, x["vm_index"] if x["vm_index"] is not None else 999))
        return items

    def recommend_serial(
        self,
        devices: list[dict],
        current_serial: str = "",
        configured_serials: Iterable[str] | None = None,
        preferred_package: str = "com.etalien.booster",
    ) -> str:
        """从 probe_devices 结果中推荐当前最合适的在线设备。"""
        online = [d["serial"] for d in devices if d.get("online") and d.get("serial")]
        if not online:
            cur = normalize_serial(current_serial)
            return "" if is_auto_serial(cur) else cur
        return self._pick_best_online(
            online,
            preferred_serial=current_serial,
            configured_serials=configured_serials,
            preferred_package=preferred_package,
        )

    def ensure_server(
        self,
        candidates: Iterable[str] | None = None,
        preferred_package: str = "com.etalien.booster",
    ) -> str:
        cur = normalize_serial(self.serial)
        online = self.list_online_devices()
        if not is_auto_serial(cur) and cur in online:
            self.serial = cur
            return cur

        subprocess.run(
            [self.adb, "start-server"],
            capture_output=True,
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )

        # 第 1 层：MuMuManager 真实运行实例 + 指定端口 + 用户历史候选
        to_connect: list[str] = []
        if not is_auto_serial(cur):
            to_connect.append(cur)
        mumu_vms = self.discover_mumu_vms()
        for vm in mumu_vms:
            if vm["started"] and vm["serial"] not in to_connect:
                to_connect.append(vm["serial"])
        for c in (candidates or []):
            t = normalize_serial(c)
            if not is_auto_serial(t) and t not in to_connect:
                to_connect.append(t)

        online = self.list_online_devices()
        need_conn = [c for c in to_connect if c not in online]
        if need_conn:
            self._connect_serials(need_conn)
            online = self.list_online_devices()

        # 第 2 层兜底：若仍无在线设备（旧版 MuMu / 非 MuMu / 无 MuMuManager），并发扫 16 槽位+常见端口
        if not online:
            scanned = self._scan_fallback_ports(set(online))
            if scanned:
                self._connect_serials(scanned)
                online = self.list_online_devices()

        # 按内核 boot_id 去重同一模拟器的兼容别名（如 16416 与 adb 自动挂出的 emulator-5556）
        mumu_serials = {vm["serial"] for vm in mumu_vms}
        online, alias_map = self._dedup_online_serials(online, mumu_serials=mumu_serials)
        if cur in alias_map:
            cur = alias_map[cur]

        # 第 3 层智能选线
        chosen = self._pick_best_online(
            online,
            preferred_serial=cur,
            configured_serials=candidates,
            preferred_package=preferred_package,
        )
        if chosen:
            self.serial = chosen
            return chosen
        return "" if is_auto_serial(cur) else cur

    def forward(self, local: int, remote: int) -> None:
        subprocess.run(self._base() + ["forward", f"tcp:{local}", f"tcp:{remote}"],
                       capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW)


LINE_RE = re.compile(
    r"^(?P<date>\d\d-\d\d)\s+(?P<time>\d\d:\d\d:\d\d\.\d+)\s+"
    r"(?P<level>[VDIWEF])/(?P<tag>[^(]+?)\s*\(\s*(?P<pid>\d+)\):\s?(?P<msg>.*)$"
)


@dataclass
class LogLine:
    seq: int
    raw: str
    tag: str
    msg: str
    clock: float      # 主机侧到达时间
    device_time: str  # 设备侧时间戳 HH:MM:SS.mmm


class LogcatReader:
    """常驻 logcat 读取器。"""

    def __init__(self, adb: Adb, bufsize: int = 20000):
        self.adb = adb
        self.buf: deque[LogLine] = deque(maxlen=bufsize)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._seq = 0
        self._proc: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0 = time.time()
        self._clock_offset: float | None = None

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        self._stop.clear()
        # 关键：清空历史缓冲。实测 logcat -T 1 会回放旧日志，
        # 旧 onReward 会被误判成"本轮到账"。
        try:
            subprocess.run([self.adb.adb, "-s", self.adb.serial, "logcat", "-c"],
                           capture_output=True, timeout=10, creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass
        if not self._spawn():
            return False
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()
        # 等缓冲排空前 1.2s，再用最新一行校准设备与主机时钟差
        time.sleep(1.2)
        with self._lock:
            if self.buf:
                dev = self._dev_seconds(self.buf[-1].device_time)
                now = datetime.now()
                host = now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
                off = host - dev
                while off > 43200:
                    off -= 86400
                while off < -43200:
                    off += 86400
                self._clock_offset = off
        return True

    def _spawn(self) -> bool:
        try:
            self._proc = subprocess.Popen(
                [self.adb.adb, "-s", self.adb.serial, "logcat", "-v", "time", "-T", "1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW)
            return True
        except Exception:
            self._proc = None
            return False

    def _pump(self) -> None:
        restarts = 0
        while not self._stop.is_set():
            proc = self._proc
            if proc is None or proc.stdout is None:
                break
            try:
                for raw in proc.stdout:
                    if self._stop.is_set():
                        return
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    m = LINE_RE.match(line)
                    if not m:
                        continue
                    with self._cond:
                        self._seq += 1
                        self.buf.append(LogLine(
                            seq=self._seq, raw=line,
                            tag=m.group("tag").strip(), msg=m.group("msg"),
                            clock=time.time(), device_time=m.group("time")))
                        self._cond.notify_all()
            except Exception:
                pass
            if self._stop.is_set():
                return
            # 进程退出 → 1s 后重启，最多 5 次
            restarts += 1
            if restarts > 5:
                return
            time.sleep(1.0)
            self._spawn()

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        try:
            if self._proc:
                self._proc.terminate()
                self._proc.wait(timeout=3)
        except Exception:
            pass

    # ------------------------------------------------------------ 查询
    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    def lines_since(self, seq: int) -> list[LogLine]:
        with self._lock:
            return [l for l in self.buf if l.seq > seq]

    @staticmethod
    def _dev_seconds(device_time: str) -> float:
        h, m, sec = device_time.split(":")
        return int(h) * 3600 + int(m) * 60 + float(sec)

    def _age_seconds(self, device_time: str) -> float:
        """设备时间戳距现在的秒数（已扣除自动校准的时钟差）。"""
        try:
            now = datetime.now()
            host = now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
            dev = self._dev_seconds(device_time)
            off = self._clock_offset or 0.0
            age = (host - dev - off) % 86400
            return age
        except Exception:
            return 0.0

    def wait_for(self, patterns: Iterable[Pattern | str], start_seq: int,
                 timeout: float, poll: float = 0.15,
                 max_age: float = 30.0) -> LogLine | None:
        """阻塞等待任一正则命中；超时返回 None。

        max_age: 只接受设备时间在最近 N 秒内的行，防止历史缓冲被当成本轮信号。
        """
        pats = [re.compile(p) if isinstance(p, str) else p for p in patterns]
        deadline = time.time() + timeout
        with self._cond:
            while True:
                for line in self.buf:
                    if line.seq <= start_seq:
                        continue
                    if self._age_seconds(line.device_time) > max_age:
                        continue
                    for p in pats:
                        if p.search(line.raw):
                            return line
                left = deadline - time.time()
                if left <= 0:
                    return None
                self._cond.wait(min(left, poll))
