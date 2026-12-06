"""mitmdump addon：仅落盘奖励校验与外星仔核心额度接口，最大限度降低代理 I/O 延迟。

设计目标：
  - 外星仔核心接口（remain/duration、pc/ad/config、my_profile）保留请求头与响应体，
    用于自动提取新账号余额模板与额度校验；
  - 广告平台奖励校验（reward_video/reward 等）仅落盘轻量元数据（<300 字节），供 FlowMonitor O(1) 秒级感知；
  - 其余视频/图片/CDN/埋点流量直接透传不落盘，避免 base64 编码与磁盘写入拖慢广告加载速度。
"""
import base64
import json
import os
import time
from pathlib import Path

from mitmproxy import http, tls

OUT = Path(
    os.environ.get("ALIEN_FLOWS_OUT")
    or (Path(__file__).resolve().parent.parent / "logs" / "flows.jsonl")
)
OUT.parent.mkdir(parents=True, exist_ok=True)

MAX_API_BODY = 32_768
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


def _text(b: bytes) -> str:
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


def _write_rec(rec: dict) -> None:
    try:
        with OUT.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def request(flow: http.HTTPFlow):
    flow.metadata["t_req"] = time.time()


def response(flow: http.HTTPFlow):
    host = (flow.request.host or "").lower()
    path = flow.request.path or ""
    path_low = path.lower()

    # 1) 广告激励校验接口：极轻量元数据，零正文序列化开销
    if any(m in path_low for m in _REWARD_MARKERS):
        _write_rec(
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

    # 2) 外星仔核心余额/额度/资料接口：保留请求头与响应体供令牌提取与校验
    if "et-api.com" in host and any(k in path_low for k in _ET_KEEP_PATHS):
        _write_rec(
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
                "resp_body": _text(flow.response.get_content())[:MAX_API_BODY],
            }
        )


def tls_failed_client(data: tls.TlsData):
    sni = (data.client_conn.sni or "").lower()
    if "et-api.com" in sni or "pangolin" in sni or "csjplatform" in sni:
        _write_rec(
            {
                "ts": time.time(),
                "tls_fail": True,
                "host": data.client_conn.sni,
                "error": str(data.conn.error) if data.conn.error else "unknown",
            }
        )
