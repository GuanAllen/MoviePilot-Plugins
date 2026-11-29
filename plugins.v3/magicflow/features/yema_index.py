# -*- coding: utf-8 -*-
"""魔流 · yema_index —— YemaPT（叶PT）站内目录索引（自建辅种候选源）。

## 为什么要自建

IYUU 云端「支持 yemapt」= 站点表里有它的下载链模板（`api/torrent/download?id={}`），
**不等于**云端索引里有它的种子。实测（2026-11-29）：

- 本机 2253 个种全量上报 + 反查 → 命中 1425 个 / 11005 行，覆盖 14 个站，
  **YemaPT(sid=109) 恒 0 行**；300 个随机对照同样 109=0；
- 只上报 15 站（含 109）时，返回的 sid 恰好是这 15 站里的 14 个，超出范围 0 个
  ⇒ 云端是「白名单」而不是「黑名单」，109 出不来是真没数据；
- ympt 是纯 SPA：`/torrents.php`、`/api/torrent/list` 全回 30 字节空壳，
  种子只存在于 `openApi/torrent/fetchOpenTorrentList.json`。

⇒ 指望 IYUU 反查，ympt 永远 0 候选。只能自己把站内目录翻下来做索引。

## 口径（与 IYUU 一致：按内容匹配，不按标题猜）

1. 翻 `fetchOpenTorrentList`（每页 20 条，实测 pageSize>20 一律回 0 行）拿
   `id` + `showName` + `fileSize`；
2. `fileSize` 是**字节级**的种内文件总长（实测 tid=17791 与 .torrent 里累加值 diff=0）
   ⇒ 用「字节数精确相等」挑本机同体积种。同一份文件复制过去字节数必然相等，
   这一步不存在「标题相似但不是同一版」的误判；
3. 候选逐个取种、算**文件列表特征码**终判（复用 ``_reseed_one``，它本来就这么做），
   不一致就不挂 —— 体积只是筛子，特征码才是判据。

## 成本

- 翻页：全站约 890 页（page=900 已空），每轮只翻 ``YEMA_INDEX_PAGES_PER_ROUND`` 页，
  水位持久化；翻完后自动转增量（每轮只翻最前 ``YEMA_INDEX_TOP_PAGES`` 页接新种）。
- 取种：每轮最多排 ``YEMA_INDEX_BATCH`` 个候选（每个花 1 次取种），按体积从大到小，
  小文件（微短剧分集那种几十 MB）排在后面，不占大头配额。
"""

import threading
import time
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select

from ..kvstore import cache_get, cache_set
from .reuse import _reuse_local_complete

# ---------------------------------------------------------------- 常量
#: 每轮翻页数（20 条/页）。890 页 ÷ 30 ≈ 30 轮翻完，单轮 ~1 分钟。
YEMA_INDEX_PAGES_PER_ROUND = 30
#: 索引建完后每轮的增量页数（最前 N 页 = 最新 20N 条）
YEMA_INDEX_TOP_PAGES = 2
#: 每轮最多排几个候选去取种（每个 1 次取种，按体积从大到小）
YEMA_INDEX_BATCH = 10
#: 每页条数上限（实测 >20 回 0 行）
YEMA_INDEX_PAGE_SIZE = 20
#: 水位/统计缓存键（region="reseed"）
YEMA_INDEX_KEY = "yema_idx"
YEMA_INDEX_TTL = 60 * 60 * 24 * 30
#: 连续失败后的冷却（秒）：站点抽风时别每轮都去撞
YEMA_INDEX_BACKOFF_S = 60 * 60 * 3
#: 加载后多久开始建索引（秒）：让插件先跑完常规初始化
YEMA_INDEX_BOOT_DELAY_S = 90
#: 建索引时两段翻页之间的间隔（秒）：给站点喘息，也让别的 worker 先跑
YEMA_INDEX_BOOT_GAP_S = 15

#: 索引建完后，两次增量翻页之间的最小间隔（秒）：两个实例的轮次挨着触发时别翻两遍。
YEMA_INDEX_INC_MIN_S = 600

#: 兜底锁：``shared`` 不可用（离线测试桩）时才用到，正常走 ``_crawl_lock()``。
_CRAWL_LOCK = threading.Lock()


