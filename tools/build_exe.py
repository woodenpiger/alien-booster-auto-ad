# -*- coding: utf-8 -*-
"""打包脚本：构建无私钥单文件 AlienBooster.exe，并产出干净可发布的 GitHub Release 目录。"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_VERSION = "v1.0.0-beta.2"

_USER_GUIDE_TXT = """============================================================
外星仔刷时长工具 · Windows 免安装便携版
============================================================

一、环境要求
1. Windows 10 / Windows 11（64 位）
2. 本机已安装 MuMu 模拟器（推荐 MuMu 12），且模拟器内已登录「外星仔加速器」
3. 首次运行无需安装 Python 或任何抓包工具（程序已内置抓包与 ADB 组件）

二、快速开始
1. 打开 MuMu 模拟器并登录外星仔账号，停留在「看广告 领时长」主页。
2. 建议在 MuMu 设置 -> 性能/其他中开启「Root 权限」（开启后程序会自动安装本机随机抓包证书，开启秒级抓包查额度与防卡死功能；未开 Root 也可自动降级直连运行）。
3. 双击运行 AlienBooster.exe。
4. 确认界面上方显示已读取到当前账号 UID 与可暂停时长后，点击「开始刷」即可全自动运行。
   - 「防频繁」开关默认关闭：单台模拟器每天刷 1~2 套（21~42 轮，未满 50 次/日）无需开启；关闭状态下全程不会因频控强杀 App，偶发遇到「请 XX 秒后再试」也只会自然等满倒计时后继续。
   - 仅当单台模拟器当日看广告超 50 次触发 30 秒限制时再按需开启「防频繁」（自动跳过插屏假冷却；剩余冷却 < 16s 时直接等待，剩余冷却 >= 16s 时会重启模拟器内的外星仔 App 清零 30 秒限制。若担心重启影响设备风控，保持关闭让程序自然等待即可）。
5. 每次刷完或点击停止后，程序会自动：
   - 关闭抓包代理并恢复模拟器为直连网络，不影响模拟器正常上网
   - 将本次运行日志（logs/run_*.log、events_*.jsonl）与抓包日志（logs/flows.jsonl）默认保留在程序同目录的 logs 文件夹内，方便异常排查与反馈

三、文件说明
- AlienBooster.exe   主程序（已内置抓包引擎、ADB 与证书挂载脚本）
- config.json        默认便携配置文件（adb_path 留空表示自动探测本机 MuMu 或内置 ADB）
- logs/              运行与抓包日志保存目录（首次运行自动创建，请定期清理）
- 使用说明.txt        本说明文档

四、日志保留与定时清理说明（重要）
1. 为方便排查广告加载异常或问题反馈，程序默认开启「保留日志（logs 目录）」，每次运行结束后不会自动删除日志，所有运行日志（run_*.log、events_*.jsonl）与抓包日志（flows.jsonl）均保存在同目录的 logs 文件夹中。
2. 请使用者定期清理 logs 文件夹中的历史日志，避免长期运行后日志越积越多占用磁盘空间，支持以下 3 种清理方式：
   - 方式一（推荐）：打开程序 -> 切到「实时运行日志」页 -> 点击「清理文件」一键清理历史日志，或点「打开目录」直接查看与挑选删除。
   - 方式二：直接进入本程序同目录下的 logs 文件夹手动删除旧日志文件。
   - 方式三：若希望每次刷完自动删除日志，可在「环境预检与配置」中关闭「保留日志（logs 目录）」并保存（或将 config.json 中的 policy.auto_clean_logs 改为 true）。

五、常见问题
1. 界面右上角或状态栏提示「未开 Root」：
   - 请在 MuMu 设置中打开 Root 权限并重启模拟器；或直接点击运行，程序会自动降级使用主页真值 + logcat 模式完成刷取。
