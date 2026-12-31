#!/usr/bin/env python3
"""@yzaws_bot 农场每日任务（GitHub Actions 版）

接口契约实测自 https://cd.sd/js/farm-game.js?v=20261225-fert4（2026-12-31 对照）：
  - 统一 POST + JSON，body = {"initData": ...} + 各接口字段
  - 2026-12 起后端要求 CSRF：必须先 GET /farm-game 拿到会话 Cookie（__panel_sid）
    和页面 <meta name="csrf-token">，之后每个请求带上 Cookie 和 X-CSRF-Token 头；
    不带 Cookie 直接 POST 会返回 {"error":"CSRF 校验失败：请刷新页面重试"}
  - POST /farm/api/state        {initData}                        -> 状态
        seedBag{dew_lotus, lotus} / crops[] / seedShopItems[] / fertilizer / plots[] ...
  - POST /farm/api/harvest-all  {initData}                        -> action{ok,count,gainedGb} + 状态
  - POST /farm/api/plant        {initData, slot, cropId}          -> action{ok,crop} + 状态
  - POST /farm/api/buy-seed     {initData, itemId, cropId, qty}   -> action{ok,order{totalPriceGb}} + 状态（花流量 GB）
  - POST /farm/api/fertilize    {initData, slot}                  -> action{ok,maturedNow,reducedSec,fertilizerLeft} + 状态
  - POST /farm/api/visit        {initData}                        -> 邻居 {victimId, plots[], stealLeftToday, stealPerGb}
  - POST /farm/api/steal        {initData, victimId, slot}        -> {ok, gainedGb, stealLeftToday}
  - 签到不在小程序里：给机器人发 /checkin（每日送流量 + 1-3 袋肥料）

两种作物（以 state.crops 为准，下面是 JS 里的兜底值）：
  - dew_lotus 露珠青莲：8 小时，收 2.5 GB
  - lotus     月华宝莲：20 小时，收 5 GB

每轮流程：签到 -> initData -> 建 CSRF 会话 -> 收菜 -> 购种（只买划算且余额够的）-> 播种
          -> 施肥（肥料够催熟才施，催熟后再收再种）-> 偷菜 -> 算下次成熟

环境变量（必填）：TG_API_ID, TG_API_HASH, TG_SESSION_STRING
Actions 提供（改写成熟定时用）：GITHUB_REPOSITORY, GH_TOKEN（= secrets.WORKFLOW_PAT）
可选：
  FARM_CROP            auto（默认）| dew_lotus | lotus   播种优先的作物
  FARM_FERTILIZE       1（默认）| 0                      自动施肥（只在够催熟时施）
  FARM_BUY_SEEDS       0（默认）| 1                      自动购种（花流量 GB）
  FARM_BUY_MAX_GB      每轮购种最多花多少 GB，默认 10
  FARM_MIN_BALANCE_GB  购种后至少保留的流量 GB，默认 20
  FARM_DEBUG=1         打印原始 JSON

退出码：0 成功；1 失败；2 缺少环境变量
"""

import asyncio
import base64
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, unquote, urlparse

import requests
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.messages import RequestWebViewRequest

BOT = "@yzaws_bot"
API_BASE = "https://cd.sd"
WEBAPP_URL = API_BASE + "/farm-game"
TIMEOUT = 30
UA = ("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36 Telegram-Android")
WORKFLOW_PATH = ".github/workflows/farm-daily.yml"
MATURITY_MARKER = "# 下次成熟（脚本自动更新）"
SLEEP_THRESHOLD_SECS = 45 * 60
GB = 1073741824

DEFAULT_CROPS = [
    {"id": "dew_lotus", "name": "露珠青莲", "hours": 8, "yieldGb": 2.5},
    {"id": "lotus", "name": "月华宝莲", "hours": 20, "yieldGb": 5},
]

try:
    from zoneinfo import ZoneInfo
    CST = ZoneInfo("Asia/Shanghai")
except Exception:
    CST = timezone(timedelta(hours=8))


def log(msg):
    print(msg, flush=True)


def env_flag(name, default):
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


# ───────── 小程序后端会话（CSRF） ─────────

