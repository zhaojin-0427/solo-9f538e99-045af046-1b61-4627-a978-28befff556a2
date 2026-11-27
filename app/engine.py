"""罚时席领域引擎：基于事件日志的纯函数重放。

所有比赛状态都不直接落库，而是由 append-only 的事件日志重放得到：

* ``penalty``             登记两分钟小罚
* ``goal``                登记进球（得分队 / 失球队）
* ``goal_revoked``        撤销进球
* ``release``             确认球员离席
* ``clock_tick``          时钟推进
* ``lineup_round_opened`` 开启一轮争球前换人申报（指定主队与双方守门员）
* ``lineup_declared``     提交一份申报（客先主后，主队凭客队报号）
* ``lineup_issued``       记录台凭两个报号核发开球名单（每轮一次）

事件按 ``(game_second, id)`` 排序重放：同一秒内 id 小的先处理，而 id 即
登记顺序。每处理一个秒次的事件前，先把该秒到期的罚单全部处理掉，从而
天然满足“同秒先到期、再按登记顺序处理其他操作”。

撤球时只需要追加一条 ``goal_revoked`` 事件再整体重放；若重放后发现
某条已确认的离席在其确认时刻球员其实还不能走，``violations`` 会记录
冲突，API 层据此驳回撤销。

换人申报的“作废”是粘滞状态：每笔事件生效后都对当前开放轮的最新申报
重新做合规检查，一旦不合格就记下 ``voided_at`` / ``void_reason``，
此后即使恢复合规也保持作废，必须重新提交（换号）才能恢复有效。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

PENALTY_DURATION = 120          # 两分钟小罚，单位：比赛已用秒
MAX_TIMING_PER_TEAM = 2         # 每队同时在计罚单数上限
MAX_ROSTER_SIZE = 5             # 每队换人名单上限：5 人，每张在计罚单减一个名额
VALID_TEAMS = ("A", "B")


@dataclass
class Penalty:
    id: int
    team: str
    player: str
    registered_at: int
    started_at: int | None = None
    ends_at: int | None = None
    ended_at: int | None = None
    end_reason: str | None = None      # "expired" 到期 / "goal" 进球提前结束
    released: bool = False
    released_at: int | None = None

    @property
    def status(self) -> str:
        if self.ended_at is not None:
            return "ended"
        if self.started_at is not None:
            return "timing"
        return "waiting"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_no": self.id,
            "team": self.team,
            "player": self.player,
            "registered_at": self.registered_at,
            "status": self.status,
            "started_at": self.started_at,
            "ends_at": self.ends_at,
            "ended_at": self.ended_at,
            "end_reason": self.end_reason,
            "released": self.released,
            "released_at": self.released_at,
        }


@dataclass
class Goal:
    id: int
    game_second: int
    team: str
    other_team: str
    revoked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "game_second": self.game_second,
            "team": self.team,
            "other_team": self.other_team,
            "revoked": self.revoked,
        }


@dataclass
class LineupDeclaration:
    """一份换人申报（同一轮同一队可多次重报，报号逐次递增）。"""
    report_no: int
    team: str
    players: list[str]
    event_id: int
    game_second: int
    # 主队申报时引用的客队报号；客队申报为 None。
    based_on_away_report: int | None = None
    # 粘滞作废：一旦置位，即使后来恢复合规也保持作废，必须重报。
    voided_at: int | None = None
    void_event_id: int | None = None
    void_reason: str | None = None

    @property
    def is_void(self) -> bool:
        return self.voided_at is not None

    @property
    def is_valid(self) -> bool:
        return not self.is_void

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_no": self.report_no,
            "team": self.team,
            "players": list(self.players),
            "event_id": self.event_id,
            "game_second": self.game_second,
            "based_on_away_report": self.based_on_away_report,
            "valid": self.is_valid,
            "voided_at": self.voided_at,
            "void_event_id": self.void_event_id,
            "void_reason": self.void_reason,
        }


@dataclass
class LineupRound:
    """一轮争球前换人申报。"""
    id: int
    home_team: str
    away_team: str
    goalies: dict[str, str]
    opened_at: int
    open_event_id: int
    declarations: list[LineupDeclaration] = field(default_factory=list)
    issued_at: int | None = None
    issued_event_id: int | None = None
    issued_payload: dict[str, Any] | None = None

    @property
    def is_open(self) -> bool:
        return self.issued_at is None

    def reports_for(self, team: str) -> list[LineupDeclaration]:
        return [d for d in self.declarations if d.team == team]

    def latest_for(self, team: str) -> LineupDeclaration | None:
        reports = self.reports_for(team)
        return reports[-1] if reports else None

    @property
    def away_latest(self) -> LineupDeclaration | None:
        return self.latest_for(self.away_team)

    @property
    def home_latest(self) -> LineupDeclaration | None:
        return self.latest_for(self.home_team)

    def to_dict(self) -> dict[str, Any]:
        away = self.away_latest
        home = self.home_latest
        return {
            "id": self.id,
            "home_team": self.home_team,
            "away_team": self.away_team,
            "goalies": dict(self.goalies),
            "opened_at": self.opened_at,
            "open_event_id": self.open_event_id,
            "status": "open" if self.is_open else "issued",
            "away": away.to_dict() if away else None,
            "home": home.to_dict() if home else None,
            "declarations": [d.to_dict() for d in self.declarations],
            "issued_at": self.issued_at,
            "issued_event_id": self.issued_event_id,
            "issued_lineup": self.issued_payload,
        }



@dataclass
class Snapshot:
    clock: int
    penalties: dict[int, Penalty]
    goals: list[Goal]
    violations: list[str] = field(default_factory=list)
    lineup_rounds: list[LineupRound] = field(default_factory=list)

    def list_penalties(self, status: str | None = None) -> list[dict[str, Any]]:
        items = list(self.penalties.values())
        if status:
            items = [p for p in items if p.status == status]
        items.sort(key=lambda p: (p.registered_at, p.id))
        return [p.to_dict() for p in items]

    def waiting(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in
                sorted((p for p in self.penalties.values() if p.status == "waiting"),
                       key=lambda p: (p.registered_at, p.id))]

    def timing(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in
                sorted((p for p in self.penalties.values() if p.status == "timing"),
                       key=lambda p: (p.started_at, p.id))]

    def releasable(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in
                sorted((p for p in self.penalties.values()
                        if p.status == "ended" and not p.released),
                       key=lambda p: (p.ended_at, p.id))]

    def effective_goals(self) -> list[dict[str, Any]]:
        return [g.to_dict() for g in sorted(self.goals, key=lambda g: g.id)]

    def current_lineup_round(self) -> LineupRound | None:
        """当前开放中的申报轮；没有则返回 None。"""
        return next((r for r in reversed(self.lineup_rounds) if r.is_open), None)

    def timing_count(self, team: str) -> int:
        return sum(1 for p in self.penalties.values()
                   if p.team == team and p.status == "timing")

    def roster_capacity(self, team: str) -> int:
        """每队上限 5 人，每有一张在计罚单少一个名额。"""
        return MAX_ROSTER_SIZE - self.timing_count(team)

    def ineligible_players(self, team: str) -> set[str]:
        """有罚单尚未确认离席的球员不得列入名单。"""
        return {p.player for p in self.penalties.values()
                if p.team == team and not p.released}

    def lineup_rounds_dict(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.lineup_rounds]

    def current_lineup_dict(self) -> dict[str, Any] | None:
        rnd = self.current_lineup_round()
        return rnd.to_dict() if rnd else None


class Simulation:
    def __init__(self) -> None:
        self.penalties: dict[int, Penalty] = {}
        self.waiting: dict[str, deque[int]] = {t: deque() for t in VALID_TEAMS}
        self.goals: dict[int, Goal] = {}
        self.violations: list[str] = []
        self.clock = 0
        self.lineup_rounds: list[LineupRound] = []

    # ---- 内部工具 ------------------------------------------------------

    def _timing_penalties(self, team: str) -> list[Penalty]:
        return [p for p in self.penalties.values()
                if p.team == team and p.status == "timing"]

    def _unreleased_penalties(self, team: str) -> list[Penalty]:
        """该队尚未确认离席的全部罚单（在计 / 候罚 / 已到期未确认）。"""
        return [p for p in self.penalties.values()
                if p.team == team and not p.released]

    def roster_capacity(self, team: str) -> int:
        """每队上限 5 人，每有一张在计罚单少一个名额。"""
        return MAX_ROSTER_SIZE - len(self._timing_penalties(team))

    def _ineligible_players(self, team: str) -> set[str]:
        """有罚单尚未确认离席的球员不得列入名单。"""
        return {p.player for p in self._unreleased_penalties(team)}

    def _current_round(self) -> LineupRound | None:
        return next((r for r in reversed(self.lineup_rounds) if r.is_open), None)

    def _fill_waiting(self, now: int) -> None:
        """腾出名额后，按登记顺序把候罚单拉起计时。"""
        while True:
            progressed = False
            for team in VALID_TEAMS:
                if (len(self._timing_penalties(team)) < MAX_TIMING_PER_TEAM
                        and self.waiting[team]):
                    pid = self.waiting[team].popleft()
                    pen = self.penalties[pid]
                    pen.started_at = now
                    pen.ends_at = now + PENALTY_DURATION
                    progressed = True
            if not progressed:
                return

    def _expire_due(self, now: int) -> None:
        """先处理所有到期罚单（同秒到期按起算/登记顺序），再补候罚。"""
        while True:
            due = [p for p in self.penalties.values()
                   if p.status == "timing" and p.ends_at <= now]
            if not due:
                break
            pen = min(due, key=lambda p: (p.ends_at, p.started_at, p.id))
            pen.ended_at = pen.ends_at
            pen.end_reason = "expired"
        self._fill_waiting(now)

    # ---- 事件处理 ------------------------------------------------------

    def _register_penalty(self, ev: dict[str, Any], now: int) -> None:
        pen = Penalty(
            id=ev["id"], team=ev["team"], player=ev["player"],
            registered_at=now,
        )
        self.penalties[pen.id] = pen
        self.waiting[pen.team].append(pen.id)
        self._fill_waiting(now)

    def _apply_goal(self, ev: dict[str, Any], now: int) -> None:
        scoring_team = ev["team"]
        scored_team = ev["other_team"]
        scored_timing = self._timing_penalties(scored_team)
        scoring_timing = self._timing_penalties(scoring_team)
        # 失球队在计罚单更多时，结束其最早起算的在计罚单；
        # 同秒起算按登记顺序（id）为准。
        if len(scored_timing) > len(scoring_timing):
            pen = min(scored_timing, key=lambda p: (p.started_at, p.id))
            pen.ended_at = now
            pen.end_reason = "goal"
            self._fill_waiting(now)

    def _apply_release(self, ev: dict[str, Any], now: int) -> None:
        pid = ev.get("payload", {}).get("penalty_id")
        pen = self.penalties.get(pid)
        if pen is None:
            self.violations.append(
                f"release event {ev['id']}: penalty {pid} does not exist")
            return
        if pen.released:
            self.violations.append(
                f"release event {ev['id']}: penalty {pid} already released")
            return
        if pen.status != "ended":
            self.violations.append(
                f"release event {ev['id']}: penalty {pid} is {pen.status} "
                f"at second {now} and cannot leave yet")
            return
        pen.released = True
        pen.released_at = now

    # ---- 换人申报 ------------------------------------------------------

    def _open_lineup_round(self, ev: dict[str, Any], now: int) -> None:
        payload = ev.get("payload") or {}
        rnd = LineupRound(
            id=payload["round_id"],
            home_team=payload["home_team"],
            away_team=payload["away_team"],
            goalies=dict(payload.get("goalies") or {}),
            opened_at=now,
            open_event_id=ev["id"],
        )
        self.lineup_rounds.append(rnd)

    def _declare_lineup(self, ev: dict[str, Any], now: int) -> None:
        payload = ev.get("payload") or {}
        rnd = next((r for r in self.lineup_rounds
                    if r.id == payload.get("round_id")), None)
        if rnd is None or not rnd.is_open:
            self.violations.append(
                f"lineup_declared event {ev['id']}: round "
                f"{payload.get('round_id')} not open")
            return
        team = payload["team"]
        report_no = payload["report_no"]
        decl = LineupDeclaration(
            report_no=report_no,
            team=team,
            players=list(payload["players"]),
            event_id=ev["id"],
            game_second=now,
            based_on_away_report=payload.get("based_on_away_report"),
        )
        rnd.declarations.append(decl)

    def _issue_lineup(self, ev: dict[str, Any], now: int) -> None:
        payload = ev.get("payload") or {}
        rnd = next((r for r in self.lineup_rounds
                    if r.id == payload.get("round_id")), None)
        if rnd is None:
            self.violations.append(
                f"lineup_issued event {ev['id']}: round "
                f"{payload.get('round_id')} does not exist")
            return
        if not rnd.is_open:
            self.violations.append(
                f"lineup_issued event {ev['id']}: round {rnd.id} already issued")
            return
        rnd.issued_at = now
        rnd.issued_event_id = ev["id"]
        rnd.issued_payload = {
            "round_id": rnd.id,
            "away_report_no": payload.get("away_report_no"),
            "home_report_no": payload.get("home_report_no"),
            "away_team": rnd.away_team,
            "home_team": rnd.home_team,
            "away_players": payload.get("away_players"),
            "home_players": payload.get("home_players"),
        }

    def _void(self, decl: LineupDeclaration, reason: str,
              ev: dict[str, Any], now: int) -> None:
        # 粘滞：只在首次不合格时记录，原因定格为最先触发的那一个。
        if decl.is_valid:
            decl.voided_at = now
            decl.void_event_id = ev["id"]
            decl.void_reason = reason

    def _evaluate_lineups(self, ev: dict[str, Any], now: int) -> None:
        """每笔赛务操作生效后评估当前开放轮的申报合规性。

        作废是粘滞的：一旦作废，即使后来恢复合规也保持作废，须重新申报。
        客队最新申报作废 / 换号会连带主队申报作废；只主队作废不影响客队。
        """
        rnd = self._current_round()
        if rnd is None:
            return
        away = rnd.away_latest
        home = rnd.home_latest

        if away is not None and away.is_valid:
            reason = self._check_roster(rnd, rnd.away_team, away)
            if reason:
                self._void(away, reason, ev, now)

        if home is not None and home.is_valid:
            # 客队名单作废或换号：主队凭的客队报号已不是当前有效申报。
            if away is None or away.is_void or away.report_no != home.based_on_away_report:
                reason = "stale_away_report"
            else:
                reason = self._check_roster(rnd, rnd.home_team, home)
            if reason:
                self._void(home, reason, ev, now)

    def _check_roster(self, rnd: LineupRound, team: str,
                      decl: LineupDeclaration) -> str | None:
        """返回作废原因；合格返回 None。API 层已拦输入，重放再做防御性检查。"""
        players = decl.players
        if len(set(players)) != len(players):
            return "duplicate_player"
        goalie = rnd.goalies.get(team)
        if goalie and goalie in players:
            return "goalie_not_allowed"
        capacity = self.roster_capacity(team)
        if len(players) > capacity:
            return ("over_capacity: roster %d > capacity %d "
                    "(5 minus %d timing penalty/penalties)"
                    % (len(players), capacity,
                       len(self._timing_penalties(team))))
        banned = self._ineligible_players(team)
        hit = sorted(set(players) & banned)
        if hit:
            return "ineligible_player_with_unreleased_penalty: " + ",".join(hit)
        return None


def simulate(events: list[dict[str, Any]]) -> Snapshot:
    """重放事件日志，返回当前比赛快照与离席冲突列表。"""
    sim = Simulation()
    revoked_goal_ids = {
        ev["payload"]["goal_id"]
        for ev in events
        if ev["kind"] == "goal_revoked" and ev.get("payload")
    }
    clock = 0
    for ev in sorted(events, key=lambda e: (e["game_second"], e["id"])):
        now = ev["game_second"]
        # 同秒先处理到期，再处理本秒登记的其他操作。
        sim._expire_due(now)
        kind = ev["kind"]
        if kind == "penalty":
            sim._register_penalty(ev, now)
        elif kind == "goal":
            sim.goals[ev["id"]] = Goal(
                id=ev["id"], game_second=now,
                team=ev["team"], other_team=ev["other_team"],
                revoked=ev["id"] in revoked_goal_ids,
            )
            if ev["id"] not in revoked_goal_ids:
                sim._apply_goal(ev, now)
        elif kind == "goal_revoked":
            goal = sim.goals.get(ev["payload"]["goal_id"])
            if goal is not None:
                goal.revoked = True
        elif kind == "release":
            sim._apply_release(ev, now)
        elif kind == "lineup_round_opened":
            sim._open_lineup_round(ev, now)
        elif kind == "lineup_declared":
            sim._declare_lineup(ev, now)
        elif kind == "lineup_issued":
            sim._issue_lineup(ev, now)
        # clock_tick 的作用完全由时间推进体现，无额外动作。
        clock = max(clock, now)
        # 每笔赛务操作生效后，重新评估当前开放轮的申报合规性（粘滞作废）。
        sim._evaluate_lineups(ev, now)
    sim.clock = clock
    # 时钟走到的最新时刻，到期罚单也应已处于可放行状态。
    sim._expire_due(clock)
    # 末尾再评估一次：覆盖最后一笔事件引起的到期 / 补位后果。
    sim._evaluate_lineups({"id": -1, "kind": "final_replay"}, clock)
    return Snapshot(
        clock=clock,
        penalties=sim.penalties,
        goals=list(sorted(sim.goals.values(), key=lambda g: g.id)),
        violations=sim.violations,
        lineup_rounds=sim.lineup_rounds,
    )
