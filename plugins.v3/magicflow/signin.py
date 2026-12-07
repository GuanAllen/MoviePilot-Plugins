"""魔流 · 站点签到 / 模拟登录（3.6.0）。

借鉴 MoviePilot「站点自动签到」插件（thsrite / autosignin）的做法：
  · 通用签到 = 带站点 Cookie GET `attendance.php`（NexusPHP 访问即签到）；
  · 结果识别 = 未登录（密码框 / login.php）→ Cookie 失效；
              命中 `已签|签到已得|签到成功|每日签到` → 成功（或今日已签）；
  · 通用登录 = 带 Cookie GET 站点首页做「模拟登录」保活，并按结果刷新 MoviePilot 站点数据；
  · 失败文案命中「重试关键词」（默认 `错误|失败`）→ **当天延后重试**（默认只补 1 次，间隔 ~20~30 分钟），
    且重试同样吃 PV 闸门（预算/熔断/当日上限）——不搞隔壁那种「失败立刻再打一次」；
  · Cookie 失效 → 发 `PluginAction site_refresh`，让站点自动登录去刷 Cookie（同隔壁）；
  · 专用处理器（21 个站）的请求也要过采集模块的配额闸门（`collect.budget`）；
  · 站点多选：想签几个签几个（`signin_sites` / `signin_login_sites`）；
  · 结果按「日期 × 站点」落库（保留 7 天），前端出状态表。

比它更省的地方：
  · 命中站点「每日访问上限（PV）」→ 该站当日不再尝试（免得越试越锁）；
  · 同一站当天已成功签到 → 不再重复请求（一天最多 1 次请求/站）；
  · API 类站点（如馒头）没有 attendance 页 → 直接标记「不支持」，不浪费请求。
  · ★ 7.17.0 账号保活：站点「多久不登入删号」规则（``sites/keepalive_presets.py``）→ 只**如实显示**
    站点记录的最后登入时间 + 剩余天数，到点提醒；插件是第三方工具（站点口径**不算登入**），
    **不替主人保活**（馒头：第三方工具间接存取也不算登入，保活得主人用浏览器/官方 App 亲自登）。
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .collect import parse_signin
from .persistence import OperationItem
from .sites.keepalive_presets import keepalive_rule
from .sitestore import slot_callbacks

SIGNIN_PAGE = "attendance.php"
KEEP_DAYS = 7

# ★ 7.17.0 账号保活（站点「多久不登入删号」规则）——
#   只**如实显示**站点记录的最后登入时间 + 剩余天数，并到点提醒；
#   绝不替主人「保活」：站点口径是「第三方工具间接存取不算登入」。
KEEPALIVE_KEY = "signin_keepalive"
KEEPALIVE_TTL = 6 * 3600.0        # 快照有效期（保活是「天」粒度，没必要勤刷）
DEFAULT_QUEUE = 5
# ★ 失败重试（按我们的 PV 节奏，不是隔壁的「失败立刻再打」）：
#   - 每天每站最多 2 次尝试（首次 + 1 次重试）→ 与 collect.KIND_DAY_CAP["signin"] 对齐；
#   - 两次之间至少隔 RETRY_GAP 分钟（再叠 0~RETRY_JITTER 分钟抖动），错峰不扎堆。
RETRY_KEY = "signin_retry"
RETRY_MAX_ATTEMPTS = 2
RETRY_GAP_MINUTES = 20.0
RETRY_JITTER_MINUTES = 10.0

LOGIN_HINT_RE = re.compile(
    r"login\.php|takelogin\.php|type=[\"']password[\"']|name=[\"']password[\"']",
    re.I,
)
SIGNED_RE = re.compile(r"签到已得\s*([0-9][0-9,]*(?:\.[0-9]+)?)")
# ★ 19.2.3：与 collect.parse_signin 口径对齐（补「今日已签到/无需再签」等）
SIGNED_TEXTS = (
    "已签到", "签到已得", "每日签到", "签到成功", "簽到成功", "已经签到", "已签",
    "今日已签到", "今天已签到", "无需再签",
)
PV_LIMIT_RE = re.compile(r"访问次数已达上限|已达今日上限|每日访问次数|今日访问")
API_SITE_DOMAINS = ("m-team", "mteam", "api.")
# ★ 19.17.24：站点故障降噪——HTTP 5xx（522/503/502…）且监护室确认该站抢救中 →
#   记 skipped（不刷红/不告警/不排重试），提示带「已抢救 N 小时」。两道门槛缺一不可：
#   只有 5xx 但监护室说站点正常 → 照常报失败；监护室说抢救但本次是 Cookie 失效 → 照常报。
_HTTP_5XX_RE = re.compile(r"HTTP\s*5\d\d|HTTP\s*=\s*5\d\d|\b(?:50[0-9]|51[0-9]|52[0-9]|53[0-9]|54[0-9])\b", re.I)
_RESCUE_CACHE_MAX_AGE = 12 * 3600.0   # 抢救状态缓存最旧 12h 才采信（超过就不拿旧状态误判）


def _now_date() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _parse_site_dt(value: Any) -> Optional[float]:
    """站点返回的本地时间串（`2026-09-29 14:00:51`）→ epoch；解析不了 → None。"""
    s = str(value or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except Exception:  # noqa: BLE001
            continue
    return None


def _site_name(site: Any, site_id: Any) -> str:
    return str(getattr(site, "name", "") or getattr(site, "domain", "") or site_id)


def _norm_site_url(*cands: Any) -> str:
    """站点登入入口归一：带 scheme 原样用，纯域名补 ``https://``，全空返回 ""。

    ★ 只拼站点根地址，**不带任何凭据**（19.2.4 账号保活「去登录」按钮 / 通知入口用）。
    ★ MP 站点登记表里 ``url`` 与 ``domain`` 两种形态都有（馒头实测 domain 就是
      ``https://kp.m-team.cc/``）→ 不判 scheme 会拼出 ``https://https://…``。
    """
    for cand in cands:
        text = str(cand or "").strip()
        if not text:
            continue
        return text if text.lower().startswith(("http://", "https://")) else "https://" + text
    return ""


class SigninEngine:
    """站点签到 / 模拟登录引擎（无状态；结果落插件数据）。"""

    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin

    # ---------------------------------------------------------------- 基础
    def _log(self, msg: str, level: str = "info") -> None:
        try:
            self._plugin._log(f"[签到] {msg}", level)
        except Exception:  # noqa: BLE001
            pass

    def _site(self, site_id: Any) -> Any:
        try:
            return self._plugin._get_site(int(site_id))
        except Exception:  # noqa: BLE001
            return None

    # ---------------------------------------------------- 专用处理器（5.1.0）
    def _handler(self, site: Any) -> Any:
        """按域名匹配站点专用处理器（命中返回类，否则 None）。"""
        if not site:
            return None
        try:
            from . import signin_sites  # noqa: WPS433
        except Exception as err:  # noqa: BLE001
            self._log(f"签到处理器包不可用：{err}", "warning")
            return None
        url = str(getattr(site, "url", "") or getattr(site, "domain", "") or "")
        try:
            return signin_sites.find(url)
        except Exception as err:  # noqa: BLE001
            self._log(f"匹配签到处理器失败（{url}）：{err}", "debug")
            return None

    def _site_ctx(self, site: Any) -> Dict[str, Any]:
        """构造处理器要的站点信息字典（与 autosignin 的 site_info 同键）。"""
        def _s(key: str) -> str:
            return str(getattr(site, key, "") or "").strip()

        timeout = int(getattr(site, "timeout", 0) or 0)
        ctx = {
            "id": getattr(site, "id", None),
            "name": _s("name"),
            "url": _s("url"),
            "domain": _s("domain"),
            "cookie": _s("cookie"),
            "ua": _s("ua"),
            "token": _s("token"),
            "apikey": _s("apikey"),
            "proxy": bool(getattr(site, "proxy", 0)),
            "render": bool(getattr(site, "render", 0)),
            "timeout": timeout or None,
        }
        # ★ API 通道信息（馒头 x-api-key / 叶PT Authorization）：处理器可直接用
        try:
            from .collect import api_base, api_channel, is_api_site  # noqa: WPS433

            ctx["api_base"] = api_base(site)
            tname, cfg = api_channel(site)
            ctx["api_channel"] = tname
            ctx["api_auth"] = dict((cfg or {}).get("auth") or {})
            ctx["is_api_site"] = is_api_site(site)
        except Exception as err:  # noqa: BLE001
            self._log(f"构造 API 通道信息失败：{err}", "debug")
        return ctx

    def _run_handler(self, kind: str, site: Any, handler: Any, site_id: Any, name: str) -> Dict[str, Any]:
        """调用专用处理器并落库。★ 请求同样过配额闸门（闸门拒了就不发）。"""
        ctx = self._site_ctx(site)
        hname = getattr(handler, "__name__", "handler")
        # ★ 19.10.47：配额按**动作**分桶。旧版一律用 "signin" 桶 → 当天签到已用满 2 次
        #   （``KIND_DAY_CAP = {"signin": 2}``）时，连**保活登录**都会被拒成「未执行」，
        #   于是登录结果永远停在上一次的旧记录上（YemaPT 曾因此看不出 cookie 失效）。
        #   登录走 "login" 桶：该 kind 未设日上限，且与签到互不挤占。
        _cap_kind = "signin" if kind == "sign" else "login"
        allow, why = self._budget_allow(site_id, _cap_kind)
        if not allow:
            return self._store_result(kind, site_id, name, False, f"[专用] 未执行：{why}", skipped=True, handler=hname)
        try:
            fn = handler().signin if kind == "sign" else handler().login
            ok, msg = fn(ctx)
        except Exception as err:  # noqa: BLE001
            ok, msg = False, f"{'签到' if kind == 'sign' else '模拟登录'}失败：{err}"
            # ★ 19.17.24：站点故障（5xx + 监护室抢救中）→ 跳过不告警
            down = self._site_down_skip(kind, site_id, site, name, str(err))
            if down is not None:
                return down
        self._budget_spend(site_id, _cap_kind)
        msg = str(msg or ("成功" if ok else "失败"))
        return self._store_result(kind, site_id, name, bool(ok), f"[专用] {msg}", handler=hname)

    def _site_down_skip(self, kind: str, site_id: Any, site: Any, name: str,
                        err: Any) -> Optional[Dict[str, Any]]:
        """★ 站点故障降噪：HTTP 5xx + 监护室确认抢救中 → skipped（不刷红/不告警/不重试）。

        只认「外部站点挂了」这一种：必须是 HTTP 5xx，且监护室（savept.icu）缓存里
        明确把这个域名列为抢救中。Cookie 失效、解析失败、2xx 内容异常一概不走这里。
        返回落好的 skipped 行；不满足条件返回 None（调用方照旧记失败）。
        """
        if not _HTTP_5XX_RE.search(str(err or '')):
            return None
        rescue = None
        try:
            fn = getattr(self._plugin, 'anniv_rescue_of', None)
            if callable(fn):
                rescue = fn(getattr(site, 'domain', '') or '', name,
                            max_age=_RESCUE_CACHE_MAX_AGE)
        except Exception:  # noqa: BLE001
            rescue = None
        if not rescue:
            return None
        hours = int(rescue.get('rescue_hours') or 0)
        last = str(rescue.get('last_normal') or '')
        msg = '站点故障暂跳过（监护室抢救中'
        if hours:
            msg += f'已 {hours} 小时'
        if last:
            msg += f'，最后正常 {last}'
        msg += '）；站点恢复后自动继续'
        self._log(f'{name} 站点故障跳过：{err}', 'debug')
        return self._store_result(kind, site_id, name, False, msg, skipped=True)

    def _get_text(self, site_id: Any, page: str, kind: str = "signin") -> Tuple[str, Optional[str], int]:
        """抓站点页（★ 3.38.0：站点请求只出自采集模块 collect，配额/熔断都在那边）。"""
        c = getattr(self._plugin, "collect", None)
        if c is not None:
            try:
                res = c.site(int(site_id)).page(page, kind=str(kind or "signin"), ttl=0.0)
                if res.ok:
                    return res.text, None, int(res.status or 200)
                return "", res.error or "抓取失败", int(res.status or 0)
            except Exception as err:  # noqa: BLE001
                return "", f"采集模块异常: {err}", 0
        live = getattr(self._plugin, "_live", None)
        if live is not None:
            try:
                return live._get_text(int(site_id), page)
            except Exception as err:  # noqa: BLE001
                return "", f"请求失败: {err}", 0
        return "", "站点抓取组件不可用", 0

    @staticmethod
    def _is_api_site(site: Any) -> bool:
        host = f"{getattr(site, 'domain', '') or ''} {getattr(site, 'url', '') or ''}".lower()
        return any(k in host for k in API_SITE_DOMAINS)

    @staticmethod
    def _collect_is_api(site: Any) -> bool:
        """采集模块口径的「API 鉴权站」（看站点配置里鉴权字段是否真有值）。"""
        try:
            from .collect import is_api_site  # noqa: WPS433

            return bool(is_api_site(site))
        except Exception:  # noqa: BLE001
            return False

    # ---------------------------------------------------------------- 账号保活
    def keepalive_snapshot(self) -> Dict[str, Any]:
        """上次算好的保活快照（只读插件数据，**零请求**；给面板 / 健康自检用）。"""
        try:
            d = slot_callbacks(self._plugin, KEEPALIVE_KEY)[0]() or {}
        except Exception:  # noqa: BLE001
            d = {}
        return d if isinstance(d, dict) else {}

    def _keepalive_fill_urls(self, rows: List[Dict[str, Any]]) -> None:
        """给保活快照行补 ``url``（旧快照没这个字段；面板「去登录」/通知入口都要它）。

        只补缺的、只拼站点根地址、**不碰任何凭据**；``_list_sites()`` 走 MP 站点登记表缓存，
        一次调用即可，不产生额外站点请求。
        """
        need = [r for r in rows if isinstance(r, dict)]
        if not need:
            return
        urls: Dict[int, str] = {}
        try:
            for item in self._plugin._list_sites() or []:
                try:
                    _sid = int(item.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                _url = _norm_site_url(item.get("url"), item.get("domain"))
                if _sid and _url:
                    urls[_sid] = _url
        except Exception as err:  # noqa: BLE001
            self._log(f"保活入口取站点地址失败：{err}", "debug")
            return
        for row in need:
            try:
                _sid = int(row.get("site_id") or 0)
            except (TypeError, ValueError):
                _sid = 0
            # 站点清单优先；没有就用行里已有的地址归一（顺带修旧快照的 https://https:// 拼错）
            row["url"] = urls.get(_sid) or _norm_site_url(row.get("url"), row.get("domain"))

    def keepalive_check(self, force: bool = False) -> Dict[str, Any]:
        """账号保活：站点记录的最后登入/浏览 → 距「不登入删号」还剩几天。

        ★ 只做「如实显示」：插件是第三方工具，按站点口径**不计入登入**，
          保活必须主人亲自用浏览器 / 官方 App 完成。
        ★ 省请求：快照 KEEPALIVE_TTL 内直接复用；站点档案走采集模块缓存（TTL 300s）。
        ★ 旧快照（19.2.4 之前落库的）没有 ``url`` 字段 → 用一次站点清单补齐「登入入口」，
          否则面板上「去登录」要等 6h 快照过期才出现。
        """
        snap = self.keepalive_snapshot()
        try:
            if snap.get("sites"):
                self._keepalive_fill_urls(list(snap.get("sites") or []))
        except Exception as err:  # noqa: BLE001
            self._log(f"保活入口补齐失败：{err}", "debug")
        if (
            not force
            and snap.get("sites") is not None
            and (time.time() - float(snap.get("ts") or 0.0)) < KEEPALIVE_TTL
        ):
            return snap
        rows: List[Dict[str, Any]] = []
        for item in self._plugin._list_sites() or []:
            try:
                sid = int(item.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if not sid:
                continue
            rule = keepalive_rule(str(item.get("domain") or item.get("url") or ""))
            if not rule:
                continue
            site = self._site(sid)
            name = str(item.get("name") or rule.get("name") or sid)
            row: Dict[str, Any] = {
                "site_id": sid,
                "site_name": name,
                "domain": str(getattr(site, "domain", "") or item.get("domain") or ""),
                # ★ 入口：面板/通知/健康自检里的「去登录」直接跳这里（MP 站点登记表的 url；
                #   缺了才回落 __list_sites 的 url / domain）。只放站点地址、不带任何凭据。
                "url": _norm_site_url(
                    getattr(site, "url", ""), item.get("url"), item.get("domain"),
                    getattr(site, "domain", ""),
                ),
                "keep_days": int(rule.get("keep_days") or 0),
                "archived_days": int(rule.get("archived_days") or 0),
                "warn_days": int(rule.get("warn_days") or 7),
                "exempt": str(rule.get("exempt") or ""),
                "agent": str(rule.get("agent") or ""),
                "rule_url": str(rule.get("rule_url") or ""),
                "rule_note": str(rule.get("note") or ""),
                "last_login": "",
                "last_browse": "",
                "last_seen": "",
                "last_seen_kind": "",
                "days_since": None,
                "days_left": None,
                "warn": False,
                "level": "unknown",
            }
            bar: Dict[str, Any] = {}
            try:
                c = getattr(self._plugin, "collect", None)
                if c is not None and (c.is_api_site(sid) or self._is_api_site(site)):
                    bar = c.site(sid).user_bar(force=force) or {}
            except Exception as err:  # noqa: BLE001
                self._log(f"保活检查读取「{name}」档案失败：{err}", "debug")
                bar = {}
            if bar.get("ok"):
                ll = str(bar.get("last_login") or "")
                lb = str(bar.get("last_browse") or "")
                row["last_login"], row["last_browse"] = ll, lb
                cands = [(
                    _parse_site_dt(ll), "登入", ll,
                ), (
                    _parse_site_dt(lb), "浏览", lb,
                )]
                cands = [x for x in cands if x[0]]
                if cands:
                    # ★ 保守：取**更早**的一次（站点到底按哪个字段算「不登入」未公开，宁可早提醒）
                    ts0, kind0, txt0 = min(cands, key=lambda x: float(x[0]))  # type: ignore[arg-type]
                    row["last_seen"], row["last_seen_kind"] = str(txt0), str(kind0)
                    days = max(0.0, (time.time() - float(ts0)) / 86400.0)  # type: ignore[arg-type]
                    row["days_since"] = int(days)
                    row["days_left"] = max(0, int(round(float(row["keep_days"]) - days)))
                    row["warn"] = row["days_left"] <= int(row["warn_days"])
                    row["level"] = "warn" if row["warn"] else "ok"
            rows.append(row)
        out: Dict[str, Any] = {
            "ts": time.time(),
            "sites": rows,
            "warnings": [r for r in rows if r.get("warn")],
        }
        try:
            slot_callbacks(self._plugin, KEEPALIVE_KEY)[1](value=out)
        except Exception as err:  # noqa: BLE001
            self._log(f"保活快照落库失败：{err}", "debug")
        return out


    def _refresh_site(self, site: Any, seconds: int = 0) -> None:
        """告诉 MoviePilot「这个站刚访问成功」→ 顺带刷新站点数据/在线状态。"""
        domain = str(getattr(site, "domain", "") or "")
        if not domain:
            return
        try:
            from app.db.site_oper import SiteOper  # noqa: WPS433

            SiteOper().success(domain=domain, seconds=int(seconds or 0))
        except Exception as err:  # noqa: BLE001
            self._log(f"刷新站点状态失败（{domain}）：{err}", "debug")

    # ---------------------------------------------------------------- 记录
    def records(self) -> Dict[str, Any]:
        try:
            data = slot_callbacks(self._plugin, "signin_records")[0]() or {}
        except Exception:  # noqa: BLE001
            data = {}
        return data if isinstance(data, dict) else {}

    def _save_records(self, data: Dict[str, Any]) -> None:
        # 只留最近 KEEP_DAYS 天
        try:
            keep = sorted([str(k) for k in data.keys()])[-KEEP_DAYS:]
            data = {k: data[k] for k in keep}
        except Exception:  # noqa: BLE001
            pass
        try:
            slot_callbacks(self._plugin, "signin_records")[1](value=data)
        except Exception as err:  # noqa: BLE001
            self._log(f"签到结果落库失败：{err}", "warning")

    def _store_result(
        self,
        kind: str,
        site_id: Any,
        site_name: str,
        ok: bool,
        message: str,
        bonus: Optional[float] = None,
        skipped: bool = False,
        handler: Optional[str] = None,
        na: bool = False,
    ) -> Dict[str, Any]:
        row = {
            "ok": bool(ok),
            "message": str(message or ""),
            "ts": time.time(),
            "time": datetime.now().strftime("%H:%M:%S"),
            "skipped": bool(skipped),
        }
        if na:
            # ★ 7.17.0：「不适用」（API 鉴权站无签到/登录页）——不参与「今日已成功」的保留逻辑，
            #   否则旧版误报的「模拟登录成功」会粘一天，看不到如实文案。
            row["na"] = True
        if handler:
            row["handler"] = str(handler)
        row["site_id"] = site_id
        row["site_name"] = site_name
        if bonus:
            row["bonus"] = float(bonus)
        # ★ 先把「今天已成功过」的历史读出来：**成功记录不被后来的失败/上限盖掉**
        try:
            _prev = ((self.records().get(_now_date(), {}) or {}).get(str(site_id), {}) or {}).get(kind) or {}
        except Exception:  # noqa: BLE001
            _prev = {}
        if _prev.get("ok") and not ok and not na:
            # 今日该动作已经成功过：本次结果（常见：配额/次数上限、又试了一次）不当失败，保留成功
            self._log(f"{site_name} 今日已成功，忽略本次结果：{message}", "debug")
            if "Cookie" in str(message):
                try:
                    self._trigger_site_refresh(site_id)
                except Exception:  # noqa: BLE001
                    pass
            keep = dict(_prev)
            keep["attempt"] = str(message or "")[:160]
            keep["attempt_time"] = datetime.now().strftime("%H:%M:%S")
            return keep
        # ★ Cookie/密钥失效 → 发 site_refresh（同隔壁），让站点自动登录去刷 Cookie
        if not ok and ("Cookie 已失效" in str(message) or "密钥/Cookie 已失效" in str(message)):
            try:
                self._trigger_site_refresh(site_id)
            except Exception:  # noqa: BLE001
                pass
        try:
            data = self.records()
            day = data.setdefault(_now_date(), {})
            site_row = day.setdefault(str(site_id), {})
            site_row[kind] = row
            site_row["site_name"] = site_name
            self._save_records(data)
        except Exception as err:  # noqa: BLE001
            self._log(f"签到记录写入失败：{err}", "debug")
        return row

    def already_done(self, kind: str, site_id: Any) -> Optional[Dict[str, Any]]:
        """今天这个站这个动作是否已成功过（成功才跳过；失败允许重试）。"""
        try:
            row = (self.records().get(_now_date(), {}).get(str(site_id), {}) or {}).get(kind) or {}
        except Exception:  # noqa: BLE001
            return None
        return row if row.get("ok") else None

    # ---------------------------------------------------------------- 签到
    def checkin(self, site_id: Any) -> Dict[str, Any]:
        site = self._site(site_id)
        name = _site_name(site, site_id)
        if not site:
            return {"site_id": site_id, "site_name": name, "ok": False, "message": "站点不存在"}
        # ② 站点专用处理器（HDSky OCR / U2 随机 / CHD·HDChina 表单 / 叶PT Altcha …）
        h = self._handler(site)
        # ① API 鉴权站（馒头）：站点口径「第三方工具间接存取不算登入」→ 如实说「不支持」。
        #   ★ 7.19.0：仅当**没有专用处理器**、或处理器自己声明 `api_no_signin`（馒头）时才短路；
        #   有「能签到」的专用处理器的站（叶PT 走 openApi checkIn + Altcha）优先走处理器。
        if (self._collect_is_api(site) or self._is_api_site(site)) and (
            h is None or bool(getattr(h, "api_no_signin", False))
        ):
            return self._store_result("sign", site_id, name, False, "不支持签到（API 鉴权站）", skipped=True, na=True)
        if h is not None:
            return self._run_handler("sign", site, h, site_id, name)
        text, err, status = self._get_text(site_id, SIGNIN_PAGE)
        if not text:
            err_s = str(err or ("HTTP %s" % status))
            # ★ 配额类（次数上限/预算不足）是「今天不再试」，不是签到失败 → 标 skipped（不刷红）
            if any(k in err_s for k in ("已达上限", "预算不足", "每日访问次数", "今日访问")):
                return self._store_result("sign", site_id, name, False, f"未执行：{err_s}", skipped=True)
            # ★ 19.17.24：站点故障（5xx + 监护室抢救中）→ 跳过不告警
            down = self._site_down_skip("sign", site_id, site, name, f"{err_s} HTTP {status}")
            if down is not None:
                return down
            return self._store_result("sign", site_id, name, False, f"签到失败：{err_s}")
        # ★ 3.38.0：页面 → 事实的解析归采集模块（这里只做"该不该记/怎么记"的判断）
        got = parse_signin(text)
        if got.get("pv_limited"):
            return self._store_result("sign", site_id, name, False, "站点每日访问次数已达上限（今日不再尝试）")
        if got.get("cookie_dead"):
            return self._store_result("sign", site_id, name, False, "Cookie 已失效或未登录")
        # ★ 19.2.3：未识别到结果（页面异常/抓错页）→ **绝不算成功**，记 skipped+na，
        #   不参与「今日已成功」保留逻辑（否则假成功会粘一天、当天不再重试）。
        if got.get("ambiguous"):
            return self._store_result(
                "sign", site_id, name, False,
                got.get("message") or "未识别到签到结果（建议手动确认）",
                skipped=True, na=True,
            )
        if got.get("signed"):
            bonus = got.get("bonus")
            already = bool(got.get("already"))
            msg = "今日已签到（+%s 魔力）" % int(bonus) if (already and bonus) else (
                "今日已签到" if already else "签到成功"
            )
            return self._store_result("sign", site_id, name, True, msg, bonus=bonus)
        # 页面明确显示「未签到」→ 如实记未签（非失败、非成功；可继续重试）
        return self._store_result(
            "sign", site_id, name, False,
            got.get("message") or "未签到（页面显示待签到）",
        )

    # ---------------------------------------------------------------- 登录
    def login(self, site_id: Any) -> Dict[str, Any]:
        """对单个站点执行登录，返回 ``{ok, message, ...}``；站点不存在时直接返回失败。"""
        site = self._site(site_id)
        name = _site_name(site, site_id)
        if not site:
            return {"site_id": site_id, "site_name": name, "ok": False, "message": "站点不存在"}
        # 站点专用处理器：API 站先交给采集通道（走后台 API），采集拿不到时用专用处理器兜底。
        h = self._handler(site)
        # ★ 7.17.0/7.19.0：API 鉴权站（馒头等）——站点口径「第三方工具间接存取不算登入」，
        #   不能也不该假装登录成功 → 如实说「不支持」。★ 仅当**没有专用处理器**、或处理器声明
        #   `api_no_signin`（馒头）时才短路；有专用处理器的 API 站（叶PT）优先走处理器。
        if (self._collect_is_api(site) or self._is_api_site(site)) and (
            h is None or bool(getattr(h, "api_no_signin", False))
        ):
            return self._store_result("login", site_id, name, False, "不支持登录（API 鉴权站）", skipped=True, na=True)
        # ★ 19.10.47：**API 鉴权站 + 有专用处理器**（YemaPT）—— 登录判定必须交给处理器。
        #   原因：这类站的 ``user_bar()`` 走的是 **apikey** 通道（``/openApi``），它只能证明
        #   apikey 有效，**与 cookie 毫无关系**；而签到走的是 **cookie** 通道（``/api/consumer/*``），
        #   两套身份互斥。旧版拿 user_bar 的 ``ok/bonus`` 就判「模拟登录成功」，
        #   结果 cookie 失效三天（10-28~10-30 签到全 FAIL）界面一直全绿，没人发现。
        #   处理器的 ``login()`` 探的正是 cookie 通道 → 那里才可能如实报失效。
        if h is not None and (self._collect_is_api(site) or self._is_api_site(site)):
            return self._run_handler("login", site, h, site_id, name)
        started = time.time()
        # ★ 3.38.0「顺便」：用户栏页（index.php）本来每轮就被站点实时抓（kind=live），
        #   这里直接读同一份事实 → 保活零额外 PV；TTL 内没有才真抓一次（同一 URL，仍只 1 次）。
        c = getattr(self._plugin, "collect", None)
        got: Dict[str, Any] = {}
        if c is not None:
            try:
                got = c.site(int(site_id)).user_bar() or {}
            except Exception as err:  # noqa: BLE001
                got = {"ok": False, "error": f"采集模块异常: {err}"}
        if not got.get("ok"):
            # 采集通道拿不到 → 有专用处理器就用它兜底
            if h is not None:
                return self._run_handler("login", site, h, site_id, name)
            raw_err = str(got.get('error') or '抓取失败')
            msg = f"模拟登录失败：{raw_err}"
            # ★ 19.17.24：站点故障（5xx + 监护室抢救中）→ 跳过不告警
            down = self._site_down_skip("login", site_id, site, name, raw_err)
            if down is not None:
                return down
            return self._store_result("login", site_id, name, False, msg)
        if not got.get("logged_in") and not (got.get("ratio") or got.get("bonus")):
            return self._store_result("login", site_id, name, False, "Cookie 已失效或未登录")
        self._refresh_site(site, seconds=int(time.time() - started))
        return self._store_result("login", site_id, name, True, "模拟登录成功（站点数据已刷新）")

    # ---------------------------------------------------------------- 跑批
    def _do(self, kind: str, site_id: Any, retry_keyword: str = "") -> Dict[str, Any]:
        """跑一个站点的一次动作（★ 不再「失败立刻重试」——重试由 _plan_retries 延后排期）。"""
        fn = self.checkin if kind == "sign" else self.login
        return fn(site_id)

    # ---------------------------------------------------------------- 配额闸门
    def _budget(self) -> Any:
        return getattr(getattr(self._plugin, "collect", None), "budget", None)

    def _budget_allow(self, site_id: Any, kind: str = "signin") -> Tuple[bool, str]:
        """专用处理器的请求也要过配额闸门（预算 / 熔断 / 当日上限）。"""
        b = self._budget()
        if b is None:
            return True, ""
        try:
            allow, why = b.allow(site_id, kind, 1)
            try:
                used = b.day_used(site_id, kind)
            except Exception:  # noqa: BLE001
                used = -1
            self._log(f"配额闸门 site={site_id} kind={kind} used={used} allow={allow} {why}", "debug")
            return allow, why
        except Exception as err:  # noqa: BLE001
            self._log(f"配额闸门异常（site={site_id}）：{err}", "warning")
            return True, ""

    def _budget_spend(self, site_id: Any, kind: str = "signin") -> None:
        b = self._budget()
        if b is None:
            return
        try:
            b.spend(site_id, kind, 1)
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- 重试计划
    def _retry_state(self) -> Dict[str, Any]:
        try:
            data = slot_callbacks(self._plugin, RETRY_KEY)[0]() or {}
        except Exception:  # noqa: BLE001
            data = {}
        return data if isinstance(data, dict) else {}

    def _save_retry_state(self, bucket: Dict[str, Any]) -> None:
        """只留今天——重试计划天然是「当日」的。"""
        try:
            slot_callbacks(self._plugin, RETRY_KEY)[1](value={_now_date(): dict(bucket or {})})
        except Exception as err:  # noqa: BLE001
            self._log(f"重试计划落库失败：{err}", "debug")

    def _plan_retries(self, kind: str, results: List[Dict[str, Any]], retry_keyword: str) -> None:
        """跑完一轮后重排失败重试计划：成功清掉；命中关键词的延后一次（间隔+抖动，最多 2 次/天）。"""
        if kind != "sign":
            return
        day = _now_date()
        bucket = dict(self._retry_state().get(day) or {})
        kw = str(retry_keyword or "").strip()
        now = time.time()
        for r in results or []:
            sid = str(r.get("site_id") or "")
            if not sid:
                continue
            if r.get("ok"):
                bucket.pop(sid, None)
                continue
            if r.get("skipped"):
                continue
            msg = str(r.get("message") or "")
            try:
                hit = bool(re.search(kw, msg)) if kw else True
            except Exception:  # noqa: BLE001
                hit = True
            # ★ 配额类失败重试没意义（次数上限/预算不足/未执行/熔断）→ 直接放弃，不排重试
            if any(k in msg for k in ("已达上限", "预算不足", "未执行", "熔断", "每日访问次数")):
                bucket.pop(sid, None)
                continue
            prev = int((bucket.get(sid) or {}).get("tries") or 0)
            tries = prev + 1
            if hit and tries < RETRY_MAX_ATTEMPTS:
                import random as _r  # noqa: WPS433

                delay = (RETRY_GAP_MINUTES + _r.uniform(0.0, RETRY_JITTER_MINUTES)) * 60.0
                bucket[sid] = {
                    "tries": tries,
                    "next": round(now + delay, 1),
                    "next_at": time.strftime("%H:%M", time.localtime(now + delay)),
                    "last": msg[:120],
                }
                self._log(f"失败待重试：站点 {sid}（第 {tries} 次，{bucket[sid]['next_at']} 再试）— {msg[:60]}", "debug")
            else:
                bucket.pop(sid, None)
        self._save_retry_state(bucket)

    def retry_due(self) -> List[str]:
        """到点该补一次的签到站点（登录不排重试——登录本身是保活，失败下一轮再说）。"""
        day = _now_date()
        bucket = self._retry_state().get(day) or {}
        now = time.time()
        out: List[str] = []
        for sid, info in (bucket or {}).items():
            try:
                if int((info or {}).get("tries") or 0) >= RETRY_MAX_ATTEMPTS:
                    continue
                if float((info or {}).get("next") or 0) <= now:
                    out.append(str(sid))
            except Exception:  # noqa: BLE001
                continue
        return out

    def retry_plan_view(self) -> Dict[str, Any]:
        """给状态接口看的重试计划（省得前端看不见「在等重试」）。"""
        day = _now_date()
        return dict(self._retry_state().get(day) or {})

    # ---------------------------------------------------------------- 事件
    def _trigger_site_refresh(self, site_id: Any) -> None:
        """Cookie 失效 → 发 `PluginAction site_refresh`（同隔壁），让站点自动登录去刷 Cookie。"""
        try:
            from .common import _MF_EVENTS_READY, _MFEventType, _mf_eventmanager  # noqa: WPS433
        except Exception:  # noqa: BLE001
            return
        if not _MF_EVENTS_READY or _mf_eventmanager is None or _MFEventType is None:
            return
        try:
            _mf_eventmanager.send_event(_MFEventType.PluginAction, {"site_id": int(site_id), "action": "site_refresh"})
            self._log(f"站点 {site_id} Cookie 失效 → 已触发 site_refresh", "info")
        except Exception as err:  # noqa: BLE001
            self._log(f"触发 site_refresh 失败（站点 {site_id}）：{err}", "debug")

    def run(
        self,
        kind: str = "sign",
        site_ids: Optional[List[Any]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        cfg = getattr(self._plugin, "_signin_cfg", {}) or {}
        kind = "login" if str(kind) == "login" else "sign"
        label = "签到" if kind == "sign" else "登录"
        if not cfg.get("enabled") and not force:
            return {"ok": False, "message": "签到功能未启用", "results": []}
        ids: List[Any] = list(site_ids or (cfg.get("sites") if kind == "sign" else cfg.get("login_sites")) or [])
        ids = [i for i in ids if str(i).strip()]
        if not ids:
            return {"ok": False, "message": f"未选择{label}站点", "results": []}
        results: List[Dict[str, Any]] = []
        for sid in ids:
            # ★ 19.17.25：站点软下线 → 直接跳过（不请求、不告警、不进失败数）
            try:
                _off = getattr(self._plugin, 'site_is_offline', None)
                if callable(_off) and _off(sid):
                    site = self._site(sid)
                    results.append({
                        "site_id": sid,
                        "site_name": _site_name(site, sid),
                        "ok": False,
                        "skipped": True,
                        "message": f"站点已下线（跳过{label}）",
                    })
                    continue
            except Exception:  # noqa: BLE001
                pass
            if not force and self.already_done(kind, sid):
                site = self._site(sid)
                results.append({
                    "site_id": sid,
                    "site_name": _site_name(site, sid),
                    "ok": True,
                    "skipped": True,
                    "message": f"今日已{label}（跳过）",
                })
                continue
            results.append({"_id": sid})
        todo = [r["_id"] for r in results if "_id" in r]
        results = [r for r in results if "_id" not in r]
        if todo:
            queue = max(1, int(cfg.get("queue") or DEFAULT_QUEUE))
            kw = str(cfg.get("retry_keyword") or "")
            # ★ 站间随机间隔：**错峰提交**（3~6s），避免一次性 burst 打爆站点或触发 PV 限制。
            #   （旧实现「先全部 submit 再 sleep」既没防住 burst，又会因结果无 site_id 报 KeyError）
            import random as _r
            _delay_range = (3.0, 6.0)
            _pending: List[Tuple[Any, Any]] = []
            with ThreadPoolExecutor(max_workers=min(len(todo), queue)) as pool:
                for _i, _sid in enumerate(todo):
                    _pending.append((_sid, pool.submit(self._do, kind, _sid, kw)))
                    if _i < len(todo) - 1:
                        time.sleep(_r.uniform(*_delay_range))
                for _sid, _fut in _pending:
                    try:
                        _res = _fut.result()
                    except Exception as _err:  # noqa: BLE001
                        _res = {"ok": False, "message": f"执行异常：{_err}"}
                    if not isinstance(_res, dict):
                        _res = {"ok": False, "message": str(_res)}
                    _res.setdefault("site_id", _sid)
                    results.append(_res)
        done = [r for r in results if not r.get("skipped")]
        ok_n = sum(1 for r in done if r.get("ok"))
        fail_n = len(done) - ok_n
        lines = []
        for r in done:
            flag = "✅" if r.get("ok") else "❌"
            lines.append(f"{flag} {r.get('site_name') or r.get('site_id')}：{r.get('message')}")
        summary = {"total": len(results), "ok": ok_n, "fail": fail_n, "skipped": len(results) - len(done)}
        # ★ 重试排期：失败且命中关键词 → 当天延后补一次（按 PV 节奏：间隔+抖动、最多 2 次/天）
        try:
            self._plan_retries(kind, results, kw)
        except Exception as err:  # noqa: BLE001
            self._log(f"重试排期失败：{err}", "debug")
        if lines:
            try:
                self._plugin._store.journal.record(
                    task_id="signin",
                    kind="signin",
                    items=[OperationItem(hash=f"signin:{kind}", title=l, source=kind) for l in lines],
                )
            except Exception as err:  # noqa: BLE001
                self._log(f"签到流水写入失败：{err}", "debug")
        notify = bool(cfg.get("notify", True))
        if notify and done:
            try:
                head = "魔流·站点签到" if kind == "sign" else "魔流·站点登录"
                self._plugin.post_message(
                    title=head,
                    text=f"{label}完成：成功 {ok_n} / 失败 {fail_n}\n" + "\n".join(lines[:15]),
                )
            except Exception as err:  # noqa: BLE001
                self._log(f"签到通知发送失败：{err}", "warning")
        return {"ok": True, "kind": kind, "summary": summary, "results": results}

    def state(self, days: int = KEEP_DAYS) -> Dict[str, Any]:
        """给前端的状态汇总：站点（含今日结果）+ 近 N 天记录表。"""
        cfg = getattr(self._plugin, "_signin_cfg", {}) or {}
        data = self.records()
        today = data.get(_now_date(), {}) or {}
        out_sites: List[Dict[str, Any]] = []
        sign_ids = [str(x) for x in (cfg.get("sites") or [])]
        login_ids = [str(x) for x in (cfg.get("login_sites") or [])]
        for sid in sorted(set(sign_ids + login_ids), key=lambda x: int(x) if str(x).isdigit() else 0):
            site = self._site(sid)
            row = today.get(sid, {}) or {}
            out_sites.append({
                "site_id": sid,
                "site_name": _site_name(site, sid) or row.get("site_name", ""),
                "domain": str(getattr(site, "domain", "") or ""),
                "sign": bool(sid in sign_ids),
                "login": bool(sid in login_ids),
                "signin": row.get("sign"),
                "login_result": row.get("login"),
                "checked": bool(site and getattr(site, "cookie", None)),
                "handler": getattr(self._handler(site), "__name__", "") if site else "",
            })
        keep = max(1, int(days or KEEP_DAYS))
        dates = sorted(data.keys())[-keep:]
        table = []
        for d in dates:
            row = {"date": d, "sites": data.get(d, {})}
            table.append(row)
        return {
            "enabled": bool(cfg.get("enabled", False)),
            "notify": bool(cfg.get("notify", True)),
            "sites": out_sites,
            "records": table,
            "today": _now_date(),
            "retry": self.retry_plan_view(),
            "keepalive": self.keepalive_check(),
            "ts": time.time(),
        }

    # ---------------------------------------------------------------- 调度
    def should_run_now(self) -> bool:
        """到点才跑：默认只在 9:00–23:00 之间（站点签到没必要半夜跑）。"""
        cfg = getattr(self._plugin, "_signin_cfg", {}) or {}
        hour = datetime.now().hour
        start = int(cfg.get("window_start", 9) or 0)
        end = int(cfg.get("window_end", 23) or 24)
        return start <= hour < end
