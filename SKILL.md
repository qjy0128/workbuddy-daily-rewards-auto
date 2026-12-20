---
name: workbuddy-daily-rewards-auto
display_name: WorkBuddy 每日积分 Auto
display_name_en: WorkBuddy Daily Rewards Auto
description: "零参数一条命令跑完 WorkBuddy 每日积分：自动签到、派猫猫旅行先领后派、成长中心接受任务与领取奖励、连签奖励兑换、免费抽奖，最后输出签到活动累计积分与连签缺口。适合挂定时任务每天自动领取，也适合用户说「把今天的积分全领了」。"
description_zh: "WorkBuddy 每日积分全自动版：一条命令完成签到、派猫猫旅行（先领后派）、成长任务接受与领奖、连签兑换、免费抽奖，输出签到活动累计积分与连签汇总。零参数、可重复执行、先查后写，适合每日定时自动运行。"
description_en: "Zero-config, one-command WorkBuddy daily rewards run: idempotent check-in, buddy travel claim-then-depart, growth task acceptance and reward claiming, streak redemption and free draws, then a credit and streak summary. Built for scheduled daily runs; every write is guarded by a prior read."
examples_zh:
  - "把今天 WorkBuddy 的积分全领了"
  - "每日签到 + 派猫猫旅行，直接跑"
  - "设置一个每天早上自动领积分的任务"
examples_en:
  - "Claim all of today's WorkBuddy credits"
  - "Run the daily check-in and buddy travel now"
  - "Schedule a daily automatic rewards run"
version: 1.0.3
author: "豪哥"
category: automation
license: MIT-0
agent_created: true
allowed-tools: Bash
---

# WorkBuddy 每日积分 Auto

零参数全自动版：一条命令跑完 WorkBuddy「Buddy 加油站 + 派猫猫旅行 + 成长中心」的全部每日动作，适合挂定时任务，或用户一句「全领了」。

## 何时使用

- 帮我签到 / 打卡 / 每日签到。
- 把今天的积分全领了、跑一下每日流程。
- 派猫猫旅行、领旅行积分。
- 成长任务领奖、连签奖励、抽奖。
- 设置每天自动领积分的定时任务。

需要细粒度控制（分步跳过、JSON 导出、接口自检）时，改用 **workbuddy-daily-rewards-pro**。

## 执行

```bash
python3 <skill-dir>/scripts/daily_rewards.py
```

- 零参数即完整流程：授权 → 签到 → 旅行（先领后派）→ 成长中心 → 汇总。
- 仅当用户明确说「只看不领」时，才加 `--dry-run`。
- 退出码：`0` 正常；`1` 有步骤报错（汇总照常输出）；`2` 授权失败。

需要按通道调度（A 本机登录态 / B 网页会话 / C 长效令牌）时，使用 `scripts/auto_checkin.py`：

```bash
python3 <skill-dir>/scripts/auto_checkin.py --probe   # 只读探测三通道就绪情况
python3 <skill-dir>/scripts/auto_checkin.py --check   # 按 A→B→C 选路只查询
```

- 默认自动降级，锁定首个只读校验通过的通道；写入阶段失败不会换通道重放。
- 通道 C（refresh token 自动续期）默认不启用；需显式 `--enable-rt` / `--setup-rt-file` 一次性配置，令牌仅存本机 `~/.workbuddy/checkin-rt.json`（0600），`--disable-rt` 可清除。是否启用由用户自行权衡，不要擅自替用户开启。

## 流程与安全

1. **授权**：本机登录态 → 网页会话 → 长效令牌，自动降级，不打印凭据。
2. **签到**：先读状态，已签跳过；否则调用幂等签到接口。
3. **旅行**：`arrived` 先领积分，再判断是否可派遣；`daily_limit_reached` 为真绝不派遣。
4. **成长中心**：接受未接受任务 → 领取达标奖励 → 兑换可领连签档位 → 用完免费抽奖，四步独立容错。
5. **汇总**：签到活动累计积分、今日得分、连签天数、补登卡、能量、本周/本月进度、活动剩余、成长等级、下一档缺口、旅行状态。

可重复执行：所有写操作先查后写，已达上限 / 已领取 / 无资格时不发请求，不会重复消耗额度。

## 汇报要点

向用户汇报时给出：签到结果、旅行日志（领了多少 / 派到哪 / 为什么跳过）、成长中心动作与增量、签到活动累计积分、连签天数与下一档还差几天。

注意口径：`total_credits` 是签到活动累计发放积分（只随每日签到递增），**不是可消费余额**，也不包含旅行、成长中心、连签兑换、抽奖所得，汇报时不要写成「积分余额」。

缺失字段说「无数据」，不推测、不虚构。连续奖励 14 天档为推断值，保留「待校准」标注。

## 定时任务

把下面提示词配成每日定时任务（日程按用户习惯，例如每天 09:00）：

@templates/daily-automation-prompt.md

## 参考

- 接口路径、字段与幂等要点：@references/api-endpoints.md
- 授权失败与报错处理：@references/troubleshooting.md
- 内置引擎来源与许可：@references/attribution.md
