"""引擎级单元测试：争球前换人申报轮的合规与粘滞作废。"""
from __future__ import annotations

from app.engine import simulate


def ev(eid, kind, second, team=None, other_team=None, player=None, payload=None):
    return {"id": eid, "kind": kind, "game_second": second,
            "team": team, "other_team": other_team, "player": player,
            "payload": payload}


def _open(eid, second, round_id=1, home="A"):
    away = "B" if home == "A" else "A"
    return ev(eid, "lineup_round_opened", second, payload={
        "round_id": round_id, "home_team": home, "away_team": away,
        "goalies": {home: "30", away: "31"}})


def _declare(eid, second, round_id, team, report_no, players,
             based_on=None):
    return ev(eid, "lineup_declared", second, payload={
        "round_id": round_id, "team": team, "report_no": report_no,
        "players": players, "based_on_away_report": based_on})


def _issue(eid, second, round_id, away_no, home_no, away_p, home_p):
    return ev(eid, "lineup_issued", second, payload={
        "round_id": round_id, "away_report_no": away_no,
        "home_report_no": home_no,
        "away_players": away_p, "home_players": home_p})


def _round(snap, round_id=1):
    return next(r for r in snap.lineup_rounds if r.id == round_id)


def test_basic_round_away_first_home_references_away_report():
    events = [
        _open(1, 100),
        _declare(2, 100, 1, "B", 1, ["7", "8"]),
        _declare(3, 100, 1, "A", 1, ["9", "10"], based_on=1),
    ]
    snap = simulate(events)
    rnd = _round(snap)
    assert rnd.is_open
    assert rnd.away_latest.report_no == 1 and rnd.away_latest.is_valid
    assert rnd.home_latest.report_no == 1 and rnd.home_latest.is_valid
    assert rnd.home_latest.based_on_away_report == 1


def test_capacity_five_minus_timing_penalties_and_void_is_sticky():
    # B 队先吃一张在计罚单 -> B 名额 4；申报 5 人超员作废；
    # 罚单到期后名额恢复 5，但作废保持粘滞，须重报。
    events = [
        ev(1, "penalty", 10, team="B", player="7"),
        _open(2, 100),
        _declare(3, 100, 1, "B", 1, ["8", "9", "10", "11", "12"]),  # 5 人 > 4
    ]
    snap = simulate(events)
    away = _round(snap).away_latest
    assert away.is_void and away.void_reason.startswith("over_capacity")
    assert away.voided_at == 100 and away.void_event_id == 3

    # 推进到罚单自然到期（130）：名额恢复，但作废不自动恢复
    events.append(ev(4, "clock_tick", 130))
    snap = simulate(events)
    away = _round(snap).away_latest
    assert snap.roster_capacity("B") == 5
    assert away.is_void and away.void_reason.startswith("over_capacity")

    # 重新申报（报号 2）即恢复有效
    events.append(_declare(5, 130, 1, "B", 2, ["8", "9", "10", "11", "12"]))
    snap = simulate(events)
    rnd = _round(snap)
    assert rnd.reports_for("B")[0].is_void
    assert rnd.away_latest.report_no == 2 and rnd.away_latest.is_valid


def test_ineligible_player_with_unreleased_penalty_voids_then_release_fixes():
    # A（主队）球员 9 有在计罚单；名单含 9 号作废；
    # 罚单到期并确认离席后球员恢复资格，但旧申报仍作废，重报才有效。
    events = [
        ev(1, "penalty", 10, team="A", player="9"),
        _open(2, 100),
        _declare(3, 100, 1, "B", 1, ["7"]),
        _declare(4, 100, 1, "A", 1, ["9", "10"], based_on=1),
    ]
    snap = simulate(events)
    home = _round(snap).home_latest
    assert home.is_void
    assert "ineligible_player_with_unreleased_penalty" in home.void_reason
    # 客队不受主队作废影响
    assert _round(snap).away_latest.is_valid

    # 到期 + 确认离席：资格恢复，但粘滞作废保持
    events += [
        ev(5, "clock_tick", 130),
        ev(6, "release", 130, payload={"penalty_id": 1}),
    ]
    snap = simulate(events)
    assert "9" not in snap.ineligible_players("A")
    assert _round(snap).home_latest.is_void

    # 主队重报（报号 2，仍凭客队报号 1）恢复有效
    events.append(_declare(7, 130, 1, "A", 2, ["9", "10"], based_on=1))
    snap = simulate(events)
    assert _round(snap).home_latest.is_valid


