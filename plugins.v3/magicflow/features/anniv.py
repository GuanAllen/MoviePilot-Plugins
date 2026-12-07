# -*- coding: utf-8 -*-
"""魔流 · anniv —— 站庆看板（数据源：savept.icu「PT监护室」）。

只展示**用户已在 MP 添加的站点**的站庆信息，不铺监护室全量 100+ 站。
监护室首页是服务端渲染的静态 HTML：每张卡片一个 `.card-link`，带
`data-status` / `data-anniversary` / `data-search` / `data-opentime`，
卡内有 `.anniversary-badge`（「站庆 N 天」= 距下次站庆 N 天）、
`.duration-badge`（「存活 N 年 M 天」）、`.card-title`（站名）、图标。

设计：
  * 抓取与解析分离：`_anniv_parse(html)` 是**模块级纯函数**，断言测试直接喂样本；
  * 缓存 6 小时（站庆是慢变量，日级变化），命中零请求；`refresh=1` 强制重抓；
  * 与 `_list_sites()` 按域名匹配（精确 → 注册域 → 站名别名），只回我方站；
  * 抓不到/解析为空 → 返回缓存的上一份（若有）或明确错误，**不编造站庆数据**。
"""

import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from app.schemas import Response

from ..kvstore import cache_get, cache_set

ANNIV_URL = "https://savept.icu/"
ANNIV_CACHE_KEY = "anniv_v1"
ANNIV_TTL = 6 * 3600.0              # 6 小时：站庆倒计时按天变，没必要频繁抓

# 卡片链接：href + 一串 data-*（顺序可能变，所以逐项宽松抓取）
_CARD_RE = re.compile(r'<a\s+href="([^"]+)"[^>]*class="card-link"([^>]*)>(.*?)</a>',
                      re.S | re.I)
_ATTR_RE = re.compile(r'data-([a-z-]+)="([^"]*)"', re.I)
_BADGE_RE = re.compile(r'class="anniversary-badge"[^>]*>\s*(.*?)\s*</div>', re.S | re.I)
_DUR_RE = re.compile(r'class="duration-badge"[^>]*>\s*(.*?)\s*</div>', re.S | re.I)
_TITLE_RE = re.compile(r'class="card-title"[^>]*>\s*(.*?)\s*</div>', re.S | re.I)
_ICON_RE = re.compile(r'<img\s+class="site-icon"\s+src="([^"]+)"', re.I)
_TXT_RE = re.compile(r'<[^>]+>')
# ★ 19.17.24：病危通知区「<a class=site-tag title=最后正常时间:…>站名</a> 已抢救 N 小时」
_RESCUE_RE = re.compile(
    r'<a\s+([^>]*class="site-tag"[^>]*)>(.*?)</a>\s*已抢救\s*(\d+)\s*小时',
    re.S | re.I)
_ANY_ATTR_RE = re.compile(r'([a-zA-Z-]+)="([^"]*)"', re.I)


def _rescue_parse(html: str) -> List[Dict[str, Any]]:
    """纯函数：监护室「病危通知」区 → 抢救中站点列表。缺失字段留空，不猜。"""
    out: List[Dict[str, Any]] = []
    if not html or not isinstance(html, str):
        return out
    for m in _RESCUE_RE.finditer(html):
        attrs, body, hours = m.group(1) or '', m.group(2) or '', m.group(3) or ''
        a = {k.lower(): v for k, v in _ANY_ATTR_RE.findall(attrs)}
        href = str(a.get('href') or '').strip()
        host = _host_of(href)
        if not host:
            continue
        title = str(a.get('title') or '').strip()
        last = re.sub(r'^最后正常时间[：:]\s*', '', title).strip()
        out.append({
            'host': host,
            'host_norm': _norm_host(host),
            'registrable': _registrable(_norm_host(host)),
            'url': href,
            'name': _clean_text(body),
            'search': _clean_text(body).lower(),
            'rescue_hours': int(hours or 0),
            'last_normal': last,
        })
    return out


def _clean_text(s: Any) -> str:
    return re.sub(r'\s+', ' ', _TXT_RE.sub(' ', str(s or ''))).strip()


def _host_of(url: Any) -> str:
    """从 href 取小写主机名（无端口），失败返回空串。"""
    try:
        return (urlparse(str(url or '')).hostname or '').strip().lower()
    except Exception:  # noqa: BLE001
        return ''


def _norm_host(s: Any) -> str:
    """归一化：去协议 / www / 路径，仅留主机名。"""
    h = _host_of(s) if '://' in str(s or '') else str(s or '').strip().lower()
    if '://' not in str(s or '') and '/' in h:
        h = h.split('/', 1)[0]
    return h[4:] if h.startswith('www.') else h