2. 多开 / 模拟器端口不是 127.0.0.1:16384：
   - 程序已支持「四层自动发现」，启动时会自动通过本机 MuMuManager 识别任意数量、任意盘符的多开实例与真实动态端口（同时兼容雷电/蓝叠/夜神/USB 真机），多台同时开机时会优先自动选中正在运行外星仔的那一台。
   - 若启动程序后才新开了模拟器，点击界面右上角的「↻ 刷新」即可立即发现并切换；如需手动指定，也可在「环境预检与配置 -> ADB 序列号」填入端口号（如 16512）或留空/填 auto 切回自动识别。
3. 一直卡在「广告加载中」/ 长期刷广告无填充怎么办？（温和容错 + 原地刷新 + 防限流节奏）
   - 内置温和容错：程序每次会等满 32 秒走完广告 30 秒瀑布流，前 2 次超时不会强杀 App，仅原地短等（3s/10s）直接重试；仅当连续 3 次满 32 秒全失败（或 5 分钟内满 4 次）才兜底重启外星仔一次解锁。若反复兜底仍无广告，说明当前设备或网络已被广告平台降权，请按以下方法处理：
   - 先查网络：刷取期间请勿开启梯子 / VPN / 全局代理（国内穿山甲/倍孜/优量汇/Sigmob 遇海外或代理 IP 会直接 0 填充）；若同宽带多机并发被限流，可重拨宽带换公网 IP 或临时切手机热点。
   - 单模拟器原地刷新（遇卡加载/限流无填充时，以下两步必须同时做，只换机型无效——旧 CACHE_ANDROID_ID 与穿山甲 openudid 仍在本地缓存中）：
     (1) 在安卓系统设置里对「外星仔加速器」点「清除全部数据」（彻底清掉旧的 CACHE_ANDROID_ID 和所有广告 SDK 本地缓存的 did/openudid）；
     (2) 在 MuMu 设置 -> 设备里点「随机换真机型号（小米/OPPO/vivo）+ 随机 IMEI / Android ID / MAC」-> 重启模拟器 -> 重新登录外星仔。
   - 长期防降权与「每天两刷」续航参考：
     · 1 台模拟器每天两刷（42 轮/台）：穿山甲等高价源约 1~3 天降权，含倍孜/Sigmob 兜底总续航约 3~7 天，建议每 3~5 天或一旦卡加载时做一次 1 分钟原地刷新。
     · 2 个 MuMu 多开各刷 1 刷（一机一号、21 轮/台，推荐）：单机日刷量减半、远离 50 次频控线，高价源约 4~10 天，含兜底总续航约 7~15 天+，约 1~2 周或卡加载时原地刷新一次即可（两刷总耗时约 14~17 分钟）。
