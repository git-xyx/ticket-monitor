#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
火车票余票提醒 — 主程序
- 免登录查询 12306 公开余票接口
- 按"出发站 + 到达站 + 日期 + 车次号"精确匹配
- 只在"无票 -> 有票"的跳变瞬间通过 PushPlus 推送一次，避免骚扰
- 每 5 分钟由 cron / 计划任务调度执行一次
"""

import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, date, timezone, timedelta

# 北京时间：固定 UTC+8。中国不实行夏令时，用固定偏移比 zoneinfo 更稳妥，
# 避免 GitHub Actions / 部分 NAS / Windows 缺少 tzdata 导致报错。
BJ_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")


def now_bj():
    """返回当前北京时间（带 +08:00 时区）。"""
    return datetime.now(BJ_TZ)

import requests

# ---------------- 路径与常量 ----------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
STATION_CACHE = os.path.join(BASE_DIR, "stations.json")
LOG_PATH = os.path.join(BASE_DIR, "monitor.log")

QUERY_CANDIDATES = ["queryG", "queryA", "queryZ", "query"]  # 接口名可能轮换，逐个尝试
PUSHPLUS_URL = "https://www.pushplus.plus/send"

# 席别 -> 在 result 数组中的字段下标（依据 12306 cO 函数字段映射）
SEAT_FIELDS = {
    "商务座": 32,
    "一等座": 31,
    "二等座": 30,
    "软卧": 23,
    "硬卧": 28,
    "硬座": 29,
    "无座": 26,
}


# ---------------- 日志 ----------------
def log(msg):
    line = f"[{now_bj():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# ---------------- 配置 ----------------
def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_train_codes(cfg):
    """读取要监控的车次列表。

    优先 config.train_codes（数组），兼容旧的 train_code（字符串或数组）。
    统一转大写、去空白、去重保序。允许同时监控多个车次。
    """
    raw = cfg.get("train_codes")
    if raw is None:
        raw = cfg.get("train_code", [])
    if isinstance(raw, str):
        raw = [raw]
    codes, seen = [], set()
    for item in raw:
        # 兼容字符串元素里带逗号/中文逗号的情况（如 ["D2282,G1616"]）
        for c in str(item).replace("，", ",").split(","):
            c = c.strip().upper()
            if c and c not in seen:
                seen.add(c)
                codes.append(c)
    if not codes:
        raise ValueError("未配置任何车次：请在 config.json 填 train_codes 数组或 train_code")
    return codes


# ---------------- 日期自动计算 ----------------
# 内置法定节假日「放假区间」（含首尾），依据国务院办公厅每年发布的通知。
# 用途：若目标日期落在假期内，则改监控「节前一天」（假期开始日 - 1），假期当天不再监控。
# 国务院每年 11 月左右发布次年安排，届时更新本表即可；
# 也可在 config.json 的 custom_holidays 里追加，无需改代码。
BUILTIN_HOLIDAYS = [
    {"name": "元旦",   "start": "2027-01-01", "end": "2027-01-03"},
    {"name": "春节",   "start": "2027-02-05", "end": "2027-02-13"},
    {"name": "清明",   "start": "2027-04-03", "end": "2027-04-05"},
    {"name": "劳动节", "start": "2027-05-01", "end": "2027-05-05"},
    {"name": "端午",   "start": "2027-06-09", "end": "2027-06-09"},
    {"name": "中秋",   "start": "2027-09-15", "end": "2027-09-15"},
    {"name": "国庆",   "start": "2027-10-01", "end": "2027-10-07"},
]


def get_holidays(cfg):
    """内置节假日 + 用户自定义节假日，按开始日期排序。"""
    holidays = [dict(h) for h in BUILTIN_HOLIDAYS]
    for h in cfg.get("custom_holidays", []):
        holidays.append({
            "name": h.get("name", "自定义假期"),
            "start": h["start"],
            "end": h.get("end", h["start"]),
        })
    holidays.sort(key=lambda x: x["start"])
    return holidays


def holiday_containing(d, holidays):
    """日期 d（date 对象）若落在某假期内，返回该假期 dict，否则 None。"""
    ds = d.isoformat()
    for h in holidays:
        if h["start"] <= ds <= h["end"]:
            return h
    return None


def shift_before_holiday(d, holidays):
    """若 d 落在假期内，返回 (节前一天, 假期信息)；否则返回 (d, None)。
    节前一天若仍在假期内（极端连续假期），继续往前找直到非节假日。"""
    h = holiday_containing(d, holidays)
    if not h:
        return d, None
    prev = date.fromisoformat(h["start"]) - timedelta(days=1)
    guard = 0
    while True:
        h2 = holiday_containing(prev, holidays)
        if not h2 or guard >= 30:
            break
        prev = date.fromisoformat(h2["start"]) - timedelta(days=1)
        h = h2
        guard += 1
    return prev, h


def resolve_dates(cfg):
    """根据配置算出要监控的日期列表（全部以北京时间为准）。

    支持两种模式：
    - date_mode = "weekday"：自动取未来 N 个指定星期几。
        target_weekday：1=周一 ... 5=周五 ... 7=周日
        weeks_ahead：取几个（默认 2）
        "未来"不含今天：从明天开始往后找，每周自动滚动。
    - date_mode = "fixed"：用配置里的 date（字符串或数组），向后兼容。

    节假日调整（holiday_shift，默认开启）：若目标日期落在节假日放假区间内，
    则改为监控「节前一天」（假期开始日 - 1），节假日当天不再监控。
    """
    mode = cfg.get("date_mode", "fixed")
    if mode == "weekday":
        target = int(cfg.get("target_weekday", 5))   # 默认周五
        count = int(cfg.get("weeks_ahead", 2))       # 默认 2 个
        if not 1 <= target <= 7:
            raise ValueError("target_weekday 需在 1~7 之间（1=周一，7=周日）")
        if count < 1:
            raise ValueError("weeks_ahead 必须 >= 1")
        py_weekday = target - 1                       # 转成 Python 的 0=周一 ~ 6=周日
        today = now_bj().date()
        d = today + timedelta(days=1)                 # 从明天起，"未来"不含今天
        dates = []
        while len(dates) < count:
            if d.weekday() == py_weekday:
                dates.append(d.isoformat())
            d += timedelta(days=1)
    else:
        date_val = cfg.get("date")
        dates = list(date_val) if isinstance(date_val, list) else [date_val]

    # 节假日：把落在假期内的目标日替换为节前一天
    if cfg.get("holiday_shift", True):
        holidays = get_holidays(cfg)
        adjusted = []
        for ds in dates:
            prev, h = shift_before_holiday(date.fromisoformat(ds), holidays)
            if h:
                log(f"📅 节假日调整：{ds}（{h['name']}假期 {h['start']}~{h['end']}）→ 改监控节前 {prev.isoformat()}")
                adjusted.append(prev.isoformat())
            else:
                adjusted.append(ds)
        # 去重保序（防止两个周五都落在同一假期被替换成同一天）
        seen = set()
        dates = [x for x in adjusted if not (x in seen or seen.add(x))]
    return dates


def prune_state(state):
    """清理已过期（日期早于今天）的去重状态，避免 state.json 无限膨胀。"""
    today = now_bj().date().isoformat()
    return {k: v for k, v in state.items() if k.split("|")[0] >= today}


# ---------------- 站点电报码映射 ----------------
def load_stations():
    """从本地缓存加载 {中文站名: 电报码}；没有则联网拉取一次并缓存。"""
    if os.path.exists(STATION_CACHE):
        with open(STATION_CACHE, encoding="utf-8") as f:
            return json.load(f)

    log("首次运行：正在拉取 12306 站点映射表…")
    url = "https://kyfw.12306.cn/otn/resources/js/framework/station_name.js"
    r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    text = r.content.decode("utf-8", errors="ignore")
    # 形如：@bjb|北京北|VAP|beijingbei|bjb|0@...  取每段第2(中文名)、第3(码)项
    mapping = {}
    for seg in text.split("@")[1:]:
        parts = seg.split("|")
        if len(parts) >= 3:
            mapping[parts[1]] = parts[2]
    if not mapping:
        raise RuntimeError("站点映射解析失败，请检查 12306 页面结构是否变化")
    with open(STATION_CACHE, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False)
    log(f"站点映射已缓存，共 {len(mapping)} 个站点")
    return mapping


def resolve_station(name, mapping):
    """输入中文站名，返回电报码。支持精确匹配与去掉'站'字的模糊匹配。"""
    name = name.strip()
    if name in mapping:
        return mapping[name]
    if name.endswith("站") and name[:-1] in mapping:
        return mapping[name[:-1]]
    if name + "站" in mapping:
        return mapping[name + "站"]
    # 包含匹配（如"北京"匹配"北京南/北京北"取第一个）—— 提示用户尽量写全
    hits = [k for k in mapping if name in k]
    if hits:
        log(f"警告：站名「{name}」不唯一，匹配到 {hits[:5]}，取「{hits[0]}」={mapping[hits[0]]}")
        return mapping[hits[0]]
    raise ValueError(f"找不到站点「{name}」，请检查站名是否正确")


# ---------------- 查询余票 ----------------
def query_tickets(date, from_code, to_code, session):
    """动态尝试多个接口名，返回 (result列表, map字典)。"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://kyfw.12306.cn/otn/leftTicket/init",
        "X-Requested-With": "XMLHttpRequest",
    }
    # 先访问 init 拿 cookie（部分环境需要）
    try:
        session.get("https://kyfw.12306.cn/otn/leftTicket/init",
                    headers=headers, timeout=15)
    except Exception:
        pass

    for ep in QUERY_CANDIDATES:
        url = f"https://kyfw.12306.cn/otn/leftTicket/{ep}"
        params = {
            "leftTicketDTO.train_date": date,
            "leftTicketDTO.from_station": from_code,
            "leftTicketDTO.to_station": to_code,
            "purpose_codes": "ADULT",
        }
        try:
            r = session.get(url, params=params, headers=headers, timeout=20)
            data = r.json()
            # 接口名不对时会返回 {"c_url":"leftTicket/queryG","status":false}，据此更新尝试顺序
            if isinstance(data, dict) and data.get("status") is False and data.get("c_url"):
                new_ep = data["c_url"].split("/")[-1]
                log(f"接口已轮换：{ep} -> {new_ep}")
                if new_ep in QUERY_CANDIDATES:
                    QUERY_CANDIDATES.remove(new_ep)
                    QUERY_CANDIDATES.insert(0, new_ep)
                continue
            if isinstance(data, dict) and data.get("status") is True:
                return data["data"]["result"], data["data"].get("map", {})
        except Exception as e:
            log(f"接口 {ep} 请求异常：{e}")
            continue
    raise RuntimeError("所有查询接口均失败，可能 12306 临时风控或接口变更")


