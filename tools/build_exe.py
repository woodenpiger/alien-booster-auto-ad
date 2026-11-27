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
APP_VERSION = "v1.0.0"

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
4. 确认界面上方显示已读取到当前账号 UID 与可暂停时长后，点击「开始刷」即可全自动运行；若账号今日看广告超 50 次触发 30 秒限制，可按需打开主按钮旁的「防频繁」开关（自动跳过插屏假冷却，并在长冷却时自动重启模拟器内的外星仔 App 清零限制）。
5. 每次刷完或点击停止后，程序会自动：
   - 清理本次运行日志（logs/run_*.log、events_*.jsonl）
   - 清理抓包缓存日志（logs/flows.jsonl）与临时截图
   - 关闭代理并恢复模拟器为直连网络，不影响模拟器正常上网

三、文件说明
- AlienBooster.exe   主程序（已内置抓包引擎、ADB 与证书挂载脚本）
- config.json        默认便携配置文件（adb_path 留空表示自动探测本机 MuMu 或内置 ADB）
- 使用说明.txt        本说明文档

四、常见问题
1. 界面右上角或状态栏提示「未开 Root」：
   - 请在 MuMu 设置中打开 Root 权限并重启模拟器；或直接点击运行，程序会自动降级使用主页真值 + logcat 模式完成刷取。
2. 多开 / 模拟器端口不是 127.0.0.1:16384：
   - 可直接在工具内「设置」修改 ADB 端口，或由程序启动时自动探测常见模拟器端口。
3. 本工具仅对每台电脑首次生成本机独立随机抓包 CA（保存在 %LOCALAPPDATA%\\AlienBooster\\mitm-ca），不包含他人账号令牌或共享证书私钥。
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
    """写入跨电脑通用的便携版默认 config.json（adb_path 留空，运行期自动探测）。"""
    src_cfg = ROOT / "config.json"
    data = json.loads(src_cfg.read_text(encoding="utf-8"))
    data["adb_path"] = ""
    policy = data.setdefault("policy", {})
    policy["auto_clean_logs"] = True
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
- **反卡死与防频繁恢复**：「广告加载失败，点击重试」自动重试，连续失败自动重启刷新广告池，触发每日 50 次防频繁限制自动冷却退避，非激励插屏秒切跳过。
- **全流程提速**：取消冗余稳态等待与媒体体写盘，实测单轮均速 ~18s（最快 ~11s），全天 21 轮约 6.4 分钟完成。
- **每台电脑独立安全证书 + 刷完自动清理**：首次运行时在 `%LOCALAPPDATA%\\AlienBooster\\mitm-ca` 自动生成本机独立随机 CA；每次运行/停止后自动清理运行日志、抓包日志与模拟器代理，恢复直连不留残留。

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
