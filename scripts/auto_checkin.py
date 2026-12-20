#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 签到多通道统一调度（A 本机登录态 / B 网页会话 / C 长效令牌）

职责：按 A → B → C 顺序对三条授权通道做只读校验，选出第一个可用的通道，
再锁定它完成每日签到与派猫猫旅行（先领后派）。任一通道只读校验通过即锁定，
后续写操作失败不会切换到其他通道重放，避免重复写请求。

通道：
  A 本机登录态  wb_engine：读取客户端登录态文件（零配置，需客户端已登录）
  B 网页会话    web_auth：一次性网页授权写入的会话凭据
  C 长效令牌    rt_auth：refresh token 自动续期，客户端不常开也能运行。
                默认不启用；需显式 --enable-rt / --setup-rt-file / --setup-rt
                一次性配置后才参与调度（是否启用由用户自行权衡）。

安全约定：
  - 所有通道先只读校验再写；--check / --dry-run / --probe 绝不发写请求；
  - 任何输出都不包含 accessToken / Cookie / refresh token 明文；
  - 通道 C 的 refresh token 仅保存在本机 ~/.workbuddy/checkin-rt.json（0600），
    等同账号钥匙，请勿分享；--disable-rt 可随时置空清除。

用法：
  python3 auto_checkin.py                      # A→B→C 自动选择，签到 + 旅行
  python3 auto_checkin.py --dry-run            # 只读预览（不签到、不领、不派）
  python3 auto_checkin.py --check              # 只读：查询签到状态
  python3 auto_checkin.py --no-travel          # 只签到，跳过派猫猫旅行
  python3 auto_checkin.py --channel B          # 指定通道（不降级）
  python3 auto_checkin.py --probe              # 只读探测三条通道就绪情况
  python3 auto_checkin.py --enable-rt          # 一次性启用通道 C（导出并保存令牌）
  python3 auto_checkin.py --setup-rt-file F    # 用已有令牌文件启用通道 C
  python3 auto_checkin.py --setup-rt '<令牌>'  # 直接录入长效令牌
  python3 auto_checkin.py --disable-rt         # 清除已保存的长效令牌（置空）
  python3 auto_checkin.py --json               # 输出机器可读 JSON
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

VERSION = "1.0.3"

try:
    import wb_engine as eng
except Exception:  # noqa: BLE001
    eng = None
try:
    import web_auth as wa
except Exception:  # noqa: BLE001
    wa = None
try:
    import rt_auth as rt
except Exception:  # noqa: BLE001
    rt = None

CHANNEL_NAMES = {"A": "本机登录态", "B": "网页会话", "C": "长效令牌"}
CHANNEL_ORDER = ["A", "B", "C"]