def parse_ticket(row):
    """把一条 | 分隔记录解析成字典。"""
    parts = urllib.parse.unquote(row).split("|")
    def g(i):
        return parts[i] if i < len(parts) else ""
    return {
        "train_no": g(2),
        "code": g(3),                 # 车次号，如 G531
        "from_code": g(6),
        "to_code": g(7),
        "start_time": g(8),
        "arrive_time": g(9),
        "can_buy": g(11),
        "seats": {name: g(idx) for name, idx in SEAT_FIELDS.items()},
    }


def seat_available(val, min_tickets=0):
    """判定某席别是否达到推送标准。
    - '有'：12306 表示票充足，视为有票
    - 数字：余票张数必须 > min_tickets 才算（如 min_tickets=3 时，4 张及以上才算，1~3 张不算）
    - '无'、''、'--'、'*'：视为无票
    """
    v = val.strip()
    if v == "有":
        return True
    if v.isdigit():
        return int(v) > min_tickets
    return False


# ---------------- 状态（用于去重） ----------------
def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ---------------- PushPlus 推送 ----------------
def pushplus(token, title, content, template="html", channel="wechat"):
    payload = {
        "token": token,
        "title": title,
        "content": content,
        "template": template,
        "channel": channel,
    }
    r = requests.post(PUSHPLUS_URL, json=payload, timeout=20)
    result = r.json()
    if result.get("code") == 200:
        log("微信推送成功")
        return True
    log(f"微信推送失败：code={result.get('code')} msg={result.get('msg')} data={result.get('data')}")
    return False


