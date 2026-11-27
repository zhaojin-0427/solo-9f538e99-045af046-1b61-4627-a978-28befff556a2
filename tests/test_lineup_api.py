"""API 端到端测试：争球前换人申报轮。"""
from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    monkeypatch.setenv("PENALTY_DB_PATH", tmp.name)
    from app.main import app
    from app import main as main_module
    main_module._store = None
    with TestClient(app) as c:
        yield c
    main_module._store = None
    os.unlink(tmp.name)


def _open_round(client, home="A"):
    r = client.post("/api/lineup/rounds",
                    json={"home_team": home,
                          "goalies": {"A": "30", "B": "31"}})
    assert r.status_code == 201, r.text
    return r.json()["data"]["round"]


def _declare(client, round_id, team, players, away_report_no=None):
    body = {"team": team, "players": players}
    if away_report_no is not None:
        body["away_report_no"] = away_report_no
    return client.post(f"/api/lineup/rounds/{round_id}/declarations", json=body)


def _penalty(client, second, team, player):
    r = client.post("/api/penalties",
                    json={"game_second": second, "team": team, "player": player})
    assert r.status_code == 201, r.text
    return r.json()["data"]["ticket"]["ticket_no"]


def test_full_round_flow_and_only_one_open_round(client):
    rnd = _open_round(client)
    assert rnd["id"] == 1 and rnd["status"] == "open"
    assert rnd["home_team"] == "A" and rnd["away_team"] == "B"
    assert rnd["away"] is None and rnd["home"] is None

    # 同时只办一轮
    r = client.post("/api/lineup/rounds",
                    json={"home_team": "A", "goalies": {"A": "30", "B": "31"}})
    assert r.status_code == 409 and "只办一轮" in r.json()["detail"]

    # 主队不能先报
    r = _declare(client, 1, "A", ["9"], away_report_no=1)
    assert r.status_code == 409 and "客队尚未申报" in r.json()["detail"]

    r = _declare(client, 1, "B", ["7", "8"])
    assert r.status_code == 201 and r.json()["data"]["report_no"] == 1
    # 客队申报不能带 away_report_no
    r = _declare(client, 1, "B", ["7"], away_report_no=1)
    assert r.status_code == 422

    # 主队凭客队报号提交
    r = _declare(client, 1, "A", ["9", "10"], away_report_no=1)
    assert r.status_code == 201 and r.json()["data"]["report_no"] == 1
    rnd = client.get("/api/lineup/rounds/1").json()["round"]
    assert rnd["away"]["valid"] and rnd["home"]["valid"]

    # 核发开球名单
    r = client.post("/api/lineup/rounds/1/issue",
                    json={"away_report_no": 1, "home_report_no": 1})
    assert r.status_code == 201, r.text
    lineup = r.json()["data"]["issued_lineup"]
    assert lineup["away_players"] == ["7", "8"]
    assert lineup["home_players"] == ["9", "10"]

    # 每轮只核发一次；核发后不再受理申报
    r = client.post("/api/lineup/rounds/1/issue",
                    json={"away_report_no": 1, "home_report_no": 1})
    assert r.status_code == 409 and "只核发一次" in r.json()["detail"]
    r = _declare(client, 1, "B", ["7"])
    assert r.status_code == 409 and "不再受理" in r.json()["detail"]

    # 核发后才能开下一轮
    rnd2 = _open_round(client)
    assert rnd2["id"] == 2
    assert client.get("/api/lineup/rounds").json()["current_round"]["id"] == 2
    # 已核发名单原件可查
    old = client.get("/api/lineup/rounds/1").json()["round"]
    assert old["status"] == "issued"
    assert old["issued_lineup"]["home_players"] == ["9", "10"]


def _detail_text(resp):
    detail = resp.json()["detail"]
    return detail if isinstance(detail, str) else str(detail)


def test_input_validation_duplicate_goalie_and_capacity(client):
    _open_round(client)
    # 同队重复球员号（Pydantic 层 422）
    r = _declare(client, 1, "B", ["7", "7"])
    assert r.status_code == 422 and "重复" in _detail_text(r)
    # 守门员号
    r = _declare(client, 1, "B", ["31"])
    assert r.status_code == 422 and "守门员" in r.json()["detail"]
    # 正常客队申报
    assert _declare(client, 1, "B", ["7"]).status_code == 201
    # 主队守门员
    r = _declare(client, 1, "A", ["30"], away_report_no=1)
    assert r.status_code == 422 and "守门员" in r.json()["detail"]
    # 主队缺客队报号
    r = _declare(client, 1, "A", ["9"])
    assert r.status_code == 422 and "away_report_no" in r.json()["detail"]

    # 名额：B 队两张在计罚单 -> 名额 3，报 4 人被拒
    _penalty(client, 10, "B", "20")
    _penalty(client, 20, "B", "21")
    r = _declare(client, 1, "B", ["7", "8", "9", "10"])
    assert r.status_code == 422 and "名额" in r.json()["detail"]
    # 3 人可以（重报，报号递增为 2）
    r = _declare(client, 1, "B", ["7", "8", "9"])
    assert r.status_code == 201 and r.json()["data"]["report_no"] == 2


