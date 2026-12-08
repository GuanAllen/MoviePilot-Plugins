# -*- coding: utf-8 -*-
"""魔流 · rss —— 站点 RSS 订阅（只读）+ 凭据管理。

两类站点都支持：
  · NexusPHP：`/torrentrss.php?passkey=<passkey>`（只需 passkey）
  · 自有接口：整条 RSS URL（如 YemaPT `/api/rss/torrents?rssToken=...`）

凭据存插件数据表（`rss_passkeys`），回显一律脱敏；本模块只发 GET。
"""

import base64
import hashlib
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from app.schemas import Response
from app.sdk.logging import logger
from fastapi import Body

from ..common import (
    RSS_CN_BATCH,
    RSS_CN_RETRY_SEC,
    RSS_CN_TITLE_KEY,
    RSS_MTEAM_PAGE_SIZE,
    RSS_MTEAM_ROTATE_DAYS,
    RSS_MTEAM_TKEYS,
    RSS_PASSKEY_KEY,
    RSS_RENEW_BOOT_DELAY_SEC,
    RSS_RENEW_EXP_DAYS,
    RSS_RENEW_MIN_DAYS,
    RSS_RENEW_STATE_KEY,
    RSS_RENEW_TICK_MINUTES,
)
from ..kvstore import cache_get, cache_set
from ..collect import api_endpoint, parse_desc_cn_title, parse_resolution, parse_rss_items
from ..collect_rows import parse_mteam_rows
from ..tags import media_fetch_torrent

RSS_TTL = 300.0
#: ★ 19.16.92 起**不再使用**：推送改为挂「站点新种」伪任务（标签 ``魔流-<站>-新种``，
#   ``魔流-新种`` 会被 ``parse_tag`` 解成「无站点的新种职务」，与真职务撞车）。
#   常量留着只为兼容 19.16.90/91 留下的历史种（它们身上还贴着这条标签）。
RSS_DL_TAG = "魔流-新种"
#: 19.16.90：用户手动选过的下载目录（最多留 5 条，供弹窗下次直接选）
RSS_DL_DIRS_KEY = "rss_dl_dirs"
_PK_RE = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
_SECRET_Q_RE = re.compile(r"(passkey|rssToken|token|key|sign|t|uid)=([^&]+)", re.I)
_BAD_NAME_RE = re.compile(r"[\\/:*?\"<>|\r\n\t]+")


def _torrent_filename(title: str) -> str:
    """标题 → 安全的 ``.torrent`` 文件名（去路径分隔符、压空格、截断 120 字）。"""
    base = _BAD_NAME_RE.sub(" ", str(title or "")).strip(" .")
    base = re.sub(r"\s+", " ", base)[:120].strip(" .") or "magicflow-torrent"
    return base + ".torrent"


# ── 19.16.71：三种站点的 RSS 形态差异（同一页要能都说清楚）──────────────
#   ① NexusPHP 普通站：`torrentrss.php?passkey=<32 位>`
#   ② 签名 token 站：`torrentrss.php?rows=50&exp=180&passkey=<hash>x<ts>x<uid>x<exp>x<签名>`
#      —— 会**过期**（站点表单选 30/60/90/180 天），到期只回一句纯文本
#      `RSS Link has expired, You need to get a new one!`；续期见 features/rssrenew.py
#   ③ API 站（馒头）：默认走 `/torrent/search` + `/torrent/genDlToken`
#      （老 `torrentrss.php` 返前端骨架、`/api/rss/torrents` 已下线）；
#      ★ 19.16.87：站点另有 `rss.m-team.cc/api/rss/fetch` 官方订阅，
#      用户把整条链接存进 creds.rss_url 后**优先走这条 RSS**（中文副标题直接进 title）。
_XML_HEAD_RE = re.compile(r"<\?xml|<rss[\s>]|<feed[\s>]", re.I)
#: 裸 `&`（音乐乌托邦的 enclosure 里 `&passkey=` 没转义）→ 补齐，否则严格解析器直接报错
_BARE_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9A-Fa-f]+);)")
#: 站点「不给你 RSS」时的那几句原文 → 人话（顺序有讲究：先认最具体的）
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
#: ★ 19.16.82：YemaPT 等站的 title 前缀是 `[电影]/[剧集]/[动漫]` 类型标签。
#:   这些标签本身含中文，但**不代表片名有中文**——判「title 是不是已有中文片名」
#:   之前必须先剔掉，否则描述里的中文片名会被短路跳过。只认开头 ≤8 字的短标签。
_RSS_TITLE_TAG_RE = re.compile(r"^\s*(?:\[[^\[\]]{1,8}\]\s*)+")
def _rss_desc_cn_ok(cn: Any) -> bool:
    """描述里的「片名行」是不是真片名：挡掉发布组名 ``totheglory,套套哥,听听歌``。

    判据只认一种特征：逗号分隔多段、且**第一段是纯 ASCII 且不含空格**（发布组/
    字幕组名单的典型形态）。``Only Joling 第二季`` 这种英文开头+中文季集的真片名
    不含逗号，照常保留；宁可放过一条组名，也不误伤站点明确给的中文名。
    """
    text = str(cn or "").strip()
    if "," not in text:
        return True
    first = text.split(",", 1)[0].strip()
    return not (first and " " not in first and all(ord(ch) < 128 for ch in first))


def _rss_has_cjk(text: Any) -> bool:
    return bool(_CJK_RE.search(str(text or "")))


_RSS_ERROR_HINTS = (
    (re.compile(r"rss link has expired", re.I),
     "站点 RSS 链接已过期（签名有效期到了）：可在站点重新生成，或等自动续期"),
    (re.compile(r"old passkey no support", re.I),
     "该站不支持用 passkey 下载种子（需要 Cookie 通道）"),
    (re.compile(r"invalid passkey|passkey[^<]{0,12}(invalid|expired|not|错误)", re.I),
     "站点拒绝了 passkey（无效或已在站点重置）"),
    (re.compile(r"takelogin|login\.php|请先登录|not logged in|未登录|Guest", re.I),
     "站点未登录 / 登录态失效（这条 RSS 需要 Cookie）"),
)
_API_TID_RE = re.compile(r"[?&](?:id|tid)=(\d+)")


def _rss_looks_xml(text: str) -> bool:
    return bool(_XML_HEAD_RE.search(str(text or "")[:400]))


def _rss_fix_amp(text: str) -> str:
    """把 XML 里的裸 ``&`` 补成 ``&amp;``（只在确认是 XML 时调用，别去改 HTML）。"""
    return _BARE_AMP_RE.sub("&amp;", str(text or ""))


#: ★ 19.16.85：有的站**不给种子、只把一句提示塞成一条 item**（PTT 低等级账号实测：
#:   `RSS获取成功：频率限制提醒，整点自动更新10分钟。`）。这类条目**没有任何下载链**，
#:   和真种子（NexusPHP/API 站一定带 enclosure 或 size）能干净分开，所以判据不去猜语气，
#:   只看「整批条目全都没下载链 + 有一条命中提示词」。
_RSS_NOTICE_RE = re.compile(
    r"RSS\s*获取成功|频率限制|RSS\s*订阅功能|仅对[^。]{0,20}开放|Power\s*User|"
    r"权限不足|无\s*权限|请先登录|not\s+allowed|permission\s+denied", re.I)


def _rss_notice_of(items: Any) -> str:
    """整条 RSS 只有「站点提示语」而没有种子 → 一句人话；否则返回空串。"""
    rows = [r for r in (items or []) if isinstance(r, dict)]
    if not rows:
        return ""
    for r in rows:
        if str(r.get("enclosure") or "").strip():
            return ""
        if r.get("size") not in (None, "", 0, "0"):
            return ""
    blob = " ".join(f"{r.get('title') or ''} {r.get('desc') or ''}" for r in rows)
    if not _RSS_NOTICE_RE.search(blob):
        return ""
    if re.search(r"仅对|开放|Power\s*User|权限", blob, re.I):
        return ("站点没有给种子，只回了一条权限/限流提示：这类订阅通常只对较高等级账号开放"
                "（如 PTT 要 Power User 及以上），或要等它整点刷新")
    return ("站点没有给种子，只回了一条提示（不是解析失败）：多半是账号等级不够"
            "（如 PTT 的 RSS 只对 Power User 开放），也可能要等它整点刷新")


def _rss_reason(text: str) -> str:
    """非 XML 返回 → 一句人话（认不出来就退回「返回不是 RSS」）。"""
    blob = str(text or "")[:1200]
    for pat, msg in _RSS_ERROR_HINTS:
        if pat.search(blob):
            return msg
    # ★ 不去剥 HTML 标签：去标签属于「页面解析」，按铁律 1 归 collect_parse
    #   （这里只需要一句提示文案，剥了反而越界）。纯文本就带原文片段，带标签就只描述。
    plain = re.sub(r"\s+", " ", blob).strip()
    if plain and "<" not in plain:
        return f"返回不是 RSS：{plain[:80]}"
    return "返回不是 RSS（站点返回的是网页，可能未登录、被拦截，或已不提供订阅）"


def _rss_api_tid(value: Any) -> str:
    """从 ``download.php?id=1303439`` / 纯数字 / guid 里取馒头种子 ID。"""
    raw = str(value or "").strip()
    m = _API_TID_RE.search(raw)
    if m:
        return m.group(1)
    return raw if raw.isdigit() else ""


# ── 19.16.71：签名 token（会过期）────────────────────────────────────
# 高清杜比的「passkey」其实是 ``<hash8>x<ts10>x<uid>x<exp天数>x<签名32>``：
#   · ts  = **生成时刻**（epoch 秒）      · exp = **有效天数**（站点选项 30/60/90/180）
#   ⇒ 到期 = ts + exp 天，可以本地精算，不用等站点回那句 ``RSS Link has expired``。
# 判形状而不是认域名：将来别的站改成签名制，这里自动接管；32 位普通密钥永远不匹配。
_SIGNED_TOKEN_RE = re.compile(
    r"(?:^|[?&]passkey=)([0-9A-Za-z]{6,12}x[0-9]{9,11}x[0-9]{1,10}x[0-9]{1,4}x[0-9A-Za-z]{16,64})")
_SIGNED_TOKEN_FULL_RE = re.compile(
    r"^[0-9A-Za-z]{6,12}x[0-9]{9,11}x[0-9]{1,10}x[0-9]{1,4}x[0-9A-Za-z]{16,64}$")