def _crawl_lock():
    """翻页互斥锁 —— 必须是**跨热重载存活**的那一把。

    ★ 模块级 ``threading.Lock`` 在热重载后随模块重新导入而重建，新旧实例各持一把、
    互不排斥。实测 2026-11-29 13:49~13:59：两个实例的轮次各翻 30 页，同一页段翻两遍，
    日志成对出现（相差 13~22 秒），水位互相盖。``shared.lock`` 挂在
    ``sys.modules["__magicflow_shared__"]`` 上，热重载不重建 —— 该模块 docstring 里
    「实例属性上的锁管不住旧线程」讲的正是这个坑。
    """
    try:
        from ..shared import lock as _shared_lock  # noqa: WPS433

        return _shared_lock("yema_index_crawl")
    except Exception:  # noqa: BLE001
        return _CRAWL_LOCK


def _owner_slot() -> Dict[str, Any]:
    """进程级归属槽（跨热重载唯一）：``{"token": str}``。

    ★ 为什么不能放缓存：``TierCache`` 的热层是**按实例**的内存字典，热重载后每个实例
    读到的 ``owner`` 都是自己那份，谁也看不见别人 —— 「新实例抢归属、旧线程退场」这个
    机制等于没生效（实测两线程并行 10 分钟）。进程槽才是双方都看得到的地方。
    """
    try:
        from ..shared import module as _shared_module  # noqa: WPS433

        mod = _shared_module()
        slot = getattr(mod, "yema_index_owner", None)
        if not isinstance(slot, dict):
            slot = {}
            setattr(mod, "yema_index_owner", slot)
        return slot
    except Exception:  # noqa: BLE001
        return {}


def _yema_site_mask() -> str:
    """YemaPT 的站点标识（IYUU 站点表 ``site`` 字段 / 域名包含）。"""
    return "yemapt"


