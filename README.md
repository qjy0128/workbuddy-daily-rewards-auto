# WorkBuddy 每日积分 Auto

一条命令跑完 WorkBuddy「Buddy 加油站 + 派猫猫旅行 + 成长中心」的全部每日动作：自动签到、旅行先领后派、接受成长任务并领奖、连签档位兑换、用完免费抽奖，最后输出签到活动累计积分与连签汇总。

零参数、可重复执行、所有写操作先查后写，适合挂成每日定时任务，也适合直接对 AI 助手说「把今天的积分全领了」。

## 功能

- **授权**：本机登录态 → 网页会话 → 长效令牌，自动降级，不打印任何凭据
- **多通道调度**：`auto_checkin.py` 对三条通道做只读校验后锁定可用通道执行签到与旅行，通道 C 支持一次性启用与自动续期
- **每日签到**：先读状态，已签到则跳过（幂等）
- **派猫猫旅行**：已到达的奖励先领取，再派下一趟；每日次数用尽时绝不派遣
- **成长中心**：接受未接受任务 → 领取达标奖励 → 兑换可领连签档位 → 用完免费抽奖，四步独立容错
- **汇总**：签到活动累计积分、今日得分、连签天数、补登卡、能量、本周/本月进度、活动剩余、成长等级、下一档缺口、旅行状态

> **字段口径**：汇总里的「签到活动累计积分」取自签到状态接口的 `total_credits`，只统计签到活动发放的积分（每日签到 +100），不包含旅行、成长中心任务、连签兑换、抽奖所得，也不是可消费余额。脚本当前没有可消费余额的数据源，请勿把该字段当作账户余额使用。

## 安装

将本目录复制到 WorkBuddy 的用户级 skills 目录：

```bash
# macOS / Linux
cp -R workbuddy-daily-rewards-auto ~/.workbuddy/skills/

# Windows（PowerShell）
Copy-Item -Recurse workbuddy-daily-rewards-auto "$env:USERPROFILE\.workbuddy\skills\"
```

## 使用

```bash
python3 ~/.workbuddy/skills/workbuddy-daily-rewards-auto/scripts/daily_rewards.py
```

零参数即完整流程：授权 → 签到 → 旅行（先领后派）→ 成长中心 → 汇总。

### 参数

| 参数 | 说明 |
|---|---|
| `--dry-run` | 只读预览，不发任何写请求 |
| `--json` | 输出机器可读 JSON |
| `--skip-travel` | 跳过派猫猫旅行步骤 |
| `--skip-growth` | 跳过成长中心步骤 |
| `--no-lottery` | 跳过抽奖（其余写操作照常） |

### 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 正常完成 |
| `1` | 有步骤报错（汇总照常输出） |
| `2` | 授权失败 |

## 三通道统一调度（auto_checkin.py）

`daily_rewards.py` 默认走 `wb_engine` 的 A→B→C 自动选路；需要单独使用「签到 + 派猫猫旅行」、查看通道状态或启用长效令牌通道时，用 `scripts/auto_checkin.py`：

```bash
python3 ~/.workbuddy/skills/workbuddy-daily-rewards-auto/scripts/auto_checkin.py --probe
```

| 通道 | 来源 | 特点 |
|---|---|---|
| A 本机登录态 | 客户端登录态文件 | 零配置，需客户端已登录；登录态过期会降级到下一通道 |
| B 网页会话 | 一次网页授权写入的凭据 | 适合本机登录态无法解密的环境 |
| C 长效令牌 | `~/.workbuddy/checkin-rt.json` 中的 refresh token | 自动刷新并回写轮换后的令牌，客户端不常开也能运行；**默认不启用** |

调度规则：按 A → B → C 依次做**只读校验**，首个通过的通道被锁定执行；一旦锁定，后续写操作失败不会切换通道重放（避免重复写请求）。全程先查后写，`--check` / `--dry-run` / `--probe` 不发任何写请求。

| 命令 | 说明 |
|---|---|
| `auto_checkin.py` | A→B→C 自动选择，签到 + 旅行（先领后派） |
| `auto_checkin.py --dry-run` / `--check` | 只读预览 / 只查询签到状态 |
| `auto_checkin.py --no-travel` | 只签到，跳过旅行 |
| `auto_checkin.py --channel A\|B\|C` | 指定通道（不降级） |
| `auto_checkin.py --probe` | 只读探测三条通道是否就绪（不联网） |
| `auto_checkin.py --json` | 输出 JSON |
| `auto_checkin.py --enable-rt` | 一次性启用通道 C：从本机登录态导出 refresh token 并保存 |
| `auto_checkin.py --setup-rt-file <文件>` / `--setup-rt '<令牌>'` | 用已有令牌启用通道 C |
| `auto_checkin.py --disable-rt` | 清除已保存的长效令牌（置空） |

> **启用通道 C 的取舍**：refresh token 等同账号钥匙，启用后会保存在本机 `~/.workbuddy/checkin-rt.json`（POSIX 0600）。是否启用由你决定；不启用时 A/B 调度不受影响。如需撤销，运行 `--disable-rt`（置空文件），或重新登录客户端使旧令牌失效。

## 定时任务

把 `templates/daily-automation-prompt.md` 里的提示词配置成 WorkBuddy 每日定时任务（日程按个人习惯，如每天 09:00），即可每天自动领取并播报结果。

## 目录结构

```
workbuddy-daily-rewards-auto/
├── SKILL.md                      # 技能说明（WorkBuddy Skill 入口）
├── _skillhub_meta.json           # 技能元数据
├── scripts/
│   ├── daily_rewards.py          # 主流程：签到 / 旅行 / 成长中心 / 汇总
│   ├── auto_checkin.py           # 三通道统一调度（A→B→C 降级、探测、启用通道 C）
│   ├── wb_engine.py              # 内置引擎：授权、接口调用、签到与旅行逻辑
│   ├── web_auth.py               # 网页会话授权通道
│   └── rt_auth.py                # 长效令牌续期通道
├── references/
│   ├── api-endpoints.md          # 接口路径、字段与幂等要点
│   ├── troubleshooting.md        # 授权与报错排查
│   └── attribution.md            # 内置引擎来源与许可
└── templates/
    └── daily-automation-prompt.md # 每日定时任务提示词模板
```

## 安全边界

- 只读取本机 WorkBuddy 登录态，不写入、不上传，任何输出都不打印 accessToken、Cookie 或 refresh token
- 所有网络请求仅发往 WorkBuddy 官方域名
- 写请求仅限签到、旅行领取/派遣、成长任务接受/领取、连签兑换、免费抽奖六类接口，且均先查后写
- `--dry-run` 模式下全部步骤只读，不发任何写请求
- 通道 C 默认不启用；启用后 refresh token 仅保存在本机 `~/.workbuddy/checkin-rt.json`（0600），任何输出都不含令牌明文

## 致谢与许可

内置引擎（`wb_engine.py`、`web_auth.py`、`rt_auth.py`）改编自开源技能 **totorosir-workbuddy-score**（作者 totorosir，MIT-0 许可），详见 [references/attribution.md](references/attribution.md)。

本项目以 [MIT-0](LICENSE) 许可分发。

> 免责声明：本项目为非官方社区工具，与 WorkBuddy 官方无关。接口可能随客户端版本变化而失效，使用前请自行评估风险并遵守相关服务条款。