def _registrable(host: str) -> str:
    """注册域（最后两段）：解决 `web.yemapt.org` vs `www.yemapt.org` 子域漂移。"""
    parts = [p for p in str(host or '').split('.') if p]
    return '.'.join(parts[-2:]) if len(parts) >= 2 else str(host or '')


def _days_of(text: Any) -> int:
    """从「站庆 358 天」/「还有 1 天站庆」取天数；死亡/无数字返回 -1。"""
    m = re.search(r'(\d+)\s*天', str(text or ''))
    return int(m.group(1)) if m else -1


def _anniv_parse(html: str) -> List[Dict[str, Any]]:
    """纯函数：监护室 HTML → 卡片列表。任何字段缺失都留空，不猜。"""
    out: List[Dict[str, Any]] = []
    if not html or not isinstance(html, str):
        return out
    for m in _CARD_RE.finditer(html):
        href, attrs, body = m.group(1), m.group(2) or '', m.group(3) or ''
        a = {k.lower(): v for k, v in _ATTR_RE.findall(attrs)}
        host = _host_of(href)
        if not host:
            continue
        anniv_txt = _clean_text((_BADGE_RE.search(body) or [None, ''])[1])
        dur_txt = _clean_text((_DUR_RE.search(body) or [None, ''])[1])
        title = _clean_text((_TITLE_RE.search(body) or [None, ''])[1])
        icon = (_ICON_RE.search(body) or [None, ''])[1]
        # data-opentime 在卡片**内层 div** 上（不在 <a> 的属性里），要从 body 抓
        body_attrs = {k.lower(): v for k, v in _ATTR_RE.findall(body)}
        open_time = str(body_attrs.get('opentime') or a.get('opentime') or '').strip()
        status = str(a.get('status') or '').strip().lower()
        out.append({
            'host': host,
            'host_norm': _norm_host(host),
            'registrable': _registrable(_norm_host(host)),
            'url': str(href).strip(),
            'name': title,
            'search': str(a.get('search') or '').strip().lower(),
            'status': status,
            'anniv_flag': str(a.get('anniversary') or '').strip().lower() == 'yes',
            'anniv_text': anniv_txt,
            'days': _days_of(anniv_txt),
            'alive_text': dur_txt,
            'open_time': open_time,
            'year': str(a.get('year') or '').strip(),
            'icon': str(icon or '').strip(),
        })
    return out