4. 本工具仅对每台电脑首次生成本机独立随机抓包 CA（保存在 %LOCALAPPDATA%\\AlienBooster\\mitm-ca），不包含他人账号令牌或共享证书私钥。
"""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_dist_runtime_files(dist_dir: Path) -> None:
    """清理发布目录中的本机账号凭据、共享 CA 私钥、旧日志与临时截图。"""
    for fname in ("balance_req.json", "accounts.json"):
        (dist_dir / fname).unlink(missing_ok=True)
    for dname in ("logs", "shots"):
        dp = dist_dir / dname
        if dp.exists():
            shutil.rmtree(dp, ignore_errors=True)
    ca_dir = dist_dir / "tools" / "mitm-ca"
    if ca_dir.exists():
        shutil.rmtree(ca_dir, ignore_errors=True)


def _write_portable_config(dist_dir: Path) -> Path:
    """写入跨电脑通用的便携版默认 config.json（adb_path 留空、adb_serial 为 auto，运行期自动探测）。"""
    src_cfg = ROOT / "config.json"
    data = json.loads(src_cfg.read_text(encoding="utf-8"))
    data["adb_path"] = ""
    data["adb_serial"] = "auto"
    data["adb_serials"] = []
    policy = data.setdefault("policy", {})
    policy["auto_clean_logs"] = False
    policy["rate_limit_opt"] = False
    policy["round_gap_min"] = 0.25
    policy["round_gap_max"] = 0.5
    dst_cfg = dist_dir / "config.json"
    dst_cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return dst_cfg


def build_release_bundle(dist_dir: Path, release_dir: Path, version: str = APP_VERSION) -> Path:
    """产出可直接作为 GitHub Release 上传的纯净目录。"""
    if release_dir.exists():
        shutil.rmtree(release_dir, ignore_errors=True)
    release_dir.mkdir(parents=True, exist_ok=True)

    exe_src = dist_dir / "AlienBooster.exe"
    cfg_src = dist_dir / "config.json"
    exe_dst = release_dir / "AlienBooster.exe"
    shutil.copy2(exe_src, exe_dst)

    readme_txt = release_dir / "使用说明.txt"
    readme_txt.write_text(_USER_GUIDE_TXT, encoding="utf-8")

    zip_path = release_dir / "AlienBooster-Windows-x64.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.write(exe_src, arcname="AlienBooster.exe")
        zf.write(cfg_src, arcname="config.json")
        zf.write(readme_txt, arcname="使用说明.txt")

    sha_exe = _sha256(exe_dst)
    sha_zip = _sha256(zip_path)
    (release_dir / "SHA256SUMS.txt").write_text(
        f"{sha_zip}  AlienBooster-Windows-x64.zip\n{sha_exe}  AlienBooster.exe\n",
        encoding="utf-8",
    )

    exe_mb = exe_dst.stat().st_size / (1024 * 1024)
    zip_mb = zip_path.stat().st_size / (1024 * 1024)
    notes = f"""# 外星仔刷时长工具 {version} (Windows x64 免安装版)

## 下载与使用
- 推荐下载 **[AlienBooster-Windows-x64.zip](./AlienBooster-Windows-x64.zip)**（{zip_mb:.2f} MB），解压后直接双击 `AlienBooster.exe` 运行；也可单独下载 **[AlienBooster.exe](./AlienBooster.exe)**（{exe_mb:.2f} MB）。
- 内置抓包引擎、ADB 驱动与自适应证书安装脚本，**无需在目标电脑安装 Python 或配置环境变量**。

## 核心特性
- **真值闭环防伪到账**：抓包 `reward_video/reward` 200 与保活余额接口（~80–160ms）提前退出，最终严格以主页「可暂停时长」与「三阶段 21 轮进度」真实增长为到账唯一凭据。
- **新账号自动抓包查额度**：切换/登录新账号启动后自动匹配并捕获该账号余额模板，无需手工抓包配置。
- **白名单域名解密防广告白屏 + 端口冲突自动避让**：内置抓包仅解密外星仔业务 API 与穿山甲/GroMore 奖励校验域，其余全部广告视频 CDN 与 Sigmob/贝兹 WebView 素材走原生 TLS 透传；若本机 `8080` 端口被其他代理软件占用则自动切至 `18080+` 空闲端口，且新增广告页白屏 31s 提前脱离重试。
- **反卡死与防频繁恢复**：「广告加载失败，点击重试」自动重试，连续失败自动重启刷新广告池，支持一键「防频繁」开关（跳过插屏假冷却 + 长冷却自动重启模拟器内 App 清零限制），非激励插屏秒切跳过。
- **全流程提速**：取消冗余稳态等待与媒体体写盘，实测单轮均速 ~18s（最快 ~11s），全天 21 轮约 6.4 分钟完成。
- **每台电脑独立安全证书 + 日志保留至 `logs/` 目录**：首次运行时在 `%LOCALAPPDATA%\\AlienBooster\\mitm-ca` 自动生成本机独立随机 CA；每次运行/停止后自动关闭代理并恢复模拟器直连网络，同时**默认将运行与抓包日志保留在程序同目录的 `logs/` 文件夹中**以便排查问题（请定期在软件「日志」页点击「清理文件」或手动清理 `logs/` 目录，也可在配置页切回刷完自动清理）。

