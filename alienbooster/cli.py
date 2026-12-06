"""命令行入口。

    python -m alienbooster.cli --dry
    python -m alienbooster.cli --rounds 5
    python -m alienbooster.cli --rounds 5 --verbose
"""
from __future__ import annotations

import argparse
import sys
import threading
from pathlib import Path

from .config import app_root, load_config
from .logutil import Log, cleanup_run_artifacts
from .runner import Runner


def main(argv=None) -> int:
    if sys.stdout:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="外星仔加速器 · 自动刷时长 v3")
    ap.add_argument("--rounds", type=int, default=None)
    ap.add_argument("--dry", action="store_true", help="只读状态，不点击")
    ap.add_argument("--selfcheck", action="store_true", help="环境预检（不消耗广告次数）")
    ap.add_argument("--refresh-balance", action="store_true", help="重新抓取本账号余额请求模板")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--config", default=None)
    args = ap.parse_args(argv)

    cfg_path = Path(args.config) if args.config else app_root() / "config.json"
    cfg = load_config(cfg_path)
    if args.rounds:
        cfg.policy.rounds = args.rounds
    cfg.policy.verbose = args.verbose or cfg.policy.verbose
    cfg.policy.dry_run = args.dry

    errs = cfg.validate()
    if errs and not args.dry:
        for e in errs:
            print(f"✗ 配置错误: {e}")
        return 2

    log = Log(app_root() / cfg.log_dir, verbose=cfg.policy.verbose)
    if args.refresh_balance:
        return _refresh_balance(cfg, log)
    if args.selfcheck:
        return _selfcheck(cfg, log)
    if args.dry:
        return _dry(cfg, log)

    stop = threading.Event()
    runner = Runner(cfg, log, stop)
    try:
        if not runner.start():
            return 1
        runner.run(cfg.policy.rounds)
    except KeyboardInterrupt:
        log.info("■ 手动中断")
    finally:
        runner.shutdown()
        log.close()
        cleaned = cleanup_run_artifacts(app_root(), cfg)
        if any(cleaned.values()):
            print(
                f"✓ 已自动清理运行日志({cleaned['logs']})、抓包日志与快照({cleaned['shots']})，代理已恢复直连",
                flush=True,
            )
        else:
            print(
                f"✓ 代理已恢复直连，本次运行日志已保留至 {app_root() / cfg.log_dir}（请定期清理）",
                flush=True,
            )
    return 0


