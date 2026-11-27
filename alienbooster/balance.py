"""余额预言机（Balance Oracle）—— 本项目提速的核心。

原理（2026-11-25 实机验证）：
  ``POST https://api.et-api.com/v2/account/remain/duration?nonce=..&ts=..&ver=..&sig=..``
  响应是 protobuf，**field 1 (varint) = 剩余秒数**，且服务端**不校验 nonce/ts 时效**，
  同一条抓包请求可无限重放。于是可以在广告播放期间高频查询余额：
  **余额一涨 = 奖励已到账 = 立刻退出**，不必等 onReward，也不必等视频播完。

请求模板来源（优先级）：
  1. ``balance_req.json``（手工固化）
  2. mitmproxy ``flows.jsonl`` 里最新一条 remain/duration
"""
from __future__ import annotations

import gzip
import http.client
import json
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = s = 0
    while i < len(b):
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        if not (c & 0x80):
            return r, i
        s += 7
        if s > 70:
            break
    raise ValueError("bad varint")


def parse_remain_seconds(body: bytes) -> int | None:
    """解析 remain/duration 的 protobuf，取 field 1。"""
    i = 0
    try:
        while i < len(body):
            tag, i = _varint(body, i)
            fno, wt = tag >> 3, tag & 7
            if wt == 0:
                v, i = _varint(body, i)
                if fno == 1:
                    return v
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            elif wt == 2:
                ln, i = _varint(body, i)
                i += ln
            else:
                return None
    except Exception:
        return None
    return None


@dataclass
class BalanceResult:
    ok: bool
    remain: int | None = None
    error: str = ""
    latency: float = 0.0


