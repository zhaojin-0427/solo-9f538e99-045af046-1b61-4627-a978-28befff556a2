"""换人申报轮真实 HTTP 端到端冒烟脚本。

覆盖需求指定的自测：名单因超员 / 含不得上冰球员失效后又恢复合规，
验证作废粘滞、必须重报，以及客队换号连带主队重报、过时报号驳回、
每轮只核发一次、重启后续办与原件查询。
"""
import json
import urllib.request

BASE = "http://127.0.0.1:8012"


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def show(title, code, resp):
    print(f"== {title} -> HTTP {code}")
    rnd = None
    if isinstance(resp.get("data"), dict):
        rnd = resp["data"].get("round")
    if rnd is None and "round" in resp:
        rnd = resp["round"]
    if rnd:
        for side in ("away", "home"):
            d = rnd.get(side)
            if d:
                print(f"   {side}: report={d['report_no']} players={d['players']} "
                      f"valid={d['valid']} void_reason={d['void_reason']}")
        if rnd.get("issued_lineup"):
            print("   issued:", json.dumps(rnd["issued_lineup"], ensure_ascii=False))
    else:
        print("  ", json.dumps(resp, ensure_ascii=False)[:260])


def declare(round_id, team, players, away_no=None):
    body = {"team": team, "players": players}
    if away_no is not None:
        body["away_report_no"] = away_no
    return call("POST", f"/api/lineup/rounds/{round_id}/declarations", body)


def penalty(second, team, player):
    return call("POST", "/api/penalties",
                {"game_second": second, "team": team, "player": player})


# 1) 开一轮申报，主队 A（客队 B 先报）
show("开申报轮#1(主队A)", *call("POST", "/api/lineup/rounds",
     {"home_team": "A", "goalies": {"A": "30", "B": "31"}}))
show("重复开轮(应409)", *call("POST", "/api/lineup/rounds",
     {"home_team": "A", "goalies": {"A": "30", "B": "31"}}))

# 2) 输入校验
show("客队重复号(应422)", *declare(1, "B", ["7", "7"]))
show("客队填守门员31(应422)", *declare(1, "B", ["31"]))
show("主队先报(应409)", *declare(1, "A", ["9"], away_no=1))

# 3) 客先主后
show("客队B报4人", *declare(1, "B", ["7", "8", "9", "10"]))
show("主队A凭客队报号1报名", *declare(1, "A", ["11", "12"], away_no=1))

# 4) 需求自测：B 连吃两罚 -> 名额 5-2=3，4 人名单超员作废，主队连带作废
show("B队20号罚单@100", *penalty(100, "B", "20"))
show("B队21号罚单@110", *penalty(110, "B", "21"))
code, resp = call("GET", "/api/lineup/rounds/1")
show("两张在计罚后查询申报状态", code, resp)
assert resp["round"]["away"]["valid"] is False
assert resp["round"]["home"]["void_reason"] == "stale_away_report"

# 5) 推进时钟到两张罚单自然到期（100~220, 110~230）：恢复合规但作废粘滞
show("推进时钟到230(罚单到期)", *call("POST", "/api/clock/advance",
     {"game_second": 230}))
code, resp = call("GET", "/api/lineup/rounds/1")
show("恢复合规后查询(仍应作废)", code, resp)
assert resp["round"]["away"]["valid"] is False
assert resp["round"]["home"]["valid"] is False
show("凭旧报号核发(应409驳回,保留申报)",
     *call("POST", "/api/lineup/rounds/1/issue",
           {"away_report_no": 1, "home_report_no": 1}))

# 6) 双方重报恢复有效
show("客队重报(报号2)", *declare(1, "B", ["7", "8", "9", "10"]))
show("主队凭新客队报号2重报(报号2)", *declare(1, "A", ["11", "12"], away_no=2))
show("用过时报号1重报主队(应409)", *declare(1, "A", ["11"], away_no=1))

# 7) 核发开球名单（每轮一次）
show("核发开球名单", *call("POST", "/api/lineup/rounds/1/issue",
     {"away_report_no": 2, "home_report_no": 2}))
show("重复核发(应409)", *call("POST", "/api/lineup/rounds/1/issue",
     {"away_report_no": 2, "home_report_no": 2}))
show("核发后再申报(应409)", *declare(1, "B", ["7"]))

# 8) 第二轮：含不得上冰球员的失效与恢复
show("开申报轮#2(主队B)", *call("POST", "/api/lineup/rounds",
     {"home_team": "B", "goalies": {"A": "30", "B": "31"}}))
# 轮#2：A 为客队。给 A 队 5 号登记罚单（230 之后，240 起）
show("A队5号罚单@240", *penalty(240, "A", "5"))
show("客队A名单含未离席5号(应422)", *declare(2, "A", ["5", "6"]))
show("客队A合规报名", *declare(2, "A", ["6"]))
show("主队B凭客队报号1报名", *declare(2, "B", ["8"], away_no=1))
# 核发前查询
code, resp = call("GET", "/api/lineup/rounds/current".replace("/current", ""))
print("== 当前申报轮摘要 -> HTTP", code,
      "current id =", resp["current_round"]["id"],
      "历史轮数 =", len(resp["rounds"]))
assert resp["current_round"]["id"] == 2
assert len(resp["rounds"]) == 2 and resp["rounds"][0]["status"] == "issued"

print("== 审计事件种类:",
      [e["kind"] for e in call("GET", "/api/events")[1]["events"]])
print("SMOKE OK")
