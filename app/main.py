"""冰球比赛罚时席 API。

启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
文档：/docs
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.responses import JSONResponse

from . import schemas
from .db import EventStore
from .engine import simulate

_store: EventStore | None = None


def get_store() -> EventStore:
    global _store
    if _store is None:
        _store = EventStore()
    return _store


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    if _store is not None:
        _store.close()


app = FastAPI(
    title="冰球罚时席与换人申报 API",
    description=(
        "单场比赛的进球 / 两分钟小罚登记、罚时席管理，以及争球前换人申报轮。"
        "所有状态由 append-only 事件日志重放得到，撤球即重算；"
        "申报作废为粘滞状态，重启后可继续办理未结束的申报。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


def _snapshot(store: EventStore):
    events = store.list_events()
    snap = simulate(events)
    return events, snap


def _state_payload(store: EventStore) -> dict[str, Any]:
    _, snap = _snapshot(store)
    return {
        "version": store.version(),
        "clock": snap.clock,
        "waiting": snap.waiting(),
        "timing": snap.timing(),
        "releasable": snap.releasable(),
        "penalties": snap.list_penalties(),
        "goals": snap.effective_goals(),
        "lineup_round": snap.current_lineup_dict(),
    }


def _check_clock(current_clock: int, second: int, action: str) -> None:
    if second < current_clock:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(f"时钟不得回退：{action}请求秒数 {second} 早于当前时钟 "
                    f"{current_clock}"),
        )


@app.post("/api/clock/advance", response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="推进比赛时钟（可触发到期、查看待放行名单）")
def advance_clock(body: schemas.ClockIn, store: EventStore = Depends(get_store)):
    with store.write_lock():
        current = simulate(store.list_events()).clock
        _check_clock(current, body.game_second, "推进时钟")
        if body.game_second > current:
            store.add_event("clock_tick", body.game_second)
        return {"ok": True, "version": store.version(),
                "clock": body.game_second, "data": _state_payload(store)}


@app.post("/api/goals", response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="登记进球（填得分队 / 失球队）")
def register_goal(body: schemas.GoalIn, store: EventStore = Depends(get_store)):
    if body.team == body.other_team:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="得分队与失球队不能相同")
    with store.write_lock():
        events = store.list_events()
        snap = simulate(events)
        _check_clock(snap.clock, body.game_second, "进球")
        ev = store.add_event("goal", body.game_second,
                             team=body.team, other_team=body.other_team)
        state = _state_payload(store)
        return {"ok": True, "version": store.version(),
                "clock": state["clock"],
                "data": {"goal": {"id": ev["id"], **body.model_dump()}, "state": state}}


@app.post("/api/penalties", response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="登记两分钟小罚（填队伍和球员号）")
def register_penalty(body: schemas.PenaltyIn,
                     store: EventStore = Depends(get_store)):
    with store.write_lock():
        snap = simulate(store.list_events())
        _check_clock(snap.clock, body.game_second, "罚单")
        ev = store.add_event("penalty", body.game_second,
                             team=body.team, player=body.player)
        state = _state_payload(store)
        ticket = next(p for p in state["penalties"] if p["ticket_no"] == ev["id"])
        return {"ok": True, "version": store.version(),
                "clock": state["clock"],
                "data": {"ticket": ticket, "state": state}}


@app.post("/api/penalties/{ticket_no}/release",
          response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="凭单号确认球员离席（同单只记一次）")
def confirm_release(ticket_no: int, body: schemas.ReleaseIn,
                    store: EventStore = Depends(get_store)):
    with store.write_lock():
        snap = simulate(store.list_events())
        second = body.game_second if body.game_second is not None else snap.clock
        _check_clock(snap.clock, second, "确认离席")
        pen = snap.penalties.get(ticket_no)
        if pen is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                detail=f"罚单单号 {ticket_no} 不存在")
        if pen.released:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                detail=f"罚单 {ticket_no} 已确认离席，同单只记一次")
        if pen.status != "ended":
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(f"罚单 {ticket_no} 当前状态为 {pen.status}，"
                        "尚未到期或提前结束，不能放行"))
        ev = store.add_event("release", second,
                             payload={"penalty_id": ticket_no})
        state = _state_payload(store)
        return {"ok": True, "version": store.version(),
                "clock": state["clock"],
                "data": {"release_event_id": ev["id"],
                         "ticket_no": ticket_no, "released_at": second,
                         "state": state}}


@app.post("/api/goals/{goal_id}/revoke",
          response_model=schemas.ActionOut,
          summary="撤销误记进球，按原时序重算罚时")
def revoke_goal(goal_id: int, body: schemas.RevokeIn,
                store: EventStore = Depends(get_store)):
    if body.goal_id != goal_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="路径 goal_id 与请求体 goal_id 不一致")
    with store.write_lock():
        events = store.list_events()
        # 乐观并发：只能按提交时的最新记录生效。
        current_version = store.version()
        if body.expected_version != current_version:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(f"记录已变动（当前版本 {current_version}，"
                        f"提交基于版本 {body.expected_version}），请重新拉取 "
                        "/api/state 后重试"),
            )
        snap = simulate(events)
        goal = next((g for g in snap.goals if g.id == goal_id), None)
        if goal is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                detail=f"进球事件 {goal_id} 不存在")
        if goal.revoked:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                detail=f"进球 {goal_id} 已被撤销")
        second = (body.game_second if body.game_second is not None
                  else snap.clock)
        _check_clock(snap.clock, second, "撤销进球")
        # 预演：追加撤销事件后整体重放，检查已确认离席是否仍然合法。
        candidate = events + [{
            "id": current_version + 1,
            "kind": "goal_revoked",
            "game_second": second,
            "team": None, "other_team": None, "player": None,
            "payload": {"goal_id": goal_id},
        }]
        re_snap = simulate(candidate)
        if re_snap.violations:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=("撤销被驳回，保留原罚时：重算后存在当时还不能放行的"
                        "已确认离席 -> " + "; ".join(re_snap.violations)),
            )
        ev = store.add_event("goal_revoked", second,
                             payload={"goal_id": goal_id})
        state = _state_payload(store)
        return {"ok": True, "version": store.version(),
                "clock": state["clock"],
                "data": {"revoke_event_id": ev["id"],
                         "goal_id": goal_id, "state": state}}


@app.get("/api/state", response_model=schemas.StateOut,
         summary="当前时钟与候罚 / 在计 / 待放行名单")
def get_state(store: EventStore = Depends(get_store)):
    return _state_payload(store)


@app.get("/api/penalties",
         summary="罚单列表，可按 waiting/timing/ended 过滤")
def list_penalties(status_filter: schemas.PenaltyStatus | None = Query(
                       None, alias="status"),
                   store: EventStore = Depends(get_store)):
    _, snap = _snapshot(store)
    return {"version": store.version(), "clock": snap.clock,
            "penalties": snap.list_penalties(status_filter)}


@app.get("/api/goals", summary="进球记录（含已撤销标记）")
def list_goals(store: EventStore = Depends(get_store)):
    _, snap = _snapshot(store)
    return {"version": store.version(), "goals": snap.effective_goals()}


@app.get("/api/events", summary="事件审计日志（append-only 原始记录）")
def list_events(store: EventStore = Depends(get_store)):
    return {"version": store.version(), "events": store.list_events()}


# ------------------------------------------------------------ 换人申报轮


def _next_round_id(store: EventStore) -> int:
    return 1 + sum(1 for e in store.list_events()
                   if e["kind"] == "lineup_round_opened")


def _away_team_of(home_team: str) -> str:
    return next(t for t in ("A", "B") if t != home_team)


@app.post("/api/lineup/rounds", response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="记录台开启一轮换人申报（指定主队与双方守门员；同时只办一轮）")
def open_lineup_round(body: schemas.LineupRoundIn,
                      store: EventStore = Depends(get_store)):
    with store.write_lock():
        snap = simulate(store.list_events())
        current = snap.current_lineup_round()
        if current is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(f"当前已有未结束的申报轮 #{current.id}（状态 open），"
                        "同时只办一轮；核发开球名单后才能开下一轮"))
        away_team = _away_team_of(body.home_team)
        round_id = _next_round_id(store)
        now = snap.clock
        payload = {
            "round_id": round_id,
            "home_team": body.home_team,
            "away_team": away_team,
            "goalies": dict(body.goalies),
        }
        ev = store.add_event("lineup_round_opened", now, payload=payload)
        state = _state_payload(store)
        rnd = state["lineup_round"]
        return {"ok": True, "version": store.version(), "clock": now,
                "data": {"round_event_id": ev["id"], "round": rnd,
                         "state": state}}


@app.post("/api/lineup/rounds/{round_id}/declarations",
          response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="提交换人申报（客队先报；主队凭客队报号提交本队名单）")
def declare_lineup(round_id: int, body: schemas.LineupDeclareIn,
                   store: EventStore = Depends(get_store)):
    with store.write_lock():
        events = store.list_events()
        snap = simulate(events)
        rnd = next((r for r in snap.lineup_rounds if r.id == round_id), None)
        if rnd is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                detail=f"申报轮 #{round_id} 不存在")
        if not rnd.is_open:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                detail=f"申报轮 #{round_id} 已核发开球名单，不再受理申报")
        is_home = body.team == rnd.home_team
        # 顺序：客队先报，主队看到客队名单后凭客队报号提交。
        if is_home:
            away_latest = rnd.away_latest
            if away_latest is None:
                raise HTTPException(status.HTTP_409_CONFLICT,
                                    detail="客队尚未申报，主队须在客队之后提交")
            if body.away_report_no is None:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="主队申报必须填写所依据的客队报号 away_report_no")
            if (away_latest.report_no != body.away_report_no
                    or away_latest.is_void):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    detail=(f"客队报号 {body.away_report_no} 已过时："
                            f"客队最新报号为 {away_latest.report_no}"
                            + ("（该申报已作废）" if away_latest.is_void else "")
                            + "，请凭当前有效客队报号重报"))
        elif body.away_report_no is not None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail="客队申报不得填写 away_report_no")

        # 静态合规：守门员号、名额、未确认离席球员。
        goalie = rnd.goalies.get(body.team)
        if goalie in body.players:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"守门员 {goalie} 号不得列入换人名单（只填非守门员球员号）")
        capacity = snap.roster_capacity(body.team)
        if len(body.players) > capacity:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(f"本队当前名额只有 {capacity} 个（上限 5 人，"
                        f"在计罚单 {snap.timing_count(body.team)} 张，"
                        "每张减一个名额），申报人数超限"))
        banned = snap.ineligible_players(body.team)
        hit = sorted(set(body.players) & banned)
        if hit:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=("球员 " + "、".join(hit)
                        + " 有罚单尚未确认离席，不得列入名单"))

        report_no = len(rnd.reports_for(body.team)) + 1
        payload = {
            "round_id": round_id,
            "team": body.team,
            "report_no": report_no,
            "players": list(body.players),
            "based_on_away_report": body.away_report_no,
        }
        now = snap.clock
        ev = store.add_event("lineup_declared", now, payload=payload)
        state = _state_payload(store)
        return {"ok": True, "version": store.version(), "clock": now,
                "data": {"declaration_event_id": ev["id"],
                         "report_no": report_no,
                         "round": state["lineup_round"], "state": state}}


@app.post("/api/lineup/rounds/{round_id}/issue",
          response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="记录台凭两个报号核发开球名单（每轮只核发一次）")
def issue_lineup(round_id: int, body: schemas.LineupIssueIn,
                 store: EventStore = Depends(get_store)):
    with store.write_lock():
        snap = simulate(store.list_events())
        rnd = next((r for r in snap.lineup_rounds if r.id == round_id), None)
        if rnd is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                detail=f"申报轮 #{round_id} 不存在")
        if not rnd.is_open:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                detail=f"申报轮 #{round_id} 已核发过开球名单，每轮只核发一次")
        away = rnd.away_latest
        home = rnd.home_latest
        if away is None or home is None:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                detail="两队都须已申报才能核发开球名单")
        if away.report_no != body.away_report_no or away.is_void:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(f"客队报号 {body.away_report_no} 过时或已作废"
                        f"（当前最新报号 {away.report_no}，"
                        f"有效={away.is_valid}），驳回核发，保留有效申报"))
        if home.report_no != body.home_report_no or home.is_void:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(f"主队报号 {body.home_report_no} 过时或已作废"
                        f"（当前最新报号 {home.report_no}，"
                        f"有效={home.is_valid}），驳回核发，保留有效申报"))
        if home.based_on_away_report != away.report_no:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=("主队申报依据的客队报号 "
                        f"{home.based_on_away_report} 与当前客队报号 "
                        f"{away.report_no} 不一致，须由主队重报"))
        now = snap.clock
        payload = {
            "round_id": round_id,
            "away_report_no": away.report_no,
            "home_report_no": home.report_no,
            "away_players": list(away.players),
            "home_players": list(home.players),
        }
        ev = store.add_event("lineup_issued", now, payload=payload)
        state = _state_payload(store)
        re_snap = simulate(store.list_events())
        issued_round = next(r.to_dict() for r in re_snap.lineup_rounds
                            if r.id == round_id)
        return {"ok": True, "version": store.version(), "clock": now,
                "data": {"issue_event_id": ev["id"],
                         "issued_lineup": issued_round["issued_lineup"],
                         "round": issued_round, "state": state}}


@app.get("/api/lineup/rounds", response_model=schemas.LineupRoundsOut,
         summary="申报轮查询：当前开放轮的报号、名单与有效状态，及历史轮原件")
def list_lineup_rounds(store: EventStore = Depends(get_store)):
    _, snap = _snapshot(store)
    return {"version": store.version(), "clock": snap.clock,
            "current_round": snap.current_lineup_dict(),
            "rounds": snap.lineup_rounds_dict()}


@app.get("/api/lineup/rounds/{round_id}",
         summary="查询单轮申报（含已核发开球名单原件）")
def get_lineup_round(round_id: int, store: EventStore = Depends(get_store)):
    _, snap = _snapshot(store)
    rnd = next((r for r in snap.lineup_rounds if r.id == round_id), None)
    if rnd is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            detail=f"申报轮 #{round_id} 不存在")
    return {"version": store.version(), "round": rnd.to_dict()}


@app.get("/health", summary="健康检查")
def health():
    return JSONResponse({"status": "ok"})
