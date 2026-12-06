<div align="center">

# AlienBooster · 外星仔全自动刷时长助手

**Windows 免安装便携版 · 液态玻璃双主题 · 四层多开自动发现 · 白名单抓包真值闭环**

[![Release](https://img.shields.io/badge/Release-v1.0.0--beta.2-0066CC?style=flat-square)](https://github.com/woodenpiger/alien-booster-auto-ad/releases)
[![Web Page](https://img.shields.io/badge/Web%20Docs-在线交互页-5B4CE2?style=flat-square)](https://woodenpiger.github.io/alien-booster-auto-ad/)
[![Engine](https://img.shields.io/badge/Engine-v3.0.0-2b84e8?style=flat-square)](#核心升级)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20x64-0078D4?style=flat-square)](#快速开始)
[![Android](https://img.shields.io/badge/Android-7--15%20%7C%20MuMu%2012-18794E?style=flat-square)](#快速开始)

面向 **外星仔加速器**（`com.etalien.booster`）的 Windows 全自动刷时长桌面工具。<br/>
自动完成每日 **3 阶段 21 轮** 激励任务，稳定领取 **360 分钟（6 小时）** 可暂停加速时长。

[在线交互式介绍页](https://woodenpiger.github.io/alien-booster-auto-ad/) · [快速开始](#快速开始) · [界面预览](#界面预览) · [限流与防风控](#限流与防风控指南) · [发行校验](#发行包校验)

<br/>

<img src="./docs/assets/ui-control-light.png" alt="AlienBooster 主控制台（亮色液态玻璃）" width="84%" />

</div>

---

## 核心升级

相比初版重构（`e0ccd50`），`v1.0.0-beta.2` 聚焦零配置开箱与长期稳定运行：

- **四层多开自动发现**：`MuMuManager` 原生识别 + 150ms 并发端口快筛 + `boot_id` 别名去重 + 优先选中外星仔在线实例，顶栏支持 **`↻ 刷新`** 一键切端口（默认 `adb_serial: "auto"`）。
- **4 域白名单防白屏 & 端口避让**：仅解密外星仔与穿山甲奖励校验 4 域，广告视频与 WebView 素材原生 TLS 透传；兼容 Android 14/15 Conscrypt 证书挂载；本机 `:8080` 被占用时自动切换 `:18080–18099`。
- **32s 温和容错与防劫持**：对齐 30s 聚合瀑布流（前 2 次超时不强杀 App，连败 3 次才兜底重启）；纯白屏 ~31s 复核三信号提前脱离；识别 Sigmob 结束页结算；外跳浏览器直接 `am force-stop` 强停切回。
- **真值闭环与默认留日志**：抓包 + `onReward()` + 余额接口毫秒早退（`~0.9s/轮`），**仅以主页时长或 21 轮进度真实上涨记入成功**；结束或退出必还原模拟器直连（`http_proxy=null`），日志默认保留至 `logs/` 并支持界面一键清理。
- **按需「防频繁」开关**：默认关闭（单机每日 ≤ 50 次无需开启，保持 `~18–22s/轮`）；单机超 50 次触发官方 30s 拦截时按需打开。

---

## 界面预览

| 亮色液态玻璃（默认） | 曜石暗镜（Obsidian） |
| :---: | :---: |
| <img src="./docs/assets/ui-control-light.png" alt="亮色液态玻璃主控制台" width="100%" /> | <img src="./docs/assets/ui-control-obsidian.png" alt="曜石暗镜主控制台" width="100%" /> |

<details>
<summary><b>展开查看工作流动画、预检配置、多账号与实时日志截图</b></summary>

<br/>

<div align="center">
  <img src="./docs/assets/workflow-animation.gif" alt="6 步闭环工作流动画" width="88%" />
  <br/>
  <sub>查看 <a href="./docs/assets/workflow-animation.svg">高清矢量版（workflow-animation.svg）</a></sub>
</div>

<br/>

| 环境预检与代理守卫 | 多账号档案 & 实时日志 |
| :---: | :---: |
| <img src="./docs/assets/ui-system-config.png" alt="环境预检与配置" width="100%" /> | <img src="./docs/assets/ui-logs.png" alt="实时运行日志" width="100%" /> |

</details>

---

## 实测表现

| 场景 | 实测耗时 / 表现 | 备注 |
| :--- | :--- | :--- |
| **单套 21 轮（+6 小时）** | Android 15 约 **`6.5–7.5 分钟`** / Android 12 约 **`7.5–8.5 分钟`** | 单轮均速 `~18–22s`，短广告最快 `~10.3s` |
| **每天两刷（42 轮 / +12 小时）** | 总耗时约 **`14–17 分钟`** | 推荐 2 个 MuMu 多开一机一号，高价源续航 `7–15 天+` |
| **单机超 50 次（开防频繁）** | 单套约 **`11 分 16 秒`**（`~30.15s/轮`） | 全程零撞锁报错 |
| **桌面端内存 & 回归验证** | 运行 `163–234 MB` / 闲置 `21–30 MB` | 洁净室 `4/4` 通过 · 故障模拟 `6/6` 通过 |

---

## 快速开始

1. 前往 [Releases](https://github.com/woodenpiger/alien-booster-auto-ad/releases) 下载 **`AlienBooster-Windows-x64.zip`** 并解压（零 Python 依赖）。
2. 启动 MuMu 模拟器 12（建议开 Root；未开 Root 自动降级直连模式），打开并登录外星仔加速器停留在主页。
3. 双击运行 **`AlienBooster.exe`**，程序自动发现端口并读出 UID 与可暂停时长。
4. 点击 **「开始刷」** 即可自动刷满今日 `21/21`（日常保持「防频繁」关闭）。

<details>
<summary><b>常用配置项与开发者 CLI 命令</b></summary>

- 核心配置（[`config.json`](./config.json)）：`adb_serial: "auto"` · `policy.rounds: 40` · `policy.load_fail_max: 3` · `policy.rate_limit_opt: false` · `policy.auto_clean_logs: false`
- 源码与自检命令：
  ```bash
  pip install -r requirements.txt
  python app/app.py
  python -m alienbooster.cli --selfcheck
  python tools/build_exe.py
  AlienBooster.exe --verify-capture-and-cleanup verify_report.json
  ```

</details>

---

## 发行包校验

| 资产文件 | 体积 | SHA-256 校验值 |
| :--- | :---: | :--- |
| `AlienBooster-Windows-x64.zip` | `44.11 MB` | `b17aff9f5540168c3528d9c9b099386ebb0efa01ee5246f69793dfa1663bb9cc` |
| 压缩包内 `AlienBooster.exe` | `44.43 MB` | `fad94a7d0551cf69da9417a5d4133cc12ba932be479c9c124eaf9b7bf7c8c4f9` |

---

## 限流与防风控指南

实际使用中会遇到**两种完全不同的限流**，处理方式不同，请先对号入座：

### 1. 广告联盟无填充限流（最常见 · 一直卡「广告加载中」）

- **内置温和防加权保护**：程序默认拉满 **32 秒**完整等待 GroMore 30s 官方瀑布流且中途不无效补点；前 2 次满 32 秒超时**不强杀 App**（仅原地退避 `3s / 10s` 重试），连续 **3 次**满 32 秒全失败（或 5 分钟内累计满 4 次）才兜底重启 1 次解除加载锁死——避免频繁 `force-stop` 向平台制造「请求未曝光」加重风控。
- **解除限流 3 步排查**：
  1. **排查网络与 IP**：刷取期间**务必关闭梯子 / VPN / 全局代理**（国内穿山甲 / 倍孜 / 优量汇 / Sigmob 遇代理或海外 IP 会直接返回 **0 填充**）；同宽带多机并发被限流时，重拨宽带更换公网 IP 或临时切手机热点验证。
  2. **清除「外星仔加速器」全部数据（关键步骤）**：进入安卓系统设置 → 应用管理 → 外星仔加速器 → 点击 **清除全部数据**，彻底清理旧的 `CACHE_ANDROID_ID` 与各广告 SDK 本地缓存的 `did / openudid`。
  3. **MuMu 随机换真机 + 改设备码并重启**：进入 MuMu 设置 → **设备** → 随机换主流真机型号（小米 / OPPO / vivo）+ 随机 IMEI / Android ID / MAC → **重启模拟器** → 重新登录外星仔即可恢复满额广告填充。

> [!IMPORTANT]
> **第 2 步与第 3 步必须同时执行！** 只改模拟器机型而不清除外星仔 App 全部数据，旧的 `CACHE_ANDROID_ID` 与穿山甲 `openudid` 仍残留在本地缓存中，依然会被广告平台识别为同一台降权设备。

- **长期防降权与「每天两刷（42 轮 / +12 小时）」续航对照**：

| 刷取方式 | 穿山甲 / 优量汇高价源续航 | 含倍孜 / Sigmob 兜底总续航 | 建议维护节奏 |
| :--- | :---: | :---: | :--- |
| **1 台模拟器每天两刷（42 轮/台）** | 约 `1–3 天` | 约 **`3–7 天`** | 每 `3–5 天` 或遇卡加载时做 1 次 1 分钟原地刷新 |
| **2 个 MuMu 多开各刷 1 刷（一机一号、21 轮/台，推荐）** | 约 `4–10 天` | 约 **`7–15 天+`** | 单机日刷量减半且远离 50 次门槛，约 `1–2 周` 刷新一次（每天两刷总耗时依然仅约 `14–17 分钟`，顶栏一键切端口） |

### 2. 客户端 50 次/日 频控（弹出「请 XX 秒后再试」）

- **单机 ≤ 50 次/日（如日常 1~2 套，21~42 轮）**：保持主控制台与配置页的 **`防频繁` 开关为关闭（默认）**。关闭状态下全程不因频控强杀 App，保持 `~18–22s/轮` 全速连刷，偶发提示自然等满倒计时继续。
- **单机 > 50 次/日**：触发官方 30 秒间隔拦截时按需点亮 **`防频繁：开`**（`policy.rate_limit_opt: true`）——过滤透明插屏假冷却，将轮间冷却收紧至 `30.15s`（单套约 `11 分 16 秒`，零撞锁）；剩余冷却 `< 16s` 平稳等待，剩余冷却 `≥ 16s` 自动重启模拟器内的「外星仔加速器」App 清零内存计时（**不会**关闭或重启 Windows 桌面端）。
- **权衡建议**：若担心频繁重启 App 影响设备风控，直接保持关闭自然等待，或改用上文 **2 个 MuMu 多开「一机一号」** 分摊次数。

### 3. 安全、隐私与代理清理

- 绝无共享私钥或他人凭据；首次抓包仅在本机 `%LOCALAPPDATA%\AlienBooster\mitm-ca` 现场生成独立随机 CA；任务结束、点击停止或关闭窗口均必定清空模拟器 `http_proxy` 恢复直连上网，运行与抓包日志默认保留在 `logs/` 供复盘（可在界面一键清理）。

---

> **免责声明**：本项目仅用于学习研究 Android 自动化测试、本地 HTTPS 抓包分析与 Windows 桌面客户端工程实践，请勿用于任何违反服务条款或法律法规的用途；使用者需自行承担运行本工具所产生的一切风险与责任。
