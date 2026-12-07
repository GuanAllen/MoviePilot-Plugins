# -*- coding: utf-8 -*-
"""魔流 · rss9kg —— 「9kg」带图新种（馒头成人区订阅）。

定位：**独立板块**，不是第二个点播。数据源是馒头官方订阅（API 签发，
链接里 `categories=` 直接筛分类），XML 的 `<description>` 里自带封面图。
本模块只做三件事：

  1. 读一页订阅 → 卡片（封面 / 番号标题 / 体积 / 时间 / 分类）；
  2. 点下载 → 复用「新种下载」那条链（`__rss__` 伪任务 + 目录弹窗 + 是否入库）；
  3. 链接**插件自存**（不写 MP 站点 rss 列）+ 到期前带分类重签。

边界（三条，越界即回 `available=false` / `disabled`）：
  · 没有馒头站（通道里没有 `rss_genlink` 能力）→ 不显示这个格子，接口直接说清楚；
  · 设置页关掉 → 不抓、不续期，接口回 `disabled`；
  · 封面只允许**该站域名 + `img.<主域>`**（`Http.image` 里过同域校验），
    描述里的 DMM 外链图不外拉 —— 那不是站点资源，也不该由插件代抓。
"""

import base64
import hashlib
import os
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from app.schemas import Response
from app.sdk.logging import logger
from fastapi import Body

from ..common import (
    RSS9KG_COVER_MAX_BYTES,
    RSS9KG_COVER_TTL,
    RSS9KG_DEFAULT_CATS,
    RSS9KG_KEY,
    RSS9KG_MINT_AHEAD_DAYS,
    RSS9KG_PAGE_SIZE,
    RSS9KG_STALE_TTL,
    RSS9KG_TTL,
    RSS_MTEAM_ROTATE_DAYS,
    RSS_MTEAM_TKEYS,
)
from ..collect import parse_rss_media_items
from ..kvstore import cache_get, cache_set


#: 封面缩略图宽度（px）。改它会让旧缓存自动失效 —— 文件名里带这个值。
_COVER_W = 480

#: 「全部」伪分类的 key：不是站点分类 id，只表示「不分分类，一条链接抓全站最新」。
_ALL = "0"


def _cat_key(value: Any) -> str:
    """分类 key 归一：`410` / `"410"` → `"410"`；空 / 0 / 非法 → ``_ALL``。"""
    try:
        n = int(str(value or 0).strip())
    except Exception:  # noqa: BLE001
        return _ALL
    return str(n) if n > 0 else _ALL


def _cats_list(value: Any) -> List[int]:
    """``"432,431"`` / ``[432, 431]`` / ``432`` → ``[432, 431]``（非法项丢弃，去重保序）。"""
    raw: List[Any] = []
    if isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = str(value or "").replace("，", ",").split(",")
    out: List[int] = []
    for x in raw:
        try:
            n = int(str(x).strip())
        except Exception:  # noqa: BLE001
            continue
        if n > 0 and n not in out:
            out.append(n)
    return out


def _cats_text(cats: Any) -> str:
    return ",".join(str(x) for x in _cats_list(cats))