def test_ineligible_player_unreleased_penalty_rejected(client):
    _open_round(client)
    _penalty(client, 10, "B", "7")   # 7 号在计
    r = _declare(client, 1, "B", ["7", "8"])
    assert r.status_code == 422 and "尚未确认离席" in r.json()["detail"]
    # 不含 7 号即可
    assert _declare(client, 1, "B", ["8"]).status_code == 201


def test_stale_away_report_rejected_then_accepted(client):
    _open_round(client)
    _declare(client, 1, "B", ["7"])
    _declare(client, 1, "A", ["9"], away_report_no=1)
    # 客队换号 -> 报号升到 2
    r = _declare(client, 1, "B", ["7", "8"])
    assert r.status_code == 201 and r.json()["data"]["report_no"] == 2
    # 主队凭旧报号 1 提交 -> 过时驳回
    r = _declare(client, 1, "A", ["9"], away_report_no=1)
    assert r.status_code == 409 and "过时" in r.json()["detail"]
    # 凭新报号 2 可以
    r = _declare(client, 1, "A", ["9"], away_report_no=2)
    assert r.status_code == 201
    # 核发时报号过时同样驳回，保留有效申报
    r = client.post("/api/lineup/rounds/1/issue",
                    json={"away_report_no": 1, "home_report_no": 1})
    assert r.status_code == 409 and "驳回" in r.json()["detail"]
    rnd = client.get("/api/lineup/rounds/1").json()["round"]
    assert rnd["away"]["valid"] and rnd["home"]["valid"]
    r = client.post("/api/lineup/rounds/1/issue",
                    json={"away_report_no": 2, "home_report_no": 2})
    assert r.status_code == 201


def test_required_self_test_void_then_become_compliant_requires_resubmit(client):
    """需求指定自测：名单失效后又恢复合规——作废粘滞，必须重报。"""
    _open_round(client)
    # 客队 B 报 4 人
    r = _declare(client, 1, "B", ["7", "8", "9", "10"])
    assert r.status_code == 201
    # 主队 A 凭客队报号 1 报名单
    assert _declare(client, 1, "A", ["11", "12"], away_report_no=1).status_code == 201

    # B 队连吃两张在计罚单：名额 5-2=3，名单 4 人超员 -> 客队作废，
    # 主队因客队作废连带作废
    _penalty(client, 100, "B", "20")
    _penalty(client, 110, "B", "21")
    rnd = client.get("/api/lineup/rounds/1").json()["round"]
    assert rnd["away"]["valid"] is False
    assert rnd["away"]["void_reason"].startswith("over_capacity")
    assert rnd["home"]["valid"] is False
    assert rnd["home"]["void_reason"] == "stale_away_report"

    # 推进时钟让两张罚单自然到期（100~220 / 110~230），名额恢复 5：
    # 名单仍保持作废，即使已经恢复合规
    client.post("/api/clock/advance", json={"game_second": 230})
    rnd = client.get("/api/lineup/rounds/1").json()["round"]
    state = client.get("/api/state").json()
    assert all(p["status"] == "ended" for p in state["penalties"]
               if p["team"] == "B")
    assert rnd["away"]["valid"] is False and rnd["home"]["valid"] is False
    # 此时核发被驳回
    r = client.post("/api/lineup/rounds/1/issue",
                    json={"away_report_no": 1, "home_report_no": 1})
    assert r.status_code == 409

    # 客队重报（报号 2）恢复有效；主队凭新报号重报（报号 2）恢复有效
    r = _declare(client, 1, "B", ["7", "8", "9", "10"])
    assert r.status_code == 201 and r.json()["data"]["report_no"] == 2
    r = _declare(client, 1, "A", ["11", "12"], away_report_no=2)
    assert r.status_code == 201 and r.json()["data"]["report_no"] == 2
    rnd = client.get("/api/lineup/rounds/1").json()["round"]
    assert rnd["away"]["valid"] and rnd["home"]["valid"]
    # 历史申报保留、带作废痕迹
    assert rnd["declarations"][0]["valid"] is False
    # 核发成功
    r = client.post("/api/lineup/rounds/1/issue",
                    json={"away_report_no": 2, "home_report_no": 2})
    assert r.status_code == 201
    assert r.json()["data"]["issued_lineup"]["away_players"] == ["7", "8", "9", "10"]


