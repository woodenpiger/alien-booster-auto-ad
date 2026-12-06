"""抓包监控：尾随 mitmproxy 的 flows.jsonl，检测本轮的奖励校验请求。

为什么用它作为第一信号：
  - 每条广告都会带一次独立的 reward_video/reward 请求（实测 20:19:58、20:20:32 各一次）
  - 它是"这条广告看完"的客户端确认，比余额更早、且不会被上一轮的延迟到账污染
  - 响应 200 才认
"""
from __future__ import annotations

import json
import time
from pathlib import Path

REWARD_PATH_MARK = "reward_video/reward"


class FlowMonitor:
    def __init__(self, path: Path, log):
        self.path = Path(path)
        self.log = log

    @property
    def available(self) -> bool:
        return self.path.exists()

    def mark(self) -> int:
        """记录当前字节偏移，作为本轮起点（O(1) 避免大文件反复全量扫描）。"""
        try:
            if not self.path.exists():
                return 0
            return int(self.path.stat().st_size)
        except Exception:
            return 0

    def scan(self, start: int) -> dict | None:
        """从字节偏移 start 起扫描新增行，返回第一条奖励校验（200）。"""
        try:
            if not self.path.exists():
                return None
            size = int(self.path.stat().st_size)
            offset = start if 0 <= start <= size else 0
            with self.path.open("rb") as f:
                f.seek(offset)
                chunk = f.read()
            if not chunk:
                return None
            for line in chunk.decode("utf-8", errors="replace").splitlines():
                if REWARD_PATH_MARK not in line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("status") == 200:
                    return rec
        except Exception:
            return None
        return None

    def scan_tls_fails(self, start: int) -> list[dict]:
        """从字节偏移 start 起扫描新增的 TLS 握手失败记录，用于白名单证书故障诊断。"""
        out: list[dict] = []
        try:
            if not self.path.exists():
                return out
            size = int(self.path.stat().st_size)
            offset = start if 0 <= start <= size else 0
            with self.path.open("rb") as f:
                f.seek(offset)
                chunk = f.read()
            if not chunk:
                return out
            for line in chunk.decode("utf-8", errors="replace").splitlines():
                if '"tls_fail"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("tls_fail"):
                    out.append(rec)
        except Exception:
            return out
        return out

    def wait(self, start: int, timeout: float, poll: float = 0.3):
        deadline = time.time() + timeout
        while time.time() < deadline:
            rec = self.scan(start)
            if rec is not None:
                return rec
            time.sleep(poll)
        return None