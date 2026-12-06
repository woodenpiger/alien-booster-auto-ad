import { autoAttachLiquidLenses } from "../ui-genome-opt/liquid-lens.js";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const MAX_LOG_LINES = 400;

const state = {
  view: "control",
  running: false,
  phase: "空闲",
  round: 0,
  target_rounds: 40,
  ok: 0,
  fail: 0,
  gained: 0,
  balance: null,
  remain_sec: null,
  duration_source: "未获取",
  duration_note: "",
  cap: 0,
  bal: 0,
  done: false,
  uid: "",
  nick: "",
  account_name: "",
  today_rounds: 0,
  first_seen: "",
  last_seen: "",
  serial: "auto",
  configured_serial: "auto",
  devices: [],
  devicesLoaded: false,
  stages: [],
  total_done: null,
  total_cap: 21,
  daily_remaining_min: null,
  stage_summary: "—",
  started_at: null,
  precheck_ok: null,
  precheck_summary: "未检测",
  proxy_mode: "unknown",
  proxy_label: "未检测",
  proxy_detail: "等待检测代理链路",
  rate_limit_opt: false,
  auto_clean_logs: false,
  logsDisk: { files: 0, bytes: 0, dir: "" },
  accounts: [],
  logs: [],
  logFilter: "all",
  pendingActionId: "",
};

let toastTimer = null;
let elapsedTimer = null;
let bridgeReadyPromise = null;
let logRenderRaf = 0;

function hasBridge() {
  return Boolean(window.pywebview && window.pywebview.api);
}

function waitForBridge(timeoutMs = 5000) {
  if (hasBridge()) return Promise.resolve(window.pywebview.api);
  if (bridgeReadyPromise) return bridgeReadyPromise;
  bridgeReadyPromise = new Promise((resolve) => {
    const onReady = () => resolve(window.pywebview?.api || null);
    window.addEventListener("pywebviewready", onReady, { once: true });
    setTimeout(() => resolve(window.pywebview?.api || null), timeoutMs);
  });
  return bridgeReadyPromise;
}

async function callApi(method, ...args) {
  const api = await waitForBridge();
  if (!api || typeof api[method] !== "function") {
    return { ok: false, msg: "桌面后端桥接未就绪" };
  }
  return api[method](...args);
}

function showToast(text) {
  const el = $("#app-toast");
  const label = $("#toast-text");
  if (!el || !label) return;
  label.textContent = String(text || "");
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
  }, 2600);
}

function setFeedback(msg, tone = "neutral") {
  const el = $("#uid-feedback");
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("is-ok", "is-warn", "is-err");
  if (tone === "ok") el.classList.add("is-ok");
  if (tone === "warn") el.classList.add("is-warn");
  if (tone === "err") el.classList.add("is-err");
}

function setAccountStatus(msg, tone = "neutral") {
  const el = $("#acc-status-line");
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("is-ok", "is-warn", "is-err");
  if (tone === "ok") el.classList.add("is-ok");
  if (tone === "warn") el.classList.add("is-warn");
  if (tone === "err") el.classList.add("is-err");
}

function formatDurationParts(totalSeconds) {
  if (totalSeconds === null || totalSeconds === undefined || Number.isNaN(Number(totalSeconds))) {
    return null;
  }
  const sec = Math.max(0, Math.floor(Number(totalSeconds)));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return { h, m, s, sec };
}

function formatDurationCompact(totalSeconds) {
  const p = formatDurationParts(totalSeconds);
  if (!p) return "—";
  if (p.h > 0) return `${p.h}时${p.m}分${p.s}秒`;
  if (p.m > 0) return `${p.m}分${p.s}秒`;
  return `${p.s}秒`;
}

function renderStagesStrip() {
  const stages = Array.isArray(state.stages) ? state.stages : [];
  for (const idx of [1, 2, 3]) {
    const pill = document.querySelector(`.stage-pill[data-stage-idx="${idx}"]`);
    const valEl = $(`#stage-val-${idx}`);
    const fillEl = $(`#stage-fill-${idx}`);
    if (!pill || !valEl || !fillEl) continue;

    const info = stages.find((s) => Number(s.index) === idx) || stages[idx - 1];
    if (!info) {
      pill.dataset.stageState = "unknown";
      valEl.textContent = "—";
      fillEl.style.width = "0%";
      continue;
    }

    const st = info.state || (info.completed ? "done" : info.locked ? "locked" : "active");
    pill.dataset.stageState = st;
    valEl.textContent = info.status || "—";

    const done = Number(info.done);
    const total = Number(info.total);
    let pct = 0;
    if (st === "done") {
      pct = 100;
    } else if (!Number.isNaN(done) && !Number.isNaN(total) && total > 0) {
      pct = Math.max(0, Math.min(100, Math.round((done / total) * 100)));
    }
    fillEl.style.width = `${pct}%`;
  }
}

function renderDurationHero() {
  const box = $("#hero-duration-value");
  if (!box) return;
  const shownSec = state.remain_sec ?? state.balance;
  const parts = formatDurationParts(shownSec);
  box.textContent = "";
  if (!parts) {
    const span = document.createElement("span");
    span.className = "dur-empty";
    span.textContent = "—";
    box.appendChild(span);
  } else {
    const segments = [
      [String(parts.h), "时"],
      [String(parts.m).padStart(2, "0"), "分"],
      [String(parts.s).padStart(2, "0"), "秒"],
    ];
    for (const [val, unit] of segments) {
      const numEl = document.createElement("span");
      numEl.textContent = val;
      const unitEl = document.createElement("span");
      unitEl.className = "dur-unit";
      unitEl.textContent = unit;
      box.appendChild(numEl);
      box.appendChild(unitEl);
    }
  }

  $("#duration-source-pill").textContent = state.duration_source || "未获取";
  $("#hero-gained").textContent = `+${Math.round(Number(state.gained || 0) / 60)} 分钟`;

  const hasTotal = state.total_done !== null && state.total_done !== undefined;
  const cap = Number(state.total_cap || 21);
  $("#hero-today-rounds").textContent = hasTotal
    ? `${state.total_done} / ${cap} 轮`
    : (state.today_rounds > 0 ? `${state.today_rounds} 轮` : "—");

  const remMin = state.daily_remaining_min;
  $("#hero-duration-note").textContent =
    remMin !== null && remMin !== undefined
      ? `今日可刷余 ${remMin} 分钟`
      : (state.duration_note || (state.uid ? `UID ${state.uid}` : "等待读取"));

  renderStagesStrip();
}