## 文件校验（SHA-256）
```text
{sha_zip}  AlienBooster-Windows-x64.zip
{sha_exe}  AlienBooster.exe
```
"""
    (release_dir / "RELEASE_NOTES.md").write_text(notes, encoding="utf-8")
    # 使用说明.txt 已打包进 ZIP，release 目录仅保留简洁的 GitHub Release 资产文件
    readme_txt.unlink(missing_ok=True)
    return release_dir


def main() -> int:
    icon = ROOT / "app" / "assets" / "icon.ico"
    ui_dir = ROOT / "app" / "ui"
    tools_dir = ROOT / "tools"
    entry = ROOT / "app" / "app.py"
    dist_dir = ROOT / "dist"
    build_dir = ROOT / "build"

    if not icon.exists():
        print("ICON_MISSING", icon)
        return 2
    if not ui_dir.exists():
        print("UI_MISSING", ui_dir)
        return 2

    args = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--noupx",
        "--icon",
        str(icon),
        "--add-data",
        f"{ui_dir};ui",
        "--add-data",
        f"{icon};assets",
        "--add-data",
        f"{tools_dir / 'certmount.sh'};tools",
        "--add-data",
        f"{tools_dir / 'mitm_dump.py'};tools",
        "--paths",
        str(ROOT),
        "--collect-all",
        "webview",
        "--collect-all",
        "clr_loader",
        "--collect-all",
        "mitmproxy",
        "--collect-all",
        "mitmproxy_rs",
        "--collect-data",
        "certifi",
        "--collect-data",
        "uiautomator2",
        "--collect-data",
        "adbutils",
        "--hidden-import",
        "clr",
        "--hidden-import",
        "bottle",
        "--hidden-import",
        "alienbooster.mitm_embedded",
        "--exclude-module",
        "matplotlib",
        "--exclude-module",
        "numpy",
        "--exclude-module",
        "scipy",
        "--exclude-module",
        "pandas",
        "--exclude-module",
        "PIL._avif",
        "--exclude-module",
        "tornado",
        "--exclude-module",
        "urwid",
        "--exclude-module",
        "mitmproxy.tools.web",
        "--exclude-module",
        "mitmproxy.tools.console",
        "--exclude-module",
        "cv2",
        "--exclude-module",
        "rapidocr_onnxruntime",
        "--exclude-module",
        "frida",
        "--exclude-module",
        "django",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "PyQt5",
        "--exclude-module",
        "PySide6",
        "--name",
        "AlienBooster",
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(build_dir),
        "--specpath",
        str(build_dir),
        str(entry),
    ]

    print("CMD:", " ".join(args), flush=True)
    r = subprocess.run(args, cwd=str(ROOT))
    print("PYINSTALLER_EXIT:", r.returncode, flush=True)
    if r.returncode != 0:
        return r.returncode

    # 清理个人敏感档案、共享 CA 私钥与旧日志，生成便携默认 config.json + tools 脚本
    dist_dir.mkdir(parents=True, exist_ok=True)
    _clean_dist_runtime_files(dist_dir)
    dst_cfg = _write_portable_config(dist_dir)
    print("WROTE_PORTABLE_CFG:", dst_cfg, flush=True)

    dst_tools = dist_dir / "tools"
    dst_tools.mkdir(parents=True, exist_ok=True)
    for fname in ("mitm_dump.py", "certmount.sh"):
        sf = ROOT / "tools" / fname
        if sf.exists():
            shutil.copy2(sf, dst_tools / fname)
            print("COPIED_TOOL:", dst_tools / fname, flush=True)

    exe_path = dist_dir / "AlienBooster.exe"
    if exe_path.exists():
        mb = exe_path.stat().st_size / (1024 * 1024)
        print(f"EXE_READY: {exe_path} ({mb:.2f} MB)", flush=True)

    rel_dir = build_release_bundle(dist_dir, ROOT / "release")
    print("RELEASE_READY:", rel_dir, flush=True)
    if build_dir.exists():
        shutil.rmtree(build_dir, ignore_errors=True)
        print("CLEANED_BUILD_CACHE:", build_dir, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
