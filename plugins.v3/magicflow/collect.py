"""魔流 · 采集模块（collect）—— **唯一**外部取数/取网出口。

设计（Master 2026-09-29 定稿，见 ``docs/PLAN-collect.md``）：

    采集（传输）  →  事实  →  裁决（规则/标签/评分）  →  决策（各功能）
    collect.py        facts        rules/tags/bonus         brush/crossseed

五条铁律：

1. **采集就一个人干**：抓 + **解析** + 配额 + 缓存 + 事实库，全归这里；别人只拿。
   ★ 19.10.31：解析那一半已下沉到 L0 ``collect_parse.py``（纯函数、零 I/O）——
   **一个入口、两个文件**：业务模块一律 ``from .collect import ...``（本文件全量
   re-export），新增解析写 ``collect_parse.py``，别在本文件里写正则。
2. **采集也是唯一的手**：全仓只有它碰网络（拿数据 + 执行动作都经它）。
3. **不判断**：促销免不免费是事实；该不该删 / 今天签不签是判断（留在各功能模块）。
4. **每一次站点请求都过闸门**（预算不足/被熔断 → 直接不发请求）。
5. **采集者必须登记**（``observe()``：谁在抓、抓什么、花了几 PV、命中率）。

省 PV 三原则：

- **一次抓全**：一个页面能拿的事实，绝不为不同字段再抓一次（解析出整份事实）。
- **一轮一抓**：缓存键 = 规范化 URL + 全局 single-flight；同轮同 URL 只允许 1 次真实请求。
- **一个出口**：站点请求只能出自本模块的 ``Http``；一个页面只有一个采集器。

边界（不做什么）：任务配置 / 标签账本 / 评分公式 / H&R 义务 / 换种收益 / 删除暂停动作 /
任何「该不该」的结论 —— 一律不进这里。本模块只吃一个 plugin 引用，**不反向依赖业务模块**。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from .kvstore import cache_get, cache_set
from .common import CACHE_TTL_COUNTER
from . import cacheops                # ★ 19.10.26 页面锁表收进 KeyLocks

# ── 解析层（★ 19.10.31 拆出 L0 ``collect_parse.py``）─────────────────────
# 全量 re-export，一个不落：外部与离线测试都按 ``collect.XXX`` 取符号
# （``test_signin_parse`` 直接查 ``collect.SIGNED_TEXTS`` / ``collect.UNSIGNED_CTRL_RE``），
# 少导一个就是 AttributeError。**不要**改成 ``import *`` —— 护栏⑫R4 会跳过 import * 不校验。
# 新增解析请加到 collect_parse.py，这个文件只留「传输 + 配额 + 事实库」。
from .collect_parse import (  # noqa: E402
    LOGIN_HINT_RE,
    LOGIN_TITLE_RE,
    PV_BLOCK_GRACE,
    PV_LIMIT_MARKERS,
    PV_LIMIT_RE,
    SIGNED_RE,
    SIGNED_TEXTS,
    UNSIGNED_CTRL_RE,
    UNSIGNED_TEXTS,
    detect_framework,
    is_pv_limited,
    next_day_ts,
    normalize_api_profile,
    parse_bonus_exchange_page,
    parse_claim_page,
    parse_desc_cn_title,
    parse_leeching_rows,
    parse_mail_body,
    parse_mail_links,
    parse_mail_list,
    parse_myhr_page,
    parse_myhr_rows,
    parse_passkey,
    parse_resolution,
    parse_rss_items,
    parse_rss_media_items,
    parse_title_cn_subtitle,
    parse_rss_torrents,
    parse_signin,
    parse_size,
    parse_uid,
    parse_user_bar,
    parse_user_details,
    pick_welcome_mail,
    _ALNUM_RUN_RE,
    _CLAIM_TID_RE,
    _HASH_RE,
    _KEY_LABEL_RE,
    _MAIL_FOOT_RE,
    _MAIL_LINK_RE,
    _MAIL_NOISE,
    _MAIL_ROW_RE,
    _MAIL_TIME_RE,
    _MYHR_ID_RE,
    _MYHR_MARKERS,
    _MYHR_NEED_RE,
    _MYHR_SIZE_RE,
    _MYHR_TID_RE,
    _PASSKEY_RE,
    _SIZE_UNITS,
    _TAG_RE,
    _UID_RE,
    _WELCOME_SUBJ_RE,
    _is_free_promotion,
    _myhr_cell_text,
    _myhr_row_segments,
    _num,
    _passkey_from_label,
    _to_text,
)

# ── 采集类型白名单（配额分账用；新增类型必须显式登记）────────────────────────
SCOPE_SITE = "site"        # 吃站点 PV
SCOPE_SERVICE = "service"  # 外部服务配额（豆瓣/IYUU/OpenList）
SCOPE_LOCAL = "local"      # 本机（MP / 下载器 / 磁盘），不吃 PV

KIND_TTL: Dict[str, float] = {
    "browse": 240.0,      # 候选列表
    "live": 240.0,        # 站点实时值（用户栏页）
    "leeching": 120.0,    # 「正在下载」列表
    "signin": 60.0,       # 签到页（当日结果与页面文案）
    "passkey": 0.0,       # 抽到就落 durable，不走 TTL 缓存
    "sitecap": 86400.0,   # 框架/能力识别
    "rules": 604800.0,    # 站点规则页
    "official": 604800.0, # 官方规则说明页
    "promo": 60.0,        # 单种促销状态页（变化快）
    "seeding": 120.0,     # 用户做种列表
    # ★ 7.4.0：魔力公式页**不是静态页**——它同时带「你当前每小时能获取 X 个魔力值」
    #   和「每小时合计魔力值」表（随做种变化）。原先给 7 天 TTL → 第一次抓到什么就
    #   钉死 7 天，站点口径时魔永远不更新（实测 March：账号刚建时抓到 0 做种的页面，
    #   之后 3 天一直复用同一份 48,968 字节旧页面 → UI 时魔恒为 0）。
    "formula": 3600.0,    # 魔力公式页（含实时值，1h 失效）
    "exam": 3600.0,       # 考核页
    "debug": 0.0,         # 调试抓页（不缓存）
    # ★ 3.42.0：API 鉴权站（馒头 x-api-key）—— 不抓网页，走站点后台 API
    "api": 300.0,
    # ★ 3.41.0：收件箱 / 欢迎短讯（H&R 的**唯一自动来源**，Master 定调）
    "inbox": 21600.0,     # 收件箱列表（6h）
    "welcome": 604800.0,  # 欢迎短讯正文（7d，基本不变）
    # ★ 11.8.0：站点 H&R 对账（``myhr.php``）——页面便宜、变化慢（对账周期 6h）
    "hr": 1800.0,         # H&R 记录页（30min）
    # ★ 19.16.28：魔力兑换页（mybonus.php）—— 余额/价格会变，看板 10min；兑换前 force 重抓
    "bonus_exchange": 600.0,
    # ★ 19.10.31：站点 RSS。**故意 0** —— ``features/rss.py`` 自己有一层 kvstore 缓存
    #   （``RSS_TTL=300``，键含 limit 与凭据摘要，还带 ``refresh`` 强制刷新语义）。
    #   这里再缓存一层会让「点刷新」时外层绕过、内层仍命中 → 用户看到旧列表。
    #   ⚠ 想调 RSS 新鲜度请改 ``rss.py::RSS_TTL``，**不要**动这个 0。
    "rss": 0.0,
}
# 每站每日硬上限（0 = 不限，交给站点 PV 预算管）；签到一天最多一次是事实
KIND_DAY_CAP: Dict[str, int] = {"signin": 2}


INBOX_PAGE = "/messages.php"
MAIL_PAGE = "/messages.php?action=viewmessage&id={mid}"


# ── API 鉴权站（通道表驱动）────────────────────────────────────────────
# ★ 3.42.0 馒头接入；★ 3.45.0 抽成「通道表」（conf/frameworks.yml → api_channels）。


def _api_channels() -> Dict[str, Any]:
    """通道表：优先 YAML（``conf/frameworks.yml`` → ``api_channels``），读不到用代码兜底。"""
    try:
        try:
            from . import rulepack as _rp  # noqa: WPS433
        except ImportError:
            import rulepack as _rp  # type: ignore  # noqa: WPS433

        ch = _rp.api_channels()
        if isinstance(ch, dict) and ch:
            return ch
        fb = _rp.api_channels_fallback()
        if isinstance(fb, dict) and fb:
            return fb
    except Exception:  # noqa: BLE001
        pass
    return dict(_API_CHANNELS_FALLBACK)


def _site_domain(site: Any) -> str:
    dom = str(getattr(site, "domain", "") or "").strip().lower()
    if not dom:
        try:
            from urllib.parse import urlsplit  # noqa: WPS433

            dom = str(urlsplit(str(getattr(site, "url", "") or "")).hostname or "").lower()
        except Exception:  # noqa: BLE001
            dom = ""
    return dom


def api_channel(site: Any) -> Tuple[str, Dict[str, Any]]:
    """★ 3.45.0 命中哪个 API 通道 → ``(通道名, 通道配置)``；没命中返回 ``("", {})``。

    只看「域名 / URL / 站名」里的 markers，不做别的判断（采集层不判断）。
    """
    try:
        blob = " ".join(
            [
                str(getattr(site, "domain", "") or ""),
                str(getattr(site, "url", "") or ""),
                str(getattr(site, "name", "") or ""),
            ]
        ).lower()
        for cname, cfg in (_api_channels() or {}).items():
            if not isinstance(cfg, dict):
                continue
            mk = cfg.get("markers") or []
            if any(str(m).strip().lower() in blob for m in mk if str(m).strip()):
                return str(cname).strip().lower(), cfg
    except Exception:  # noqa: BLE001
        pass
    return "", {}


def is_api_site(site: Any) -> bool:
    """★ 3.42.0：这个站是「API 鉴权站」吗（走 API 通道，不靠网页 cookie）。"""
    try:
        tname, cfg = api_channel(site)
        if not tname or not cfg:
            return False
        field = str(((cfg.get("auth") or {}).get("field")) or "apikey")
        return bool(str(getattr(site, field, "") or "").strip())
    except Exception:  # noqa: BLE001
        return False


def api_base(site: Any) -> str:
    """API 根地址（按通道模板渲染）：馒头 ``https://api.<domain>/api``；叶PT 固定域名。"""
    _tname, cfg = api_channel(site)
    tmpl = str((cfg or {}).get("base") or "")
    if not tmpl:
        return ""
    dom = _site_domain(site)
    su = str(getattr(site, "url", "") or "").rstrip("/")
    try:
        return tmpl.format(domain=dom, host=dom, site_url=su).rstrip("/")
    except Exception:  # noqa: BLE001
        return tmpl.rstrip("/")


