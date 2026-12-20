# 接口与字段参考

所有请求均带 `Authorization: Bearer <accessToken>` 与 `Content-Type: application/json`。
响应统一为 `{"code": 0, "msg": "...", "data": {...}}`，`code != 0` 即业务失败，脚本会带 `msg` 抛错。

## 接入域

| 用途 | 域名 | 说明 |
|---|---|---|
| 签到、成长中心读取 | 登录态返回的域（通常 `www.workbuddy.cn`） | 由引擎从登录态解析 |
| 成长中心写入 | 同上 | **写入路径不带 `/v2` 前缀** |
| 派猫猫旅行 | `www.workbuddy.cn` | 与浏览器实测捕获一致 |

## 签到

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v2/billing/meter/checkin-activity-status` | 签到活动状态：`total_credits`、`today_checked_in`、`today_credit`、`daily_credit`、`streak_days`、`checkin_dates`、`week_progress`、`start_time`、`end_time` |
| POST | `/v2/billing/meter/daily-checkin` | 幂等签到；已签返回业务码 10001 且 `msg` 含「已签到」 |

要点：该状态接口必须用 **POST**（GET 会返回 404）；`checkin_dates` 是「当天完成一次对话才被记录」的活跃日历，与官方连签天数不是同一口径，不能相互替代。

`total_credits` 口径：签到活动累计发放积分（每日签到 +100 累加），**不是可消费余额**，也不包含旅行、成长中心任务/连签兑换/抽奖所得；`today_credit` 为今日签到可得积分。响应中没有账户余额字段，如需展示余额须另找官方余额接口。

## 成长中心

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v2/activity/growth/tasks` | `data.tasks[]`：`task_code`、`accept_status`（`not_accepted` / `accepted` / `completed` / `claimed`）、`progress.current`、`progress.target` |
| POST | `/activity/growth/tasks/accept` | 请求体 `{"task_codes": [...]}`，返回 `data.results[]` |
| POST | `/activity/growth/tasks/{task_code}/claim` | 领取单个任务奖励，返回 `data.credit`、`data.energy` |
| GET | `/activity/growth/streak` | `data.streak.days`、`data.redemption_status.tier_7d_status`（`claimed` / `available` / `locked`）、`data.makeup_cards.balance` |
| POST | `/activity/growth/redeem` | 请求体 `{"tier": "7d|14d|28d", "client_token": "<uuid4>"}`；返回 `credit_granted`、`energy_granted`、`cards_granted`、`chances_granted` |
| GET | `/activity/growth/lottery/chances` | `data.balance` 免费抽奖次数 |
| POST | `/activity/growth/lottery/draw` | 请求体 `{"client_token": "<uuid4>"}`；返回 `prize_name`、`credit_amount` |
| GET | `/v2/activity/growth/profile` | `data.level`、`data.level_name`（可能为空） |
| GET | `/activity/growth/energy` | `data.balance` 能量余额 |

要点：

- 领取判定：`accept_status == completed`，或 `progress.current >= progress.target` 且未 `claimed`。
- 连签兑换只在 `tier_*_status == available` 时发起，避免无效写请求。
- 任何写接口都应带 `client_token`（uuid4）防重放。

## 派猫猫旅行

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/activity/growth/buddy/travel/status` | `state`（`idle` / `traveling` / `arrived`）、`location.name`、`arrive_at`、`server_now`、`reward_credit`、`daily_limit_reached`、`record_id` |
| GET | `/activity/growth/buddy/travel/config` | `locations[]`：`id`、`name`、`duration_hours_min/max`、`reward_credit_min/max` |
| POST | `/activity/growth/buddy/travel/claim` | 领取已到达旅行的积分 |
| POST | `/activity/growth/buddy/travel/depart` | 派遣，请求体可带 `location_id` |

要点：

- 剩余时间按 `arrive_at - server_now`（秒）计算，用服务端时间，不要用本机时间。
- **派遣前必须确认 `daily_limit_reached` 为假**；置真时无法再派遣，只能等次日。
- 到达后不领不会丢积分，下一次执行补领即可；因此「先领后派」比「先派后领」安全。

## 只读展示字段

`/v2/activity/growth/buddy/info` 返回当前 Buddy（名称、稀有度），仅用于展示，不参与写操作。
