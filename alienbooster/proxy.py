"""代理守卫、抓包链路发现、令牌提取与托管抓包生命周期。

解决的核心问题：
  1. MuMu Android 全局代理 (`settings put global http_proxy 10.0.2.2:8080`) 是持久配置，
     而 mitmdump 是普通 Windows 进程；进程退出后模拟器立刻出现“网络连接错误”。
     -> 提供探测 (`get_proxy_status`) 与自愈 (`heal_dead_proxy`)，检测到死代理自动清理为直连。
  2. 多账号切换时旧 `balance_req.json` 残留在根目录或被错绑。
     -> 提供 `extract_balance_template_from_flows`，按实机剩余时长校验并从活跃 `flows.jsonl`
        提取匹配当前账号的 `remain/duration` 请求模板。
  3. 托管抓包 (`ManagedCapture`) 支持一键启用/关闭及 `atexit` 自动清理，避免残留死代理。
"""
from __future__ import annotations

import atexit
import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .adb import CREATE_NO_WINDOW, Adb, AdbError
from .balance import BalanceOracle, parse_remain_seconds
from .config import is_auto_serial
from .mitm_embedded import (
    ALLOW_MITM_HOSTS,
    EmbeddedMitmServer,
    get_per_pc_confdir,
    resolve_allow_hosts,
)

_LOCAL_PROXY_HOSTS = {"10.0.2.2", "127.0.0.1", "localhost", "0.0.0.0"}


class _NullLog:
    def info(self, msg: str) -> None:
        pass

    def debug(self, msg: str) -> None:
        pass


def is_port_listening(port: int, host: str = "127.0.0.1", timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _can_bind_local_port(port: int, host: str = "127.0.0.1") -> bool:
    if is_port_listening(port, host=host, timeout=0.15):
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        s.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def pick_free_local_port(preferred: int = 8080, fallback_start: int = 18080, fallback_count: int = 20) -> int:
    """优先使用首选端口，若被其他软件占用则自动切换空闲高端口，避免误复用第三方代理。"""
    if _can_bind_local_port(preferred):
        return int(preferred)
    for cand in range(int(fallback_start), int(fallback_start) + int(fallback_count)):
        if _can_bind_local_port(cand):
            return cand
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        try:
            s.close()
        except OSError:
            pass


def parse_host_port(proxy_str: str) -> tuple[str, int] | None:
    s = (proxy_str or "").strip()
    if not s or s in ("null", ":0", "None"):
        return None
    if ":" not in s:
        return None
    host, _, port_str = s.rpartition(":")
    try:
        port = int(port_str)
    except ValueError:
        return None
    if port <= 0 or port > 65535:
        return None
    return host.strip("[]"), port


def get_android_proxy(adb: Adb) -> str:
    raw = adb.shell("settings", "get", "global", "http_proxy", timeout=5).strip()
    if raw in ("", "null", ":0", "None"):
        return ""
    return raw


def clear_android_proxy(adb: Adb) -> bool:
    """清除 Android 全局代理并恢复直连。"""
    ok = False
    try:
        adb.shell("settings", "put", "global", "http_proxy", ":0", timeout=5)
        ok = True
    except AdbError:
        pass
    for key in ("http_proxy", "global_http_proxy_host", "global_http_proxy_port"):
        try:
            adb.shell("settings", "delete", "global", key, timeout=4)
        except AdbError:
            pass
    try:
        return get_android_proxy(adb) == "" or ok
    except AdbError:
        return ok


def _parse_mitmdump_port(cmd_line: str) -> int:
    m = re.search(r"(?:^|\s)(?:-p|--listen-port)(?:\s+|=)(\d{2,5})\b", cmd_line)
    if m:
        try:
            p = int(m.group(1))
            if 1 <= p <= 65535:
                return p
        except ValueError:
            pass
    return 8080


def _mitmdump_script_flows_candidates(port: int | None = None) -> list[Path]:
    """检查正在运行的 mitmdump 命令行参数中 -s 脚本对应的 logs/flows.jsonl（可按监听端口精确过滤）。"""
    out: list[Path] = []
    try:
        ps_cmd = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Get-CimInstance Win32_Process "
            "-Filter \"Name='mitmdump.exe' OR Name='python.exe'\" "
            "| Select-Object -ExpandProperty CommandLine"
        )
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            timeout=4,
            creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode != 0:
            return out
        text = r.stdout.decode("utf-8", "replace")
        for line in text.splitlines():
            if "mitm" not in line.lower():
                continue
            m = re.search(r"-s\s+([\"']?)([^\"'\r\n]+?mitm_dump\.py)\1", line, re.IGNORECASE)
            if m:
                if port is not None and _parse_mitmdump_port(line) != int(port):
                    continue
                script_path = Path(m.group(2).strip())
                cand = script_path.resolve().parent.parent / "logs" / "flows.jsonl"
                out.append(cand)
    except Exception:
        pass
    return out


