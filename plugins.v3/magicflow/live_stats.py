"""站点实时数据抓取 + 站点流量监控。

背景：MoviePilot 的站点账号数据（上传 / 下载 / 分享率 / 魔力 / 做种数）由 MP 自己的
「站点数据刷新」定时任务写入数据库（默认 **6 小时**一轮）。对"展示"够用，但魔流是拿它
**做决策**的（任务目标达标、救号分享率、兑换提醒、下载量异常增长），滞后 6 小时就是真偏差。

本模块直接抓**站点自身的用户栏页**（NexusPHP `index.php`），解析出**实时值**：

    分享率 / 上传 / 下载 / 当前做种 / 当前下载 / 每小时魔力 / 当前魔力

- 站点级缓存（默认 240s，可配）+ **single-flight**（同站并发只抓一次）+ 失败冷却；
- 抓不到时返回 `ok=False`，由调用方回退 MoviePilot 的数据（可选 + 回退）；
- 维护**采样环形缓冲**（内存 + 插件 data 持久化），据此算上传/下载速率与净增，
  供「站点流量监控」判定：Δ下载超阈值 → 告警（免费种不吃下载，涨下载=吃到促销尾巴）。

security：cookie 只发给该站点自己的域名；不落盘、不外传、不写日志。
"""
from __future__ import annotations

import html as _html
import json
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

# ★ 解析归采集（docs/PLAN-collect.md）：这些解析器本体在 collect，这里只做 re-export
from .collect import (  # noqa: E402
    next_day_ts,
    parse_leeching_rows,
    parse_uid,
    parse_user_bar,
    parse_user_details,
)
from .sitestore import slot_callbacks
from .kvstore import cache_get, cache_set
from .common import CACHE_TTL_HISTORY
from . import cacheops                # ★ 19.10.26 页面锁 / 失败冷却收进容器
from .bonus import apply_observed_rate  # ★ 19.10.39 实测时魔兜底（纯函数，无反向依赖）

# 采样历史：每站保留多少个点（按 240s 一点 ≈ 8 小时）
SAMPLE_MAX = 120
# 速率默认窗口（秒）
RATE_WINDOW_SEC = 3600.0
# 抓取默认 TTL（秒）——与候选列表抓取同口径，避免站点吃力
DEFAULT_TTL = 240.0
# 抓取失败后的站点级冷却（秒）
FAIL_COOLDOWN = 180.0
# 连续失败时的指数退避上限（秒）——避免对长期无响应的站点无限重试
FAIL_COOLDOWN_MAX = 3600.0
# 同一站点连续失败超过此次数后，日志由 warning 降为 debug（防刷屏）
FAIL_LOG_AFTER = 3
# 站点用户栏页（NexusPHP 通用）
DEFAULT_PAGE = "/index.php"
# ★ 站点「每日访问次数已达上限」页面特征（实测 PTT：用户等级控制量 300PV/天）
PV_LIMIT_MARKERS = ("访问次数已达上限", "访问次数已达", "今日访问次数")
# 注:原标记里有一个裸 "PV",会误判普通页面（只要正文出现 PV 二字就当成封禁页）。
# 已移除，只保留「访问次数已达上限」这类完整语义的标记。
# 命中访问上限后的封禁时长：到次日凌晨 + 这个宽限（秒）
PV_BLOCK_GRACE = 600.0
# 「正在下载」列表页（NexusPHP 通用，带促销标记）
LEECH_PAGE = "/getusertorrentlist.php?type=leeching&userid={uid}"
# ★ 19.16.53：新版 NexusPHP 把列表挪到 AJAX 端点，老 getusertorrentlist.php 返回 404
LEECH_PAGE_AJAX = "/getusertorrentlistajax.php?type=leeching&userid={uid}"
# 回退页：站点没getusertorrentlist 时用 userdetails 的「当前下载」表
LEECH_PAGE_ALT = "/userdetails.php?id={uid}"
# 正在下载列表的缓存（秒）—— 只在告警时抓，抓完短缓存避免连环请求
LEECH_TTL = 120.0

_SIZE_UNITS = {
    "B": 1.0,
    "K": 1024.0, "KB": 1024.0, "KIB": 1024.0,
    "M": 1024.0 ** 2, "MB": 1024.0 ** 2, "MIB": 1024.0 ** 2,
    "G": 1024.0 ** 3, "GB": 1024.0 ** 3, "GIB": 1024.0 ** 3,
    "T": 1024.0 ** 4, "TB": 1024.0 ** 4, "TIB": 1024.0 ** 4,
    "P": 1024.0 ** 5, "PB": 1024.0 ** 5, "PIB": 1024.0 ** 5,
}

_TAG_RE = re.compile(r"<[^>]+>")


def _to_text(raw: str) -> str:
    """HTML → 纯文本（去标签 + 反转义 + 归空白，保留 ⬆/⬇ 这类符号）。"""
    s = _TAG_RE.sub(" ", str(raw or ""))
    s = _html.unescape(s)
    s = s.replace("\xa0", " ").replace("\u3000", " ")
    return re.sub(r"[ \t\r\f\v]+", " ", s)


def _is_free_promotion(cls: str, text: str) -> bool:
    """促销标记 → 是否「完全免费」（免费 / 2X免费 都算免费；50%免费 **不算**）。"""
    c = str(cls or "").lower()
    t = str(text or "").strip()
    if any(k in c for k in ("halfdown", "50pct", "30pct", "25pct", "1down")) or "%" in t:
        return False
    return bool("free" in c or ("免费" in t and "%" not in t))


# ---------------------------------------------------------------- 新手考核（考核/任务）
EXAM_WINDOW_RE = re.compile(
    r"名称\s*[:：]\s*(.{2,40}?)\s*[\|｜]?\s*时间\s*[:：]\s*"
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*~\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"
)
EXAM_ITEM_RE = re.compile(
    r"指标\s*(\d)\s*[:：]\s*(.+?)\s*[,，]\s*要求\s*[:：]\s*(.+?)\s*[,，]\s*"
    r"当前\s*[:：]\s*(.+?)\s*[,，]\s*结果\s*[:：]\s*"
    r"(未通过|通过|未完成|已完成|未达标|达标|完成)"
)
# ★ 19.16.52：站点结果词不统一——音乐乌托邦写「完成！/未完成！」，也有站点写「达标/未达标」。
#    长词放前面避免前缀抢匹配；pass 判定改为查词集，不再只认「通过」。
_EXAM_PASS_WORDS = {"通过", "已完成", "完成", "达标"}
# ★ 站点实际写的是「17天21小时」（有「小」）——旧正则写成 `\d+\s*时` 永远匹配不上，PT时间这类简版考核一直解析不出来
EXAM_LEFT_RE = re.compile(r"离新人考核结束还有\s*(\d+)\s*天\s*(\d+)\s*小?时")
# 简版（PT时间等）：`上传： 已通过` / `下载： 未通过` / `魔力: 已通过`（标签可能不带「量/值」）
EXAM_SIMPLE_RE = re.compile(
    r"(上传量|下载量|魔力值|做种积分|做种时间|分享率|上传|下载|魔力|积分)"
    r"\s*[:：]\s*(已通过|未通过)"
)
SITE_FREE_RE = re.compile(
    r"全站\s*\[?\s*Free\s*\]?[^0-9]{0,40}?"
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*~\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})",
    re.IGNORECASE,
)


def _amount(text: Any) -> Tuple[Optional[float], str]:
    """把 '30 GB' / '3000' / '30 Hour' / '7,890.60 Hour' 拆成 (数值, 单位)。取不到返回 (None, '')。"""
    s = _to_text(text)
    m = re.search(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z%]{0,6})", s)
    if not m:
        return None, ""
    try:
        return float(m.group(1).replace(",", "")), (m.group(2) or "").strip()
    except (TypeError, ValueError):
        return None, ""


