<div align="center">

# AlienBooster · 外星仔全自动刷时长助手

**Windows 便携免安装 · 液态玻璃双主题桌面端 · 内置抓包与真值闭环验证**

[![Platform](https://img.shields.io/badge/Platform-Windows%20x64-0066CC?style=flat-square)](#快速开始windows-免安装便携版)
[![Android](https://img.shields.io/badge/Emulator-MuMu%2012%20%2F%20ADB-18794E?style=flat-square)](#环境要求)
[![Capture](https://img.shields.io/badge/MITM-Embedded%20%3A8080%20CA-2b84e8?style=flat-square)](#安全隐私与自动清理说明)
[![UI](https://img.shields.io/badge/UI-Liquid%20Glass%20%2F%20Obsidian-14161C?style=flat-square)](#界面与核心功能详解)

面向 **外星仔加速器（MuMu Android 客户端）** 的自动化时长获取桌面工具。<br/>
通过 **ADB 自动化 + 内置 mitmproxy 抓包 + 主页控件真值双重核验**，全自动完成每日 3 阶段 21 轮激励任务（总计 **360 分钟 / 6 小时**），跑完自动清理日志并还原直连网络。

<br/>

<img src="./docs/assets/ui-control-light.png" alt="AlienBooster 主控制台（亮色液态玻璃）" width="84%" />

</div>

---

## 目录

- [核心特性](#核心特性)
- [工作原理与工作流动画](#工作原理与工作流动画)
- [界面与核心功能详解](#界面与核心功能详解)
- [实测速度与资源表现](#实测速度与资源表现)
- [快速开始（Windows 免安装便携版）](#快速开始windows-免安装便携版)
- [配置参数说明](#配置参数说明)
- [安全、隐私与自动清理说明](#安全隐私与自动清理说明)
- [源码目录与二次构建](#源码目录与二次构建)
- [常见问题与免责声明](#常见问题与免责声明)

---

## 核心特性

- **真值闭环防伪到账**：不再只信广告回调或倒计时。内置 `:8080` 抓包监听 `/api/ad/union/mediation/reward_video/reward/` 与保活 HTTPS 余额接口（`~80–160ms` 延迟）提前早退，回到主页后**严格比对「可暂停时长」与「三阶段 21 轮进度」真实增长**才计为成功。
- **新账号 ~3 秒自动抓包对齐**：切换新账号或首次使用时，自动探测并保存当前 UID 专属余额请求模板（若暂无匹配模板，自动重启一次模拟器内 App 捕获对齐），告别手工导包、改 Token。
- **按需开关的「防频繁」优化引擎**：主控制台按钮右侧与配置页均提供 **`防频繁：关 / 开`** 独立切换开关（默认关闭，用时点亮）。开启后自动识别每日 50 次后的 30 秒本地防频繁机制：过滤主页自弹透明插屏造成的 25 秒假冷却，在**剩余冷却 ≥ 16 秒时自动重启模拟器内「外星仔加速器」App** 清零内存频控计时，短冷却则直接平稳退避。
- **全链路防卡死与偏航守护**：自动识别「广告加载失败，点击重试」、秒级跳过非激励透明插屏（如 `PortraitTransparentAdActivity`）、拦截提前领奖诱导弹窗并将中途误跳落地页 / 下载页拉回广告。
- **单机独立随机 CA + 刷完零残留**：首次运行仅在本机 `%LOCALAPPDATA%\AlienBooster\mitm-ca` 生成独立随机证书（绝不含共享私钥或他人凭据）；每次运行结束或手动停止后自动清空运行日志、抓包流与截图，并重置模拟器 `http_proxy` 恢复直连。
- **免安装单文件 & 双光学主题**：44 MB 便携压缩包已内置 ADB 驱动、mitmproxy 引擎与证书挂载脚本，无需安装 Python；界面支持 **亮色液态玻璃** 与 **曜石暗镜（Obsidian）** 一键切换。

---

## 工作原理与工作流动画

下图演示从连接设备、生成独立证书到真值验真与防频繁闭环的完整 6 步流程：

<div align="center">
  <img src="./docs/assets/workflow-animation.gif" alt="AlienBooster 6 步全自动闭环工作流动画" width="92%" />
  <br/>
  <sub>查看 <a href="./docs/assets/workflow-animation.svg">高清矢量版动画（workflow-animation.svg）</a></sub>
</div>

<br/>

### 端到端协作架构

```mermaid
flowchart LR
    UI["桌面端 UI<br/>(pywebview · 780×512)"] --> Bridge["App Bridge<br/>线程安全控制与热配置"]
    Bridge --> Runner["Runner 调度引擎<br/>轮次 / 防频繁 / 重启控制"]
    Runner <--> Device["ADB + uiautomator2<br/>1080×1920 控件与 Activity 监控"]
    Runner <--> Capture["内置 mitmproxy (:8080)<br/>本机独立 CA + flows.jsonl"]
    Capture <--> Emu["MuMu 模拟器<br/>外星仔加速器 App"]
    Device <--> Emu
    Runner --> Oracle["BalanceOracle 保活查询<br/>remain/duration 校对"]
    Runner --> Clean["结束自动清理<br/>清日志 / flows / 还原直连"]
```

### 六步闭环拆解

| 步骤 | 模块 | 执行细节 |
| :--- | :--- | :--- |
| **01 · 设备连接与独立 CA** | [adb.py](./alienbooster/adb.py) / [proxy.py](./alienbooster/proxy.py) | 自动搜索注册表、常见盘符或内置 `adbutils` 定位 `adb.exe`，连接模拟器；首次在本机生成随机 CA 并自动挂载系统证书，启用内嵌 `:8080` 抓包（未开 Root 时自动降级为纯主页真值 + `logcat` 模式）。 |
| **02 · 新号自动抓包对齐** | [runner.py](./alienbooster/runner.py) / [balance.py](./alienbooster/balance.py) | 读取外星仔主页当前 UID、可暂停时长与三阶段进度。若当前 UID 暂无已保存的额度接口模板，自动重启一次模拟器内的「外星仔加速器」抓取 `/v2/account/remain/duration` 请求并验证与主页时长一致。 |
| **03 · 起播与防偏航守护** | [ad.py](./alienbooster/ad.py) / [device.py](./alienbooster/device.py) | 点击「看广告 领时长」或「广告加载失败，点击重试」。若遇到透明非激励插屏则立即切回重试；若播放中被跳转至落地页 / 下载页（如 `BZDpActivity`）则立即拉回，连续异常自动重启刷新广告池。 |
| **04 · 抓包 + 余额双信号早退** | [flows.py](./alienbooster/flows.py) / [ad.py](./alienbooster/ad.py) | 监听 `reward_video/reward` 200 放行包，配合保活连接查询余额增长；确认奖励发放后立即通过 `am start --activity-clear-top` 快速拉回主页（均值约 `471ms`），无需苦等后段挽留弹窗。 |
| **05 · 主页 UI 严格真值核验** | [ui.py](./alienbooster/ui.py) / [runner.py](./alienbooster/runner.py) | 返回 `MainActivity` 后立即解析控件树（均值约 `422ms`，超过 2 秒未刷新则自动下拉刷新一次），只有「可暂停时长」或「三阶段 21 轮完成数」确实上涨才记入成功轮次。 |
| **06 · 防频繁优化与自动清理** | [runner.py](./alienbooster/runner.py) / [logutil.py](./alienbooster/logutil.py) | 开启 **「防频繁」** 后对 30 秒限制自适应退避或重启 App 清零；到达目标或今日 `21/21` 全部完成后，自动清空运行日志、`flows.jsonl`、临时截图并清零模拟器 `http_proxy`。 |

---

## 界面与核心功能详解

### 1. 主控制台：亮色液态玻璃 & 曜石暗镜双主题

| 亮色液态玻璃（默认） | 曜石暗镜模式（Obsidian） |
| :---: | :---: |
| <img src="./docs/assets/ui-control-light.png" alt="亮色液态玻璃主控台" width="100%" /> | <img src="./docs/assets/ui-control-obsidian.png" alt="曜石暗镜主控台" width="100%" /> |

- **顶部状态与账号胶囊**：实时显示空闲 / 运行中 / 已刷完状态、绑定 UID 与昵称、当前 ADB 端口，以及右上角一键切换 **亮色玻璃 / 曜石暗镜** 开关。
- **核心时长展示卡 + 三阶段实时条**：直观对齐外星仔当日全部 3 个阶段奖励额度：
  - **阶段一**：`9 轮 × 20 分钟 = 180 分钟`
  - **阶段二**：`3 轮 × 30 分钟（1.5 倍增幅）= 90 分钟`
  - **加油包**：`9 轮 × 10 分钟 = 90 分钟`
  - **每日合计**：`21 轮 = 360 分钟（6 小时）`，每次增量均带 `+X 分钟` 与今日剩余可刷分钟数提示。
- **「防频繁：关 / 开」按需切换开关（位于主按钮右侧，支持运行中热切换）**：
  - **默认关闭（`防频繁：关`）**：适合每日累计激励未满 50 次的账号，不主动施加 30 秒间隔等待、不重启 App，保持约 `18–22s/轮` 全速连刷。
  - **按需打开（`防频繁：开`）**：当设备当日累计观看超过 50 次触发官方客户端 `RewardVideoHelper` 的 30 秒间隔拦截时一键开启：
    1. 收紧轮间冷却至 `30.15s` 并精确识别官方整型截断余量，避免重复触发拦截提示；
    2. 过滤主页弹窗引发的透明插屏假冷却，跳过非激励广告后直接进入下一轮；
    3. 当剩余冷却 **`≥ 16 秒`**（如遇 7 秒短广告或真插屏冷却，距上次冷却重启 ≥ 25 秒）时，通过 ADB 执行 `am force-stop` + `am start` **自动关闭并重启模拟器内的外星仔加速器 App** 清零内存频控计时，比干等 20–27 秒更省时；常规 `8–12s` 短冷却则平稳直接等待。

---

### 2. 环境预检、代理守卫与运行配置

<div align="center">
  <img src="./docs/assets/ui-system-config.png" alt="环境预检、代理链路守卫与运行配置" width="84%" />
</div>

- **四项只读预检**：点击「运行预检」即时核验 `ADB 连接`、`前台页面`、`主页控件` 与 `余额接口` 延迟，不消耗任何广告次数。
- **代理链路守卫**：实时展示当前处于直连状态还是 `:8080` 抓包状态，支持手动独立启停抓包，以及一键「修复断网 / 清代理」（防止意外断网导致模拟器无法上网）。
- **液态玻璃配置表单**：采用定制内凹玻璃数字步进器与胶囊拨片开关配置 ADB 端口、轮数上限（默认 40）、总时长上限（默认 40 分钟）、`到账后立即退出` 与 `防频繁优化`，配置保存在 `config.json` 并实时同步主控台。

---

### 3. 多账号档案管理 & 实时运行日志

| 多账号档案管理 | 实时运行日志与筛选 |
| :---: | :---: |
| <img src="./docs/assets/ui-accounts.png" alt="多账号档案管理" width="100%" /> | <img src="./docs/assets/ui-logs.png" alt="实时运行日志" width="100%" /> |

- **多账号档案管理**：自动按 UID 记录昵称、备注名、专属余额接口模板与当日三阶段完成进度；支持多开或换号后一键「切换」「改名」「删除」本地档案，不影响模拟器内的游戏账号本身。
- **实时运行日志**：基于 `requestAnimationFrame` 节流合并渲染最近 400 行运行轨迹，支持「全部 / 到账 / 告警」分类筛选与一键复制。

---

## 实测速度与资源表现

以下数据均来自实机连续多轮全套（21 轮 / 日）实测采样统计：

| 场景 / 指标 | 实测耗时 / 占用 | 说明 |
| :--- | :--- | :--- |
| **50 次以内账号（极速直刷）** | **`~18s – 22s / 轮`** | 全天 21 轮约 **6.5 – 7.5 分钟**完成；遇 7s 短广告时最快约 `10.3s` 结束单轮 |
| **超 50 次账号（开启「防频繁」优化）** | **`~30.15s / 轮`** | 实测全套 21 轮（+360 分钟）约 **11 分 16 秒**完成，全程零次撞锁报错 |
| **脚本侧到账收尾与验真总开销** | **`~0.9s / 轮`** | 到账后快速退回主页均值 **`471ms`** + 主页控件真实增长校验均值 **`422ms`** |
| **桌面端工作集内存** | **`~163 – 234 MB`（闲置回落 `~21 – 30 MB`）** | 平衡 GPU 渲染与自动内存裁剪，跑满后释放后台抓包自动回落 |

---

## 快速开始（Windows 免安装便携版）

### 环境要求

1. **Windows 10 / Windows 11（64 位）**。
2. 本机已安装 **MuMu 模拟器 12**（默认连接端口 `127.0.0.1:16384`，支持在配置页调整多开端口）。
3. 模拟器内已登录「外星仔加速器」，停留在可看到「看广告 领时长」的主页界面。
4. *(推荐)* 在 MuMu 设置 → 性能 / 其他中开启 **Root 权限**，以便程序首次自动安装与挂载本机独立抓包证书（开启 `reward_video/reward` 毫秒级早退与新号自动抓包对齐；若未开 Root 也可自动降级为纯主页 + `logcat` 模式运行）。

### 四步上手

1. 前往 Releases 下载 **`AlienBooster-Windows-x64.zip`**（或单文件 `AlienBooster.exe`）并解压到任意纯英文或常规目录。
2. 启动 MuMu 模拟器并打开登录好账号的「外星仔加速器」主页。
3. 双击运行 **`AlienBooster.exe`**（无需安装 Python 或任何运行库）。
4. 确认界面已自动读出当前账号 UID 与可加速时长；若当天该设备刷取已超 50 次可点亮主按钮右侧的 **`防频繁`** 开关，最后点击 **「开始刷时长」** 即可全自动运行至今日 `21/21` 完成。

---

## 配置参数说明

程序同目录下的 `config.json` 可通过界面修改，也可直接编辑关键策略项：

| 配置路径 | 默认值 | 含义说明 |
| :--- | :---: | :--- |
| `adb_path` | `""` | 留空时按「配置路径 → 注册表 → 常见盘符 → PATH → 内置 `adbutils`」跨电脑自动探测 `adb.exe`。 |
| `adb_serial` | `"127.0.0.1:16384"` | 目标模拟器 ADB 地址（多开时修改对应端口即可）。 |
| `policy.rounds` | `40` | 单次启动的目标成功轮数上限（一般设为大于 21，刷满今日进度自动停止）。 |
| `policy.max_total_minutes` | `40` | 单次运行硬超时保护上限（分钟）。 |
| `policy.round_gap_min` / `max` | `0.25` / `0.5` | 普通轮次间随机轻量冷却（秒）。 |
| `policy.instant_exit` | `true` | 到账后立刻快速退出广告返回主页，不等待结束挽留窗。 |
| `policy.rate_limit_opt` | `false` | **防频繁保护优化开关**：`false` 时不主动锁 30s 间隔与重启 App；`true` 时启用 `30.15s` 精确退避 + 插屏假等待过滤 + 冷却 ≥16s 自动重启外星仔 App。 |
| `policy.auto_clean_logs` | `true` | 每次运行结束或点击停止后自动删除运行日志、`flows.jsonl` 抓包缓存与临时截图，并恢复直连代理。 |

---

## 安全、隐私与自动清理说明

- **本机独立随机 CA 证书**：工具绝不在安装包或代码中附带任何固定证书私钥。首次启用抓包时，会在当前电脑的 `%LOCALAPPDATA%\AlienBooster\mitm-ca` 目录下现场随机生成一张仅供本机与当前模拟器使用的 CA 证书并写入系统信任区。
- **用完即清，不干扰正常上网**：每次任务完成、点击停止或关闭主窗口时，[proxy.py](./alienbooster/proxy.py) 与 [logutil.py](./alienbooster/logutil.py) 会自动终止内置 `mitmproxy` 引擎、删除 `logs/run_*.log` / `events_*.jsonl` / `flows.jsonl` 与临时截图，并将模拟器 `settings global http_proxy` 重置恢复为直连（`null`）。
- **个人数据仅保存在本地运行目录**：运行后本地生成的 `accounts.json`（含账号额度查询参数）、`balance_req.json` 仅存放在本机工作目录，**不会包含在发布压缩包中**。如需二次分发或提交仓库，请勿上传本地运行产生的 `accounts.json` 与 `balance_req.json`。

---

## 源码目录与二次构建

### 核心目录结构

```text
AUTO ad/
├── app/
│   ├── app.py                  # pywebview 主窗口、Bridge API 与自检入口
│   ├── assets/                 # 应用图标等资源
│   └── ui/                     # 液态玻璃双主题前端 (HTML / CSS / ES Module JS)
├── alienbooster/
│   ├── adb.py                  # ADB 封装与 logcat 流式监听器
│   ├── ad.py                   # 广告会话状态机（打开 / 看护 / 早退 / 关闭 / 防外跳）
│   ├── balance.py              # HTTPS Keep-Alive 余额预言机
│   ├── config.py               # 跨电脑 ADB 探测、配置校验与向后兼容加载
│   ├── device.py               # 设备前后台状态分类与控件树抓取
│   ├── flows.py                # flows.jsonl O(1) 增量扫描器
│   ├── logutil.py              # 运行日志与结束后自动清理工具
│   ├── mitm_embedded.py        # 冻结单文件内嵌版 mitmproxy 6-addon Master
│   ├── proxy.py                # 本机独立随机 CA 生成、证书挂载与代理链路守卫
│   ├── runner.py               # 核心刷取调度、真值核验与防频繁重启优化
│   └── ui.py                   # 外星仔主页控件解析与三阶段/时长真值增长核对
├── tools/
│   ├── build_exe.py            # PyInstaller 单文件打包 + 干净 Release 压缩包生成器
│   ├── certmount.sh            # Android Root 证书挂载脚本
│   └── mitm_dump.py            # 抓包过滤与奖赏回调落盘脚本
├── docs/assets/                # README 高清截图与工作流动画资源
└── config.json                 # 默认配置模板
```

### 从源码运行、单文件打包与自检

1. **安装 Python 依赖**（建议使用 Python 3.11+）：
   ```bash
   pip install pywebview uiautomator2 adbutils mitmproxy pillow requests pyinstaller
   ```
2. **源码直接启动桌面端**：
   ```bash
   python app/app.py
   ```
3. **打包干净便携版 `AlienBooster.exe` 与 `release/AlienBooster-Windows-x64.zip`**：
   ```bash
   python tools/build_exe.py
   ```
   构建脚本会自动清洗旧凭据与日志、将 `adb_path` 置空写入通用默认 `config.json`，并在 `release/` 目录输出含 SHA-256 校验文件的发布产物。
4. **运行发行版全链路抓包与清理自检**（先开启 MuMu 模拟器）：
   ```bash
   ./release/AlienBooster.exe --verify-capture-and-cleanup verify_report.json
   ```
   当报告中 `"all_ok": true`、`"tls_fails": 0` 且 `"post_proxy_mode": "direct"` 时，表明当前机器抓包、证书信任、额度查询与自动清理链路全部正常。

---

## 常见问题与免责声明

<details>
<summary><b>1. 提示「未开 Root」或无法抓包怎么办？</b></summary>

请在 MuMu 模拟器设置 → 性能/其他中开启「Root 权限」并重启模拟器后点「开启抓包」或「修复断网 / 清代理」；若不方便开启 Root，工具也会自动降级直连并通过主页真值 + `logcat` 完成基础刷取（但无法使用 `reward_video/reward` 提前退出与自动抓取额度接口模板）。

</details>

<details>
<summary><b>2. 为什么第 1 轮或重启后偶尔要先跳过一次透明弹窗？</b></summary>

外星仔首页在恢复或切换阶段时可能弹出不发激励奖励的透明插屏（如 `PortraitTransparentAdActivity`），工具识别后会自动直接关掉继续下一轮；开启「防频繁」开关后还会结合状态检测过滤误触发的 25 秒假冷却，避免空等。

</details>

<details>
<summary><b>3. 重启策略关闭并重新打开的是哪一个程序？</b></summary>

仅通过 ADB 对模拟器内的「外星仔加速器」Android App 执行重启以清零 30 秒本地防频繁计时，不会关闭或重启 Windows 本机桌面端工具。

</details>

<details>
<summary><b>4. 换到另一台新电脑也能直接用吗？</b></summary>

可以。解压 `AlienBooster-Windows-x64.zip` 即可运行，无需 Python 环境；程序会在新电脑自动探测 MuMu / 内置 ADB 并在该电脑首次生成专属本机 CA 证书。

</details>

> **免责声明**：本项目仅用于学习研究 Android 自动化测试、本地抓包分析与桌面客户端工程实践，请勿用于任何违反服务条款或法律法规的用途；使用者需自行承担运行本工具所产生的一切风险与责任。