function renderTopbarAndRail() {
  const topPill = $("#top-status-pill");
  if (topPill) {
    if (state.running) {
      topPill.textContent = "运行中";
      topPill.dataset.state = "running";
    } else if (state.done) {
      topPill.textContent = "今日已刷完";
      topPill.dataset.state = "done";
    } else {
      topPill.textContent = "空闲";
      topPill.dataset.state = "idle";
    }
  }

  const uidText = state.uid
    ? (state.nick ? `${state.nick} · ${state.uid}` : `UID ${state.uid}`)
    : "未绑定 UID";
  $("#top-uid-text").textContent = uidText;
  $("#top-uid-dot").classList.toggle("is-bound", Boolean(state.uid));
  renderPortSwitch();

  const glyph = $("#rail-glyph");
  let glyphState = "idle";
  if (state.running) glyphState = "running";
  else if (state.done) glyphState = "done";
  else if (/失败|异常/.test(state.phase || "")) glyphState = "error";
  glyph.dataset.state = glyphState;

  $("#rail-phase").textContent = state.phase || "空闲";
  const hasTotal = state.total_done !== null && state.total_done !== undefined;
  const cap = Number(state.total_cap || 21);
  $("#rail-sub").textContent = state.running
    ? `第 ${state.round}/${state.target_rounds} 轮 · ${state.stage_summary || "校验中"}`
    : (state.stage_summary && state.stage_summary !== "—"
      ? state.stage_summary
      : (state.uid ? `当前账号 ${state.uid}` : "点击左侧输入 UID 或读设备"));

  if (state.running) {
    const pct = state.target_rounds > 0
      ? Math.min(100, Math.round((Number(state.ok || 0) / Number(state.target_rounds)) * 100))
      : 0;
    $("#tile-round").textContent = `本次 ${state.ok || 0} / ${state.target_rounds}`;
    $("#tile-progress-bar").style.width = `${pct}%`;
  } else {
    const pct = hasTotal && cap > 0
      ? Math.min(100, Math.round((Number(state.total_done) / cap) * 100))
      : 0;
    $("#tile-round").textContent = hasTotal
      ? `今日 ${state.total_done} / ${cap} 轮`
      : `今日 ${state.today_rounds || 0} / ${cap} 轮`;
    $("#tile-progress-bar").style.width = `${pct}%`;
  }

  $("#tile-acc-count").textContent = `${state.accounts.length} 档案`;
  $("#tile-uid").textContent = state.uid
    ? `${state.uid} · ${formatDurationCompact(state.remain_sec ?? state.balance)}`
    : "未绑定 UID · 点击管理";

  $("#tile-log-count").textContent = `${state.logs.length} 条`;
  const lastLog = state.logs[state.logs.length - 1];
  $("#tile-log-last").textContent = lastLog ? lastLog.replace(/^\[\d+:\d+:\d+\]\s*/, "") : "暂无实时输出";

  $("#tile-health-badge").textContent = state.precheck_summary || "未检测";
  $("#tile-health-sub").textContent = state.proxy_label && state.proxy_label !== "未检测"
    ? `网络: ${state.proxy_label}`
    : (state.precheck_ok === true
      ? "ADB 与余额链路正常"
      : state.precheck_ok === false
        ? "存在异常，点击查看"
        : "ADB 与余额链路预检");

  const proxyBadge = $("#proxy-mode-badge");
  const proxyDetail = $("#proxy-detail-text");
  const capBtn = $("#btn-toggle-capture");
  if (proxyBadge) {
    proxyBadge.textContent = state.proxy_label || "未检测";
    proxyBadge.classList.toggle("is-ok", state.proxy_mode === "direct" || state.proxy_mode === "capture_ok");
    proxyBadge.classList.toggle("is-warn", state.proxy_mode === "dead_proxy" || state.proxy_mode === "adb_offline" || state.proxy_mode === "foreign_proxy");
  }
  if (proxyDetail) {
    proxyDetail.textContent = state.proxy_detail || "检测 MuMu 全局代理与本机抓包端口是否联动正常";
  }
  if (capBtn) {
    const captureOn = state.proxy_mode === "capture_ok";
    capBtn.textContent = captureOn ? "关闭抓包" : "开启抓包";
    capBtn.classList.toggle("btn-primary", !captureOn);
    capBtn.classList.toggle("btn-glass", captureOn);
  }

  $("#rail-ok-fail").textContent = `${state.ok || 0} / ${state.fail || 0}`;
  $("#rail-verify").textContent = hasTotal
    ? `${state.total_done}/${cap} · ${state.cap || 0}`
    : `— · ${state.cap || 0}`;

  $("#rounds-display").textContent = `${state.target_rounds} 轮`;
  updateRunButtons();
}

function renderRateOptButton() {
  const on = Boolean(state.rate_limit_opt);
  const btn = $("#btn-rate-opt");
  const lbl = $("#rate-opt-label");
  const cfgChk = $("#cfg-rate-opt");
  if (btn) {
    btn.classList.toggle("is-on", on);
    btn.setAttribute("aria-pressed", String(on));
  }
  if (lbl) {
    lbl.textContent = on ? "防频繁：开" : "防频繁：关";
  }
  if (cfgChk) {
    cfgChk.checked = on;
  }
}