def _has_mitmdump_on_port(port: int) -> bool:
    return bool(_mitmdump_script_flows_candidates(port=int(port)))


def discover_active_flows_path(root: Path, cfg_mitm_flows: str = "") -> Path | None:
    """发现当前实际写入中的 flows.jsonl（优先选择存在且最新更新的文件）。"""
    cands: list[Path] = []
    if cfg_mitm_flows:
        p = Path(cfg_mitm_flows)
        cands.append(p if p.is_absolute() else (root / p))
    cands.append(root / "logs" / "flows.jsonl")
    cands.extend(_mitmdump_script_flows_candidates())

    existing: list[Path] = []
    seen: set[str] = set()
    for p in cands:
        try:
            rp = str(p.resolve())
        except Exception:
            rp = str(p)
        if rp in seen:
            continue
        seen.add(rp)
        if p.exists() and p.is_file():
            existing.append(p)

    if not existing:
        return None
    # 优先选非空且最近修改的 flows.jsonl
    existing.sort(key=lambda p: (1 if p.stat().st_size > 0 else 0, p.stat().st_mtime), reverse=True)
    return existing[0]


def compute_ca_hash_name(ca_pem: Path | None) -> str:
    """计算 PEM 证书的 OpenSSL subject_hash_old 文件名（如 c8750f0d.0）。"""
    if ca_pem is None or not ca_pem.exists():
        return "c8750f0d.0"
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        cert = x509.load_pem_x509_certificate(ca_pem.read_bytes())
        subj_der = cert.subject.public_bytes(serialization.Encoding.DER)
        digest = hashlib.md5(subj_der).digest()
        h = int.from_bytes(digest[:4], "little")
        return f"{h:08x}.0"
    except Exception:
        return "c8750f0d.0"


def get_proxy_status(cfg, root: Path, managed_proc=None, managed=None) -> dict[str, Any]:
    adb = Adb(cfg.adb_path, cfg.adb_serial)
    flows = discover_active_flows_path(root, getattr(cfg, "mitm_flows", ""))
    managed_alive = bool(
        (managed is not None and getattr(managed, "is_running", lambda: False)())
        or (managed_proc is not None and managed_proc.poll() is None)
    )

    try:
        if is_auto_serial(adb.serial):
            discovered = adb.ensure_server(getattr(cfg, "adb_serials", None))
            if discovered:
                cfg.adb_serial = discovered
        if is_auto_serial(adb.serial):
            raise AdbError("未发现已启动的模拟器")
        proxy = get_android_proxy(adb)
    except Exception:
        try:
            discovered = adb.ensure_server(getattr(cfg, "adb_serials", None))
            if discovered and discovered != cfg.adb_serial:
                cfg.adb_serial = discovered
            if is_auto_serial(adb.serial):
                raise AdbError("未发现已启动的模拟器")
            proxy = get_android_proxy(adb)
        except Exception as e:
            return {
                "ok": False,
                "mode": "adb_offline",
                "android_proxy": "",
                "port": None,
                "port_alive": False,
                "flows_path": str(flows) if flows else "",
                "managed_by_us": managed_alive,
                "label": "设备离线",
                "detail": f"未连接到 ADB ({e})",
            }

    if not proxy:
        return {
            "ok": True,
            "mode": "direct",
            "android_proxy": "",
            "port": None,
            "port_alive": False,
            "flows_path": str(flows) if flows else "",
            "managed_by_us": managed_alive,
            "label": "直连正常",
            "detail": "Android 未设置全局代理，网络直连",
        }

    hp = parse_host_port(proxy)
    if not hp:
        return {
            "ok": False,
            "mode": "dead_proxy",
            "android_proxy": proxy,
            "port": None,
            "port_alive": False,
            "flows_path": str(flows) if flows else "",
            "managed_by_us": managed_alive,
            "label": "异常代理配置",
            "detail": f"代理格式无效: {proxy}",
        }

    host, port = hp
    if host in _LOCAL_PROXY_HOSTS:
        alive = is_port_listening(port)
        occupied = alive or (not _can_bind_local_port(port))
        if occupied:
            managed_port = getattr(managed, "port", None) if managed is not None else None
            owned_by_managed = alive and managed_alive and (managed_port is None or int(managed_port) == int(port))
            if owned_by_managed or (alive and _has_mitmdump_on_port(port)):
                return {
                    "ok": True,
                    "mode": "capture_ok",
                    "android_proxy": proxy,
                    "port": port,
                    "port_alive": True,
                    "flows_path": str(flows) if flows else "",
                    "managed_by_us": owned_by_managed,
                    "label": f"抓包在线 :{port}",
                    "detail": f"代理 {proxy} 与本地监听端口 {port} 均正常",
                }
            return {
                "ok": False,
                "mode": "foreign_proxy",
                "android_proxy": proxy,
                "port": port,
                "port_alive": alive,
                "flows_path": "",
                "managed_by_us": False,
                "label": f"端口被占用 :{port}",
                "detail": f"Android 指向 {proxy}，但本地 :{port} 已被外部程序占用（启动时将自动切换空闲端口）",
            }
        return {
            "ok": False,
            "mode": "dead_proxy",
            "android_proxy": proxy,
            "port": port,
            "port_alive": False,
            "flows_path": str(flows) if flows else "",
            "managed_by_us": managed_alive,
            "label": "失效代理 (断网风险)",
            "detail": f"Android 代理指向 {proxy}，但本机端口 {port} 未监听",
        }

    return {
        "ok": True,
        "mode": "capture_ok",
        "android_proxy": proxy,
        "port": port,
        "port_alive": True,
        "flows_path": str(flows) if flows else "",
        "managed_by_us": managed_alive,
        "label": f"外部代理 {proxy}",
        "detail": f"Android 指向外部代理 {proxy}",
    }