class ChannelUnavailable(Exception):
    """通道缺少凭据或只读校验未通过（尚未发生任何写请求，可安全降级）。"""


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _short(text, limit=160):
    text = str(text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _state_text(state):
    if eng is not None and isinstance(getattr(eng, "TRAVEL_STATE_TEXT", None), dict):
        return eng.TRAVEL_STATE_TEXT.get(state, state)
    return state


# ----------------------------------------------------------------------------
# 结果结构
# ----------------------------------------------------------------------------
def _base_result(read_only, travel_on, channel_requested):
    return {
        "version": VERSION,
        "generated_at": _now(),
        "read_only": read_only,
        "travel_on": travel_on,
        "channel_requested": channel_requested,
        "channel": None,
        "channel_name": None,
        "attempts": [],
        "status": "unknown",
        "action": None,
        "msg": "",
        "points": None,
        "total_credits": None,
        "today_checked_in": None,
        "streak_days": None,
        "travel": None,
        "detail": {},
        "warnings": [],
    }


def _fill_travel(out, parsed):
    """把 wb_engine.parse_travel 的规整结果写入统一旅行结构。"""
    out["state"] = parsed.get("state")
    out["state_text"] = parsed.get("state_text") or _state_text(parsed.get("state"))
    out["location"] = parsed.get("location_name")
    out["remaining"] = parsed.get("remaining_text")
    out["reward_credit"] = parsed.get("reward_credit")
    out["daily_limit_reached"] = parsed.get("daily_limit_reached")


def _fill_travel_from_status_data(out, data):
    if eng is not None:
        _fill_travel(out, eng.parse_travel({"status": data}))
        return
    out["state"] = data.get("state")
    out["state_text"] = _state_text(data.get("state"))
    loc = data.get("location")
    out["location"] = loc.get("name") if isinstance(loc, dict) else None
    out["reward_credit"] = data.get("reward_credit")
    out["daily_limit_reached"] = data.get("daily_limit_reached")


def _travel_log_from_tv(tv):
    """把 web_auth / rt_auth 的旅行动作回执转为可读日志。"""
    log = []
    if tv.get("available") is False:
        log.append(tv.get("note") or "旅行接口不可用，已跳过")
        return log
    claim = tv.get("claim")
    if isinstance(claim, dict):
        if claim.get("http") == 200 and claim.get("code") == 0:
            log.append("已领取已到达旅行的奖励积分")
        else:
            log.append("领取旅行奖励失败（HTTP %s code=%s）"
                       % (claim.get("http"), claim.get("code")))
    depart = tv.get("depart")
    if isinstance(depart, dict):
        if depart.get("http") == 200 and depart.get("code") == 0:
            log.append("已派出 Buddy 出发旅行")
        else:
            log.append("派遣 Buddy 失败（HTTP %s code=%s）"
                       % (depart.get("http"), depart.get("code")))
    if tv.get("note"):
        log.append(tv["note"])
    return log


# ----------------------------------------------------------------------------
# 通道 A：本机登录态
# ----------------------------------------------------------------------------
def _validate_a():
    if eng is None:
        raise ChannelUnavailable("wb_engine.py 缺失")
    try:
        token, domain, _headers = eng._resolve_auth("local")
    except Exception as exc:  # noqa: BLE001
        raise ChannelUnavailable("本机登录态不可用：%s" % _short(exc))
    if not token:
        raise ChannelUnavailable("本机登录态未提供接口令牌")
    try:
        st, body = eng.api_call(domain, token, eng.CHECKIN_STATUS_PATH)
    except Exception as exc:  # noqa: BLE001
        raise ChannelUnavailable("状态接口只读校验异常：%s" % _short(exc))
    body = body if isinstance(body, dict) else {}
    if st != 200 or body.get("code") != 0:
        raise ChannelUnavailable("状态接口只读校验未通过（HTTP %s %s）" % (
            st, _short(body.get("msg") or "", 80)))
    return {"token": token, "domain": domain, "data": body.get("data") or {}}


def _travel_a(token, read_only, travel_on, location_id):
    if not travel_on:
        return {"skipped": True, "log": ["按参数跳过旅行步骤（--no-travel）"]}
    out = {"skipped": False, "log": []}
    if read_only:
        out["log"].append("只读模式：未发起领取 / 派遣写请求")
        try:
            parsed = eng.parse_travel(eng.fetch_travel(token))
        except Exception as exc:  # noqa: BLE001
            out["log"].append("查询旅行状态异常：%s" % _short(exc))
            return out
        state = parsed.get("state")
        if state == "arrived":
            out["log"].append("已到达待领取（%s 分），正式运行会先领取" % parsed.get("reward_credit"))
        elif state == "traveling":
            out["log"].append("旅行中，剩余 %s" % (parsed.get("remaining_text") or "未知"))
        if parsed.get("daily_limit_reached"):
            out["log"].append("今日派遣次数已用完，无法派遣")
        _fill_travel(out, parsed)
        return out

    try:
        r = eng.travel_auto(token, location_id=location_id)
    except Exception as exc:  # noqa: BLE001
        out["log"].append("旅行步骤异常：%s" % _short(exc))
        out["failed"] = True
        return out
    out["log"].extend(r.get("log") or [])
    if not r.get("success"):
        out["log"].append("旅行步骤失败，已跳过")
        out["failed"] = True
    try:
        _fill_travel(out, eng.parse_travel(eng.fetch_travel(token)))
    except Exception:  # noqa: BLE001
        pass
    return out


def _execute_a(ctx, read_only, travel_on, location_id):
    token, domain, data = ctx["token"], ctx["domain"], ctx["data"]
    res = {
        "status": "ok", "action": None, "msg": "", "points": None,
        "total_credits": data.get("total_credits"),
        "today_checked_in": data.get("today_checked_in"),
        "streak_days": data.get("streak_days"),
        "detail": {"domain": domain},
        "warnings": [],
    }
    if read_only:
        res.update(action="check", msg="凭据有效。连续签到 %s 天，今日已签: %s，签到活动累计积分: %s" % (
            data.get("streak_days", "?"),
            "是" if data.get("today_checked_in") else "否",
            res["total_credits"] if res["total_credits"] is not None else "?"))
    elif data.get("today_checked_in"):
        res.update(action="skip_already_signed", msg="今日已签到，安全跳过（+0）。")
    else:
        r = eng.do_checkin(domain, token)
        if r.get("action") == "checked_in":
            payload = r.get("data") if isinstance(r.get("data"), dict) else {}
            res.update(status="ok", action="clicked",
                       msg=r.get("message") or "签到成功",
                       points=payload.get("credit"))
        elif r.get("action") == "skipped":
            res.update(status="ok", action="skip_already_signed",
                       msg=r.get("message") or "今日已签到，安全跳过（+0）。")
        else:
            res.update(status="error", action="checkin_failed",
                       msg=r.get("message") or "签到失败")

    if res["status"] == "ok":
        if not read_only:
            try:
                after = eng.fetch_status(domain, token)
                res["total_credits"] = after.get("total_credits", res["total_credits"])
                res["today_checked_in"] = after.get("today_checked_in", res["today_checked_in"])
            except Exception as exc:  # noqa: BLE001
                res["warnings"].append("签到后复查状态失败：%s" % _short(exc))
        res["travel"] = _travel_a(token, read_only, travel_on, location_id)
    else:
        res["travel"] = {"skipped": True, "log": ["签到失败，跳过旅行步骤"]}
    return res


# ----------------------------------------------------------------------------
# 通道 B：网页会话
# ----------------------------------------------------------------------------
def _validate_b():
    if wa is None:
        raise ChannelUnavailable("web_auth.py 缺失")
    cred = wa.read_cred()
    if not cred:
        raise ChannelUnavailable("未配置网页授权凭据（可用 web_auth.py --snippet 查看授权方式）")
    st, body, used = wa.query_status(cred)
    body = body if isinstance(body, dict) else {}
    if st != 200 or body.get("code") != 0:
        raise ChannelUnavailable("网页凭据只读校验未通过（HTTP %s %s）" % (
            st, _short(body.get("msg") or "", 80)))
    return {"cred": cred, "data": body.get("data") or {}, "domain": used}


def _travel_b_readonly(cred, travel_on):
    if not travel_on:
        return {"skipped": True, "log": ["按参数跳过旅行步骤（--no-travel）"]}
    out = {"skipped": False, "log": ["只读模式：未发起领取 / 派遣写请求"]}
    st, body = wa.get(wa.TRAVEL_STATUS_PATH, cred, wa.TRAVEL_DOMAIN_DEFAULT)
    body = body if isinstance(body, dict) else {}
    if st != 200 or body.get("code") != 0:
        out["log"].append("查询旅行状态失败（HTTP %s）" % st)
        return out
    data = body.get("data") or {}
    state = data.get("state")
    if state == "arrived":
        out["log"].append("已到达待领取（%s 分），正式运行会先领取" % data.get("reward_credit"))
    elif state == "traveling":
        out["log"].append("旅行中，到达后下次运行自动补领")
    if data.get("daily_limit_reached"):
        out["log"].append("今日派遣次数已用完，无法派遣")
    _fill_travel_from_status_data(out, data)
    return out


def _travel_b_after(cred, tv, travel_on):
    if not travel_on:
        return {"skipped": True, "log": ["按参数跳过旅行步骤（--no-travel）"]}
    if not isinstance(tv, dict):
        return {"skipped": True, "log": ["旅行步骤未返回结果"]}
    out = {"skipped": False, "log": _travel_log_from_tv(tv),
           "available": tv.get("available")}
    try:
        st, body = wa.get(wa.TRAVEL_STATUS_PATH, cred, wa.TRAVEL_DOMAIN_DEFAULT)
        body = body if isinstance(body, dict) else {}
        if st == 200 and body.get("code") == 0:
            _fill_travel_from_status_data(out, body.get("data") or {})
        else:
            out["state"] = tv.get("state")
            out["state_text"] = _state_text(tv.get("state"))
    except Exception:  # noqa: BLE001
        out["state"] = tv.get("state")
        out["state_text"] = _state_text(tv.get("state"))
    return out


def _execute_b(ctx, read_only, travel_on, location_id):
    cred, data, used = ctx["cred"], ctx["data"], ctx["domain"]
    if read_only:
        res = {
            "status": "ok", "action": "check",
            "msg": "凭据有效。连续签到 %s 天，今日已签: %s，签到活动累计积分: %s" % (
                data.get("streak_days", "?"),
                "是" if data.get("today_checked_in") else "否",
                data.get("total_credits") if data.get("total_credits") is not None else "?"),
            "points": None, "total_credits": data.get("total_credits"),
            "today_checked_in": data.get("today_checked_in"),
            "streak_days": data.get("streak_days"),
            "detail": {"domain": used}, "warnings": [],
        }
        res["travel"] = _travel_b_readonly(cred, travel_on)
        return res

    r = wa.checkin(travel_on=travel_on, location=location_id,
                   notify=False, check_only=False)
    detail = r.get("detail") or {}
    res = {
        "status": r.get("status"), "action": r.get("action"),
        "msg": r.get("msg", ""), "points": r.get("points"),
        "total_credits": r.get("total_credits"),
        "today_checked_in": detail.get("query", {}).get("data", {}).get("today_checked_in")
        if isinstance(detail.get("query"), dict) else None,
        "streak_days": detail.get("streak_days"),
        "detail": {"domain": detail.get("domain") or used},
        "warnings": [],
    }
    res["travel"] = _travel_b_after(cred, r.get("travel"), travel_on)
    return res


# ----------------------------------------------------------------------------
# 通道 C：长效令牌（自动续期）
# ----------------------------------------------------------------------------
def _validate_c():
    if rt is None:
        raise ChannelUnavailable("rt_auth.py 缺失")
    if not rt.read_rt():
        raise ChannelUnavailable("未配置长效令牌（可用 --enable-rt 一次性启用）")
    return {}


def _travel_c_after(r, read_only, travel_on):
    if not travel_on:
        return {"skipped": True, "log": ["按参数跳过旅行步骤（--no-travel）"]}
    tv = r.get("travel")
    if not isinstance(tv, dict):
        return {"skipped": True, "log": ["旅行步骤未返回结果"]}
    out = {"skipped": False, "log": [], "available": tv.get("available")}
    if read_only:
        out["log"].append("只读模式：未发起领取 / 派遣写请求")
    out["log"].extend(_travel_log_from_tv(tv))
    out["state"] = tv.get("state")
    out["state_text"] = _state_text(tv.get("state"))
    out["location"] = tv.get("location")
    return out


def _execute_c(ctx, read_only, travel_on, location_id):
    if read_only:
        r = rt.run_rt(check_only=True, do_checkin=True,
                      travel_mode=("readonly" if travel_on else "off"))
    else:
        r = rt.run_rt(check_only=False, do_checkin=True,
                      travel_mode=("auto" if travel_on else "off"),
                      location_id=location_id)
    detail = r.get("detail") or {}
    # 刷新成功会写入 rt_rotated；没有它说明尚未进入业务接口，可安全降级
    if r.get("status") != "ok" and "rt_rotated" not in detail:
        raise ChannelUnavailable(r.get("msg") or "长效令牌刷新失败")
    res = {
        "status": r.get("status"), "action": r.get("action"),
        "msg": r.get("msg", ""), "points": r.get("points"),
        "total_credits": r.get("total_credits"),
        "today_checked_in": None,
        "streak_days": detail.get("streak_days"),
        "detail": {"rt_rotated": bool(detail.get("rt_rotated")),
                   "domain": detail.get("domain")},
        "warnings": [],
    }
    res["travel"] = _travel_c_after(r, read_only, travel_on)
    return res


ADAPTERS = {
    "A": (_validate_a, _execute_a),
    "B": (_validate_b, _execute_b),
    "C": (_validate_c, _execute_c),
}


# ----------------------------------------------------------------------------
# 调度
# ----------------------------------------------------------------------------
def run_dispatch(channels, read_only, travel_on, location_id):
    requested = "auto" if list(channels) == CHANNEL_ORDER else channels[0]
    res = _base_result(read_only, travel_on, requested)

    chosen = None
    for ch in channels:
        validate, execute = ADAPTERS[ch]
        try:
            ctx = validate()
            out = execute(ctx, read_only, travel_on, location_id)
        except ChannelUnavailable as exc:
            res["attempts"].append({"channel": ch, "ok": False, "reason": str(exc)})
            continue
        except Exception as exc:  # noqa: BLE001
            # 执行阶段异常：不再降级，避免在另一通道重放可能的写请求
            res["attempts"].append({"channel": ch, "ok": False,
                                    "reason": "执行异常：%s" % _short(exc)})
            res["channel"] = ch
            res["channel_name"] = CHANNEL_NAMES.get(ch)
            res.update(status="error", action="failed",
                       msg="通道 %s 执行异常：%s" % (ch, _short(exc)))
            return res
        res["attempts"].append({"channel": ch, "ok": True})
        chosen = ch
        for key in ("status", "action", "msg", "points", "total_credits",
                    "today_checked_in", "streak_days", "travel"):
            res[key] = out.get(key)
        res["detail"] = out.get("detail") or {}
        res["warnings"].extend(out.get("warnings") or [])
        break

    if chosen is None:
        reasons = "；".join("%s %s" % (a["channel"], a["reason"])
                           for a in res["attempts"])
        if len(channels) == 1:
            msg = "指定通道 %s 不可用：%s" % (channels[0], res["attempts"][0]["reason"])
        else:
            msg = "三条授权通道均不可用（%s）" % reasons
        res.update(status="need_setup", action="need_channel_setup", msg=msg)
        return res

    res["channel"] = chosen
    res["channel_name"] = CHANNEL_NAMES.get(chosen)
    return res


# ----------------------------------------------------------------------------
# 只读探测 / 通道 C 一次性配置
# ----------------------------------------------------------------------------
def probe_channels():
    rep = {
        "version": VERSION,
        "generated_at": _now(),
        "channels": {},
        "recommended": None,
        "note": "只读探测：仅检查本机凭据是否就绪，不联网、不发写请求；通道 C 不在此刷新令牌。",
    }

    # A：本机登录态（本地读取并尝试解密，不打印任何凭据）
    if eng is None:
        a = {"ready": False, "reason": "wb_engine.py 缺失"}
    else:
        paths = eng.login_state_candidates()
        if not paths:
            a = {"ready": False, "reason": "未找到本机登录态文件"}
        else:
            a = {"ready": False, "reason": "本机登录态无法读取"}
            for p in paths:
                try:
                    eng.load_credentials(p)
                    a = {"ready": True, "candidates": len(paths)}
                    break
                except Exception as exc:  # noqa: BLE001
                    a = {"ready": False, "reason": _short(exc, 120)}
    rep["channels"]["A"] = a

    # B：网页会话凭据（仅检查本地文件，不联网校验）
    if wa is None:
        b = {"ready": False, "reason": "web_auth.py 缺失"}
    else:
        try:
            cred = wa.read_cred()
            if cred:
                b = {"ready": True, "mode": cred.get("mode"),
                     "domain": cred.get("checkin_domain") or cred.get("domain")}
            else:
                b = {"ready": False, "reason": "未配置网页授权凭据"}
        except Exception as exc:  # noqa: BLE001
            b = {"ready": False, "reason": _short(exc, 120)}
    rep["channels"]["B"] = b

    # C：长效令牌（仅检查是否已保存，不刷新、不输出明文）
    if rt is None:
        c = {"ready": False, "reason": "rt_auth.py 缺失"}
    else:
        try:
            info = rt.rt_info()
            if info.get("configured"):
                c = {"ready": True, "source": info.get("source"),
                     "saved_at": info.get("saved_at"),
                     "token_masked": info.get("token_masked")}
            else:
                c = {"ready": False, "reason": "未配置长效令牌（可用 --enable-rt 启用）"}
        except Exception as exc:  # noqa: BLE001
            c = {"ready": False, "reason": _short(exc, 120)}
    rep["channels"]["C"] = c

    rep["recommended"] = next(
        (ch for ch in CHANNEL_ORDER if rep["channels"][ch].get("ready")),
        "need_setup")
    return rep


def cmd_enable_rt():
    if rt is None:
        sys.stderr.write("rt_auth.py 缺失，无法启用通道 C。\n")
        return 1
    return rt.export_rt(save=True)


def cmd_setup_rt_file(path):
    if rt is None:
        sys.stderr.write("rt_auth.py 缺失，无法配置通道 C。\n")
        return 1
    try:
        with open(path, "r", encoding="utf-8") as f:
            value = f.read().strip()
    except OSError as exc:
        sys.stderr.write("读取令牌文件失败：%s\n" % _short(exc))
        return 1
    return rt.setup_rt(value)


def cmd_disable_rt():
    ok = bool(rt is not None and rt.delete_rt())
    print(json.dumps({
        "version": VERSION,
        "status": "ok" if ok else "noop",
        "action": "rt_disabled",
        "note": "已置空覆盖本机长效令牌文件。" if ok else "本机未配置长效令牌，无需清除。",
    }, ensure_ascii=False, indent=2))
    return 0


# ----------------------------------------------------------------------------
# 输出
# ----------------------------------------------------------------------------
def render_text(r):
    tags = []
    if r.get("read_only") and r.get("channel_requested"):
        tags.append("只读模式")
    head = "== WorkBuddy 签到多通道调度 %s%s ==" % (
        r["generated_at"], ("（%s）" % "，".join(tags)) if tags else "")
    L = [head]
    for a in r.get("attempts") or []:
        if not a.get("ok"):
            L.append("通道 %s（%s）未采用：%s" % (
                a["channel"], CHANNEL_NAMES.get(a["channel"], "?"), a["reason"]))
    if r.get("channel"):
        L.insert(1, "使用通道：%s（%s）%s" % (
            r["channel"], r.get("channel_name"),
            "" if r.get("channel_requested") == "auto" else "［指定］"))
    else:
        L.append("结果：未取得可用通道 — %s" % r.get("msg"))
        L.append("下一步：")
        L.append("  · 打开 WorkBuddy 客户端登录后重试（通道 A）")
        L.append("  · 或运行 `python3 scripts/web_auth.py --snippet` 按提示完成一次网页授权（通道 B）")
        L.append("  · 或运行 `python3 scripts/auto_checkin.py --enable-rt` 一次性启用长效令牌"
                 "（通道 C，令牌等同账号钥匙，自行评估）")
        return "\n".join(L)

    L.append("")
    L.append("1) 每日签到")
    L.append("   结果：%s — %s" % (r.get("action"), r.get("msg")))
    if r.get("points") is not None:
        L.append("   积分：+%s" % r["points"])
    if r.get("total_credits") is not None:
        L.append("   签到活动累计积分：%s" % r["total_credits"])
    if r.get("today_checked_in") is not None:
        L.append("   今日已签到：%s" % ("是" if r["today_checked_in"] else "否"))

    t = r.get("travel") or {}
    L.append("")
    L.append("2) 派猫猫旅行（先领后派）")
    logs = t.get("log") or []
    for line in logs:
        L.append("   · %s" % line)
    if not logs:
        L.append("   · （无动作）")
    if t.get("state") or t.get("state_text"):
        L.append("   状态：%s%s" % (
            t.get("state_text") or t.get("state"),
            (" · " + t["location"]) if t.get("location") else ""))
    if t.get("remaining"):
        L.append("   剩余：%s" % t["remaining"])
    if t.get("state") == "arrived" and t.get("reward_credit") is not None:
        L.append("   待领取奖励：%s 分" % t["reward_credit"])

    if r.get("detail", {}).get("rt_rotated"):
        L.append("")
        L.append("说明：长效令牌已自动轮换并回写本机凭据库（未输出任何令牌内容）。")
    if r.get("warnings"):
        L.append("")
        L.append("注意：")
        for w in r["warnings"]:
            L.append("   ! %s" % w)
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="WorkBuddy 签到多通道统一调度（A 本机登录态 / B 网页会话 / C 长效令牌）")
    ap.add_argument("--channel", default="auto", metavar="auto|A|B|C",
                    help="指定授权通道（默认 auto：按 A→B→C 自动降级）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只读预览，不发任何写请求")
    ap.add_argument("--check", action="store_true",
                    help="只读：查询签到状态")
    ap.add_argument("--no-travel", action="store_true",
                    help="只跳过派猫猫旅行步骤")
    ap.add_argument("--location", type=int, default=None,
                    help="指定旅行地点 id（缺省随机）")
    ap.add_argument("--probe", action="store_true",
                    help="只读探测三条通道就绪情况（不联网）")
    ap.add_argument("--enable-rt", action="store_true",
                    help="一次性启用通道 C：从本机登录态导出 refresh token 并保存")
    ap.add_argument("--setup-rt", metavar="TOKEN", default=None,
                    help="录入已有的长效令牌以启用通道 C")
    ap.add_argument("--setup-rt-file", metavar="FILE", default=None,
                    help="从文件读取长效令牌以启用通道 C")
    ap.add_argument("--disable-rt", action="store_true",
                    help="清除已保存的长效令牌（置空前通道 C 不参与调度）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    if args.probe:
        print(json.dumps(probe_channels(), ensure_ascii=False, indent=2))
        return 0
    if args.enable_rt:
        return cmd_enable_rt()
    if args.setup_rt is not None:
        if rt is None:
            sys.stderr.write("rt_auth.py 缺失，无法配置通道 C。\n")
            return 1
        return rt.setup_rt(args.setup_rt)
    if args.setup_rt_file:
        return cmd_setup_rt_file(args.setup_rt_file)
    if args.disable_rt:
        return cmd_disable_rt()

    mode = (args.channel or "auto").strip()
    if mode.lower() == "auto":
        channels = list(CHANNEL_ORDER)
    elif mode.upper() in ADAPTERS:
        channels = [mode.upper()]
    else:
        ap.error("--channel 只接受 auto / A / B / C")

    read_only = bool(args.dry_run or args.check)
    res = run_dispatch(channels, read_only=read_only,
                       travel_on=not args.no_travel,
                       location_id=args.location)
    res["dry_run"] = bool(args.dry_run)
    res["check_only"] = bool(args.check)

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(render_text(res))

    if res.get("status") == "ok":
        return 0
    if res.get("status") == "need_setup":
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