def build_message(tickets, seats_of_interest, min_tickets=0, date="", check_time=None):
    """tickets: 一个或多个车次 dict。多个车次合并成一条消息，避免连续轰炸。

    check_time 用于生成检测时间戳，让每次推送内容不同，规避 PushPlus
    对「相同内容」的限流（code=999 请勿频繁推送相同内容）。
    """
    check_time = check_time or now_bj()
    blocks = []
    for ticket in tickets:
        rows = []
        for s in seats_of_interest:
            val = ticket["seats"].get(s, "--")
            val = val if val else "--"
            mark = "✅达标" if seat_available(val, min_tickets) else "❌未达标"
            rows.append(f"<li>{s}：<b>{val}</b>　{mark}</li>")
        blocks.append(
            f"<p><b>🚄 {ticket['code']}</b>　⏰ {ticket['start_time']} 出发 → {ticket['arrive_time']} 到达</p>"
            f"<ul>{''.join(rows)}</ul>"
        )
    threshold_note = f"（数字余票需 &gt;{min_tickets} 张才算有票）" if min_tickets > 0 else ""
    date_line = f"<p>📅 出发日期：<b>{date}</b></p>" if date else ""
    title = "有票提醒" if len(tickets) == 1 else f"{len(tickets)} 趟车有票提醒"
    stamp = check_time.strftime("%m-%d %H:%M:%S")
    html = (
        f"<h3>🎉 {title}！</h3>"
        f"{date_line}"
        + "".join(blocks)
        + f"<p style='color:#888'>检测到有票即提醒，每次运行都会推送。{threshold_note}</p>"
        + f"<p style='color:#888'>🕐 检测时间：{stamp}</p>"
    )
    return html