function updateRunButtons() {
  renderRateOptButton();
  const running = Boolean(state.running);
  const mainBtn = $("#btn-run-toggle");
  const mainLbl = $("#run-btn-label");
  const mainIcon = $("#run-btn-icon");
  const railBtn = $("#btn-rail-run");

  mainBtn.classList.toggle("btn-stop", running);
  mainBtn.classList.toggle("btn-primary", !running);
  mainLbl.textContent = running ? "停止" : "开始刷时长";
  if (mainIcon.dataset.running !== String(running)) {
    mainIcon.dataset.running = String(running);
    mainIcon.innerHTML = running
      ? '<rect x="6" y="6" width="12" height="12" rx="2" />'
      : '<polygon points="6 4 20 12 6 20 6 4" />';
  }

  railBtn.classList.toggle("btn-stop", running);
  railBtn.classList.toggle("btn-primary", !running);
  railBtn.textContent = running ? "停止运行" : "开始刷时长";

  $("#btn-rounds-dec").disabled = running;
  $("#btn-rounds-inc").disabled = running;
}

function updateElapsed() {
  const el = $("#rail-elapsed");
  if (!el) return;
  if (!state.running || !state.started_at) {
    if (!state.running) el.textContent = "00:00";
    return;
  }
  const sec = Math.max(0, Math.floor(Date.now() / 1000 - state.started_at));
  const m = String(Math.floor(sec / 60)).padStart(2, "0");
  const s = String(sec % 60).padStart(2, "0");
  el.textContent = `${m}:${s}`;
}

function syncElapsedTimer() {
  clearInterval(elapsedTimer);
  elapsedTimer = null;
  if (state.running && state.started_at) {
    updateElapsed();
    elapsedTimer = setInterval(updateElapsed, 1000);
  } else {
    updateElapsed();
  }
}

function switchView(viewName) {
  state.view = viewName;
  let activeSec = null;
  $$(".stage-view").forEach((sec) => {
    const active = sec.dataset.view === viewName;
    sec.hidden = !active;
    sec.classList.toggle("is-active", active);
    if (active) activeSec = sec;
  });
  if (activeSec) autoAttachLiquidLenses(activeSec);
  $$(".rail-tile").forEach((tile) => {
    const active = tile.dataset.nav === viewName;
    tile.classList.toggle("glass-chosen", active);
    if (active) tile.setAttribute("aria-current", "page");
    else tile.removeAttribute("aria-current");
  });
  if (viewName === "account") {
    refreshAccountsList();
  } else if (viewName === "logs") {
    renderLogs();
    refreshLogsInfo();
  } else if (viewName === "system") {
    refreshProxyStatus();
    refreshDevices();
  }
}

function renderAccountsView(accounts, currentId) {
  state.accounts = accounts || [];
  $("#acc-count-label").textContent = `${state.accounts.length} 个`;
  const cur = state.accounts.find((a) => a.id === currentId) || state.accounts.find((a) => a.id === state.uid);
  $("#acc-kv-uid").textContent = cur?.uid || state.uid || "—";
  $("#acc-kv-name").textContent = cur ? (cur.nick ? `${cur.name} (${cur.nick})` : cur.name) : "—";
  const curDur = formatDurationCompact(
    cur ? (cur.remain_sec ?? cur.balance ?? state.balance) : (state.remain_sec ?? state.balance)
  );
  const curProg = cur?.stage_summary && cur.stage_summary !== "—"
    ? cur.stage_summary
    : (state.stage_summary && state.stage_summary !== "—" ? state.stage_summary : "—");
  $("#acc-kv-duration").textContent = curDur !== "—" ? `${curDur} · ${curProg}` : curProg;
  $("#acc-kv-rounds").textContent = cur
    ? `${cur.today_rounds || 0} 轮${cur.done ? " (已刷完)" : ""} · ${cur.first_seen_date || "今天"}`
    : "—";

  const list = $("#account-list");
  list.textContent = "";
  if (!state.accounts.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state liquid-glass-card";
    empty.textContent = "暂无已保存账号。在上方输入备注名并点「保存当前账号」，或输入 UID 获取。";
    list.appendChild(empty);
    renderTopbarAndRail();
    return;
  }

  for (const acc of state.accounts) {
    const row = document.createElement("div");
    row.className = "acc-row liquid-glass-card" + (acc.id === currentId ? " is-current" : "");

    const main = document.createElement("div");
    main.className = "acc-main";

    const titleLine = document.createElement("div");
    titleLine.className = "acc-title-line";
    const nameEl = document.createElement("b");
    nameEl.textContent = acc.name || `账号 ${acc.uid}`;
    titleLine.appendChild(nameEl);
    if (acc.id === currentId) {
      const badge = document.createElement("span");
      badge.className = "acc-badge";
      badge.textContent = "当前";
      titleLine.appendChild(badge);
    }
    if (acc.done) {
      const doneBadge = document.createElement("span");
      doneBadge.className = "acc-badge is-done";
      doneBadge.textContent = "今日已刷完";
      titleLine.appendChild(doneBadge);
    }

    const meta = document.createElement("div");
    meta.className = "acc-meta num";
    const parts = [
      acc.uid,
      `今日 ${acc.today_rounds || 0} 轮`,
      `进度 ${acc.stage_summary && acc.stage_summary !== "—" ? acc.stage_summary : formatDurationCompact(acc.remain_sec ?? acc.balance)}`,
    ];
    if (acc.daily_remaining_min !== null && acc.daily_remaining_min !== undefined) {
      parts.push(`剩余 ${acc.daily_remaining_min}分钟`);
    } else if (acc.remain_sec !== null && acc.remain_sec !== undefined) {
      parts.push(`时长 ${formatDurationCompact(acc.remain_sec)}`);
    }
    if (acc.first_seen_date) parts.push(`首次 ${acc.first_seen_date}`);
    if (acc.last_seen) parts.push(`最后 ${acc.last_seen}`);
    meta.textContent = parts.join(" · ");

    main.appendChild(titleLine);
    main.appendChild(meta);

    const actions = document.createElement("div");
    actions.className = "acc-row-actions";

    if (acc.id !== currentId) {
      const switchBtn = document.createElement("button");
      switchBtn.type = "button";
      switchBtn.className = "btn btn-primary btn-sm";
      switchBtn.textContent = "切换";
      switchBtn.addEventListener("click", () => handleSwitchAccount(acc.id));
      actions.appendChild(switchBtn);
    }

    const renameBtn = document.createElement("button");
    renameBtn.type = "button";
    renameBtn.className = "btn btn-glass btn-sm";
    renameBtn.textContent = "改名";
    renameBtn.addEventListener("click", () => openRenameDialog(acc));

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn btn-glass btn-sm";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", () => openDeleteDialog(acc));

    actions.appendChild(renameBtn);
    actions.appendChild(delBtn);

    row.appendChild(main);
    row.appendChild(actions);
    list.appendChild(row);
  }
  renderTopbarAndRail();
}