class FarmApi:
    """带 Cookie + CSRF 的后端会话；CSRF 失败时自动重建会话重试一次。"""

    def __init__(self, init_data, debug=False):
        self.init_data = init_data
        self.debug = debug
        self.s = None
        self.csrf = ""
        self._open()

    def _open(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA})
        r = self.s.get(WEBAPP_URL, timeout=TIMEOUT)
        r.raise_for_status()
        m = re.search(r'<meta name="csrf-token" content="([^"]*)"', r.text)
        self.csrf = m.group(1) if m else ""
        if self.debug:
            log(f"CSRF 会话已建立（cookie {list(self.s.cookies.keys())}，token 长度 {len(self.csrf)}）")

    def _post(self, path, fields):
        body = {"initData": self.init_data}
        body.update(fields)
        headers = {"Content-Type": "application/json",
                   "Origin": API_BASE, "Referer": WEBAPP_URL}
        if self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        r = self.s.post(API_BASE + path, json=body, headers=headers, timeout=TIMEOUT)
        try:
            data = r.json()
        except ValueError:
            r.raise_for_status()
            raise RuntimeError(f"{path} 返回不是 JSON（HTTP {r.status_code}）")
        return data

    def call(self, path, **fields):
        data = self._post(path, fields)
        if "CSRF" in str(data.get("error", "")):
            log("CSRF 校验失败，重建会话后重试一次")
            self._open()
            data = self._post(path, fields)
        if self.debug:
            log(f"{path} 原始：" + json.dumps(data, ensure_ascii=False)[:2500])
        return data


def action_ok(resp):
    if resp.get("ok") is False:
        return False
    action = resp.get("action")
    return not (action is not None and action.get("ok") is False)


def err_of(resp):
    return (resp.get("action") or {}).get("error") or resp.get("error") or ""


def is_state(resp):
    return resp.get("ok") is not False and resp.get("plots") is not None


def seed_bag(state):
    bag = state.get("seedBag")
    if isinstance(bag, dict):
        return {k: int(v or 0) for k, v in bag.items()}
    return {"dew_lotus": 0, "lotus": int(state.get("seeds") or 0)}


def crops_of(state):
    crops = state.get("crops")
    return crops if isinstance(crops, list) and crops else DEFAULT_CROPS


def crop_name(state, crop_id):
    for c in crops_of(state):
        if c.get("id") == crop_id:
            return c.get("name") or crop_id
    return crop_id


def empty_slots(state):
    return [p["slot"] for p in state.get("plots", [])
            if not p.get("locked") and not p.get("planted")]


# ───────── Telegram ─────────

async def get_init_data(client):
    """MTProto RequestWebView 现场生成 initData。"""
    bot = await client.get_entity(BOT)
    res = await client(RequestWebViewRequest(
        peer=bot, bot=bot, platform="android", url=WEBAPP_URL, from_bot_menu=False))
    raw = dict(parse_qsl(urlparse(res.url).fragment)).get("tgWebAppData", "")
    if not raw:
        raise RuntimeError("RequestWebView 返回里没有 tgWebAppData（会话可能失效，需重新导出 TG_SESSION_STRING）")
    return unquote(raw)


async def checkin(client):
    """发 /checkin，返回机器人回复（120 秒超时不算失败）。"""
    bot = await client.get_entity(BOT)
    async with client.conversation(bot, timeout=150, exclusive=False) as conv:
        await conv.send_message("/checkin")
        try:
            resp = await conv.get_response(timeout=120)
        except asyncio.TimeoutError:
            return "(机器人 120 秒内未回复)"
        return (resp.raw_text or resp.text or "").strip()


# ───────── 各步骤 ─────────

def do_harvest(api, state):
    h = api.call("/farm/api/harvest-all")
    act = h.get("action") or {}
    count, gained = 0, 0
    if act.get("ok"):
        count, gained = act.get("count") or 0, act.get("gainedGb") or 0
        log(f"收菜：{count} 块，+{gained}GB" + ("（无限流量）" if act.get("infinite") else ""))
    elif (state.get("matureCount") or 0) > 0:
        log(f"收菜失败：{err_of(h)}")
    return (h if is_state(h) else state), count, gained