class Rss9kgMixin:
    # ------------------------------------------------------------ 存取
    def _9kg_cfg(self) -> Dict[str, Any]:
        try:
            raw = self.get_data(RSS9KG_KEY)
        except Exception:  # noqa: BLE001
            raw = None
        return self._9kg_norm_cfg(raw if isinstance(raw, dict) else {})

    def _9kg_norm_cfg(self, cfg: Any) -> Dict[str, Any]:
        """配置归一（含**老数据迁移**）：单条 `url` → `links["0"]`。

        19.16.97 起一个分类一条链接（各自 pageSize 100），所以存的是
        `links: {"0": {...}, "410": {...}}`；老版本只存过一条 `url`，
        读到就地搬进 `links["0"]`，不写回也能正常读 —— 免得升级第一晚
        因为没点过一次保存而看不到任何条目。
        """
        out: Dict[str, Any] = dict(cfg or {})
        raw_links = out.get("links")
        links: Dict[str, Any] = dict(raw_links) if isinstance(raw_links, dict) else {}
        old_url = str(out.pop("url", "") or "").strip()
        old_minted = float(out.pop("minted_at", 0) or 0)
        if old_url and not str((links.get(_ALL) or {}).get("url") or "").strip():
            links[_ALL] = {"url": old_url, "minted_at": old_minted}
        out["links"] = {_cat_key(k): dict(v) for k, v in links.items() if isinstance(v, dict)}
        names = out.get("names")
        out["names"] = {str(k): str(v) for k, v in names.items()} if isinstance(names, dict) else {}
        out["cats"] = _cats_text(out.get("cats") or RSS9KG_DEFAULT_CATS)
        try:
            out["page_size"] = max(1, min(100, int(out.get("page_size") or RSS9KG_PAGE_SIZE)))
        except Exception:  # noqa: BLE001
            out["page_size"] = RSS9KG_PAGE_SIZE
        return out

    def _9kg_cat_list(self, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
        """分类选择器要的清单：key / id / 中文名（从条目里学到）/ 是否已有链接。"""
        links = cfg.get("links") or {}
        names = cfg.get("names") or {}
        rows = [{"key": _ALL, "id": 0, "name": "全部",
                 "label": "全部", "linked": bool(str((links.get(_ALL) or {}).get("url") or ""))}]
        for cid in _cats_list(cfg.get("cats")):
            k = str(cid)
            nm = str(names.get(k) or "")
            rows.append({"key": k, "id": cid, "name": nm,
                         "label": nm or f"分类 {k}",
                         "linked": bool(str((links.get(k) or {}).get("url") or ""))})
        return rows

    def _9kg_save(self, data: Dict[str, Any]) -> None:
        try:
            self.save_data(RSS9KG_KEY, self._9kg_norm_cfg(data))
        except Exception as err:  # noqa: BLE001
            logger.warning(f"9kg 配置写入失败：{err}")

    def _9kg_enabled(self) -> bool:
        """设置页的「启用 9kg」总开关（config 字段 `rss9kg_enabled`）。"""
        return bool(getattr(self, "_rss9kg_enabled", True))

    def _9kg_site(self) -> Any:
        """有「签发订阅」能力的站（馒头）。

        ★ 判据是**能力**不是站名：通道表里配了 `rss_genlink` 就说明它能把
        pageSize / tkeys / categories 一起签进链接 —— 没有这个能力的站，
        本板块根本没法续期，不如不显示。
        """
        cfg = self._9kg_cfg()
        sid = cfg.get("site_id")
        if sid:
            site = self._get_site(sid)
            if site is not None and self._rss_genlink_ep(site):
                return site
        try:
            for item in self._list_sites() or []:
                site = self._get_site(item.get("id"))
                if site is not None and self._rss_genlink_ep(site):
                    return site
        except Exception as err:  # noqa: BLE001
            logger.debug(f"9kg 找站点失败：{err}")
        return None

    # ------------------------------------------------------------ 抓取
    def _9kg_refresh_kick(self, sid: int, key: str, url: str, page_size: int) -> bool:
        """★ 19.17.18：后台重抓一次，同一 key 单飞（重复点刷新不叠加线程）。

        只重抓「已有链接」的分类，不现签、不写别的键；失败静默 —— 旧数据还在，
        下一次打开会再试。线程标记挂实例上，热重载后自动失效。
        """
        marker = getattr(self, "_rss9kg_refreshing", None)
        if not isinstance(marker, set):
            marker = self._rss9kg_refreshing = set()
        ck = f"{sid}|{key}|{url}"
        if ck in marker:
            return True
        marker.add(ck)

        def _run() -> None:
            try:
                self._9kg_fetch(force=True, cat=key)
            except Exception:  # noqa: BLE001
                pass  # 旧缓存还在，不能把正在看的列表弄没
            finally:
                marker.discard(ck)

        try:
            threading.Thread(target=_run, daemon=True, name="mf-rss9kg-refresh").start()
            return True
        except Exception:  # noqa: BLE001
            marker.discard(ck)
            return False

    def _9kg_refresh_kick_for(self, cat: Any = None) -> bool:
        """按当前分类找链接并触发后台重抓（给手动刷新用）。"""
        site = self._9kg_site()
        if site is None:
            return False
        cfg = self._9kg_cfg()
        key = _cat_key(cat)
        link = (cfg.get("links") or {}).get(key) or {}
        url = str(link.get("url") or "").strip()
        if not url:
            return False
        try:
            ps = int(cfg.get("page_size") or RSS9KG_PAGE_SIZE)
        except Exception:  # noqa: BLE001
            ps = RSS9KG_PAGE_SIZE
        return self._9kg_refresh_kick(int(getattr(site, "id", 0) or 0), key, url, ps)

    def _9kg_probe(self, url: str, site: Any, limit: Any = None) -> Dict[str, Any]:
        """抓一次订阅并解析（不看缓存），给保存/重签时校验用。"""
        coll = getattr(self, "collect", None)
        if coll is None:
            return {"ok": False, "message": "采集门面未就绪"}
        sid = int(getattr(site, "id", 0) or 0)
        try:
            cap = max(1, min(100, int(limit or RSS9KG_PAGE_SIZE)))
        except Exception:  # noqa: BLE001
            cap = RSS9KG_PAGE_SIZE
        try:
            got = coll.http.text(sid, url, kind="rss", ttl=0.0)
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "message": f"抓取异常：{err}"}
        if not getattr(got, "ok", False):
            return {"ok": False, "message": str(getattr(got, "error", "") or "站点无响应")}
        text = str(getattr(got, "text", "") or "")
        if "<rss" not in text[:2000]:
            return {"ok": False, "message": "返回的不是 RSS（链接可能已过期或被拒）"}
        try:
            items = parse_rss_media_items(text, cap)
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "message": f"RSS 解析失败：{err}"}
        if not items:
            return {"ok": False, "message": "订阅里没有条目"}
        # 顺手把「分类 id → 站点原文名」攒下来：分类选择器的名字就是这么来的，
        # 不硬编码一份映射表（站点改了名我们从数据里跟着变）。
        names: Dict[str, str] = {}
        for it in items:
            cid = str(it.get("cat_id") or "")
            cat = str(it.get("category") or "").strip()
            if cid and cat and cid not in names:
                names[cid] = cat
        return {"ok": True, "items": items, "count": len(items),
                "names": names, "message": f"{len(items)} 条"}

    def _9kg_fetch(self, force: bool = False, cat: Any = None) -> Dict[str, Any]:
        """板块的**唯一取数口**：状态 + 条目 + 分类清单 + 续期信息一起给前端。

        ``cat``：``0`` / 空 = 全部（用 ``links["0"]`` 那条跨分类链接）；
        传具体分类 id 就用该分类自己的链接 —— 一个分类一页最多 100 条，
        分类之间互不挤占（合着抓只能拿到「最新 100 条里各分类剩多少」）。
        """
        site = self._9kg_site()
        if site is None:
            return {"available": False,
                    "message": "没有找到能签发订阅的站点（需要馒头这类支持 /rss/genlink 的站）"}
        sid = int(getattr(site, "id", 0) or 0)
        name = str(getattr(site, "name", "") or sid)
        cfg = self._9kg_cfg()
        key = _cat_key(cat)
        page_size = int(cfg.get("page_size") or RSS9KG_PAGE_SIZE)
        links = cfg.get("links") or {}
        out: Dict[str, Any] = {
            "available": True,
            "enabled": self._9kg_enabled(),
            "site_id": sid,
            "site_name": name,
            "cats": str(cfg.get("cats") or ""),
            "cat": key,
            "page_size": page_size,
            "categories": self._9kg_cat_list(cfg),
            "configured": bool([1 for v in links.values() if str((v or {}).get("url") or "").strip()]),
            "linked": bool(str((links.get(key) or {}).get("url") or "").strip()),
            "ok": False,
            "items": [],
            "message": "",
            "renew": self._9kg_renew_view(cfg),
        }
        if not out["enabled"]:
            out["message"] = "9kg 已在设置里关闭"
            return out
        url = str((links.get(key) or {}).get("url") or "").strip()
        out["linked"] = bool(url)
        if not url:
            out["message"] = ("这个分类还没签过（点一下会现签一条）" if key != _ALL
                              else "还没有订阅链接 —— 去「设置 → 9kg 订阅」签一条")
            return out
        if not force:
            # ★ 19.17.18：缓存按「可复用窗口」读出（30 分钟），新鲜度自己按 fetched_at 判。
            #   过期但可用的旧数据**先返回**（0.1s），后台重抓；前端见 stale=true 静默回读。
            hit = cache_get(self, "rss9kg", f"{sid}|{key}|{url}", RSS9KG_STALE_TTL)
            if isinstance(hit, dict) and hit.get("items"):
                hit = dict(hit)
                hit["cached"] = True
                hit["renew"] = out["renew"]
                hit["enabled"] = True
                hit["categories"] = self._9kg_cat_list(cfg)
                age = time.time() - float(hit.get("fetched_at") or 0.0)
                if age <= RSS9KG_TTL:
                    hit["stale"] = False
                    hit["refreshing"] = False
                    return hit
                hit["stale"] = True
                hit["refreshing"] = self._9kg_refresh_kick(sid, key, url, page_size)
                return hit
        got = self._9kg_probe(url, site, limit=page_size)
        if not got.get("ok"):
            out["message"] = str(got.get("message") or "抓取失败")
            return out
        items = list(got.get("items") or [])
        hit_count: Dict[str, int] = {}
        for it in items:
            ci = str(it.get("cat_id") or "")
            if ci:
                hit_count[ci] = hit_count.get(ci, 0) + 1
        # 分类名有新学到的就落库（只在真变了才写，避免每次抓都写数据槽）
        new_names = {str(k): str(v) for k, v in (got.get("names") or {}).items()}
        if any((cfg.get("names") or {}).get(k) != v for k, v in new_names.items()):
            cfg["names"] = {**(cfg.get("names") or {}), **new_names}
            self._9kg_save(cfg)
        out.update({
            "ok": True,
            "items": items,
            "message": f"{len(items)} 条",
            "fetched_at": time.time(),
            "cats_hit": hit_count,
            "categories": self._9kg_cat_list(cfg),
            "counts": {r["key"]: hit_count.get(r["key"], 0)
                       for r in self._9kg_cat_list(cfg) if r["key"] != _ALL},
        })
        cache_set(self, "rss9kg", f"{sid}|{key}|{url}",
                  {k: v for k, v in out.items() if k not in ("renew",)}, RSS9KG_STALE_TTL)
        return out

    def get_9kg_state(self, refresh: Any = None, limit: Any = None, cat: Any = None) -> Response:
        """``GET /rss9kg?cat=`` —— 「9kg」列表（带封面地址，不含图片字节）。只读。

        ``cat`` 空 / 0 = 全部；传分类 id = 只看这一分类（各自一页，最多 100 条）。
        """
        try:
            force = str(refresh or "").strip().lower() in ("1", "true", "yes", "on")
            # ★ 19.17.18：手动刷新也不挡界面——有旧数据就先给（0.1s），后台重抓，
            #   前端见 stale=true 会静默回读；只有第一次（没缓存）才同步抓。
            data = self._9kg_fetch(force=False, cat=cat)
            if force and data.get("cached") and (data.get("items") or []):
                data = dict(data)
                data["stale"] = True
                data["refreshing"] = self._9kg_refresh_kick_for(cat)
            try:
                cap = int(limit or 0)
            except Exception:  # noqa: BLE001
                cap = 0
            if cap > 0 and isinstance(data.get("items"), list):
                data = dict(data)
                data["items"] = data["items"][:cap]
                data["total"] = len(data["items"])
            return Response(success=True, data=data)
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"读取 9kg 失败：{err}")

    # ------------------------------------------------------------ 封面
    @staticmethod
    def _9kg_thumb(raw: bytes, mime: str, width: int = _COVER_W) -> Tuple[bytes, str]:
        """封面缩到宽 480 的 JPEG（原图常见 400KB，卡片墙一次十几张 = 好几 MB）。

        ★ 没有 Pillow 就**原样返回**：这是纯优化，不该因为少一个依赖就把封面弄没。
        """
        try:
            import io

            from PIL import Image  # noqa: WPS433

            im = Image.open(io.BytesIO(raw))
            im = im.convert("RGB")
            if im.width > width:
                h = max(1, int(im.height * width / im.width))
                im = im.resize((width, h), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=78, optimize=True)
            out = buf.getvalue()
            return (out, "image/jpeg") if out and len(out) < len(raw) else (raw, mime)
        except Exception:  # noqa: BLE001
            return raw, mime

    @staticmethod
    def _9kg_cover_dir() -> str:
        path = os.path.join(tempfile.gettempdir(), "magicflow-9kg")
        try:
            os.makedirs(path, exist_ok=True)
        except Exception:  # noqa: BLE001
            return ""
        return path

    def _9kg_item_of(self, tid: str, cat: Any = None) -> Optional[Dict[str, Any]]:
        """按 tid 找条目 —— 一个分类一条链接之后，条目可能只在某个分类的缓存里。

        先按「当前分类 → 全部 → 其它分类」扫**热缓存**（不发请求）；都不中才真抓，
        抓的也只是已有链接的那几个分类（没链接的直接跳过，不现签）。
        """
        tid = str(tid or "").strip()
        if not tid:
            return None
        site = self._9kg_site()
        if site is None:
            return None
        sid = int(getattr(site, "id", 0) or 0)
        cfg = self._9kg_cfg()
        links = cfg.get("links") or {}
        keys: List[str] = []
        for k in [_cat_key(cat), _ALL] + [str(c) for c in _cats_list(cfg.get("cats"))]:
            if k not in keys and str((links.get(k) or {}).get("url") or "").strip():
                keys.append(k)
        for k in keys:
            url = str((links.get(k) or {}).get("url") or "")
            hit = cache_get(self, "rss9kg", f"{sid}|{k}|{url}", RSS9KG_TTL)
            for it in (hit or {}).get("items") or []:
                if str(it.get("tid") or "") == tid:
                    return it
        for k in keys:
            for it in self._9kg_fetch(force=False, cat=k).get("items") or []:
                if str(it.get("tid") or "") == tid:
                    return it
        return None

    def get_9kg_cover(self, tid: str = "", i: Any = 0, cat: Any = None) -> Response:
        """``GET /rss9kg/cover?tid=&i=`` —— 取一张封面（base64）。

        ``i < 0``（前端默认）＝**自动挑第一张能抓的**：馒头把站内图床和 DMM 外链混在
        描述里，而 DMM 外链不属于站点域、被同域校验挡掉 —— 按固定下标取会有一半卡片空白。
        ``i >= 0`` 才按序号取。

        ★ 只接受**订阅里出现过**的 (tid, i)，不接受任意 URL 参数 —— 这样封面接口
        不可能被拿来当 SSRF 跳板（比对普通「传 url 就抓」的实现，少一个口子）。
        图片落盘缓存 7 天：同一张图只回站点一次。
        """
        try:
            item = self._9kg_item_of(tid, cat=cat)
            if item is None:
                return Response(success=False, message="这条不在当前订阅里（刷新后再试）")
            imgs = list(item.get("images") or [])
            try:
                idx = int(i if i is not None else 0)
            except Exception:  # noqa: BLE001
                idx = 0
            site = self._9kg_site()
            if site is None:
                return Response(success=False, message="站点不存在")
            if idx < 0:
                idx = -1
                for _j, _u in enumerate(imgs):
                    if self._url_allowed_for_site(str(_u), site):
                        idx = _j
                        break
                if idx < 0:
                    return Response(success=False, message="这条没有可显示的封面（图都在站外图床）")
            if idx >= len(imgs):
                return Response(success=False, message="没有这张封面")
            url = str(imgs[idx])
            key = hashlib.sha1(f"{_COVER_W}|{url}".encode("utf-8")).hexdigest()  # 宽度进了 key：换尺寸=换缓存
            cache_dir = self._9kg_cover_dir()
            disk = os.path.join(cache_dir, key) if cache_dir else ""
            if disk and os.path.exists(disk):
                try:
                    if (time.time() - os.path.getmtime(disk)) < RSS9KG_COVER_TTL:
                        with open(disk, "rb") as fh:
                            raw = fh.read()
                        # 缓存里可能是缩略图（JPEG）也可能是原图（webp）—— 按文件头判，
                        # 别按 URL 后缀猜（后缀是原图的，存下来的却可能是 JPEG）。
                        if raw[:3] == b"\xff\xd8\xff":
                            mime = "image/jpeg"
                        elif raw[:4] == b"RIFF":
                            mime = "image/webp"
                        else:
                            mime = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
                        return Response(success=True, data={
                            "tid": str(tid), "i": idx, "cached": True,
                            "mime": mime,
                            "b64": base64.b64encode(raw).decode("ascii"),
                        })
                except Exception:  # noqa: BLE001
                    pass
            coll = getattr(self, "collect", None)
            if coll is None:
                return Response(success=False, message="采集门面未就绪")
            got: Dict[str, Any] = {}
            try:
                got = coll.http.image(int(getattr(site, "id", 0) or 0), url,
                                      referer=str(getattr(site, "url", "") or ""),
                                      max_bytes=RSS9KG_COVER_MAX_BYTES)
            except Exception as err:  # noqa: BLE001
                return Response(success=False, message=f"取图失败：{err}")
            if not got.get("ok"):
                return Response(success=False, message=f"取图失败：{got.get('error') or '无响应'}")
            raw = bytes(got.get("data") or b"")
            raw, mime_out = self._9kg_thumb(raw, str(got.get("mime") or "image/jpeg"))
            if disk:
                try:
                    with open(disk, "wb") as fh:
                        fh.write(raw)
                except Exception:  # noqa: BLE001
                    pass
            return Response(success=True, data={
                "tid": str(tid), "i": idx, "cached": False,
                "mime": mime_out,
                "b64": base64.b64encode(raw).decode("ascii"),
            })
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"取图失败：{err}")

    # ------------------------------------------------------------ 续期 / 保存
    def _9kg_renew_view(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """各分类链接的到期视图；顶层给**最紧的一条**（前端一行字够用）。"""
        links = cfg.get("links") or {}
        fallback = float(cfg.get("at") or 0)
        rows: List[Dict[str, Any]] = []
        for k, v in links.items():
            stamp = float((v or {}).get("minted_at") or 0)
            minted = stamp or fallback
            if not minted:
                rows.append({"key": k, "minted_at": 0, "expires_at": 0, "days_left": 0.0,
                             "minted_text": "", "expires_text": "", "manual": True})
                continue
            exp = minted + RSS_MTEAM_ROTATE_DAYS * 86400.0
            rows.append({"key": k, "minted_at": minted, "expires_at": exp,
                         "days_left": round((exp - time.time()) / 86400.0, 1),
                         "minted_text": time.strftime("%Y-%m-%d", time.localtime(minted)),
                         "expires_text": time.strftime("%Y-%m-%d", time.localtime(exp)),
                         "manual": not stamp})
        if not rows:
            return {"minted_at": 0, "expires_at": 0, "days_left": 0.0, "minted_text": "",
                    "expires_text": "", "auto": True, "links": []}
        rows.sort(key=lambda r: (r["days_left"] if r["minted_at"] else 1e9))
        worst = dict(rows[0])
        worst.update({"auto": True, "links": rows})
        return worst

    def _9kg_mint(self, site: Any, cats: Any, page_size: Any = None) -> Dict[str, Any]:
        """调 `/rss/genlink` 现签一条**带分类**的订阅链接，验完才写回。

        ★ 关键判据：签发结果里必须真的带上 `categories=` —— 站点若忽略这个字段，
        签出来的就是「全站新种」，写回去等于把主人的分类筛选**静默**抹掉。
        所以这里先看 URL，再看抓回来的条目分类，两道都过才写回；不过就报错保持原样。
        ★ `pageSize` 只有签发时才认（链接里的 `sign` 是按整串参数字符签的），
        所以「每个分类 100 条」必须在签的时候就把 pageSize 写进去。
        """
        coll = getattr(self, "collect", None)
        if coll is None:
            return {"ok": False, "message": "采集门面未就绪"}
        sid = int(getattr(site, "id", 0) or 0)
        want = _cats_list(cats)
        try:
            ps = max(1, min(100, int(page_size or RSS9KG_PAGE_SIZE)))
        except Exception:  # noqa: BLE001
            ps = RSS9KG_PAGE_SIZE
        body: Dict[str, Any] = {
            "pageSize": ps,
            "tkeys": list(RSS_MTEAM_TKEYS),
        }
        if want:
            body["categories"] = want
        try:
            got = coll.site(sid).api_run("rss_genlink", body=body, force=True, ttl=0.0)
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "message": f"调用签发接口异常：{err}"}
        if not got.get("ok"):
            return {"ok": False, "message": f"签发失败：{got.get('error') or '站点未返回结果'}"}
        data = got.get("data") if isinstance(got.get("data"), dict) else {}
        url = str((data or {}).get("dlUrl") or "").strip()
        if not url:
            return {"ok": False, "message": "签发结果里没有下载链接（站点形态已变）"}
        got_cats = _cats_list((parse_qs(urlparse(url).query).get("categories") or [""])[0])
        if want and not got_cats:
            return {"ok": False,
                    "message": "站点签发接口没有接受分类参数（签出来是全站订阅）—— "
                               "请到馒头「RSS 生成器」选好分类后复制链接粘进来"}
        if want and sorted(got_cats) != sorted(want):
            return {"ok": False,
                    "message": f"签发回来的分类和请求不一致（{got_cats} ≠ {want}），未写回"}
        chk = self._9kg_probe(url, site, limit=ps)
        if not chk.get("ok"):
            return {"ok": False, "message": f"新链接未通过校验：{chk.get('message')}"}
        if want:
            bad = {str(it.get("cat_id")) for it in chk.get("items") or []
                   if it.get("cat_id") and str(it.get("cat_id")) not in {str(x) for x in want}}
            if bad:
                return {"ok": False,
                        "message": f"新链接里有分类外的条目（{sorted(bad)}），未写回"}
        return {"ok": True, "url": url, "cats": _cats_text(want),
                "count": int(chk.get("count") or 0), "page_size": ps,
                "names": {str(k): str(v) for k, v in (chk.get("names") or {}).items()}}

    @staticmethod
    def _9kg_put_link(cfg: Dict[str, Any], key: str, url: str, minted: Any = 0) -> Dict[str, Any]:
        links = dict(cfg.get("links") or {})
        links[_cat_key(key)] = {"url": str(url), "minted_at": float(minted or 0)}
        cfg["links"] = links
        return cfg

    def save_9kg(self, payload: Any = Body(default=None)) -> Response:
        """``POST /rss9kg/save`` —— 保存订阅链接 / 分类（body 都可选）。

        - ``url`` 非空：校验能抓到 RSS 且有条目，存成 ``cat`` 那条（``cat`` 空=全部）；
          链接里自带分类参数而 ``cat`` 没给时，按链接的分类归位（省得主人还要选一次）。
        - ``url`` 为空 + ``mint=1``：用 ``cat``（空=当前全部分类）**现签**一条；
        - ``cats`` 非空但没换链接：只记分类，下次签发/抓取用。
        """
        body: Dict[str, Any] = payload if isinstance(payload, dict) else {}
        try:
            site = self._9kg_site()
            if site is None:
                return Response(success=False,
                                message="没有能签发订阅的站点（本功能只支持馒头这类 API 站）")
            cfg = self._9kg_cfg()
            page_size = int(cfg.get("page_size") or RSS9KG_PAGE_SIZE)
            if body.get("cats") is not None:
                cfg["cats"] = _cats_text(body.get("cats") or RSS9KG_DEFAULT_CATS)
            cats_all = _cats_text(cfg.get("cats") or RSS9KG_DEFAULT_CATS)
            key = _cat_key(body.get("cat"))
            url = str(body.get("url") or "").strip()
            mint = str(body.get("mint") or "").strip().lower() in ("1", "true", "yes", "on")
            if url:
                if not url.lower().startswith(("http://", "https://")):
                    return Response(success=False, message="订阅链接需要 http(s) 地址")
                picked = _cats_list((parse_qs(urlparse(url).query).get("categories") or [""])[0])
                if key == _ALL and len(picked) == 1:
                    key = str(picked[0])
                chk = self._9kg_probe(url, site, limit=page_size)
                if not chk.get("ok"):
                    return Response(success=False,
                                    message=f"这条链接用不了：{chk.get('message')}")
                old = (cfg.get("links") or {}).get(key) or {}
                minted = float(old.get("minted_at") or 0) if str(old.get("url") or "") == url else 0
                cfg["site_id"] = int(getattr(site, "id", 0) or 0)
                cfg["at"] = time.time()
                cfg["names"] = {**(cfg.get("names") or {}),
                                **{str(k): str(v) for k, v in (chk.get("names") or {}).items()}}
                self._9kg_put_link(cfg, key, url, minted)
                self._9kg_save(cfg)
                self._9kg_log(f"链接已保存（分类 {key if key != _ALL else '全部'}，{chk.get('count')} 条）")
                return Response(success=True, message=f"已保存（{chk.get('count')} 条）",
                                data={"cat": key, "cats": cfg["cats"],
                                      "renew": self._9kg_renew_view(cfg)})
            if mint:
                want = [int(key)] if key != _ALL else _cats_list(cats_all)
                got = self._9kg_mint(site, want, page_size=page_size)
                if not got.get("ok"):
                    return Response(success=False, message=str(got.get("message") or "签发失败"))
                cfg["site_id"] = int(getattr(site, "id", 0) or 0)
                cfg["at"] = time.time()
                cfg["names"] = {**(cfg.get("names") or {}), **(got.get("names") or {})}
                self._9kg_put_link(cfg, key, str(got["url"]), time.time())
                self._9kg_save(cfg)
                self._9kg_log(f"已签发（分类 {key if key != _ALL else cats_all}，{got.get('count')} 条）")
                return Response(success=True, message=f"已重新签发（{got.get('count')} 条）",
                                data={"cat": key, "cats": cfg["cats"],
                                      "renew": self._9kg_renew_view(cfg)})
            # 只改分类
            cfg["at"] = time.time()
            self._9kg_save(cfg)
            return Response(success=True, message=f"分类已记为 {cfg['cats'] or '不限'}",
                            data={"cats": cfg["cats"], "renew": self._9kg_renew_view(cfg)})
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"保存失败：{err}")

    def remint_9kg(self, force: Any = None, cat: Any = None) -> Response:
        """``POST /rss9kg/remint?cat=`` —— 立即重签（不等节拍）。``cat`` 空=全部分类。"""
        try:
            site = self._9kg_site()
            if site is None:
                return Response(success=False, message="没有能签发订阅的站点")
            cfg = self._9kg_cfg()
            page_size = int(cfg.get("page_size") or RSS9KG_PAGE_SIZE)
            key = _cat_key(cat)
            want = [int(key)] if key != _ALL else _cats_list(cfg.get("cats") or RSS9KG_DEFAULT_CATS)
            got = self._9kg_mint(site, want, page_size=page_size)
            if not got.get("ok"):
                return Response(success=False, message=str(got.get("message") or "签发失败"))
            cfg["site_id"] = int(getattr(site, "id", 0) or 0)
            cfg["at"] = time.time()
            cfg["names"] = {**(cfg.get("names") or {}), **(got.get("names") or {})}
            self._9kg_put_link(cfg, key, str(got["url"]), time.time())
            self._9kg_save(cfg)
            self._9kg_log(f"已重新签发（分类 {key if key != _ALL else cfg['cats']}，{got.get('count')} 条）")
            return Response(success=True, message=f"已重新签发（{got.get('count')} 条）",
                            data={"cat": key, "renew": self._9kg_renew_view(cfg)})
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"重签失败：{err}")

    def rss9kg_watch(self) -> None:
        """9kg 订阅续期（挂在 rss 续期同一个低频 worker 里，不另起线程）。

        门控：开关关 / 没有站 / 没有链接 / 还没到期 → **一个请求都不发**。
        一个分类一条链接，所以按条判断：谁的到期近了续谁，不因为一条还早把别的拖住。
        """
        try:
            if not self._9kg_enabled():
                return
            site = self._9kg_site()
            if site is None:
                return
            cfg = self._9kg_cfg()
            links = cfg.get("links") or {}
            if not links:
                return
            page_size = int(cfg.get("page_size") or RSS9KG_PAGE_SIZE)
            touched = False
            for key, row in list(links.items()):
                url = str((row or {}).get("url") or "").strip()
                if not url:
                    continue
                minted = float((row or {}).get("minted_at") or 0)
                # 手工粘进来的链接没有 minted_at：用保存时间当起点，免得永远不续
                if not minted:
                    minted = float(cfg.get("at") or 0)
                if not minted:
                    continue
                left_days = (minted + RSS_MTEAM_ROTATE_DAYS * 86400.0 - time.time()) / 86400.0
                if left_days > RSS9KG_MINT_AHEAD_DAYS:
                    continue
                want = _cats_list(cfg.get("cats")) if key == _ALL else [int(key)]
                got = self._9kg_mint(site, want, page_size=page_size)
                if not got.get("ok"):
                    self._9kg_log(f"自动重签未成功（分类 {key}）：{got.get('message')}")
                    continue
                cfg["names"] = {**(cfg.get("names") or {}), **(got.get("names") or {})}
                self._9kg_put_link(cfg, key, str(got["url"]), time.time())
                touched = True
                self._9kg_log(f"自动重签成功（分类 {key}，剩 {left_days:.1f} 天，{got.get('count')} 条）")
            if touched:
                cfg["at"] = time.time()
                self._9kg_save(cfg)
        except Exception as err:  # noqa: BLE001
            logger.debug(f"9kg 续期异常：{err}")

    def _9kg_log(self, msg: str) -> None:
        try:
            self._rss_log(str(msg))
        except Exception:  # noqa: BLE001
            logger.info(f"9kg: {msg}")