function formatBytes(n) {
  const b = Number(n || 0);
  if (!Number.isFinite(b) || b <= 0) return "0 B";
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / (1024 * 1024)).toFixed(2)} MB`;
}

function isAutoSerial(s) {
  const v = String(s || "").trim().toLowerCase();
  return !v || v === "auto" || v === "自动" || v === "自动识别";
}

function renderPortSwitch() {
  const wrap = $("#top-port-switch");
  if (!wrap) return;
  const refreshBtn = $("#btn-refresh-devices");
  if (refreshBtn) {
    refreshBtn.disabled = Boolean(state.running);
  }
  const cur = state.serial || "auto";
  const list = Array.isArray(state.devices) ? state.devices.slice() : [];

  if (!list.length && !state.devicesLoaded) {
    wrap.textContent = "";
    const chip = document.createElement("span");
    chip.className = "port-chip is-placeholder num";
    const dot = document.createElement("span");
    dot.className = "port-dot";
    const txt = document.createElement("span");
    txt.textContent = !isAutoSerial(cur) ? (cur.includes(":") ? cur.split(":").pop() : cur) : "识别中…";
    chip.appendChild(dot);
    chip.appendChild(txt);
    wrap.appendChild(chip);
    return;
  }

  if (!isAutoSerial(cur) && !list.some((d) => d.serial === cur)) {
    const port = cur.includes(":") ? cur.split(":").pop() : cur;
    list.push({ serial: cur, port, label: "当前设备", online: false, android: "", source: "custom" });
  }

  wrap.textContent = "";

  if (!list.length) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "port-chip";
    btn.dataset.action = "rescan";
    btn.title = "未发现本机模拟器，点击重新扫描（或先启动 MuMu 模拟器）";
    const dot = document.createElement("span");
    dot.className = "port-dot";
    const lbl = document.createElement("span");
    lbl.textContent = "未发现模拟器";
    btn.appendChild(dot);
    btn.appendChild(lbl);
    wrap.appendChild(btn);
    return;
  }

  // 4 台及以上多开时自动折成紧凑下拉选择，避免挤占顶栏
  if (list.length > 3) {
    const curItem = list.find((d) => d.serial === cur) || list.find((d) => d.online) || list[0];
    const box = document.createElement("div");
    box.className = "port-select-wrap" + (curItem && curItem.online ? " is-online" : "");
    const dot = document.createElement("span");
    dot.className = "port-dot";
    const sel = document.createElement("select");
    sel.className = "port-select num";
    sel.id = "top-port-select";
    sel.disabled = Boolean(state.running);
    sel.setAttribute("aria-label", "选择模拟器端口");

    for (const item of list) {
      const opt = document.createElement("option");
      opt.value = item.serial;
      const ver = item.android ? `A${item.android}` : "";
      const tag = item.online ? (ver ? `${ver}·在线` : "在线") : "未启动";
      const namePart = item.label && item.label !== item.port ? ` ${item.label}` : "";
      opt.textContent = `${item.port || item.serial}${namePart} (${tag})`;
      if (item.serial === (curItem ? curItem.serial : cur)) opt.selected = true;
      sel.appendChild(opt);
    }

    const autoOpt = document.createElement("option");
    autoOpt.value = "auto";
    autoOpt.textContent = "自动识别（优先运行外星仔）";
    if (isAutoSerial(cur)) autoOpt.selected = true;
    sel.appendChild(autoOpt);

    box.appendChild(dot);
    box.appendChild(sel);
    wrap.appendChild(box);
    return;
  }

  for (const item of list) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "port-chip num" + (item.online ? " is-online" : "");
    btn.dataset.serial = item.serial;
    btn.setAttribute("aria-pressed", String(item.serial === cur));
    btn.disabled = Boolean(state.running && item.serial !== cur);
    const statusTxt = item.online
      ? (item.android ? `Android ${item.android} · 在线` : "在线")
      : (item.android ? `Android ${item.android} · 未启动` : "未启动");
    btn.title = `${item.label || "模拟器"}（${item.serial} · ${statusTxt}）点击切换`;
    const dot = document.createElement("span");
    dot.className = "port-dot";
    const lbl = document.createElement("span");
    lbl.textContent = item.port || item.serial;
    btn.appendChild(dot);
    btn.appendChild(lbl);
    if (list.length === 1 && item.online && item.android) {
      const ver = document.createElement("span");
      ver.className = "port-ver";
      ver.textContent = `A${item.android}`;
      btn.appendChild(ver);
    }
    wrap.appendChild(btn);
  }
}

function renderLogs() {
  const box = $("#log-console");
  const filter = state.logFilter;
  const filtered = state.logs.filter((line) => {
    if (filter === "ok") {
      return line.includes("√") || line.includes("到账") || line.includes("余额上涨") || line.includes("★") || line.includes("↻");
    }
    if (filter === "warn") {
      return line.includes("✗") || line.includes("⚠") || line.includes("失败") || line.includes("异常");
    }
    return true;
  });

  const disk = state.logsDisk || { files: 0, bytes: 0 };
  const diskText = disk.files > 0
    ? ` · logs 目录已保留 ${disk.files} 个文件 (${formatBytes(disk.bytes)})，请定期清理`
    : ` · logs 目录暂无历史日志`;
  $("#log-count-sub").textContent = state.logs.length
    ? `共 ${state.logs.length} 条（显示 ${filtered.length} 条）${diskText}`
    : `暂无实时输出${diskText}`;

  box.textContent = "";
  for (const line of filtered) {
    const row = document.createElement("div");
    row.className = "log-line";
    if (line.includes("√") || line.includes("到账") || line.includes("余额上涨")) {
      row.classList.add("is-ok");
    } else if (line.includes("★") || line.includes("↻") || line.includes("=== 开始")) {
      row.classList.add("is-accent");
    } else if (line.includes("✗") || line.includes("⚠") || line.includes("失败") || line.includes("异常")) {
      row.classList.add("is-err");
    } else if (line.includes("  · ")) {
      row.classList.add("is-dim");
    }
    row.textContent = line;
    box.appendChild(row);
  }
  box.scrollTop = box.scrollHeight;
}

function renderAll() {
  renderDurationHero();
  renderTopbarAndRail();
}

/* ---------------- 业务动作 ---------------- */
async function handleFetchByUid(rawUid) {
  const uid = String(rawUid ?? "").trim();
  $("#uid-input").value = uid;
  $("#acc-uid-input").value = uid;
  setFeedback("正在连接设备与接口查询初始信息…");
  setAccountStatus("正在读取与同步 UID 档案…");
  $("#btn-fetch-uid").disabled = true;
  $("#btn-acc-fetch").disabled = true;
  try {
    const res = await callApi("fetch_account_by_uid", uid);
    if (res.ok) {
      if (res.status) Object.assign(state, res.status);
      if (res.uid) {
        $("#uid-input").value = res.uid;
        $("#acc-uid-input").value = res.uid;
      }
      const tone = res.matched_device || res.balance !== null ? "ok" : "warn";
      setFeedback(res.msg || "获取成功", tone);
      setAccountStatus(res.msg || "已同步 UID 档案", tone);
      showToast(res.msg || "已更新账号信息");
      await refreshAccountsList();
      renderAll();
    } else {
      setFeedback(res.msg || "获取账号初始信息失败", "err");
      setAccountStatus(res.msg || "获取失败", "err");
      showToast(res.msg || "获取失败");
    }
  } finally {
    $("#btn-fetch-uid").disabled = false;
    $("#btn-acc-fetch").disabled = false;
  }
}

async function handleReadDevice(customName = "") {
  const alias = String(customName || "").trim();
  setFeedback("正在读取模拟器界面…");
  setAccountStatus("正在读取模拟器界面…");
  $("#btn-read-device").disabled = true;
  $("#btn-acc-save-dev").disabled = true;
  $("#btn-quick-device").disabled = true;
  try {
    const res = await callApi("save_account", alias);
    if (res.ok) {
      if (res.status) Object.assign(state, res.status);
      if (res.uid) {
        state.uid = res.uid;
        $("#uid-input").value = res.uid;
        $("#acc-uid-input").value = res.uid;
      }
      if (res.nick) state.nick = res.nick;
      if (Array.isArray(res.stages) && res.stages.length) state.stages = res.stages;
      if (res.balance !== null && res.balance !== undefined) state.balance = res.balance;
      if (res.remain_sec !== null && res.remain_sec !== undefined) state.remain_sec = res.remain_sec;
      setFeedback(res.msg || "设备账号读取成功", "ok");
      setAccountStatus(res.msg || "保存成功", "ok");
      showToast(res.msg || "读取并保存成功");
      const init = await callApi("get_initial_state");
      if (init.ok && init.status) Object.assign(state, init.status);
      await refreshAccountsList();
      renderAll();
    } else {
      setFeedback(res.msg || "读取设备失败", "err");
      setAccountStatus(res.msg || "读取失败", "err");
      showToast(res.msg || "读取失败");
    }
  } finally {
    $("#btn-read-device").disabled = false;
    $("#btn-acc-save-dev").disabled = false;
    $("#btn-quick-device").disabled = false;
  }
}

async function handleRefreshBalance() {
  $("#quick-hint").textContent = "查询中";
  const res = await callApi("refresh_balance");
  if (res.ok) {
    state.balance = res.balance;
    state.remain_sec = res.balance;
    $("#quick-hint").textContent = "已更新";
    setFeedback(`已刷新可加速时长：${formatDurationCompact(res.balance)}`, "ok");
    showToast(`↻ 余额 ${res.balance}s（${formatDurationCompact(res.balance)}）`);
    const init = await callApi("get_initial_state");
    if (init.ok && init.status) Object.assign(state, init.status);
    renderAll();
  } else {
    $("#quick-hint").textContent = "未取到";
    setFeedback(res.error || "余额刷新失败", "warn");
    showToast(res.error || "刷新失败");
  }
}

async function refreshProxyStatus() {
  const res = await callApi("proxy_status");
  if (res && res.ok && res.status) {
    state.proxy_mode = res.status.mode || "unknown";
    state.proxy_label = res.status.label || "未检测";
    state.proxy_detail = res.status.detail || "";
    renderTopbarAndRail();
  }
}

async function handleFixProxy() {
  $("#btn-fix-proxy").disabled = true;
  try {
    const res = await callApi("fix_proxy");
    if (res && res.status) {
      state.proxy_mode = res.status.mode || "unknown";
      state.proxy_label = res.status.label || "未检测";
      state.proxy_detail = res.status.detail || "";
      renderTopbarAndRail();
    }
    showToast(res.msg || "已清除代理并恢复直连");
  } finally {
    $("#btn-fix-proxy").disabled = false;
  }
}

async function handleToggleCapture() {
  $("#btn-toggle-capture").disabled = true;
  try {
    const res = await callApi("toggle_capture", null);
    if (res && res.status) {
      state.proxy_mode = res.status.mode || "unknown";
      state.proxy_label = res.status.label || "未检测";
      state.proxy_detail = res.status.detail || "";
      renderTopbarAndRail();
    }
    showToast(res.msg || (res.ok ? "抓包状态已切换" : "抓包操作失败"));
  } finally {
    $("#btn-toggle-capture").disabled = false;
  }
}

async function handleRefreshAccountToken() {
  const btn = $("#btn-acc-refresh-token");
  if (btn) btn.disabled = true;
  setAccountStatus("正在读取设备并刷新账号令牌…");
  showToast("正在读取设备并刷新账号令牌…");
  try {
    const res = await callApi("refresh_account_token");
    if (res && res.ok) {
      if (res.uid) {
        state.uid = res.uid;
        $("#uid-input").value = res.uid;
        $("#acc-uid-input").value = res.uid;
      }
      if (res.balance !== null && res.balance !== undefined) {
        state.balance = res.balance;
      }
      setAccountStatus(res.msg || "账号令牌已更新", "ok");
      await refreshAccountsList();
      renderAll();
      showToast(res.msg || "账号令牌已更新");
    } else {
      setAccountStatus(res.msg || "令牌刷新失败", "err");
      showToast(res.msg || "令牌刷新失败");
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function handleSelfcheck() {
  switchView("system");
  $("#btn-run-selfcheck").disabled = true;
  ["adb", "screen", "page", "oracle"].forEach((k) => {
    const el = $(`#chk-${k}`);
    el.textContent = "检测中…";
    el.classList.remove("is-ok", "is-fail");
  });
  try {
    await refreshProxyStatus();
    const res = await callApi("selfcheck");
    if (Array.isArray(res.checks)) {
      for (const item of res.checks) {
        const el = $(`#chk-${item.key}`);
        if (!el) continue;
        el.textContent = item.detail || (item.ok ? "正常" : "异常");
        el.classList.toggle("is-ok", Boolean(item.ok));
        el.classList.toggle("is-fail", !item.ok);
      }
    }
    state.precheck_ok = Boolean(res.ok);
    state.precheck_summary = res.ok ? "通过" : "需检查";
    showToast(res.summary || (res.ok ? "预检 通过" : "预检 未通过"));
    const init = await callApi("get_initial_state");
    if (init.ok && init.status) Object.assign(state, init.status);
    renderAll();
  } finally {
    $("#btn-run-selfcheck").disabled = false;
  }
}