def do_fertilize(api, state):
    """施肥：每袋减 fertilizerReduceHours（默认 2）小时。只在“肥料够把一块地直接催熟”时施，
    催熟后本轮立刻收；不够催熟的不施（定时一天才跑一两次，只缩短几小时收不到，白白浪费）。
    剩余时间最短的地块优先。返回 (state, 用掉几袋, 是否有地块被催熟)。
    """
    used, matured = 0, False
    reduce_sec = float(state.get("fertilizerReduceHours") or 2) * 3600
    for _ in range(8):  # 最多处理 8 块地
        fert = int(state.get("fertilizer") or 0)
        max_per = int(state.get("fertilizerMaxPerPlot") or 0)
        growing = [p for p in state.get("plots", [])
                   if p.get("planted") and not p.get("mature")
                   and not (max_per > 0 and int(p.get("fertilizedCount") or 0) >= max_per)]
        if fert <= 0 or not growing:
            break
        target = min(growing, key=lambda p: p.get("remainingSec") or 0)
        need = max(1, -(-int(target.get("remainingSec") or 0) // int(reduce_sec)))
        if max_per > 0:
            need_ok = need <= max_per - int(target.get("fertilizedCount") or 0)
        else:
            need_ok = True
        if need > fert or not need_ok:
            log(f"施肥：地块 {target['slot'] + 1} 需要 {need} 袋才能催熟，现有 {fert} 袋，先攒着")
            break
        ok = True
        for _ in range(need):
            r = api.call("/farm/api/fertilize", slot=target["slot"])
            act = r.get("action") or {}
            if not act.get("ok"):
                log(f"施肥地块 {target['slot'] + 1} 失败：{err_of(r)}")
                ok = False
                break
            used += 1
            state = r if is_state(r) else api.call("/farm/api/state")
            if act.get("maturedNow"):
                matured = True
                log(f"施肥：地块 {target['slot'] + 1} 用 {need} 袋催熟，余 {act.get('fertilizerLeft')} 袋")
                break
        if not ok:
            break
    return state, used, matured


def pick_crop_order(state, prefer):
    ids = [c.get("id") for c in crops_of(state)]
    if prefer in ids:
        return [prefer] + [i for i in ids if i != prefer]
    # auto：有成熟定时链（PAT）时短周期的露珠青莲每 GB/小时更高；
    # 只靠每日兜底时种 20 小时的月华宝莲，避免 8 小时的熟了没人收被偷。
    chain = token_kind(os.environ.get("GH_TOKEN", "")) == "PAT"
    order = ["dew_lotus", "lotus"] if chain else ["lotus", "dew_lotus"]
    return [i for i in order if i in ids] + [i for i in ids if i not in order]


def do_buy(api, state, crop_order):
    """自动购种：只在有空地、背包种子不够时买；只买“收获 GB > 单价 GB”的；
    受单轮预算和保底余额约束。返回 (state, 花了多少 GB)。"""
    need = len(empty_slots(state)) - sum(seed_bag(state).values())
    if need <= 0:
        return state, 0
    budget = env_float("FARM_BUY_MAX_GB", 10)
    reserve = env_float("FARM_MIN_BALANCE_GB", 20)
    rem = state.get("remainingBytes")
    if rem is None or float(rem) < 0:
        log("购种：无限流量账号或余额未知，跳过")
        return state, 0
    yields = {c.get("id"): float(c.get("yieldGb") or 0) for c in crops_of(state)}
    items = {it.get("cropId"): it for it in (state.get("seedShopItems") or [])}
    spent = 0.0
    for crop_id in crop_order:
        if need <= 0:
            break
        it = items.get(crop_id)
        if not it:
            continue
        price = float(it.get("priceGb") or 0)
        if not it.get("canBuy"):
            log(f"购种：{crop_name(state, crop_id)} 不可购（{it.get('blockReason')}）")
            continue
        if price >= yields.get(crop_id, 0):
            log(f"购种：{crop_name(state, crop_id)} 单价 {price}GB ≥ 收获 {yields.get(crop_id)}GB，不划算，跳过")
            continue
        balance_gb = float(state.get("remainingBytes") or 0) / GB
        caps = [need, int(it.get("maxQty") or 20)]
        if int(it.get("availableStock", -1)) >= 0:
            caps.append(int(it["availableStock"]))
        if int(it.get("dailyLimit") or 0) > 0:
            caps.append(int(it["dailyLimit"]) - int(it.get("todayBought") or 0))
        if int(it.get("totalLimit") or 0) > 0:
            caps.append(int(it["totalLimit"]) - int(it.get("totalBought") or 0))
        if price > 0:
            caps.append(int((budget - spent) // price))
            caps.append(int((balance_gb - reserve) // price))
        qty = max(0, min(caps))
        if qty <= 0:
            log(f"购种：{crop_name(state, crop_id)} 受预算 / 余额 / 限购约束，本轮不买"
                f"（余额 {balance_gb:.2f}GB，保底 {reserve}GB）")
            continue
        r = api.call("/farm/api/buy-seed", itemId=it.get("id"), cropId=crop_id, qty=qty)
        act = r.get("action") or {}
        if not act.get("ok"):
            log(f"购种：{crop_name(state, crop_id)} ×{qty} 失败：{err_of(r)}")
            continue
        cost = float((act.get("order") or {}).get("totalPriceGb") or price * qty)
        spent += cost
        need -= qty
        log(f"购种：{crop_name(state, crop_id)} ×{qty}，花费 {cost}GB")
        state = r if is_state(r) else api.call("/farm/api/state")
    return state, round(spent, 2)


def do_plant(api, state, crop_order):
    planted = []
    for _ in range(12):
        slots = empty_slots(state)
        bag = seed_bag(state)
        crop_id = next((c for c in crop_order if bag.get(c, 0) > 0), None)
        if not slots or not crop_id:
            break
        r = api.call("/farm/api/plant", slot=slots[0], cropId=crop_id)
        if not action_ok(r):
            log(f"播种地块 {slots[0] + 1}（{crop_name(state, crop_id)}）失败：{err_of(r)}")
            break
        planted.append(crop_name(state, crop_id))
        state = r if is_state(r) else api.call("/farm/api/state")
    bag = seed_bag(state)
    log(f"播种：{len(planted)} 块 {planted}，剩余种子 {bag}，空地 {len(empty_slots(state))} 块")
    if empty_slots(state) and not any(bag.values()):
        log("提示：还有空地但没种子了（可设 FARM_BUY_SEEDS=1 自动购种，或在小程序里手动买）")
    return state, len(planted)


def steal_loop(api):
    """偷菜：进一家把可偷的地块偷光再换一家；跳过保护中 / 已偷过 / 被偷光的地块。"""
    stolen_gb, steals, empty_streak = 0.0, 0, 0
    for _ in range(25):  # visit 次数上限
        v = api.call("/farm/api/visit")
        if v.get("ok") is False:
            log(f"逛邻居结束：{v.get('error', '')}")
            break
        left = v.get("stealLeftToday")
        if left is not None and left <= 0:
            log("偷菜次数已用完")
            break
        name = v.get("victimName") or "邻居"
        targets = [p for p in v.get("plots", [])
                   if p.get("planted") and p.get("mature") and not p.get("protected")
                   and not p.get("stolenByMe") and float(p.get("stealableLeftGb") or 0) > 0]
        if not targets:
            empty_streak += 1
            if empty_streak >= 6:
                log("连续 6 家都没有可偷的菜，结束偷菜")
                break
            continue
        empty_streak = 0
        done = False
        for p in targets:
            s = api.call("/farm/api/steal", victimId=v.get("victimId"), slot=p["slot"])
            if s.get("ok") is False:
                log(f"偷 {name} 地块 {p['slot'] + 1} 失败（{s.get('error', '')}），换一家")
                break
            g = float(s.get("gainedGb") or 0)
            stolen_gb += g
            steals += 1
            log(f"偷菜：{name} 地块 {p['slot'] + 1} +{g}GB，今日还剩 {s.get('stealLeftToday')} 次")
            if (s.get("stealLeftToday") or 0) <= 0:
                log("偷菜次数已用完")
                done = True
                break
        if done:
            break
    log(f"偷菜：{steals} 次，共 +{round(stolen_gb, 2)}GB")
    return steals, round(stolen_gb, 2)


def next_maturity(state):
    plots = state.get("plots", []) or []
    growing = [p for p in plots if p.get("planted") and not p.get("mature")
               and isinstance(p.get("remainingSec"), (int, float))]
    if growing:
        secs = max(min(p["remainingSec"] for p in growing), 0)
        at_cst = (datetime.now(timezone.utc) + timedelta(seconds=secs)).astimezone(CST)
        return f"约 {secs / 3600:.1f} 小时后（{at_cst.strftime('%Y-%m-%d %H:%M')} 北京时间）", at_cst, secs
    if any(p.get("planted") and p.get("mature") for p in plots):
        return "已有成熟作物（下轮再收）", None, None
    return "没有生长中的作物", None, None


async def run_cycle(client, label, debug, opts):
    summary = {}
    log(f"--- {label} ---")

    reply = await checkin(client)
    log(f"签到 /checkin 回复：{reply[:300]}")
    summary["checkin_reply"] = reply[:300]

    init_data = await get_init_data(client)
    log(f"initData 已生成（长度 {len(init_data)}）")
    api = FarmApi(init_data, debug)

    state = api.call("/farm/api/state")
    if not is_state(state):
        raise RuntimeError(f"state 失败：{state.get('error')}"
                           + ("（账号未绑定 TG）" if state.get("unboundTg") else ""))
    bal = state.get("remainingBytes")
    log(f"状态：种子 {seed_bag(state)}，肥料 {state.get('fertilizer')}，"
        f"地块 {state.get('unlocked')}/{state.get('totalPlots')}，会员组 {state.get('group')}，"
        f"偷菜 {state.get('stealLeftToday')}/{state.get('stealDailyLimit')}，"
        f"余额 {'无限' if bal is not None and float(bal) < 0 else (f'{float(bal) / GB:.2f}GB' if bal is not None else '未知')}")

    state, hc, hg = do_harvest(api, state)
    crop_order = pick_crop_order(state, opts["crop"])
    spent, planted, fert_used = 0.0, 0, 0
    # 收 -> 买 -> 种；施肥催熟成功就再收、再买、再种一遍（最多 3 遍）
    for _ in range(3):
        if opts["buy"]:
            state, sp = do_buy(api, state, crop_order)
            spent += sp
        state, n = do_plant(api, state, crop_order)
        planted += n
        if not opts["fertilize"]:
            break
        state, used, matured = do_fertilize(api, state)
        fert_used += used
        if not matured:
            break
        state, hc2, hg2 = do_harvest(api, state)
        hc, hg = hc + hc2, round(hg + hg2, 2)
    summary["harvest"] = [hc, hg]
    summary["fertilized"] = fert_used
    summary["bought_gb"] = round(spent, 2)
    summary["planted"] = planted

    summary["steal"] = list(steal_loop(api))

    fresh = api.call("/farm/api/state")
    if is_state(fresh):
        state = fresh
    desc, at_cst, secs = next_maturity(state)
    log(f"下次成熟：{desc}")
    summary["next_mature"] = desc
    return summary, at_cst, secs


# ───────── 成熟定时（改写 workflow cron） ─────────

def token_kind(token):
    if token.startswith("ghs_"):
        return "GITHUB_TOKEN"
    if token.startswith("github_pat_") or token.startswith("ghp_"):
        return "PAT"
    return "无" if not token else "未知类型"


def update_workflow_cron(at_cst):
    repo = os.environ.get("GITHUB_REPOSITORY")
    token = os.environ.get("GH_TOKEN", "")
    if not repo or not token:
        log("没有 GH_TOKEN（WORKFLOW_PAT 未配置）或不在 Actions 环境，跳过更新成熟定时；只靠每日兜底运行")
        return
    if token_kind(token) == "GITHUB_TOKEN":
        log("GH_TOKEN 是 GITHUB_TOKEN，GitHub 不允许它改 workflow 文件，跳过；请配置 WORKFLOW_PAT")
        return
    try:
        # GitHub 定时最多会晚十几分钟，提前不必要；成熟后 2 分钟触发
        utc = (at_cst + timedelta(minutes=2)).astimezone(timezone.utc)
        new_cron = f"{utc.minute} {utc.hour} {utc.day} {utc.month} *"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        url = f"https://api.github.com/repos/{repo}/contents/{WORKFLOW_PATH}"
        r = requests.get(url, headers=headers, timeout=30)
        if r.status_code != 200:
            log(f"读取 workflow 失败（HTTP {r.status_code}），检查 WORKFLOW_PAT 权限")
            return
        data = r.json()
        content = base64.b64decode(data["content"]).decode("utf-8")
        pattern = re.compile(r"(" + re.escape(MATURITY_MARKER) + r"\n\s*- cron: \")[^\"]+(\")")
        new_content, n = pattern.subn(r"\g<1>" + new_cron + r"\g<2>", content)
        if n == 0:
            log("workflow 里找不到下次成熟标记行，跳过")
            return
        if new_content == content:
            log(f"成熟定时已是 {new_cron}，无需更新")
            return
        r2 = requests.put(url, headers=headers, timeout=30, json={
            "message": f"农场：下次成熟 {at_cst.strftime('%Y-%m-%d %H:%M')} 北京时间（自动更新）[skip ci]",
            "content": base64.b64encode(new_content.encode("utf-8")).decode("ascii"),
            "sha": data["sha"]})
        if r2.status_code not in (200, 201):
            log(f"写入 workflow 失败（HTTP {r2.status_code}）：PAT 需要 Contents + Workflows 读写权限")
            return
        log(f"成熟定时已更新为 {new_cron}（UTC）")
    except Exception as e:
        log(f"更新成熟定时失败（不影响本轮）：{e}")


def write_step_summary(summary):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        hc, hg = summary.get("harvest", [0, 0])
        sc, sg = summary.get("steal", [0, 0])
        with open(path, "a", encoding="utf-8") as f:
            f.write("## 农场任务\n\n")
            f.write(f"- 签到：{summary.get('checkin_reply', '')[:150]}\n")
            f.write(f"- 收菜：{hc} 块，+{hg}GB\n")
            f.write(f"- 施肥：{summary.get('fertilized', 0)} 袋\n")
            f.write(f"- 购种：花费 {summary.get('bought_gb', 0)}GB\n")
            f.write(f"- 播种：{summary.get('planted', 0)} 块\n")
            f.write(f"- 偷菜：{sc} 次，+{sg}GB\n")
            f.write(f"- 下次成熟：{summary.get('next_mature', '未知')}\n")
    except Exception:
        pass


async def main():
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    session_str = os.environ["TG_SESSION_STRING"]
    debug = env_flag("FARM_DEBUG", False)
    opts = {
        "crop": (os.environ.get("FARM_CROP") or "auto").strip(),
        "fertilize": env_flag("FARM_FERTILIZE", True),
        "buy": env_flag("FARM_BUY_SEEDS", False),
    }
    log(f"配置：作物 {opts['crop']}，施肥 {'开' if opts['fertilize'] else '关'}，"
        f"购种 {'开' if opts['buy'] else '关'}，GH_TOKEN 类型 {token_kind(os.environ.get('GH_TOKEN', ''))}")

    async with TelegramClient(StringSession(session_str), api_id, api_hash) as client:
        me = await client.get_me()
        log(f"MTProto 登录成功：@{me.username or me.id}")
        summary, at_cst, secs = await run_cycle(client, "第 1 轮", debug, opts)
        if secs is not None and 0 < secs <= SLEEP_THRESHOLD_SECS:
            wait = secs + 120
            log(f"距成熟不到 45 分钟，睡 {wait / 60:.0f} 分钟后再跑一轮")
            await asyncio.sleep(wait)
            summary, at_cst, secs = await run_cycle(client, "第 2 轮（成熟后）", debug, opts)
        if at_cst is not None:
            update_workflow_cron(at_cst)

    write_step_summary(summary)
    log("汇总：" + json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyError as e:
        print(f"缺少环境变量：{e}，请检查 GitHub Secrets", file=sys.stderr)
        sys.exit(2)
    except Exception as e:
        print(f"失败：{e}", file=sys.stderr)
        sys.exit(1)
