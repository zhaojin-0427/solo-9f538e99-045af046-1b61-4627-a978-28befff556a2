"""请求 / 响应模型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

Team = Literal["A", "B"]
PenaltyStatus = Literal["waiting", "timing", "ended"]


class GoalIn(BaseModel):
    game_second: int = Field(..., ge=0, description="比赛已用整数秒，不得早于当前时钟")
    team: Team = Field(..., description="得分队")
    other_team: Team = Field(..., description="失球队")


class PenaltyIn(BaseModel):
    game_second: int = Field(..., ge=0, description="比赛已用整数秒，不得早于当前时钟")
    team: Team = Field(..., description="受罚队伍")
    player: str = Field(..., min_length=1, max_length=16, description="球员号")


class ReleaseIn(BaseModel):
    ticket_no: int = Field(..., ge=1, description="罚单单号（登记时返回）")
    game_second: int | None = Field(
        None, ge=0, description="确认时刻，缺省取当前时钟；不得早于当前时钟")


class RevokeIn(BaseModel):
    goal_id: int = Field(..., ge=1, description="要撤销的进球事件 id")
    expected_version: int = Field(
        ..., ge=0,
        description="客户端看到的最新版本（GET /state 的 version），"
                    "与当前不一致则 409 重试")
    game_second: int | None = Field(
        None, ge=0, description="撤销时刻，缺省取当前时钟；不得早于当前时钟")


class ClockIn(BaseModel):
    game_second: int = Field(..., ge=0, description="推进到的比赛秒数，不得小于当前时钟")


class PenaltyView(BaseModel):
    ticket_no: int
    team: str
    player: str
    registered_at: int
    status: str
    started_at: int | None
    ends_at: int | None
    ended_at: int | None
    end_reason: str | None
    released: bool
    released_at: int | None


class GoalView(BaseModel):
    id: int
    game_second: int
    team: str
    other_team: str
    revoked: bool


class StateOut(BaseModel):
    version: int
    clock: int
    waiting: list[dict[str, Any]]
    timing: list[dict[str, Any]]
    releasable: list[dict[str, Any]]
    penalties: list[dict[str, Any]]
    goals: list[dict[str, Any]]
    lineup_round: dict[str, Any] | None = None


class ActionOut(BaseModel):
    ok: bool
    version: int
    clock: int
    data: dict[str, Any]


class ErrorOut(BaseModel):
    detail: str


# ---------------------------------------------------------------- 换人申报


class LineupRoundIn(BaseModel):
    home_team: Team = Field(..., description="主队；另一队自动为客队（客队先报）")
    goalies: dict[Team, str] = Field(
        ..., min_length=2, max_length=2,
        description="双方守门员号码，键为队伍（A/B）；申报只能填非守门员球员号")


class LineupDeclareIn(BaseModel):
    team: Team = Field(..., description="申报队伍（客队先报，主队后报）")
    players: list[str] = Field(
        ..., min_length=1,
        description="非守门员球员号，1~5 个；同队不得重复，"
                    "每有一张在计罚单调减一个名额，含未确认离席罚单的球员不得列入")
    away_report_no: int | None = Field(
        None, ge=1,
        description="主队必填：所依据的客队报号；客队申报留空")

    @model_validator(mode="after")
    def _check_players(self):
        if any(not p or not p.strip() for p in self.players):
            raise ValueError("球员号不能为空")
        if len(self.players) > 5:
            raise ValueError("每队名单上限为 5 人")
        if len(set(self.players)) != len(self.players):
            raise ValueError("同队申报不得重复填写球员号")
        return self


class LineupIssueIn(BaseModel):
    away_report_no: int = Field(..., ge=1, description="客队报号")
    home_report_no: int = Field(..., ge=1, description="主队报号")


class LineupRoundsOut(BaseModel):
    version: int
    clock: int
    current_round: dict[str, Any] | None
    rounds: list[dict[str, Any]]