async function handleToggleRun() {
  if (state.running) {
    await callApi("stop");
    state.phase = "正在安全停止";
    showToast("■ 已请求停止（本轮结束退出）");
    renderTopbarAndRail();
    return;
  }
  const res = await callApi("start", state.target_rounds);
  if (res.ok) {
    state.running = true;
    state.phase = "正在连接设备";
    state.started_at = Math.floor(Date.now() / 1000);
    syncElapsedTimer();
    renderAll();
    showToast(`已启动（目标 ${state.target_rounds} 轮）`);
  } else {
    showToast(res.msg || "启动失败");
  }
}

async function refreshAccountsList() {
  const res = await callApi("get_accounts");
  if (res.ok) {
    renderAccountsView(res.accounts || [], res.current || "");
  }
}

async function refreshDevices(interactive = false) {
  const btn = $("#btn-refresh-devices");
  if (btn) {
    btn.classList.add("is-spinning");
    btn.disabled = true;
  }
  try {
    const res = await callApi("list_devices");
    if (res && res.ok) {
      state.devicesLoaded = true;
      state.devices = Array.isArray(res.devices) ? res.devices : [];
      if (res.current) {
        state.serial = res.current;
      }
      if (res.configured !== undefined) {
        state.configured_serial = res.configured;
      }
      renderPortSwitch();
      if (interactive) {
        const onlineList = state.devices.filter((d) => d.online);
        if (onlineList.length) {
          const curItem = onlineList.find((d) => d.serial === state.serial) || onlineList[0];
          const ver = curItem.android ? ` · Android ${curItem.android}` : "";
          showToast(`已发现 ${onlineList.length} 台在线模拟器（当前 ${curItem.port || curItem.serial}${ver}）`);
        } else if (state.devices.length) {
          showToast(`检测到 ${state.devices.length} 台 MuMu 实例，当前均未启动`);
        } else {
          showToast("未发现运行中的模拟器，请先启动 MuMu 后重试");
        }
      }
    } else if (interactive) {
      showToast((res && res.msg) || "扫描模拟器端口失败");
    }
  } finally {
    if (btn) {
      btn.classList.remove("is-spinning");
      btn.disabled = Boolean(state.running);
    }
  }
}