def parse_signed_token(value: Any) -> Dict[str, Any]:
    """从 passkey 或整条 RSS URL 里解析签名 token；不是签名型就返回 ``{}``。"""
    raw = str(value or "").strip()
    m = _SIGNED_TOKEN_RE.search(raw)
    tok = m.group(1) if m else (raw if _SIGNED_TOKEN_FULL_RE.match(raw) else "")
    if not tok:
        return {}
    parts = tok.split("x")
    try:
        ts, uid, days = int(parts[1]), str(parts[2]), int(parts[3])
    except (IndexError, ValueError):
        return {}
    if ts < 1_000_000_000 or days <= 0 or days > 3650:
        return {}
    exp_at = ts + days * 86400
    return {
        "token": tok, "ts": ts, "uid": uid, "exp_days": days,
        "generated_at": ts, "expires_at": exp_at,
        "days_left": round((exp_at - time.time()) / 86400.0, 1),
    }



class RssMixin:
    # ------------------------------------------------------------ 凭据存储
    def _rss_store(self) -> Dict[str, Any]:
        try:
            raw = self.get_data(RSS_PASSKEY_KEY)
            return dict(raw) if isinstance(raw, dict) else {}
        except Exception as err:  # noqa: BLE001
            logger.debug(f"rss 凭据读取失败: {err}")
            return {}

    def _rss_save_store(self, data: Dict[str, Any]) -> None:
        self.save_data(key=RSS_PASSKEY_KEY, value=dict(data or {}))

    # -------------------------------------------------- 中文片名（19.16.75）
    def _rss_cn_store(self) -> Dict[str, Any]:
        """发布名 → 中文名缓存（``{发布名: {"cn": ..., "tried": ts}}``）。

        走插件持久数据（``get_data``），与凭据同一层：识别一条 1~3s，
        不能每次开弹窗都认一遍；认不出的记 ``tried``，隔天再试。
        """
        try:
            raw = self.get_data(RSS_CN_TITLE_KEY)
            return dict(raw) if isinstance(raw, dict) else {}
        except Exception as err:  # noqa: BLE001
            logger.debug(f"rss 中文名缓存读取失败: {err}")
            return {}

    def _rss_cn_save(self, store: Dict[str, Any]) -> None:
        try:
            self.save_data(key=RSS_CN_TITLE_KEY, value=dict(store or {}))
        except Exception as err:  # noqa: BLE001
            logger.warning(f"rss 中文名缓存写入失败（忽略）：{err}")

    def _rss_cn_apply(self, items: List[Dict[str, Any]]) -> List[str]:
        """把已识别的中文名贴到条目上（``cn_title``），返回待识别的发布名。

        ★ 只贴缓存里有的；没识别出来就留原英文，不阻塞列表渲染。
        """
        store = self._rss_cn_store()
        now = time.time()
        todo: List[str] = []
        for it in items or []:
            name = str(it.get("title") or "").strip()
            it.setdefault("cn_title", "")
            # ★ 19.16.78：title 尾部 `[片名 | 年份 | …]` 是站点最结构化的副标题
            #   （RSS 带 ismalldescr=1 时 description 为空），优先级最高。
            #   ★ 必须先于「title 含中文就跳过」的短路：这种 title 的中文正是方括号副标题。
            cn = str(it.get("title_cn") or "").strip()
            if cn and _rss_has_cjk(cn):
                it["cn_title"] = cn
                continue
            # ★ 19.16.82：`[电影] Haganai …[中文副标题]` 的「电影」和副标题都不算
            #   「片名有中文」→ 剔掉前缀类型标签、只看第一个 `[` 之前的主体再判，
            #   让下面的描述兜底生效；缓存键仍用原始 name，不受影响。
            if not name or _rss_has_cjk(_RSS_TITLE_TAG_RE.sub("", name).split("[", 1)[0]):
                continue
            # ★ 19.16.76：站点描述里的「◎片名/中文名」行次准、且零网络。
            #   描述没给（咖啡/NovaHD/星陨阁/YemaPT 的描述纯英文）才查缓存/排识别链。
            cn = str(it.get("desc_cn") or "").strip()
            if cn and _rss_has_cjk(cn) and _rss_desc_cn_ok(cn):
                it["cn_title"] = cn
                continue
            # 描述字段可能因缓存来自旧版（没 desc_cn）→ 现场从 desc 再抠一次，零成本。
            if not cn:
                cn = parse_desc_cn_title(it.get("desc"))
                if cn and _rss_desc_cn_ok(cn):
                    it["cn_title"] = cn
                    continue
            rec = store.get(name)
            cn = str(rec.get("cn") or "").strip() if isinstance(rec, dict) else ""
            if cn:
                it["cn_title"] = cn
                continue
            tried = float(rec.get("tried") or 0.0) if isinstance(rec, dict) else 0.0
            if now - tried >= RSS_CN_RETRY_SEC:
                todo.append(name)
        return todo

    def _rss_cn_worker(self, names: List[str]) -> None:
        """后台逐条补中文名：发布名 →「识别链」→ 中文片名 → 写缓存。

        单条 1~3s（TMDB），几十条同步做会把 `/rss` 拖死 → 只跑一批（``RSS_CN_BATCH``），
        认不出的记 ``tried`` 隔天再试。识别链拿不到中文就留英文，**绝不编造**。
        """
        try:
            from ..recommend import recognize  # noqa: WPS433
        except Exception as err:  # noqa: BLE001
            logger.warning(f"rss 中文名识别链不可用（忽略）：{err}")
            return
        store = self._rss_cn_store()
        ok = 0
        for name in (names or [])[:RSS_CN_BATCH]:
            media = None
            try:
                media = recognize(name)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"rss 中文名识别失败「{name[:40]}」：{err}")
            cn = str(getattr(media, "title", "") or "").strip() if media is not None else ""
            if not _rss_has_cjk(cn):
                cn = ""
            store[name] = {"cn": cn, "tried": time.time()}
            if cn:
                ok += 1
            self._rss_cn_save(store)
            if getattr(self, "_rss_cn_stop", False):
                break
        logger.info(f"RSS 中文名补录一轮：{ok}/{min(len(names or []), RSS_CN_BATCH)} 条")

    def _rss_cn_kick(self, names: List[str]) -> None:
        """有英文名待补时启一个后台线程；正在跑就跳过（别开一堆并发烧 TMDB）。"""
        if not names or getattr(self, "_rss_cn_running", False):
            return
        self._rss_cn_running = True

        def _done() -> None:
            try:
                self._rss_cn_worker(names)
            finally:
                self._rss_cn_running = False

        try:
            threading.Thread(target=_done, daemon=True, name="mf-rss-retitle").start()
        except Exception as err:  # noqa: BLE001
            self._rss_cn_running = False
            logger.warning(f"rss 中文名后台任务启动失败（忽略）：{err}")

    def _rss_entry_of(self, sid: Any) -> Dict[str, Any]:
        # MP 站点表已有 rss 列 → 优先用；passkey 由插件补（MP 没有该列）
        # ★ JSON 优先：creds 里的 rss_url / passkey
        try:
            cred = self._cred_record(sid)
            if str(cred.get("rss_url") or "").strip():
                return {"url": str(cred.get("rss_url")).strip(), "at": 0, "_src": "creds"}
            if str(cred.get("passkey") or "").strip():
                return {"passkey": str(cred.get("passkey")).strip(), "at": 0, "_src": "creds"}
        except Exception:  # noqa: BLE001
            pass
        # MP 站点 rss（历史/手工配置）兜底
        try:
            site = self._get_site(sid)
            rss_url = str(getattr(site, "rss", "") or "").strip() if site else ""
            if rss_url:
                return {"url": rss_url, "at": 0, "_src": "mp"}
        except Exception:  # noqa: BLE001
            pass
        rec = self._rss_store().get(str(sid))
        if isinstance(rec, dict):
            return dict(rec)
        if isinstance(rec, str) and rec:
            return {"passkey": rec}
        return {}
    @staticmethod
    def _rss_mask_secret(value: str) -> str:
        value = str(value or "")
        if not value:
            return ""
        if len(value) <= 8:
            return value[:2] + "****"
        return f"{value[:4]}…{value[-4:]}"

    @classmethod
    def _rss_mask_url(cls, url: str) -> str:
        def _sub(m):
            return f"{m.group(1)}={cls._rss_mask_secret(m.group(2))}"
        return _SECRET_Q_RE.sub(_sub, str(url or ""))

    def _rss_entry_view(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        url = str(rec.get("url") or "")
        pk = str(rec.get("passkey") or "")
        if url:
            return {"kind": "url", "masked": self._rss_mask_url(url), "configured": True}
        if pk:
            return {"kind": "passkey", "masked": self._rss_mask_secret(pk), "configured": True}
        return {"kind": "", "masked": "", "configured": False}

    def _rss_cred_url(self, sid: Any) -> str:
        """只在 **creds 里显式存过整条 RSS URL** 时返回非空。

        ★ 不能拿 ``_rss_url_of`` 代替：它还有「MP 站点 rss 列」兜底，而馒头那列
        是旧 ``kp.m-team.cc/torrentrss.php``（SPA 骨架）。拿兜底值判通道会把
        用户刚配好的官方 RSS 又打回 API 站。
        """
        try:
            rec = self._rss_entry_of(sid) or {}
            return str(rec.get("url") or "").strip() if rec.get("_src") == "creds" else ""
        except Exception:  # noqa: BLE001
            return ""

    def _rss_url_of(self, site: Any) -> str:
        rec = self._rss_entry_of(getattr(site, "id", ""))
        url = str(rec.get("url") or "").strip()
        if url:
            return url
        pk = str(rec.get("passkey") or "").strip()
        base = str(getattr(site, "url", "") or "").rstrip("/")
        if pk and base:
            return f"{base}/torrentrss.php?passkey={pk}"
        return ""

    # ------------------------------------------------------------ API 站（馒头）
    def _rss_is_api(self, site: Any) -> bool:
        """该站能不能走「API 通道」取新种（馒头：站点已取消 RSS）。

        判据是**能力**而不是站点 id：通道表里配了 ``search`` 端点 = 能按页检索新种。
        ★ 为什么必须带这条：叶PT（YemaPT）也是 API 鉴权站，但它通道里只有 ``list``，
        **没有 search**，而且它的 RSS（``/api/rss/torrents?rssToken=``）本来是好的 ——
        只按 ``is_api_site`` 分流会把它从「能看」打到「鉴权失败」。
        """
        try:
            coll = getattr(self, "collect", None)
            sid = int(getattr(site, "id", 0) or 0)
            if coll is None or not sid or not coll.is_api_site(sid):
                return False
            return bool(api_endpoint(site, "search"))
        except Exception:  # noqa: BLE001
            return False

    def _rss_fetch_api(self, site: Any, limit: int) -> Dict[str, Any]:
        """API 站取「最近新种」：``/torrent/search`` → 统一展示条目。

        字段映射复用候选链的 ``parse_mteam_rows``（促销/做种/时间口径只有一份），
        本层只多做一件事：把候选行翻成展示条目，并给出一个**可点**的
        ``enclosure``（馒头网页下载页）——真正下载时后端会换成签名直链。
        """
        sid = str(getattr(site, "id", "") or "")
        out: Dict[str, Any] = {"has_passkey": True, "configured": True, "kind": "api",
                               "ok": False, "items": [], "message": "",
                               "fetched_at": time.time()}
        coll = getattr(self, "collect", None)
        if coll is None:
            out["message"] = "采集门面未就绪（插件尚未初始化完成）"
            return out
        try:
            view = coll.site(int(sid))
            res = view.api_search("", page=1, size=max(1, min(100, int(limit or 30))))
        except Exception as err:  # noqa: BLE001
            out["message"] = f"API 检索异常：{err}"
            return out
        if not res.get("ok"):
            out["message"] = f"站点 API 检索失败：{res.get('error') or '未知错误'}"
            return out
        base = str(getattr(site, "url", "") or "").rstrip("/")
        cands = parse_mteam_rows(
            res.get("rows") or [],
            site_name=str(getattr(site, "name", "") or ""),
            domain=str(getattr(site, "domain", "") or ""),
            site_url=base,
            site_id=int(sid) if sid.isdigit() else 0,
        )
        items: List[Dict[str, Any]] = []
        for c in cands[: max(1, int(limit or 30))]:
            tid = str(getattr(c, "api_tid", "") or "")
            if getattr(c, "is_double_free", False):
                promo = "2X免费"
            elif getattr(c, "is_free", False):
                promo = "免费"
            else:
                promo = ""
            items.append({
                "title": str(getattr(c, "title", "") or ""),
                "link": str(getattr(c, "page_url", "") or ""),
                "guid": f"api:{tid}",
                "pub": str(getattr(c, "pubdate", "") or ""),
                "category": "",
                "comments": "",
                "size": str(int(getattr(c, "size", 0) or 0)),
                "enclosure": f"{base}/download.php?id={tid}" if tid and base else "",
                "promo": promo,
                "seeders": getattr(c, "seeders", None),
                "leechers": getattr(c, "leechers", None),
                "resolution": parse_resolution(str(getattr(c, "title", "") or "")),
                "desc": "",
                "api_tid": tid,
            })
        out["items"] = items
        out["ok"] = bool(items)
        out["message"] = (f"{len(items)} 条（API 通道）" if items
                          else "站点 API 没有返回条目")
        if items:
            out["rss_url"] = f"{base}/api/torrent/search"
        return out

    # ------------------------------------------------------------ 配置 / 保存
    def get_rss_config(self) -> Response:
        # passkey 我们存；RSS / API Key 读 MP 站点（MP 已有列）
        try:
            rows: List[Dict[str, Any]] = []
            for item in self._list_sites() or []:
                sid = item.get("id")
                if sid is None:
                    continue
                site = self._get_site(sid)
                rss_url = str(getattr(site, "rss", "") or "") if site else ""
                apikey = str(getattr(site, "apikey", "") or "") if site else ""
                pk = self._cred_get(sid, "passkey")
                # ★ 19.16.71：API 站（馒头）用的是 apikey，别在页面上报「未配置 passkey」
                is_api = bool(site is not None and self._rss_is_api(site))
                feed_url = self._rss_cred_url(sid)
                kind = "url" if feed_url else ("api" if is_api else ("passkey" if pk else ""))
                masked = (self._rss_mask_url(feed_url) if feed_url else
                          (self._rss_mask_secret(apikey) if is_api
                           else self._rss_mask_secret(pk)))
                rows.append({
                    "site_id": sid,
                    "site_name": str(item.get("name") or item.get("domain") or sid),
                    "domain": str(item.get("domain") or ""),
                    "has_passkey": bool(pk),
                    "configured": bool(feed_url or pk or (is_api and apikey)),
                    "kind": kind,
                    "masked": masked,
                    "mp_rss_set": bool(rss_url),
                    "mp_apikey_set": bool(apikey),
                    "saved_at": 0,
                })
            rows.sort(key=lambda x: int(x.get("site_id") or 0))
            return Response(success=True, data={
                "sites": rows,
                "saved": sum(1 for r in rows if r.get("configured")),
                "total": len(rows),
            })
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"读取 RSS 配置失败：{err}")
    def save_rss_passkey(self, site_id: Any = None, passkey: Any = "") -> Response:
        # 只收 passkey；RSS URL / API Key 在 MP 站点里配
        try:
            sid = str(site_id or "").strip()
            if not sid:
                return Response(success=False, message="缺少 site_id")
            raw = str(passkey or "").strip()
            if raw.lower().startswith(("http://", "https://")):
                return Response(success=False,
                                message="RSS URL 请在 MP 站点配置里填（这里只存 passkey）")
            return self.save_cred(site_id=sid, field="passkey", value=raw)
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"保存 passkey 失败：{err}")
    # ------------------------------------------------------------ 抓取 / 解析

    # 19.10.30：RSS 解析已下沉 ``collect.parse_rss_items``（铁律 1「解析归采集」）。
    #   这里只剩「抓 + 判是不是 RSS + 缓存」；调用点见 ``_rss_fetch``。

    def _rss_fetch(self, site: Any, limit: int) -> Dict[str, Any]:
        """抓一次站点 RSS 并给出「能不能用」的结论（**不做解析**）。

        解析已归 ``collect.parse_rss_items``；这里只负责三件事：取 passkey 拼 URL、
        抓回来判「是不是 RSS」（有些站返回登录页 / passkey 被拒）、把结果连同
        ``ok/message`` 一起交给上层缓存。失败一律降级成 ``ok=False`` + 人话 message，
        不抛 —— 这个入口是给 UI 刷新用的，抛异常会白屏。
        """
        sid = str(getattr(site, "id", "") or "")
        # ★ 19.16.71/87：API 站（馒头）默认走 API；但用户显式配了官方 RSS URL
        #   就优先走 RSS —— 它的 title 方括号里直接带中文副标题，API 通道没有。
        #   判据只看 creds.rss_url，别用 MP 站点 rss 兜底（馒头那列是 SPA 骨架）。
        if self._rss_is_api(site) and not self._rss_cred_url(sid):
            return self._rss_fetch_api(site, limit)
        url = self._rss_url_of(site)
        # ★ 19.17.16：NexusPHP 的 torrentrss.php 默认只吐十几条，界面选 30/50/100
        #   时必须在订阅 URL 上明确要 rows=<n>。实测财神(8)：不带 rows 时
        #   limit=10 回 10 条、limit=30/50/100 都只回 11 条（站点默认上限），
        #   解析层没有丢条目 —— 不是前端/缓存的问题。
        #   只给「passkey 型 torrentrss.php」追加：签名 token / API 通道的 URL
        #   改一个字符就失效（馒头 genlink / 高清杜比签名 token），绝不能碰。
        if url and "torrentrss.php" in url and "passkey=" in url and "rows=" not in url:
            url = f"{url}&rows={max(1, min(100, int(limit or 30)))}"
        rec = self._rss_entry_of(sid)
        view = self._rss_entry_view(rec)
        out: Dict[str, Any] = {"has_passkey": bool(view.get("configured")),
                               "configured": bool(view.get("configured")),
                               "kind": view.get("kind") or "",
                               "ok": False, "items": [],
                               "message": "", "fetched_at": time.time()}
        if not url:
            out["message"] = "未配置 passkey / RSS 链接"
            return out
        # ★ 19.10.31：抓取改走 collect 唯一出口（铁律 2「只有一只手碰网络」）。
        #   两条实质收益，不只是「统一」：
        #     · RSS URL 是**用户可配**的（creds.rss_url 任意字符串）→ 裸 RequestUtils
        #       等于开了一个 SSRF 口子，谁都能让插件去抓内网地址；走门面后自动过
        #       ``_url_allowed_for_site`` 的同域校验。
        #     · 原先这 16 个站的 RSS 请求**完全不出现在 PV 账本和观测里**（盲区），
        #       现在过闸门 + 记账 + ``kind="rss"`` 可观测。
        #   ⚠ 行为差异（已评估接受）：
        #     · 门面 timeout 固定 60（原 site.timeout=15）→ 慢站点更宽容、卡住时更久；
        #     · 原 ``site.proxy`` 分支取消 —— 门面不支持站级代理。实测生产 16 站
        #       proxy 全为 0，当前无影响；将来真要支持代理，应在门面 ``_request``
        #       里统一加，而不是让每个采集点自己拼 RequestUtils。
        coll = getattr(self, "collect", None)
        if coll is None:
            out["message"] = "采集门面未就绪（插件尚未初始化完成）"
            return out
        got = coll.http.text(sid, url, kind="rss")
        if not got.ok:
            out["message"] = got.error or "站点无响应"
            return out
        text = got.text or ""
        if not text:
            out["message"] = "站点无响应"
            return out
        # ★ 19.16.71：先认「给的是不是 XML」，再补裸 `&` 再解析。
        #   原先是看正文里有没有 "passkey" 字样 + 有没有 "<rss"，两个判据都太软：
        #     · 音乐乌托邦的 XML 合法、只是 `&passkey=` 没转义 → 旧判据放行，解析阶段
        #       才抛 ``invalid token: line 38, column 72``（用户看到的是解析器黑话）；
        #     · 高清杜比过期时回的是纯文本 `RSS Link has expired…` → 旧判据回
        #       「返回不是 RSS（可能未登录或被拦截）」，把「换链接」说成「登录」。
        if not _rss_looks_xml(text):
            out["message"] = _rss_reason(text)
            return out
        text = _rss_fix_amp(text)
        try:
            items = parse_rss_items(text, max(1, int(limit or 30)))
            notice = _rss_notice_of(items)
            if notice:
                # ★ 19.16.85：站点把「提示语」当种子返回时，宁可报「没有种子」，
                #   也别在界面上显示一条假种子（PTT 低等级就是这样）。
                out["ok"] = False
                out["message"] = notice
                out["rss_url"] = self._rss_mask_url(url)
                return out
            out["items"] = items
            out["ok"] = True
            out["message"] = f"{len(out['items'])} 条"
            out["rss_url"] = self._rss_mask_url(url)
            return out
        except Exception as err:  # noqa: BLE001
            out["message"] = f"RSS 解析失败：{err}"
            return out

    def get_rss_state(self, site_id: Any = None, limit: Any = 30, refresh: Any = None) -> Response:
        try:
            lim = max(1, min(200, int(limit or 30)))
            force = bool(self._as_bool_arg(refresh))
            want = str(site_id).strip() if site_id not in (None, "", "0") else ""
            rows: List[Dict[str, Any]] = []
            for item in self._list_sites() or []:
                sid = item.get("id")
                if sid is None or (want and str(sid) != want):
                    continue
                site = self._get_site(sid)
                if not site:
                    continue
                rec = self._rss_entry_of(sid)
                token = str(rec.get("url") or rec.get("passkey") or "")
                key = f"{sid}:{lim}:{hashlib.sha1(token.encode()).hexdigest()[:8] if token else 'none'}"
                data = None if force else cache_get(self, "rss", key, RSS_TTL)
                if not isinstance(data, dict):
                    data = self._rss_fetch(site, lim)
                    cache_set(self, "rss", key, data, RSS_TTL)
                row = dict(data)
                row.update({
                    "site_id": sid,
                    "site_name": str(item.get("name") or item.get("domain") or sid),
                    "domain": str(item.get("domain") or ""),
                })
                # ★ 19.16.75：中文名只读缓存贴上去（零网络）；有英文名待补 → 后台识别一批，
                #   本轮先显示英文（不阻塞），下次刷新就能看到中文。
                pending = self._rss_cn_apply(row.get("items") or [])
                if pending:
                    self._rss_cn_kick(pending)
                rows.append(row)
            return Response(success=True, data={
                "sites": rows,
                "total": sum(len(r.get("items") or []) for r in rows),
                "with_passkey": sum(1 for r in rows if r.get("configured")),
            })
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"读取 RSS 失败：{err}")

    # ------------------------------------------------------------ 单条下载
    def _rss_passkey_of(self, sid: Any, site: Any) -> str:
        """站点 RSS passkey：插件自存优先，其次从凭据 URL / MP 站点 rss 列里抠。"""
        try:
            rec = self._rss_entry_of(sid)
            pk = str(rec.get("passkey") or "").strip()
            if pk:
                return pk
            m = re.search(r"[?&]passkey=([A-Za-z0-9._-]+)", str(rec.get("url") or ""))
            if m:
                return m.group(1)
        except Exception:  # noqa: BLE001
            pass
        try:
            m = re.search(r"[?&]passkey=([A-Za-z0-9._-]+)", str(getattr(site, "rss", "") or ""))
            if m:
                return m.group(1)
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _rss_auth_url(self, url: str, site: Any, pk: str) -> str:
        """给下载链补 ``passkey``，变成免登录直链。

        NexusPHP 的 ``download.php`` 认 ``?passkey=``：实测咖啡站带它以后**不带任何 Cookie**
        也能直接回真种子（200 + application/x-bittorrent）。好处是 Cookie 过期时下载仍然可用
        —— 正是「站点登录」失效那一刻最需要下载的场景。
        只对同域链接补，别把凭据发给第三方域；链接里已经有就不重复加。
        """
        if not url or not pk:
            return url
        if re.search(r"[?&](passkey|torrent_pass)=", url, re.I):
            return url
        # 只给站点自己的主机补（同域或子域）；别把凭据带到第三方域
        try:
            uh = (urlparse(url).hostname or "").lower()
            sh = (urlparse(str(getattr(site, "url", "") or "")).hostname or "").lower()
            if not uh or not sh or not (uh == sh or uh.endswith("." + sh)):
                return url
        except Exception:  # noqa: BLE001
            return url
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}passkey={pk}"

    # ------------------------------------------------------------ 单条下载（交付/取字节）
    def _rss_bytes(self, site: Any, site_id: str, url: str, title: str) -> Dict[str, Any]:
        """取一条种子的字节（叠 cookie / UA / referer，单条下载不额外扣 PV）。

        ``ok`` 的判据是 **bencode 头**，不是「HTTP 200」——站点拒绝时会回 200 + 一坨
        文本（``Old Passkey no Support!`` / ``invalid passkey`` / 登录页），
        直接丢给下载器只会变成「种子内容解析失败」的噪声。
        """
        row = {
            "site": int(site_id) if str(site_id).isdigit() else 0,
            "site_name": str(getattr(site, "name", "") or site_id),
            "title": title,
            "enclosure": url,
            "site_cookie": getattr(site, "cookie", "") or None,
            "site_ua": getattr(site, "ua", "") or None,
            "page_url": str(getattr(site, "url", "") or ""),
        }
        data, code, msg = media_fetch_torrent(self, row, pv_gate=False)
        return {"ok": bool(data and data[:1] == b"d"), "data": data or b"",
                "code": code or "", "msg": str(msg or "")}

    def _rss_deliver(self, site: Any, site_id: str, title: str, data: bytes, mode: str,
                     save_path: str = "", *, want_import: bool = True,
                     item: Optional[Dict[str, Any]] = None) -> Response:
        """已取到真种子字节 → 按 mode 交付（``file`` 回 base64 / 默认推下载器）。

        ★ 19.16.90：``save_path`` 由用户在下拉里选（弹窗「下载到」）。为空才回落到
        「默认任务模板 → 下载器全局」——「新种」里的东西不一定要进媒体库，
        有的（如 AV）只想丢进某个固定目录自己看着办。

        ★ 19.16.92：push 不再「丢进 qB 就不管」，改走**站点新种伪任务**（``__rss__``）：
          加种即挂职务 → 下完转「资源」→ 按 ``want_import`` 决定要不要整理入库 → 归静默。
          好处是 H&R 由 ``__hr_host__`` 照常接管、资源进账本、种子受静默闸与清理闸保护；
          取的字节仍只有这一份（``content=data``），不会为挂任务再请求站点一次。
        """
        if mode == "file":
            # 浏览器侧场景：站点要 Cookie 才能下种，直链给浏览器会拿到登录页 → 后端取好再回传
            return Response(success=True, message=f"已取到种子（{len(data)} 字节）", data={
                "filename": _torrent_filename(title),
                "b64": base64.b64encode(data).decode("ascii"),
                "bytes": len(data),
            })
        name = str(getattr(site, "name", "") or site_id)
        try:
            dl = self._get_downloader("qbittorrent")
        except Exception:  # noqa: BLE001
            dl = None
        if dl is None or not getattr(dl, "is_available", False):
            return Response(success=False, message="下载器不可用：请先在「设置 → 下载与目录」确认")
        dest = ""
        try:
            # ★ 19.17.20：脏目录一律当没填，回落默认 —— 宁可落错到默认目录，
            #   也不要让下载器建出一个叫 `[object Object]` 的文件夹
            dest = self._rss_clean_dir(save_path) or self._rss_clean_dir(
                self._ondemand_default_save_path())
        except Exception:  # noqa: BLE001
            dest = self._rss_clean_dir(save_path)
        _it = item if isinstance(item, dict) else {}
        _promo = str(_it.get("promo") or "")
        row = {
            "site": int(site_id) if str(site_id).isdigit() else 0,
            "site_name": name,
            "title": title,
            "cn_title": str(_it.get("cn_title") or ""),
            "subtitle": str(_it.get("subtitle") or ""),
            "enclosure": str(_it.get("enclosure") or ""),
            "size": float(_it.get("size_bytes") or 0) if _it.get("size_bytes") else 0.0,
            # 只是落账用（免费/计费），判错不影响下载行为
            "downloadvolumefactor": 0 if "免费" in _promo else 1,
            "hit_and_run": bool(_it.get("hit_and_run")),
        }
        res = self._ondemand_download(
            row, task=None, title=title, content=data,
            kind="rss", save_path=dest, want_import=bool(want_import))
        if not res.get("ok"):
            return Response(success=False, message=str(res.get("message") or "添加失败"))
        h = str(res.get("hash") or "").lower()
        self._log(f"RSS:{name} 手动下载「{title[:40] or h[:12]}」→ {h[:12]}…"
                  + ("（下完整理入库）" if want_import else "（只转资源，不入库）"))
        self._rss_remember_dir(dest)
        return Response(success=True, message=(
            "已加入下载器，下完自动整理入库" if want_import
            else "已加入下载器（下完只转资源，不整理入库）"), data={
            "hash": h, "site_id": site_id, "site_name": name,
            "dir": dest, "bytes": len(data), "kind": "rss",
            "managed": True, "want_import": bool(want_import),
        })

    def _rss_link_of(self, site: Any, site_id: str, url: str, auth_url: str, title: str) -> Response:
        """复制直链：**先验能取到种子**再决定给哪条（60 秒内同一链接复用结论）。

        为什么不能直接把补了 passkey 的链回给用户：有站点（高清杜比）的
        ``download.php`` 明说不认 passkey（回 ``Old Passkey no Support!``），
        用户在别处粘这条链会拿到一坨文本。这里退而成其次：
        passkey 链能下就给免登录链，不能下就给「需 Cookie 的链」并说清楚。
        """
        key = hashlib.sha1(f"{url}|{auth_url}".encode()).hexdigest()[:12]
        cached = cache_get(self, "rsslink", key, 60.0)
        if isinstance(cached, dict) and cached.get("url"):
            return Response(success=True, message=str(cached.get("message") or "已生成下载直链"),
                            data=dict(cached))
        note = ""
        ok_url = ""
        for cand, is_auth in ((auth_url, True), (url, False)):
            got = self._rss_bytes(site, site_id, cand, title)
            if got["ok"]:
                ok_url = cand
                if not is_auth:
                    note = "（该站不支持免登录直链，已改用需 Cookie 的链接）"
                break
        if not ok_url:
            return Response(success=False, message=(
                "这条种子取不回来：passkey 与站点 Cookie 都被拒（登录态可能已失效，"
                "可到「站点登录」更新 Cookie 后重试）"))
        out = {
            "url": ok_url,
            "filename": _torrent_filename(title),
            "with_passkey": bool(ok_url == auth_url and auth_url != url),
        }
        msg = "已生成免登录下载直链" + note if out["with_passkey"] else "已生成下载直链" + note
        cache_set(self, "rsslink", key, {**out, "message": msg}, 60.0)
        return Response(success=True, message=msg, data=out)

    def _rss_api_dl_url(self, site: Any, tid: str) -> Dict[str, Any]:
        """馒头：种子 ID → 签名直链（``/torrent/genDlToken``，只认 query ``?id=``）。

        ★ 19.17.2：``force=True`` 保持 —— 签名直链是**一次性**的（取一次种就失效），
        不能按 120s 缓存复用，否则同一颗种子第二次点击必报「站点未返回内容」
        （19.17.0 就是这么坏掉的）。现签本身只要 ~0.9s，不值得为省这一次请求换正确性。
        """
        coll = getattr(self, "collect", None)
        if coll is None:
            return {"ok": False, "error": "采集门面未就绪"}
        try:
            return coll.site(int(getattr(site, "id", 0) or 0)).api_dl_token(str(tid), force=True)
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "error": f"{type(err).__name__}: {err}"}

    def _rss_download_api(self, site: Any, site_id: str, url: str, title: str,
                          mode: str, body: Dict[str, Any], save_path: str = "",
                          *, want_import: bool = True,
                          item: Optional[Dict[str, Any]] = None) -> Response:
        """API 站（馒头）下载：网页 ``download.php`` 拿不到种，必须换签名直链。"""
        tid = _rss_api_tid((body or {}).get("tid")) or _rss_api_tid(url)
        if not tid:
            return Response(success=False, message="该站按种子 ID 下载（链接里没有 id=…）")
        tok = self._rss_api_dl_url(site, tid)
        if not tok.get("ok") or not str(tok.get("url") or "").strip():
            return Response(success=False,
                            message=f"生成下载直链失败：{tok.get('error') or '站点没有返回链接'}")
        dl_url = str(tok.get("url") or "").strip()
        if mode == "link":
            return Response(success=True, message="已生成签名下载直链（站点侧限时有效）", data={
                "url": dl_url,
                "filename": _torrent_filename(title),
                "with_passkey": True,
                "kind": "api",
            })
        got = self._rss_bytes(site, site_id, dl_url, title)
        if not got["ok"]:
            if not got["data"]:
                reason = got["msg"] or got["code"]
                return Response(success=False,
                                message=(reason if reason.startswith("取种子失败")
                                         else f"取种子失败：{reason}"))
            return Response(success=False, message="签名直链没有返回种子文件（可能已过期，重试一次即可）")
        resp = self._rss_deliver(site, site_id, title, got["data"], mode, save_path=save_path,
                                 want_import=want_import, item=item)
        try:
            if resp.success and isinstance(resp.data, dict):
                resp.data["via"] = "api"
        except Exception:  # noqa: BLE001
            pass
        return resp

    def download_rss_item(self, payload: Any = Body(default=None)) -> Response:
        """把 RSS 里的一条种子交付出去：``mode=push``（默认）推下载器 / ``mode=file`` 回种子文件 / ``mode=link`` 回可用直链。

        为什么先自己取字节再推，而不是把 ``enclosure`` 直接丢给下载器：RSS 里的
        ``download.php?id=`` 多数**不含 passkey**，裸请求会 302 到 login.php（实测咖啡站就是），
        下载器拿到的只会是登录页。所以这里先把 passkey 补进链接（免登录直链），
        统一走 ``media_fetch_torrent``（再叠 cookie/UA/referer + PV 记账）取真字节，
        失败也能回人话原因，而不是让用户对着 qB 里一个 0 字节任务猜。
        """
        body: Dict[str, Any] = payload if isinstance(payload, dict) else {}
        sid = str(body.get("site_id") or "").strip()
        url = str(body.get("url") or "").strip()
        title = str(body.get("title") or "").strip()
        mode = str(body.get("mode") or "push").strip().lower()
        # ★ 19.16.90：弹窗里选的下载目录（空 → 回落到默认任务模板 / 下载器全局）
        # ★ 19.17.20：入口先收敛，挡住前端把选项对象串成 `[object Object]` 传进来
        save_path = self._rss_clean_dir(body.get("save_path"))
        # ★ 19.16.92：弹窗里的「下载完整理入库」（默认开；AV 这类关掉就只转资源不入库）
        want_import = body.get("want_import")
        want_import = True if want_import is None else bool(want_import)
        # 条目的展示字段（中文名/促销/大小），只用于落账与日志，取不到也不影响下载
        item = {
            "cn_title": str(body.get("cn_title") or "").strip(),
            "subtitle": str(body.get("subtitle") or "").strip(),
            "promo": str(body.get("promo") or "").strip(),
            "enclosure": url,
            "size_bytes": body.get("size_bytes") or 0,
            "hit_and_run": body.get("hit_and_run"),
        }
        if not sid:
            return Response(success=False, message="缺少 site_id：先选站点")
        if not url.lower().startswith(("http://", "https://")):
            return Response(success=False, message="下载链接无效：需要 http(s) 地址")
        site = self._get_site(sid)
        if site is None:
            return Response(success=False, message=f"站点不存在（id={sid}）")
        # ★ 19.16.71/87：API 站（馒头）默认换签名直链；配了官方 RSS URL 时，
        #   enclosure 自带 sign/t/uid，直接按普通 RSS 下载链取字节即可。
        #   签名直链宿主是 api.*（与站点域不同），所以**先分流再做同域校验**。
        # ★ 19.16.95（9kg）：前端只传 tid 时一律现签直链 —— 订阅里的 `dlv2?sign=&t=`
        #   是**抓取那一刻**签的，列表放着不动就会过期，拿它下载会 403。
        if _rss_api_tid((body or {}).get("tid")) and self._rss_is_api(site):
            return self._rss_download_api(site, sid, url, title, mode, body,
                                          save_path=save_path,
                                          want_import=want_import, item=item)
        if self._rss_is_api(site) and not self._rss_cred_url(sid):
            return self._rss_download_api(site, sid, url, title, mode, body,
                                          save_path=save_path,
                                          want_import=want_import, item=item)
        # ★ 同域校验：URL 来自前端参数，不校验等于给插件开了个 SSRF 口子
        if not self._url_allowed_for_site(url, site):
            return Response(success=False, message="下载链接不是该站点域名下的地址，已拒绝")
        # 补 passkey → 免登录直链（Cookie 过期也能下）
        auth_url = self._rss_auth_url(url, site, self._rss_passkey_of(sid, site))
        if mode == "link":
            # 「复制链接」用：**先验能取到种子**再决定给免登录链还是回 Cookie 链
            return self._rss_link_of(site, sid, url, auth_url, title)
        got = self._rss_bytes(site, sid, auth_url, title)
        if not got["ok"] and auth_url != url:
            # ★ 19.16.71：签名 token 站（高清杜比）的 download.php 明说 `Old Passkey no Support!`
            #   —— 补 passkey 反而把「能下」变成「不能下」。回退到原链（只带 Cookie）再取一次；
            #   回退成功就用它，回退也失败就**拿回退那次的正文判原因**（比第一次的准）。
            retry = self._rss_bytes(site, sid, url, title)
            if retry["ok"] or retry["data"]:
                got = retry
        if not got["ok"]:
            if not got["data"]:
                reason = got["msg"] or got["code"]
                # 上游 msg 本身常以「取种子失败」开头，别叠成两句一样的话
                return Response(success=False,
                                message=(reason if reason.startswith("取种子失败")
                                         else f"取种子失败：{reason}"))
            hint = _rss_reason(got["data"].decode("utf-8", "ignore"))
            if "不支持用 passkey" in hint:
                hint = "该站不支持免登录直链，Cookie 通道也没取到种子（登录态可能已失效）"
            return Response(success=False, message=f"取回的不是种子文件：{hint}")
        return self._rss_deliver(site, sid, title, got["data"], mode, save_path=save_path,
                                 want_import=want_import, item=item)

    # ------------------------------------------------ 贴链接下载（19.17.28）
    def _site_for_download_url(self, url: str) -> Optional[Any]:
        """从下载直链反查「已添加的站点」，不认未知域名（堵住任意 URL 的 SSRF 口子）。

        ★ 不能只比注册域：馒头 API 链是 ``api.m-team.io``，站点域是 ``kp.m-team.cc``，
        注册域不同，但主体词 ``m-team`` 一样。取去通用前缀后的主体词比对，且只在
        ``_list_sites()``（已剔下线站）里找。
        """
        try:
            host = (urlparse(str(url or '')).hostname or '').strip().lower()
        except Exception:  # noqa: BLE001
            return None
        if not host:
            return None
        generic = {'www', 'api', 'tracker', 'download', 'pt', 'com', 'net', 'org',
                   'io', 'cc', 'cn', 'me', 'tv', 'xyz', 'club', 'top', 'site'}
        def tokens(h: Any) -> set:
            return {p for p in str(h or '').lower().replace('https://', '').replace('http://', '').split('.')
                    if len(p) >= 3 and p not in generic}
        ht = tokens(host)
        if not ht:
            return None
        hits = []
        for s in (self._list_sites() or []):
            # ★ 19.17.28 实测：`_list_sites()` 返回的是 **dict**（不是站点对象），
            #   用 getattr 取 domain 一律空串 → 永远认不出站。dict 取键，再换回对象。
            dom = str(s.get('domain', '') if isinstance(s, dict) else getattr(s, 'domain', '')) if s else ''
            if not (tokens(dom) & ht):
                continue
            sid_ = str((s.get('id') if isinstance(s, dict) else getattr(s, 'id', '')) or '')
            obj = self._get_site(sid_) if sid_ else None
            if obj is not None:
                hits.append(obj)
            elif not isinstance(s, dict):
                hits.append(s)
        for s in hits:  # 签名链多为 API 站，多站命中时优先
            if self._rss_is_api(s):
                return s
        return hits[0] if hits else None

    def download_rss_url(self, payload: Any = Body(default=None)) -> Response:
        """贴一条或**多条**（换行/逗号/分号/空格分隔）种子直链 → 认站 → 挂新种岗位下载。

        逐条独立成败：一条坏链接不影响其它条，回报汇总 + 每条明细。一次最多 20 条，
        防止误贴整页文本把下载器灌满。
        """
        body = payload if isinstance(payload, dict) else {}
        raw = str(body.get('url') or '').strip()
        urls = [u for u in re.split(r'[\r\n,，;；\s]+', raw)
                if str(u or '').lower().startswith(('http://', 'https://'))]
        if not urls:
            return Response(success=False, message='请先粘贴 http(s) 种子下载链接（一行一个）')
        truncated = len(urls) > 20
        if truncated:
            urls = urls[:20]
        results: List[Dict[str, Any]] = []
        # ★ 19.17.31：多条并行（最多 4 路）——串行贴 5 条就会撞 nginx 30s 网关超时（502），
        #   而每条现签+取字节本身只要几秒。按原顺序回显，逐条成败不受影响。
        def one(u: str) -> Dict[str, Any]:
            try:
                r = self._download_one_rss_url(u, body)
                return {'url': u, 'success': bool(r.success), 'message': str(r.message or '')}
            except Exception as err:  # noqa: BLE001
                return {'url': u, 'success': False, 'message': f'{type(err).__name__}: {err}'}
        if len(urls) == 1:
            results.append(one(urls[0]))
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(one, u): u for u in urls}
                for fut in as_completed(futures):
                    results.append(fut.result())
            order = {u: i for i, u in enumerate(urls)}
            results.sort(key=lambda x: order.get(x.get('url'), 999))
        ok = sum(1 for x in results if x['success'])
        bad = len(results) - ok
        first_bad = next((x['message'] for x in results if not x['success']), '')
        msg = f'{len(results)} 条链接：成功 {ok} 条' + (f'，失败 {bad} 条（{first_bad}）' if bad else '')
        if truncated:
            msg += '；一次最多 20 条，其余已忽略'
        return Response(success=bool(ok), message=msg, data={
            'total': len(results), 'ok': ok, 'failed': bad, 'results': results})

    def _download_one_rss_url(self, url: str, body: Dict[str, Any]) -> Response:
        """单条链接的落链：签名直链（``api.m-team.io/api/rss/dlv2?…``）常已过期；
        只要能取出 tid，API 站一律现签新链，贴旧链接也能下。"""
        site = None
        sid = str(body.get('site_id') or '').strip()
        if sid:
            site = self._get_site(sid)
        if site is None:
            site = self._site_for_download_url(url)
        if site is None:
            return Response(success=False,
                            message='链接里的站点不在我的站点列表里；先在 MoviePilot 添加该站，或用「站点新种」页下载')
        sid = str(getattr(site, 'id', '') or sid).strip()
        tid = _rss_api_tid(url)
        name = str(getattr(site, 'name', '') or sid)
        title = str(body.get('title') or '').strip() or (f'{name} {tid}'.strip() if tid else f'{name} 链接种子')
        return self.download_rss_item({
            'site_id': sid, 'url': url, 'tid': tid, 'title': title,
            'mode': 'push', 'save_path': self._rss_clean_dir(body.get('save_path')),
            'want_import': True if body.get('want_import') is None else bool(body.get('want_import')),
            'cn_title': str(body.get('cn_title') or '').strip(),
            'enclosure': url,
        })

    # ------------------------------------------------------------ 下载目录（19.16.90）
    def _rss_clean_dir(self, path: Any) -> str:
        """把「下载目录」收敛成一个合法绝对路径；不像路径的一律丢弃（返回空串）。

        ★ 19.17.20：目录候选是 ``{path,label}`` 对象列表，前端下拉一旦把**选项对象**
        当值回传，``String(obj)`` 就变成字面 ``[object Object]``。它会被当成真目录
        落库、还会传给下载器建出一个叫 ``[object Object]`` 的文件夹 —— 新种和 9kg
        共用这条链，所以两边一起中招。只在这里拦一次，落库/下发就都干净了。
        """
        if isinstance(path, dict):
            path = path.get("path") or path.get("value") or ""
        p = str(path or "").strip().strip('"').strip("'")
        if not p or len(p) > 512:
            return ""
        low = p.lower()
        if low in ("undefined", "null", "none", "nan", "false", "true",
                   "[object object]", "object object"):
            return ""
        # Python 的 repr（{'path': ...} / <object at 0x...>）与 JS 的 toString 都是垃圾
        if "[object" in low or "<object at 0x" in low or p.startswith("{"):
            return ""
        # 必须是绝对路径：NAS 上是 /vol*/...；Windows 盘符也放行
        if not (p.startswith("/") or (len(p) > 2 and p[1] == ":" and p[2] in ("\\", "/"))):
            return ""
        return p

    def _rss_recent_dirs(self) -> List[str]:
        """用户上次/上几次手动选过的目录（最多 5 条，最新在前）。

        读出时就过一遍 ``_rss_clean_dir`` —— 历史版本可能已经把 ``[object Object]``
        写进了持久化列表，脏值不能因为「早就存下了」就继续当默认目录。
        """
        try:
            rows = self.get_data(RSS_DL_DIRS_KEY) or []
        except Exception:  # noqa: BLE001
            return []
        if not isinstance(rows, (list, tuple)):
            return []
        out: List[str] = []
        for raw in rows:
            p = self._rss_clean_dir(raw)
            if p and p not in out:
                out.append(p)
        return out[:5]

    def _rss_remember_dir(self, path: Any) -> None:
        """记下这次用过的目录：下次弹窗直接可选，不用再手打一遍路径。"""
        p = self._rss_clean_dir(path)
        if not p:
            return
        try:
            rows = [p] + [x for x in self._rss_recent_dirs() if x != p]
            self.save_data(RSS_DL_DIRS_KEY, rows[:5])
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 下载任务（新种在途 / 已完成）

    def rss_tasks(self, limit: int = 50) -> Response:
        """``GET /rss/tasks`` —— 「新种下载」任务清单（在途带进度/速度/ETA + 近期完成）。只读。

        ★ 19.16.93：19.16.92 的新种只活在 pending 槽里，下完一摘就人间蒸发 ——
        主人「下载了一个看不到下载任务状态」。现在与点播**共用同一套行结构**，
        靠 ``kind='rss'`` 分台：点播看 ``/ondemand/items``，新种看这里，互不串台。
        """
        try:
            return Response(success=True, data=self._media_task_items("rss", limit=limit))
        except Exception as e:  # noqa: BLE001
            return Response(success=False, message=f"读取新种任务失败:{e}")

    def rss_act(self, hash: str = "", action: str = "") -> Response:
        """``POST /rss/act`` —— 新种任务行内操作（pause / resume / remove）。

        与点播同一个写口（``tags.media_act``）与**同一个删除闸门**：欠 H&R / 已认领 /
        手动保留一律硬拦（fail-closed），被拦时 ``ok=false``、``blocked=true`` 并附原因。
        归属校验认 ``kind`` —— 在点播页拿同一个 hash 来操作会被拒（两边各管各的）。
        """
        try:
            rep = self._ondemand_act(hash=hash, action=action, kind="rss")
            return Response(success=bool(rep.get("ok")),
                            message=str(rep.get("message") or ""), data=rep)
        except Exception as e:  # noqa: BLE001
            return Response(success=False, message=f"新种操作失败:{e}")

    def rss_dirs(self) -> Response:
        """「新种」下载弹窗的目录候选（只读）。

        候选来四处，按「默认 → 任务 → 下载器 → 最近用过」排：
        ① 插件设置「默认任务模板」的 ``save_path``；② 各任务自己配的目录；
        ③ 下载器(qB)全局保存路径；④ 用户上次选过的（持久化 5 条）。
        同一路径被多个来源命中就合并成一条，label 里写全，避免下拉里出现 4 个一样的路径。
        """
        seen: Dict[str, List[str]] = {}
        order: List[str] = []

        def push(path: Any, label: str) -> None:
            p = self._rss_clean_dir(path)
            if not p:
                return
            if p not in seen:
                seen[p] = []
                order.append(p)
            if label and label not in seen[p]:
                seen[p].append(label)

        default = ""
        try:
            default = self._rss_clean_dir((getattr(self, "_defaults", {}) or {}).get("save_path"))
        except Exception:  # noqa: BLE001
            default = ""
        push(default, "默认目录")
        for task in (getattr(self, "_task_configs", {}) or {}).values():
            push(getattr(task, "save_path", ""),
                 f"任务：{str(getattr(task, 'name', '') or '').strip() or '未命名'}")
        try:
            res = self.get_downloader_prefs()
            data = getattr(res, "data", None) or {}
            push((data or {}).get("save_path") or "", "下载器默认目录")
        except Exception:  # noqa: BLE001
            pass
        for p in self._rss_recent_dirs():
            push(p, "最近使用")
        dirs = [{"path": p, "label": "、".join(seen[p]) or p} for p in order]
        # ★ 默认目录优先「上次用过的」：想丢固定目录的人会连着下好几条，
        #   每次打开都回落媒体目录既费手也危险（可能被目录监控整理走）。
        recent = self._rss_recent_dirs()
        return Response(success=True, data={
            "dirs": dirs,
            "default": (recent[0] if recent else (default or (order[0] if order else ""))),
        })

    # ------------------------------------------------------------ 订阅续期（签名 token 站）
    #  背景：高清杜比的 RSS 链接有有效期（最长 180 天）。到期后站点只回一句纯文本，
    #  页面看起来像「解析失败」。实测同一 uid **允许多条 token 并存** —— 重新生成一条后
    #  正在用的旧链照样 200 且内容一致，所以续期可以「先建 → 验 → 再写回」，零打断。
    def _rss_renew_state(self) -> Dict[str, Any]:
        try:
            raw = self.get_data(RSS_RENEW_STATE_KEY)
            return dict(raw) if isinstance(raw, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _rss_renew_save(self, state: Dict[str, Any]) -> None:
        try:
            self.save_data(key=RSS_RENEW_STATE_KEY, value=dict(state or {}))
        except Exception as err:  # noqa: BLE001
            logger.debug(f"rss 续期状态落库失败: {err}")

    def _rss_token_of(self, sid: Any, site: Any = None) -> Dict[str, Any]:
        """该站当前订阅用的签名 token（没有 / 不是签名型 → ``{}``）。"""
        try:
            rec = self._rss_entry_of(sid)
            for field in ("passkey", "url"):
                info = parse_signed_token(rec.get(field) or "")
                if info:
                    return info
        except Exception:  # noqa: BLE001
            pass
        try:
            info = parse_signed_token(str(getattr(site, "rss", "") or ""))
            if info:
                return info
        except Exception:  # noqa: BLE001
            pass
        return {}

    @staticmethod
    def _rss_genlink_ep(site: Any) -> Dict[str, Any]:
        """该站通道里有没有「重新签发订阅链接」的 API 端点（馒头 ``/rss/genlink``）。

        判据是**能力**不是站点 id：通道表里配了 ``rss_genlink`` 就说明这个站能把
        pageSize / tkeys 一起签进链接。没配 = 只能走 NexusPHP 的 ``getrss.php``。
        """
        try:
            return dict(api_endpoint(site, "rss_genlink") or {})
        except Exception:  # noqa: BLE001
            return {}

    def _rss_genlink_minted_at(self, sid: Any, site: Any = None) -> float:
        """这条官方订阅**何时签发**：优先续期状态里记的，其次从链接里的 ``t=`` 反推。

        ``t`` 是站点的签发时间戳（实测与「现在」几乎一致），拿它做基准比「不知道」强：
        没有它就只能当作「已到轮换点」，虽然也会先验后写，但没必要每次都白跑一次。
        """
        try:
            rec = (self._rss_renew_state().get("sites") or {}).get(str(sid)) or {}
            ts = float(rec.get("minted_at") or 0)
            if ts > 0:
                return ts
        except Exception:  # noqa: BLE001
            pass
        try:
            url = self._rss_url_of(site) if site is not None else ""
            m = re.search(r"[?&]t=(\d{9,13})", str(url or ""))
            if m:
                return float(m.group(1))
        except Exception:  # noqa: BLE001
            pass
        return 0.0

    def _rss_genlink_info(self, sid: Any, site: Any = None) -> Dict[str, Any]:
        """馒头这类「API 签发」订阅的续期信息（与签名 token 站同形，便于共用扫描/展示）。

        ★ 和 token 站的区别：站点不告诉我们有效期，所以 ``expires_at`` 是**轮换日**
          （签发 + 30 天），而不是「链接失效日」。为避免刚换完又立刻再换，实际动作阈值
          取一半（剩 15 天），也就是大约每 15~30 天换一次签，成本 = 一次 POST + 一次 GET。
        """
        minted = self._rss_genlink_minted_at(sid, site)
        exp_at = (minted + RSS_MTEAM_ROTATE_DAYS * 86400.0) if minted > 0 else 0.0
        left = ((exp_at - time.time()) / 86400.0) if minted > 0 else 0.0
        return {
            "expires_at": exp_at,
            "exp_days": int(RSS_MTEAM_ROTATE_DAYS),
            "days_left": left,
            "min_days": float(RSS_MTEAM_ROTATE_DAYS) / 2.0,
            "kind": "genlink",
            "token": "",
            "minted_at": minted,
        }

    @staticmethod
    def _rss_day_text(ts: Any) -> str:
        try:
            return time.strftime("%Y-%m-%d", time.localtime(float(ts)))
        except Exception:  # noqa: BLE001
            return ""

    def _rss_renew_scan(self) -> List[Dict[str, Any]]:
        """挑出「会过期、能自动换」的订阅：签名 token 站 + API 签发站（馒头）。

        普通 32 位 passkey 站（17 个站里的 16 个）永不过期，**不进这个列表**——
        不是为了省事，是为了保证「巡检不给无关站点发任何请求」。

        ★ 19.16.89：馒头这类 API 站不再排除，但要**通道里真有签发端点**才算可续，
          否则（只有 search/list 的 API 站）仍然不进队列，绝不拿不存在的端点去撞。
        """
        rows: List[Dict[str, Any]] = []
        for item in self._list_sites() or []:
            sid = item.get("id")
            if sid is None:
                continue
            site = self._get_site(sid)
            if site is None:
                continue
            name = str(item.get("name") or item.get("domain") or sid)
            if self._rss_is_api(site):
                if not self._rss_genlink_ep(site):
                    continue
                rows.append({"sid": sid, "site": site, "name": name,
                             "info": self._rss_genlink_info(sid, site)})
                continue
            info = self._rss_token_of(sid, site)
            if not info:
                continue
            info = dict(info)
            info.setdefault("min_days", float(RSS_RENEW_MIN_DAYS))
            info.setdefault("kind", "token")
            rows.append({"sid": sid, "site": site, "info": info, "name": name})
        return rows

    def get_rss_renew_state(self, site_id: Any = None) -> Response:
        """订阅续期状态（只读）：只列**签名 token 型**的站，普通 32 位密钥不在这里。"""
        try:
            state = self._rss_renew_state()
            want = str(site_id).strip() if site_id not in (None, "", "0") else ""
            rows: List[Dict[str, Any]] = []
            for row in self._rss_renew_scan():
                sid, info = row["sid"], row["info"]
                if want and str(sid) != want:
                    continue
                rec = (state.get("sites") or {}).get(str(sid)) or {}
                min_days = float(info.get("min_days") or RSS_RENEW_MIN_DAYS)
                rows.append({
                    "site_id": sid,
                    "site_name": row["name"],
                    "kind": str(info.get("kind") or "token"),
                    "expires_at": info["expires_at"],
                    "expires_text": self._rss_day_text(info["expires_at"]),
                    "days_left": info["days_left"],
                    "exp_days": info["exp_days"],
                    "min_days": min_days,
                    "due": info["days_left"] <= min_days,
                    "last_ok": bool(rec.get("ok")),
                    "renewed_at": float(rec.get("renewed_at") or 0),
                    "renewed_text": self._rss_day_text(rec.get("renewed_at") or 0),
                    "message": str(rec.get("message") or ""),
                })
            rows.sort(key=lambda x: int(x.get("site_id") or 0))
            return Response(success=True, data={
                "enabled": True,
                "min_days": RSS_RENEW_MIN_DAYS,
                "exp_days": RSS_RENEW_EXP_DAYS,
                "tick_minutes": RSS_RENEW_TICK_MINUTES,
                "checked_at": float(state.get("checked_at") or 0),
                "checked_text": self._rss_day_text(state.get("checked_at") or 0),
                "sites": rows,
                "total": len(rows),
            })
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"读取续期状态失败：{err}")

    def _rss_renew_form(self, days: int, rows: int = 50) -> Dict[str, Any]:
        """站点 ``getrss.php`` 的提交字段（NexusPHP 标准表单 + 有效期）。

        ★ ``exp`` 必须给：缺了站点直接回「错误的有效期选择」，页面上什么都拿不到。
        """
        return {
            "showrows": str(rows),
            "inclbookmarked": "0",
            "itemtitle": "on",
            "rsstype": "0",
            "exp": str(int(days)),
            "search": "",
            "search_mode": "1",
            "type": "save",
        }

    def _rss_renew_one(self, site: Any, sid: Any, info: Dict[str, Any]) -> Dict[str, Any]:
        """给一个站重新生成订阅链接：签名 token 站走 getrss.php，API 站走 ``/rss/genlink``。"""
        if self._rss_genlink_ep(site):
            return self._rss_renew_genlink(site, sid, info)
        name = str(getattr(site, "name", "") or sid)
        cookie = str(getattr(site, "cookie", "") or "").strip()
        base = str(getattr(site, "url", "") or "").rstrip("/")
        now = time.time()
        if not cookie:
            return {"ok": False, "checked_at": now,
                    "message": "站点没有 Cookie，无法生成新链接（请先到「站点登录」登录一次）"}
        if not base:
            return {"ok": False, "checked_at": now, "message": "站点地址为空"}
        try:
            from app.utils.http import RequestUtils  # noqa: WPS433
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "checked_at": now, "message": f"HTTP 客户端不可用：{err}"}
        ua = str(getattr(site, "ua", "") or "") or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
        # 有效期按「站点支持的最长」试：先 180，不行退回当前 token 的天数，再退 90
        cand_days: List[int] = []
        for d in (int(RSS_RENEW_EXP_DAYS), int(info.get("exp_days") or 0), 90):
            if d > 0 and d not in cand_days:
                cand_days.append(d)
        req = RequestUtils(headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "User-Agent": ua,
        }, timeout=30, referer=f"{base}/getrss.php")
        text = ""
        used_days = 0
        for days in cand_days:
            try:
                res = req.post_res(f"{base}/getrss.php", data=self._rss_renew_form(days),
                                   cookies=cookie)
            except Exception as err:  # noqa: BLE001
                logger.debug(f"rss 续期 POST 异常（{name} exp={days}）: {err}")
                continue
            body = str(getattr(res, "text", "") or "")
            if "torrentrss.php" in body:
                text, used_days = body, days
                break
        if not text:
            return {"ok": False, "checked_at": now,
                    "message": "站点没有返回订阅地址（Cookie 可能已失效，或该站不支持重新生成）"}
        if "logout.php" not in text and "torrentrss.php" not in text:
            return {"ok": False, "checked_at": now,
                    "message": "站点 Cookie 已失效（返回的是登录页）：请到「站点登录」更新"}
        m = re.search(r"https?://[^\s\"'<>]*torrentrss\.php[^\s\"'<>]*", text)
        if not m:
            return {"ok": False, "checked_at": now, "message": "站点返回里没有订阅地址"}
        new_url = m.group(0).replace("&amp;", "&")
        new_info = parse_signed_token(new_url)
        if not new_info:
            return {"ok": False, "checked_at": now, "message": "新地址不是签名链接（站点形态已变）"}
        # ★ 先验证再写回：不带任何 Cookie 裸请求，必须回 XML。验不过就不动现有配置。
        try:
            probe = RequestUtils(headers={"Accept": "*/*", "User-Agent": ua}, timeout=30)
            chk = probe.get_res(new_url)
            body = str(getattr(chk, "text", "") or "")
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "checked_at": now, "message": f"新链接校验异常：{err}"}
        if not _rss_looks_xml(body):
            return {"ok": False, "checked_at": now,
                    "message": f"新链接未通过校验（{_rss_reason(body)}）"}
        # 写入凭据 + 回写 MP 站点 rss 列（旧链仍在站点侧有效，随时可回滚）
        try:
            self.save_cred(site_id=sid, field="passkey", value=new_info["token"])
            self.save_cred(site_id=sid, field="rss_url", value=new_url)
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "checked_at": now, "message": f"写回凭据失败：{err}"}
        try:
            self.sync_creds_to_mp(site_id=sid, confirm=1)
        except Exception as err:  # noqa: BLE001
            logger.debug(f"rss 续期回写 MP 失败（{name}）: {err}")
        exp_text = self._rss_day_text(new_info["expires_at"])
        self._rss_log(f"RSS:{name} 订阅链接已自动续期（{used_days} 天，到期 {exp_text}）")
        return {
            "ok": True, "checked_at": now, "renewed_at": now,
            "expires_at": new_info["expires_at"], "days_left": new_info["days_left"],
            "message": f"已续期至 {exp_text}（{used_days} 天）",
        }

    def _rss_log(self, msg: str) -> None:
        """本文件内统一的「操作日志」出口。

        为什么不让每处直接 ``self._log``：`_log` 定义在核心 mixin 里，属于跨文件互调，
        护栏 `check_self_calls` 对这类调用是**棘轮**（只准减不准增）。续期/重签/下载
        三处文案都走这里，跨文件调用点就停在原有的数量上。
        """
        try:
            self._log(msg)
        except Exception as err:  # noqa: BLE001
            logger.debug(f"rss 操作日志写入失败：{err}")

    def _rss_renew_genlink(self, site: Any, sid: Any, info: Dict[str, Any]) -> Dict[str, Any]:
        """API 签发型（馒头）：调 ``/rss/genlink`` 现签一条，带上 pageSize / tkeys，验完再写回。

        为什么必须「重新签发」而不是改参数：站点把 query 全算进 ``sign``，手改 pageSize
        直接回「簽名錯誤」（实测），所以中文副标题那三项只能在签发时报上去。
        """
        name = str(getattr(site, "name", "") or sid)
        now = time.time()
        coll = getattr(self, "collect", None)
        if coll is None:
            return {"ok": False, "checked_at": now,
                    "message": "采集门面未就绪（插件尚未初始化完成）"}
        try:
            view = coll.site(int(sid))
            got = view.api_run("rss_genlink", body={
                "pageSize": int(RSS_MTEAM_PAGE_SIZE),
                "tkeys": list(RSS_MTEAM_TKEYS),
            }, force=True, ttl=0.0)
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "checked_at": now, "message": f"调用签发接口异常：{err}"}
        if not got.get("ok"):
            return {"ok": False, "checked_at": now,
                    "message": f"签发失败：{got.get('error') or '站点未返回结果'}"}
        data = got.get("data") if isinstance(got.get("data"), dict) else {}
        new_url = str((data or {}).get("dlUrl") or "").strip()
        if not new_url:
            return {"ok": False, "checked_at": now,
                    "message": "签发结果里没有下载链接（站点形态已变）"}
        # ★ 先验再写：不带任何 Cookie 裸请求必须回 XML；验不过就不动现有配置
        try:
            chk = coll.http.text(sid, new_url, kind="rss")
            body = str(getattr(chk, "text", "") or "")
            ok = bool(getattr(chk, "ok", False))
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "checked_at": now, "message": f"新链接校验异常：{err}"}
        if not ok or not _rss_looks_xml(body):
            why = _rss_reason(body) if body else "站点无响应"
            return {"ok": False, "checked_at": now, "message": f"新链接未通过校验（{why}）"}
        try:
            self.save_cred(site_id=sid, field="rss_url", value=new_url)
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "checked_at": now, "message": f"写回凭据失败：{err}"}
        try:
            self.sync_creds_to_mp(site_id=sid, confirm=1)
        except Exception as err:  # noqa: BLE001
            logger.debug(f"rss 续期回写 MP 失败（{name}）: {err}")
        exp_at = now + RSS_MTEAM_ROTATE_DAYS * 86400.0
        self._rss_log(f"RSS:{name} 订阅链接已重新签发（{RSS_MTEAM_PAGE_SIZE} 条，"
                  f"下次轮换 {self._rss_day_text(exp_at)}）")
        return {
            "ok": True, "checked_at": now, "renewed_at": now, "minted_at": now,
            "expires_at": exp_at, "days_left": float(RSS_MTEAM_ROTATE_DAYS),
            "message": f"已重新签发（{RSS_MTEAM_PAGE_SIZE} 条），"
                       f"下次轮换 {self._rss_day_text(exp_at)}",
        }

    def rss_renew_watch(self, force: Any = None) -> None:
        """订阅链接体检 + 临期自动续期（低频 worker：默认 12h 醒一次）。

        门控三层，任一层不满足就**一个请求都不发**：
          ① 距上次体检不足一个节拍（热重载会重复调，这里保证幂等）；
          ② 该站不是签名 token 型（32 位普通密钥永不过期，别去骚扰站点）；
          ③ 剩余天数仍大于 ``RSS_RENEW_MIN_DAYS``。
        """
        try:
            # ★ 19.16.95：「9kg」订阅单独一条链（链接自存 + 带分类重签），放在节拍早退
            #   **之前** —— 它自己判开关/链接/剩几天，不该因为「普通订阅刚体检过」被跳过。
            try:
                self.rss9kg_watch()
            except Exception as err:  # noqa: BLE001
                logger.debug(f"9kg 续期跳过：{err}")
            state = self._rss_renew_state()
            last = float(state.get("checked_at") or 0)
            force_on = str(force or "").strip().lower() in ("1", "true", "yes", "on")
            if not force_on and last and (time.time() - last) < RSS_RENEW_TICK_MINUTES * 60 - 60:
                return
            sites_state = dict(state.get("sites") or {})
            renewed: List[str] = []
            failed: List[str] = []
            for row in self._rss_renew_scan():
                sid, site, info = row["sid"], row["site"], row["info"]
                key = str(sid)
                rec = dict(sites_state.get(key) or {})
                rec.update({"expires_at": info["expires_at"], "days_left": info["days_left"]})
                if info["days_left"] > float(info.get("min_days") or RSS_RENEW_MIN_DAYS):
                    sites_state[key] = rec
                    continue
                out = self._rss_renew_one(site, sid, info)
                rec.update(out)
                sites_state[key] = rec
                (renewed if out.get("ok") else failed).append(row["name"])
                if not out.get("ok"):
                    logger.warning(f"RSS:{row['name']} 订阅续期未成功：{out.get('message')}")
            self._rss_renew_save({
                "checked_at": time.time(),
                "sites": sites_state,
                "last_result": (f"续期 {len(renewed)} 站" + (f"，失败 {len(failed)} 站" if failed else "")
                                if renewed or failed else "无需续期"),
            })
        except Exception as err:  # noqa: BLE001
            logger.warning(f"rss 续期巡检异常: {err}")

    def _rss_renew_boot_worker(self, delay: float) -> None:
        time.sleep(max(1.0, float(delay or 0)))
        try:
            self.rss_renew_watch()
        except Exception as err:  # noqa: BLE001
            logger.debug(f"rss 续期补跑失败: {err}")

    def rss_renew_bootstrap_async(self, delay: float = RSS_RENEW_BOOT_DELAY_SEC) -> None:
        """加载后补跑一次（不阻塞加载）。

        为什么要它：调度器首轮 = 注册时刻 + **一整个周期**（720min），而魔流几乎每次
        部署/热重载都会重新注册 → 周期反复归零，低频 job 可能永远不触发（19.10.9 的坑）。
        ``rss_renew_watch`` 自己按持久化的 ``checked_at`` 门控，重复调用幂等。
        """
        try:
            threading.Thread(target=self._rss_renew_boot_worker, args=(delay,),
                             name="magicflow-rssrenew", daemon=True).start()
        except Exception as err:  # noqa: BLE001
            logger.debug(f"rss 续期补跑线程启动失败: {err}")

    def run_rss_remint(self, site_id: Any = None) -> Response:
        """立即给某站**重新签发**订阅链接（目前只有 API 签发站支持，如馒头）。

        不做「到期」判断 —— 用户点它就是要换一条新的；仍然先验后写，失败不动现有配置。
        典型用途：把 `pageSize=10` 的老链接换成 50 条、或签名被站点作废后手动重签。
        """
        try:
            want = str(site_id or "").strip()
            if not want:
                return Response(success=False, message="缺少 site_id")
            # 站点对象从续期扫描里取（同一套「谁有资格续期」判据），不另开一条查找路径
            site, info = None, {}
            for cand in self._rss_renew_scan():
                if str(cand.get("sid")) == want:
                    site = cand.get("site")
                    info = dict(cand.get("info") or {})
                    break
            if site is None:
                return Response(success=False, message="站点不存在，或它没有可续期的订阅")
            if not self._rss_genlink_ep(site):
                return Response(success=False,
                                message="该站不支持重新签发（只有走 API 订阅生成的站可以）")
            out = self._rss_renew_genlink(site, want, info or self._rss_genlink_info(want, site))
            if not out.get("ok"):
                return Response(success=False, message=str(out.get("message") or "签发失败"))
            st = dict(self._rss_renew_state() or {})
            sites = dict(st.get("sites") or {})
            rec = dict(sites.get(want) or {})
            rec.update(out)
            sites[want] = rec
            st["sites"] = sites
            self._rss_renew_save(st)
            return Response(success=True, message=str(out.get("message") or "已重新签发"), data={
                "site_id": want,
                "expires_text": self._rss_day_text(out.get("expires_at")),
                "rss_url": self._rss_mask_url(self._rss_url_of(site)),
            })
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"重新签发失败：{err}")

    def run_rss_renew(self, force: Any = None) -> Response:
        """立即体检一轮（手动触发）。默认仍按 12h 节拍门控；``force=1`` 跳过门控。

        注意：跳过门控 ≠ 强制续期 —— 只有「剩余天数 < 阈值」的站才会真的发请求。
        """
        try:
            self.rss_renew_watch(force=force)
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"巡检失败：{err}")
        st = self.get_rss_renew_state()
        data = st.data if st.success else {}
        rows = data.get("sites") or []
        due = [r for r in rows if r.get("due")]
        ok = [r for r in rows if r.get("last_ok")]
        return Response(success=True, message=(
            f"已巡检：{len(rows)} 个签名链接站点，临期 {len(due)} 个，成功续期 {len(ok)} 个"),
            data=data)