def test_home_only_void_away_stays_effective(client):
    _open_round(client)
    _declare(client, 1, "B", ["7"])
    # A 队 9 号有未确认离席罚单，主队名单含 9 号被拒于输入；
    # 改用引擎粘滞路径：先合规申报，再给 A 队加罚使 9 号丧失资格。
    assert _declare(client, 1, "A", ["9"], away_report_no=1).status_code == 201
    _penalty(client, 50, "A", "9")
    rnd = client.get("/api/lineup/rounds/1").json()["round"]
    assert rnd["home"]["valid"] is False
    assert "ineligible" in rnd["home"]["void_reason"]
    # 只有主队名单作废：客队有效名单照用
    assert rnd["away"]["valid"] is True

    # 罚单到期并确认离席 -> 资格恢复，但主队旧申报仍作废，须重报
    client.post("/api/clock/advance", json={"game_second": 170})
    tickets = client.get("/api/penalties",
                         params={"status": "ended"}).json()["penalties"]
    t = next(p["ticket_no"] for p in tickets if p["player"] == "9")
    r = client.post(f"/api/penalties/{t}/release",
                    json={"ticket_no": t, "game_second": 170})
    assert r.status_code == 201
    rnd = client.get("/api/lineup/rounds/1").json()["round"]
    assert rnd["home"]["valid"] is False      # 粘滞
    assert rnd["away"]["valid"] is True       # 客队不受影响
    assert _declare(client, 1, "A", ["9"], away_report_no=1).status_code == 201
    rnd = client.get("/api/lineup/rounds/1").json()["round"]
    assert rnd["home"]["valid"] is True


def test_issue_requires_both_valid(client):
    _open_round(client)
    # 两队都未报
    r = client.post("/api/lineup/rounds/1/issue",
                    json={"away_report_no": 1, "home_report_no": 1})
    assert r.status_code == 409 and "两队都须已申报" in r.json()["detail"]
    _declare(client, 1, "B", ["7"])
    # 只客队报
    r = client.post("/api/lineup/rounds/1/issue",
                    json={"away_report_no": 1, "home_report_no": 1})
    assert r.status_code == 409
    # 不存在的轮次
    r = client.post("/api/lineup/rounds/99/issue",
                    json={"away_report_no": 1, "home_report_no": 1})
    assert r.status_code == 404
    r = client.get("/api/lineup/rounds/99")
    assert r.status_code == 404


def test_state_includes_lineup_round_and_audit_events(client):
    _open_round(client)
    _declare(client, 1, "B", ["7"])
    st = client.get("/api/state").json()
    assert st["lineup_round"]["id"] == 1
    assert st["lineup_round"]["away"]["players"] == ["7"]
    kinds = [e["kind"] for e in client.get("/api/events").json()["events"]]
    assert kinds == ["lineup_round_opened", "lineup_declared"]


def test_persistence_across_restart(client, monkeypatch):
    """重启后可继续办理未结束的申报，已核发名单可查原件。"""
    db_path = os.environ["PENALTY_DB_PATH"]
    _open_round(client)
    _declare(client, 1, "B", ["7", "8"])
    _declare(client, 1, "A", ["9"], away_report_no=1)

    # 模拟进程重启：丢弃内存中的 store，用同一个 SQLite 文件重建
    from app import main as main_module
    main_module._store = None
    with TestClient(main_module.app) as c2:
        rnd = c2.get("/api/lineup/rounds/1").json()["round"]
        assert rnd["status"] == "open"
        assert rnd["away"]["valid"] and rnd["home"]["valid"]
        # 重启后继续办理：核发
        r = c2.post("/api/lineup/rounds/1/issue",
                    json={"away_report_no": 1, "home_report_no": 1})
        assert r.status_code == 201

    # 再重启：已核发名单原件仍可查，且不能重复核发
    main_module._store = None
    with TestClient(main_module.app) as c3:
        rnd = c3.get("/api/lineup/rounds/1").json()["round"]
        assert rnd["status"] == "issued"
        assert rnd["issued_lineup"]["away_players"] == ["7", "8"]
        r = c3.post("/api/lineup/rounds/1/issue",
                    json={"away_report_no": 1, "home_report_no": 1})
        assert r.status_code == 409
    main_module._store = None
    assert os.path.exists(db_path)