def api_endpoint(site: Any, key: str) -> Dict[str, Any]:
    """★ 3.45.0 取通道里某个逻辑端点的配置（``profile`` / ``list`` / ``search`` / ``dl`` …）。"""
    _tname, cfg = api_channel(site)
    eps = (cfg or {}).get("endpoints") or {}
    ep = eps.get(str(key or "").strip().lower())
    return dict(ep) if isinstance(ep, dict) else {}


def exam_rule(site: Any) -> Dict[str, Any]:
    """★ 5.8.0：通道表里的「规则式考核」（站点不给考核区块，但官方标准是固定阈值）。

    形如 ``{"window_days": 30, "metrics": [{"field": "upload", "target": 32212254720, ...}]}``；
    数据取自**官方 API 白名单字段**，没配返回 ``{}``。
    """
    _tname, cfg = api_channel(site)
    ep = (cfg or {}).get("exam_rule") or {}
    return dict(ep) if isinstance(ep, dict) else {}


def exam_api(site: Any) -> Dict[str, Any]:
    """★ 5.7.0：通道表里的「考核接口」（JS 单页站的考核只能从后台接口读）。

    形如 ``{"path": "/api/user/profile", "field": "examTask", "metrics": {...}}``；
    没配就返回 ``{}``（**不猜** —— 读不到就是读不到，绝不编造考核）。
    """
    _tname, cfg = api_channel(site)
    ep = (cfg or {}).get("exam_api") or {}
    return dict(ep) if isinstance(ep, dict) else {}


def api_dl_url(site: Any, payload: Any) -> str:
    """★ 3.45.0 下载凭证 → 直链：有 ``dl_url`` 模板就套模板（叶PT），否则凭证本身就是直链（馒头）。"""
    _tname, cfg = api_channel(site)
    tmpl = str((cfg or {}).get("dl_url") or "")
    token = str(payload or "").strip()
    if not token:
        return ""
    if not tmpl:
        return token
    try:
        from urllib.parse import quote  # noqa: WPS433

        return tmpl.format(key=quote(token, safe=""))
    except Exception:  # noqa: BLE001
        return tmpl.replace("{key}", token)


_API_CHANNELS_FALLBACK: Dict[str, Any] = {
    "mteam": {
        "markers": ["m-team", "mteam"],
        "base": "https://api.{domain}/api",
        "auth": {"header": "x-api-key", "field": "apikey", "prefix": ""},
        "envelope": {"ok_field": "code", "ok_value": "0", "err_field": "message"},
        "body": "json",
        "endpoints": {
            "profile": {"path": "/member/profile", "body": "json"},
            "search": {"path": "/torrent/search", "body": "json"},
            "detail": {"path": "/torrent/detail", "body": "form", "param": "id"},
            "dl": {"path": "/torrent/genDlToken", "body": "form", "param": "id"},
            "rss_genlink": {"path": "/rss/genlink", "body": "json"},
        },
    },
    "yemapt": {
        "markers": ["yemapt"],
        "base": "https://www.yemapt.org/openApi",
        "auth": {"header": "Authorization", "field": "apikey", "prefix": ""},
        "envelope": {"ok_field": "success", "ok_value": True, "err_field": "errorMessage"},
        "body": "json",
        "endpoints": {
            "profile": {"path": "/user/fetchBasicInfo.json", "body": "json"},
            "list": {"path": "/torrent/fetchOpenTorrentList.json", "body": "json"},
            # ★ 19.16.56：dl 必须走 form —— JSON body 恒回 success:false（实测），取链恒空。
            "dl": {"path": "/torrent/generateDownloadKey.json", "body": "form", "param": "id"},
            "hash": {"path": "/torrent/fetchTorrentIdWithPiecesHash.json", "body": "json"},
        },
        "dl_url": "https://www.yemapt.org/api/torrent/download1?token={key}",
    },
}


DEFAULT_PAGE = "/index.php"
LEECH_PAGE = "/getusertorrentlist.php?type=leeching&userid={uid}"
# ★ 19.16.53：新版 NexusPHP 把「正在下载」挪到 AJAX 端点（老 getusertorrentlist.php 返回 404）。
LEECH_PAGE_AJAX = "/getusertorrentlistajax.php?type=leeching&userid={uid}"
LEECH_PAGE_ALT = "/userdetails.php?id={uid}"


def sanitize_site_headers(site: Any) -> Tuple[Optional[str], Optional[str]]:
    """站点 UA / Cookie → 交给 MP SDK 自己解析（**不再自造清洗逻辑**）。

    教训（2026-10-16）：自造的「压成一行」会把 cookie 的 `;` 分隔符吃掉
    （`c_secure_pass=…; c_secure_ssl=…` → `…c_secure_pass=…c_secure_ssl=…`）→ 站点认不出 →
    返回登录页 → **把 cookie 好好的站误判成失效**。

    正确做法（与隔壁 autosignin 一致）：**直接把原串交给 SDK ``RequestUtils(cookies=…)``**，
    由它内部的 ``cookie_parse`` 解析（该函数明确「保持浏览器原值」，`%3D` 不解码）。
    这里只做最小本职：**.strip() 去首尾空白**（防 httpx 非法 header）——绝不改内部结构。
    """
    try:
        ua = str(getattr(site, "ua", "") or "").strip() or None
    except Exception:  # noqa: BLE001
        ua = None
    try:
        cookie = str(getattr(site, "cookie", "") or "").strip() or None
    except Exception:  # noqa: BLE001
        cookie = None
    return ua, cookie


@dataclass
class Fetched:
    """一次抓取的结果（绝不抛异常）。"""

    ok: bool = False
    text: str = ""
    error: str = ""
    status: int = 0
    cached: bool = False
    stale: bool = False
    cost: int = 0
    pv_limited: bool = False
    # ★ 19.12.41：最终 URL 与「是否被重定向」。结清闸门要区分「这是 myhr.php 的正文」与
    #   「请求被踢到 login.php、正文其实是登录页」——后者旧版会被解析成空列表（= 无欠）。
    #   ``requests`` 的 ``resp.url`` 即重定向后的最终地址；拿不到就留空（= 不可判定）。
    url: str = ""
    redirected: bool = False

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


# ============================================================
# 闸门：唯一配额入口
# ============================================================