def to_gb(value: Any, unit: str = "") -> Optional[float]:
    """把带单位的大小换算成 GB（只认字节单位；其他单位原值返回）。"""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    u = (unit or "").strip().upper()
    if u in ("", "GB", "G", "GIB", "GBYTES"):
        return v
    if u in ("KB", "K"):
        return v / (1024 ** 2)
    if u in ("MB", "M"):
        return v / 1024.0
    if u in ("TB", "T"):
        return v * 1024.0
    if u in ("PB", "P"):
        return v * 1024.0 * 1024.0
    if u in ("B",):
        return v / (1024 ** 3)
    return v


def parse_site_free(raw: Any) -> Optional[Dict[str, Any]]:
    """解析「全站 Free 生效中！时间：A ~ B」→ {on, start, end, days_left}。"""
    text = _to_text(raw)
    if "全站" not in text or "Free" not in text:
        return None
    m = SITE_FREE_RE.search(text)
    if not m:
        return None
    start, end = m.group(1), m.group(2)
    days = None
    try:
        e = time.mktime(time.strptime(end, "%Y-%m-%d %H:%M:%S"))
        days = round((e - time.time()) / 86400.0, 2)
    except (ValueError, OverflowError):
        pass
    return {"on": bool(days is None or days > 0), "start": start, "end": end, "days_left": days}


# ── ★ 5.7.0：JS/API 类站点的考核（站点后台接口直接给结构化考核）────────────
#   YemaPT 这类站首页是 JS 单页应用，HTML 里只有空壳 → 网页解析永远读不到；
#   但它的 `/api/user/profile` 直接返回 examTask{taskName,beginTime,endTime,itemList[]}。
#   通道表里配 ``exam_api: {path, field, metrics}`` 即可（采集层只认表）。
EXAM_METRIC_LABELS = {
    "promotionuploadamount": "上传增量",
    "promotiondownloadamount": "下载增量",
    "promotionupload": "上传增量",
    "promotiondownload": "下载增量",
    "promotionbonus": "魔力增量",
    "promotionpoint": "积分增量",
    "promotionseedtime": "做种时间增量",
    "promotionseedingcount": "做种数增量",
}


