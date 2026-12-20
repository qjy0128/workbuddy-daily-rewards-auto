#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 每日积分全自动流程（一条命令跑完）

流程（默认全开，逐步骤容错，单步失败不影响后续步骤）：
  1. 授权       本机登录态 → 网页会话 → 长效令牌，自动降级
  2. 每日签到   POST /v2/billing/meter/daily-checkin（接口幂等，已签则跳过）
  3. 派猫猫旅行 先领后派：已到达先领积分，再派下一趟；达每日上限则跳过派遣
  4. 成长中心   接受未接受任务 → 领取已完成奖励 → 兑换连签奖励 → 用完免费抽奖
  5. 汇总播报   签到活动累计积分、今日得分、连签、本周/本月进度、能量、补登卡、抽奖机会、下一档缺口

安全边界：
  - 只读本机登录态，绝不打印 / 外传 accessToken；
  - 写请求仅限：签到、旅行领取/派遣、成长任务接受/领取、连签兑换、免费抽奖；
  - 任何写操作前先做只读校验，已达上限 / 无资格时绝不发写请求；
  - --dry-run 模式下全部步骤只读，不发任何写请求。

用法：
  python3 daily_rewards.py                 # 执行完整流程
  python3 daily_rewards.py --dry-run       # 只读预览（不发写请求）
  python3 daily_rewards.py --json          # 输出机器可读 JSON
  python3 daily_rewards.py --skip-travel --skip-growth
  python3 daily_rewards.py --no-lottery    # 跳过抽奖（其余写操作照常）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wb_engine as eng  # noqa: E402

# ===== 接口路径（与官方页面实测一致；注意成长中心写入接口不带 /v2 前缀）=====
P_TASKS = "/v2/activity/growth/tasks"
P_PROFILE = "/v2/activity/growth/profile"
P_STREAK = "/activity/growth/streak"
P_ACCEPT = "/activity/growth/tasks/accept"
P_CLAIM = "/activity/growth/tasks/%s/claim"
P_REDEEM = "/activity/growth/redeem"
P_CHANCES = "/activity/growth/lottery/chances"
P_DRAW = "/activity/growth/lottery/draw"
P_ENERGY = "/activity/growth/energy"

# 连签奖励档位（7 / 14 / 28 天）。14 天档为页面 tooltip 之外的推断值，标注待校准。
STREAK_TIERS = [
    {"tier": "7d", "days": 7, "credit": 50, "source": "官方页面"},
    {"tier": "14d", "days": 14, "credit": 100, "source": "脚本推断·待校准"},
    {"tier": "28d", "days": 28, "credit": 150, "source": "官方页面"},
]