class Budget:
    """配额闸门。站点 PV 走插件的 PvLedger（``/pv/ledger`` 的唯一真值源），
    另外维护「按 kind 的当日计数」以支持 KIND_DAY_CAP（如签到一天一次）。"""

    def __init__(self, plugin: Any) -> None:
        self._p = plugin
        self._lock = threading.Lock()
        self._mem: Dict[str, Dict[str, int]] = {}

    # ------------------------------------------------------------ 内部计数
    @staticmethod
    def _day() -> str:
        return time.strftime("%Y-%m-%d", time.localtime())

    def day_used(self, site_id: Any, kind: str) -> int:
        sid = str(int(site_id or 0))
        day = self._day()
        data = cache_get(self._p, "collect", "collect_day", CACHE_TTL_COUNTER) or {}
        if not isinstance(data, dict):
            data = {}
        data.update(self._mem)
        site = (data.get(day) or {}).get(sid) or {}
        try:
            return int(site.get(str(kind), 0) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _bump_day(self, site_id: Any, kind: str, n: int = 1) -> None:
        sid = str(int(site_id or 0))
        day = self._day()
        with self._lock:
            bucket = self._mem.setdefault(day, {}).setdefault(sid, {})
            bucket[str(kind)] = int(bucket.get(str(kind), 0) or 0) + max(int(n), 1)
            # 只保留两天，防无界
            # 固定切片 = 业务截断（非删换行）：排序后末尾 2 个即最近两天，其余为待淘汰项
            for stale in sorted(self._mem.keys())[:-2]:
                self._mem.pop(stale, None)
        try:
            data = cache_get(self._p, "collect", "collect_day", CACHE_TTL_COUNTER) or {}
            if not isinstance(data, dict):
                data = {}
            # 固定切片 = 业务截断（非删换行）：排序后末尾 7 个即最近七天，其余为待淘汰项
            for stale in sorted(data.keys())[:-7]:
                data.pop(stale, None)
            site = data.setdefault(day, {}).setdefault(sid, {})
            site[str(kind)] = int(site.get(str(kind), 0) or 0) + max(int(n), 1)
            cache_set(self._p, "collect", "collect_day", data, CACHE_TTL_COUNTER)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 查询
    def blocked(self, site_id: Any) -> str:
        """该站是否被熔断（每日访问上限）。返回原因，未封返回 ""。"""
        try:
            return str(self._p._pv_block_reason(site_id) or "")
        except Exception:  # noqa: BLE001
            return ""

    def used(self, site_id: Any) -> int:
        try:
            return int(self._p._pv_ledger().today_total(site_id))
        except Exception:  # noqa: BLE001
            return 0

    def budget(self, site_id: Any) -> int:
        try:
            return int(self._p._pv_budget(site_id))
        except Exception:  # noqa: BLE001
            return 0

    def allow(self, site_id: Any, kind: str, want: int = 1) -> Tuple[bool, str]:
        """能不能发这次请求。返回 (允许?, 拒绝原因)。"""
        reason = self.blocked(site_id)
        if reason:
            return False, reason
        cap = int(KIND_DAY_CAP.get(kind, 0) or 0)
        if cap > 0 and self.day_used(site_id, kind) >= cap:
            return False, f"当日 {kind} 次数已达上限({cap})"
        try:
            if not self._p._pv_allow(site_id, kind, want=int(want)):
                return False, "PV 预算不足"
        except Exception:  # noqa: BLE001
            pass
        return True, ""

    def spend(self, site_id: Any, kind: str, n: int = 1) -> int:
        """记一笔（PV 账本 + 本模块的按 kind 计数）。"""
        self._bump_day(site_id, kind, n)
        try:
            return int(self._p._pv_spend(site_id, kind, n))
        except Exception:  # noqa: BLE001
            return 0


# ============================================================
# 事实库
# ============================================================
# ★ 19.10.31：原先这里往上 800 行的「解析器：页面 → 规整事实」整段已下沉到
#   ``collect_parse.py``（L0，纯函数）。本文件只留传输 / 配额 / 事实库 / 观测。
#   上面的 ``from .collect_parse import (...)`` 把它们全部 re-export 回来了。
@dataclass
class Fact:
    value: Any
    at: float = field(default_factory=time.time)
    source: str = ""
    cost: int = 0

    @property
    def age(self) -> float:
        return max(0.0, time.time() - float(self.at or 0.0))

    def to_dict(self) -> Dict[str, Any]:
        return {"value": self.value, "at": self.at, "source": self.source, "cost": self.cost}


class Facts:
    """事实库：``(scope, key) -> Fact``。

    - 短期事实：内存 + 插件分层缓存（TierCache），TTL 由调用方给；
    - **长期事实**（passkey / 站点规则 / 站点能力）：落 durable（``save_data``），不吃 TTL。
    红线：只存「原始事实 + 时间 + 来源 + 花费」，**不存结论**。
    """

    def __init__(self, plugin: Any, tier: Any = None) -> None:
        self._p = plugin
        self._tier = tier
        self._mem: Dict[str, Fact] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _k(scope: str, key: Any) -> str:
        return f"{scope}|{key}"

    def put(self, scope: str, key: Any, value: Any, *, source: str = "", cost: int = 0) -> Fact:
        fact = Fact(value=value, source=source, cost=cost)
        with self._lock:
            self._mem[self._k(scope, key)] = fact
        return fact

    def get(self, scope: str, key: Any, ttl: float = 0.0) -> Optional[Fact]:
        k = self._k(scope, key)
        with self._lock:
            fact = self._mem.get(k)
        if fact is not None and (ttl <= 0 or fact.age < ttl):
            return fact
        if self._tier is not None and ttl > 0:
            val = self._tier.get(k, ttl)
            if isinstance(val, dict) and "value" in val:
                fact = Fact(
                    value=val.get("value"),
                    at=float(val.get("at") or 0.0),
                    source=str(val.get("source") or ""),
                    cost=int(val.get("cost") or 0),
                )
                with self._lock:
                    self._mem[k] = fact
                return fact
        return fact

    def put_cached(self, scope: str, key: Any, value: Any, ttl: float, *, source: str = "", cost: int = 0) -> None:
        fact = self.put(scope, key, value, source=source, cost=cost)
        if self._tier is not None and ttl > 0:
            try:
                self._tier.set(self._k(scope, key), fact.to_dict(), ttl)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ durable
    def durable_get(self, key: str) -> Any:
        try:
            return self._p.get_data(f"fact_{key}")
        except Exception:  # noqa: BLE001
            return None

    def durable_put(self, key: str, value: Any) -> None:
        try:
            self._p.save_data(key=f"fact_{key}", value=value)
        except Exception:  # noqa: BLE001
            pass


# ============================================================
# 观测
# ============================================================

class Observe:
    """采集者登记簿：谁在抓、抓什么、多久一次、花了几 PV、命中率。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stats: Dict[str, Dict[str, Any]] = {}
        self._last: List[Dict[str, Any]] = []
        self.workers: Dict[str, Any] = {}

    def register(self, key: str, *, scope: str, ttl: float = 0.0, cost: int = 0, note: str = "") -> None:
        with self._lock:
            st = self._stats.setdefault(key, {})
            st.update({"scope": scope, "ttl": ttl, "cost": cost, "note": note})

    def record(
        self, key: str, *, ok: bool, cached: bool = False, ms: float = 0.0,
        cost: int = 0, site: Any = None, detail: str = "",
    ) -> None:
        with self._lock:
            st = self._stats.setdefault(key, {})
            st["calls"] = int(st.get("calls", 0)) + 1
            if cached:
                st["cache_hits"] = int(st.get("cache_hits", 0)) + 1
            elif ok:
                st["ok"] = int(st.get("ok", 0)) + 1
            else:
                st["fail"] = int(st.get("fail", 0)) + 1
            st["cost_total"] = int(st.get("cost_total", 0)) + int(cost or 0)
            st["last_at"] = time.time()
            st["last_ms"] = round(float(ms), 1)
            if ok and not cached:
                _n = int(st.get("_n", 0)) + 1
                st["_n"] = _n
                st["avg_ms"] = round(
                    (float(st.get("avg_ms", 0.0)) * (_n - 1) + float(ms)) / _n, 1
                )
            if not ok and detail:
                st["last_error"] = str(detail)[:200]
            self._last.append({
                "key": key, "site": site, "ok": bool(ok), "cached": bool(cached),
                "ms": round(float(ms), 1), "cost": int(cost or 0),
                "at": time.time(), "detail": str(detail)[:120],
            })
            if len(self._last) > 60:
                self._last = self._last[-60:]

    def mark_worker(self, name: str, *, registered: bool, reason: str = "") -> None:
        with self._lock:
            self.workers[name] = {"registered": bool(registered), "reason": reason, "at": time.time()}

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            stats = {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")} for k, v in self._stats.items()}
            for k, v in self._stats.items():
                calls = int(v.get("calls", 0) or 0)
                hits = int(v.get("cache_hits", 0) or 0)
                stats[k]["hit_rate"] = round(hits / calls, 3) if calls else 0.0
            last = list(self._last)[-20:][::-1]
            workers = dict(self.workers)
        return {"registry": stats, "recent": last, "workers": workers}


# ============================================================
# 唯一 HTTP 出口
# ============================================================

class Http:
    """站点网页抓取（唯一出口）。

    负责：cookie 域绑定校验 / 编码回退 / PV 拦截页识别 / 熔断 / 配额闸门 /
        "规范化 URL" 缓存 + 全局 single-flight。
    """

    def __init__(self, plugin: Any, budget: Budget, facts: Facts, observe: Observe, tier: Any = None) -> None:
        self._p = plugin
        self._b = budget
        self._facts = facts
        self._obs = observe
        self._tier = tier
        # ★ 19.10.26：裸 dict 锁表 → KeyLocks（有界）。key 是规范化 URL，深翻时
        #   每个新 URL 都会建一把锁且**永不回收**；KeyLocks 只丢最久未用且没人持有的。
        self._locks = cacheops.KeyLocks("collect.page", max_entries=256)

    # ------------------------------------------------------------ 工具
    def _lock_for(self, key: str) -> Any:
        """取该 URL 的锁：同键单飞（并发抓同一页只打一次站点），有界回收交给 KeyLocks。"""
        return self._locks.get(key)

    @staticmethod
    def _norm_url(url: str) -> str:
        """规范化 URL：小写 host、去空 query 值、排序 query —— 保证同一页只有一个键。"""
        try:
            from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

            p = urlsplit(str(url))
            q = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True))
            return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path, urlencode(q), ""))
        except Exception:  # noqa: BLE001
            return str(url)

    def _base(self, site: Any) -> str:
        return (getattr(site, "url", "") or f"https://{getattr(site, 'domain', '')}").rstrip("/")

    # ------------------------------------------------------------ 主流程
    def fetch(
        self,
        site_id: Any,
        page: str,
        *,
        kind: str = "browse",
        ttl: Optional[float] = None,
        force: bool = False,
        absolute_url: str = "",
        return_error_page: bool = False,
    ) -> Fetched:
        sid = int(site_id or 0)
        site = self._p._get_site(sid)
        if not site:
            return Fetched(ok=False, error="站点不存在")
        base = self._base(site)
        url = str(absolute_url or "").strip() or f"{base}/{str(page or DEFAULT_PAGE).lstrip('/')}"
        if not self._p._url_allowed_for_site(url, site):
            return Fetched(ok=False, error="仅允许抓取该站点域名下的页面")
        ttl = float(KIND_TTL.get(kind, 240.0) if ttl is None else ttl)
        key = f"http|{sid}|{self._norm_url(url)}"

        if not force and ttl > 0 and self._tier is not None:
            hit = self._tier.get(key, ttl)
            if isinstance(hit, dict) and hit.get("text"):
                self._obs.record(f"{kind}:{sid}", ok=True, cached=True, site=sid, detail=url)
                return Fetched(ok=True, text=str(hit.get("text") or ""), status=int(hit.get("status") or 200), cached=True)

        with self._lock_for(key):
            if not force and ttl > 0 and self._tier is not None:
                hit = self._tier.get(key, ttl)
                if isinstance(hit, dict) and hit.get("text"):
                    self._obs.record(f"{kind}:{sid}", ok=True, cached=True, site=sid, detail=url)
                    return Fetched(ok=True, text=str(hit.get("text") or ""), status=int(hit.get("status") or 200), cached=True)
            allow, why = self._b.allow(sid, kind, 1)
            if not allow:
                self._obs.record(f"{kind}:{sid}", ok=False, site=sid, detail=why)
                return Fetched(ok=False, error=why)
            started = time.time()
            text, err, status, final_url = self._request(site, base, url)
            ms = (time.time() - started) * 1000.0
            if err:
                pvlim = err == "站点每日访问次数已达上限"
                self._obs.record(f"{kind}:{sid}", ok=False, ms=ms, site=sid, detail=err)
                return Fetched(ok=False, error=err, status=status, pv_limited=pvlim)
            self._b.spend(sid, kind, 1)
            self._obs.record(f"{kind}:{sid}", ok=True, ms=ms, cost=1, site=sid, detail=url)
            if ttl > 0 and self._tier is not None:
                try:
                    self._tier.set(key, {"text": text, "status": status, "url": url}, ttl)
                except Exception:  # noqa: BLE001
                    pass
            return Fetched(ok=True, text=text, status=status, cost=1,
                           url=str(final_url or ""),
                           redirected=bool(final_url and self._norm_url(final_url) != self._norm_url(url)))

    # ------------------------------------------------------------ 单次请求
    def _request(self, site: Any, base: str, url: str) -> Tuple[str, str, int, str]:
        """返回 ``(text, error, status, final_url)``。``final_url`` = 重定向后的最终地址。"""
        try:
            from app.sdk.network import RequestUtils  # noqa: WPS433
        except Exception as err:  # noqa: BLE001
            return "", f"SDK 不可用: {err}", 0, ""
        try:
            _ua, _cookie = sanitize_site_headers(site)
            req = RequestUtils(
                cookies=_cookie,
                ua=_ua,
                timeout=60,
                referer=f"{base}/",
            )
            resp = req.get_res(url)
        except Exception as err:  # noqa: BLE001
            return "", f"请求失败: {err}", 0, ""
        if resp is None:
            return "", "无响应", 0, ""
        status = int(getattr(resp, "status_code", 0) or 0)
        # ★ 先取最终 URL（重定向后的地址），再 close —— 关掉响应体后属性不一定还在
        final_url = str(getattr(resp, "url", "") or "")
        try:
            raw = resp.content or b""
        except Exception:  # noqa: BLE001
            raw = b""
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gbk", "ignore")
        if status >= 400 or not text:
            return "", f"HTTP {status}", status, final_url
        if is_pv_limited(text):
            self._mark_pv_blocked(int(site.id if getattr(site, "id", None) else 0))
            return "", "站点每日访问次数已达上限", status, final_url
        return text, "", status, final_url

    def is_api_site(self, site_id: Any) -> bool:
        """该站是否走 API 鉴权（馒头）。"""
        try:
            return is_api_site(self._p._get_site(int(site_id)))
        except Exception:  # noqa: BLE001
            return False

    def api(
        self,
        site_id: Any,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        body: Optional[Dict[str, Any]] = None,
        kind: str = "api",
        ttl: Optional[float] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """★ 3.42.0/3.43.0 调站点后台 API（``x-api-key`` 鉴权，馒头）。

        ★ 3.43.0：**参数默认走 query（``params=``），不是 JSON body** —— 这是 MP
        ``iyuuautoseed`` 实测可用的调法（``/torrent/genDlToken?id=…``）；馒头后端对
        JSON body 一律回「參數錯誤」。需要 body 的端点显式给 ``body=``。

        与网页抓取同规矩：过**唯一出口**（本模块）、过配额闸门、规范化缓存 + single-flight、
        观测登记。返回 ``{"ok": bool, "data": dict, "cached": bool, "cost": int, "error": str}``。
        """
        import json as _json  # noqa: WPS433

        sid = int(site_id or 0)
        site = self._p._get_site(sid)
        if not site:
            return {"ok": False, "error": "站点不存在"}
        # ★ 3.45.0：鉴权头 / 根地址 / 提交形态 / 成功判定 全部来自「通道表」
        tname, cfg = api_channel(site)
        _auth = cfg.get("auth") or {}
        field = str(_auth.get("field") or "apikey")
        key = str(getattr(site, field, "") or "").strip()
        if not key:
            return {"ok": False, "error": "站点未配置 API Key"}
        hname = str(_auth.get("header") or "Authorization")
        hprefix = str(_auth.get("prefix") or "")
        _env = cfg.get("envelope") or {}
        ok_field = str(_env.get("ok_field") or "code")
        ok_value = _env.get("ok_value", "0")
        err_field = str(_env.get("err_field") or "message")
        # 端点名 → 实际路径 + 该端点的提交形态/参数名
        ep = api_endpoint(site, path)
        body_mode = str(ep.get("body") or cfg.get("body") or "json").strip().lower()
        path = str(ep.get("path") or path or "")
        if ep.get("param") and not params and not body:
            params = {}
        base = api_base(site)
        if not base:
            return {"ok": False, "error": "无法推导 API 域名"}
        url = f"{base}/{str(path or '').lstrip('/')}"
        if body is not None:
            body_mode = "json"
        elif ep.get("body"):
            body_mode = str(ep.get("body")).strip().lower()
        ttl = float(KIND_TTL.get(kind, 300.0) if ttl is None else ttl)
        _q = {k: v for k, v in (params or {}).items() if v is not None}
        ckey = f"api|{sid}|{url}|{_json.dumps(_q, sort_keys=True, ensure_ascii=False)}|{_json.dumps(body or {}, sort_keys=True, ensure_ascii=False)}"

        def _hit() -> Optional[Dict[str, Any]]:
            if force or ttl <= 0 or self._tier is None:
                return None
            got = self._tier.get(ckey, ttl)
            if isinstance(got, dict) and got.get("data") is not None:
                return got
            return None

        cached = _hit()
        if cached is not None:
            self._obs.record(f"{kind}:{sid}", ok=True, cached=True, site=sid, detail=url)
            return {"ok": True, "data": cached.get("data"), "cached": True, "cost": 0}
        with self._lock_for(ckey):
            cached = _hit()
            if cached is not None:
                self._obs.record(f"{kind}:{sid}", ok=True, cached=True, site=sid, detail=url)
                return {"ok": True, "data": cached.get("data"), "cached": True, "cost": 0}
            allow, why = self._b.allow(sid, kind, 1)
            if not allow:
                self._obs.record(f"{kind}:{sid}", ok=False, site=sid, detail=why)
                return {"ok": False, "error": why}
            ua, _ck = sanitize_site_headers(site)
            started = time.time()
            raw: Any = None
            try:
                from app.sdk.network import RequestUtils  # noqa: WPS433

                # ★ 关键：馒头 API 的两种形态
                #   * `body=`  → JSON 体（`/member/profile`、`/torrent/search`）
                #   * `params=`→ **form 体**（`Content-Type: application/x-www-form-urlencoded`）
                #     （`/torrent/detail`、`/torrent/genDlToken`）。带 JSON 头 + params 会被拒
                #     「請求參數錯誤」—— 实测（对齐 MP `iyuuautoseed` 的可用调法）。
                _is_json = body_mode == "json"
                _ct = "application/json" if _is_json else "application/x-www-form-urlencoded"
                _hdr = {
                    hname: f"{hprefix}{key}",
                    "Accept": "application/json, text/plain, */*",
                    "Content-Type": _ct,
                    "User-Agent": ua or "Mozilla/5.0",
                }
                req = RequestUtils(headers=_hdr, timeout=25)
                if _is_json:
                    resp = req.post_res(url, json=dict(body or {}), params=dict(_q) or None)
                else:
                    resp = req.post_res(url, params=dict(_q))
                if resp is not None:
                    try:
                        raw = resp.json()
                    finally:
                        try:
                            resp.close()
                        except Exception:  # noqa: BLE001
                            pass
            except Exception as err:  # noqa: BLE001
                self._obs.record(f"{kind}:{sid}", ok=False, site=sid, detail=f"API 失败: {err}")
                return {"ok": False, "error": f"API 失败: {err}"}
            ms = (time.time() - started) * 1000.0
            if not isinstance(raw, dict):
                self._obs.record(f"{kind}:{sid}", ok=False, ms=ms, site=sid, detail="API 无响应")
                return {"ok": False, "error": "API 无响应"}
            _okv = raw.get(ok_field)
            if isinstance(ok_value, bool):
                _good = (bool(_okv) is ok_value) or str(_okv).strip().lower() == str(ok_value).lower()
            else:
                _good = str(_okv) == str(ok_value)
            if not _good:
                msg = str(raw.get(err_field) or raw.get("message") or "鉴权失败")
                self._obs.record(f"{kind}:{sid}", ok=False, ms=ms, site=sid, detail=f"API: {msg}")
                return {"ok": False, "error": f"API: {msg}"}
            self._b.spend(sid, kind, 1)
            data = raw.get("data")
            self._obs.record(f"{kind}:{sid}", ok=True, ms=ms, cost=1, site=sid, detail=url)
            if ttl > 0 and self._tier is not None:
                try:
                    self._tier.set(ckey, {"data": data, "url": url}, ttl)
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": True, "data": data, "cost": 1}

    def post_json(
        self,
        site_id: Any,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        kind: str = "hr",
        ttl: Optional[float] = None,
        force: bool = False,
        cache: bool = True,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """POST JSON（**cookie 鉴权**的站点后台接口，如野马PT ``/api/*``）。

        与 ``api()`` 的区别：``api()`` 走 **apikey 头**（馒头/叶PT openApi）；本方法用
        **站点 cookie + UA**，但仍遵守同一套规矩：唯一出口 / 域校验 / 配额闸门 /
        规范化缓存 / 观测登记。

        ★ 实测（2026-10-06，野马PT）：不带 ``Accept: application/json`` 时后端回
        ``{"success":false,"showType":0}``（看起来像「没登录」）；带上即正常。
        ★ ``cache=False`` 用于**写操作**（如免罪）—— 绝不缓存副作用。

        返回 ``{"ok", "data", "cached", "cost", "error"}``；``data`` 原样返回（不猜信封）。
        """
        import json as _json  # noqa: WPS433

        sid = int(site_id or 0)
        site = self._p._get_site(sid)
        if not site:
            return {"ok": False, "error": "站点不存在"}
        base = self._base(site)
        target = str(url or "").strip()
        if target and not target.lower().startswith("http"):
            target = f"{base}/{target.lstrip('/')}"
        if not target:
            return {"ok": False, "error": "缺少 URL"}
        if not self._p._url_allowed_for_site(target, site):
            return {"ok": False, "error": "仅允许访问该站点域名下的地址"}
        body = dict(payload or {})
        ttl = float(KIND_TTL.get(kind, 300.0) if ttl is None else ttl)
        if not cache:
            ttl = 0.0
        ckey = f"post|{sid}|{self._norm_url(target)}|{_json.dumps(body, sort_keys=True, ensure_ascii=False)}"

        def _hit() -> Optional[Dict[str, Any]]:
            if force or ttl <= 0 or self._tier is None:
                return None
            got = self._tier.get(ckey, ttl)
            if isinstance(got, dict) and got.get("data") is not None:
                return got
            return None

        cached = _hit()
        if cached is not None:
            self._obs.record(f"{kind}:{sid}", ok=True, cached=True, site=sid, detail=target)
            return {"ok": True, "data": cached.get("data"), "cached": True, "cost": 0}
        with self._lock_for(ckey):
            cached = _hit()
            if cached is not None:
                self._obs.record(f"{kind}:{sid}", ok=True, cached=True, site=sid, detail=target)
                return {"ok": True, "data": cached.get("data"), "cached": True, "cost": 0}
            allow, why = self._b.allow(sid, kind, 1)
            if not allow:
                self._obs.record(f"{kind}:{sid}", ok=False, site=sid, detail=why)
                return {"ok": False, "error": why}
            ua, cookie = sanitize_site_headers(site)
            hdr = {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "User-Agent": ua or "Mozilla/5.0",
                "Origin": base,
            }
            if headers:
                hdr.update({k: v for k, v in headers.items() if v})
            started = time.time()
            raw: Any = None
            try:
                from app.sdk.network import RequestUtils  # noqa: WPS433

                req = RequestUtils(cookies=cookie, ua=ua, timeout=60, referer=f"{base}/")
                resp = req.post_res(target, json=body, headers=hdr)
                if resp is not None:
                    try:
                        raw = resp.json()
                    finally:
                        try:
                            resp.close()
                        except Exception:  # noqa: BLE001
                            pass
            except Exception as err:  # noqa: BLE001
                self._obs.record(f"{kind}:{sid}", ok=False, site=sid, detail=f"POST 失败: {err}")
                return {"ok": False, "error": f"POST 失败: {err}"}
            ms = (time.time() - started) * 1000.0
            if not isinstance(raw, (dict, list)):
                self._obs.record(f"{kind}:{sid}", ok=False, ms=ms, site=sid, detail="无有效 JSON")
                return {"ok": False, "error": "无有效 JSON 响应"}
            self._b.spend(sid, kind, 1)
            self._obs.record(f"{kind}:{sid}", ok=True, ms=ms, cost=1, site=sid, detail=target)
            if ttl > 0 and self._tier is not None:
                try:
                    self._tier.set(ckey, {"data": raw, "url": target}, ttl)
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": True, "data": raw, "cost": 1}

    def auth_get(
        self,
        site_id: Any,
        url: str,
        *,
        kind: str = "api",
        ttl: Optional[float] = None,
        force: bool = False,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """★ GET 站点后台接口（**apikey 头鉴权**；与 ``post_json`` 的 cookie 通道相对）。

        补一个真实缺口（2026-10-30，野马PT）：站点后台其实有**两条**鉴权通道，
        而现有实现各占一半，组合不起来：

        * ``post_json`` —— **cookie** 鉴权（野马PT ``/api/*`` 的写操作，如免罪）；
        * ``api``       —— **apikey** 鉴权，但**只有 POST**、且 URL 固定拼 ``base=openApi``。

        像 ``/api/consumer/fetchSelfDetail`` 这种「**apikey 鉴权的 GET 只读端点**」
        （既不在 openApi 前缀下、又不是 POST）两条都用不上，故补本方法。

        鉴权头三件套（header / field / prefix）全部来自通道表 ``auth``，
        换个站照样表驱动；仍遵守同一套规矩：唯一出口 / 域校验 / 配额闸门 /
        规范化缓存 + single-flight / 观测登记。

        ★ ``data`` **原样返回（不猜信封）** —— 与 ``post_json`` 对齐：站点要不要信封、
        成功字段叫什么由调用方判，基层不替业务做假设。JSON 解析不了时退回
        ``{"_text": 原文}``，让调用方至少能看见站点说了什么。
        """
        sid = int(site_id or 0)
        site = self._p._get_site(sid)
        if not site:
            return {"ok": False, "error": "站点不存在"}
        _tname, cfg = api_channel(site)
        _auth = (cfg or {}).get("auth") or {}
        field = str(_auth.get("field") or "apikey")
        key = str(getattr(site, field, "") or "").strip()
        if not key:
            return {"ok": False, "error": "站点未配置 API Key"}
        hname = str(_auth.get("header") or "Authorization")
        hprefix = str(_auth.get("prefix") or "")
        base = self._base(site)
        target = str(url or "").strip()
        if target and not target.lower().startswith("http"):
            target = f"{base}/{target.lstrip('/')}"
        if not target:
            return {"ok": False, "error": "缺少 URL"}
        if not self._p._url_allowed_for_site(target, site):
            return {"ok": False, "error": "仅允许访问该站点域名下的地址"}
        ttl = float(KIND_TTL.get(kind, 300.0) if ttl is None else ttl)
        ckey = f"authget|{sid}|{self._norm_url(target)}"

        def _hit() -> Optional[Dict[str, Any]]:
            if force or ttl <= 0 or self._tier is None:
                return None
            got = self._tier.get(ckey, ttl)
            if isinstance(got, dict) and got.get("data") is not None:
                return got
            return None

        cached = _hit()
        if cached is not None:
            self._obs.record(f"{kind}:{sid}", ok=True, cached=True, site=sid, detail=target)
            return {"ok": True, "data": cached.get("data"), "cached": True, "cost": 0}
        with self._lock_for(ckey):
            cached = _hit()
            if cached is not None:
                self._obs.record(f"{kind}:{sid}", ok=True, cached=True, site=sid, detail=target)
                return {"ok": True, "data": cached.get("data"), "cached": True, "cost": 0}
            allow, why = self._b.allow(sid, kind, 1)
            if not allow:
                self._obs.record(f"{kind}:{sid}", ok=False, site=sid, detail=why)
                return {"ok": False, "error": why}
            started = time.time()
            raw: Any = None
            try:
                from app.sdk.network import RequestUtils  # noqa: WPS433

                ua, _ck = sanitize_site_headers(site)
                hdr = {
                    hname: f"{hprefix}{key}",
                    # ★ 与 post_json 同教训（野马PT 后端对 Accept 敏感）：
                    #   不带 Accept 时后端回 {"success":false,"showType":0}，看着像没登录。
                    "Accept": "application/json, text/plain, */*",
                    "User-Agent": ua or "Mozilla/5.0",
                    "Referer": f"{base}/",
                }
                if headers:
                    hdr.update({k: v for k, v in headers.items() if v})
                req = RequestUtils(headers=hdr, timeout=25)
                resp = req.get_res(target)
                if resp is not None:
                    try:
                        try:
                            raw = resp.json()
                        except Exception:  # noqa: BLE001
                            raw = {"_text": str(getattr(resp, "text", "") or "")[:4000]}
                    finally:
                        try:
                            resp.close()
                        except Exception:  # noqa: BLE001
                            pass
            except Exception as err:  # noqa: BLE001
                self._obs.record(f"{kind}:{sid}", ok=False, site=sid, detail=f"GET 失败: {err}")
                return {"ok": False, "error": f"GET 失败: {err}"}
            ms = (time.time() - started) * 1000.0
            if raw is None:
                self._obs.record(f"{kind}:{sid}", ok=False, ms=ms, site=sid, detail="无响应")
                return {"ok": False, "error": "无响应"}
            self._b.spend(sid, kind, 1)
            self._obs.record(f"{kind}:{sid}", ok=True, ms=ms, cost=1, site=sid, detail=target)
            if ttl > 0 and self._tier is not None:
                try:
                    self._tier.set(ckey, {"data": raw, "url": target}, ttl)
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": True, "data": raw, "cost": 1}

    def client(self, site_id: Any, *, kind: str = "browse", ttl: Optional[float] = None, referer: str = "") -> "Client":
        """返回鸭子型客户端（``.get_res(url)``），供"还在别处"的采集点一行接进来。"""
        return Client(self, site_id, kind=kind, ttl=ttl, referer=referer)

    def text(self, site_id: Any, url: str, *, kind: str = "browse", ttl: Optional[float] = None) -> Fetched:
        """按绝对 URL 取正文（仍受同域校验 / 闸门约束）。"""
        return self.fetch(site_id, "", kind=kind, ttl=ttl, absolute_url=url)

    def image(self, site_id: Any, url: str, *, referer: str = "",
              max_bytes: int = 8 * 1024 * 1024) -> Dict[str, Any]:
        """抓一张图（二进制）。19.16.95「9kg」封面用。

        为什么单独开一个方法而不是复用 ``fetch``：``fetch`` 的返回契约是 **文本**
        （``Fetched.text``，还要过 XML/编码/PV 拦截页判定），图片进去会被 decode 坏。
        这里仍是**唯一出口的同一个模块**，规矩照旧：同域校验 + 闸门计数 + 观测登记，
        只是把原始字节原样带出来。

        ★ 站内图床（``img.m-team.cc``）**必须带 Referer** 才给图，裸请求一律 403
        （19.16.95 实测）；Referer 由调用方给（站点主页），不给就回 403。
        """
        sid = int(site_id or 0)
        site = self._p._get_site(sid)
        if not site:
            return {"ok": False, "error": "站点不存在"}
        target = str(url or "").strip()
        if not target.lower().startswith(("http://", "https://")):
            return {"ok": False, "error": "图片地址无效"}
        if not self._p._url_allowed_for_site(target, site):
            return {"ok": False, "error": "图片不在该站点域名下"}
        allow, why = self._b.allow(sid, "cover", 1)
        if not allow:
            return {"ok": False, "error": why}
        try:
            from app.sdk.network import RequestUtils  # noqa: WPS433
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "error": f"SDK 不可用: {err}"}
        try:
            _ua, _cookie = sanitize_site_headers(site)
            ref = str(referer or self._base(site)).rstrip("/") + "/"
            resp = RequestUtils(cookies=_cookie, ua=_ua, timeout=30, referer=ref).get_res(target)
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "error": f"请求失败: {err}"}
        if resp is None:
            return {"ok": False, "error": "无响应"}
        status = int(getattr(resp, "status_code", 0) or 0)
        ctype = ""
        try:
            ctype = str(resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        except Exception:  # noqa: BLE001
            ctype = ""
        try:
            data = bytes(resp.content or b"")
        except Exception:  # noqa: BLE001
            data = b""
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}"}
        if not data:
            return {"ok": False, "error": "空响应"}
        if len(data) > max_bytes:
            return {"ok": False, "error": f"图片过大（{len(data) // 1024} KB）"}
        if ctype and not ctype.startswith("image/"):
            return {"ok": False, "error": f"返回的不是图片（{ctype}）"}
        self._b.spend(sid, "cover", 1)
        self._obs.record(f"cover:{sid}", ok=True, site=sid, detail=target)
        return {"ok": True, "data": data, "mime": ctype or "image/jpeg"}

    def _mark_pv_blocked(self, site_id: int) -> None:
        """命中「每日访问上限」→ 熔断该站至次日凌晨（走插件既有的落盘实现）。"""
        try:
            live = getattr(self._p, "_live", None)
            if live is not None and hasattr(live, "_pv_block_site"):
                live._pv_block_site(int(site_id))
        except Exception:  # noqa: BLE001
            pass


