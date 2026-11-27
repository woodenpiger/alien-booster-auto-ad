"""adb 封装 + 常驻 logcat 读取器。

设计要点：
  - logcat 只起一个进程，整个运行期复用（v2 每轮起新进程，白白浪费 1~2s）；
  - 读取线程把行写进带序号的环形缓冲，业务侧用 ``wait_for`` 等待正则命中；
  - 进程意外退出自动重启，避免"监听突然失效"这种静默故障。
"""
from __future__ import annotations

import re
import subprocess

CREATE_NO_WINDOW = 0x08000000
import threading
import time
from collections import deque
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Pattern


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

    def ensure_server(self) -> str:
        subprocess.run(
            [self.adb, "start-server"],
            capture_output=True,
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        subprocess.run(
            [self.adb, "connect", self.serial],
            capture_output=True,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
        online = self.list_online_devices()
        if self.serial in online:
            return self.serial
        if online:
            self.serial = online[0]
            return self.serial
        for cand in ("127.0.0.1:16384", "127.0.0.1:16416", "127.0.0.1:7555", "127.0.0.1:5555"):
            if cand == self.serial:
                continue
            try:
                subprocess.run(
                    [self.adb, "connect", cand],
                    capture_output=True,
                    timeout=3,
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception:
                continue
            online = self.list_online_devices()
            if online:
                self.serial = online[0]
                return self.serial
        return self.serial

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