class BalanceOracle:
    def __init__(self, log, template_path: Path | None = None,
                 flows_path: Path | None = None, timeout: float = 4.0):
        self.log = log
        self.template_path = template_path
        self.flows_path = flows_path
        self.timeout = timeout
        self._lock = threading.Lock()
        self._tpl: dict[str, Any] | None = None
        self._fail = 0
        self._last: int | None = None
        self._conn: http.client.HTTPSConnection | None = None
        self._conn_host: tuple[str, int] | None = None
        self._ssl_ctx = ssl.create_default_context()

    def close(self) -> None:
        """关闭复用的长连接，便于账号切换或退出时释放资源。"""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
                self._conn_host = None

    # ------------------------------------------------------------ 模板
    def load_template(self) -> bool:
        if self.template_path and self.template_path.exists():
            try:
                self._tpl = json.loads(self.template_path.read_text(encoding="utf-8"))
                if self._tpl.get("url"):
                    return True
            except Exception as e:
                self.log.debug(f"余额模板读取失败: {e!r}")
        if self.flows_path and self.flows_path.exists():
            try:
                best = None
                for line in self.flows_path.read_text(encoding="utf-8").splitlines():
                    if "remain/duration" not in line:
                        continue
                    f = json.loads(line)
                    best = f  # 取最后一条
                if best:
                    from urllib.parse import urlparse
                    u = urlparse(best["path"])
                    self._tpl = {
                        "url": f"https://{best['host']}{u.path}?{u.query}",
                        "method": best.get("method", "POST"),
                        "headers": best.get("req_headers") or {},
                    }
                    return True
            except Exception as e:
                self.log.debug(f"从 flows 提取余额模板失败: {e!r}")
        return False

    @property
    def available(self) -> bool:
        return self._tpl is not None

    @property
    def last(self) -> int | None:
        return self._last

    # ------------------------------------------------------------ 查询
    def _query_https_keepalive(self, url: str, method: str, headers: dict[str, str]) -> tuple[int, bytes, str]:
        u = urlparse(url)
        host = u.hostname or ""
        port = u.port or 443
        target = u.path + (f"?{u.query}" if u.query else "")
        last_err: Exception | None = None
        for attempt in range(2):
            conn = self._conn
            if conn is None or self._conn_host != (host, port):
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                conn = http.client.HTTPSConnection(
                    host, port, timeout=self.timeout, context=self._ssl_ctx
                )
                self._conn = conn
                self._conn_host = (host, port)
            try:
                conn.request(method, target, body=b"", headers=headers)
                resp = conn.getresponse()
                body = resp.read()
                enc = (resp.getheader("Content-Encoding") or "").lower()
                if enc == "gzip" and body:
                    body = gzip.decompress(body)
                return resp.status, body, ""
            except Exception as e:
                last_err = e
                try:
                    conn.close()
                except Exception:
                    pass
                self._conn = None
                self._conn_host = None
                if attempt == 0:
                    continue
        return 0, b"", f"{type(last_err).__name__}: {last_err}" if last_err else "connection error"

    def query(self) -> BalanceResult:
        tpl = self._tpl
        if not tpl:
            return BalanceResult(False, error="no template")
        url = tpl["url"]
        method = tpl.get("method", "POST")
        headers = {
            k: v
            for k, v in (tpl.get("headers") or {}).items()
            if k.lower() in ("authorization", "x-eta", "accept", "content-type", "user-agent")
        }
        headers.setdefault("accept", "application/x-protobuf")
        headers.setdefault("content-type", "application/x-protobuf")
        headers["accept-encoding"] = "identity"
        headers["connection"] = "keep-alive"

        t0 = time.time()
        if url.startswith("https://"):
            with self._lock:
                status, body, err = self._query_https_keepalive(url, method, headers)
            dt = time.time() - t0
            if err:
                self._fail += 1
                return BalanceResult(False, error=err, latency=dt)
            if status >= 400:
                return BalanceResult(False, error=f"HTTP {status}", latency=dt)
            remain = parse_remain_seconds(body)
            if remain is None:
                return BalanceResult(False, error=f"parse fail {body[:32].hex()}", latency=dt)
            with self._lock:
                self._last = remain
                self._fail = 0
            return BalanceResult(True, remain=remain, latency=dt)

        req = urllib.request.Request(url, data=b"", headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read()
                dt = time.time() - t0
                remain = parse_remain_seconds(body)
                if remain is None:
                    return BalanceResult(False, error=f"parse fail {body[:32].hex()}", latency=dt)
                with self._lock:
                    self._last = remain
                    self._fail = 0
                return BalanceResult(True, remain=remain, latency=dt)
        except urllib.error.HTTPError as e:
            return BalanceResult(False, error=f"HTTP {e.code}", latency=time.time() - t0)
        except Exception as e:
            self._fail += 1
            return BalanceResult(False, error=f"{type(e).__name__}: {e}", latency=time.time() - t0)

    def wait_increase(self, baseline: int | None, timeout: float,
                      poll: float = 0.5, stop_event: threading.Event | None = None,
                      on_poll=None) -> int | None:
        """阻塞轮询直到余额 > baseline，返回新余额；超时返回 None。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return None
            r = self.query()
            if on_poll:
                on_poll(r)
            if r.ok and (baseline is None or r.remain > baseline):
                return r.remain
            left = deadline - time.time()
            if left <= 0:
                break
            time.sleep(min(poll, left))
        return None

    def wait_stable(self, timeout: float = 20.0, quiet: float = 3.0,
                    poll: float = 0.5) -> int | None:
        """等余额稳定：连续 quiet 秒没有变化才返回。

        用途：开始新一轮前先"排空"上一轮可能延迟到账的余额变动，
        这样广告期间出现的增长才能归因到当前这一条广告。
        """
        deadline = time.time() + timeout
        last = None
        stable_since = None
        while time.time() < deadline:
            r = self.query()
            if not r.ok:
                time.sleep(poll)
                continue
            now = time.time()
            if last is None or r.remain != last:
                last = r.remain
                stable_since = now
            elif stable_since is not None and now - stable_since >= quiet:
                return last
            time.sleep(poll)
        return last