def _refresh_balance(cfg, log) -> int:
    """重启 App，从活跃 mitmproxy flows 里重新提取当前账号的 remain/duration 请求模板。"""
    import json
    import time as _t
    from pathlib import Path
    from urllib.parse import urlparse
    from . import ui
    from .adb import Adb
    from .balance import BalanceOracle
    from .config import app_root as root
    from .device import Device
    from .proxy import discover_active_flows_path, extract_balance_template_from_flows

    base = root()
    flows = discover_active_flows_path(base, getattr(cfg, "mitm_flows", ""))
    if flows is None:
        flows = base / (getattr(cfg, "mitm_flows", "") or "logs/flows.jsonl")

    offset = 0
    if flows.exists():
        try:
            with flows.open("r", encoding="utf-8", errors="replace") as f:
                offset = sum(1 for _ in f)
        except Exception:
            offset = 0

    adb = Adb(cfg.adb_path, cfg.adb_serial)
    discovered = adb.ensure_server(getattr(cfg, "adb_serials", None))
    if discovered:
        cfg.adb_serial = discovered
    adb.shell("am", "force-stop", cfg.app_package)
    _t.sleep(1.0)
    launch_act = getattr(cfg, "launch_activity", "") or cfg.main_activity
    try:
        adb.shell("am", "start", "-n", launch_act)
    except Exception:
        if launch_act != cfg.main_activity:
            adb.shell("am", "start", "-n", cfg.main_activity)
        else:
            raise
    log.info(f"等待 App 启动并发出 remain/duration（最长 40s，流文件 {flows}）…")

    best = None
    deadline = _t.time() + 40
    while _t.time() < deadline:
        _t.sleep(1.0)
        cur_flows = discover_active_flows_path(base, getattr(cfg, "mitm_flows", "")) or flows
        if not cur_flows.exists():
            continue
        try:
            lines = cur_flows.read_text(encoding="utf-8", errors="replace").splitlines()
            slice_lines = lines[offset:] if len(lines) >= offset else lines
            for line in slice_lines:
                if "remain/duration" not in line:
                    continue
                rec = json.loads(line)
                if rec.get("status") == 200:
                    best = rec
            flows = cur_flows
        except Exception:
            continue
        if best:
            break

    # 若新偏移里未出现（例如复用了现有缓存页面），再按当前主页剩余时长在已有流里匹配
    tpl = None
    expected_remain = None
    try:
        dev = Device(cfg, log)
        if dev.connect():
            p = ui.parse_main_page(dev.dump(retry=0), cfg)
            if p is not None:
                expected_remain = p.remain_sec
    except Exception:
        expected_remain = None

    if best:
        u = urlparse(best["path"])
        tpl = {
            "url": "https://" + best["host"] + u.path + (f"?{u.query}" if u.query else ""),
            "method": best.get("method", "POST"),
            "headers": best.get("req_headers") or {},
        }
    elif flows.exists():
        tpl, _ = extract_balance_template_from_flows(flows, expected_remain=expected_remain)

    if not tpl:
        log.info("✗ 没抓到 remain/duration：检查 mitmdump 是否在跑 / 代理是否为 10.0.2.2:8080")
        return 1

    out = base / "balance_req.json"
    out.write_text(json.dumps(tpl, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info(f"✓ 已写入 {out}")

    o = BalanceOracle(log, template_path=out)
    if not o.load_template():
        log.info("✗ 模板加载失败")
        return 1
    r = o.query()
    log.info(f"{'✓' if r.ok else '✗'} 验证余额: {r.remain} {r.error}")
    return 0 if r.ok else 1

def _selfcheck(cfg, log) -> int:
    """环境预检：不点击、不消耗广告次数。"""
    import time as _t
    from . import ui
    from .adb import Adb, LogcatReader
    from .balance import BalanceOracle
    from .config import app_root as root
    from .device import Device

    ok = True
    adb = Adb(cfg.adb_path, cfg.adb_serial)
    discovered = adb.ensure_server(getattr(cfg, "adb_serials", None))
    if discovered:
        cfg.adb_serial = discovered
    dev = Device(cfg, log)
    if not dev.connect():
        log.info("✗ adb/u2 连接失败")
        return 1
    log.info("✓ adb 连接")

    st = dev.screen_state()
    log.info(f"  前台状态: {st}")
    page = ui.parse_main_page(dev.dump(), cfg)
    if page:
        log.info(
            f"  主页: 进度 {page.stage_summary()} | 主页时长 {ui.format_hms(page.remain_sec)} | "
            f"按钮 {'可点' if page.target else '无'} | 完成 {page.finished}"
        )
    else:
        log.info("✗ 主页控件树解析失败")
        ok = False

    oracle = BalanceOracle(log, template_path=root() / "balance_req.json")
    if oracle.load_template():
        r = oracle.query()
        log.info(f"{'✓' if r.ok else '✗'} 余额预言机: {r.remain} "
                 f"({r.latency*1000:.0f}ms) {r.error}")
        ok = ok and r.ok
    else:
        log.info("✗ 无余额请求模板 balance_req.json")
        ok = False

    lc = LogcatReader(adb)
    if lc.start():
        _t.sleep(2.0)
        n = lc.seq
        lc.stop()
        log.info(f"{'✓' if n > 0 else '✗'} logcat 读取: 2s 内 {n} 行")
        ok = ok and n > 0
    else:
        log.info("✗ logcat 启动失败")
        ok = False

    log.info("=== 预检 " + ("通过" if ok else "未通过") + " ===")
    log.close()
    return 0 if ok else 1

def _dry(cfg, log) -> int:
    """只读：连接 + 读主页 + 查余额。"""
    from . import ui
    from .adb import Adb
    from .balance import BalanceOracle
    from .config import app_root as root
    from .device import Device

    adb = Adb(cfg.adb_path, cfg.adb_serial)
    discovered = adb.ensure_server(getattr(cfg, "adb_serials", None))
    if discovered:
        cfg.adb_serial = discovered
    dev = Device(cfg, log)
    if not dev.connect():
        return 1
    st = dev.screen_state()
    log.info(f"前台状态: {st}")
    if st == "MAIN":
        page = ui.parse_main_page(dev.dump(), cfg)
        if page:
            log.info(
                f"主页: UID {page.uid or '—'} | 进度 {page.stage_summary()} | "
                f"主页时长 {ui.format_hms(page.remain_sec)} | "
                f"按钮 {'可点' if page.target else '无'} | 加载中 {page.loading}"
            )
    oracle = BalanceOracle(log, template_path=root() / "balance_req.json")
    if oracle.load_template():
        r = oracle.query()
        log.info(f"余额预言机: {'ok' if r.ok else 'fail'} {r.remain} {r.error}")
    else:
        log.info("余额预言机: 无模板")
    log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