CYCLE_STATE_TEXT = {
    "idle": "空闲待派遣",
    "traveling": "旅行中",
    "arrived": "已到达待领取",
}


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Runner:
    def __init__(self, dry_run=False, skip_travel=False, skip_growth=False, no_lottery=False):
        self.dry_run = dry_run
        self.skip_travel = skip_travel
        self.skip_growth = skip_growth
        self.no_lottery = no_lottery
        self.token = None
        self.domain = None
        self.result = {
            "generated_at": _now(),
            "dry_run": dry_run,
            "auth": None,
            "checkin": None,
            "travel": None,
            "growth": None,
            "summary": None,
            "errors": [],
        }

    # ---------- 基础请求 ----------
    def get(self, path):
        """只读 GET，返回 data 或 None（失败不抛异常）。"""
        st, body = eng.api_call(self.domain, self.token, path, method="GET")
        if st != 200 or not isinstance(body, dict) or body.get("code") != 0:
            msg = (body or {}).get("msg") if isinstance(body, dict) else None
            raise RuntimeError("GET %s 失败：HTTP %s %s" % (path, st, msg or ""))
        return body.get("data") or {}

    def post(self, path, payload=None):
        """写入 POST，返回 data；失败抛异常并带服务端 msg。"""
        st, body = eng.api_call(self.domain, self.token, path, method="POST", payload=payload or {})
        body = body if isinstance(body, dict) else {}
        if st != 200 or body.get("code") != 0:
            raise RuntimeError("POST %s 失败：HTTP %s %s" % (path, st, body.get("msg") or ""))
        return body.get("data") or {}

    # ---------- 步骤 1：授权 ----------
    def step_auth(self):
        try:
            token, domain, headers = eng._resolve_auth("auto")
            self.token, self.domain = token, domain
            channel = "本机登录态"
            if headers is not None:
                channel = "网页会话 Cookie"
            self.result["auth"] = {"ok": True, "channel": channel, "domain": domain}
            return True
        except Exception as exc:  # noqa: BLE001
            self.result["auth"] = {"ok": False, "error": str(exc)}
            self.result["errors"].append("授权失败：%s" % exc)
            return False

    # ---------- 步骤 2：签到 ----------
    def step_checkin(self):
        info = {"dry_run": self.dry_run}
        try:
            status = eng.fetch_status(self.domain, self.token)
            info["before"] = {
                "total_credits": status.get("total_credits"),
                "today_checked_in": status.get("today_checked_in"),
            }
            if self.dry_run:
                info.update(action="skipped", message="dry-run：未发起签到写请求",
                            already_checked_in=status.get("today_checked_in"))
            else:
                r = eng.do_checkin(self.domain, self.token)
                info.update(action=r.get("action"), message=r.get("message"))
                if r.get("data"):
                    info["data"] = r["data"]
                if r.get("action") == "failed":
                    self.result["errors"].append("签到失败：%s" % r.get("message"))
            # 签到后复查
            after = eng.fetch_status(self.domain, self.token)
            info["after"] = {
                "total_credits": after.get("total_credits"),
                "today_checked_in": after.get("today_checked_in"),
            }
            self.result["checkin"] = info
            return True
        except Exception as exc:  # noqa: BLE001
            info.update(action="failed", message=str(exc))
            self.result["checkin"] = info
            self.result["errors"].append("签到步骤异常：%s" % exc)
            return False

    # ---------- 步骤 3：派猫猫旅行 ----------
    def step_travel(self):
        info = {"skipped": False, "log": []}
        if self.skip_travel:
            info["skipped"] = True
            info["log"].append("按参数跳过旅行步骤（--skip-travel）")
            self.result["travel"] = info
            return True
        try:
            if self.dry_run:
                raw = eng.fetch_travel(self.token)
                p = eng.parse_travel(raw)
                info.update(
                    action="skipped",
                    state=p.get("state"),
                    state_text=p.get("state_text"),
                    location=p.get("location_name"),
                    remaining=p.get("remaining_text"),
                    reward_credit=p.get("reward_credit"),
                    daily_limit_reached=p.get("daily_limit_reached"),
                )
                info["log"].append("dry-run：仅读取旅行状态，未发起领取 / 派遣写请求")
                if p.get("state") == "arrived":
                    info["log"].append("可领取 %s 分（到达待领取），正式执行时会先领取" % p.get("reward_credit"))
                elif p.get("state") == "traveling":
                    info["log"].append("旅行中，剩余 %s" % (p.get("remaining_text") or "未知"))
                if p.get("daily_limit_reached"):
                    info["log"].append("今日派遣次数已用完，无法派遣")
            else:
                r = eng.travel_auto(self.token, allow_depart=True, allow_claim=True)
                info.update(action="executed", success=r.get("success"), state=r.get("state"))
                info["state_text"] = CYCLE_STATE_TEXT.get(r.get("state"), r.get("state"))
                info["log"] = r.get("log") or []
                try:
                    p2 = eng.parse_travel(eng.fetch_travel(self.token))
                    info["state"] = p2.get("state") or info.get("state")
                    info["state_text"] = p2.get("state_text") or info.get("state_text")
                    info["location"] = p2.get("location_name")
                    info["remaining"] = p2.get("remaining_text")
                    info["reward_credit"] = p2.get("reward_credit")
                    info["daily_limit_reached"] = p2.get("daily_limit_reached")
                except Exception:  # noqa: BLE001
                    pass
                if not r.get("success"):
                    self.result["errors"].append("旅行步骤失败：%s" % "；".join(info["log"]))
            self.result["travel"] = info
            return True
        except Exception as exc:  # noqa: BLE001
            info.setdefault("log", []).append("异常：%s" % exc)
            info["action"] = "failed"
            self.result["travel"] = info
            self.result["errors"].append("旅行步骤异常：%s" % exc)
            return False

    # ---------- 步骤 4：成长中心 ----------
    def step_growth(self):
        """接受任务 → 领取奖励 → 连签兑换 → 免费抽奖。子步骤独立容错。"""
        info = {
            "skipped": False,
            "accepted": [],
            "claimed": [],
            "redeemed": [],
            "lottery": [],
            "tasks_before": None,
            "tasks_after": None,
            "warnings": [],
        }
        if self.skip_growth:
            info["skipped"] = True
            info["note"] = "按参数跳过成长中心步骤（--skip-growth）"
            self.result["growth"] = info
            return True

        self.result["growth"] = info
        try:
            tasks = (self.get(P_TASKS) or {}).get("tasks") or []
            info["tasks_before"] = _task_stats(tasks)
        except Exception as exc:  # noqa: BLE001
            info["warnings"].append("读取任务列表失败：%s" % exc)

        for label, fn in (("接受任务", self._growth_accept),
                          ("领取奖励", self._growth_claim),
                          ("连签兑换", self._growth_redeem),
                          ("免费抽奖", self._growth_lottery)):
            try:
                fn(info)
            except Exception as exc:  # noqa: BLE001
                info["warnings"].append("%s失败：%s" % (label, exc))

        try:
            tasks = (self.get(P_TASKS) or {}).get("tasks") or []
            info["tasks_after"] = _task_stats(tasks)
        except Exception:  # noqa: BLE001
            pass
        return True

    def _growth_accept(self, info):
        tasks = (self.get(P_TASKS) or {}).get("tasks") or []
        pending = [t["task_code"] for t in tasks
                   if t.get("task_code") and t.get("accept_status") == "not_accepted"]
        if not pending:
            return
        if self.dry_run:
            info["accepted"] = [{"task_code": c, "dry_run": True} for c in pending]
            return
        d = self.post(P_ACCEPT, {"task_codes": pending})
        results = d.get("results") or []
        info["accepted"] = [{"task_code": r.get("task_code"),
                             "ok": r.get("success", r.get("ok")),
                             "message": r.get("message")} for r in results]

    def _growth_claim(self, info):
        tasks = (self.get(P_TASKS) or {}).get("tasks") or []
        claimable = []
        for t in tasks:
            code = t.get("task_code")
            if not code or t.get("accept_status") == "claimed":
                continue
            prog = t.get("progress") or {}
            cur, tgt = prog.get("current"), prog.get("target")
            done = t.get("accept_status") == "completed" or (
                cur is not None and tgt is not None and cur >= tgt)
            if done:
                claimable.append(code)
        for code in claimable:
            if self.dry_run:
                info["claimed"].append({"task_code": code, "dry_run": True})
                continue
            try:
                d = self.post(P_CLAIM % code)
                info["claimed"].append({"task_code": code,
                                        "credit": d.get("credit"),
                                        "energy": d.get("energy")})
            except Exception as exc:  # noqa: BLE001
                info["claimed"].append({"task_code": code, "error": str(exc)})

    def _growth_redeem(self, info):
        streak = self.get(P_STREAK) or {}
        info["streak_days"] = (streak.get("streak") or {}).get("days")
        rs = streak.get("redemption_status") or {}
        info["tier_status"] = {t["tier"]: rs.get("tier_%s_status" % t["tier"])
                               for t in STREAK_TIERS}
        for t in STREAK_TIERS:
            if rs.get("tier_%s_status" % t["tier"]) != "available":
                continue
            if self.dry_run:
                info["redeemed"].append({"tier": t["tier"], "dry_run": True})
                continue
            try:
                d = self.post(P_REDEEM, {"tier": t["tier"], "client_token": str(uuid.uuid4())})
                info["redeemed"].append({
                    "tier": t["tier"],
                    "credit": d.get("credit_granted"),
                    "energy": d.get("energy_granted"),
                    "cards": d.get("cards_granted"),
                    "chances": d.get("chances_granted"),
                })
            except Exception as exc:  # noqa: BLE001
                info["redeemed"].append({"tier": t["tier"], "error": str(exc)})

    def _growth_lottery(self, info):
        balance = (self.get(P_CHANCES) or {}).get("balance") or 0
        info["chances"] = balance
        if not balance or self.no_lottery:
            return
        for i in range(int(balance)):
            if self.dry_run:
                info["lottery"].append({"no": i + 1, "dry_run": True})
                continue
            try:
                d = self.post(P_DRAW, {"client_token": str(uuid.uuid4())})
                info["lottery"].append({"no": i + 1, "prize": d.get("prize_name"),
                                        "credit": d.get("credit_amount")})
            except Exception as exc:  # noqa: BLE001
                info["lottery"].append({"no": i + 1, "error": str(exc)})
                break

    # ---------- 步骤 5：汇总 ----------
    def step_summary(self):
        s = {}
        try:
            status = eng.fetch_status(self.domain, self.token)
            s["total_credits"] = status.get("total_credits")
            s["today_checked_in"] = status.get("today_checked_in")
            s["today_credit"] = status.get("today_credit")
            s["daily_credit"] = status.get("daily_credit")
            dates = status.get("checkin_dates") or []
            today = date.today()
            month_dates = [d for d in dates if str(d).startswith(today.strftime("%Y-%m"))]
            s["month_days"] = len(month_dates)
            week = status.get("week_progress") or []
            s["week_done"] = sum(1 for x in week if x is True) if isinstance(week, list) else None
            s["week_total"] = len(week) if isinstance(week, list) else None
            s["activity_end"] = status.get("end_time")
            end_dt = status.get("end_time")
            if end_dt:
                try:
                    s["days_left"] = max(0, (datetime.strptime(end_dt, "%Y-%m-%d %H:%M:%S").date() - today).days)
                except Exception:  # noqa: BLE001
                    s["days_left"] = None
        except Exception as exc:  # noqa: BLE001
            self.result["errors"].append("汇总（签到状态）异常：%s" % exc)

        try:
            streak = self.get(P_STREAK) or {}
            days = (streak.get("streak") or {}).get("days")
            s["streak_days_official"] = days
            s["makeup_cards"] = (streak.get("makeup_cards") or {}).get("balance")
            rs = streak.get("redemption_status") or {}
            s["tier_status"] = {t["tier"]: rs.get("tier_%s_status" % t["tier"]) for t in STREAK_TIERS}
            if isinstance(days, int):
                nxt = next((t for t in STREAK_TIERS if t["days"] > days), None)
                s["next_tier"] = (
                    {"days": nxt["days"], "credit": nxt["credit"],
                     "gap": nxt["days"] - days, "source": nxt["source"]}
                    if nxt else None)
        except Exception as exc:  # noqa: BLE001
            self.result["errors"].append("汇总（连签）异常：%s" % exc)

        try:
            s["energy"] = (self.get(P_ENERGY) or {}).get("balance")
            s["lottery_chances"] = (self.get(P_CHANCES) or {}).get("balance")
            profile = self.get(P_PROFILE) or {}
            s["level"] = profile.get("level")
            s["level_name"] = profile.get("level_name")
            tasks = (self.get(P_TASKS) or {}).get("tasks") or []
            s["tasks"] = _task_stats(tasks)
        except Exception as exc:  # noqa: BLE001
            self.result["errors"].append("汇总（成长）异常：%s" % exc)

        try:
            p = eng.parse_travel(eng.fetch_travel(self.token))
            s["travel_state"] = p.get("state_text")
            s["travel_location"] = p.get("location_name")
            s["travel_remaining"] = p.get("remaining_text")
            s["travel_daily_limit_reached"] = p.get("daily_limit_reached")
        except Exception:  # noqa: BLE001
            pass

        self.result["summary"] = s
        return True

    def run(self):
        ok = self.step_auth()
        if not ok:
            self.result["summary"] = None
            return self.result
        self.step_checkin()
        self.step_travel()
        self.step_growth()
        self.step_summary()
        return self.result


