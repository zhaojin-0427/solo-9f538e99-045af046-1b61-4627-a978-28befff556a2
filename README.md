# 冰球比赛罚时席与换人申报 API

单场冰球训练赛的罚时席 + 争球前换人申报管理服务：FastAPI + SQLite + Docker Compose。
计时员按罚单放行，可登记进球与两分钟小罚、推进时钟查看候罚 / 在计 / 待放行名单、
确认球员离席，以及撤销误记进球并按原时序重算全部罚时；记录台还可在争球前开一轮
换人申报，客队先报、主队凭客队报号报名，记录台凭两个报号核发开球名单。

交互式文档：启动后访问 `http://localhost:8000/docs`（Swagger UI）。

## 启动

```bash
docker compose up --build
# 服务: http://localhost:8000  文档: http://localhost:8000/docs
# SQLite 数据持久化在 compose 命名卷 penalty-data (/data/penalty_box.db)
```

本地无 Docker 时的开发启动：

```bash
python -m venv --without-pip .venv   # 环境已带 pip 时可省略引导步骤
python -m pip install -r requirements.txt
PENALTY_DB_PATH=./penalty_box.db uvicorn app.main:app --reload --port 8000
```

测试：`python -m pytest tests/ -v`（35 个用例：10 个罚时引擎 + 8 个换人申报引擎
+ 8 个罚时 API + 9 个换人申报 API）。

## 设计要点：事件溯源 + 纯函数重放

数据库里**没有可变的“当前状态”表**，只有一张 append-only 的 `events` 表
（`penalty` / `goal` / `goal_revoked` / `release` / `clock_tick` /
`lineup_round_opened` / `lineup_declared` / `lineup_issued`）。
所有名单、时钟与换人申报轮都由 `app/engine.py` 的 `simulate(events)` 按
`(game_second, id)` 排序重放得到——id 是自增主键，即登记顺序。

这直接支撑了撤球需求：撤销进球不是修改旧记录，而是追加一条 `goal_revoked`
事件后整体重放；任何时刻重算结果都一致。换人申报同样是事件流：申报作废不删除
旧申报，而是在重放时把粘滞的 `voided_at` / `void_reason` 标记在申报对象上，
重报只是追加一条新报号的 `lineup_declared`，重启后从日志完整重建。

### 规则落地方式

| 需求 | 实现 |
| --- | --- |
| 时钟不得回退 | 任何写操作的 `game_second` 小于当前重放时钟即 409；时钟 = 事件最大秒数 |
| 同秒先到期，再按登记顺序处理其他操作 | 重放每个秒次的事件前先 `_expire_due(now)`；同秒事件按 id（登记顺序）处理 |
| 每队最多两张同时计时，腾名额按登记顺序补候罚 | 每队一个 FIFO 等待队列，任何状态变化后 `_fill_waiting` 循环补位至 2 张 |
| 进球：失球队在计更多时结束其最早起算罚单，同秒起算按登记顺序 | 比较双方在计数，取 `min(started_at, id)` 的罚单提前结束（`end_reason=goal`） |
| 到期 / 提前结束后凭单号确认离席，同单只记一次 | 仅 `ended` 且未确认可放行；重复确认 409；release 也是事件，重放可校验 |
| 误记进球可撤销，按原时序重算 | 追加 `goal_revoked` 后全量重放，被提前结束的罚单恢复原起止时刻 |
| 已确认离席在当时还不能放行则驳回撤销，保留原罚时 | 写入撤销事件前先做“候选重放”，`violations` 非空则 409 驳回，事件不入库 |
| 重算期间照常记罚和确认离席 | 单进程写锁 + `BEGIN IMMEDIATE` 串行化所有写事务，事件随时可追加，重放始终基于完整日志 |
| 撤球只能按提交时最新记录生效，并发变动提示重试 | 乐观并发：请求带 `expected_version`（即 `/api/state` 的 version），不符则 409 提示重试 |

### 换人申报轮规则落地