# ============================================================
# 鸭子型客户端：让「还在别处」的采集点一行接进来
# ============================================================

class _Resp:
    """RequestUtils 响应的最小鸭子型（text/content/status_code/ok/close）。"""

    def __init__(self, f: Fetched) -> None:
        self._f = f
        self.status_code = int(f.status or (200 if f.ok else 0))
        self.text = str(f.text or "")
        self.content = (self.text.encode("utf-8") if self.text else b"")
        self.ok = bool(f.ok)
        self.cached = bool(f.cached)
        self.error = f.error

    def close(self) -> None:
        return None

    def __bool__(self) -> bool:
        return bool(self.ok and self.text)


class Client:
    """RequestUtils 的替代品：**同样**的 ``.get_res(url)`` 用法，但请求经过采集模块
    （唯一出口 + 配额闸门 + 规范化 URL 缓存 + 观测）。

    典型接法（只改一行）::

        # 旧：req = RequestUtils(cookies=cookie, ua=ua, timeout=30, referer=base + "/")
        req = collect.http.client(site_id, kind="formula", referer=base + "/")
        resp = req.get_res(url)      # 后面代码不用动
    """

    def __init__(self, http: "Http", site_id: Any, *, kind: str, ttl: Optional[float] = None, referer: str = "") -> None:
        self._http = http
        self._sid = int(site_id or 0)
        self._kind = str(kind)
        self._ttl = ttl
        self.referer = referer

    def get_res(self, url: str = "", **kw: Any) -> Optional[_Resp]:
        target = str(url or kw.get("url") or "").strip()
        if not target:
            return None
        f = self._http.fetch(self._sid, "", kind=self._kind, ttl=self._ttl, absolute_url=target)
        return _Resp(f)