def _task_stats(tasks):
    total = len(tasks)
    claimed = sum(1 for t in tasks if t.get("accept_status") == "claimed")
    pending = sum(1 for t in tasks if t.get("accept_status") == "not_accepted")
    return {"total": total, "claimed": claimed, "not_accepted": pending}


def render_text(r):
    L = []
    L.append("== WorkBuddy 每日积分全自动流程 %s%s ==" % (
        r["generated_at"], "（dry-run 只读预览）" if r["dry_run"] else ""))
    a = r.get("auth") or {}
    if not a.get("ok"):
        L.append("授权：失败 ✗ %s" % a.get("error"))
        L.append("")
        L.append("请先登录 WorkBuddy 客户端后再执行；若仍失败，参考 references/troubleshooting.md。")
        return "\n".join(L)
    L.append("授权：成功（%s）" % a.get("channel"))

    c = r.get("checkin") or {}
    L.append("")
    L.append("1) 每日签到")
    L.append("   结果：%s — %s" % (c.get("action"), c.get("message")))
    b, af = c.get("before") or {}, c.get("after") or {}
    if b.get("total_credits") is not None or af.get("total_credits") is not None:
        L.append("   签到活动累计积分：%s → %s" % (b.get("total_credits"), af.get("total_credits")))

    t = r.get("travel") or {}
    L.append("")
    L.append("2) 派猫猫旅行（先领后派）")
    for line in (t.get("log") or []):
        L.append("   · %s" % line)
    if t.get("state_text") or t.get("state"):
        L.append("   状态：%s%s" % (
            t.get("state_text") or t.get("state"),
            (" · " + t["location"]) if t.get("location") else ""))
    if t.get("remaining"):
        L.append("   剩余：%s" % t["remaining"])

    g = r.get("growth") or {}
    L.append("")
    L.append("3) 成长中心")
    if g.get("skipped"):
        L.append("   · %s" % g.get("note"))
    else:
        tb, ta = g.get("tasks_before") or {}, g.get("tasks_after") or {}
        L.append("   · 任务：已领取 %s/%s → %s/%s" % (
            tb.get("claimed"), tb.get("total"), ta.get("claimed"), ta.get("total")))
        L.append("   · 接受任务：%s" % (_fmt_list(g.get("accepted"), "task_code") or "无待接受"))
        cl = g.get("claimed") or []
        if cl:
            desc = []
            for x in cl:
                if x.get("dry_run"):
                    desc.append("%s（dry-run）" % x.get("task_code"))
                elif x.get("error"):
                    desc.append("%s（失败：%s）" % (x.get("task_code"), x.get("error")))
                else:
                    desc.append("%s（+%s 积分 +%s 能量）" % (
                        x.get("task_code"), x.get("credit"), x.get("energy")))
            L.append("   · 领取奖励：%s" % "；".join(desc))
        else:
            L.append("   · 领取奖励：无可领取")
        L.append("   · 连签：%s 天；档位 %s" % (g.get("streak_days"), _fmt_tiers(g.get("tier_status"))))
        if g.get("redeemed"):
            rd = []
            for x in g.get("redeemed"):
                if x.get("dry_run"):
                    rd.append("%s（dry-run）" % x.get("tier"))
                elif x.get("error"):
                    rd.append("%s（失败：%s）" % (x.get("tier"), x.get("error")))
                else:
                    rd.append("%s（+%s 积分 +%s 能量 +%s 补登卡 +%s 抽奖）" % (
                        x.get("tier"), x.get("credit"), x.get("energy"), x.get("cards"), x.get("chances")))
            L.append("   · 连签兑换：%s" % "；".join(rd))
        for w in (g.get("warnings") or []):
            L.append("   · 注意：%s" % w)
        if g.get("chances") is not None:
            if g.get("lottery"):
                lt = ["%s:%s(+%s)" % (x.get("no"), x.get("prize") or x.get("error"), x.get("credit"))
                      for x in g["lottery"]]
                L.append("   · 抽奖：%s" % "；".join(lt))
            else:
                L.append("   · 抽奖：机会 %s 次%s" % (
                    g.get("chances"), "（--no-lottery 已跳过）" if r["dry_run"] is False and g.get("chances") else ""))

    s = r.get("summary") or {}
    L.append("")
    L.append("4) 汇总")
    if s:
        # total_credits 来自签到活动状态接口，是签到活动累计发放的积分口径，
        # 只随每日签到递增，不含旅行/成长中心/连签兑换/抽奖所得，也不是可消费余额。
        L.append("   签到活动累计积分：%s（今日 %s）" % (s.get("total_credits"), s.get("today_credit")))
        L.append("   连签：%s 天；补登卡 %s 张；能量 %s" % (
            s.get("streak_days_official"), s.get("makeup_cards"), s.get("energy")))
        nxt = s.get("next_tier")
        if nxt:
            L.append("   下一档：%s 天（还差 %s 天，+%s 积分，%s）" % (
                nxt["days"], nxt["gap"], nxt["credit"], nxt["source"]))
        L.append("   本周：%s/%s 天；本月已记录 %s 天" % (
            s.get("week_done"), s.get("week_total"), s.get("month_days")))
        if s.get("days_left") is not None:
            L.append("   活动剩余：%s 天（截止 %s）" % (s.get("days_left"), s.get("activity_end")))
        lvl = s.get("level")
        lvl_name = s.get("level_name")
        L.append("   成长等级：%s%s；抽奖机会 %s" % (
            lvl if lvl is not None else "未知",
            ("（%s）" % lvl_name) if lvl_name else "",
            s.get("lottery_chances")))
        if s.get("travel_state"):
            L.append("   旅行：%s%s%s" % (
                s.get("travel_state"),
                (" · " + s["travel_location"]) if s.get("travel_location") else "",
                (" · 剩余 " + s["travel_remaining"]) if s.get("travel_remaining") else ""))
    else:
        L.append("   （无数据）")

    if r.get("errors"):
        L.append("")
        L.append("注意事项：")
        for e in r["errors"]:
            L.append("   ! %s" % e)
    return "\n".join(L)


def _fmt_list(items, key):
    if not items:
        return None
    return "、".join(str(x.get(key)) for x in items)


def _fmt_tiers(status):
    if not status:
        return "未知"
    text = {"claimed": "已领", "available": "可领", "locked": "未达成", None: "未知"}
    return " ".join("%s=%s" % (k, text.get(v, v)) for k, v in status.items())


def main(argv=None):
    ap = argparse.ArgumentParser(description="WorkBuddy 每日积分全自动流程")
    ap.add_argument("--dry-run", action="store_true", help="只读预览，不发任何写请求")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--skip-travel", action="store_true", help="跳过派猫猫旅行步骤")
    ap.add_argument("--skip-growth", action="store_true", help="跳过成长中心步骤")
    ap.add_argument("--no-lottery", action="store_true", help="跳过抽奖（其余写操作照常）")
    args = ap.parse_args(argv)

    runner = Runner(dry_run=args.dry_run, skip_travel=args.skip_travel,
                    skip_growth=args.skip_growth, no_lottery=args.no_lottery)
    result = runner.run()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render_text(result))
    if not (result.get("auth") or {}).get("ok"):
        return 2
    return 1 if result.get("errors") else 0


if __name__ == "__main__":
    sys.exit(main())