| 需求 | 实现 |
| --- | --- |
| 争球前记录台开一轮申报、指定主队，同时只办一轮 | `POST /api/lineup/rounds`（带主队与双方守门员号）；已有 open 轮再开即 409，核发后才开下一轮 |
| 客队先报，主队看到客队名单后凭客队报号提交 | 主队先报 409；主队请求必带 `away_report_no`，与客队当前最新报号不符 / 客队已作废即 409 过时驳回 |
| 只填非守门员球员号，同队不得重复 | 开轮时登记双方守门员号，列入守门员 422；Pydantic 与引擎重放双层校验重复号 |
| 每队上限 5 人，每张在计罚单少一个名额 | 名额 = `5 - 在计罚单数`；提交超员 422，申报后新增在计罚导致超员则重放作废 |
| 有罚单尚未确认离席的球员不得列入 | 在计 / 候罚 / 已到期未确认离席均算未确认；提交即 422，申报后吃到罚单则重放作废 |
| 记罚、进球、撤球、推进时钟、确认离席照常办理 | 申报轮不阻断任何既有赛务接口；每笔事件后 `_evaluate_lineups` 重新评估当前 open 轮 |
| 操作生效后超员 / 含不得上冰球员的名单作废，恢复合规也须重报 | 作废是**粘滞**状态：首次不合格定格 `voided_at`/`void_reason`，之后不再自动恢复，只有重报（新报号）才有效 |
| 客队作废或换号，主队须重报；只主队作废时客队照用 | 评估先客后主：客队无效或报号变化 → 主队 `stale_away_report` 作废；主队作废不影响客队 |
| 报号、名单、有效状态可查 | `GET /api/lineup/rounds`（当前轮 + 历史轮）、`GET /api/lineup/rounds/{id}`，`/api/state` 内嵌当前轮 |
| 凭两个报号核发，两份申报都有效才发；过时报号驳回并保留有效申报；每轮一次 | `POST .../issue` 逐号核对最新报号与有效位，任一不符 409 且不写事件；核发后轮次 closed，再核发 / 再申报均 409 |
| 重启后可继续办理未结束申报，已核发名单可查原件 | 全部状态由事件重放，SQLite 命名卷持久化；实测 kill 进程后同库重启，open 轮可续办、issued 轮原件不变 |

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/clock/advance` | 推进时钟（秒），响应含最新三类名单 |
| POST | `/api/goals` | 登记进球（`team` 得分队、`other_team` 失球队、`game_second`） |
| POST | `/api/penalties` | 登记两分钟小罚（队伍、球员号、秒），返回单号 `ticket_no` |
| POST | `/api/penalties/{ticket_no}/release` | 凭单号确认离席（同单一次） |
| POST | `/api/goals/{goal_id}/revoke` | 撤球，需 `expected_version`；冲突驳回 / 版本过期 409 |
| GET | `/api/state` | 时钟 + `waiting` / `timing` / `releasable` + 全量罚单与进球 |
| GET | `/api/penalties?status=waiting|timing|ended` | 罚单过滤 |
| GET | `/api/goals` | 进球记录（含 `revoked` 标记） |
| GET | `/api/events` | 原始事件审计日志 |
| POST | `/api/lineup/rounds` | 开启一轮换人申报（`home_team` + 双方 `goalies`），同时只办一轮 |
| POST | `/api/lineup/rounds/{id}/declarations` | 提交申报（客队先报；主队带 `away_report_no`），返回报号与有效状态 |
| POST | `/api/lineup/rounds/{id}/issue` | 凭客 / 主两个报号核发开球名单，每轮一次 |
| GET | `/api/lineup/rounds` | 当前开放轮（报号/名单/有效状态/作废原因）+ 全部历史轮 |
| GET | `/api/lineup/rounds/{id}` | 单轮详情，含已核发开球名单原件 |
| GET | `/health` | 健康检查 |

罚单对象含 `status`（`waiting`/`timing`/`ended`）、`started_at`、`ends_at`、
`ended_at`、`end_reason`（`expired`/`goal`）、`released`、`released_at`。

## 典型时序（见 tests/test_api.py 与 scripts/smoke_http.py）

1. B 队 10s、20s 连吃两罚（在计），30s 第三罚进入候罚队列；
2. 60s A 队进球，B 在计 2 张 > A 在计 1 张，B 最早起算的 1 号提前结束，候罚补位；
3. 70s 凭单号确认 1 号离席；
4. 此时撤该球：候选重放显示 70s 时 1 号其实仍在计（自然终点 130s）→ 409 驳回，原罚时保留；
5. 另一进球在球员自然到期之后才确认离席，撤球重算后离席仍合法 → 成功，罚单改回自然到期。

## 换人申报自测时序（见 tests/test_lineup_api.py 与 scripts/smoke_lineup.py）

1. 记录台开申报轮 #1，主队 A、客队 B，登记双方守门员号；
2. 客队 B 报 4 人（报号 1），主队 A 凭客队报号 1 报 2 人（报号 1）；
3. B 队连吃两张在计罚单 → 名额降到 3，B 的 4 人名单超员作废，
   主队因客队作废连带 `stale_away_report` 作废；
4. 推进时钟让两张罚单自然到期，名额恢复 5——**两份旧申报仍保持作废（粘滞）**，
   凭旧报号核发被 409 驳回，有效申报记录保留；
5. 客队重报（报号 2）、主队凭新报号重报（报号 2）后恢复有效，成功核发开球名单；
6. 重复核发 / 核发后再申报均 409；第二轮演示含未确认离席球员 422 与重启后续办。

## 目录结构

```
app/
  engine.py    纯函数罚时 + 换人申报重算引擎（无 IO，可单测）
  db.py        SQLite append-only 事件存储（WAL、重入事务、写锁）
  schemas.py   Pydantic 请求/响应模型
  main.py      FastAPI 路由与并发/时钟/撤球/申报校验
tests/         35 个 pytest 用例（含 test_lineup_*.py 17 个）
scripts/smoke_http.py    罚时席真实 HTTP 端到端冒烟
scripts/smoke_lineup.py  换人申报轮真实 HTTP 端到端冒烟（含失效后恢复合规）
Dockerfile, docker-compose.yml, requirements.txt
```

## 已知边界 / 未完成项

- 本沙箱内没有 Docker 守护进程，`docker compose up` 未做实机验证；
  已做 YAML 校验，并用与容器 CMD 完全一致的 `uvicorn app.main:app` 本地实测
  （含 kill 进程后同库重启续办），容器自带 healthcheck、compose 命名卷持久化。
- 面向单场比赛单实例设计；多实例水平部署需要把进程内写锁换成数据库级
  串行化（当前已用 `BEGIN IMMEDIATE` + busy_timeout，多实例也能保证单写者，
  但未做跨进程压测）。
- 撤球采用乐观版本号而非长事务，客户端需按 409 提示重新拉取 `/api/state` 后重试。
- 换人申报轮没有“取消 / 作废整轮”接口：需求只规定核发关闭一轮，未要求主动撤销；
  当前如需弃置一轮，只能等其核发后开下一轮。
- 守门员号在开轮时静态登记，比赛中更换守门员不影响已开轮（需求未涉及）。