# ============================================================
# 站点视图：拿事实的门（别人只读这里）
# ============================================================

class SiteView:
    """某个站点的采集面。所有方法**只返回事实**，不含任何判断。"""

    def __init__(self, c: "Collect", site_id: Any) -> None:
        self._c = c
        self.sid = int(site_id or 0)

    # -------------------------------------------------- 传输层（只给需要原文的解析器用）
    def page(self, path: str = DEFAULT_PAGE, *, kind: str = "browse", ttl: Optional[float] = None, force: bool = False) -> Fetched:
        return self._c.http.fetch(self.sid, path, kind=kind, ttl=ttl, force=force)

    def url(self, absolute_url: str, *, kind: str = "debug", ttl: Optional[float] = None) -> Fetched:
        return self._c.http.fetch(self.sid, "", kind=kind, ttl=ttl, absolute_url=absolute_url)

    # -------------------------------------------------- 事实层
    def is_api(self) -> bool:
        """本站是否 API 鉴权站（馒头）。"""
        return self._c.http.is_api_site(self.sid)

    def api(
        self,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        body: Optional[Dict[str, Any]] = None,
        kind: str = "api",
        ttl: Optional[float] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """调站点后台 API。★ 3.45.0：``path`` 可传**逻辑端点名**（``profile``/``list``/…）。"""
        return self._c.http.api(self.sid, path, payload, body=body, kind=kind, ttl=ttl, force=force)

    def api_site(self) -> Any:
        """★ 3.45.0 拿到本站的站点记录（给通道表 / 直链模板用；只读）。"""
        try:
            return self._c._p._get_site(self.sid)
        except Exception:  # noqa: BLE001
            return None

    def post_json(
        self,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        kind: str = "hr",
        ttl: Optional[float] = None,
        force: bool = False,
        cache: bool = True,
    ) -> Dict[str, Any]:
        """★ 11.9.0 POST JSON（cookie 鉴权后台接口，如野马PT ``/api/*``）。

        ``path`` 可传相对路径（自动拼站点根）或绝对 URL。返回
        ``{"ok","data","cached","cost","error"}``，``data`` 原样（不猜信封）。
        写操作用 ``cache=False``（绝不缓存副作用）。
        """
        return self._c.http.post_json(
            self.sid, str(path or ""), payload, kind=kind, ttl=ttl, force=force, cache=cache
        )

    def api_run(
        self,
        key: str,
        *,
        body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        force: bool = False,
        ttl: Optional[float] = None,
    ) -> Dict[str, Any]:
        """★ 3.45.0 按**通道表端点名**调一次 API，返回原信封的 ``data``。"""
        ttl = float(KIND_TTL["api"] if ttl is None else ttl)
        res = self._c.http.api(self.sid, key, params, body=body, kind="api", ttl=ttl, force=force)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error"), "source": "api"}
        return {"ok": True, "source": "api", "data": res.get("data"), "cached": bool(res.get("cached"))}

    def api_list(
        self,
        page: int = 1,
        size: int = 20,
        *,
        promo: str = "free",
        keyword: str = "",
        force: bool = False,
        ttl: Optional[float] = None,
    ) -> Dict[str, Any]:
        """★ 3.45.0 叶PT（YemaPT）公开种子列表（含 ``hrPunishEnable`` 权威 H&R 标记）。"""
        body: Dict[str, Any] = {
            "pageParam": {"current": int(page or 1), "pageSize": int(size or 20)},
            "sorter": {"field": "listingTime", "order": "descend"},
        }
        if str(keyword or "").strip():
            body["keyword"] = str(keyword).strip()
        if str(promo or "").strip():
            body["downloadPromotionType"] = str(promo).strip()
        res = self.api_run("list", body=body, force=force, ttl=ttl)
        if not res.get("ok"):
            return res
        d = res.get("data")
        if isinstance(d, dict):
            rows = d.get("records") or d.get("list") or d.get("data") or []
            total = d.get("total")
        else:
            rows, total = (d if isinstance(d, list) else []), None
        return {
            "ok": True,
            "source": "api",
            "total": total,
            "page": int(page or 1),
            "rows": rows if isinstance(rows, list) else [],
            "cached": bool(res.get("cached")),
        }

    def api_hashes(self, hashes: List[str], *, force: bool = False) -> Dict[str, Any]:
        """★ 3.45.0 按 piecesHash 批量反查种子 ID（叶PT ``fetchTorrentIdWithPiecesHash``）。"""
        lst = [str(h).strip() for h in (hashes or []) if str(h).strip()][:100]
        if not lst:
            return {"ok": True, "source": "api", "map": {}}
        res = self.api_run("hash", body={"piecesHashList": lst}, force=force, ttl=60.0)
        if not res.get("ok"):
            return res
        d = res.get("data")
        return {"ok": True, "source": "api", "map": d if isinstance(d, dict) else {}}

    def api_search(
        self,
        keyword: str = "",
        page: int = 1,
        size: int = 50,
        *,
        force: bool = False,
        ttl: Optional[float] = None,
    ) -> Dict[str, Any]:
        """★ 3.43.0 馒头候选检索（含 ``status.discount`` 促销与 seeders/leechers）。"""
        ttl = float(KIND_TTL["api"] if ttl is None else ttl)
        # ★ `/torrent/search` 与 `/member/profile` 一样要 **JSON body**；
        #   只有 `/torrent/detail`、`/torrent/genDlToken` 要 **query**。（馒头后端两种混着）
        res = self._c.http.api(
            self.sid,
            "search",
            None,
            body={"keyword": str(keyword or ""), "pageNumber": int(page or 1), "pageSize": int(size or 50)},
            kind="api",
            ttl=ttl,
            force=force,
        )
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error"), "source": "api"}
        d = res.get("data") or {}
        rows = d.get("data") if isinstance(d.get("data"), list) else []
        return {
            "ok": True,
            "source": "api",
            "total": d.get("total"),
            "page": d.get("pageNumber"),
            "rows": rows if isinstance(rows, list) else [],
            "cached": bool(res.get("cached")),
        }

    def api_detail(self, tid: Any, *, force: bool = False, ttl: Optional[float] = None) -> Dict[str, Any]:
        """★ 3.43.0 馒头种子详情（含 ``status.discount`` / seeders / leechers / descr）。"""
        ttl = float(KIND_TTL["api"] if ttl is None else ttl)
        res = self._c.http.api(self.sid, "detail", {"id": tid}, kind="api", ttl=ttl, force=force)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error"), "source": "api"}
        d = res.get("data") or {}
        return {"ok": True, "source": "api", "data": d, "cached": bool(res.get("cached"))}

    def api_dl_token(self, tid: Any, *, force: bool = False, ttl: Optional[float] = None) -> Dict[str, Any]:
        """★ 3.43.0 馒头签名下载直链（``/torrent/genDlToken``，无需 cookie）。

        签名带时间戳 ``t``，**短缓存**（默认 120s）。
        """
        ttl = 120.0 if ttl is None else float(ttl)
        res = self._c.http.api(self.sid, "dl", {"id": tid}, kind="api", ttl=ttl, force=force)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error"), "source": "api"}
        # ★ 3.45.0：有 ``dl_url`` 模板的通道（叶PT）= 凭证→拼直链；否则凭证本身就是直链（馒头）
        site = self.api_site()
        url = api_dl_url(site, res.get("data")) if site is not None else str(res.get("data") or "")
        return {"ok": bool(url), "source": "api", "url": url, "cached": bool(res.get("cached"))}

    def api_profile(self, *, force: bool = False, ttl: Optional[float] = None) -> Dict[str, Any]:
        """★ API 站档案：魔力 / 上传 / 下载 / 分享率 / uid（馒头 ``/member/profile``）。"""
        ttl = float(KIND_TTL["api"] if ttl is None else ttl)
        cached = self._c.facts.get("site", f"{self.sid}|api_profile", ttl)
        if cached is not None and not force and isinstance(cached.value, dict):
            v = dict(cached.value)
            v["cached"] = True
            return v
        # ★ 3.45.0：端点名走通道表（馒头 ``profile`` = ``/member/profile``，JSON body）
        res = self._c.http.api(self.sid, "profile", None, body={}, kind="api", ttl=ttl, force=force)
        if not res.get("ok"):
            if cached is not None and isinstance(cached.value, dict):
                v = dict(cached.value)
                v.update({"cached": True, "stale": True, "ok": True, "error": res.get("error")})
                return v
            return {"ok": False, "error": res.get("error"), "source": "api"}
        d = res.get("data") or {}
        # ★ 15.16.2：字段归一抽到 module-level ``normalize_api_profile``（便于离线测试）
        bar = normalize_api_profile(d)
        if bar is None:
            return {"ok": False, "error": "API 档案为空", "source": "api"}
        try:
            self._c.facts.set("site", f"{self.sid}|api_profile", bar, ttl)
        except Exception:  # noqa: BLE001
            pass
        return bar

    def user_bar(self, *, force: bool = False, ttl: Optional[float] = None) -> Dict[str, Any]:
        """站点用户栏（一次抓全）：分享率/上传/下载/做种/下载中/时魔/魔力/uid/登录态。"""
        if self.is_api():
            # ★ 3.42.0：API 站（馒头）没有用户栏网页 → 走 API 档案
            return self.api_profile(force=force, ttl=ttl)
        ttl = float(KIND_TTL["live"] if ttl is None else ttl)
        cached = self._c.facts.get("site", f"{self.sid}|user_bar", ttl)
        if cached is not None and not force and isinstance(cached.value, dict):
            v = dict(cached.value)
            v["cached"] = True
            return v
        res = self.page(DEFAULT_PAGE, kind="live", ttl=ttl, force=force)
        if not res.ok:
            # 抓不到 → 回退上次成功值（标 stale），保底不阻断
            if cached is not None and isinstance(cached.value, dict):
                v = dict(cached.value)
                v.update({"cached": True, "stale": True, "ok": True, "error": res.error})
                return v
            return {"ok": False, "error": res.error, "source": "site"}
        facts = parse_user_bar(res.text)
        facts.update({"ok": True, "cached": bool(res.cached), "source": "site", "at": time.time()})
        self._c.facts.put_cached("site", f"{self.sid}|user_bar", facts, ttl, source=f"site:{self.sid}:{DEFAULT_PAGE}", cost=res.cost)
        return facts

    def inbox(self, *, force: bool = False) -> Fetched:
        """收件箱列表页（一次抓全；6h 缓存）。"""
        return self.page(INBOX_PAGE, kind="inbox", ttl=float(KIND_TTL["inbox"]), force=force)

    def welcome(self, *, force: bool = False) -> Dict[str, Any]:
        """★ 3.41.0：**欢迎短讯**（H&R 的唯一自动来源）。

        一次抓列表 → 挑「欢迎」主题 → 再一次抓正文；7 天缓存，**不重复花 PV**。
        返回事实：``{ok, id, subject, body, cached, error}``；挑不到就是 ``ok=False``（不猜）。
        """
        cached = self._c.facts.get("site", f"{self.sid}|welcome", float(KIND_TTL["welcome"]))
        if cached is not None and not force and isinstance(cached.value, dict):
            v = dict(cached.value)
            v["cached"] = True
            return v
        res = self.inbox(force=force)
        if not res.ok:
            return {"ok": False, "error": res.error or "收件箱抓取失败"}
        rows = parse_mail_list(res.text)
        pick = pick_welcome_mail(rows)
        if not pick:
            out = {"ok": False, "error": "收件箱没有欢迎短讯", "mail_count": len(rows)}
            self._c.facts.put_cached("site", f"{self.sid}|welcome", out, float(KIND_TTL["welcome"]),
                                     source=f"site:{self.sid}:inbox", cost=res.cost)
            return out
        mid, subj = pick
        res2 = self.page(MAIL_PAGE.format(mid=int(mid)), kind="welcome", ttl=float(KIND_TTL["welcome"]), force=force)
        if not res2.ok:
            return {"ok": False, "error": res2.error or "短讯正文抓取失败", "id": mid, "subject": subj}
        body = parse_mail_body(res2.text, subj)
        out = {
            "ok": True, "id": mid, "subject": subj, "body": body,
            "links": parse_mail_links(res2.text),
            "cached": bool(res2.cached), "cost": int(res.cost or 0) + int(res2.cost or 0),
        }
        self._c.facts.put_cached("site", f"{self.sid}|welcome", out, float(KIND_TTL["welcome"]),
                                 source=f"site:{self.sid}:mail", cost=out["cost"])
        return out

    def leeching(self, *, force: bool = False) -> Dict[str, Any]:
        """「正在下载」列表（一次抓全 + 促销标记）。"""
        uid = None
        ub = self.user_bar()
        if isinstance(ub, dict):
            uid = ub.get("uid")
        if not uid:
            return {"ok": False, "error": "未解析出 uid"}
        ttl = float(KIND_TTL["leeching"])
        cached = self._c.facts.get("site", f"{self.sid}|leeching", ttl)
        if cached is not None and not force and isinstance(cached.value, dict):
            v = dict(cached.value)
            v["cached"] = True
            return v
        # ★ 19.16.53：依次试 老端点 → AJAX 端点 → 详情页兜底。
        #   老端点 404 / 空表都不再直接判失败；只有「全部端点 HTTP 都失败」才算失败。
        #   有任一端点 200 且空表 = 站点确实没有下载任务（正常返回 rows=[]）。
        pages = (
            LEECH_PAGE.format(uid=int(uid)),
            LEECH_PAGE_AJAX.format(uid=int(uid)),
            LEECH_PAGE_ALT.format(uid=int(uid)),
        )
        rows: List[Dict[str, Any]] = []
        page = pages[0]
        first = None
        any_ok = False
        pv_limited = False
        last_err = ""
        cost = 0
        for cand in pages:
            r = self.page(cand, kind="leeching", ttl=ttl, force=force)
            if first is None:
                first = r
            cost += int(r.cost or 0)
            if r.pv_limited:
                pv_limited = True
                last_err = r.error
                break
            if r.ok:
                any_ok = True
                got = parse_leeching_rows(r.text)
                if got:
                    rows = got
                    page = cand
                    break
            else:
                last_err = r.error
        res = first
        if not any_ok and not rows:
            return {"ok": False, "error": last_err or "下载中列表端点均不可用",
                    "uid": int(uid), "pv_limited": pv_limited}
        out = {"ok": True, "uid": int(uid), "page": page, "rows": rows,
               "cache_hit": bool(res.cached) if res else False, "at": time.time()}
        self._c.facts.put_cached("site", f"{self.sid}|leeching", out, ttl,
                                 source=f"site:{self.sid}:{page}", cost=cost)
        return dict(out)

    def signin_page(self, *, force: bool = False) -> Fetched:
        """签到页（访问即签到；一天最多 2 次 = 首次 + 一次失败重试，由闸门 KIND_DAY_CAP 保证）。"""
        return self.page("attendance.php", kind="signin", ttl=KIND_TTL["signin"], force=force)

    def signin(self, *, force: bool = False) -> Dict[str, Any]:
        res = self.signin_page(force=force)
        if not res.ok:
            return {
                "ok": False, "error": res.error, "pv_limited": res.pv_limited,
                "cached": bool(res.cached), "cost": res.cost,
            }
        facts = parse_signin(res.text)
        facts.update({"cached": bool(res.cached), "cost": res.cost, "at": time.time()})
        return facts

    def passkey(self, *, page: str = "torrents.php", force: bool = False) -> Dict[str, Any]:
        """抽 passkey/uid/downhash：抽到即落 durable（长期事实，下次不抓）。"""
        key = f"passkey|{self.sid}"
        if not force:
            saved = self._c.facts.durable_get(key)
            if isinstance(saved, dict) and saved.get("passkey"):
                out = dict(saved)
                out["cached"] = True
                return out
        res = self.page(page, kind="passkey", ttl=0.0, force=True)
        if not res.ok:
            return {"ok": False, "error": res.error, "pv_limited": res.pv_limited}
        facts = parse_passkey(res.text)
        facts.update({"ok": True, "cached": False, "cost": res.cost, "at": time.time()})
        if facts.get("passkey"):
            self._c.facts.durable_put(key, facts)
        return facts

    def framework(self, *, force: bool = False) -> Dict[str, Any]:
        """框架/能力识别（一次抓全 + 识别；识别表在 sitecap）。"""
        ttl = float(KIND_TTL["sitecap"])
        key = f"framework|{self.sid}"
        if not force:
            saved = self._c.facts.durable_get(key)
            if isinstance(saved, dict) and saved.get("framework"):
                out = dict(saved)
                out["cached"] = True
                return out
        for path in ("/index.php", "/torrents.php", "/"):
            res = self.page(path, kind="sitecap", ttl=ttl)
            if not res.ok:
                continue
            fw, ev = detect_framework(res.text, str(getattr(self._c._p._get_site(self.sid), "domain", "") or ""))
            if fw:
                out = {"ok": True, "framework": fw, "evidence": ev, "path": path, "at": time.time(), "cost": res.cost}
                self._c.facts.durable_put(key, out)
                return out
            if res.text:
                break
        return {"ok": True, "framework": "", "evidence": "no-marker"}

    def exam(self, *, force: bool = False) -> Dict[str, Any]:
        """考核页原文（解析交 exam 功能，属裁决）。"""
        res = self.page(DEFAULT_PAGE, kind="exam", ttl=KIND_TTL["exam"], force=force)
        return {"ok": res.ok, "text": res.text, "error": res.error, "cached": res.cached, "cost": res.cost}


# ============================================================
# 门面
# ============================================================

class Collect:
    """采集门面：``plugin.collect``。

    只有一扇门：``site(sid).<事实名>()`` / ``mp()`` / ``svc(name)`` / ``dl()`` / ``observe()``。
    """

    def __init__(self, plugin: Any, tier: Any = None) -> None:
        self._p = plugin
        self.budget = Budget(plugin)
        self.observe_registry = Observe()
        self.facts = Facts(plugin, tier)
        self.http = Http(plugin, self.budget, self.facts, self.observe_registry, tier)
        self._obs = self.observe_registry
        self._svc: Dict[str, Any] = {}
        # 预登记（观测里能看见"有这些采集者"）
        for kind, ttl in KIND_TTL.items():
            self._obs.register(f"site.{kind}", scope=SCOPE_SITE, ttl=ttl, cost=1, note="站点网页")

    # ------------------------------------------------------------ 站点
    def site(self, site_id: Any) -> SiteView:
        return SiteView(self, site_id)

    def is_api_site(self, site_id: Any) -> bool:
        """该站是否「API 鉴权站」（馒头：x-api-key，无 cookie）。★ 3.42.0"""
        return self.http.is_api_site(site_id)

    # ------------------------------------------------------------ 服务/本地（登记 + 计时）
    def svc(self, name: str) -> Any:
        """外部服务采集器（豆瓣 / IYUU 云端 / OpenList）。只登记与计时，实现仍在其模块。"""
        self._obs.register(f"svc.{name}", scope=SCOPE_SERVICE, note="外部服务")
        return self._svc.get(name)

    def register_service(self, name: str, obj: Any = None) -> None:
        """登记一个外部服务采集者（豆瓣/IYUU/云盘…），只为「看得见」。"""
        if obj is not None:
            self._svc[name] = obj
        self._obs.register(f"svc.{name}", scope=SCOPE_SERVICE, note="外部服务")

    def dl(self) -> Any:
        """下载器采集器（实现仍在 ``downloader_ops``，这里只登记）。"""
        self._obs.register("local.downloader", scope=SCOPE_LOCAL, note="下载器 API")
        return getattr(self._p, "_downloader_ops", None)

    def timer(self, key: str, site: Any = None) -> "_Timer":
        """给「实现仍在别处」的采集点用的计时上下文（登记进观测，不改实现）。"""
        return _Timer(self._obs, key, site)

    def observe(self) -> Dict[str, Any]:
        """``/debug/collect`` 的数据：注册表 + 最近抓取 + 配额 + worker 注册原因。"""
        snap = self._obs.snapshot()
        snap["budget"] = self._budget_snapshot()
        snap["day_caps"] = dict(KIND_DAY_CAP)
        snap["kinds"] = dict(KIND_TTL)
        return snap

    def _budget_snapshot(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"sites": {}}
        try:
            sites = {int(t.site_id): t for t in self._p._task_configs.values() if int(getattr(t, "site_id", 0) or 0)}
        except Exception:  # noqa: BLE001
            sites = {}
        for sid in sites:
            try:
                out["sites"][str(sid)] = {
                    "name": self._p._live_site_name(sid) if hasattr(self._p, "_live_site_name") else str(sid),
                    "used": self.budget.used(sid),
                    "budget": self.budget.budget(sid),
                    "blocked": self.budget.blocked(sid),
                    "by_kind": {
                        k: self.budget.day_used(sid, k)
                        for k in KIND_TTL
                        if self.budget.day_used(sid, k)
                    },
                }
            except Exception:  # noqa: BLE001
                continue
        out["default"] = int(getattr(self._p, "_pv_default_budget", 0) or 0)
        return out

    def mark_worker(self, name: str, *, registered: bool, reason: str = "") -> None:
        self._obs.mark_worker(name, registered=registered, reason=reason)

    def log(self, msg: str, level: str = "info") -> None:
        try:
            self._p._log(msg, level)
        except Exception:  # noqa: BLE001
            pass


class _Timer:
    """``with collect.timer("local.downloader", site=1):`` —— 只登记耗时，不改实现。"""

    def __init__(self, obs: Observe, key: str, site: Any = None) -> None:
        self._obs = obs
        self._key = key
        self._site = site
        self._t0 = 0.0

    def __enter__(self) -> "_Timer":
        self._t0 = time.time()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._obs.record(
            self._key, ok=exc is None, ms=(time.time() - self._t0) * 1000.0,
            site=self._site, detail=str(exc or ""),
        )
        return False