class YemaIndexMixin:
    """YemaPT 站内目录索引：翻页 → 落 ``mf_rss``（带字节数）→ 字节匹配 → 候选。"""

    # ------------------------------------------------------------ 目标站
    def _yema_index_target(self) -> Dict[str, Any]:
        """当前配置里 YemaPT 对应的 (sid, site_id, name)；不在辅种白名单 → ``{}``。

        ★ 白名单由 ``_reseed_site_map()`` 负责（它就是「哪些站参与辅种」的唯一真值），
        所以「用户把 yema 从白名单里去掉」= 本通道自动停，不需要额外开关。
        """
        try:
            site_map = self._reseed_site_map() or {}
        except Exception:  # noqa: BLE001
            return {}
        for sid, info in sorted(site_map.items()):
            dom = str((info or {}).get("domain") or "").strip().lower()
            name = str((info or {}).get("name") or "")
            tag = ""
            try:
                tag = str((self._reseed_iyuu_entry(int(sid)) or {}).get("site") or "").lower()
            except Exception:  # noqa: BLE001
                tag = ""
            if tag == _yema_site_mask() or "yemapt" in dom or "yema" in name.lower():
                return {"sid": int(sid), "site_id": int((info or {}).get("site_id") or 0),
                        "name": name or dom}
        return {}

    # ------------------------------------------------------------ 水位
    def _yema_index_state(self) -> Dict[str, Any]:
        raw = cache_get(self, "reseed", YEMA_INDEX_KEY, YEMA_INDEX_TTL)
        return raw if isinstance(raw, dict) else {}

    def _yema_index_save(self, st: Dict[str, Any]) -> None:
        """写水位：**只增不减**（含 rows）。

        为什么必须单调：插件热重载不会杀掉旧实例的线程，而 ``_CRAWL_LOCK`` 是模块级对象 ——
        重载后模块被重新导入，新旧实例各持一把锁，互不排斥。实测（2026-11-29 13:39）
        日志已写到 page=150，接口读回来却是 123：两个线程各按自己读到的水位回写，
        水位来回跳 → 同一批页反复翻、总量迟迟不涨。这里改成「取现有值与本次值的较大者」，
        并且 ``owner`` 让旧线程知趣退出（见 ``_yema_index_bootstrap_async``）。
        """
        try:
            st["ts"] = time.time()
            cur = self._yema_index_state()
            try:
                st["page"] = max(int(cur.get("page") or 0), int(st.get("page") or 0))
                st["rows"] = max(int(cur.get("rows") or 0), int(st.get("rows") or 0))
            except (TypeError, ValueError):
                pass
            if cur.get("done") or st.get("done"):
                st["done"] = True
            cache_set(self, "reseed", YEMA_INDEX_KEY, st, YEMA_INDEX_TTL)
        except Exception:  # noqa: BLE001
            pass

    def yema_index_status(self) -> Dict[str, Any]:
        """看板/诊断用：索引建到第几页、一共多少行、是否已建完。

        ★ ``rows_db`` 是 **DB 真实值**（count），``rows`` 是缓存水位。热重载后新旧实例
        各持一份热层，缓存值可能落后于库里真实行数（实测差 3 个页段）—— 排查时以
        ``rows_db`` 为准，别拿缓存值当「没在跑」的证据。
        """
        st = self._yema_index_state()
        tgt = self._yema_index_target()
        out: Dict[str, Any] = {
            "page": int(st.get("page") or 0),
            "rows": int(st.get("rows") or 0),
            "done": bool(st.get("done")),
            "pages_per_round": YEMA_INDEX_PAGES_PER_ROUND,
            "batch": YEMA_INDEX_BATCH,
            "failed_at": float(st.get("failed_at") or 0.0),
            "target": tgt.get("name") or "",
        }
        try:
            db = self._rss_db()
            if db is not None and tgt.get("site_id"):
                from sqlalchemy import func  # noqa: WPS433

                with self.get_database().session() as sess:
                    out["rows_db"] = int(sess.execute(
                        select(func.count()).select_from(db.RssRow).where(
                            db.RssRow.site_id == int(tgt["site_id"]),
                            db.RssRow.size_bytes.isnot(None),
                        )
                    ).scalar() or 0)
        except Exception:  # noqa: BLE001
            out["rows_db"] = -1
        return out

    def _yema_index_floor(self, site_id: int) -> int:
        """DB 真值推页：``size_bytes`` 非空的行数 ÷ 每页 20 ⇒ 已翻到第几页。

        ★ 为什么不直接信缓存水位：``TierCache`` 的热层是按实例的内存字典（见
        ``dtier.TierCache.get``），热重载后新旧实例各持一份，任何一个实例都能把 store
        里的 728 盖回 420。DB 行数是所有实例、所有线程共享的事实，用它兜住水位就不会
        倒退。翻页有重复行 ⇒ 推出来的页数会略小于真实页（安全方向：宁可重翻一页）。
        """
        db = self._rss_db()
        if db is None:
            return 0
        try:
            with self.get_database().session() as sess:
                n = int(sess.execute(
                    select(func.count()).select_from(db.RssRow).where(
                        db.RssRow.site_id == int(site_id),
                        db.RssRow.size_bytes.isnot(None),
                    )
                ).scalar() or 0)
        except Exception:  # noqa: BLE001
            return 0
        return int(n // max(1, int(YEMA_INDEX_PAGE_SIZE)))

    # ------------------------------------------------------------ 建索引（启动补跑）
    def _yema_index_bootstrap_async(self) -> None:
        """插件加载后在后台上把站内目录建起来（不阻塞加载、不占用辅种轮次）。

        为什么不用调度 job：``interval`` 首轮 = 注册时刻 + 一整个周期，而每次热重载都会
        重新注册 → 周期反复归零（``_rules_bootstrap_async`` / ``_tags_bootstrap_async``
        踩过的同一个坑）。这里靠**持久化水位**自己推进度：线程死了（重载/异常）下次加载
        从水位接着翻，幂等；建完后线程收工，增量交给每轮辅种末尾那两页。
        """
        # 本实例的归属令牌：跨重载唯一（id 复用概率可忽略，再叠毫秒时间戳）
        _token = f"{id(self)}-{int(time.time() * 1000)}"

        def _run() -> None:
            try:
                time.sleep(float(YEMA_INDEX_BOOT_DELAY_S))
            except Exception:  # noqa: BLE001
                return
            while True:
                try:
                    # ★ 归属令牌：热重载不会杀掉旧实例的线程，两个线程会各按自己读到的
                    #   水位回写。新实例一上来就把归属抢成自己，旧线程下一轮看到归属变了
                    #   立即收工。★ 归属必须记在**进程槽**里，放缓存没用（见 _owner_slot）。
                    _slot = _owner_slot()
                    _own = str((_slot or {}).get("token") or "")
                    if _own and _own != _token:
                        return
                    if _slot:
                        _slot["token"] = _token
                    st = self._yema_index_state()
                    st["owner"] = _token
                    st["owner_ts"] = time.time()
                    cache_set(self, "reseed", YEMA_INDEX_KEY, st, YEMA_INDEX_TTL)
                    if not self._yema_index_target():
                        return                      # 站点不在辅种白名单 → 收工
                    if st.get("done"):
                        return                      # 已建完，后续靠增量
                    r = self._yema_index_crawl()
                    if int(r.get("pages") or 0) <= 0:
                        return                      # 冷却/被锁/出错 → 让路
                except Exception as err:  # noqa: BLE001
                    try:
                        self._log(f"YemaPT 索引:建索引线程退出 {err}", "warning")
                    except Exception:  # noqa: BLE001
                        pass
                    return
                try:
                    time.sleep(float(YEMA_INDEX_BOOT_GAP_S))
                except Exception:  # noqa: BLE001
                    return

        try:
            threading.Thread(target=_run, name="mf-yema-index", daemon=True).start()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 翻目录
    def _yema_index_crawl(self, pages: int = 0) -> Dict[str, Any]:
        """翻一页段（互斥包装）：boot 线程与辅种轮次可能同时进来，抢不到锁就让路。"""
        _lk = _crawl_lock()
        if not _lk.acquire(blocking=False):
            return {"pages": 0, "rows": 0, "done": False, "busy": True, "errors": []}
        try:
            return self._yema_index_crawl_inner(pages)
        finally:
            try:
                _lk.release()
            except Exception:  # noqa: BLE001
                pass

    def _yema_index_crawl_inner(self, pages: int = 0) -> Dict[str, Any]:
        """把站内目录翻 ``pages`` 页进 ``mf_rss``（含字节数）。幂等，可反复跑。"""
        out: Dict[str, Any] = {"pages": 0, "rows": 0, "done": False, "errors": []}
        tgt = self._yema_index_target()
        if not tgt or not tgt.get("site_id"):
            return out
        site_id = int(tgt["site_id"])
        st = self._yema_index_state()
        _failed = float(st.get("failed_at") or 0.0)
        if _failed and (time.time() - _failed) < YEMA_INDEX_BACKOFF_S:
            out["errors"].append("冷却中（上一轮翻页失败）")
            return out
        c = self._collect_ref()
        if c is None:
            out["errors"].append("采集器不可用")
            return out
        done_before = bool(st.get("done"))
        if done_before:
            # 两个实例的轮次会挨着触发（13s 级），刚翻过就让路 —— 增量只是接新种，晚一轮无感
            _last = float(st.get("inc_at") or 0.0)
            if _last and (time.time() - _last) < YEMA_INDEX_INC_MIN_S:
                out["skip"] = "刚翻过增量"
                return out
            start, budget = 1, max(1, int(YEMA_INDEX_TOP_PAGES))
        else:
            # ★ 水位用 DB 真值兜底：``TierCache`` 热层是按实例的，旧实例能把已建完的
            #   728 盖回 420（实测 14:07:55），done 也会跟着丢。DB 里的行数所有实例都
            #   看得见，用它推页就不会倒退（见 ``_yema_index_floor``）。
            _floor = self._yema_index_floor(site_id)
            _cached = int(st.get("page") or 0)
            if _floor > _cached:
                st["page"] = _floor
                st["rows"] = max(int(st.get("rows") or 0), _floor * YEMA_INDEX_PAGE_SIZE)
            start = int(st.get("page") or 0) + 1
            budget = max(1, int(pages or YEMA_INDEX_PAGES_PER_ROUND))
        try:
            view = c.site(site_id)
        except Exception as err:  # noqa: BLE001
            out["errors"].append(f"站点会话失败:{err}")
            return out
        for page in range(start, start + budget):
            try:
                res = view.api_list(page=page, size=YEMA_INDEX_PAGE_SIZE, promo="",
                                    force=True, ttl=0)
            except Exception as err:  # noqa: BLE001
                out["errors"].append(f"第 {page} 页异常:{err}"[:160])
                break
            if not res.get("ok"):
                out["errors"].append(f"第 {page} 页失败:{res.get('error')}")
                break
            rows = res.get("rows") or []
            if not rows:
                st["done"] = True
                out["done"] = True
                break
            ups: List[Dict[str, Any]] = []
            for r in rows:
                if not isinstance(r, dict):
                    continue
                tid = r.get("id")
                try:
                    nbytes = int(r.get("fileSize") or 0)
                except (TypeError, ValueError):
                    nbytes = 0
                if not tid or nbytes <= 0:
                    continue
                ups.append({
                    "site_id": site_id,
                    "tid": tid,
                    "title": r.get("showName") or "",
                    # size 列是 GB（兼容既有消费者），size_bytes 是**判据**（字节精确）
                    "size": nbytes / (1024 ** 3),
                    "size_bytes": float(nbytes),
                    "pub_at": 0,
                })
            if ups:
                out["rows"] += int(self._rss_upsert(ups) or 0)
            out["pages"] += 1
            st["page"] = page
            st["rows"] = int(st.get("rows") or 0) + len(ups)
        if out["errors"]:
            # 翻页失败才进冷却；「到底了」不是失败
            if not out["done"]:
                st["failed_at"] = time.time()
        if done_before or st.get("done"):
            st["inc_at"] = time.time()
        self._yema_index_save(st)
        if out["pages"]:
            self._log(f"YemaPT 索引:本轮翻 {out['pages']} 页 / 新入库 {out['rows']} 条"
                      f"（水位 page={st.get('page')}，累计 {st.get('rows')}"
                      f"{'，已建完' if st.get('done') else ''}）")
        return out

    # ------------------------------------------------------------ 造候选
    def _yema_index_pairs(self, local_index: Dict[str, Any], sid: int,
                          site_id: int, stats: Optional[Dict[str, Any]] = None,
                          limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """字节精确匹配 → 辅种候选（pair 结构与云端反查/直连搜索**完全一致**）。

        ``pair = {key, src, src_size, ih, tid, sid}``；``ih`` 留空（取种后才知道），
        ``_reseed_one`` 会自己算特征码终判。
        """
        st: Dict[str, Any] = stats if isinstance(stats, dict) else {}
        db = self._rss_db()
        if db is None:
            return []
        # 1) 本机：字节 → [hash]（只认已下完、且还不是 YemaPT 自己的种）
        by_size: Dict[int, str] = {}
        for h, t in (local_index or {}).items():
            try:
                if not _reuse_local_complete(t):
                    continue
            except Exception:  # noqa: BLE001
                continue
            if str(getattr(t, "tracker", "") or "").lower().find("yemapt") >= 0:
                continue
            try:
                sz = int(float(getattr(t, "size", 0) or 0))
            except (TypeError, ValueError):
                continue
            if sz > 0 and sz not in by_size:
                by_size[sz] = str(h).lower()
        st["yema_local_sizes"] = len(by_size)
        if not by_size:
            return []
        # 2) 目录里同字节的行（分块 IN，避免 2253 个参数的巨型 SQL）
        rows: List[Any] = []
        try:
            sizes = list(by_size.keys())
            with self.get_database().session() as sess:
                for i in range(0, len(sizes), 400):
                    chunk = sizes[i:i + 400]
                    rows.extend(sess.execute(
                        select(db.RssRow.tid, db.RssRow.size_bytes).where(
                            db.RssRow.site_id == int(site_id),
                            db.RssRow.size_bytes.in_(chunk),
                        )
                    ).all())
        except Exception as err:  # noqa: BLE001
            st["yema_db_err"] = str(err)[:120]
            return []
        st["yema_match"] = len(rows)
        if not rows:
            return []
        # 3) 台账过滤（试过的别重复花取种额度）+ 体积从大到小
        ledger = self._reseed_ledger()
        cands: List[Dict[str, Any]] = []
        for tid, sz in rows:
            key = f"y:{int(sid)}:{str(tid).strip()}"
            if ledger.get(key):
                continue
            try:
                src = by_size[int(float(sz))]
            except (KeyError, TypeError, ValueError):
                continue
            cands.append({"size": float(sz), "key": key, "src": src, "tid": tid})
        st["yema_ready"] = len(cands)
        cands.sort(key=lambda x: x["size"], reverse=True)
        cap = int(limit if limit is not None else YEMA_INDEX_BATCH)
        # ★ 每日上限（cfg["daily"]）必须在这里也生效：云端候选在 ``_reseed_pairs`` 里被它
        #   截断，而本通道**绕过那条路**直接进执行队列 —— 不补这一刀，yema 一天能挂远超
        #   上限（其余站卡 30、它无限，是个静默的口径分裂）。
        try:
            _daily = int(self._reseed_cfg().get("daily") or 0)
            if _daily:
                _used = int((self._reseed_day().get("sites") or {}).get(str(int(sid))) or 0)
                _room = max(0, _daily - _used)
                st["yema_room"] = _room
                if _room <= 0:
                    st["yema_daily_full"] = 1
                    return []
                cap = min(cap, _room)
        except Exception:  # noqa: BLE001
            pass
        # 说明：本通道**不套** ``min_size_gb`` 体积线。那条线是「拿不准值不值一次取种」的
        # 成本闸门；这里体积已精确相等、一次取种就能定谳，套 1GB 只会把音乐/短剧整类砍掉。
        # 小文件靠「按体积从大到小 + 每轮限量」自然排在后面，不占大头。
        if cap > 0:
            cands = cands[:cap]
        out: List[Dict[str, Any]] = []
        for c in cands:
            out.append({
                "key": c["key"], "src": c["src"], "src_size": c["size"],
                "ih": "", "tid": c["tid"], "sid": int(sid),
            })
        st["yema_pairs"] = len(out)
        return out
