"""日志：控制台 + 文件 + 结构化事件（JSONL）。

结构化事件用于离线复盘（例如"onReward 距 onAdShown 多少秒"），
文本日志给人看，两者同源，不重复造轮子。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime
import os
from pathlib import Path
from typing import Any, Callable


def get_logs_summary(
    root: Path,
    cfg=None,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """统计 logs 目录内当前保留的日志文件数与总体积（字节）。"""
    target_log_dir = log_dir or (root / (getattr(cfg, "log_dir", "logs") if cfg else "logs"))
    files = 0
    total_bytes = 0
    if target_log_dir.exists():
        for p in target_log_dir.iterdir():
            if not p.is_file():
                continue
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            # 忽略 0 字节的空错误占位文件（如未触发异常的 faulthandler.log）
            if sz == 0 and p.name in ("ui_error.log", "faulthandler.log"):
                continue
            files += 1
            total_bytes += sz
    return {
        "dir": str(target_log_dir),
        "files": files,
        "bytes": total_bytes,
    }


def cleanup_run_artifacts(
    root: Path,
    cfg=None,
    log_dir: Path | None = None,
    clean_shots: bool = True,
    force: bool = False,
) -> dict[str, int]:
    """清理运行日志、抓包日志与卡死快照（保留有内容的异常日志）。

    默认策略（policy.auto_clean_logs=false）下不自动删除日志，便于在 logs/ 目录复盘排查；
    传 force=True 时强制执行清理（供前端「清理文件」按钮与自检收尾调用）。
    """
    counts = {"logs": 0, "flows": 0, "shots": 0}
    if not force:
        if os.environ.get("ALIEN_KEEP_LOGS") == "1":
            return counts
        if cfg is not None and not getattr(getattr(cfg, "policy", None), "auto_clean_logs", False):
            return counts

    target_log_dir = log_dir or (root / (getattr(cfg, "log_dir", "logs") if cfg else "logs"))
    if target_log_dir.exists():
        for pattern in ("run_*.log", "events_*.jsonl"):
            for p in target_log_dir.glob(pattern):
                try:
                    p.unlink(missing_ok=True)
                    counts["logs"] += 1
                except OSError:
                    pass
        for err_name in ("ui_error.log", "faulthandler.log"):
            err_f = target_log_dir / err_name
            if err_f.exists():
                try:
                    if err_f.stat().st_size == 0:
                        err_f.unlink(missing_ok=True)
                except OSError:
                    pass

    flow_candidates: list[Path] = [target_log_dir / "flows.jsonl"]
    mitm_rel = getattr(cfg, "mitm_flows", "") if cfg else ""
    if mitm_rel:
        mp = Path(mitm_rel)
        flow_candidates.append(mp if mp.is_absolute() else (root / mp))
    seen: set[str] = set()
    for fp in flow_candidates:
        key = str(fp)
        if key in seen:
            continue
        seen.add(key)
        if fp.exists():
            try:
                fp.unlink(missing_ok=True)
                counts["flows"] += 1
            except OSError:
                pass

    if clean_shots:
        shots_dir = root / "shots"
        if shots_dir.exists():
            for p in shots_dir.glob("stuck_*"):
                try:
                    p.unlink(missing_ok=True)
                    counts["shots"] += 1
                except OSError:
                    pass

    return counts


class Log:
    def __init__(self, log_dir: Path, verbose: bool = False, keep: int = 0):
        self._lock = threading.Lock()
        self._closed = False
        self.verbose = verbose
        self.sink: Callable[[str], None] | None = None
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.path = log_dir / f"run_{stamp}.log"
        self._f = self.path.open("a", encoding="utf-8")
        self.events_path = log_dir / f"events_{stamp}.jsonl"
        self._ef = self.events_path.open("a", encoding="utf-8")
        if keep > 0:
            self._prune(log_dir, keep)

    @staticmethod
    def _prune(log_dir: Path, keep: int) -> None:
        try:
            logs = sorted(log_dir.glob("run_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in logs[keep:]:
                old.unlink(missing_ok=True)
            evs = sorted(log_dir.glob("events_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in evs[keep:]:
                old.unlink(missing_ok=True)
        except Exception:
            pass

    def _emit(self, line: str) -> None:
        with self._lock:
            if not self._closed:
                try:
                    self._f.write(line + "\n")
                    self._f.flush()
                except (OSError, ValueError):
                    pass
        try:
            print(line, flush=True)
        except Exception:
            pass
        if self.sink:
            try:
                self.sink(line)
            except Exception:
                pass

    def info(self, msg: str) -> None:
        self._emit(f"[{datetime.now():%H:%M:%S}] {msg}")

    def debug(self, msg: str) -> None:
        if self.verbose:
            self.info(f"  · {msg}")

    def event(self, _event: str, **data: Any) -> None:
        rec = {"ts": round(time.time(), 3), "kind": _event, **data}
        with self._lock:
            if not self._closed:
                try:
                    self._ef.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    self._ef.flush()
                except (OSError, ValueError):
                    pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for f in (self._f, self._ef):
                try:
                    f.close()
                except Exception:
                    pass