def _fmt_bytes(value: Any) -> str:
    """字节 → 人读字符串（`32212254720` → `30 GB`）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    for unit, div in (("TB", 1024.0 ** 4), ("GB", 1024.0 ** 3), ("MB", 1024.0 ** 2), ("KB", 1024.0), ("B", 1.0)):
        if abs(v) >= div or unit == "B":
            got = v / div
            txt = f"{got:.2f}".rstrip("0").rstrip(".")
            return f"{txt} {unit}"
    return ""


def parse_exam_task(raw: Any, metrics: Any = None) -> Optional[Dict[str, Any]]:
    """解析接口式考核对象 → **与 ``parse_exam`` 完全同一 schema**（前端不用分支）。

    YemaPT ``/api/user/profile`` → ``data.examTask``:
    ``{taskName, status, beginTime, endTime, completedCount, requiredCount, itemList:[{metric, targetValue, currentValue, isCompleted}]}``
    单位为**字节**；`metric` 由通道表的 ``metrics`` 映射成中文标签。
    """
    if not isinstance(raw, dict):
        return None
    items_raw = raw.get("itemList")
    if not raw.get("taskName") and not items_raw:
        return None
    labels = dict(EXAM_METRIC_LABELS)
    if isinstance(metrics, dict):
        labels.update({str(k).strip().lower(): str(v) for k, v in metrics.items() if str(k).strip()})
    out: Dict[str, Any] = {
        "name": str(raw.get("taskName") or ""),
        "start": str(raw.get("beginTime") or ""),
        "end": str(raw.get("endTime") or ""),
        "days_left": None,
        "items": [],
        "source": "api",
    }
    for it in items_raw or []:
        if not isinstance(it, dict):
            continue
        metric = str(it.get("metric") or "").strip()
        tgt, cur = it.get("targetValue"), it.get("currentValue")
        try:
            gb_req = float(tgt) / (1024.0 ** 3)
        except (TypeError, ValueError):
            gb_req = None
        try:
            gb_cur = float(cur) / (1024.0 ** 3)
        except (TypeError, ValueError):
            gb_cur = None
        item: Dict[str, Any] = {
            "idx": "",
            "label": labels.get(metric.lower(), metric or "指标"),
            "req": _fmt_bytes(tgt),
            "cur": _fmt_bytes(cur),
            "pass": bool(it.get("isCompleted")),
            "req_num": gb_req,
            "cur_num": gb_cur,
            "unit": "GB",
        }
        if gb_req is not None:
            item["req_gb"] = gb_req
            item["cur_gb"] = gb_cur
            item["short_gb"] = max(0.0, round(gb_req - (gb_cur or 0.0), 3))
        out["items"].append(item)
    if out["end"] and out["days_left"] is None:
        try:
            e = time.mktime(time.strptime(out["end"], "%Y-%m-%d %H:%M:%S"))
            out["days_left"] = round((e - time.time()) / 86400.0, 2)
        except (ValueError, OverflowError):
            pass
    out["failed"] = [i["label"] for i in out["items"] if not i.get("pass")]
    out["all_pass"] = bool(out["items"]) and not out["failed"]
    out["active"] = bool(out["all_pass"] is False and out["items"])
    if out["days_left"] is not None and out["days_left"] <= 0:
        out["ended"] = True
        out["active"] = False
    return out


def parse_exam_rule(bar: Any, rule: Any, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """★ 5.8.0：**规则式考核** —— 站点不给考核区块，但官方标准是**固定阈值**时，
    用白名单接口里的自己数据推算（馒头：上传>30G / 下载>15G / 魔力>6000，注册后 30 天）。

    ★ 合规性：数据全部来自**官方 API 白名单端点**（``/member/profile``），不读网页会话。
    ``rule`` 来自通道表 ``exam_rule``；``bar`` 是采集归一后的用户栏（含 created）。
    """
    if not isinstance(bar, dict) or not isinstance(rule, dict):
        return None
    metas = rule.get("metrics") or []
    if not metas:
        return None
    now = time.time() if now is None else float(now)
    out: Dict[str, Any] = {
        "name": str(rule.get("name") or "新手考核"),
        "start": str(bar.get("created") or ""),
        "end": "",
        "days_left": None,
        "items": [],
        "source": "api-rule",
    }
    win = rule.get("window_days")
    if out["start"] and win:
        try:
            s = time.mktime(time.strptime(out["start"], "%Y-%m-%d %H:%M:%S"))
            e = s + float(win) * 86400.0
            out["start"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s))
            out["end"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e))
            out["days_left"] = round((e - now) / 86400.0, 2)
        except (ValueError, OverflowError, TypeError):
            pass

    def _mk(label, cur_n, tgt_n, ok, req_h, bytes_unit):
        item: Dict[str, Any] = {
            "idx": "",
            "label": label,
            "req": req_h,
            "cur": _fmt_bytes(cur_n) if bytes_unit else ("" if cur_n is None else f"{cur_n:g}"),
            "pass": bool(ok),
            "req_num": tgt_n,
            "cur_num": cur_n,
            "unit": "GB" if bytes_unit else "",
        }
        if tgt_n is not None and cur_n is not None:
            if bytes_unit:
                item["req_gb"] = tgt_n / (1024.0 ** 3)
                item["cur_gb"] = cur_n / (1024.0 ** 3)
                item["short_gb"] = max(0.0, round(item["req_gb"] - item["cur_gb"], 3))
            else:
                item["short_num"] = max(0.0, tgt_n - cur_n)
        return item

    for i, m in enumerate(metas, 1):
        if not isinstance(m, dict):
            continue
        field = str(m.get("field") or "")
        bytes_unit = str(m.get("unit") or "bytes") == "bytes"
        try:
            cur_n = float(bar.get(field))
        except (TypeError, ValueError):
            cur_n = None
        try:
            tgt_n = float(m.get("target"))
        except (TypeError, ValueError):
            tgt_n = None
        op = str(m.get("op") or ">")
        ok = cur_n is not None and tgt_n is not None
        if ok:
            ok = {
                ">": cur_n > tgt_n,
                ">=": cur_n >= tgt_n,
                "<": cur_n < tgt_n,
                "<=": cur_n <= tgt_n,
            }.get(op, cur_n > tgt_n)
        item = _mk(str(m.get("label") or field), cur_n, tgt_n, ok, str(m.get("target_h") or ""), bytes_unit)
        item["idx"] = str(i)
        out["items"].append(item)

    # 附加安全线（复合条件，如馒头「注冊未満 30 天下載>10G 且分享率<0.3 → 直接禁用」）
    g = rule.get("guard")
    if isinstance(g, dict):
        try:
            cur_n = float(bar.get(str(g.get("field") or "ratio")))
        except (TypeError, ValueError):
            cur_n = None
        try:
            when_cur = float(bar.get(str(g.get("when_field") or "")))
            when_gt = float(g.get("when_gt"))
            triggered = when_cur > when_gt
        except (TypeError, ValueError):
            triggered = False
        try:
            mn = float(g.get("min"))
        except (TypeError, ValueError):
            mn = None
        ok = not (triggered and cur_n is not None and mn is not None and cur_n < mn)
        item = _mk(
            str(g.get("label") or "安全线"),
            None if triggered else cur_n,
            None,
            ok,
            str(g.get("hint") or ""),
            False,
        )
        item["cur"] = "" if cur_n is None else f"{cur_n:g}"
        item["pass"] = bool(ok)
        item["idx"] = str(len(out["items"]) + 1)
        out["items"].append(item)

    out["failed"] = [i["label"] for i in out["items"] if not i.get("pass")]
    out["all_pass"] = bool(out["items"]) and not out["failed"]
    out["active"] = bool(out["all_pass"] is False and out["items"])
    if out["days_left"] is not None and out["days_left"] <= 0:
        out["ended"] = True
        out["active"] = False
    return out


def parse_exam(raw: Any) -> Optional[Dict[str, Any]]:
    """解析 NexusPHP「新手考核 / 新人进站考核」区块。

    两种版式都吃：
    1) 4 指标表：`名称：X | 时间：A ~ B` + `指标N：标签, 要求：R, 当前：C, 结果：通过/未通过`；
    2) 简版：`离新人考核结束还有 X天Y时` + `上传量：已通过` 这类逐项。

    ★ 19.16.52：结果词兼容「完成！/未完成！/达标/未达标」；
    区块识别不再依赖「考核」二字（星陨阁叫「三年练气」）。
    解析不出返回 None（不猜）。
    """
    text = _to_text(raw)
    flat = re.sub(r"\s*\n\s*", " ", text)
    # ★ 19.16.52：星陨阁考核名「三年练气」整页无「考核」二字 → 旧硬门直接漏判。
    #    改为「有名称+时间窗口 或 有指标行」即视为考核区块，不再依赖「考核」字面。
    if not EXAM_WINDOW_RE.search(flat) and not EXAM_ITEM_RE.search(flat) and "考核" not in text:
        return None
    out: Dict[str, Any] = {
        "name": "",
        "start": "",
        "end": "",
        "days_left": None,
        "items": [],
    }
    m = EXAM_WINDOW_RE.search(flat)
    if m:
        out["name"] = m.group(1).strip(" |｜")
        out["start"], out["end"] = m.group(2), m.group(3)
    for mm in EXAM_ITEM_RE.finditer(flat):
        req_v, req_u = _amount(mm.group(3))
        cur_v, cur_u = _amount(mm.group(4))
        unit = req_u or cur_u
        item: Dict[str, Any] = {
            "idx": mm.group(1),
            "label": mm.group(2).strip(),
            "req": mm.group(3).strip(),
            "cur": mm.group(4).strip(),
            "pass": mm.group(5) in _EXAM_PASS_WORDS,
            "req_num": req_v,
            "cur_num": cur_v,
            "unit": unit,
        }
        if unit and unit.upper() in ("KB", "K", "MB", "M", "GB", "G", "GIB", "TB", "T", "PB", "P", "B"):
            item["req_gb"] = to_gb(req_v, unit)
            item["cur_gb"] = to_gb(cur_v, unit)
            item["short_gb"] = max(
                0.0, round((item["req_gb"] or 0.0) - (item["cur_gb"] or 0.0), 3)
            )
        elif req_v is not None:
            item["short_num"] = max(0.0, req_v - (cur_v or 0.0))
        out["items"].append(item)
    left = EXAM_LEFT_RE.search(flat)
    if left:
        out["days_left"] = round(int(left.group(1)) + int(left.group(2)) / 24.0, 2)
        for mm in EXAM_SIMPLE_RE.finditer(flat):
            out["items"].append(
                {
                    "idx": "",
                    "label": mm.group(1),
                    "req": "",
                    "cur": "",
                    "pass": mm.group(2) == "已通过",
                }
            )
    if out["end"] and out["days_left"] is None:
        try:
            e = time.mktime(time.strptime(out["end"], "%Y-%m-%d %H:%M:%S"))
            out["days_left"] = round((e - time.time()) / 86400.0, 2)
        except (ValueError, OverflowError):
            pass
    if not out["items"] and not out["end"] and out["days_left"] is None:
        return None
    out["failed"] = [i["label"] for i in out["items"] if not i.get("pass")]
    out["all_pass"] = bool(out["items"]) and not out["failed"]
    out["active"] = bool(out["all_pass"] is False and out["items"])
    if out["days_left"] is not None and out["days_left"] <= 0:
        out["ended"] = True
        out["active"] = False
    out["site_free"] = parse_site_free(text)
    return out


def _norm_title(text: Any) -> frozenset:
    """标题归一化：小写、去 [组名]、非字母数字/汉字都当分隔符、去年代 → 词集合。"""
    s = str(text or "").lower()
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", s)
    s = re.sub(r"\b(19[0-9]{2}|20[0-9]{2})\b", " ", s)
    return frozenset(t for t in s.split() if len(t) > 1)


def title_match(a: Any, b: Any) -> bool:
    """两个标题是否同一 Release（处理「点 vs 空格」「站上带年代」这类差异）。

    规则：① 归一化后词集合完全相同 → 是；② Jaccard ≥ 0.8 → 是；
    ③ 弱一些但重叠过半且双方都不是空 → 交/并 ≥ 0.5。绝不靠猜。
    """
    sa, sb = _norm_title(a), _norm_title(b)
    if not sa or not sb:
        return False
    if sa == sb:
        return True
    inter = len(sa & sb)
    union = len(sa | sb)
    if union <= 0:
        return False
    j = inter / union
    return j >= 0.8 or (inter >= 3 and j >= 0.5)


# 实时数据缓存上限 TTL：只是给冷层一个上限，真正的新鲜度由 LiveStats.ttl 自判。
LIVE_CACHE_TTL = 7200.0


class _LiveCache:
    """LiveStats 的实时数据缓存：优先走插件的 TierCache（分层、跨热重载存活）。

    旧版是纯内存 dict → 每次插件热重载都清空 → 下次看门狗/页面刷新又真抓一遍
    （实测一天 120 次重载，把每站的实时抓取放大了几十倍）。
    拿不到分层缓存时自动退化为本地 dict，行为与旧版一致。
    """

    def __init__(self, tier: Any = None) -> None:
        self._tc = tier
        self._mem: Dict[str, Dict[str, Any]] = {}

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        key = str(key)
        if self._tc is not None:
            try:
                val = self._tc.get(key, LIVE_CACHE_TTL)
                if isinstance(val, dict):
                    return dict(val)
            except Exception:  # noqa: BLE001
                pass
        v = self._mem.get(key)
        return dict(v) if isinstance(v, dict) else None

    def __setitem__(self, key: str, value: Dict[str, Any]) -> None:
        if not isinstance(value, dict):
            return
        key = str(key)
        self._mem[key] = dict(value)
        if self._tc is not None:
            try:
                self._tc.set(key, dict(value), LIVE_CACHE_TTL)
            except Exception:  # noqa: BLE001
                pass

    def pop(self, key: str, default: Any = None) -> Any:
        key = str(key)
        val = self._mem.pop(key, None)
        if self._tc is not None:
            try:
                self._tc.delete(key)
            except Exception:  # noqa: BLE001
                pass
        return (dict(val) if isinstance(val, dict) else default)


class LiveStats:
    """站点实时数据 + 采样历史（速率/净增/告警判定）。"""

    def __init__(self, plugin: Any, ttl: float = DEFAULT_TTL) -> None:
        self._plugin = plugin
        self.ttl = float(ttl or DEFAULT_TTL)
        # ★ 3.7.1：实时数据缓存改为分层（内存热层 + FileCache 冷层），跨热重载存活。
        _tier = None
        try:
            _factory = getattr(plugin, "live_cache", None)
            if callable(_factory):
                _tier = _factory()
        except Exception:  # noqa: BLE001
            _tier = None
        self._cache: Any = _LiveCache(_tier)
        # ★ 19.10.26：页面级单飞锁 → KeyLocks（按 URL 分键，有界）；
        #   失败冷却 → Cooldown（原手写 dict 存「到期时刻」，且**过期条目永不清理**）。
        self._locks = cacheops.KeyLocks("live.page", max_entries=256)
        self._cooldown = cacheops.Cooldown("live.cool", ttl=FAIL_COOLDOWN_MAX, max_entries=256)
        # 连续失败次数：有界（站点数 × 页数）且语义是「计数」不是「缓存」，故意留裸 dict ——
        # 套 TTLCache 会给它加一个原本没有的过期语义（久未重试的站点会从慢退避重新开始）。
        self._fail_count: Dict[str, int] = {}
        self._samples: Dict[str, List[List[float]]] = {}
        self._loaded = False
        self._leech: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._pv_block: Dict[str, float] = {}
        self._pv_loaded = False
        # ★ 19.2.0：后台「预热」状态 —— 读路径永不抓取，过期/未命中只排队一次刷新。
        self._refresh_pending: set = set()
        self._refresh_lock: Any = threading.RLock()
        # ★ 19.2.2：后台刷新的「完成事件」表 —— 限时真抓(get_bounded)据此最多等一次刷新。
        self._refresh_events: Dict[str, threading.Event] = {}
        # 「新手考核」总开关（由 插件设置 → 考核 控制；关则不解析考核块）
        self.exam_enabled = False

    # ---------------------------------------------------------------- 抓取
    def _log(self, msg: str, level: str = "info") -> None:
        try:
            self._plugin._log(f"[站点实时] {msg}", level)
        except Exception:  # noqa: BLE001
            pass

    def _site(self, site_id: int) -> Any:
        try:
            return self._plugin._get_site(int(site_id))
        except Exception:  # noqa: BLE001
            return None

    def _get_text(self, site_id: int, page: str, kind: str = "live") -> Tuple[str, Optional[str], int]:
        """抓一页正文。返回 (text, error, status)。

        ★ 3.38.0：站点请求**只出自采集模块**（``collect.http``）——这里只是一层兼容壳，
        配额闸门 / 熔断 / 编码 / PV 拦截页识别全在采集模块里做（唯一出口）。
        """
        c = getattr(self._plugin, "collect", None)
        if c is not None:
            try:
                res = c.site(int(site_id)).page(page, kind=str(kind or "live"), ttl=0.0)
                if res.ok:
                    return res.text, None, int(res.status or 200)
                return "", res.error or "抓取失败", int(res.status or 0)
            except Exception as err:  # noqa: BLE001
                return "", f"采集模块异常: {err}", 0
        # 采集模块不可用（极早启动阶段）→ 不自行发请求（唯一出口纪律）
        return "", "采集模块不可用", 0

    def _exam_from_rule(self, site_id: int, site: Any, bar: Any = None) -> Optional[Dict[str, Any]]:
        """★ 5.8.0：**规则式考核** —— 站点不给考核区块、但官方标准是固定阈值时，
        用**官方 API 白名单字段**推算（馒头：上传>30G/下载>15G/魔力>6000，注册后 30 天）。

        数据源＝``/member/profile``（官方明确允许第三方调用），**不读网页会话 → 合规**。
        """
        try:
            try:
                from . import collect as _C  # noqa: WPS433
            except ImportError:
                import collect as _C  # type: ignore  # noqa: WPS433
            rule = _C.exam_rule(site) if hasattr(_C, "exam_rule") else {}
        except Exception:  # noqa: BLE001
            rule = {}
        if not isinstance(rule, dict) or not rule.get("metrics"):
            return None
        if bar is None:
            c = getattr(self._plugin, "collect", None)
            if c is None:
                return None
            try:
                bar = c.site(int(site_id)).user_bar(force=True)
            except Exception:  # noqa: BLE001
                return None
        if not isinstance(bar, dict) or not bar.get("ok"):
            return None
        try:
            return parse_exam_rule(bar, rule)
        except Exception:  # noqa: BLE001
            return None

    def _exam_from_api(self, site_id: int, site: Any) -> Optional[Dict[str, Any]]:
        """★ 5.7.0：从站点**后台接口**读考核（JS 单页站专用；通道表 ``exam_api`` 驱动）。

        例：YemaPT 首页是 JS 空壳，但 ``GET /api/user/profile``（带站点 cookie）
        直接返回 ``data.examTask``。读不到/没配 → None（不猜）。
        """
        try:
            try:
                from . import collect as _C  # noqa: WPS433
            except ImportError:
                import collect as _C  # type: ignore  # noqa: WPS433
            ep = _C.exam_api(site) if hasattr(_C, "exam_api") else {}
        except Exception:  # noqa: BLE001
            ep = {}
        if not isinstance(ep, dict) or not ep:
            return None
        path = str(ep.get("path") or "").strip()
        if not path:
            return None
        if path.startswith("http"):
            url = path
        else:
            base = str(getattr(site, "url", "") or f"https://{getattr(site, 'domain', '')}")
            try:
                from urllib.parse import urlsplit  # noqa: WPS433

                sp = urlsplit(base)
                root = f"{sp.scheme}://{sp.netloc}" if sp.scheme else base.rstrip("/")
            except Exception:  # noqa: BLE001
                root = base.rstrip("/")
            url = f"{root}/{path.lstrip('/')}"
        c = getattr(self._plugin, "collect", None)
        if c is None:
            return None
        try:
            res = c.http.text(int(site_id), url, kind="exam", ttl=1800.0)
        except Exception:  # noqa: BLE001
            return None
        if not getattr(res, "ok", False):
            return None
        try:
            payload = json.loads(getattr(res, "text", "") or "{}")
        except Exception:  # noqa: BLE001
            return None
        field = str(ep.get("field") or "examTask")
        node = payload.get(field) if isinstance(payload, dict) else None
        if node is None and isinstance(payload, dict):
            inner = payload.get("data")
            if isinstance(inner, dict):
                node = inner.get(field)
        return parse_exam_task(node, ep.get("metrics"))

    def fetch_user_details(self, site_id: int, uid: int) -> Dict[str, Any]:
        """抓 ``userdetails.php?id=…`` → 等级 / 做种积分 / 入站时间（★ 19.11.18 抄 PTD）。

        首页用户栏不印等级的站（多数 NPHP 模板）只能从详情页「等级」行认。
        失败返回空 dict（**不抛出**）；走同一 PV 预算与页面缓存（kind="live"）。
        """
        try:
            if not site_id or not uid:
                return {}
            page = "/userdetails.php?id=%d" % int(uid)
            text, err, _st = self._get_text(int(site_id), page, kind="live")
            if err or not text:
                return {}
            return parse_user_details(text) or {}
        except Exception:  # noqa: BLE001
            return {}

    def _fetch_once(self, site_id: int, page: str = DEFAULT_PAGE) -> Dict[str, Any]:
        """真抓一次（无缓存）。返回 {ok, ...}；异常一律 ok=False（绝不抛出）。"""
        site = self._site(site_id)
        if not site:
            return {"ok": False, "error": "站点不存在"}
        # ★ 3.42.0：API 鉴权站（馒头）→ 走站点 API（x-api-key），不抓网页用户栏
        _c = getattr(self._plugin, "collect", None)
        try:
            _api = bool(_c is not None and _c.is_api_site(int(site_id)))
        except Exception:  # noqa: BLE001
            _api = False
        if _api:
            try:
                bar = _c.site(int(site_id)).user_bar(force=True)
            except Exception as err:  # noqa: BLE001
                return {"ok": False, "error": f"API 抓取异常: {err}"}
            if not bar.get("ok"):
                return {"ok": False, "error": bar.get("error") or "API 抓取失败"}
            out = {
                "ok": True,
                "site_id": int(site_id),
                "url": "api:/member/profile",
                "status": 200,
                "ts": time.time(),
                "source": "api",
            }
            # ★ 15.16.2：``ratio_inf``（下载=0 → 分享率「无限」）也带上，供前端显示 ∞
            # ★ 17.2.2：``hr``（页头 H&R 计数事实，API 站没有这栏 → None）
            for _k in ("uid", "ratio", "ratio_inf", "upload", "download", "seeding", "leeching", "bonus", "bonus_per_hour", "logged_in", "hr"):
                out[_k] = bar.get(_k)
            # ★ 19.11.18：API 站的等级是**数字 id**（叶PT data.level / 馒头 data.role），
            #   抄 PTD 的表反查名字；没表的站不把数字当名字展示（不猜）
            try:
                from .level_req import api_level_name, reqs_for_domain  # noqa: WPS433
                _dom = str(getattr(site, "domain", "") or "")
                _nm = api_level_name(bar.get("level"), reqs_for_domain(_dom))
                if _nm:
                    out["level"] = _nm
                    out["src"] = {"level": "api"}
            except Exception:  # noqa: BLE001
                pass
            # ★ 19.11.21：入站时间（馒头 data.createdDate → normalize 的 created）——
            #   升级要求 interval 门槛的输入；_fill_level_next 读的是 join_time。
            _created = bar.get("created")
            if _created:
                out["join_time"] = str(_created)
                out.setdefault("src", {})["join_time"] = "api"
            out["fields"] = [
                _k
                for _k in ("uid", "ratio", "upload", "download", "bonus")
                if bar.get(_k) not in (None, 0.0, "")
            ]
            # ★ 5.7.0：API 站的考核（通道表 exam_api）也一并读
            try:
                if bool(getattr(self, "exam_enabled", False)):
                    _ex = self._exam_from_api(int(site_id), site)
                    if not _ex:
                        # ★ 5.8.0：没有接口式考核 → 试官方规则推算（白名单字段）
                        _ex = self._exam_from_rule(int(site_id), site, bar)
                    if _ex:
                        out["exam"] = _ex
            except Exception:  # noqa: BLE001
                pass
            return out
        # ★ 3.38.0：PV 记账与预算闸门已内置在采集模块（collect.http），这里不再重复
        base = (getattr(site, "url", "") or f"https://{getattr(site, 'domain', '')}").rstrip("/")
        text, err, status = self._get_text(site_id, page, kind="leeching")
        if err:
            if "访问次数已达上限" in str(err):
                return {"ok": False, "pv_limited": True, "error": err, "status": status}
            return {"ok": False, "error": err, "status": status}
        url = f"{base}/{str(page or DEFAULT_PAGE).lstrip('/')}"
        parsed = parse_user_bar(text)
        got = [k for k, v in parsed.items() if v not in (None, 0.0)]
        if not got:
            return {"ok": False, "error": "用户栏未解析出字段（可能未登录/模板不同）", "status": status}
        out = {"ok": True, "site_id": int(site_id), "url": url, "status": status, "ts": time.time()}
        out.update(parsed)
        out["fields"] = got
        # ★ 19.11.18：等级抄 PTD —— 首页用户栏不印等级的站（carpt/hdtime/cyanbug 实测
        #   皆如此），补抓 userdetails.php 的「等级」行（<img title> 口径）。
        #   顺路带回做种积分/入站时间（升级要求的输入）。一次抓取、同一 PV 预算，失败不碍事。
        #   ★ 详情页是**权威源**：只要 uid 在就抓，抓到就覆盖用户栏正则的结果
        #   （真机 PT时间 实测用户栏正则把导航「个人中心」当过等级；行头结构可靠得多）。
        if out.get("uid"):
            try:
                det = self.fetch_user_details(site_id, int(out["uid"]))
                src = out.setdefault("src", {})
                if det.get("level"):
                    out["level"] = det["level"]
                    if "level" not in out.setdefault("fields", []):
                        out.setdefault("fields", []).append("level")
                    src["level"] = "details"
                elif out.get("level"):
                    src["level"] = "userbar"
                for _k in ("seeding_bonus", "join_time"):
                    if det.get(_k) is not None:
                        out[_k] = det[_k]
                        src[_k] = "details"
            except Exception:  # noqa: BLE001
                pass
        try:
            if bool(getattr(self, "exam_enabled", False)):
                exam = parse_exam(text)
                if not exam:
                    # ★ 5.7.0：网页读不到 → 试试站点后台接口（JS 单页站）
                    exam = self._exam_from_api(int(site_id), site)
                if not exam:
                    # ★ 5.8.0：也没有接口 → 试官方规则推算
                    exam = self._exam_from_rule(int(site_id), site)
            else:
                exam = None
        except Exception:  # noqa: BLE001
            exam = None
        if exam:
            out["exam"] = exam
        return out

    def leeching(self, site_id: int, force: bool = False) -> Dict[str, Any]:
        """抓「正在下载」列表（带促销标记）→ {ok, uid, rows, url}。

        供「下载量异常增长 → 清除非免费下载种」使用。短缓存（LEECH_TTL）避免连环请求。
        """
        if not site_id:
            return {"ok": False, "error": "缺少 site_id"}
        key = str(int(site_id))
        now = time.time()
        hit = self._leech.get(key)
        if hit and not force and (now - float(hit[0])) < LEECH_TTL:
            return dict(hit[1])
        live = self.get(site_id)
        uid = live.get("uid")
        if not uid:
            text, err, _st = self._get_text(site_id, DEFAULT_PAGE, kind="live")
            uid = parse_uid(text) if not err else None
        if not uid:
            res = {"ok": False, "error": "未解析出 uid"}
            self._leech[key] = (now, res)
            return dict(res)
        # ★ 19.16.53：依次试 老端点 → AJAX 端点 → 详情页兜底；老端点 404 不再直接判失败。
        #   kind 口径沿用原实现：前两个走 live，详情页走 leeching（避免改动 PV 配额分类）。
        pages = (
            (LEECH_PAGE.format(uid=int(uid)), "live"),
            (LEECH_PAGE_AJAX.format(uid=int(uid)), "live"),
            (LEECH_PAGE_ALT.format(uid=int(uid)), "leeching"),
        )
        rows: List[Dict[str, Any]] = []
        page = pages[0][0]
        any_ok = False
        last_err = ""
        status = 0
        for cand, kind in pages:
            txt, err2, status = self._get_text(site_id, cand, kind=kind)
            if err2:
                last_err = err2
                if "访问次数已达上限" in str(err2):
                    break
                continue
            any_ok = True
            got = parse_leeching_rows(txt)
            if got:
                rows = got
                page = cand
                break
        if not any_ok and not rows:
            if "访问次数已达上限" in str(last_err):
                self._pv_block_site(int(site_id), str(last_err))
            res = {"ok": False, "error": last_err or "下载中列表端点均不可用", "uid": int(uid),
                   "pv_limited": "访问次数已达上限" in str(last_err)}
            self._leech[key] = (now, res)
            return dict(res)
        res = {
            "ok": True,
            "uid": int(uid),
            "page": page,
            "rows": rows,
            "ts": time.time(),
        }
        self._leech[key] = (now, res)
        return dict(res)

    # ---------------------------------------------------------------- 访问上限
    def _load_pv(self) -> None:
        if self._pv_loaded:
            return
        self._pv_loaded = True
        try:
            data = slot_callbacks(self._plugin, "live_pv_block")[0]()
        except Exception:  # noqa: BLE001
            data = None
        if isinstance(data, dict):
            now = time.time()
            for k, v in data.items():
                try:
                    ts = float(v)
                except (TypeError, ValueError):
                    continue
                if ts > now:
                    self._pv_block[str(k)] = ts

    def pv_blocked_until(self, site_id: int) -> float:
        """该站点因「每日访问上限」被封到的绝对时间戳（0 = 未封）。"""
        self._load_pv()
        return float(self._pv_block.get(str(int(site_id)), 0.0) or 0.0)

    def _pv_block_site(self, site_id: int, reason: str = "访问次数已达上限") -> float:
        self._load_pv()
        until = next_day_ts()
        self._pv_block[str(int(site_id))] = until
        try:
            slot_callbacks(self._plugin, "live_pv_block")[1](value=dict(self._pv_block))
        except Exception:  # noqa: BLE001
            pass
        self._log(
            f"站点 {site_id} {reason}（今日已用完配额）→ 暂停抓取至 "
            f"{time.strftime('%m-%d %H:%M', time.localtime(until))}",
            "warning",
        )
        return until

    def cached(self, site_id: int) -> Dict[str, Any]:
        """★ 17.2.2：**只读**缓存命中（绝不触发抓取）。

        供健康自检等「零外部请求」路径读取最近一次实时快照（含 ``hr`` 页头 H&R 计数）。
        没有命中/没有该站 → 空 dict。
        """
        try:
            key = str(int(site_id))
        except (TypeError, ValueError):
            return {}
        hit = self._cache.get(key)
        return dict(hit) if isinstance(hit, dict) else {}

    def get_cached_or_warm(self, site_id: int) -> Dict[str, Any]:
        """★ 19.2.0：纯缓存读（绝不阻塞抓取）—— UI 秒开用。

        - 命中且新鲜（age < ttl）→ 原样返回并标 cached；
        - 命中但过期 → 返回**旧值** + cached / stale / age_s，并触发后台刷新；
        - 未命中 → 返回 ok=False + warming=True，并触发后台刷新。

        真正的抓取由 request_refresh（后台 daemon 线程、single-flight、尊重 ttl / 冷却 / PV）
        或既有的周期 worker（block=True 路径）完成。

        ★★ 铁律：本方法（纯缓存读）**只服务人看的 UI**。任何**后端决策 / 写路径 / AI 真值读**
        必须走 ``get()``（block=True / force 语义）或 ``snapshot(block=True)``，绝不调用本方法。
        """
        try:
            sid = int(site_id)
        except (TypeError, ValueError):
            sid = 0
        if not sid:
            return {"ok": False, "error": "缺少 site_id"}
        key = str(sid)
        hit = self._cache.get(key)
        if isinstance(hit, dict) and hit:
            age = max(0.0, time.time() - float(hit.get("_at", 0) or 0))
            out = dict(hit)
            out["cached"] = True
            if age < self.ttl:
                return out
            out["stale"] = True
            out["age_s"] = round(age, 1)
            self.request_refresh(sid)
            return out
        self.request_refresh(sid)
        return {"ok": False, "warming": True, "stale": True}

    def get_bounded(self, site_id: int, max_wait: float = 10.0,
                    page: str = DEFAULT_PAGE) -> Dict[str, Any]:
        """★ 19.2.2：**限时真抓** —— 给 AI 入口缺省读用（UI 仍走纯缓存）。

        - 命中且新鲜（age < ttl）→ 直接回缓存值（标 cached）；
        - 否则发起 / 搭上一次后台刷新并最多等 max_wait 秒：
          · 等到新值（缓存 _at 变新）→ 回**新值**（真值）；
          · 没等到 → 回上次缓存值 + cached/stale/age_s/warming
            （无缓存则 ok=False + warming=True）。
        ★ 绝不长时间挂起调用方（上限就是 max_wait）。

        ★★ 铁律：本方法只服务「AI 缺省读」这一次**限时**真抓；纯缓存读走
        get_cached_or_warm，不限时真抓走 get（block=True / force）。
        """
        try:
            sid = int(site_id)
        except (TypeError, ValueError):
            sid = 0
        if not sid:
            return {"ok": False, "error": "缺少 site_id"}
        key = str(sid)
        hit = self._cache.get(key)
        if isinstance(hit, dict) and hit:
            age = max(0.0, time.time() - float(hit.get("_at", 0) or 0))
            if age < self.ttl:
                out = dict(hit)
                out["cached"] = True
                return out
        _old_at = float((hit or {}).get("_at", 0) or 0)
        _t0 = time.time()
        _started, ev = self._refresh_begin(sid, page=page)
        _new0 = self._cache.get(key)
        if isinstance(_new0, dict) and _new0 and float(_new0.get("_at", 0) or 0) > _old_at:
            # 起刷新前刚好有别的刷新完成 → 直接用新值（不等）
            out = dict(_new0)
            out["cached"] = False
            out["waited_s"] = 0.0
            return out
        try:
            _mw = max(0.0, float(max_wait or 0.0))
        except (TypeError, ValueError):
            _mw = 0.0
        if ev is not None and _mw > 0:
            ev.wait(_mw)
        waited = round(time.time() - _t0, 1)
        hit2 = self._cache.get(key)
        if isinstance(hit2, dict) and hit2:
            _at2 = float(hit2.get("_at", 0) or 0)
            out = dict(hit2)
            if _at2 > _old_at:
                out["cached"] = False
                out["waited_s"] = waited
                return out
            out["cached"] = True
            out["stale"] = True
            out["age_s"] = round(max(0.0, time.time() - _at2), 1)
            out["warming"] = True
            out["waited_s"] = waited
            return out
        return {"ok": False, "warming": True, "stale": True, "waited_s": waited}

    def _refresh_begin(self, site_id: int,
                       page: str = DEFAULT_PAGE) -> Tuple[bool, Optional[threading.Event]]:
        """★ 19.2.2：发起 / 搭上一次后台刷新 → (本次是否新起线程, 完成事件)。

        同一站点已在刷 → 复用**同一个** Event（调用方可等它，不会重复排队 / 双抓）；
        否则新建 Event 并起一个 daemon 线程调用 self.get(sid, force=False)
        （不带 force ⇒ 天然尊重 ttl / 失败冷却 / PV 闸门）。
        worker 的 finally 里 pop 掉事件并 set()。
        """
        try:
            sid = int(site_id)
        except (TypeError, ValueError):
            return False, None
        if not sid:
            return False, None
        key = str(sid)
        with self._refresh_lock:
            ev = self._refresh_events.get(key)
            if ev is not None:
                return False, ev
            ev = threading.Event()
            self._refresh_events[key] = ev
            self._refresh_pending.add(key)

        def _worker() -> None:
            try:
                self.get(sid, force=False, page=page)
            except Exception as err:  # noqa: BLE001
                self._log(f"站点 {sid} 后台刷新失败：{err}", "debug")
            finally:
                with self._refresh_lock:
                    self._refresh_pending.discard(key)
                    self._refresh_events.pop(key, None)
                ev.set()

        try:
            threading.Thread(
                target=_worker, name="mf-live-warm-" + str(sid), daemon=True
            ).start()
        except Exception as err:  # noqa: BLE001
            with self._refresh_lock:
                self._refresh_pending.discard(key)
                self._refresh_events.pop(key, None)
            ev.set()
            self._log(f"站点 {sid} 后台刷新线程启动失败：{err}", "debug")
            return False, None
        return True, ev

    def request_refresh(self, site_id: int, page: str = DEFAULT_PAGE) -> bool:
        """★ 19.2.0：single-flight 后台刷新 —— 不阻塞调用方。

        同一站点已在刷 → 返回 False（不重复排队）；否则起线程并返回 True。
        ★ 19.2.2：实现搬进 _refresh_begin（同时暴露完成事件供 get_bounded 等待）。
        """
        started, _ev = self._refresh_begin(site_id, page=page)
        return bool(started)

    def get(self, site_id: int, force: bool = False, page: str = DEFAULT_PAGE) -> Dict[str, Any]:
        """带缓存 + single-flight 的实时数据。抓不到时**返回上次成功值并标记 stale**。"""
        if not site_id:
            return {"ok": False, "error": "缺少 site_id"}
        key = str(int(site_id))
        now = time.time()
        until = self.pv_blocked_until(int(site_id))
        if until > now:
            hit0 = self._cache.get(key)
            if hit0:
                out = dict(hit0)
                out.update({
                    "cached": True,
                    "stale": True,
                    "pv_limited": True,
                    "error": "站点每日访问次数已达上限",
                })
                return out
            return {
                "ok": False,
                "pv_limited": True,
                "error": "站点每日访问次数已达上限",
                "until": until,
            }
        hit = self._cache.get(key)
        if hit and not force and (now - float(hit.get("_at", 0))) < self.ttl:
            out = dict(hit)
            out["cached"] = True
            return out
        if not force and self._cooldown.hot(key):
            if hit:
                out = dict(hit)
                out.update({"cached": True, "stale": True, "error": out.get("error") or "冷却中"})
                return out
            return {"ok": False, "error": "冷却中"}
        lock = self._locks.get(key)
        with lock:
            hit = self._cache.get(key)
            if hit and not force and (time.time() - float(hit.get("_at", 0))) < self.ttl:
                out = dict(hit)
                out["cached"] = True
                return out
            res = self._fetch_once(int(site_id), page=page)
            res["_at"] = time.time()
            if res.get("ok"):
                self._cooldown.clear(key)
                self._fail_count.pop(key, None)
                self._cache[key] = res
                self._push_sample(key, res)
                self._save_samples()
            else:
                _n = self._fail_count.get(key, 0) + 1
                self._fail_count[key] = _n
                _delay = min(FAIL_COOLDOWN * (2 ** (_n - 1)), FAIL_COOLDOWN_MAX)
                self._cooldown.mark(key, ttl=_delay)
                if res.get("pv_limited"):
                    self._pv_block_site(int(site_id), str(res.get("error") or "访问次数已达上限"))
                else:
                    _msg = f"站点 {site_id} 实时数据抓取失败：{res.get('error')}（第 {_n} 次，退避 {int(_delay)}s）"
                    self._log(_msg, "warning" if _n <= FAIL_LOG_AFTER else "debug")
                if hit:  # 回退上次成功值（标记 stale）
                    out = dict(hit)
                    out.update({"cached": True, "stale": True, "error": res.get("error")})
                    return out
            return dict(res)

    def warm_all(self, site_ids: Any, min_interval: float = 300.0) -> Dict[str, Any]:
        """★ 19.2.0：对一批站点触发**后台预热**，整体按时间戳节流。

        用 TierCache 的 live_warm_ts 记上次预热时刻：距上次 < min_interval
        → 整个调用跳过（skipped = 全部站点）；否则对每个站点 request_refresh
        （single-flight：已在刷的计 skipped）。返回 started / skipped / ts。
        """
        ids: List[int] = []
        for raw in site_ids or []:
            try:
                sid = int(raw)
            except (TypeError, ValueError):
                continue
            if sid and sid not in ids:
                ids.append(sid)
        now = time.time()
        _iv = float(min_interval or 0.0)
        _ttl = max(3600.0, _iv * 2.0)
        tc = None
        try:
            factory = getattr(self._plugin, "live_cache", None)
            if callable(factory):
                tc = factory()
        except Exception:  # noqa: BLE001
            tc = None
        last = 0.0
        if tc is not None:
            try:
                last = float(tc.get("live_warm_ts", _ttl) or 0.0)
            except Exception:  # noqa: BLE001
                last = 0.0
        if last and (now - last) < _iv:
            return {"started": [], "skipped": ids, "ts": last}
        if tc is not None and ids:
            try:
                tc.set("live_warm_ts", now, _ttl)
            except Exception:  # noqa: BLE001
                pass
        started: List[int] = []
        skipped: List[int] = []
        for sid in ids:
            if self.request_refresh(sid):
                started.append(sid)
            else:
                skipped.append(sid)
        return {"started": started, "skipped": skipped, "ts": now}

    # ---------------------------------------------------------------- 采样历史
    def _load_samples(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            data = cache_get(self._plugin, "live", "live_samples", CACHE_TTL_HISTORY)
        except Exception:  # noqa: BLE001
            data = None
        if isinstance(data, dict):
            for k, rows in data.items():
                if isinstance(rows, list):
                    cleaned: List[List[float]] = []
                    for row in rows[-SAMPLE_MAX:]:
                        if isinstance(row, (list, tuple)) and len(row) >= 6:
                            try:
                                cleaned.append([float(x) for x in row[:6]])
                            except (TypeError, ValueError):
                                continue
                    if cleaned:
                        self._samples[str(k)] = cleaned

    def _save_samples(self) -> None:
        cache_set(self._plugin, "live", "live_samples",
                  {k: v[-SAMPLE_MAX:] for k, v in self._samples.items()}, CACHE_TTL_HISTORY)

    def _push_sample(self, key: str, res: Dict[str, Any]) -> None:
        self._load_samples()
        row = [
            float(res.get("ts") or time.time()),
            float(res.get("upload") or 0.0),
            float(res.get("download") or 0.0),
            float(res.get("seeding") or 0.0),
            float(res.get("leeching") or 0.0),
            float(res.get("bonus") or 0.0),
        ]
        rows = self._samples.setdefault(key, [])
        # 相邻采样若站点数据没变（同一秒/完全一致）就跳过，避免速率被"零间隔"污染
        if rows and row[0] - rows[-1][0] < 30:
            rows[-1] = row
        else:
            rows.append(row)
        if len(rows) > SAMPLE_MAX:
            del rows[: len(rows) - SAMPLE_MAX]

    def history(self, site_id: int) -> List[List[float]]:
        self._load_samples()
        return list(self._samples.get(str(int(site_id)), []))

    def rates(self, site_id: int, window: float = RATE_WINDOW_SEC) -> Dict[str, Any]:
        """按采样历史算速率/净增（窗口内首末两点差）。"""
        rows = self.history(site_id)
        out = {
            "ok": False, "span_sec": 0.0, "samples": len(rows),
            "up_bps": 0.0, "down_bps": 0.0, "up_mb_min": 0.0, "down_mb_min": 0.0,
            "d_up": 0.0, "d_down": 0.0, "d_bonus": 0.0,
        }
        if len(rows) < 2:
            return out
        last = rows[-1]
        cutoff = last[0] - float(window or RATE_WINDOW_SEC)
        first = rows[0]
        for row in rows:
            if row[0] >= cutoff:
                first = row
                break
        span = float(last[0] - first[0])
        if span <= 0:
            return out
        d_up = float(last[1] - first[1])
        d_down = float(last[2] - first[2])
        d_bonus = float(last[5] - first[5])
        out.update({
            "ok": True, "span_sec": span, "samples": len(rows),
            "d_up": d_up, "d_down": d_down, "d_bonus": d_bonus,
            "up_bps": max(0.0, d_up / span), "down_bps": max(0.0, d_down / span),
            "up_mb_min": max(0.0, d_up / span) * 60.0 / (1024 ** 2),
            "down_mb_min": max(0.0, d_down / span) * 60.0 / (1024 ** 2),
        })
        return out

    # ---------------------------------------------------------------- 监控判定
    def evaluate(
        self,
        site_id: int,
        cfg: Optional[Dict[str, Any]] = None,
        live: Optional[Dict[str, Any]] = None,
        local_managed: Optional[int] = None,
    ) -> Dict[str, Any]:
        """产出告警列表（纯函数式判断，不做任何写操作）。"""
        cfg = cfg or {}
        live = live if live is not None else self.get(site_id)
        rates = self.rates(site_id)
        alerts: List[Dict[str, Any]] = []
        if not live.get("ok"):
            if live.get("pv_limited"):
                alerts0 = [{
                    "kind": "pv_limit",
                    "level": "warn",
                    "text": (
                        "站点「每日访问次数已达上限」→ 已暂停抓取（含刷流浏览）至明日凌晨；"
                        "说明抓得太频，建议拉长选种/采样间隔"
                    ),
                }]
                return {"ok": False, "alerts": alerts0, "level": "warn", "rates": rates, "live": live}
            return {"ok": False, "alerts": [], "rates": rates, "live": live}

        # ★ 19.10.39：API 站（野马PT 这类没有 mybonus.php 的站）解析层恒给
        #   bonus_per_hour=None，前端「魔力/时」拿 Number(null||0) 就画成 0 —— 看着像取数失败。
        #   这里用采样窗口里的**真实魔力增量**折算补上，并标 source 区分「站点自报」与「本地实测」。
        #   ★ 取不到就保持 None（窗口太短 / 期间兑换过 → 速率口径已坏），绝不假装成 0。
        live = apply_observed_rate(live, rates)

        # ① 下载量增长（唯一真危险信号：免费种不吃下载）
        thr_mb = float(cfg.get("download_alert_mb") or 50.0)
        down_mb_min = float(rates.get("down_mb_min") or 0.0)
        if rates.get("ok") and down_mb_min >= thr_mb:
            alerts.append({
                "kind": "download_rising",
                "level": "warn",
                "text": (
                    f"下载量在涨：近 {rates['span_sec'] / 60:.0f} 分钟 "
                    f"+{rates['d_down'] / (1024 ** 3):.2f}GB（≈{down_mb_min:.1f}MB/分钟）"
                    f"—— 可能有非免费/促销过期的种在跑"
                ),
            })
        # ② 分享率低于目标线
        tgt = float(cfg.get("ratio_target") or 0.0)
        ratio = live.get("ratio")
        if tgt > 0 and ratio is not None and float(ratio) < tgt:
            need = tgt * float(live.get("download") or 0.0) - float(live.get("upload") or 0.0)
            alerts.append({
                "kind": "ratio_low",
                "level": "warn",
                "text": (
                    f"分享率 {float(ratio):.3f} < 目标 {tgt:.2f}"
                    + (f"，还差 {max(0.0, need) / (1024 ** 3):.1f}GB 上传" if need > 0 else "")
                ),
            })
        # ③ 魔力够档（可提醒去兑换）
        bonus = float(live.get("bonus") or 0.0)
        if bonus >= 2000:
            alerts.append({
                "kind": "bonus_ready",
                "level": "info",
                "text": f"当前魔力 {bonus:.0f} ≥ 2000，可兑换 10GB 上传（留够考核余量再换）",
            })
        elif bonus >= 1200:
            alerts.append({
                "kind": "bonus_ready",
                "level": "info",
                "text": f"当前魔力 {bonus:.0f} ≥ 1200，可兑换 5GB 上传（留够考核余量再换）",
            })
        # ④ 站点视角做种数 vs 本地托管数
        if local_managed is not None and live.get("seeding") is not None:
            try:
                site_seed = int(live.get("seeding") or 0)
                local_seed = int(local_managed or 0)
            except (TypeError, ValueError):
                site_seed = local_seed = 0
            if local_seed >= 5 and site_seed * 2 < local_seed:
                alerts.append({
                    "kind": "seeding_mismatch",
                    "level": "warn",
                    "text": f"站内只认 {site_seed} 个做种，本地托管 {local_seed} 个 → 可能有种子未 announce/被暂停",
                })
        # ⑤ 新手考核：有未通过项（临期 → warn，否则 info）
        exam = live.get("exam") or {}
        if exam.get("items"):
            failed = [i for i in exam.get("items") or [] if not i.get("pass")]
            if failed:
                left = exam.get("days_left")
                detail = "、".join(
                    f"{i.get('label')}({i.get('cur') or '?'}→{i.get('req') or '?'})" for i in failed
                )
                alerts.append(
                    {
                        "kind": "exam_fail",
                        "level": "warn" if (left is not None and float(left) <= 5) else "info",
                        "text": f"新手考核有 {len(failed)} 项未通过：{detail}"
                        + (f"（剩 {float(left):.1f} 天）" if left is not None else ""),
                    }
                )
        level = "info"
        for a in alerts:
            if a.get("level") == "warn":
                level = "warn"
                break
        return {"ok": True, "alerts": alerts, "level": level, "rates": rates, "live": live}

    def snapshot(
        self,
        site_id: int,
        cfg: Optional[Dict[str, Any]] = None,
        local_managed: Optional[int] = None,
        force: bool = False,
        block: bool = True,
        wait: Optional[float] = None,
    ) -> Dict[str, Any]:
        """实时数据 + 速率 + 告警 的组合快照（供 API 展示/看门狗使用）。

        ★ 19.2.0：block=False 时 live 走**纯缓存读**（get_cached_or_warm，绝不阻塞；
        过期/未命中只排队后台补），rates/alerts 照常计算；worker 路径保持 block=True
        （继续真抓 = 天然的预热器）。
        ★ 19.2.2：wait 非 None 时优先 —— wait>0 走 get_bounded（限时真抓），
        wait<=0 走 get_cached_or_warm（纯缓存）。
        """
        if wait is not None:
            try:
                _w = float(wait)
            except (TypeError, ValueError):
                _w = 0.0
            live = (self.get_bounded(site_id, max_wait=_w) if _w > 0
                    else self.get_cached_or_warm(site_id))
        elif block:
            live = self.get(site_id, force=force)
        else:
            live = self.get_cached_or_warm(site_id)
        ev = self.evaluate(site_id, cfg=cfg, live=live, local_managed=local_managed)
        return {
            # ★ 19.10.39：必须用 ev["live"] —— evaluate 可能补了实测时魔（apply_observed_rate
            #   返回新 dict），这里若还用外层的 live，兜底结果会被静默丢掉（曾经就踩了）。
            "live": ev.get("live") or live,
            "rates": ev.get("rates") or {},
            "alerts": ev.get("alerts") or [],
            "level": ev.get("level") or "ok",
        }