# ---------------- 单日期检查 ----------------
def check_one_date(date, train_codes, from_code, to_code, token,
                   seats_of_interest, min_tickets, state, session, notify_mode="always"):
    """检查单个日期下的多个车次，按 notify_mode 决定是否推送。

    notify_mode="always"：只要检测到有票就推，每次运行都推，不依赖 state 去重。
    notify_mode="on_change"：仅在「无票→有票」跳变时推一次（旧行为，保留可回退）。

    每个日期只调用一次 12306 查询接口，在返回的全部车次里逐个匹配
    train_codes；同一天多个车次有票合并成一条推送。
    """
    log(f"--- 查询日期 {date}（监控 {len(train_codes)} 趟车：{','.join(train_codes)}）---")
    try:
        rows, _ = query_tickets(date, from_code, to_code, session)
    except Exception as e:
        log(f"日期 {date} 查询失败：{e}，本次跳过")
        return False

    tickets = [parse_ticket(r) for r in rows]
    # 按车次号建索引（忽略大小写），一次查询服务多个车次
    by_code = {}
    for t in tickets:
        by_code.setdefault(t["code"].upper(), []).append(t)

    newly_available = []   # 本次检测到的有票车次，收集后合并推送
    changed = False        # 是否需要写回 state（仅 on_change 模式用）

    for train_code in train_codes:
        matched = by_code.get(train_code, [])
        if not matched:
            log(f"日期 {date} 未找到车次 {train_code}（当天共 {len(tickets)} 趟车），跳过")
            continue

        # 同一车次可能有多条（不同席别区段），任一条有票即算
        ticket = matched[0]

        # 发车后停止监控该车次该日：已过发车时刻则车已开走
        start_time = ticket.get("start_time", "")
        if re.match(r"^\d{2}:\d{2}$", start_time):
            depart_dt = datetime.strptime(f"{date} {start_time}", "%Y-%m-%d %H:%M").replace(tzinfo=BJ_TZ)
            if now_bj() >= depart_dt:
                log(f"{date} {train_code} 已于 {start_time} 发车，停止监控该车次该日")
                continue

        has_ticket = any(seat_available(ticket["seats"].get(s, ""), min_tickets)
                         for s in seats_of_interest)

        if notify_mode == "on_change":
            # 旧行为：仅「无票→有票」跳变时推一次
            key = f"{date}|{train_code}|{from_code}|{to_code}"
            prev = state.get(key, {}).get("has_ticket", False)
            if has_ticket and not prev:
                log(f"🎉 {date} 检测到 {train_code} 有票，加入本次推送")
                newly_available.append(ticket)
                state[key] = {"has_ticket": True, "notified_at": now_bj().isoformat()}
                changed = True
            elif not has_ticket and prev:
                log(f"{date} {train_code} 又没票了，重置状态，等待下次跳变")
                state[key] = {"has_ticket": False}
                changed = True
            else:
                log(f"{date} {train_code} 当前{'有票(已提醒过，不重复)' if has_ticket else '无票'}，静默")
        else:
            # always 模式：只要有票就推，不看历史状态
            if has_ticket:
                log(f"🎉 {date} 检测到 {train_code} 有票，加入本次推送（每次都推模式）")
                newly_available.append(ticket)
            else:
                log(f"{date} {train_code} 当前无票，静默")

    # 同一天多个车次同时有票 → 合并为一条微信，避免连续轰炸
    if newly_available:
        codes = "/".join(t["code"] for t in newly_available)
        # 标题与正文都带检测时间戳，确保每次推送内容不同，规避 PushPlus
        # 的「请勿频繁推送相同内容」限流（code=999）。
        check_time = now_bj()
        title = f"{codes} 有票提醒 · {date} · {check_time:%H:%M:%S}"
        ok = pushplus(token, title,
                      build_message(newly_available, seats_of_interest, min_tickets, date, check_time))
        if not ok and notify_mode == "on_change":
            # on_change 推送失败：回滚本次有票状态，让下一轮能重新推送
            for t in newly_available:
                state.pop(f"{date}|{t['code']}|{from_code}|{to_code}", None)
            changed = any(v.get("has_ticket") is False for k, v in state.items()
                          if k.startswith(f"{date}|"))
        # always 模式推送失败无需回滚：下一轮本来就会重新检测并推送
    return changed


