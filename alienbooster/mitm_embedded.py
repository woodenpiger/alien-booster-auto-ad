"""进程内轻量 mitmproxy 抓包引擎（零外置 mitmdump.exe 依赖）。

解决的核心问题：
  1. 其他未安装 Python / mitmproxy 的 Windows 电脑无需外置 mitmdump.exe，
     单文件 AlienBooster.exe 直接在后台线程运行极简 Master（仅加载 7 个核心网络插件，
     不加载 DumpMaster 的 35 个重型插件与历史记录存储），大幅降低抓包内存与 CPU 占用；
  2. 每台电脑首次运行在本地 %LOCALAPPDATA%\\AlienBooster\\mitm-ca 自动生成独立随机 CA，
     发布包不内置任何共享私钥；
  3. 只落盘外星仔核心额度接口与广告奖励校验极简元数据，跳过媒体流写入；
  4. 显式使用 SelectorEventLoop + 关闭 proxyserver 监听套接字，退出时彻底释放端口与流引用。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path

_MAX_API_BODY = 32_768
_ET_KEEP_PATHS = (
    "remain/duration",
    "pc/ad/config",
    "my_profile",
)
_REWARD_MARKERS = (
    "reward_video/reward",
    "reward_verify",
    "reward/verify",
)
# 仅解密外星仔业务 API 与穿山甲/GroMore 奖励校验域；
# 其余广告视频 CDN、Sigmob/贝兹 WebView 素材与落地页一律走原生 TLS 透传（不重签证书），
# 彻底规避 SSL Pinning 导致的广告纯白屏并显著降低 CPU/内存开销。
ALLOW_MITM_HOSTS: tuple[str, ...] = (
    r"(^|\.)et-api\.com(:\d+)?$",
    r"(^|\.)pangolin-sdk-toutiao\.com(:\d+)?$",
    r"(^|\.)pangolin-sdk-toutiao-b\.com(:\d+)?$",
    r"(^|\.)csjplatform\.com(:\d+)?$",
)


def resolve_allow_hosts(
    allow_hosts: tuple[str, ...] | list[str] | None = ALLOW_MITM_HOSTS,
) -> list[str]:
    """根据环境变量 ALIEN_MITM_ALL_HOSTS 解析实际生效的解密白名单（返回空列表表示全量解密）。"""
    if os.environ.get("ALIEN_MITM_ALL_HOSTS") == "1":
        return []
    return list(allow_hosts) if allow_hosts else []


def _decode_body_text(b: bytes) -> str:
    if not b:
        return ""
    try:
        s = b.decode("utf-8")
        bad = sum(1 for c in s if ord(c) < 9 or (13 < ord(c) < 32))
        if bad > len(s) * 0.05:
            return "<b64:" + base64.b64encode(b).decode() + ">"
        return s
    except UnicodeDecodeError:
        return "<b64:" + base64.b64encode(b).decode() + ">"


def get_per_pc_confdir(source_confdir: Path | None = None) -> Path:
    """获取本机持久化的 mitmproxy CA 目录；缺失私钥时保持空目录由 mitmproxy 自动生成独立随机 CA。"""
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    target = base / "AlienBooster" / "mitm-ca"
    target.mkdir(parents=True, exist_ok=True)
    if (
        not (target / "mitmproxy-ca.pem").exists()
        and source_confdir is not None
        and (source_confdir / "mitmproxy-ca.pem").exists()
    ):
        for src in source_confdir.iterdir():
            if src.is_file():
                dst = target / src.name
                try:
                    if not dst.exists():
                        shutil.copy2(src, dst)
                except Exception:
                    pass
    return target


class _AlienFlowsAddon:
    """与 tools/mitm_dump.py 一致的极简过滤与流写入插件。"""

    def __init__(
        self,
        out_path: Path,
        started_event: threading.Event,
        record_all_tls_fails: bool = False,
    ):
        self._out = Path(out_path)
        self._out.parent.mkdir(parents=True, exist_ok=True)
        self._started = started_event
        self._record_all_tls_fails = bool(record_all_tls_fails)
        self._write_lock = threading.Lock()

    def running(self) -> None:
        self._started.set()

    def _write_rec(self, rec: dict) -> None:
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                with self._out.open("a", encoding="utf-8") as f:
                    f.write(line)
            except Exception:
                pass

    def request(self, flow) -> None:
        flow.metadata["t_req"] = time.time()

    def response(self, flow) -> None:
        host = (getattr(flow.request, "host", "") or "").lower()
        path = getattr(flow.request, "path", "") or ""
        path_low = path.lower()

        if any(m in path_low for m in _REWARD_MARKERS):
            self._write_rec(
                {
                    "ts": flow.metadata.get("t_req"),
                    "ts_resp": time.time(),
                    "method": flow.request.method,
                    "host": flow.request.host,
                    "path": path[:512],
                    "status": flow.response.status_code,
                }
            )
            return

        if "et-api.com" in host and any(k in path_low for k in _ET_KEEP_PATHS):
            self._write_rec(
                {
                    "ts": flow.metadata.get("t_req"),
                    "ts_resp": time.time(),
                    "method": flow.request.method,
                    "host": flow.request.host,
                    "port": flow.request.port,
                    "path": path[:2000],
                    "scheme": flow.request.scheme,
                    "status": flow.response.status_code,
                    "req_headers": dict(flow.request.headers),
                    "resp_body": _decode_body_text(flow.response.get_content())[:_MAX_API_BODY],
                }
            )

    def tls_failed_client(self, data) -> None:
        sni = (getattr(data.client_conn, "sni", "") or "").lower()
        if (
            (self._record_all_tls_fails and sni)
            or "et-api.com" in sni
            or "pangolin" in sni
            or "csjplatform" in sni
        ):
            err = getattr(data.conn, "error", None)
            self._write_rec(
                {
                    "ts": time.time(),
                    "tls_fail": True,
                    "host": getattr(data.client_conn, "sni", ""),
                    "error": str(err) if err else "unknown",
                }
            )


class EmbeddedMitmServer:
    """后台线程运行的内置 mitmproxy DumpMaster 生命周期封装。"""

    def __init__(
        self,
        flows_out: Path,
        confdir: Path | None = None,
        port: int = 8080,
        listen_host: str = "127.0.0.1",
        allow_hosts: tuple[str, ...] | list[str] | None = ALLOW_MITM_HOSTS,
    ) -> None:
        self.flows_out = Path(flows_out)
        self.confdir = get_per_pc_confdir(confdir)
        self.port = int(port)
        self.listen_host = listen_host
        self.allow_hosts: list[str] = resolve_allow_hosts(allow_hosts)
        self._started = threading.Event()
        self._stop_requested = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._master = None
        self.error: str = ""

    def start(self, timeout: float = 6.0) -> bool:
        if self.is_alive():
            return True
        from mitmproxy.master import Master  # noqa: F401
        from mitmproxy.options import Options  # noqa: F401

        self.error = ""
        self._started.clear()
        self._stop_requested.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name=f"embedded-mitm-{self.port}", daemon=True
        )
        self._thread.start()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._started.wait(0.15):
                cert_pem = self.confdir / "mitmproxy-ca-cert.pem"
                cert_wait_end = time.time() + 1.5
                while (not cert_pem.exists() or cert_pem.stat().st_size == 0) and time.time() < cert_wait_end:
                    time.sleep(0.05)
                return True
            if not self._thread.is_alive():
                return False
        if not self._started.is_set():
            self.error = f"内置抓包服务未能在 {timeout:.1f}s 内就绪"
            self.stop()
            return False
        return True

    def _run_loop(self) -> None:
        from mitmproxy.addons import (
            core,
            dns_resolver,
            errorcheck,
            next_layer,
            proxyserver,
            tlsconfig,
        )
        from mitmproxy.master import Master
        from mitmproxy.options import Options

        loop = asyncio.SelectorEventLoop()
        asyncio.set_event_loop(loop)
        self._loop = loop

        async def _runner() -> None:
            if self._stop_requested.is_set():
                return
            opts_kwargs = {
                "listen_host": self.listen_host,
                "listen_port": self.port,
                "confdir": str(self.confdir),
            }
            if self.allow_hosts:
                opts_kwargs["allow_hosts"] = list(self.allow_hosts)
            opts = Options(**opts_kwargs)
            # 仅加载代理与 TLS 解密所需的 6 个核心插件（跳过 Web/Console/HAR/KeepServing 等 29 个重型插件）
            master = Master(opts, event_loop=loop)
            master.addons.add(
                core.Core(),
                proxyserver.Proxyserver(),
                dns_resolver.DnsResolver(),
                next_layer.NextLayer(),
                tlsconfig.TlsConfig(),
                errorcheck.ErrorCheck(),
                _AlienFlowsAddon(
                    self.flows_out,
                    self._started,
                    record_all_tls_fails=(not self.allow_hosts),
                ),
            )
            self._master = master
            if self._stop_requested.is_set():
                return
            try:
                await master.run()
            finally:
                ps = master.addons.get("proxyserver")
                if ps is not None:
                    for srv in list(getattr(ps, "servers", [])):
                        try:
                            await srv.stop()
                        except Exception:
                            pass
                pending = [t for t in asyncio.all_tasks(loop) if t is not asyncio.current_task()]
                for t in pending:
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

        try:
            loop.run_until_complete(_runner())
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self._master = None
            self._loop = None
            try:
                loop.close()
            except Exception:
                pass

    def is_alive(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def stop(self, timeout: float = 4.0) -> None:
        self._stop_requested.set()
        loop = self._loop
        master = self._master
        if loop is not None and master is not None:
            try:
                loop.call_soon_threadsafe(master.shutdown)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
