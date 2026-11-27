"""主页控件树解析与 UI 增长真值判定（纯函数，便于单测）。

主页结构（实测 MuMu MainActivity）：
  - 顶部可暂停时长：UIPCDurationHourTxt / UIPCDurationMinuteTxt / UIPCDurationSecondTxt
    （及兜底的「时 / 分 / 秒」单位节点与左侧数字）
  - 用户信息：UIUserID（UID:xxxxxxx）、UIUserName、UIPCDurationTitle
  - 三阶段卡片（共 21 轮 / 360 分钟）：
      1) 阶段一（9 轮 × 20 分钟）
      2) 阶段二（3 轮 × 30 分钟）
      3) 加油包（9 轮 × 10 分钟）
  - 「看广告 领时长」按钮 / 「点击重试」按钮 / 「广告加载中」
  - 全局完成文案（明日再来 / 今日已满 / 已达上限 / 全部完成 / 刷完，及三阶段全满）
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .device import Node

PROGRESS_RE = re.compile(r"^(\d+)\s*/\s*(\d+)$")
UID_TEXT_RE = re.compile(r"^UID[:：]\s*(\S+)$")

# (stage_index) -> (standard_name, max_rounds, reward_minutes_per_ad)
STAGE_SPECS: dict[int, tuple[str, int, int]] = {
    1: ("阶段一", 9, 20),
    2: ("阶段二", 3, 30),
    3: ("加油包", 9, 10),
}
STAGE_NAME_TO_INDEX: dict[str, int] = {
    name: idx for idx, (name, _, _) in STAGE_SPECS.items()
}


@dataclass
class StageInfo:
    index: int
    name: str
    raw_state: str = ""
    done: int | None = None
    total: int | None = None
    state: str = "unknown"   # "active" | "done" | "locked" | "unknown"
    reward_minutes: int = 0

    def display_text(self) -> str:
        if self.state == "done":
            return "已完成"
        if self.state == "locked":
            return "待解锁"
        if self.done is not None and self.total is not None:
            return f"{self.done}/{self.total}"
        return "—"

    def to_dict(self) -> dict:
        prog = (
            [int(self.done), int(self.total)]
            if (self.done is not None and self.total is not None)
            else None
        )
        return {
            "index": self.index,
            "name": self.name,
            "title": self.name,
            "raw_state": self.raw_state,
            "done": self.done,
            "total": self.total,
            "state": self.state,
            "status": self.display_text(),
            "progress": prog,
            "completed": self.state == "done",
            "locked": self.state == "locked",
            "reward_minutes": self.reward_minutes,
        }


@dataclass
class MainPage:
    nodes: list[Node] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    button: Node | None = None
    retry: Node | None = None
    submit_node: Node | None = None
    loading: bool = False
    finished: bool = False
    progress: tuple[int, int] | None = None
    remain_sec: int | None = None
    uid: str = ""
    nick: str = ""
    duration_title: str = ""
    stages: list[StageInfo] = field(default_factory=list)
    total_done: int | None = None
    total_cap: int = 21
    daily_remaining_min: int | None = None

    @property
    def is_retry(self) -> bool:
        return bool(self.retry is not None and self.button is None)

    @property
    def target(self) -> tuple[int, int, str] | None:
        if self.button:
            btn = self.submit_node or self.button
            return btn.cx, btn.cy, self.button.label or "看广告领时长"
        if self.retry:
            btn = self.submit_node or self.retry
            return btn.cx, btn.cy, self.retry.label or "点击重试"
        return None

    def stage_summary(self) -> str:
        if self.stages:
            if len(self.stages) == 3 and all(s.state == "done" for s in self.stages):
                td = self.total_done if self.total_done is not None else self.total_cap
                return f"全部完成 ({td}/{self.total_cap})"
            active = next((s for s in self.stages if s.state == "active"), None)
            if active is not None and active.done is not None and active.total is not None:
                if self.total_done is not None:
                    return f"{active.name} {active.done}/{active.total} (总 {self.total_done}/{self.total_cap})"
                return f"{active.name} {active.done}/{active.total}"
            if all(s.state == "locked" for s in self.stages):
                return "全阶段待解锁"
        if self.progress:
            return f"{self.progress[0]}/{self.progress[1]}"
        return "—"


def format_hms(sec: int | None) -> str:
    """将秒数格式化为 `X时Y分Z秒`，None 返回 `—`。"""
    if sec is None:
        return "—"
    total = max(0, int(sec))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h}时{m}分{s}秒"


def _is_system_noise(n: Node) -> bool:
    if n.rid.startswith("com.android.systemui:"):
        return True
    lbl = n.label
    return ("正在充电" in lbl) or ("电量" in lbl)


def _parse_remain_sec(nodes: list[Node]) -> int | None:
    """优先直接读取 UIPCDuration*Txt，失败则回退单位左邻数字启发式。"""
    h_node = next((n for n in nodes if n.rid.endswith("UIPCDurationHourTxt")), None)
    m_node = next((n for n in nodes if n.rid.endswith("UIPCDurationMinuteTxt")), None)
    s_node = next((n for n in nodes if n.rid.endswith("UIPCDurationSecondTxt")), None)
    if h_node is not None and m_node is not None and s_node is not None:
        ht = (h_node.text or "").strip()
        mt = (m_node.text or "").strip()
        st = (s_node.text or "").strip()
        if ht.isdigit() and mt.isdigit() and st.isdigit():
            return int(ht) * 3600 + int(mt) * 60 + int(st)
        return None

    h_units = [n for n in nodes if n.text.strip() == "时"]
    m_units = [n for n in nodes if n.text.strip() == "分"]
    s_units = [n for n in nodes if n.text.strip() == "秒"]
    if h_units and m_units and s_units:
        hu = h_units[0]
        mu = next((u for u in m_units if abs(u.cy - hu.cy) < 60 and u.cx > hu.cx), None)
        su = next((u for u in s_units if mu is not None and abs(u.cy - hu.cy) < 60 and u.cx > mu.cx), None)
        if mu is not None and su is not None:
            vals = []
            for u in (hu, mu, su):
                cand = [
                    n for n in nodes
                    if n.text.strip().isdigit() and abs(n.cy - u.cy) < 60 and n.cx < u.cx
                ]
                if not cand:
                    vals = []
                    break
                cand.sort(key=lambda n: n.cx)
                vals.append(int(cand[-1].text.strip()))
            if len(vals) == 3:
                return vals[0] * 3600 + vals[1] * 60 + vals[2]
    return None


def _parse_stages(nodes: list[Node]) -> list[StageInfo]:
    """按 UITitle + UIIndex + UIStateTitle 垂直归组解析三阶段卡片。"""
    title_nodes = [
        n for n in nodes
        if n.rid.endswith("UITitle") and (n.label in STAGE_NAME_TO_INDEX)
    ]
    if not title_nodes:
        title_nodes = [n for n in nodes if n.label in STAGE_NAME_TO_INDEX]
    title_nodes.sort(key=lambda n: n.cy)

    parsed: list[StageInfo] = []
    seen_indices: set[int] = set()
    state_nodes = [n for n in nodes if n.rid.endswith("UIStateTitle")]
    index_nodes = [n for n in nodes if n.rid.endswith("UIIndex")]

    for tn in title_nodes:
        sname = tn.label
        fallback_idx = STAGE_NAME_TO_INDEX[sname]

        idx_cand = [n for n in index_nodes if abs(n.cy - tn.cy) <= 90]
        idx_cand.sort(key=lambda n: abs(n.cy - tn.cy))
        idx = fallback_idx
        if idx_cand and idx_cand[0].label.isdigit():
            idx = int(idx_cand[0].label)

        if idx in seen_indices:
            continue
        seen_indices.add(idx)

        spec_name, spec_cap, reward_min = STAGE_SPECS.get(idx, (sname, 0, 0))

        st_cand = [n for n in state_nodes if abs(n.cy - tn.cy) <= 90]
        st_cand.sort(key=lambda n: abs(n.cy - tn.cy))
        raw_state = st_cand[0].label if st_cand else ""

        done: int | None = None
        total: int | None = None
        state = "unknown"

        mm = PROGRESS_RE.match(raw_state)
        if mm:
            done = int(mm.group(1))
            total = int(mm.group(2))
            state = "done" if (total > 0 and done >= total) else "active"
        elif "已完成" in raw_state:
            done = spec_cap if spec_cap > 0 else None
            total = spec_cap if spec_cap > 0 else None
            state = "done"
        elif "待解锁" in raw_state or "未解锁" in raw_state:
            done = 0
            total = spec_cap if spec_cap > 0 else None
            state = "locked"

        parsed.append(
            StageInfo(
                index=idx,
                name=sname or spec_name,
                raw_state=raw_state,
                done=done,
                total=total,
                state=state,
                reward_minutes=reward_min,
            )
        )

    parsed.sort(key=lambda s: s.index)
    return parsed[:3]


def parse_main_page(nodes: list[Node] | None, cfg) -> MainPage | None:
    if not nodes:
        return None

    app_nodes = [n for n in nodes if not _is_system_noise(n)]
    page = MainPage(nodes=nodes)
    page.texts = [n.text for n in app_nodes if n.text]
    app_texts = page.texts

    for n in app_nodes:
        if n.rid.endswith("UIUserID") and not page.uid:
            page.uid = (n.label or "").replace("UID:", "").replace("UID：", "").strip()
        elif n.rid.endswith("UIUserName") and (n.text or n.desc) and not page.nick:
            page.nick = (n.text or n.desc).strip()
        elif n.rid.endswith("UIPCDurationTitle") and n.label and not page.duration_title:
            page.duration_title = n.label

    if not page.uid:
        for t in app_texts:
            um = UID_TEXT_RE.match(t.strip())
            if um:
                page.uid = um.group(1).strip()
                break

    page.submit_node = next(
        (n for n in app_nodes if n.rid.endswith("UIADSubmit") and n.clickable),
        None,
    ) or next(
        (n for n in app_nodes if n.rid.endswith("UIADSubmit")),
        None,
    )
    page.button = next(
        (n for n in app_nodes if all(k in n.text for k in cfg.main_button_keywords)),
        None,
    )
    page.retry = next(
        (
            n for n in app_nodes
            if any(k in n.text for k in cfg.retry_button_keywords)
            and not any(l in n.text for l in cfg.ad_lure_keywords)
        ),
        None,
    )
    page.loading = any(cfg.loading_keyword in t for t in app_texts) or any(
        n.rid.endswith("UIADSubmitText") and ("加载中" in n.label)
        for n in app_nodes
    )

    page.remain_sec = _parse_remain_sec(app_nodes)
    page.stages = _parse_stages(app_nodes)

    if len(page.stages) == 3 and all(s.done is not None and s.total is not None for s in page.stages):
        page.total_done = sum(int(s.done) for s in page.stages)
        page.total_cap = sum(int(s.total) for s in page.stages)
        page.daily_remaining_min = sum(
            max(0, int(s.total) - int(s.done)) * int(s.reward_minutes)
            for s in page.stages
        )

    active_stage = next(
        (s for s in page.stages if s.state == "active" and s.done is not None and s.total is not None),
        None,
    )
    if active_stage is not None:
        page.progress = (int(active_stage.done), int(active_stage.total))
    elif len(page.stages) == 3 and all(s.state == "done" for s in page.stages) and page.total_done is not None:
        page.progress = (int(page.total_done), int(page.total_cap))
    else:
        for t in app_texts:
            m = PROGRESS_RE.match(t.strip())
            if m:
                page.progress = (int(m.group(1)), int(m.group(2)))
                break

    all_stages_done = bool(len(page.stages) == 3 and all(s.state == "done" for s in page.stages))
    global_kw = [k for k in cfg.finished_keywords if k != "已完成"]
    global_done_kw = any(k in t for t in app_texts for k in global_kw)
    page.finished = all_stages_done or global_done_kw

    return page


def check_ui_growth(
    before: MainPage | None,
    after: MainPage | None,
) -> tuple[bool, int, int, str]:
    """严格比对本轮前后主页 UI 时长与三阶段总完成数，判断广告是否真实到账。"""
    if before is None or after is None:
        return False, 0, 0, "no_ui_growth"

    dur_delta = 0
    if before.remain_sec is not None and after.remain_sec is not None:
        dur_delta = max(0, int(after.remain_sec) - int(before.remain_sec))

    stage_delta = 0
    if before.total_done is not None and after.total_done is not None:
        stage_delta = max(0, int(after.total_done) - int(before.total_done))
    elif (
        before.progress is not None
        and after.progress is not None
        and before.progress[1] == after.progress[1]
    ):
        stage_delta = max(0, int(after.progress[0]) - int(before.progress[0]))

    if dur_delta > 0 and stage_delta > 0:
        return True, dur_delta, stage_delta, "duration+stage"
    if dur_delta > 0:
        return True, dur_delta, 0, "duration"
    if stage_delta > 0:
        return True, 0, stage_delta, "stage"
    return False, 0, 0, "no_ui_growth"


def find_exit_button(nodes: list[Node] | None, cfg) -> tuple[int, int, str] | None:
    """控件树里按优先级找退出类按钮，排除诱导词。"""
    if not nodes:
        return None
    for kw in cfg.ad_exit_keywords:
        for n in nodes:
            label = n.text or n.desc
            if kw in label and n.clickable \
                    and not any(l in label for l in cfg.ad_lure_keywords):
                return n.cx, n.cy, label.strip()
    return None


def has_reward_hint(nodes: list[Node] | None, cfg) -> str | None:
    """是否出现奖励提示文案（仅提示，不作为退出依据）。"""
    if not nodes:
        return None
    joined = " ".join((n.text or n.desc) for n in nodes if (n.text or n.desc))
    for h in cfg.reward_hints:
        if h in joined:
            return h
    return None