def test_away_resubmission_voids_home_stale_reference():
    events = [
        _open(1, 100),
        _declare(2, 100, 1, "B", 1, ["7", "8"]),
        _declare(3, 100, 1, "A", 1, ["9"], based_on=1),
        # 客队换号重报：主队依据的报号 1 已过时
        _declare(4, 100, 1, "B", 2, ["7", "11"]),
    ]
    snap = simulate(events)
    rnd = _round(snap)
    assert rnd.away_latest.report_no == 2 and rnd.away_latest.is_valid
    home = rnd.home_latest
    assert home.is_void and home.void_reason == "stale_away_report"

    # 主队凭新报号重报 -> 恢复有效；客队始终有效
    events.append(_declare(5, 100, 1, "A", 2, ["9"], based_on=2))
    snap = simulate(events)
    rnd = _round(snap)
    assert rnd.home_latest.is_valid and rnd.away_latest.is_valid


def test_away_void_also_voids_home_but_home_void_keeps_away():
    # 客队申报因超员作废 -> 主队连带 stale 作废；只主队作废的场景客队照用。
    events = [
        ev(1, "penalty", 10, team="B", player="7"),
        _open(2, 100),
        _declare(3, 100, 1, "B", 1, ["8", "9", "10", "11", "12"]),  # 超员
        _declare(4, 100, 1, "A", 1, ["9"], based_on=1),
    ]
    snap = simulate(events)
    rnd = _round(snap)
    assert rnd.away_latest.is_void
    assert rnd.home_latest.is_void
    assert rnd.home_latest.void_reason == "stale_away_report"

    # 仅主队作废不影响客队：撤掉主队申报，客队有效名单照用
    events = events[:-1]
    snap = simulate(events)
    rnd = _round(snap)
    assert rnd.away_latest.is_void          # 客队自身超员
    # 重建“只主队作废”：客队合规、主队超员
    events2 = [
        ev(1, "penalty", 10, team="A", player="9"),
        _open(2, 100, round_id=2),
        _declare(3, 100, 2, "B", 1, ["7"]),
        _declare(4, 100, 2, "A", 1,
                 ["9", "10", "11", "12", "13"], based_on=1),  # A 名额 4，报 5
    ]
    snap2 = simulate(events2)
    rnd2 = _round(snap2, 2)
    assert rnd2.home_latest.is_void
    assert rnd2.away_latest.is_valid


def test_penalty_registered_after_declaration_reduces_capacity_and_voids():
    # 申报时 4 人合规；之后本队再吃一张在计罚单，名额降到 3 -> 立即作废
    events = [
        _open(1, 100),
        _declare(2, 100, 1, "B", 1, ["7", "8", "9", "10"]),
        _declare(3, 100, 1, "A", 1, ["11"], based_on=1),
        ev(4, "penalty", 110, team="B", player="20"),
        ev(5, "penalty", 111, team="B", player="21"),
    ]
    snap = simulate(events)
    rnd = _round(snap)
    # B 两张在计 -> 名额 3，名单 4 人超员
    assert snap.roster_capacity("B") == 3
    assert rnd.away_latest.is_void
    assert rnd.away_latest.void_event_id == 5
    # 主队同时因客队作废而连带作废
    assert rnd.home_latest.is_void


def test_issued_round_is_closed_and_original_lineup_replays_identically():
    events = [
        _open(1, 100),
        _declare(2, 100, 1, "B", 1, ["7", "8"]),
        _declare(3, 100, 1, "A", 1, ["9"], based_on=1),
        _issue(4, 100, 1, 1, 1, ["7", "8"], ["9"]),
    ]
    snap = simulate(events)
    rnd = _round(snap)
    assert not rnd.is_open and rnd.issued_at == 100
    assert rnd.issued_payload["away_players"] == ["7", "8"]
    assert rnd.issued_payload["home_players"] == ["9"]
    # 核发后再登记罚单不会改变已核发轮（已关闭，不参与评估）
    events.append(ev(5, "penalty", 110, team="B", player="20"))
    snap2 = simulate(events)
    rnd2 = _round(snap2)
    assert not rnd2.is_open
    assert rnd2.issued_payload == rnd.issued_payload
    # 新一轮可以开启，老轮原件保留
    events.append(_open(6, 120, round_id=2))
    snap3 = simulate(events)
    assert len(snap3.lineup_rounds) == 2
    assert snap3.current_lineup_round().id == 2
    assert snap3.lineup_rounds[0].issued_payload["home_players"] == ["9"]


def test_goalie_number_replay_defensive_check():
    # API 层会拦守门员号；引擎重放也做防御性标记。
    events = [
        _open(1, 100, home="A"),
        _declare(2, 100, 1, "B", 1, ["31"]),   # B 队守门员 31
    ]
    snap = simulate(events)
    assert _round(snap).away_latest.void_reason == "goalie_not_allowed"