def heal_dead_proxy(cfg, root: Path, log=None, managed=None) -> dict[str, Any]:
    """检测并清理无监听进程的死代理，防止模拟器出现网络连接错误。"""
    proc = getattr(managed, "_proc", None) if managed is not None else None
    st = get_proxy_status(cfg, root, managed_proc=proc, managed=managed)
    if st.get("mode") != "dead_proxy":
        return {**st, "healed": False}

    adb = Adb(cfg.adb_path, cfg.adb_serial)
    cleared = clear_android_proxy(adb)
    if managed is not None:
        managed._owns_proxy = False
    msg = (
        f"检测到失效代理 {st.get('android_proxy')}（本地端口 {st.get('port')} 未监听），"
        "已自动清除并恢复直连网络"
    )
    if log is not None:
        log.info("⚠ " + msg)
    after = get_proxy_status(cfg, root, managed_proc=proc, managed=managed)
    return {**after, "healed": cleared, "heal_msg": msg}


def _decode_flow_body(body: str) -> bytes:
    if not body:
        return b""
    if body.startswith("<b64:") and body.endswith(">"):
        try:
            return base64.b64decode(body[5:-1])
        except Exception:
            return b""
    return body.encode("latin1", "ignore")


def extract_balance_template_from_flows(
    flows_path: Path | None,
    expected_remain: int | None = None,
    tolerance: int = 180,
    start_offset: int = 0,
) -> tuple[dict[str, Any] | None, int | None]:
    """从 flows.jsonl 提取最近一条与实机剩余时长匹配的 remain/duration 请求模板。"""
    if flows_path is None or not flows_path.exists():
        return None, None

    try:
        size = int(flows_path.stat().st_size)
        offset = start_offset if 0 <= start_offset <= size else 0
        with flows_path.open("rb") as f:
            f.seek(offset)
            chunk = f.read()
        raw_lines = chunk.decode("utf-8", errors="replace").splitlines()
    except Exception:
        return None, None

    matched_lines = [ln for ln in raw_lines if "remain/duration" in ln]
    if not matched_lines:
        return None, None

    oracle = BalanceOracle(_NullLog())
    rejected_auths: set[str] = set()

    try:
        for line in reversed(matched_lines):
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("status") != 200:
                continue
            headers = rec.get("req_headers") or {}
            auth = next(
                (v for k, v in headers.items() if k.lower() == "authorization" and v),
                "",
            )
            if not auth or auth in rejected_auths:
                continue

            body_remain = parse_remain_seconds(_decode_flow_body(rec.get("resp_body", "")))
            if expected_remain is not None:
                if body_remain is None or abs(body_remain - expected_remain) > tolerance:
                    continue

            host = rec.get("host") or "api.et-api.com"
            path_raw = rec.get("path") or ""
            u = urlparse(path_raw)
            url = f"https://{host}{u.path}" + (f"?{u.query}" if u.query else "")
            tpl = {
                "url": url,
                "method": rec.get("method", "POST"),
                "headers": headers,
            }
            oracle._tpl = tpl
            q = oracle.query()
            if not q.ok or q.remain is None:
                rejected_auths.add(auth)
                continue
            if expected_remain is not None and abs(q.remain - expected_remain) > tolerance:
                rejected_auths.add(auth)
                continue
            return tpl, int(q.remain)
    finally:
        oracle.close()

    return None, None