async function handleSwitchDevice(serial) {
  if (!serial) return;
  if (state.running) {
    showToast("任务运行中暂不可切换模拟器端口");
    return;
  }
  const res = await callApi("switch_device", serial);
  if (res && res.ok) {
    state.devicesLoaded = true;
    state.serial = res.serial || serial;
    if (res.configured !== undefined) {
      state.configured_serial = res.configured;
    }
    if (Array.isArray(res.devices)) {
      state.devices = res.devices;
    }
    if (res.status) Object.assign(state, res.status);
    const inp = $("#cfg-serial");
    if (inp) inp.value = res.configured || state.serial;
    renderAll();
    showToast(res.msg || `已切换至 ${state.serial}`);
    if (res.online) {
      await handleReadDevice();
    }
  } else {
    showToast((res && res.msg) || "切换端口失败");
  }
}

async function refreshLogsInfo() {
  const res = await callApi("get_logs_info");
  if (res && res.ok) {
    state.logsDisk = {
      files: Number(res.files || 0),
      bytes: Number(res.bytes || 0),
      dir: res.dir || "",
    };
    if (typeof res.auto_clean_logs === "boolean") {
      state.auto_clean_logs = res.auto_clean_logs;
    }
    if (state.view === "logs") renderLogs();
  }
}