# ---------------- 监控时间窗口（北京时间） ----------------
def parse_hhmm(s, default_minutes=None):
    """把 'HH:MM' 转成当天分钟数，'24:00' 转成 1440；无效返回默认值。"""
    if s is None:
        return default_minutes
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(s))
    if not m:
        return default_minutes
    h, mi = int(m.group(1)), int(m.group(2))
    if h == 24 and mi == 0:
        return 1440
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return default_minutes
    return h * 60 + mi


def load_active_window(cfg):
    """读取监控时间窗口，返回 (start_min, end_min)，默认北京时间 07:30-24:00。

    支持三种写法：
      "active_window": {"start": "07:30", "end": "24:00"}
      "active_window": "07:30-24:00"
      "active_window_start": "07:30" + "active_window_end": "24:00"（workflow 注入用）
    起止相同视为全天；配置无效则回退默认值。
    """
    start, end = "07:30", "24:00"
    raw = cfg.get("active_window")
    if isinstance(raw, dict):
        start, end = raw.get("start", start), raw.get("end", end)
    elif isinstance(raw, str) and "-" in raw:
        parts = raw.split("-", 1)
        start, end = parts[0], parts[1]
    if cfg.get("active_window_start"):
        start = cfg["active_window_start"]
    if cfg.get("active_window_end"):
        end = cfg["active_window_end"]
    s, e = parse_hhmm(start, 450), parse_hhmm(end, 1440)
    if s == e:
        return 0, 1440      # 起止相同视为全天
    return s, e


def in_active_window(now, start_min, end_min):
    """当前北京时间是否落在窗口内，支持跨午夜窗口（如 22:00-02:00）。"""
    cur = now.hour * 60 + now.minute
    if start_min < end_min:
        return start_min <= cur < end_min
    return cur >= start_min or cur < end_min


def window_desc(start_min, end_min):
    def fmt(v):
        return "24:00" if v == 1440 else f"{v // 60:02d}:{v % 60:02d}"
    if (start_min, end_min) == (0, 1440):
        return "全天 00:00-24:00"
    return f"{fmt(start_min)}-{fmt(end_min)}"


# ---------------- 主流程 ----------------
def main():
    cfg = load_config()
    start_min, end_min = load_active_window(cfg)
    now = now_bj()
    log(f"监控时间窗口（北京时间）：{window_desc(start_min, end_min)}；当前 {now:%H:%M:%S}")
    if not in_active_window(now, start_min, end_min):
        log("当前不在监控时间窗口内，本次跳过（不查询、不推送）")
        return

    train_codes = load_train_codes(cfg)
    from_name = cfg["from_station"]
    to_name = cfg["to_station"]
    token = cfg["pushplus_token"]
    seats_of_interest = cfg.get("seats", ["二等座", "无座"])
    min_tickets = int(cfg.get("min_tickets", 0))
    notify_mode = str(cfg.get("notify_mode", "always")).strip().lower()
    if notify_mode not in ("always", "on_change"):
        notify_mode = "always"

    dates = resolve_dates(cfg)
    log(f"本次监控日期（北京时间自动计算）：{', '.join(dates)}")
    log(f"监控车次（{len(train_codes)} 趟）：{', '.join(train_codes)}")
    log(f"推送条件：席别 {seats_of_interest}，数字余票需 >{min_tickets} 张（'有'视为充足）")
    log(f"推送模式：{'每次检测到有票都推' if notify_mode == 'always' else '仅无票→有票跳变推一次'}")

    session = requests.Session()
    mapping = load_stations()
    from_code = resolve_station(from_name, mapping)
    to_code = resolve_station(to_name, mapping)
    log(f"{from_name}({from_code}) -> {to_name}({to_code})")

    state = prune_state(load_state()) if notify_mode == "on_change" else {}
    changed = False
    for date in dates:
        if check_one_date(date, train_codes, from_code, to_code, token,
                          seats_of_interest, min_tickets, state, session, notify_mode):
            changed = True
    if changed and notify_mode == "on_change":
        save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"❌ 运行异常：{type(e).__name__}: {e}")
        sys.exit(1)