class ManagedCapture:
    """可控的抓包生命周期管理器（优先内置 mitmproxy，支持新模拟器自动推装证书与退出自动清理）。"""

    def __init__(self) -> None:
        self._embedded: EmbeddedMitmServer | None = None
        self._proc: subprocess.Popen | None = None
        self._port: int = 8080
        self._owns_proxy: bool = False
        self._atexit_registered: bool = False
        self._last_adb_path: str = ""
        self._last_adb_serial: str = ""
        self._last_flows_path: Path | None = None
        self._auto_clean_flows: bool = False
        self._last_ca_freshly_mounted: bool = False

    @property
    def port(self) -> int:
        return self._port

    def is_running(self) -> bool:
        if self._embedded is not None and self._embedded.is_alive():
            return True
        if self._proc is not None and self._proc.poll() is None:
            return True
        return False

    def _ensure_atexit(self) -> None:
        if not self._atexit_registered:
            atexit.register(self.cleanup)
            self._atexit_registered = True

    @staticmethod
    def _find_mitmdump() -> str | None:
        hit = shutil.which("mitmdump")
        if hit:
            return hit
        cands = [
            Path(sys.executable).resolve().parent / "Scripts" / "mitmdump.exe",
            Path(sys.executable).resolve().parent / "mitmdump.exe",
        ]
        for c in cands:
            if c.exists():
                return str(c)
        return None

    @staticmethod
    def _resolve_tools_dir(root: Path) -> Path:
        meipass = getattr(sys, "_MEIPASS", None)
        cands = [
            root / "tools",
            Path(__file__).resolve().parents[1] / "tools",
        ]
        if meipass:
            cands.append(Path(meipass) / "tools")
        for base in cands:
            if (base / "certmount.sh").exists() or (base / "mitm_dump.py").exists():
                return base
        return root / "tools"

    @staticmethod
    def _is_ca_present(adb: Adb, cert_name: str, expected_pem: Path | None = None) -> bool:
        expected_norm = ""
        if expected_pem is not None and expected_pem.exists():
            try:
                expected_norm = re.sub(
                    r"\s+", "", expected_pem.read_text(encoding="utf-8", errors="replace")
                )
            except Exception:
                expected_norm = ""

        # Android 14/15 Conscrypt 优先读取 /apex/com.android.conscrypt/cacerts；
        # 直接用 ls -d 检测（避免 adb shell sh -c 多参数剥离引号导致 Android 15 返回空串误判）。
        apex_dir = "/apex/com.android.conscrypt/cacerts"
        has_apex = False
        try:
            apex_chk = adb.shell("ls", "-d", apex_dir, timeout=5)
            has_apex = apex_dir in apex_chk and "No such file" not in apex_chk
        except Exception:
            has_apex = False

        target_dirs = (apex_dir,) if has_apex else ("/system/etc/security/cacerts",)
        for cacert_dir in target_dirs:
            remote_path = f"{cacert_dir}/{cert_name}"
            try:
                chk = adb.shell("ls", remote_path, timeout=5)
                if cert_name not in chk or "No such file" in chk:
                    continue
                if not expected_norm:
                    return True
                remote_pem = adb.shell("cat", remote_path, timeout=5)
                remote_norm = re.sub(r"\s+", "", remote_pem)
                if remote_norm and remote_norm == expected_norm:
                    return True
            except Exception:
                continue
        return False

    def _ensure_ca_mounted(
        self,
        adb: Adb,
        tools_dir: Path,
        ca_pem: Path | None = None,
        log=None,
    ) -> bool:
        """确保新模拟器系统证书目录已挂载本机专属 mitmproxy CA；若未开 Root 返回 False。"""
        self._last_ca_freshly_mounted = False
        pem_path = ca_pem if (ca_pem is not None and ca_pem.exists()) else (tools_dir / "mitm-ca" / "mitmproxy-ca-cert.pem")
        cert_name = compute_ca_hash_name(pem_path)
        if self._is_ca_present(adb, cert_name, pem_path):
            return True

        if not pem_path.exists():
            if log is not None:
                log.info(f"⚠ 缺少抓包根证书文件 {pem_path}，跳过代理")
            return False

        certmount = tools_dir / "certmount.sh"
        try:
            adb.push(pem_path, f"/data/local/tmp/{cert_name}", timeout=15)
            if certmount.exists():
                adb.push(certmount, "/data/local/tmp/certmount.sh", timeout=15)
                adb.shell("chmod", "755", "/data/local/tmp/certmount.sh", timeout=5)
        except Exception as e:
            if log is not None:
                log.info(f"⚠ 推送 CA 证书到模拟器失败: {e}")
            return False

        is_root = False
        use_su = False
        try:
            id_out = adb.shell("id", timeout=5)
            is_root = "uid=0" in id_out
        except Exception:
            is_root = False

        if not is_root:
            try:
                subprocess.run(
                    [adb.adb, "-s", adb.serial, "root"],
                    capture_output=True,
                    timeout=8,
                    creationflags=CREATE_NO_WINDOW,
                )
                time.sleep(2.0)
                adb.ensure_server()
                id_out = adb.shell("id", timeout=5)
                is_root = "uid=0" in id_out
            except Exception:
                is_root = False

        if not is_root:
            try:
                su_out = adb.shell("su", "-c", "id", timeout=5)
                if "uid=0" in su_out:
                    use_su = True
                    is_root = True
            except Exception:
                pass

        if not is_root:
            if log is not None:
                log.info("⚠ 当前模拟器未开启 Root（无法挂载系统抓包证书），已保持直连以防断网")
            return False

        try:
            if use_su:
                adb.shell(f"su -c 'sh /data/local/tmp/certmount.sh {cert_name}'", timeout=12)
            else:
                adb.shell("sh", "/data/local/tmp/certmount.sh", cert_name, timeout=12)
        except Exception as e:
            if log is not None:
                log.info(f"⚠ 挂载系统 CA 证书失败: {e}")
            return False

        mounted = self._is_ca_present(adb, cert_name, pem_path)
        if mounted:
            self._last_ca_freshly_mounted = True
            if log is not None:
                log.info(f"✓ 已自动向当前模拟器安装并挂载本机独立抓包证书（{cert_name}）")
        return mounted

    def _start_proxy_backend(self, flows_out: Path, tools_dir: Path, port: int) -> tuple[bool, str, str]:
        """优先启动内置 mitmproxy 服务；无法导入时退回外置 mitmdump.exe。"""
        src_ca = tools_dir / "mitm-ca"
        effective_allow = resolve_allow_hosts(ALLOW_MITM_HOSTS)
        mode_tag = "白名单透传" if effective_allow else "全量解密"
        # 1) 优先内置 DumpMaster（首次在无 tools/mitm-ca 时于 %LOCALAPPDATA% 自动生成随机 CA）
        try:
            srv = EmbeddedMitmServer(
                flows_out=flows_out,
                confdir=src_ca if src_ca.exists() else None,
                port=port,
                listen_host="127.0.0.1",
                allow_hosts=effective_allow,
            )
            if srv.start(timeout=6.0) and is_port_listening(port, timeout=0.6):
                self._embedded = srv
                actual_tag = "白名单透传" if srv.allow_hosts else "全量解密"
                return True, f"内置引擎·{actual_tag}", ""
            err_msg = srv.error or f"内置抓包服务未能在 {port} 端口就绪"
            srv.stop()
        except ImportError:
            err_msg = ""
        except Exception as e:
            err_msg = f"内置抓包引擎启动异常: {e!r}"

        # 2) 回退外置 mitmdump.exe（源码开发态兜底）
        mitmdump = self._find_mitmdump()
        addon = tools_dir / "mitm_dump.py"
        if not mitmdump:
            return False, "", (err_msg or "内置 mitmproxy 不可用且未找到 mitmdump.exe")
        if not addon.exists():
            return False, "", f"缺少抓包脚本 {addon}"

        cmd = [mitmdump, "--listen-host", "127.0.0.1", "-p", str(port)]
        confdir = get_per_pc_confdir(src_ca if src_ca.exists() else None)
        cmd.extend(["--set", f"confdir={confdir}"])
        for pat in effective_allow:
            cmd.extend(["--allow-hosts", pat])
        cmd.extend(["-s", str(addon)])

        env = {**os.environ, "ALIEN_FLOWS_OUT": str(flows_out)}
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
        deadline = time.time() + 6.0
        while time.time() < deadline:
            if is_port_listening(port):
                return True, f"外部 mitmdump·{mode_tag}", ""
            if self._proc.poll() is not None:
                self._proc = None
                return False, "", "mitmdump 启动失败并提前退出"
            time.sleep(0.2)
        self._stop_proc()
        return False, "", f"mitmdump 未能在 {port} 端口就绪"

    def enable(self, cfg, root: Path, log=None, port: int = 8080) -> dict[str, Any]:
        adb = Adb(cfg.adb_path, cfg.adb_serial)
        discovered = adb.ensure_server(getattr(cfg, "adb_serials", None))
        if discovered and discovered != cfg.adb_serial:
            cfg.adb_serial = discovered
        self._last_adb_path = cfg.adb_path
        self._last_adb_serial = adb.serial

        if is_auto_serial(adb.serial) or adb.serial not in adb.list_online_devices():
            return {
                "ok": False,
                "msg": f"未检测到在线模拟器（{adb.serial or '自动识别'}），请先启动 MuMu 模拟器",
            }

        tools_dir = self._resolve_tools_dir(root)
        flows_out = root / "logs" / "flows.jsonl"
        flows_out.parent.mkdir(parents=True, exist_ok=True)
        self._last_flows_path = flows_out
        self._auto_clean_flows = (
            bool(getattr(getattr(cfg, "policy", None), "auto_clean_logs", False))
            and os.environ.get("ALIEN_KEEP_LOGS") != "1"
        )

        actual_port = int(port)
        need_start = True
        default_tag = "白名单透传" if resolve_allow_hosts(ALLOW_MITM_HOSTS) else "全量解密"
        backend_label = f"内置引擎·{default_tag}"
        if self.is_running() and is_port_listening(self._port):
            actual_port = self._port
            need_start = False
            reuse_allow = (
                list(self._embedded.allow_hosts)
                if self._embedded is not None
                else resolve_allow_hosts(ALLOW_MITM_HOSTS)
            )
            reuse_tag = "白名单透传" if reuse_allow else "全量解密"
            backend_label = f"复用内置引擎·{reuse_tag}"
        elif not _can_bind_local_port(actual_port):
            if is_port_listening(actual_port) and _has_mitmdump_on_port(actual_port):
                need_start = False
                backend_label = "复用外部 mitmdump"
            else:
                actual_port = pick_free_local_port(preferred=18080)
                if log is not None:
                    log.info(
                        f"⚠ 本机 {port} 端口已被其他程序占用，自动切换至空闲抓包端口 :{actual_port}"
                    )

        # 每次新建抓包会话前清理超大旧流文件，避免历史脏流拖慢读取与占满磁盘
        if need_start and flows_out.exists():
            try:
                if flows_out.stat().st_size > 262_144:
                    flows_out.write_text("", encoding="utf-8")
            except Exception:
                pass
        if not flows_out.exists():
            try:
                flows_out.touch()
            except Exception:
                pass

        if need_start:
            ok_srv, backend_label, err_msg = self._start_proxy_backend(flows_out, tools_dir, actual_port)
            if not ok_srv:
                return {"ok": False, "msg": err_msg}
            self._ensure_atexit()
        self._port = actual_port

        ca_pem: Path | None = None
        if self._embedded is not None:
            ca_pem = self._embedded.confdir / "mitmproxy-ca-cert.pem"
        else:
            pc_ca = get_per_pc_confdir() / "mitmproxy-ca-cert.pem"
            if pc_ca.exists():
                ca_pem = pc_ca
            elif (tools_dir / "mitm-ca" / "mitmproxy-ca-cert.pem").exists():
                ca_pem = tools_dir / "mitm-ca" / "mitmproxy-ca-cert.pem"

        # 新模拟器或新机自动推装并挂载系统 CA；若未 Root/失败则撤回服务且绝不开启代理
        if not self._ensure_ca_mounted(adb, tools_dir, ca_pem=ca_pem, log=log):
            self._stop_proc()
            return {
                "ok": False,
                "msg": "模拟器未开启 Root 或系统证书挂载失败，已保持直连（改用主页真值与 logcat 模式）",
            }

        try:
            adb.shell("settings", "put", "global", "http_proxy", f"10.0.2.2:{actual_port}", timeout=5)
            self._owns_proxy = True
            self._ensure_atexit()
        except Exception as e:
            self._stop_proc()
            return {"ok": False, "msg": f"设置 Android 代理失败: {e}"}

        if log is not None:
            log.info(f"✓ 后台抓包链路已开启（{backend_label} 10.0.2.2:{actual_port} → {flows_out.name}）")
        active_allow = (
            list(self._embedded.allow_hosts)
            if self._embedded is not None
            else resolve_allow_hosts(ALLOW_MITM_HOSTS)
        )
        mode_tag = "白名单透传" if active_allow else "全量解密"
        st = get_proxy_status(cfg, root, managed_proc=self._proc, managed=self)
        return {
            "ok": True,
            "status": st,
            "port": actual_port,
            "allow_hosts": active_allow,
            "flows_path": str(flows_out),
            "ca_freshly_mounted": bool(self._last_ca_freshly_mounted),
            "msg": f"抓包链路已就绪（:{actual_port} · {mode_tag}）",
        }

    def _stop_proc(self) -> None:
        emb = self._embedded
        self._embedded = None
        if emb is not None:
            try:
                emb.stop(timeout=4.0)
            except Exception:
                pass
        p = self._proc
        self._proc = None
        if p is None:
            return
        try:
            if p.poll() is None:
                p.terminate()
                p.wait(timeout=3)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass

    def disable(self, cfg, root: Path, log=None, clean_flows: bool | None = None) -> dict[str, Any]:
        self._last_adb_path = cfg.adb_path
        target_serial = (
            self._last_adb_serial
            if is_auto_serial(cfg.adb_serial) and not is_auto_serial(self._last_adb_serial)
            else cfg.adb_serial
        )
        adb = Adb(cfg.adb_path, target_serial)
        had_proxy = False
        try:
            discovered = adb.ensure_server(getattr(cfg, "adb_serials", None))
            if discovered:
                self._last_adb_serial = discovered
                if not is_auto_serial(discovered):
                    cfg.adb_serial = discovered
            if not is_auto_serial(adb.serial):
                had_proxy = bool(get_android_proxy(adb))
                clear_android_proxy(adb)
        except Exception:
            pass
        self._stop_proc()
        self._owns_proxy = False
        if clean_flows is None:
            should_clean = (
                bool(getattr(getattr(cfg, "policy", None), "auto_clean_logs", False))
                and os.environ.get("ALIEN_KEEP_LOGS") != "1"
            )
        else:
            should_clean = bool(clean_flows)
        if should_clean:
            self._clean_flows_file(cfg, root)
        if log is not None and had_proxy:
            log.info("✓ 已清理 Android 全局代理，恢复直连网络")
        st = get_proxy_status(cfg, root, managed_proc=self._proc, managed=self)
        return {"ok": True, "status": st, "msg": "已关闭代理并恢复直连网络"}

    def _clean_flows_file(self, cfg=None, root: Path | None = None) -> None:
        cands: list[Path] = []
        if self._last_flows_path is not None:
            cands.append(self._last_flows_path)
        if root is not None:
            cands.append(root / "logs" / "flows.jsonl")
            if cfg is not None and getattr(cfg, "mitm_flows", ""):
                mp = Path(cfg.mitm_flows)
                cands.append(mp if mp.is_absolute() else (root / mp))
        for fp in cands:
            try:
                if fp.exists():
                    fp.unlink(missing_ok=True)
            except OSError:
                pass

    def cleanup(self, clean_flows: bool | None = None) -> None:
        """退出时自动回收由本程序托管的代理与抓包服务；是否删除抓包日志由 auto_clean_logs 控制。"""
        if self._owns_proxy and self._last_adb_path and self._last_adb_serial:
            try:
                clear_android_proxy(Adb(self._last_adb_path, self._last_adb_serial))
            except Exception:
                pass
            self._owns_proxy = False
        self._stop_proc()
        should_clean = self._auto_clean_flows if clean_flows is None else bool(clean_flows)
        if should_clean:
            self._clean_flows_file()