async function handleSwitchAccount(accId) {
  const res = await callApi("switch_account", accId);
  if (res.ok) {
    state.uid = res.uid || accId;
    $("#uid-input").value = state.uid;
    $("#acc-uid-input").value = state.uid;
    if (res.balance !== null && res.balance !== undefined) state.balance = res.balance;
    const init = await callApi("get_initial_state");
    if (init.ok && init.status) Object.assign(state, init.status);
    setAccountStatus(`已切换至 ${res.name || accId}（UID ${state.uid}）`, "ok");
    await refreshAccountsList();
    renderAll();
    showToast(`已切换至 ${res.name || accId}`);
  } else {
    setAccountStatus(res.msg || "切换失败", "err");
    showToast(res.msg || "切换失败");
  }
}

function openRenameDialog(acc) {
  state.pendingActionId = acc.id;
  $("#dlg-rename-sub").textContent = `UID ${acc.uid}`;
  $("#dlg-rename-input").value = acc.name || "";
  $("#dlg-rename").showModal();
}

function openDeleteDialog(acc) {
  state.pendingActionId = acc.id;
  $("#dlg-delete-desc").textContent = `确定移除「${acc.name || acc.uid}」（UID ${acc.uid}）的本地档案吗？仅删除本地记录，不影响游戏账号。`;
  $("#dlg-delete").showModal();
}

function toggleObsidianLens() {
  const html = document.documentElement;
  const isObs = html.dataset.lens === "obsidian";
  if (isObs) {
    html.dataset.theme = "light";
    html.dataset.lens = "solid";
    $("#lens-toggle").setAttribute("aria-pressed", "false");
    $("#lens-label").textContent = "曜石暗镜";
  } else {
    html.dataset.theme = "dark";
    html.dataset.lens = "obsidian";
    $("#lens-toggle").setAttribute("aria-pressed", "true");
    $("#lens-label").textContent = "亮色玻璃";
  }
}

function scheduleLogUiFlush() {
  if (logRenderRaf) return;
  logRenderRaf = requestAnimationFrame(() => {
    logRenderRaf = 0;
    if (state.view === "logs") renderLogs();
    renderTopbarAndRail();
  });
}

/* ---------------- Python 回调通道 ---------------- */
window.App = {
  setStatus(next) {
    if (!next || typeof next !== "object") return;
    const patched = { ...next };
    if (
      isAutoSerial(patched.serial) &&
      !isAutoSerial(state.serial) &&
      Array.isArray(state.devices) &&
      state.devices.some((d) => d.online && d.serial === state.serial)
    ) {
      delete patched.serial;
    }
    Object.assign(state, patched);
    if (state.uid && !$("#uid-input").value) {
      $("#uid-input").value = state.uid;
    }
    syncElapsedTimer();
    renderAll();
  },
  onLine(line) {
    if (!line) return;
    state.logs.push(String(line));
    if (state.logs.length > MAX_LOG_LINES) {
      state.logs.splice(0, state.logs.length - MAX_LOG_LINES);
    }
    scheduleLogUiFlush();
  },
  onDone() {
    state.running = false;
    syncElapsedTimer();
    renderAll();
    refreshAccountsList();
    refreshLogsInfo();
  },
};