def _match_site(site: Dict[str, Any], cards: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """我方一站 → 监护室卡片。精确主机 → 注册域 → 站名别名，都不中返回 None。"""
    dom = _norm_host(str(site.get('domain') or ''))
    name = str(site.get('name') or '').strip().lower()
    if not dom and not name:
        return None
    if dom:
        for c in cards:
            if c['host_norm'] == dom:
                return c
    reg = _registrable(dom)
    if reg:
        # ★ 19.17.24b：注册域兜底**不能排除 reg==dom**——我方 domain 可能是注册域
        #   （`soulvoice.club`），而监护室卡片是子域（`pt.soulvoice.club`），
        #   旧条件 `reg != dom` 会跳过比对导致漏配。双方注册域相等就该命中。
        for c in cards:
            if c.get('registrable') == reg:
                return c
    if name:
        for c in cards:
            if name in c['search'] or name in c['name'].lower():
                return c
    return None


class AnnivMixin:
    """站庆看板：抓监护室 → 只回我方站 → 缓存。"""

    def anniv_rescue_of(self, domain: Any, name: Any = '', max_age: float = 0) -> Optional[Dict[str, Any]]:
        """★ 签到降噪用：某域名是否在监护室「抢救中」名单。

        只读缓存（不主动抓取，免得签到任务为此阻塞）：缓存内有就返回
        {'rescue_hours','last_normal','url'}，没有/过期返回 None。
        max_age>0 时额外限制缓存刷新时间（秒），防止拿几天的旧状态误判。
        """
        try:
            hit = cache_get(self, 'anniv', ANNIV_CACHE_KEY, ANNIV_TTL * 8)
            if not isinstance(hit, dict) or not hit.get('cards'):
                # ★ 缓存未命中（如签到 worker 线程热层隔离）→ 回源一次，之后有 6h 缓存
                hit = self._anniv_fetch()
            if not isinstance(hit, dict) or not hit.get('rescues'):
                return None
            if max_age > 0 and (time.time() - float(hit.get('fetched_at') or 0)) > max_age:
                return None
            r = _match_site({'domain': domain, 'name': name}, hit.get('rescues') or [])
            if not r:
                return None
            return {
                'rescue_hours': int(r.get('rescue_hours') or 0),
                'last_normal': str(r.get('last_normal') or ''),
                'url': str(r.get('url') or ''),
                'name': str(r.get('name') or ''),
            }
        except Exception:  # noqa: BLE001
            return None

    def _anniv_fetch(self, force: bool = False) -> Dict[str, Any]:
        """返回 {cards, fetched_at, stale, error}；stale=True 表示用的是旧缓存。"""
        if not force:
            hit = cache_get(self, 'anniv', ANNIV_CACHE_KEY, ANNIV_TTL)
            if isinstance(hit, dict) and hit.get('cards'):
                # 旧缓存没有 rescues 字段 → 补空，别让调用方 KeyError
                return {**hit, 'rescues': hit.get('rescues') or [], 'stale': False, 'error': ''}
        html = ''
        try:
            from app.sdk.network import RequestUtils  # noqa: WPS433
            # ★ 19.17.23b：RequestUtils 没有 ua 参数（ua=True 会 InvalidHeader 直接失败）
            resp = RequestUtils(timeout=25).get_res(url=ANNIV_URL)
            if resp and resp.ok:
                html = resp.text or ''
        except Exception as err:  # noqa: BLE001
            try:
                self._log(f'站庆看板:抓取监护室失败 {err}', 'warning')
            except Exception:  # noqa: BLE001
                pass
        cards = _anniv_parse(html)
        rescues = _rescue_parse(html)
        if not cards:
            # 抓取失败/页面改版 → 沿用上一份缓存，别返回空把界面清空
            old = cache_get(self, 'anniv', ANNIV_CACHE_KEY, ANNIV_TTL * 8)
            if isinstance(old, dict) and old.get('cards'):
                return {**old, 'rescues': old.get('rescues') or [], 'stale': True,
                        'error': 'source_unavailable'}
            return {'cards': [], 'rescues': rescues, 'fetched_at': 0, 'stale': False,
                    'error': 'source_empty' if html else 'source_unavailable'}
        out = {'cards': cards, 'rescues': rescues, 'fetched_at': time.time(),
               'stale': False, 'error': ''}
        cache_set(self, 'anniv', ANNIV_CACHE_KEY, out, ANNIV_TTL)
        return out

    def get_anniv(self, refresh: Any = '') -> Response:
        """功能端点：只回用户已添加站点的站庆信息（只读）。"""
        force = str(refresh or '').strip().lower() in ('1', 'true', 'yes', 'on')
        try:
            got = self._anniv_fetch(force=force)
            cards = got.get('cards') or []
            rescues = got.get('rescues') or []
            # 19.17.26：站庆看板要能看到**已下线**的站（濒死站的抢救/站庆信息仍有参考价值），
            #   故用全量站点表（业务功能仍走 `_list_sites()` 剔除下线站）。
            sites = self._list_sites_all() if callable(getattr(self, '_list_sites_all', None)) else []
            rows: List[Dict[str, Any]] = []
            matched_hosts: set = set()
            for s in (sites or []):
                if not isinstance(s, dict):
                    continue
                c = _match_site(s, cards)
                # ★ 抢救信息可能与站点卡片分开（病危通知区），单独匹配
                r = _match_site(s, rescues)
                near = bool(c and c.get('anniv_flag')
                            and c.get('status') != 'offline'
                            and 0 <= int(c.get('days') or -1) <= 30)
                row = {
                    'site_id': s.get('id') or s.get('site_id'),
                    'site_name': str(s.get('name') or '').strip(),
                    'domain': str(s.get('domain') or '').strip(),
                    'matched': c is not None,
                    'near': near,
                    'days': int(c.get('days')) if c else -1,
                    'anniv_text': c.get('anniv_text') if c else '',
                    'alive_text': c.get('alive_text') if c else '',
                    'open_time': c.get('open_time') if c else '',
                    'status': c.get('status') if c else '',
                    'icon': c.get('icon') if c else '',
                    'anniv_url': c.get('url') if c else '',
                    # ★ 19.17.24：监护室抢救状态（签到降噪也用这份判断）
                    'rescue_hours': int(r.get('rescue_hours') or 0) if r else 0,
                    'last_normal': str(r.get('last_normal') or '') if r else '',
                }
                if c:
                    matched_hosts.add(c['host_norm'])
                rows.append(row)
            rows.sort(key=lambda r: (not r['near'], r['days'] if r['days'] >= 0 else 9999,
                                     r['site_name']))
            near_count = sum(1 for r in rows if r['near'])
            matched_count = sum(1 for r in rows if r['matched'])
            return Response(success=True, data={
                'items': rows,
                'total': len(rows),
                'matched': matched_count,
                'near_count': near_count,
                'source': 'savept.icu',
                'fetched_at': got.get('fetched_at') or 0,
                'stale': bool(got.get('stale')),
                'error': got.get('error') or '',
            })
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f'站庆看板读取失败：{err}')