/* ---------------- 初始化与事件绑定 ---------------- */
function bindEvents() {
  $("#lens-toggle").addEventListener("click", toggleObsidianLens);
  $("#top-uid-chip").addEventListener("click", () => switchView("account"));
  $("#top-port-switch")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".port-chip");
    if (!btn) return;
    if (btn.dataset.action === "rescan") {
      refreshDevices(true);
      return;
    }
    if (!btn.dataset.serial) return;
    handleSwitchDevice(btn.dataset.serial);
  });
  $("#top-port-switch")?.addEventListener("change", (e) => {
    const sel = e.target.closest(".port-select");
    if (!sel || !sel.value) return;
    handleSwitchDevice(sel.value);
  });
  $("#btn-refresh-devices")?.addEventListener("click", () => refreshDevices(true));

  $$(".rail-tile").forEach((tile) => {
    tile.addEventListener("click", () => switchView(tile.dataset.nav));
  });

  $("#uid-lookup-form").addEventListener("submit", (e) => {
    e.preventDefault();
    handleFetchByUid($("#uid-input").value);
  });
  $("#acc-uid-form").addEventListener("submit", (e) => {
    e.preventDefault();
    handleFetchByUid($("#acc-uid-input").value);
  });
  $("#acc-save-form").addEventListener("submit", (e) => {
    e.preventDefault();
    handleReadDevice($("#acc-save-name").value);
  });

  $("#btn-read-device").addEventListener("click", () => handleReadDevice(""));
  $("#btn-acc-refresh-token").addEventListener("click", handleRefreshAccountToken);
  $("#btn-quick-device").addEventListener("click", () => handleReadDevice(""));

  $("#btn-fix-proxy").addEventListener("click", handleFixProxy);
  $("#btn-toggle-capture").addEventListener("click", handleToggleCapture);

  $("#btn-hero-refresh").addEventListener("click", handleRefreshBalance);
  $("#btn-quick-balance").addEventListener("click", handleRefreshBalance);
  $("#btn-quick-selfcheck").addEventListener("click", handleSelfcheck);
  $("#btn-run-selfcheck").addEventListener("click", handleSelfcheck);
  $("#btn-quick-accounts").addEventListener("click", () => switchView("account"));

  $("#btn-run-toggle").addEventListener("click", handleToggleRun);
  $("#btn-rail-run").addEventListener("click", handleToggleRun);
  $("#btn-rate-opt").addEventListener("click", async () => {
    const next = !Boolean(state.rate_limit_opt);
    const btn = $("#btn-rate-opt");
    btn.disabled = true;
    try {
      const res = await callApi("save_config", { rate_limit_opt: next });
      if (res.ok && res.config) {
        state.rate_limit_opt = Boolean(res.config.rate_limit_opt);
        renderRateOptButton();
        showToast(
          state.rate_limit_opt
            ? "已开启防频繁优化（长冷却自动重启外星仔App）"
            : "已关闭防频繁优化（默认极速直刷）"
        );
      } else {
        showToast(res.msg || "切换防频繁设置失败");
      }
    } finally {
      btn.disabled = false;
    }
  });

  $("#btn-rounds-dec").addEventListener("click", () => {
    state.target_rounds = Math.max(1, state.target_rounds - 5);
    renderTopbarAndRail();
  });
  $("#btn-rounds-inc").addEventListener("click", () => {
    state.target_rounds = Math.min(120, state.target_rounds + 5);
    renderTopbarAndRail();
  });

  $$("[data-step-target]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const inp = document.getElementById(btn.dataset.stepTarget);
      if (!inp) return;
      const min = Number(inp.min || 1);
      const max = Number(inp.max || 999);
      const delta = Number(btn.dataset.stepDelta || 1);
      const cur = Number(inp.value || min);
      inp.value = String(Math.max(min, Math.min(max, cur + delta)));
    });
  });

  $$(".filter-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.logFilter = chip.dataset.filter;
      $$(".filter-chip").forEach((c) => c.setAttribute("aria-selected", String(c === chip)));
      renderLogs();
    });
  });

  $("#btn-log-open").addEventListener("click", async () => {
    const res = await callApi("open_logs_dir");
    if (!res.ok) showToast(res.msg || "打开日志目录失败");
  });

  $("#btn-log-clean-disk").addEventListener("click", async () => {
    const btn = $("#btn-log-clean-disk");
    btn.disabled = true;
    try {
      const res = await callApi("clean_logs_disk");
      if (res.ok) {
        if (res.info) {
          state.logsDisk = {
            files: Number(res.info.files || 0),
            bytes: Number(res.info.bytes || 0),
            dir: res.info.dir || "",
          };
        }
        renderLogs();
        showToast(res.msg || "日志清理完成");
      } else {
        showToast(res.msg || "清理失败");
      }
    } finally {
      btn.disabled = false;
    }
  });

  $("#btn-log-clear").addEventListener("click", () => {
    state.logs = [];
    renderLogs();
    renderTopbarAndRail();
  });

  $("#btn-log-copy").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(state.logs.join("\n"));
      showToast("日志已复制到剪贴板");
    } catch {
      showToast("复制失败");
    }
  });

  $("#cfg-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const res = await callApi("save_config", {
      adb_serial: $("#cfg-serial").value.trim(),
      rounds: Number($("#cfg-rounds").value || 40),
      max_total_minutes: Number($("#cfg-minutes").value || 40),
      instant_exit: Boolean($("#cfg-instant").checked),
      rate_limit_opt: Boolean($("#cfg-rate-opt").checked),
      auto_clean_logs: !Boolean($("#cfg-keep-logs").checked),
    });
    if (res.ok && res.config) {
      state.configured_serial = res.config.adb_serial || "auto";
      state.serial = res.config.adb_serial || "auto";
      $("#cfg-serial").value = state.configured_serial;
      state.rate_limit_opt = Boolean(res.config.rate_limit_opt);
      state.auto_clean_logs = Boolean(res.config.auto_clean_logs);
      if (!state.running) state.target_rounds = res.config.rounds;
      await refreshDevices();
      renderAll();
      showToast("配置已保存");
    } else {
      showToast(res.msg || "配置校验未通过");
    }
  });

  $$("[data-close-dialog]").forEach((btn) => {
    btn.addEventListener("click", () => {
      btn.closest("dialog")?.close();
    });
  });

  $("#dlg-rename-confirm").addEventListener("click", async () => {
    const id = state.pendingActionId;
    const name = $("#dlg-rename-input").value.trim();
    if (!id) return;
    const res = await callApi("rename_account", id, name);
    $("#dlg-rename").close();
    if (res.ok) {
      await refreshAccountsList();
      showToast(`已改名为「${res.name}」`);
    } else {
      showToast(res.msg || "改名失败");
    }
  });

  $("#dlg-delete-confirm").addEventListener("click", async () => {
    const id = state.pendingActionId;
    if (!id) return;
    const res = await callApi("delete_account", id);
    $("#dlg-delete").close();
    if (res.ok) {
      await refreshAccountsList();
      renderAll();
      showToast("已删除该本地档案");
    } else {
      showToast(res.msg || "删除失败");
    }
  });
}

async function bootstrap() {
  bindEvents();
  autoAttachLiquidLenses();
  renderAll();
  renderLogs();

  const init = await callApi("get_initial_state");
  if (init && init.ok) {
    if (init.status) Object.assign(state, init.status);
    if (init.config) {
      state.configured_serial = init.config.adb_serial || "auto";
      $("#cfg-serial").value = state.configured_serial;
      $("#cfg-rounds").value = init.config.rounds || 40;
      $("#cfg-minutes").value = init.config.max_total_minutes || 40;
      $("#cfg-instant").checked = init.config.instant_exit !== false;
      state.rate_limit_opt = Boolean(init.config.rate_limit_opt);
      $("#cfg-rate-opt").checked = state.rate_limit_opt;
      state.auto_clean_logs = Boolean(init.config.auto_clean_logs);
      $("#cfg-keep-logs").checked = !state.auto_clean_logs;
      if (!state.serial || isAutoSerial(state.serial)) {
        state.serial = init.config.adb_serial || "auto";
      }
      if (!state.running && init.config.rounds) state.target_rounds = init.config.rounds;
    }
    if (state.uid) {
      $("#uid-input").value = state.uid;
      $("#acc-uid-input").value = state.uid;
    }
    await refreshAccountsList();
    await refreshProxyStatus();
    await refreshLogsInfo();
    await refreshDevices();
    renderAll();
  }
}

bootstrap();
