# -*- coding: utf-8 -*-
"""魔流 · tags —— 标签账本（状态标签 + 文件组引用计数）。

（由原 `__init__.py` 拆分为 mixin，逐字搬运，行为不变。）

★ 19.10.28：``get_tag_model`` 的动作分发改成表驱动 —— 92 个别名集中在
  ``_ACT_ALIASES`` / ``TAG_ACTIONS``，落到 40 个 ``_tag_act_*`` 处理函数；
  原先是一个 443 行、37 个平铺 ``if act ==`` 的长链。
"""

import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple


from app.schemas import Response

from ..fingerprint import fingerprint
from .. import cacheops
from .. import shared                # ★ 19.10.25 进程级共享槽（跨热重载单例）
from ..dutyops import assign, claim_hashes, free_for, release
from ..dutyreg import duty_manual_states, duty_task_spec
from ..models import (
    MagicFlowTagStatePayload,
)
from ..tags import (
    ASSET_TAGS,
    duty_assign,
    DUTY_STATES,
    EXTERNAL_TAG,
    KEEP_FOREIGN_TAGS,
    LEASE_TTL,
    identity_of,
    is_asset_tags,
    is_external_candidate,
    is_library_asset,
    is_music_line,
    is_reuse_copy,
    MARK_REUSE,
    STATE_BONUS,
    STATE_BRUSH,
    STATE_CLAIM,
    STATE_HR,
    STATE_KEEP,
    STATE_MUSIC,
    STATE_ONDEMAND,
    STATE_RECOMMEND,
    STATE_RSS,
    SPECIAL_TAGS,
    STATE_SILENT,
    SUB_NEW,
    SUB_PLAIN,
    SUB_RESOURCE,
    is_magicflow_tag,
    is_managed_tag,
    needs_magicize,
    parse_tag,
    retag,
    set_site_names as _tags_set_site_names,
    tag_for,
)


from ..common import (
    KEEP_TASK_ID,
    KEEP_TASK_NAME,
    MEDIA_ASSET_HISTORY_TTL,
    MUSIC_TASK_ID,
    MUSIC_TASK_NAME,
    TAG_NEW_TIMEOUT,
    TAG_SNAPSHOT_TTL,
    TAG_SNAPSHOT_STALE_MAX,
    HR_BREACH_RECONCILE_ENABLED,
    _has_media_asset_tag,
    _torrent_hash,
)
from ..ledger import ResourceLedgerStore, SeedLedgerStore, get_backend


# ---------------------------------------------------------------- 账本维护的节拍（★ 19.13.0）
#
# 为什么需要这几个常量：``tags_watch`` 挂在调度器的 ``interval`` 上，而**首轮 = 注册时刻 +
# 一整个周期**。插件每次部署/热重载都会「移除 + 重新注册」服务 → 周期被反复归零。
# 实测 2026-11-20：当天重载 25 次、最长空闲 55 分钟 → 这个 60 分钟的 job **一次都没跑到**
# （插件日志里 `标签维护` 一行都没有）。后果不只是「补码慢一点」：
#   · 补特征码 → 新加的音乐种永远没有 fp → 没有资源组 → 清单永远「已下完，待转资源」；
#   · 账本对账 / 停止任务退静默 也一起停摆。
# 与 19.10.9 的 ``rules_watch`` 是**同一个坑**，解法也照抄：加载后补跑一次 + 自己按
# 持久化时间戳判定「够不够一个周期」，所以重复调用幂等，重载 100 次也只真跑 1 次。
TAGS_WATCH_MINUTES = 60.0        # 真跑的最小间隔（分钟）
TAGS_BOOT_DELAY_SEC = 90.0       # 插件加载后多久补跑（秒，避开加载高峰）
TAGS_WATCH_STATE_KEY = "tags_watch_state"   # 持久化「上次真跑」的时刻（重载不丢）


class TagReq(NamedTuple):
    """`get_tag_model` 的一次调用：动作名 + 全部入参 + 两个账本句柄。

    38 个 `_tag_act_*` 都收这个对象，参数名与 API 入参一一对应；`act` 已 lower/strip，
    `store`/`groups` 是分发器取好的账本单例（处理函数只读用，别再各取一次）。
    """
    act: str
    hash: Any
    state: str
    site: str
    limit: Any
    confirm: Any
    reason: str
    tids: Any
    adopt_reseed: Any
    days: Any
    # ★ 19.12.46（任务 89）：操作人**独立参数**。历史实现把 ``site`` 当操作人，
    #   而任务 85 文档写的是 ``by=`` —— 按文档调用会被 FastAPI 静默丢弃（无 **kwargs），
    #   操作人落到占位串 "manual"。现在 ``by`` 与 ``site`` 都接，冲突/缺失/空白一律拒绝。
    by: str
    # ★ 19.12.46：人工作废「人工结清账单」的显式授权作用域串（不是布尔）。
    manual_void: str
    store: Any
    groups: Any


class TagsMixin:
    """tags 功能集（原 MagicFlow 方法原样搬入）。"""

    def _media_asset_hashes(self, torrents: List[Any], task: Optional["MagicFlowTaskConfig"] = None) -> Set[str]:
        """媒体资产价值闸门:返回「删种时永不删除」的种子 hash 集合。

        两层判据(并集):
          1. 标签命中 ``MEDIA_ASSET_TAGS``(已整理 / 辅种)--最直接;
          2. 命中 MoviePilot「下载历史」(覆盖手动下的、尚未整理入库的资源)。
        下载历史集合按任务托管种**批量**查询并短缓存(``MEDIA_ASSET_HISTORY_TTL``),
        避免每轮都打 DB。任何查询失败都只记 debug、不阻断删种流程。
        """
        hashes: Set[str] = set()
        cand: List[str] = []
        # 任务级自定义「永不删除标签」(叠加在 MEDIA_ASSET_TAGS 之上)
        extra_tags: Set[str] = set()
        if task is not None:
            _extra_raw = str(getattr(task, "delete_except_tags", "") or "")
            extra_tags = {s.strip() for s in _extra_raw.replace(",", ",").split(",") if s.strip()}
        _ledger: Dict[str, Any] = {}
        try:
            _ledger = dict(self._tag_state().items() or {})
        except Exception:  # noqa: BLE001
            _ledger = {}
        for t in torrents or []:
            h = _torrent_hash(t)
            if not h:
                continue
            cand.append(h)
            if _has_media_asset_tag(t, extra_tags):
                # ★ 推荐流程复核「不达标」的（asset_recheck=fail）→ 不再当库内资产保护
                try:
                    if str((_ledger.get(str(h).lower()) or {}).get("asset_recheck") or "") == "fail":
                        continue
                except Exception:  # noqa: BLE001
                    pass
                hashes.add(h)
                continue
            # ★ 账本库记（魔流自己的真值源）：MP 标签被清理/被别的插件改坏也不丢库内身份
            try:
                _rec = _ledger.get(str(h).lower()) or {}
                if is_library_asset(_rec) and str(_rec.get("asset_recheck") or "") != "fail":
                    hashes.add(h)
            except Exception:  # noqa: BLE001
                pass
        if not cand:
            return hashes
        # ★ 19.10.21：过期判定 + 校验键改用 cacheops 信封（原来手写
        #   ``now - ts < TTL and hit["key"] == key``）。空结果**故意不复用**：刚下完
        #   的历史若被缓存成「不在历史里」，资产保护会迟到 120s（可能误删），
        #   故 ``not hist`` 一律重算 —— 与 dtier 铁律「不缓存空/失败结果」同向。
        cache = getattr(self, "_asset_hist_cache", None)
        if cache is None:
            cache = self._asset_hist_cache = {}
        uniq = sorted(set(cand))
        key = str(len(uniq)) + ":" + ":".join(uniq[:200])
        hist = cacheops.value(cache.get("__data__"), MEDIA_ASSET_HISTORY_TTL, key=key)
        if not hist:
            hist = set()
            try:
                from app.db.oper.downloadhistory import DownloadHistoryOper  # noqa: WPS433
                recs = DownloadHistoryOper().get_by_hashes(uniq) or {}
                for h in recs:
                    if h:
                        hist.add(str(h).lower())
            except Exception as err:
                self._dbg(f"下载历史查询失败(忽略): {err}")
            cache["__data__"] = cacheops.entry(hist, key=key)
        hashes |= set(hist or set())
        # 只统计「本任务托管范围内」的资产(避免把无关 hash 也算进去)
        return {h for h in hashes if h in set(uniq)}

    def _tag_snapshot_box(self) -> cacheops.SingleFlight:
        """标签快照容器：TTL + 按下载器单飞 + stale 宽限。

        ★ 19.10.26：原先是「裸 ``dict`` 缓存 + 一把全局锁」手写的单飞。换成
          ``SingleFlight`` 后是**每键一把锁**（不同下载器不再互相等），且有容量上限。
        ★ **值不进冷层**：装的是 ``Dict[str, List[TorrentInfo]]``，不可 JSON 化，
          ``json.dumps(default=str)`` 会把对象静默变成字符串 repr —— 语法全绿、业务变错
          （见 ``docs/ADR-0001-cacheops.md`` 的反例）。
        """
        box = getattr(self, "_tag_snapshot_cache", None)
        if not isinstance(box, cacheops.SingleFlight):
            box = self._tag_snapshot_cache = cacheops.SingleFlight(
                "tags.snapshot", ttl=TAG_SNAPSHOT_TTL, max_entries=8,
                stale_max=TAG_SNAPSHOT_STALE_MAX)
        return box

    def _tag_snapshot_pull(self, downloader_name: str = "qbittorrent") -> Dict[str, List[Any]]:
        """真去下载器拉一次「全部种子按标签分组」（一次 torrents_info，供所有任务共用）。"""
        groups: Dict[str, List[Any]] = {}
        try:
            dl = self._get_downloader(downloader_name)
            if dl and dl.is_available:
                groups, _err = dl.get_torrents_by_tag()
        except Exception as err:  # noqa: BLE001
            self._log(f"标签快照获取失败: {err}", "warning")
        return groups

    def _tag_snapshot(self, downloader_name: str = "qbittorrent") -> Dict[str, List[Any]]:
        """下载器「全部种子按标签分组」快照（阻塞式：需要最新值时用）。

        **一次拉取全部种子**(qB 一次 torrents_info)供所有任务共用,替代旧的
        「每任务各调 get_torrents(tags=[tag])(= 各自全量拉取)」。
        TTL 内命中缓存;**过期就同步重拉** —— 所以刷流 / 标签审计 / 推荐这类
        「要拿它做决定/写账本」的路径走这里（宁慢一刻，不拿旧数据做决策）。
        纯展示路径请用 `_tag_snapshot_view`。
        """
        box = self._tag_snapshot_box()
        return box.run(downloader_name, lambda: self._tag_snapshot_pull(downloader_name)) or {}

    def _tag_snapshot_view(self, downloader_name: str = "qbittorrent") -> Dict[str, List[Any]]:
        """展示用快照：**stale-while-revalidate**（过期先返回旧值 + 后台单飞刷新）。

        只有「完全没有缓存」或「过期太久（> TAG_SNAPSHOT_STALE_MAX）」才阻塞。
        总览 / 任务列表这类纯展示路径走这里 —— 界面不再为 qB 全量拉取买单。
        """
        box = self._tag_snapshot_box()
        val, fresh = box.peek(downloader_name)
        if fresh:
            return val or {}
        if val is not None:                     # 陈旧但还在宽限内：先给旧值，后台补
            self._spawn_tag_snapshot_refresh(downloader_name)
            return val or {}
        return box.run(downloader_name, lambda: self._tag_snapshot_pull(downloader_name)) or {}

    def _tag_snapshot_slots(self) -> cacheops.Inflight:
        """后台刷新名额：同一下载器同时只跑一个刷新线程。"""
        box = getattr(self, "_tag_snapshot_refreshing", None)
        if not isinstance(box, cacheops.Inflight):
            box = self._tag_snapshot_refreshing = cacheops.Inflight("tags.snapshot.refresh", max_entries=8)
        return box

    def _spawn_tag_snapshot_refresh(self, downloader_name: str = "qbittorrent") -> None:
        """后台单飞刷新标签快照（同一个下载器同时只跑一个刷新线程）。"""
        slots = self._tag_snapshot_slots()
        if not slots.try_enter(downloader_name):
            return

        def _worker() -> None:
            try:
                self._tag_snapshot(downloader_name)
            except Exception as err:  # noqa: BLE001
                self._log(f"标签快照后台刷新失败: {err}", "warning")
            finally:
                slots.leave(downloader_name)

        try:
            threading.Thread(target=_worker, name=f"mf-tagsnap-{downloader_name}", daemon=True).start()
        except Exception:  # noqa: BLE001
            slots.leave(downloader_name)

    # ---------------------------------------------------------
    # 标签模型（3.13.0）
    # ---------------------------------------------------------

    def _new_tag_state(self) -> SeedLedgerStore:
        """建状态账本对象：★ 12.0.0 起 **只有 5 表后端**（"标签账本"不再经 kv）。"""
        return SeedLedgerStore(get_backend(self), log=self._log)

    def _new_tag_groups(self) -> ResourceLedgerStore:
        """建资源账本对象：同上（只有 5 表后端）。"""
        return ResourceLedgerStore(get_backend(self), log=self._log)

    def _tag_state(self) -> SeedLedgerStore:
        """状态账本（真值源）。★ 进程级单例，与 ``_site_rules`` 同款防热重载整表覆盖。

        cls 校验挡的是「热重载后类是新的、单例还是旧类实例」——旧实例没有本次新增的方法，
        ``AttributeError`` 会被 ``init_plugin`` 的 try 吞掉 → 功能静默失效，所以不匹配就重建
        （账本重建会从 5 张表重新加载，安全）。
        """
        obj = getattr(self, "_tag_state_obj", None)
        if obj is not None:
            return obj
        try:
            obj = shared.singleton("seed_ledger", self._new_tag_state, SeedLedgerStore)
        except Exception:  # noqa: BLE001
            obj = self._new_tag_state()     # 共享槽不可用时至少本实例能用（同旧版兜底）
        self._tag_state_obj = obj
        return obj

    def _tag_groups(self) -> ResourceLedgerStore:
        """文件组账本（多站引用计数）。进程级单例，同上。"""
        obj = getattr(self, "_tag_groups_obj", None)
        if obj is not None:
            return obj
        try:
            obj = shared.singleton("resource_ledger", self._new_tag_groups, ResourceLedgerStore)
        except Exception:  # noqa: BLE001
            obj = self._new_tag_groups()
        self._tag_groups_obj = obj
        return obj

    def _task_site_state(self, task: Any) -> Tuple[str, str]:
        """任务对应的「站点 + 状态」：刷流任务 → 刷流，其余 → 魔力。"""
        site = str(getattr(task, "site_name", "") or "").strip()
        state = STATE_BRUSH if str(getattr(task, "task_type", "bonus") or "bonus").lower() == "brush" else STATE_BONUS
        return site, state

    def _task_tag(self, task: Any) -> str:
        """任务对应的新命名标签（站点级）。"""
        site, state = self._task_site_state(task)
        return tag_for(site, state)

    def _task_tags(self, task: Any) -> List[str]:
        """任务查找用的标签集合（新命名 + 兼容旧 brush_tag）。"""
        out: List[str] = []
        try:
            nt = self._task_tag(task)
        except Exception:  # noqa: BLE001
            nt = ""
        if nt:
            out.append(nt)
        old = str(getattr(task, "brush_tag", "") or "").strip()
        if old and old not in out:
            out.append(old)
        return out

    def _tag_assign(
        self,
        task: Any,
        hashes: Any,
        *,
        sub: str = "",
        reason: str = "",
    ) -> int:
        """★ 把种子归到任务名下 = **贴职务标签** + 写账本（claim）。返回成功数。

        ★ 5.0.0：只加**职务**（刷流/魔力），**身份标签原样保留**（上班不改身份）。
        没有身份的老种/新种 → 库内资产 → 资源，其余 → 新。
        """
        downloader = self._get_downloader()
        if downloader is None or not getattr(downloader, "is_available", False):
            return 0
        site, state = self._task_site_state(task)
        if state == STATE_SILENT:
            pass
        store = self._tag_state()
        hs = [hashes] if isinstance(hashes, str) else list(hashes or [])
        ok_n = 0
        skipped = 0
        _tid = str(getattr(task, "id", "") or "")
        _now = time.time()
        fn = getattr(downloader, "replace_torrent_tags", None)
        snap = self._tag_all_torrents()
        # ★ 19.10.11：**认领名单硬跳过** —— 认领是站点侧承诺（不做种就违约），
        #   比任务的「同站纳管/补标签」优先。只看租约不够：账本被别的路径清过 taken_by
        #   时租约就形同虚设，任务会把 `魔流-<站>-认领` 抢回 `魔流-<站>-魔力`（2026-10-28 实证）。
        _claim_hs = claim_hashes(self)
        _skip_why: Dict[str, int] = {}
        for h in hs:
            hh = str(h or "").strip().lower()
            if not hh:
                continue
            if hh in _claim_hs:
                skipped += 1
                _skip_why["认领名单"] = int(_skip_why.get("认领名单") or 0) + 1
                continue
            _rec0 = store.get(hh) or {}
            # ★ 19.10.12：占位口径**只看注册表**（``dutyops.free_for`` → ``dutyreg``）——
            #   真任务岗（刷流/魔力）是绩效岗，``poach=False`` ⇒ 只能招**没岗位**的种：
            #   · 别人（认领/保种/别的任务）在岗 → 不抢；
            #   · 未登记任务（动态 task_id）的租约未到期 → 也算有人，不抢；
            #   · 静默托管/辅种不算占岗（静默=没岗位）→ 可以招。
            #   加岗位时**不要**回来补「跳过它」：在 ``dutyreg.DUTIES`` 里写 poach 就够。
            _free, _why = free_for(_rec0, duty_task_spec(state) or _tid, now=_now,
                                   taker_id=_tid)
            if not _free:
                skipped += 1
                _skip_why[_why] = int(_skip_why.get(_why) or 0) + 1
                continue
            live = snap.get(hh)
            cur = [str(x).strip() for x in (getattr(live, "tags", None) or [])] if live is not None else []
            # ★ 身份：现网标签 → 账本 → （库内资产 ? 资源 : 新）
            _i_site, _i_sub = identity_of(cur)
            _ident = str(sub or "") or _i_sub or str(_rec0.get("sub") or "") \
                or (SUB_RESOURCE if (is_library_asset(_rec0) or is_asset_tags(cur)) else SUB_NEW)
            _ident = _ident or SUB_NEW
            target_site = site or _i_site
            target = tag_for(target_site, state)
            new_tags = retag(cur, site=target_site, state=state, sub=_ident) \
                if cur else [tag_for(target_site, STATE_SILENT, _ident), target]
            # ★ 19.10.40：**先占账本，再改标签**（旧顺序反了）。
            #   账本是归属的唯一真值源，``claim`` 才是「这个种归谁」的闸门 ——
            #   它会拒绝「已是刷流/魔力且属于别的任务」的种。旧实现先改 qB 标签、
            #   再 claim（返回值不查）、最后无条件 ``put`` 覆盖 → claim 的 False 被
            #   put 彻底淹没，同站「刷流 × 魔力」两个任务每轮把对方整批种抢走，
            #   前端托管数在 2 ↔ 20 之间来回跳（2026-10-30 YemaPT 实证 179 次）。
            _claim_ok, _claim_why = True, ""
            try:
                _claim_ok, _claim_why = store.claim(hh, _tid, state=state, site=target_site)
            except Exception:  # noqa: BLE001
                # claim 自身不可用（后端异常）→ 不阻断，仍走 put 兜底（旧行为）
                _claim_ok, _claim_why = True, ""
            if not _claim_ok:
                skipped += 1
                _ck = str(_claim_why or "占用拒绝")[:24]
                _skip_why[_ck] = int(_skip_why.get(_ck) or 0) + 1
                continue
            rec = {
                "site": target_site, "state": state, "sub": _ident,
                "taken_by": _tid,
                "task": str(getattr(task, "name", "") or ""),
                "taken_at": _now, "lease_until": _now + float(LEASE_TTL),
                "title": str(getattr(live, "title", "") or "") if live is not None else "",
                "size_gb": float(getattr(live, "size_gb", 0) or 0) if live is not None else 0.0,
            }
            # 立刻落「归属任务名」：``mf_seed.task_id`` 是唯一由 ``rec["task"]`` 推出来的列，
            # claim 只管 state/taken_by 不碰 task —— 不在这里补写，读回时会按**旧任务名**
            # 反推职务，账本与标签各说一套。
            try:
                store.put(hh, rec)
            except Exception:  # noqa: BLE001
                pass
            try:
                done = fn(hh, new_tags) if callable(fn) else downloader.set_torrent_tags(hh, new_tags)
            except Exception:  # noqa: BLE001
                done = False
            if not done:
                # 账本已占但标签没写进去 → 退回静默，不留「账本在岗 / qB 无标签」的半态
                # （否则该种既不在本任务托管集里，又挡住了别的任务来招）
                try:
                    store.release(hh, task_id=_tid)
                except Exception:  # noqa: BLE001
                    pass
                skipped += 1
                _skip_why["标签写入失败"] = int(_skip_why.get("标签写入失败") or 0) + 1
                continue
            ok_n += 1
            if state == STATE_SILENT:
                # ★ 13.0.2：直接归入静默池 → 入池即判（没下完的当场删）
                try:
                    self._silent_drop_incomplete_now(hh, t=live, reason="入池即删·归入静默未下完")
                except Exception as _derr:  # noqa: BLE001
                    self._log(f"入池即判失败 {hh[:8]}:{_derr}", "warning")
        if ok_n and reason:
            self._dbg(f"标签模型:任务「{getattr(task, 'name', '')}」接管 {ok_n} 个 → {target}（{reason}）")
        if skipped:
            _why_s = "、".join(f"{k}×{v}" for k, v in sorted(
                _skip_why.items(), key=lambda kv: -kv[1])[:3]) or "归别人"
            # ★ 19.10.40：跳过原因升到 INFO —— 同站两任务互抢时「纳管 N 个却 0 个接管」
            #   只有这条能解释清楚（旧行为只在 _dbg 里，排障时等于没有）。
            self._log(f"标签模型:任务「{getattr(task, 'name', '')}」"
                      f"跳过 {skipped} 个（{_why_s}）", "info")
        return ok_n

    def _tag_ledger_reconcile(
        self,
        *,
        apply: bool = False,
        adopt_reseed: bool = False,
        limit: int = 0,
    ) -> Dict[str, Any]:
        """★ 15.2.0 标签 ↔ 账本 **对账**（身份轴 + 职务轴自愈；只写 qB 标签，**不改种子账本**）。

        真值源：种子账本（`mf_seed`：谁在岗 / 职务 / 身份）。qB 标签只是它的**镜像**；
        `retag()` 的「身份轴永久保留」只有**写得进去**才算数 —— 2026-10-07 实测有 47 个
        `魔流-<站>-魔力` 缺身份轴、2 个账本说「保种」标签却没职务 → 这里按账本补回。

        口径（不破 15.0/15.1）：
        - **账本有、qB 有**：期望 = ``retag(cur, site=账本.site, state=账本.state, sub=账本.sub)``；
          与现网不一致 → 补写（治「有职务缺身份」「身份与账本打架」）。
          **只补「缺的轴」**（``missing_identity``/``missing_duty``）——纯「身份子桶与账本不一致」
          （``sub_drift``，新↔资源↔普通）**只报不写**（sub 会随生命周期变，真值待单独拍板）。
        - **账本没有、qB 有静默身份**（`tag_only`）：**一律不动**（15.1.0 口径：不定罪、不写账本）；
          `adopt_reseed=True` 时把其中带 `魔流-辅种` 的**无主辅种副本**补登进 `mf_reseed`。
        - ★ 15.8.11 **音乐线豁免**：账本 state = 魔力/刷流、而 qB 分类是「音乐」的行**跳过**
          （`skipped_music`）—— 音乐种不属任何魔力/刷流任务（§15.8.0），账本若还挂着职务就是
          历史残留，按账本补标签只会和 `_music_untag_duty` 互打互删。保种/点播职务照旧补。
        - **只写 qB 标签 / 补登辅种账**；不删除、不暂停、不 resume、不动 `mf_seed`、不碰 H&R。
        """
        downloader = self._get_downloader()
        if downloader is None or not getattr(downloader, "is_available", False):
            return {"disabled": True, "reason": "下载器不可用", "checked": 0,
                    "repaired": 0, "items": [], "adopted": 0, "adopt_items": []}
        store = self._tag_state()
        snap = self._tag_all_torrents()
        fn = getattr(downloader, "replace_torrent_tags", None)

        def _tags_of(live: Any) -> List[str]:
            return [str(x).strip() for x in (getattr(live, "tags", None) or [])]

        def _has_duty(cur: List[str]) -> bool:
            for t in cur:
                p = parse_tag(t)
                if p and str(p.get("state") or "") in DUTY_STATES:
                    return True
            return False

        def _has_ident(cur: List[str]) -> bool:
            for t in cur:
                p = parse_tag(t)
                if p and str(p.get("state") or "") == STATE_SILENT and p.get("sub"):
                    return True
            return False

        rows = list((store.items() or {}).items())
        if limit and limit > 0:
            rows = rows[:limit]
        checked = 0
        repaired = 0
        skipped_music = 0
        items: List[Dict[str, Any]] = []
        drift: List[Dict[str, Any]] = []
        for h, rec in rows:
            if not isinstance(rec, dict):
                continue
            state = str(rec.get("state") or "")
            if state not in DUTY_STATES:
                continue  # 只管在岗（职务轴）；静默身份由 _silent_to_* 负责
            site = str(rec.get("site") or "").strip()
            if not site:
                continue
            live = snap.get(h)
            if live is None:
                continue  # qB 里没有 → 不管（空壳清理另有其人）
            # ★ 15.8.11 音乐线豁免：音乐种（qB 分类「音乐」）**不属于任何魔力/刷流任务**
            #   → 账本若还挂着刷流/魔力职务（历史残留，见 musicgrab._music_untag_duty），
            #   **不要**按账本把 `魔流-<站>-魔力/刷流` 补回去 —— 否则与「音乐线摘职务标签」
            #   worker 每小时互打互删（2026-10-09 live：每轮各 7 个，CARPT 3 + 馒头 4）。
            #   保种（H&R）/点播 职务照旧补：音乐也要走 H&R。
            if state in (STATE_BRUSH, STATE_BONUS) and is_music_line(live):
                skipped_music += 1
                continue
            cur = _tags_of(live)
            checked += 1
            exp = retag(cur, site=site, state=state, sub=str(rec.get("sub") or ""))
            if set(exp) == set(cur):
                continue
            _miss_id = bool(not _has_ident(cur))
            _miss_duty = bool(not _has_duty(cur))
            hit: Dict[str, Any] = {
                "hash": h, "site": site, "state": state, "sub": str(rec.get("sub") or ""),
                "missing_identity": _miss_id,
                "missing_duty": _miss_duty,
                "was": cur, "will": exp,
            }
            if not (_miss_id or _miss_duty):
                # 纯身份子桶漂移（身份/职务都在，只是 sub 与账本不同）→ **只报不写**
                # （sub 会随生命周期变：新 → 资源；哪个是真值需单独拍板，不在此自动改写）
                hit["kind"] = "sub_drift"
                drift.append(hit)
                continue
            hit["kind"] = "missing_identity" if _miss_id else "missing_duty"
            if apply:
                try:
                    ok = bool(fn(h, exp)) if callable(fn) else bool(downloader.set_torrent_tags(h, exp))
                except Exception:  # noqa: BLE001
                    ok = False
                hit["ok"] = ok
                if ok:
                    repaired += 1
            items.append(hit)

        # ---- 无主辅种副本：有 `魔流-辅种`、两本账都没登记 → 补登进 mf_reseed ----
        adopted = 0
        adopt_items: List[Dict[str, Any]] = []
        if adopt_reseed:
            try:
                reseed_led = self._reseed_ledger() if hasattr(self, "_reseed_ledger") else {}
            except Exception:  # noqa: BLE001
                reseed_led = {}
            name2sid: Dict[str, int] = {}
            try:
                for _sid, _info in (self._reseed_site_map() or {}).items():
                    _nm = str((_info or {}).get("name") or "").strip()
                    if _nm:
                        name2sid[_nm] = int(_sid)
            except Exception:  # noqa: BLE001
                name2sid = {}
            for h, live in (snap or {}).items():
                cur = _tags_of(live)
                if MARK_REUSE not in cur or _has_duty(cur):
                    continue
                if store.get(h):
                    continue  # 账本已有 → 不是无主
                _site, _sub = identity_of(cur)
                _site = str(_site or "").strip()
                _sid = name2sid.get(_site)
                if not _sid:
                    # 该站没接 IYUU sid → 无法成键，只报不登（供人工收编/清理）
                    adopt_items.append({"hash": h, "site": _site, "sid": 0, "key": "",
                                        "state": str(getattr(live, "state", "") or ""),
                                        "note": "该站无 IYUU sid，无法成键"})
                    continue
                key = f"{int(_sid)}:{str(h).lower()}"
                if reseed_led and key in reseed_led:
                    continue
                hit2 = {"hash": h, "site": _site, "sid": int(_sid), "key": key,
                        "state": str(getattr(live, "state", "") or "")}
                if apply and hasattr(self, "_reseed_ledger_put"):
                    try:
                        self._reseed_ledger_put(key, "ok", "无主辅种副本补登（15.2.0 对账）")
                        adopted += 1
                        hit2["ok"] = True
                    except Exception:  # noqa: BLE001
                        hit2["ok"] = False
                adopt_items.append(hit2)

        if apply and (repaired or adopted):
            self._log(f"魔流:标签对账:补标签 {repaired} 个、补登辅种副本 {adopted} 个")
        return {
            "apply": bool(apply),
            "checked": checked,
            "repaired": repaired,
            "skipped_music": skipped_music,
            "items": items[:50],
            "items_total": len(items),
            "drift": drift[:50],
            "drift_total": len(drift),
            "adopted": adopted,
            "adopt_items": adopt_items[:50],
        }

    def _tag_release(self, task: Any, hashes: Any, *, reason: str = "") -> int:
        """★ 任务退下 → **只摘职务标签**（身份原样保留），返回成功数。

        ★ 5.0.0：上班前是资源/普通，下班还是资源/普通 —— 不再有「按 origin 退回」。
        """
        downloader = self._get_downloader()
        if downloader is None or not getattr(downloader, "is_available", False):
            return 0
        store = self._tag_state()
        hs = [hashes] if isinstance(hashes, str) else list(hashes or [])
        tid = str(getattr(task, "id", "") or "")
        fn = getattr(downloader, "replace_torrent_tags", None)
        n = 0
        snap = self._tag_all_torrents()
        for h in hs:
            hh = str(h or "").strip().lower()
            if not hh:
                continue
            rec = store.get(hh) or {}
            if str(rec.get("taken_by") or "") not in ("", tid):
                continue  # 被别人占着，不抢
            live = snap.get(hh)
            cur = [str(x).strip() for x in (getattr(live, "tags", None) or [])] if live is not None else []
            _i_site, _i_sub = identity_of(cur)
            sub = str(rec.get("sub") or "") or _i_sub \
                or (SUB_RESOURCE if is_library_asset(rec) else SUB_PLAIN)
            site = str(rec.get("site") or "") or _i_site or self._torrent_site_name(cur)
            target = tag_for(site, STATE_SILENT, sub)
            new_tags = retag(cur, site=site, state=STATE_SILENT, sub=sub) if cur else [target]
            if cur and sorted(new_tags) == sorted(cur):
                done = True  # 标签已就位：只账本销账，不再打 qB
            else:
                try:
                    done = fn(hh, new_tags) if callable(fn) else downloader.set_torrent_tags(hh, new_tags)
                except Exception:  # noqa: BLE001
                    done = False
            if done:
                try:
                    store.release(hh, task_id=tid)
                except Exception as _rerr:  # noqa: BLE001
                    self._log(f"标签账本释放失败 {hh[:8]}:{_rerr}", "warning")
                n += 1
                # ★ 13.0.2 入池即判（Master 01:30「没下完的新进入静默池的那一刻就应该被删除」）：
                #   退回静默=入池；没下完的直接删（身份保护/欠 H&R/手动/同数据副本 会放行）
                try:
                    self._silent_drop_incomplete_now(hh, t=live, reason="入池即删·任务退下未下完")
                except Exception as _derr:  # noqa: BLE001
                    self._log(f"入池即判失败 {hh[:8]}:{_derr}", "warning")
        if n and reason:
            self._dbg(f"标签模型:任务「{getattr(task, 'name', '')}」退下 {n} 个（{reason}）")
        return n

    def _music_assign(self, hashes: Any, *, site: str = "", sub: str = "",
                      reason: str = "") -> int:
        """★ 19.10.11：薄委托 → ``common.duty_assign(kind="music")``。

        音乐/点播是**同一条流水线**（搜→下→挂职务→入库），只差媒体 type ——
        挂职务的唯一实现已收归 ``common.duty_assign``，差异全在 ``common.MEDIA_KINDS``。
        本方法名保留（调用点与测试不动），仅作 ``kind="music"`` 的别名。
        """
        return duty_assign(self, hashes, kind="music",
                           task_id=MUSIC_TASK_ID, task_name=MUSIC_TASK_NAME,
                           site=site, sub=sub, reason=reason)

    def _music_assign_pending(self, *, apply: bool = True, limit: int = 0) -> Dict[str, Any]:
        """★ 19.9.0：音乐在途**补挂**（防漏）—— qB 里进度<1 的音乐种、账本还不是「音乐」→ 补挂。

        加种那一刻的 ``_music_assign`` 可能撞「qB 还没登记新种」的竞态（同点播 15.8.6），
        这一轮按 qB 真值补齐；与 ``_music_ledger_release``（只在**下完**时摘）判据互补，
        不会互打：本方法只碰 ``progress<0.999``，那边只碰 ``progress>=0.999``。
        """
        rep: Dict[str, Any] = {"ok": True, "applied": bool(apply), "candidates": 0,
                               "assigned": 0, "failed": 0, "samples": []}
        try:
            store = self._tag_state()
            snap = self._tag_all_torrents()
        except Exception as err:  # noqa: BLE001
            return {**rep, "ok": False, "error": str(err)}
        cap = int(limit or 0)
        pend: List[str] = []
        for h, t in (snap or {}).items():
            hh = str(h or "").strip().lower()
            if not is_music_line(t):
                continue
            try:
                if float(getattr(t, "progress", 0) or 0) >= 0.999:
                    continue
            except Exception:  # noqa: BLE001
                continue
            rec = (store.items() or {}).get(hh) or {}
            # 19.9.3：只补挂还在下载的；下完的交给 settle 整理入库，
            # 这里再补挂会让「已完成」那行的职务标签来回跳。
            try:
                if float(getattr(t, "progress", 0) or 0) >= 0.999:
                    continue
            except Exception:  # noqa: BLE001
                pass
            if str(rec.get("taken_by") or "") == MUSIC_TASK_ID:
                continue
            if str(rec.get("state") or "") in (STATE_BRUSH, STATE_BONUS, STATE_HR,
                                               STATE_KEEP, STATE_ONDEMAND, STATE_RSS):
                continue  # 在别的任务/职务上，不抢
            rep["candidates"] = int(rep["candidates"]) + 1
            if len(rep["samples"]) < 10:
                rep["samples"].append({"hash": hh[:12], "site": str(rec.get("site") or "")})
            if cap and len(pend) >= cap:
                continue
            pend.append(hh)
        if not apply or not pend:
            return rep
        try:
            # 不传 sub：按账本/标签的既有身份挂（补挂不该改身份轴）
            n = self._music_assign(pend, reason="补挂")
            rep["assigned"] = int(n or 0)
            rep["failed"] = max(0, len(pend) - int(n or 0))
        except Exception as err:  # noqa: BLE001
            rep["failed"] = len(pend)
            rep["error"] = str(err)
        return rep

    def _music_ledger_release(self, *, apply: bool = False, limit: int = 0) -> Dict[str, Any]:
        """★ 15.8.11：把账本里还当「魔力/刷流」的音乐种**归还静默池**（幂等；默认干跑）。

        与 ``MusicGrabMixin._music_untag_duty`` 配套：那一半只摘 qB 上的职务标签，这一半
        负责**账本销账**。判定真值源 = 种子账本（不是 qB 标签），所以「标签早被摘掉、账本
        task_id 却还占着任务」的种也能收敛 —— 这正是现场那一格：
          * ``mf_seed.task_id`` 仍指向旧任务 → 账本判「在岗（魔力）」；
          * qB 上只剩 ``魔流-<站>-静默-<子桶>`` → 审计把它算进 ``tag_only``
            （「打了静默标签但账本不认为它静默」）→ Master 看到「静默池里 CARPT 3 个种
            没被任务纳管」；
          * 而静默托管第 ⑫ 步 ``_tag_ledger_reconcile`` 又按账本把职务标签补回去，
            与音乐线摘标签 worker **每小时互打互删**（2026-10-09 live：每轮各 7 个，
            CARPT 3 + 馒头 4）。
        只认「魔力/刷流」职务：保种（``__hr_host__``）/点播不算 —— 音乐也要走 H&R。
        """
        rep: Dict[str, Any] = {"ok": True, "applied": bool(apply), "candidates": 0,
                               "released": 0, "failed": 0, "samples": []}
        try:
            store = self._tag_state()
            snap = self._tag_all_torrents()
        except Exception as err:  # noqa: BLE001
            return {**rep, "ok": False, "error": str(err)}
        cap = int(limit or 0)
        for h, rec in list((store.items() or {}).items()):
            rec = rec or {}
            # ★ 19.9.0：音乐在途（state=音乐）也要能归还 —— 但**只在下完之后**；
            #   下载中必须保持职务，否则账本先回静默、qB 职务标签还在 → 十分钟互打。
            _st = str(rec.get("state") or "")
            if _st not in (STATE_BRUSH, STATE_BONUS, STATE_MUSIC):
                continue
            hh = str(h or "").strip().lower()
            live = snap.get(hh)
            if live is None or not is_music_line(live):
                continue
            if _st == STATE_MUSIC:
                try:
                    _prog = float(getattr(live, "progress", 0) or 0)
                except Exception:  # noqa: BLE001
                    _prog = 0.0
                if _prog < 0.999:
                    continue
            owner = str(rec.get("taken_by") or "").strip()
            rep["candidates"] = int(rep["candidates"]) + 1
            if cap and int(rep["candidates"]) > cap:
                continue
            if len(rep["samples"]) < 10:
                rep["samples"].append({"hash": hh[:12], "owner": owner,
                                       "site": str(rec.get("site") or "")})
            if not apply:
                continue
            try:
                if store.release(hh, task_id=owner) is None:
                    rep["failed"] = int(rep["failed"]) + 1
                    continue
            except Exception:  # noqa: BLE001
                rep["failed"] = int(rep["failed"]) + 1
                continue
            rep["released"] = int(rep["released"]) + 1
            try:  # 任务侧也忘掉：protected_torrents / adopted_hashes 不能留
                forget = getattr(getattr(self, "_store", None), "forget_torrents", None)
                if callable(forget) and owner:
                    forget(owner, [hh])
            except Exception:  # noqa: BLE001
                pass
        return rep

    def _manual_hold(self, hashes: Any, *, apply: bool = True,
                     reason: str = "") -> Dict[str, Any]:
        """★ 19.9.1：把指定种挂到「手动保种」伪任务（职务=保种）—— 下完也继续做种。

        动机（Master 2026-10-25）：「全部 20 个挂保种」。静默池的不变量是「state=静默
        一律 pause」，而 ``__hr_host__`` 的保种由「欠 H&R」驱动、规则一不欠就
        ``_hr_host_release`` 收回（``features/hr.py:800-840``）⇒ 人工想让某批种长期做种，
        需要一个**不会被自动释放**的落点。这里用 ``__keep__``（task_id 非空 ⇒ state=保种
        ≠ 静默）：静默闸/清理闸天然跳过，``hr_host()`` 也只处理 ``taken_by=__hr_host__``，
        不会来收。解除只能走 ``_manual_release``（action=unhold）。

        只碰 qB 真值里存在的种；身份轴 ``魔流-<站>-静默-<子类>`` 原样保留，职务轴换成
        ``魔流-<站>-保种``。默认干跑（``apply=False``）。
        """
        rep: Dict[str, Any] = {"ok": True, "applied": bool(apply), "candidates": 0,
                               "held": 0, "skipped": 0, "failed": 0, "samples": []}
        hs = [hashes] if isinstance(hashes, str) else list(hashes or [])
        hs = [str(h or "").strip().lower() for h in hs if str(h or "").strip()]
        if not hs:
            return {**rep, "ok": False, "error": "缺少 hash"}
        # ★ 19.10.12：流程本体在 ``dutyops.assign``（与 H&R 保种 / 认领 / 媒体线共用）。
        #   人工点名 = 特殊岗位（poach=True, 95）→ 只在「有人占着且优先级更高」时让位；
        #   这也是唯一保留 ``require_live=True`` 的地方：人工点名的种必须真在 qB 里。
        _r = assign(self, hs, taker=KEEP_TASK_ID, state=STATE_KEEP, name=KEEP_TASK_NAME,
                    default_sub=SUB_RESOURCE, apply=apply, require_live=True,
                    resume_when="all")
        rep["candidates"] = int(_r.get("candidates") or 0)
        rep["held"] = int(_r.get("adopted") or 0)
        rep["skipped"] = int(_r.get("skipped") or 0) + int(_r.get("blocked") or 0)
        rep["failed"] = int(_r.get("failed") or 0)
        rep["samples"] = list(_r.get("samples") or [])
        if _r.get("error"):
            return {**rep, "ok": False, "error": str(_r["error"])}
        if apply and _r.get("resume"):
            # 挂上即做种：人工点名就是「别停」，逐个拉起（失败不影响纳管结果）
            #
            # ★ 19.10.41：拉起结果**必须记账**。旧写法 `_fs([hh])` 把返回值
            #   `(成功数, 错误)` 直接丢掉、异常也 `pass` —— 于是「挂上去却一直暂停」
            #   在接口上完全无痕（2026-10-30 实测 18 个手动保种的种全是 pausedUP，
            #   调 action=hold 回「挂保种 0 个」，看不出到底拉没拉起、为什么没拉起）。
            rep["resumed"] = 0
            rep["resume_failed"] = []
            try:
                _dl = self._get_downloader("qbittorrent")
            except Exception:  # noqa: BLE001
                _dl = None
            for hh in _r["resume"]:
                try:
                    _fs = getattr(_dl, "force_start_torrents", None)
                    if callable(_fs):
                        _n, _err = _fs([hh]) or (0, None)
                    else:
                        _n, _err = _dl.resume_torrents([hh]) or (0, None)
                    if int(_n or 0) > 0:
                        rep["resumed"] = int(rep["resumed"]) + 1
                    else:
                        rep["resume_failed"].append(
                            {"hash": hh[:12], "error": str(_err or "下载器未确认")})
                except Exception as e:  # noqa: BLE001
                    rep["resume_failed"].append({"hash": hh[:12], "error": str(e)})
            # 失败原因经 `rep` 一路上到 `_tag_act_hold` 的 message（前端 notify 直接可见），
            # 这里不再单独打日志 —— 本方法只有接口一个调用点，重复日志只会把「静默失败」
            # 换成「日志噪音」，观测价值由返回体承担。
        if rep["held"]:
            self._log(f"手动保种:挂 {rep['held']} 个（{reason or '接口'}）")
        return rep

    def _manual_release(self, hashes: Any, *, apply: bool = True) -> Dict[str, Any]:
        """★ 19.9.1：解除「手动保种」→ 归还静默池（职务轴摘掉、身份轴保留；默认干跑）。

        ★ 19.10.12：流程本体在 ``dutyops.release``（与 H&R 结清、认领退出共用）。
        只放 ``taken_by=__keep__`` 的种（不 ``allow_untaken``：手动保种是人工点名，
        账本没有占位的就不该被这里动）。**不在这里 pause** —— 归还静默池后由
        ``_silent_pause_gate`` 统一收敛（和原来一致）。
        """
        rep: Dict[str, Any] = {"ok": True, "applied": bool(apply), "candidates": 0,
                               "released": 0, "skipped": 0, "failed": 0, "samples": []}
        hs = [hashes] if isinstance(hashes, str) else list(hashes or [])
        hs = [str(h or "").strip().lower() for h in hs if str(h or "").strip()]
        if not hs:
            return {**rep, "ok": False, "error": "缺少 hash"}
        _r = release(self, hs, taker=KEEP_TASK_ID, apply=apply)
        if _r.get("error"):
            return {**rep, "ok": False, "error": str(_r["error"])}
        rep["candidates"] = int(_r.get("candidates") or 0)
        rep["released"] = int(_r.get("released") or 0)
        rep["skipped"] = int(_r.get("skipped") or 0)
        rep["failed"] = int(_r.get("failed") or 0)
        rep["samples"] = list(_r.get("samples") or [])
        return rep

    def _music_asset_pin(self, *, apply: bool = False, limit: int = 0) -> Dict[str, Any]:
        """★ 15.8.11 同版补丁：音乐种身份**钉成「资源」**（Master 2026-10-09 口径「跟点播一样」）。

        §15.8.0 的线口径本来就是「音乐 = 资源」（加种即 ``魔流-<站>-静默-资源``），但身份真值
        走的是**推荐/入库**那条路：⑦分拣（``库内 + 推荐过`` 才升「资源」，否则「普通」）+ ⑧超时
        归位（``静默-新`` 超 24h → ``静默-普通``）。音乐不走推荐/影视库流程 → 每颗音乐种最终都
        掉成「普通」，于是落进 ⑤普通清理 的「低效普通种」候选（2026-10-09 live：CARPT 3 +
        馒头 4 共 7 个，审计 ``class=cleanup``）。

        音乐不是「待定资源」——它加种即资源，地位同**点播结算后**的形态（``state=静默`` +
        ``sub=资源``）。所以这里把身份钉在「资源」，三处一起写，缺一不可：
          * 种子账本 ``sub=资源`` → ``is_library_asset`` 真 → ⑤普通清理「永不删」名单、
            删除闸门第 5 步「库内资产，永不删」、①池清理的身份保护（未下完也不删）；
          * qB 标签重算成 ``魔流-<站>-静默-资源``（摘掉残留的职务轴/旧子类）；
          * 资源组库记 ``identity=资源``（``asset_member_hashes`` / ⑦分拣读的那一份也跟着对）。
        只碰 ``state=静默`` 的行：职务态（点播/保种）有自己的生命周期，不抢（计入
        ``skipped_duty``）。幂等（已是「资源」的跳过）；默认干跑。

        ★ 15.8.13：**没有资源组就钉不住**——``store.put({"sub"})`` 落到 ``mf_seed`` 是空操作
        （该表没有 sub 列），真正生效的是 ``files.set_identity(gid, ...)``，而它必须有 gid
        （``group_of``）。2026-10-10 live 实证：两颗手灌音乐种**无文件特征码** → 算不出 gid →
        ``set_identity`` 被静默跳过，但 qB 标签已经被改成「资源」⇒ 出现「标签说资源、账本/
        审计说普通（``class=cleanup``）」的漂移。现在这种种**只计数 ``skipped_no_group``，不写
        标签也不写账本**，等 ``action=fp``（补特征码）+ 资源同步把它登记进组之后再钉。
        """
        rep: Dict[str, Any] = {"ok": True, "applied": bool(apply), "candidates": 0,
                               "pinned": 0, "failed": 0, "skipped_duty": 0,
                               "skipped_no_group": 0, "samples": []}
        try:
            store = self._tag_state()
            snap = self._tag_all_torrents()
        except Exception as err:  # noqa: BLE001
            return {**rep, "ok": False, "error": str(err)}
        try:
            files = self._tag_groups()
        except Exception:  # noqa: BLE001
            files = None
        cap = int(limit or 0)
        for h, rec in list((store.items() or {}).items()):
            rec = rec or {}
            hh = str(h or "").strip().lower()
            live = snap.get(hh)
            if live is None or not is_music_line(live):
                continue
            if str(rec.get("sub") or "") == SUB_RESOURCE:
                continue
            _state = str(rec.get("state") or "")
            if _state in DUTY_STATES:
                rep["skipped_duty"] = int(rep["skipped_duty"]) + 1
                continue
            if _state != STATE_SILENT:
                continue
            rep["candidates"] = int(rep["candidates"]) + 1
            if cap and int(rep["candidates"]) > cap:
                continue
            site = str(rec.get("site") or "").strip()
            dl_name = str(rec.get("downloader") or "qbittorrent")
            cur = [str(x).strip() for x in (getattr(live, "tags", None) or [])]
            if not site:
                site = self._torrent_site_name(cur, "")
            if len(rep["samples"]) < 10:
                rep["samples"].append({"hash": hh[:12], "site": site,
                                       "sub": str(rec.get("sub") or "")})
            if not apply:
                continue
            # ★ 15.8.13：钉不住就别钉 —— 无资源组时三处身份不可能一致，写标签只会制造漂移。
            try:
                _gid = str((files.group_of(hh) if files is not None else "") or "")
            except Exception:  # noqa: BLE001
                _gid = ""
            if not _gid:
                rep["skipped_no_group"] = int(rep["skipped_no_group"]) + 1
                continue
            # ★ 与 ``silent._silent_to_resource`` 同构：归「资源」时「魔流-推荐」生命周期结束
            _keep = tuple(x for x in SPECIAL_TAGS if x != "魔流-推荐")
            new_tags = (
                retag(cur, site=site, state=STATE_SILENT, sub=SUB_RESOURCE, keep=_keep)
                if cur
                else [tag_for(site, STATE_SILENT, SUB_RESOURCE)]
            )
            ok = False
            try:
                dl = self._get_downloader(dl_name)
                fn = getattr(dl, "replace_torrent_tags", None) if dl is not None else None
                ok = bool(fn(hh, new_tags)) if callable(fn) else False
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                rep["failed"] = int(rep["failed"]) + 1
                continue
            try:
                store.put(hh, {"sub": SUB_RESOURCE, "reason": "音乐线:资源身份(同点播)"})
            except Exception:  # noqa: BLE001
                pass
            try:  # 资源组库记：动的是「资源」身份，不是单个种的标签
                files.set_identity(_gid, SUB_RESOURCE, by="music")
            except Exception:  # noqa: BLE001
                pass
            rep["pinned"] = int(rep["pinned"]) + 1
        return rep

    def _tag_site_names(self) -> List[str]:
        """已知站点短名（用于解析 ``魔流-<站点>-<状态>`` 里带连字符的站点）。"""
        names: List[str] = []
        try:
            # 19.17.26：含已下线站（它名下的任务/种子仍在，标签要能解析出站名）
            for it in self._list_sites_all() or []:
                nm = str((it or {}).get("name") or "").strip()
                if nm and nm not in names:
                    names.append(nm)
        except Exception:  # noqa: BLE001
            pass
        for task in self._task_configs.values():
            nm = str(getattr(task, "site_name", "") or "").strip()
            if nm and nm not in names:
                names.append(nm)
        return names

    def _tag_sync_names(self) -> None:
        try:
            _tags_set_site_names(self._tag_site_names())
        except Exception:  # noqa: BLE001
            pass

    def _torrent_site_name(self, tags: Any, fallback: str = "") -> str:
        """从种子标签里找站点短名（qB 里通常带一个裸站点标签，如 ``财神``）。"""
        known = self._tag_site_names()
        tagset = [str(t).strip() for t in (tags or [])]
        for t in tagset:
            if t in known:
                return t
        for t in tagset:
            parsed = parse_tag(t)
            if parsed and parsed.get("site"):
                return parsed["site"]
        return str(fallback or "").strip()

    def _tag_all_torrents(self) -> Dict[str, Any]:
        """一次快照：hash -> TorrentInfo。

        ★ 复用插件级 ``_tag_snapshot``（带 TTL 缓存 + 单飞），避免批量改标签时
        每个 hash 都全量拉一次 qB（迁移 600+ 种子时曾是分钟级耗时主因）。
        """
        try:
            groups = self._tag_snapshot()
        except Exception:  # noqa: BLE001
            return {}
        out: Dict[str, Any] = {}
        for rows in (groups or {}).values():
            for t in rows or []:
                h = str(getattr(t, "hash", "") or "").lower()
                if h:
                    out[h] = t
        return out

    def _mp_source_promote(self) -> Dict[str, Any]:
        """★ MP 来源的种若被归成「普通」→ 提为「资源」。

        Master 2026-09-29 23:55：订阅里 MP 自己下的片子，不知它给打了什么标，
        这种**直接放进资源**。证据：种子带 `MOVIEPILOT`（MP 给自家添加的种打的标记）。
        """
        try:
            _dl = self._get_downloader()
            idx = _dl.get_all_torrents_index() if _dl is not None else {}
        except Exception:  # noqa: BLE001
            idx = {}
        st = self._tag_state()
        rep: Dict[str, Any] = {"ok": True, "candidates": 0, "promoted": 0, "failed": 0, "samples": []}
        for h, t in (idx or {}).items():
            hh = str(h or "").lower()
            tags = [str(x).strip() for x in (getattr(t, "tags", None) or [])]
            if "MOVIEPILOT" not in tags:
                continue
            _p = None
            for x in tags:
                _q = parse_tag(x)
                if _q and _q.get("sub") == SUB_PLAIN:
                    _p = _q
                    break
            if not _p:
                continue
            rep["candidates"] = int(rep["candidates"]) + 1
            _site = str(_p.get("site") or "")
            _new = retag(tags, site=_site, state=STATE_SILENT, sub=SUB_RESOURCE, keep_foreign=False)
            if "MOVIEPILOT" not in _new:
                _new.append("MOVIEPILOT")
            if len(rep["samples"]) < 10:
                rep["samples"].append({"hash": hh[:12], "site": _site, "old": tags, "new": _new})
            try:
                _fn = getattr(_dl, "replace_torrent_tags", None)
                if not (callable(_fn) and _fn(hh, _new)):
                    rep["failed"] = int(rep["failed"]) + 1
                    continue
            except Exception as err:  # noqa: BLE001
                rep["failed"] = int(rep["failed"]) + 1
                self._log(f"MP来源提资源失败 {hh[:12]}:{err}", "warning")
                continue
            rep["promoted"] = int(rep["promoted"]) + 1
            try:
                rec = dict(st.get(hh) or {})
                rec.update({"site": _site, "state": STATE_SILENT, "sub": SUB_RESOURCE,
                            "reason": "MP 来源(订阅/自下) → 直接资源",
                            "mp_promoted_at": time.time()})
                st.put(hh, rec)
            except Exception as err:  # noqa: BLE001
                self._dbg(f"MP来源提资源:账本写入失败 {hh[:12]}:{err}")
        return rep

    def _external_mark_round(self, *, apply: bool = False, limit: int = 0) -> Dict[str, Any]:
        """★ 11.11.1：识别「非插件加进来的种」→ 打 `魔流-外部` 预期标记（只打标，不做别的处置）。

        判定：种子上带 MP 下载器标记 `MOVIEPILOT`（= 走 MP 下载接口/订阅/手动经 MP 加进来，
        非插件 ``add_torrent`` 路径）且已被归流纳管（带魔流标签）→ 属「插件外来源、已知纳管」，
        打 `魔流-外部` 标记其来源。**只打标**：不改状态/职务/保护，不删种。
        默认干跑（apply=False）只报清单；apply=True 才改 qB 标签。
        """
        try:
            snap = self._tag_all_torrents() or {}
        except Exception:  # noqa: BLE001
            snap = {}
        targets: List[Dict[str, Any]] = []
        cap = int(limit or 0)
        for h, t in (snap or {}).items():
            hh = str(h or "").strip().lower()
            tags = [str(x).strip() for x in (getattr(t, "tags", None) or [])]
            if not is_external_candidate(tags):
                continue
            targets.append({
                "hash": hh,
                "title": str(getattr(t, "title", "") or "")[:120],
                "tags": tags,
                "new_tags": list(tags) + [EXTERNAL_TAG],
            })
            if cap and len(targets) >= cap:
                break
        marked = failed = 0
        if apply and targets:
            try:
                dl = self._get_downloader()
            except Exception:  # noqa: BLE001
                dl = None
            fn = getattr(dl, "replace_torrent_tags", None) if dl is not None else None
            for it in targets:
                try:
                    if callable(fn) and fn(it["hash"], it["new_tags"]):
                        marked += 1
                    else:
                        failed += 1
                except Exception:  # noqa: BLE001
                    failed += 1
        return {"ok": True, "dry_run": not bool(apply), "count": len(targets),
                "marked": marked, "failed": failed, "targets": targets,
                "note": "只给「MOVIEPILOT（MP 下载器）+ 已纳管」的种打 `魔流-外部` 预期标记；不做别的处置"}

    def traffic_audit(self) -> Dict[str, Any]:
        """★ 未知流量审计（Master 2026-09-30 00:01「不能有未知流量」）。

        未知 = 在下载器里、且**没有能认出来的魔流标签**的种 —— 即不由我们管控的挂种/刷流行为。
        ★ 15.8.13：判据从「有 ``魔流-`` 前缀」收紧成 ``is_managed_tag``（解析得出身份 or 已知
        标记）——否则手写脚本打的孤儿标签（如 ``魔流-手动``）会把种算成「已管控」，
        既不进未知流量名单、又挡住归流 ⇒ 永久孤儿。孤儿标签另计入 ``orphan``。
        另回报单种上传限速分布（单种不限流后应为「不限」）。
        """
        out: Dict[str, Any] = {"ok": True, "total": 0, "managed": 0, "unknown": [],
                              "uploading": 0, "unknown_uploading": 0, "upload_limit": {},
                              "orphan": 0, "orphan_samples": []}
        try:
            _dl = self._get_downloader()
        except Exception as err:  # noqa: BLE001
            out["ok"], out["error"] = False, str(err)
            return out
        if _dl is None:
            out["ok"], out["error"] = False, "下载器不可用"
            return out
        _stats = getattr(_dl, "upload_limit_stats", None)
        if callable(_stats):
            try:
                out["upload_limit"] = _stats()
            except Exception:  # noqa: BLE001
                pass
        try:
            idx = _dl.get_all_torrents_index() or {}
        except Exception as err:  # noqa: BLE001
            out["ok"], out["error"] = False, str(err)
            return out
        for h, t in idx.items():
            tags = [str(x).strip() for x in (getattr(t, "tags", None) or [])]
            hh = str(h or "").lower()
            up = float(getattr(t, "upload_speed", 0.0) or 0.0) / 1048576.0
            out["total"] = int(out["total"]) + 1
            if up > 0:
                out["uploading"] = int(out["uploading"]) + 1
            if any(is_managed_tag(x) for x in tags):
                out["managed"] = int(out["managed"]) + 1
                continue
            _orphan = [x for x in tags if is_magicflow_tag(x)]
            if _orphan:
                out["orphan"] = int(out["orphan"]) + 1
                if len(out["orphan_samples"]) < 50:
                    out["orphan_samples"].append({
                        "hash": hh[:12],
                        "name": str(getattr(t, "title", "") or "")[:60],
                        "tags": tags,
                        "up_mbps": round(up, 3),
                    })
            if up > 0:
                out["unknown_uploading"] = int(out["unknown_uploading"]) + 1
            if len(out["unknown"]) < 50:
                out["unknown"].append({
                    "hash": hh[:12],
                    "name": str(getattr(t, "title", "") or "")[:60],
                    "tags": tags,
                    "up_mbps": round(up, 3),
                    "state": str(getattr(t, "state", "") or ""),
                })
        return out

    def _tag_hygiene_round(self, *, force: bool = False, ttl: float = 0.0) -> Dict[str, Any]:
        """★ 标签主权巡检（Master 2026-09-29 23:41 / 23:55）。

        一轮做完三件事（幂等、可重复跑）：
          1. **摘其他标签**：别的插件/人私下挂的种、历史遗留标签 → 只留 `魔流-*`
             （+ MP 自己的 `MOVIEPILOT`），带 `已整理/辅种` 的**先记账本**再摘。
          2. **归流**：没魔流标签 / 没站点的种 → 按推荐标准归入 `魔流-<站>-静默-<资源|普通>`
             （MP 来源直接进资源）。
          3. **提资源**：已带魔流标签但被归成「普通」的 MP 来源种 → 提为「资源」。

        频控：默认 900s 一次（Check 每轮都调，靠这里节流）。
        """
        now = time.time()
        _ttl = float(ttl or getattr(self, "_tag_hygiene_ttl", 0) or 300.0)
        _last = float(getattr(self, "_tag_hygiene_last", 0) or 0)
        if not force and (now - _last) < _ttl:
            return {"ok": True, "skipped": True, "age": round(now - _last, 1)}
        self._tag_hygiene_last = now
        out: Dict[str, Any] = {"ok": True, "cleaned": 0, "adopted": 0, "promoted": 0,
                              "assets": 0, "failed": 0, "unknown_uploading": 0, "orphan": 0}
        try:  # ⓿ 未知流量审计（没有能认出来的魔流标签的种 = 不由我们管控的行为）
            _ta = self.traffic_audit()
            out["total"] = int(_ta.get("total") or 0)
            out["managed"] = int(_ta.get("managed") or 0)
            out["unknown"] = int(len(_ta.get("unknown") or []))
            out["unknown_uploading"] = int(_ta.get("unknown_uploading") or 0)
            out["orphan"] = int(_ta.get("orphan") or 0)
            _warns = []
            if out["unknown_uploading"]:
                _warns.append(f"⚠️ 发现 {out['unknown_uploading']} 个「未知流量」种"
                              f"（无魔流标签且在上传）→ 立即归流")
            if out["orphan"]:
                _warns.append(f"⚠️ 发现 {out['orphan']} 个「孤儿魔流标签」种"
                              f"（前缀是魔流但认不出身份/非已知标记，未算已管控）→ 归流会接管重贴")
            if _warns:
                self._log("标签巡检:" + " · ".join(_warns), "warning")
        except Exception as err:  # noqa: BLE001
            self._dbg(f"标签巡检:未知流量审计异常: {err}")
        try:  # ① 摘其他标签
            cp = self._tag_clean_plan(limit=0)
            if cp.get("total"):
                r = self._tag_clean_apply(cp.get("plan") or [], limit=0)
                out["cleaned"] = int(r.get("cleaned") or 0)
                out["assets"] = int(r.get("asset_adopted") or 0)
                out["failed"] = int(out["failed"]) + int(r.get("failed") or 0)
        except Exception as err:  # noqa: BLE001
            self._log(f"魔流:标签巡检(清理)异常: {err}", "warning")
        try:  # ② 归流（新出现的种一律进管控）
            mp = self._magicize_plan(limit=0)
            if mp.get("total"):
                r2 = self._magicize_apply(mp.get("plan") or [], limit=0)
                out["adopted"] = int(r2.get("magicized") or 0)
                out["failed"] = int(out["failed"]) + int(r2.get("failed") or 0)
        except Exception as err:  # noqa: BLE001
            self._log(f"魔流:标签巡检(归流)异常: {err}", "warning")
        try:  # ③ MP 来源提「资源」
            pr = self._mp_source_promote()
            out["promoted"] = int(pr.get("promoted") or 0)
            out["failed"] = int(out["failed"]) + int(pr.get("failed") or 0)
        except Exception as err:  # noqa: BLE001
            self._log(f"魔流:标签巡检(提资源)异常: {err}", "warning")
        if out["cleaned"] or out["adopted"] or out["promoted"] or out["unknown_uploading"]:
            self._log(f"魔流:标签巡检 → 摘其他标签 {out['cleaned']} · 新纳管 {out['adopted']}"
                      f" · MP 来源提资源 {out['promoted']} · 未知流量 {out['unknown_uploading']}"
                      f"（失败 {out['failed']}）")
        return out

    def _tag_clean_plan(self, *, limit: int = 0) -> Dict[str, Any]:
        """算「摘掉所有非魔流标签」的清单（★ 标签主权）。

        Master 2026-09-29 23:41「减少其他 tag，确保所有种子的行为都在我们管控下」。
        规则：
          - 保留所有 ``魔流-*`` 标签
          - 保留 ``KEEP_FOREIGN_TAGS``（MP 自己的标记，属我方系统）
          - 其余一律摘（``已整理``/``辅种``/裸站点名/``刷流-x``/``魔力-x``/``静默-x``/其它插件塞的）
          - **先记账本再摘**：带 ``已整理/辅种`` 的种先写魔流账本 ``asset=True``，
            否则摘完就丢了库内身份（保护靠账本，不再靠 MP 标签）
        """
        snap = self._tag_all_torrents()
        try:  # 标签快照不含无标签种 → 合并全量索引（★ 实时优先：新鲜数据覆盖缓存快照）
            _dl0 = self._get_downloader()
            _allidx = _dl0.get_all_torrents_index() if _dl0 is not None else {}
            if _allidx:
                snap = {**snap, **_allidx}
        except Exception:  # noqa: BLE001
            pass
        try:
            ledger = dict(self._tag_state().items() or {})
        except Exception:  # noqa: BLE001
            ledger = {}
        cap = int(limit or 0)
        items: List[Dict[str, Any]] = []
        assets = 0
        for h, t in (snap or {}).items():
            hh = str(h or "").strip().lower()
            tags = [str(x).strip() for x in (getattr(t, "tags", None) or [])]
            foreign = [x for x in tags if x and (not is_magicflow_tag(x)) and x not in KEEP_FOREIGN_TAGS]
            _ws = [x for x in tags if x and x != x.strip()]   # ★ 带前后空白的标签（写坏的名字）→ 重写到干净名
            if not foreign and not _ws:
                continue
            # ★ 12.0.0 口径：库内资产 = 带 MP 资产标签（即将被摘）**或**账本已认（in_library/身份「资源」）。
            _asset_rec = ledger.get(hh) or {}
            _is_asset = (any(str(x).strip() in ASSET_TAGS for x in foreign)
                         or is_library_asset(_asset_rec))
            if _is_asset:
                assets += 1
            if cap and len(items) >= cap:
                continue
            _drop = foreign + [x for x in _ws if x not in foreign]
            items.append({
                "hash": hh, "remove": _drop,
                "tags": tags,
                "new_tags": [x for x in tags if x not in _drop] + [x.strip() for x in _ws if x.strip()],
                "asset": _is_asset, "in_ledger": hh in ledger,
            })
        return {
            "ok": True, "scanned": len(snap or {}), "total": len(items), "assets": assets,
            "moved": sum(1 for i in items if i["in_ledger"]),
            "samples": [{k: i.get(k) for k in ("hash", "remove", "new_tags")} for i in items[:20]],
            "plan": items,
        }

    def _tag_clean_apply(self, plan: Any, *, limit: int = 0) -> Dict[str, Any]:
        """执行标签清理：先记账本（资产）→ 再写回只留魔流标签。"""
        st = self._tag_state()
        rep: Dict[str, Any] = {"ok": True, "cleaned": 0, "failed": 0, "asset_adopted": 0, "skipped": 0}
        cap = int(limit or 0)
        _dl_cache: Dict[str, Any] = {}
        for it in (plan or []):
            hh = str(it.get("hash") or "").strip().lower()
            if not hh:
                continue
            if cap and int(rep["cleaned"]) >= cap:
                rep["skipped"] = int(rep["skipped"]) + 1
                continue
            if it.get("asset"):  # ★ 先保身份：记进魔流账本
                try:
                    st.set_asset(hh, sub=SUB_RESOURCE)
                    rep["asset_adopted"] = int(rep["asset_adopted"]) + 1
                except Exception:  # noqa: BLE001
                    pass
            try:
                _dn = str((st.get(hh) or {}).get("downloader") or "qbittorrent")
                _dl = _dl_cache.get(_dn)
                if _dn not in _dl_cache:
                    _dl = _dl_cache[_dn] = self._get_downloader(_dn)
                _fn = getattr(_dl, "replace_torrent_tags", None) if _dl is not None else None
                if callable(_fn) and _fn(hh, list(it.get("new_tags") or [])):
                    rep["cleaned"] = int(rep["cleaned"]) + 1
                else:
                    rep["failed"] = int(rep["failed"]) + 1
            except Exception as err:  # noqa: BLE001
                rep["failed"] = int(rep["failed"]) + 1
                self._log(f"标签清理失败 {hh[:12]}:{err}", "warning")
        return rep

    def _magicize_site(self, torrent: Any, tags: Any, title: Any = "", hash_string: str = "") -> Tuple[str, str]:
        """站点判定：标签/标题后缀 → 老式 ``刷流-x/魔力-x/静默-x`` 标签 → 种子 tracker 域名。"""
        site, dom = self._guess_site_of_torrent(tags, title)
        if site:
            return site, dom
        # ② 老式带前缀标签（``刷流-咖啡`` 这类）
        try:
            known = self._tag_site_names() or []
        except Exception:  # noqa: BLE001
            known = []
        for x in [str(t).strip() for t in (tags or [])]:
            for pfx in ("刷流-", "魔力-", "静默-"):
                if x.startswith(pfx):
                    cand = x[len(pfx):].strip()
                    if cand and cand in known:
                        try:
                            return cand, str(self._site_domain_by_name(cand) or "")
                        except Exception:  # noqa: BLE001
                            return cand, ""
        trk = str(getattr(torrent, "tracker", "") or "") if torrent is not None else ""
        host = ""
        try:
            from urllib.parse import urlparse
            host = str(urlparse(trk).hostname or "").lower()
        except Exception:  # noqa: BLE001
            host = ""
        if not host:
            _m = re.search(r"([a-z0-9.-]+\.[a-z]{2,})", trk.lower()) if trk else None
            host = _m.group(1) if _m else ""
        if not host and hash_string:  # ③ 逐 hash 兜底（qB tracker 字段常为空）
            try:
                host = str(self._get_downloader().tracker_domain(hash_string) or "")
            except Exception:  # noqa: BLE001
                host = ""
        if host:
            try:
                # 19.17.26：含已下线站（tracker 反查站名不能因为下线就认不出）
                for it in self._list_sites_all() or []:
                    d = str((it or {}).get("domain") or "").lower().strip()
                    nm = str((it or {}).get("name") or "")
                    if d and nm and (d.split(":")[0] in host or host in d):
                        return nm, d
            except Exception:  # noqa: BLE001
                pass
        # ④ 实在认不出来：用 tracker 域名当站点名（比空好，且不丢信息）
        return (host, host) if host else ("", "")

    def _magicize_scope(self, snap: Dict[str, Any], *, site_filter: str = "") -> Dict[str, List[str]]:
        """圈出「非魔流」种：一个**能认出来的**魔流标签都没有；按资源组归桶。

        另含「無站点名的老魔流静默标签」（如 ``魔流-静默-普通``）—— 靠 tracker 补齐站点。
        ★ 15.8.13：判据 = ``needs_magicize``（不是「有没有 ``魔流-`` 前缀」）——
        孤儿标签（``魔流-手动`` 这种解析不出身份、也不在标记表里的）不再占闸门，归流会接管并重贴。
        """
        try:
            files = self._tag_groups()
        except Exception:  # noqa: BLE001
            files = None
        _site_filter = str(site_filter or "").strip()
        buckets: Dict[str, List[str]] = {}
        for h, t in (snap or {}).items():
            hh = str(h or "").strip().lower()
            tags = [str(x).strip() for x in (getattr(t, "tags", None) or [])]
            # ★ 15.8.13：判据收紧成 needs_magicize（只认**能认出来的**魔流标签）。
            #   孤儿标签（如手写脚本打的 `魔流-手动`）不再挡闸门 —— 否则它既进不了账本，
            #   又被 traffic_audit 算成「已管控」⇒ 永久孤儿（2026-10-10 实证）。
            if not needs_magicize(tags):
                continue  # 已是魔流（站点已定 / 职务 / 已知标记），不动
            if _site_filter:
                _site, _dom = self._magicize_site(t, tags, getattr(t, "title", None) or getattr(t, "name", ""), hh)
                if _site != _site_filter:
                    continue
            gid = ""
            if files is not None:
                try:
                    gid = files.group_of(hh)
                except Exception:  # noqa: BLE001
                    gid = ""
            buckets.setdefault(str(gid) or ("h:" + hh), []).append(hh)
        return buckets

    def _magicize_plan(self, *, limit: int = 0, budget: float = 900.0, site_filter: str = "") -> Dict[str, Any]:
        """算出「非魔流种 → 魔流标签」的魔流化计划（不落盘）。

        判定标准（与静默池分拣/资源复核同一套）：
          - 识别到 + 够格（评分>门槛 或 榜单/订阅）→ ``静默-资源``
          - 识别到 + 有评分 + 不够格 → ``静默-普通``
          - 识别不到 / 无评分（没数据 ≠ 差）→ ``静默-普通``（记录原因，不计入「不够格」）
        同资源（文件组）内已有魔流成员 → 直接沿用该成员的判定（不重复评估）。
        """
        self._tag_sync_names()
        cfg = getattr(self, "_recommend_cfg", {}) or {}
        snap = self._tag_all_torrents()
        # ★ 标签快照**不含无标签种子**（qB 按 tag 分组时丢弃）—— 魔流化要盖全量，
        #   所以合并一次「全部种子索引」（全量拉取，仅在魔流化这种批量场景用）。
        #   ★ 实时优先：新鲜数据覆盖可能过期的标签快照（否则同一批会反复重做）。
        try:
            _dl0 = self._get_downloader()
            _allidx = _dl0.get_all_torrents_index() if _dl0 is not None else {}
            if _allidx:
                snap = {**snap, **_allidx}
        except Exception:  # noqa: BLE001
            pass
        try:
            engine = self._get_recommend_engine()
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "reason": f"推荐引擎不可用:{err}", "plan": [], "total": 0}
        try:  # 豆瓣预算（防风控）
            engine.begin_round(int(cfg.get("douban_max_per_run") or 0))
        except Exception:  # noqa: BLE001
            pass
        buckets = self._magicize_scope(snap, site_filter=site_filter)
        st = self._tag_state()
        plan: List[Dict[str, Any]] = []
        stats: Dict[str, Any] = {
            "ok": True, "groups": len(buckets),
            "torrents": sum(len(v) for v in buckets.values()),
            "resource": 0, "plain": 0, "recognized": 0, "unrecognized": 0,
            "unrated": 0, "asset_keep": 0, "asset_fail": 0, "reused": 0, "mp_source": 0,
            "limited": False, "sites": {}, "samples": [],
        }
        # ★ MP 自己下的（订阅/手动/别的 MP 插件经 MP 添加）→ MP 会给种子打 `MOVIEPILOT`
        #   （`app/runtime/config.py` 的 TORRENT_TAG），另用 MP 下载历史兜底。
        #   Master 2026-09-29 23:55：「订阅他自己下的电影…这种我们得直接放进资源」。
        _mp_hist: Set[str] = set()
        try:
            from app.db.oper.downloadhistory import DownloadHistoryOper  # noqa: WPS433
            _recs = DownloadHistoryOper().get_by_hashes(list(snap.keys())) or {}
            _mp_hist = {str(k).lower() for k in (_recs or {}) if k}
        except Exception as err:  # noqa: BLE001
            self._dbg(f"MP 下载历史查询失败(忽略): {err}")
        cap = int(limit or 0)
        _deadline = time.time() + float(budget or 0)
        _used = 0
        for gid, members in buckets.items():
            if budget and time.time() > _deadline:
                stats["limited"] = True
                break
            if cap and _used >= cap:
                stats["limited"] = True
                break
            _used += 1
            rep_h = members[0]
            rep_t = snap.get(rep_h)
            title = str(getattr(rep_t, "title", "") or getattr(rep_t, "name", "") or "")
            site, _dom = self._magicize_site(
                rep_t, getattr(rep_t, "tags", None), title, rep_h
            )
            # ---- 同资源已有魔流成员 → 沿用它的状态（资源级判定，不重复评估）
            sub = ""
            verdict = ""
            rating = None
            reason = ""
            try:
                _allsame = self._tag_all_torrents()
            except Exception:  # noqa: BLE001
                _allsame = snap
            if not str(gid).startswith("h:"):
                try:
                    _gs = set(str(x).lower() for x in (self._tag_groups().items().get(gid, {}) or {}).get("members", {}))
                except Exception:  # noqa: BLE001
                    _gs = set()
                for _mh in _gs:
                    _mt = _allsame.get(_mh)
                    if _mt is None:
                        continue
                    for _x in (getattr(_mt, "tags", None) or []):
                        _p = parse_tag(str(_x))
                        if _p and _p.get("sub") in (SUB_RESOURCE, SUB_PLAIN):
                            sub, verdict, reason = _p["sub"], "沿用", f"同资源 {str(_mh)[:8]}"
                            site = site or _p.get("site") or ""
                            break
                    if sub:
                        break
            # ---- 资源级评估（识别 + 评分）
            _rep_tags = [str(x).strip() for x in (getattr(rep_t, "tags", None) or [])]
            _mp_src = ("MOVIEPILOT" in _rep_tags) or (rep_h in _mp_hist)
            if not sub and _mp_src:
                # MP 来源（订阅/自己下的）→ 直接拿「资源」，不走评分（Master 2026-09-29 23:55）
                stats["mp_source"] = int(stats.get("mp_source") or 0) + 1
                sub, verdict, reason = SUB_RESOURCE, "资源", "MP 来源(订阅/自下)"
            if not sub:
                like: Dict[str, Any] = {"recognized": False}
                if title:
                    try:
                        like = engine.evaluate(title, with_poster=False)
                    except Exception:  # noqa: BLE001
                        like = {"recognized": False}
                rating = like.get("rating")
                if not like.get("recognized"):
                    stats["unrecognized"] += 1
                    sub, verdict, reason = SUB_PLAIN, "普通", "未识别"
                else:
                    stats["recognized"] += 1
                    try:
                        _rt = float(rating or 0)
                    except (TypeError, ValueError):
                        _rt = 0.0
                    if self._recommend_worth(like, cfg):
                        sub, verdict = SUB_RESOURCE, "资源"
                        reason = "评分 %.1f" % _rt + ("·在榜" if like.get("in_chart") else "") + ("·订阅" if like.get("in_subscribe") else "")
                    elif _rt <= 0:
                        stats["unrated"] += 1
                        sub, verdict, reason = SUB_PLAIN, "普通", "无评分(没数据)"
                    else:
                        sub, verdict, reason = SUB_PLAIN, "普通", "评分 %.1f 未达标" % _rt
            else:
                stats["reused"] += 1
            if not site:
                site = ""
            add = tag_for(site, STATE_SILENT, sub)
            _items: List[Dict[str, Any]] = []
            _legacy = {x for x in (site,) if x} | {
                "%s-%s" % (_p, site) for _p in ("刷流", "魔力", "静默") if site
            }
            for hh in members:
                t = snap.get(hh)
                tags = [str(x).strip() for x in (getattr(t, "tags", None) or [])] if t is not None else []
                cur = st.get(hh) or {}
                s2, _d2 = self._magicize_site(t, getattr(t, "tags", None) if t is not None else None,
                                              (getattr(t, "title", "") if t is not None else ""), hh)
                _site2 = s2 or site
                _add2 = tag_for(_site2, STATE_SILENT, sub)
                _legacy2 = {x for x in (_site2,) if x} | {
                    "%s-%s" % (_p, _site2) for _p in ("刷流", "魔力", "静默") if _site2
                }
                _keep = [x for x in tags if (not is_magicflow_tag(x)) and x not in _legacy2]
                _new = _keep + ([_add2] if _add2 not in _keep else [])
                _remove = [x for x in tags if x not in _new]
                if not _remove and _add2 in tags:
                    continue  # 已就位
                _items.append({"hash": hh, "site": _site2, "add": _add2, "remove": _remove,
                               "tags": tags, "new_tags": _new,
                               "asset": is_library_asset(cur),
                               "in_ledger": bool(cur)})
                key = "%s|%s" % (_site2 or "-", sub)
                stats["sites"][key] = int(stats["sites"].get(key) or 0) + 1
            if sub == SUB_RESOURCE:
                stats["resource"] += 1
            else:
                stats["plain"] += 1
            stats["asset_keep"] += sum(1 for x in _items if x["asset"] and sub == SUB_RESOURCE)
            stats["asset_fail"] += sum(1 for x in _items if x["asset"] and sub == SUB_PLAIN and "未达标" in str(reason or ""))
            if len(stats["samples"]) < 20:
                stats["samples"].append({"title": title[:70], "site": site or "-",
                                         "verdict": verdict or sub, "reason": reason,
                                         "rating": rating, "members": len(members)})
            plan.append({
                "group": gid, "title": title, "site": site, "sub": sub,
                "verdict": verdict or sub, "reason": reason, "rating": rating,
                "items": _items,
            })
        stats["total"] = sum(len(p["items"]) for p in plan)
        stats["plan"] = plan
        return stats

    def _magicize_apply(self, plan: Any, *, limit: int = 0) -> Dict[str, Any]:
        """执行魔流化：改标签 + 写状态账本（origin=静默，asset 沿用 MP 资产标）。"""
        downloader = self._get_downloader()
        if downloader is None or not getattr(downloader, "is_available", False):
            return {"ok": False, "error": "下载器不可用"}
        fn = getattr(downloader, "replace_torrent_tags", None)
        st = self._tag_state()
        done = failed = skipped = 0
        cap = int(limit or 0)
        _by_site: Dict[str, int] = {}
        for res in plan or []:
            sub = str(res.get("sub") or SUB_PLAIN)
            for item in (res.get("items") or []):
                if cap and done >= cap:
                    skipped += 1
                    continue
                hh = str(item.get("hash") or "").lower()
                if not hh:
                    continue
                ok = False
                try:
                    ok = bool(fn(hh, item.get("new_tags") or [])) if callable(fn) else False
                except Exception as err:  # noqa: BLE001
                    self._log(f"魔流化:打标失败 {hh[:12]}:{err}", "warning")
                    ok = False
                if not ok:
                    failed += 1
                    continue
                done += 1
                _key = str(item.get("site") or "-")
                _by_site[_key] = int(_by_site.get(_key) or 0) + 1
                rec: Dict[str, Any] = {
                    "site": item.get("site") or "",
                    "state": STATE_SILENT,
                    "sub": sub,
                    "title": str(res.get("title") or "")[:200],
                    "magicized": True,
                    "magicized_at": time.time(),
                    "reason": f"魔流化:{res.get('verdict')}({res.get('reason')})",
                }
                if res.get("rating") is not None:
                    rec["rating"] = res.get("rating")
                # 库内资产若「识别到 + 有评分 + 未达标」→ 记复核失败（与资源复核同口径）
                if bool(item.get("asset")) and str(res.get("verdict")) == "普通":
                    _rr = str(res.get("reason") or "")
                    if "未识别" not in _rr and "无评分" not in _rr and sub == SUB_PLAIN:
                        rec["asset_recheck"] = "fail"
                        rec["asset_recheck_at"] = time.time()
                elif bool(item.get("asset")):
                    rec["asset_recheck"] = "keep"
                    rec["asset_recheck_at"] = time.time()
                try:
                    st.put(hh, rec)
                except Exception as err:  # noqa: BLE001
                    self._log(f"魔流化:账本写入失败 {hh[:12]}:{err}", "warning")
        if done:
            self._log(f"魔流:{'魔流化'}完成 {done} 个种（失败 {failed}，站点 {len(_by_site)}）")
        return {"ok": True, "magicized": done, "failed": failed, "skipped": skipped,
                "by_site": _by_site}

    def get_tag_model(
        self,
        action: str = "status",
        hash: str = "",
        state: str = "",
        site: str = "",
        limit: int = 0,
        confirm: str = "",
        reason: str = "",
        tids: str = "",
        adopt_reseed: str = "",
        days: str = "",
        by: str = "",
        manual_void: str = "",
    ) -> Response:
        """标签模型：状态账本 / 文件组 / 分拣规则 / 迁移计划。

        ★ 11.12.0：``limit`` 默认 **0 = 不限**（与下游 `_xxx(limit=0)` 的 `cap=int(limit or 0)` 口径一致）。
        旧默认 20 会把「不限」暗中变成「限 20」——`hrbills_void_reuse` 等查询会**静默截断**
        （曾致 dry-run 只报 20、漏掉 226 条，误判为「漏检 bug」）。需要限额的展示动作各自
        自带兜底（如 ``list`` 用 ``limit or 20``、``resources`` 用 ``50``）。

        ★ 19.10.28：动作改成**表驱动**（`TAG_ACTIONS`：92 个别名 → 40 个 `_tag_act_*`）。
        原先是一个 443 行、37 个平铺 `if act ==` 的长链，别名散在条件里、加动作只能往后追加；
        现在别名集中一张表，表里存**函数对象**而不是名字 —— 写错名字 import 时就炸。
        各处理函数体是原分支体逐字搬运（唯一改动：参数 `limit` → `req.limit`），行为未变。
        """
        self._tag_sync_names()
        req = TagReq(
            act=str(action or "status").strip().lower(),
            hash=hash, state=state, site=site, limit=limit,
            confirm=confirm, reason=reason, tids=tids, adopt_reseed=adopt_reseed,
            days=days, by=by, manual_void=manual_void,
            store=self._tag_state(), groups=self._tag_groups(),
        )
        fn = TAG_ACTIONS.get(req.act) or TAG_ACTIONS["status"]
        return fn(self, req)

    def _tag_act_state(self, req: TagReq) -> Response:
        """单个 hash 的真相：账本行 + 实时 qB 标签 + 资源组号。"""
        h = str(req.hash or "").strip().lower()
        if not h:
            return Response(success=False, message="缺少 hash")
        live = self._tag_all_torrents().get(h)
        return Response(success=True, message="ok", data={
            "ledger": req.store.get(h),
            "tags": list(getattr(live, "tags", []) or []) if live else [],
            "group_id": req.groups.group_of(h),
        })

    def _tag_act_list(self, req: TagReq) -> Response:
        """按状态/站点列账本 hash（limit 兜底 20）。"""
        hs = req.store.hashes_by_state(state=req.state, site=req.site)
        items = req.store.items()
        return Response(success=True, message="ok", data={
            "total": len(hs),
            "items": [{ "hash": h, **{k: items[h].get(k) for k in ("site", "state", "sub", "taken_by", "origin_sub", "title", "size_gb", "in_library")}} for h in hs[:max(1, int(req.limit or 20))]],
        })

    def _tag_act_resource(self, req: TagReq) -> Response:
        """资源组：带 hash 看单组明细，不带则列资源排行（兜底 50）。"""
        if str(req.hash or "").strip():
            gid = str(req.hash).strip()
            rec = req.groups.items().get(gid) or {}
            return Response(success=True, message="ok", data={"group_id": gid, "resource": rec})
        rows = req.groups.resources(limit=int(req.limit or 0) if str(req.limit).isdigit() else 0)
        return Response(success=True, message=f"资源 {len(rows)} 个", data={
            "count": len(req.groups.items()), "multi": req.groups.stats().get("multi_site_groups", 0),
            "items": rows[: max(1, int(req.limit)) if str(req.limit).isdigit() and int(req.limit) > 0 else 50],
        })

    def _tag_act_reconcile(self, req: TagReq) -> Response:
        """标签 ↔ 账本对账：补漏行、补登无主辅种、报身份漂移。"""
        # ★ 15.2.0 标签 ↔ 账本对账（人机同源，与 /agent/tags/reconcile 同一实现）
        _ap = req.act == "reconcile_apply" or str(req.confirm or "").strip().lower() in ("1", "true", "yes", "on")
        info = self._tag_ledger_reconcile(
            apply=_ap, adopt_reseed=bool(int(req.adopt_reseed or 0)) if str(req.adopt_reseed or "").strip().isdigit()
            else str(req.adopt_reseed or "").strip().lower() in ("1", "true", "yes", "on"),
            limit=int(req.limit or 0),
        )
        return Response(
            success=True,
            message=(f"标签对账：查 {info.get('checked')} 个在岗种 → 待补 {info.get('items_total', len(info.get('items') or []))} 个"
                     + (f"（已补 {info.get('repaired')}）" if _ap else "（干跑）")
                     + (f"；无主辅种副本补登 {info.get('adopted')} 个" if info.get('adopt_items') else "")
                     + (f"；身份子桶漂移 {info.get('drift_total')} 个（只报不写）" if info.get("drift_total") else "")),
            data=info,
        )

    def _tag_act_triage(self, req: TagReq) -> Response:
        """静默池分拣：分流成推荐 / 普通（欠 H&R 的留在原地）。"""
        _ap = req.act == "triage_apply"
        info = self._silent_triage(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=True,
            message=(
                f"静默池分拣 {info.get('scanned')} 个 → 推荐 {info.get('promoted')} · "
                f"普通 {info.get('plain')}（欠H&R {info.get('waiting_hr')}）"
            ),
            data=info,
        )

    def _tag_act_purge(self, req: TagReq) -> Response:
        """清静默池里「没下完」的种。"""
        _ap = req.act == "purge_apply"
        info = self._silent_purge_incomplete(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=True,
            message=(f"静默池未下完 {info.get('pending')} 个 → 删除 {info.get('deleted')} 个"
                     + ("" if _ap else "（预演，未删）")),
            data=info,
        )

    def _tag_act_missing(self, req: TagReq) -> Response:
        """清「文件已不在」的空壳种。"""
        _ap = req.act == "missing_apply"
        info = self._missing_files_tick(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=True,
            message=(f"空壳种（文件已不在）{info.get('pending')} 个 → 删除 {info.get('deleted')} 个"
                     + ("" if _ap else "（预演，未删）")),
            data=info,
        )

    def _tag_act_hr(self, req: TagReq) -> Response:
        """H&R 统一管理：打标 / 强拉起 / 结清摘标 / 松绑。"""
        _ap = req.act == "hr_apply"
        info = self._hr_guard_tick(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=True,
            message=(f"H&R 统一管理:欠 {info.get('obligated')} 个 → 打标 {info.get('tagged')} · "
                     f"强拉起 {info.get('resumed')} · 结清摘标 {info.get('cleared')} · "
                     f"松绑 {info.get('released')}"
                     + ("" if _ap else "（预演）")),
            data=info,
        )

    def _tag_act_plain(self, req: TagReq) -> Response:
        """静默-普通 超时清理（保护期内的不动）。"""
        _ap = req.act == "plain_apply"
        info = self._silent_plain_sweep(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=True,
            message=(f"静默-普通 待清 {info.get('pending')} 个（保护 {info.get('protected')}）→ "
                     f"删除 {info.get('deleted')} 个" + ("" if _ap else "（预演）")),
            data=info,
        )

    def _tag_act_expire_downgrade(self, req: TagReq) -> Response:
        """推荐过期降级回普通。"""
        _ap = req.act == "expire_apply"
        info = self._recommend_downgrade_expired(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=True,
            message=(f"推荐过期待降级 {info.get('downgraded')} 个"
                     + ("" if _ap else "（预演）")),
            data=info,
        )

    def _tag_act_verify(self, req: TagReq) -> Response:
        """静默池辅种待校验：逐个 recheck。"""
        _ap = req.act == "verify_apply"
        info = self._silent_verify_marks(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=True,
            message=(f"静默池辅种待校验 {info.get('pending')} 个 → recheck {info.get('checked')} 个"
                     + ("" if _ap else "（预演）")),
            data=info,
        )

    def _tag_act_resume(self, req: TagReq) -> Response:
        """H&R 保挂：把欠 H&R 的种强制拉起做种。"""
        _ap = req.act == "resume_apply"
        info = self._silent_resume_tick(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=True,
            message=(f"H&R 保挂:静默 {info.get('silent')} · 欠H&R {info.get('hr_pending')}"
                     f" → 强制挂种 {info.get('resumed')} 个（非H&R {info.get('nonhr')} 不动）"
                     + ("" if _ap else "（预演）")),
            data=info,
        )

    def _tag_act_settle(self, req: TagReq) -> Response:
        """遣散停用任务名下的种，退回静默池（真写）。"""
        info = self._settle_disabled_tasks(apply=True)
        return Response(success=True, message=f"已遣散退回静默 {info.get('settled')} 个", data=info)

    def _tag_act_settle_plan(self, req: TagReq) -> Response:
        """遣散干跑：只报待遣散数量。"""
        info = self._settle_disabled_tasks(apply=False)
        return Response(success=True, message=f"待遣散 {info.get('pending')} 个", data=info)

    def _tag_act_hrhost_run(self, req: TagReq) -> Response:
        """H&R 保种职务跑一轮（迁移 / 保挂 / 释放）。"""
        info = self.hr_host()
        return Response(
            success=True,
            message=(f"H&R保种:迁移 {info.get('migrated', 0)} · 保挂 {info.get('resumed', 0)} · "
                     f"释放 {info.get('released', 0)}（保种 {info.get('assigned', 0)}）"),
            data=info,
        )

    def _tag_act_hrhost_plan(self, req: TagReq) -> Response:
        """H&R 保种干跑：只算会迁移/释放多少，零写入零贴标（上机前对数字用）。"""
        info = self.hr_host(apply=False)
        return Response(
            success=True,
            message=(f"H&R保种干跑:将迁移 {info.get('would_migrate', 0)} · "
                     f"将释放 {info.get('would_release', 0)}（当前保种 {info.get('assigned', 0)}）"),
            data=info,
        )

    def _tag_act_fp(self, req: TagReq) -> Response:
        """补录种子特征码：缺码的种批量刷一遍。"""
        _lim = int(req.limit) if str(req.limit).isdigit() else 0
        return Response(success=True, message="特征码补录完成", data=self.backfill_fingerprints(limit=_lim))

    def _tag_act_syncres(self, req: TagReq) -> Response:
        """刷新资源账本（文件组引用计数）。"""
        return Response(success=True, message="资源账本已刷新", data=self.sync_resources(apply=True))

    def _tag_act_assets_recheck(self, req: TagReq) -> Response:
        """库内资产过一遍推荐流程：达标转资源、不达标转普通。"""
        _ap = req.act in ("assets_recheck_apply", "recheck")
        info = self._assets_recheck(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=True,
            message=(f"已入库资源过推荐流程:复核 {info.get('resources')} 组 · 达标 {info.get('qualified')}"
                     f" · 不达标 {info.get('unqualified')} · 未识别 {info.get('unrecognized')}"
                     f" · 无评分(豁免) {info.get('unrated')}"
                     f" · 已转普通 {info.get('downgraded')} · 回升资源 {info.get('restored')}"
                     + ("" if _ap else "（预演，未动）")),
            data=info,
        )

    def _tag_act_hold(self, req: TagReq) -> Response:
        """手动保种 / 解除手动保种（hash 可逗号批量）。"""
        _un = req.act in ("unhold", "hold_clear")
        _hs = [x for x in re.split(r"[,|\s]+", str(req.hash or "")) if x.strip()]
        _ap = req.act in ("unhold", "hold_clear") or str(req.confirm or "").strip().lower() in (
            "1", "true", "yes", "on")
        info = self._manual_release(_hs, apply=_ap) if _un else self._manual_hold(
            _hs, apply=_ap, reason=str(req.reason or ""))
        _n = int(info.get("released") or info.get("held") or 0)
        # ★ 19.10.41：把「拉起做种」的结果一并说出来 —— 旧版只回「挂保种 0 个」（已在岗时），
        #   用户看不出这批种到底有没有在做种（实测 18 个全 pausedUP 时也是这句话）。
        _rs = ""
        if not _un and _ap:
            _ok_n = int(info.get("resumed") or 0)
            _bad = info.get("resume_failed") or []
            if _ok_n or _bad:
                _rs = f" · 拉起做种 {_ok_n} 个"
                if _bad:
                    _rs += f"（失败 {len(_bad)} 个：{_bad[0].get('error') or '—'}）"
        return Response(
            success=bool(info.get("ok")),
            message=(f"{'解除手动保种' if _un else '手动保种'}:候选 {info.get('candidates')} → "
                     f"{'归还静默' if _un else '挂保种'} {_n} 个" + _rs
                     + ("" if _ap else "（预演）")),
            data=info,
        )

    def _tag_act_hold_list(self, req: TagReq) -> Response:
        """★ 19.10.41 「手动保种」名单（只读）：账本 ``taken_by=__keep__`` + 下载器实况。

        为什么需要它：``_manual_hold`` 是 ``__keep__`` 伪任务，**不是**真任务，所以
        这批种既不在任何任务的种子池里、也不进 ``status.tasks`` —— 挂上之后就
        「界面上哪儿都看不见」，只能自己记 hash 才能解除（2026-10-30 实测存量为 18 个）。
        这里把名单与实况一次给出，供前端「手动保种」列表用。

        排序按**异常优先**：不在下载器（幽灵行）→ 没在做种（暂停/未完成）→ 正常做种；
        同组内体积降序。这样打开列表第一屏就是「该处理的」。

        只读，不写账本、不动标签（写入口仍是 ``action=hold`` / ``action=unhold``）。
        """
        try:
            _lim = int(str(req.limit or "").strip())
        except (TypeError, ValueError):
            _lim = 0
        try:
            led = dict(self._tag_state().items() or {})
        except Exception:  # noqa: BLE001
            led = {}
        try:
            snap = self._tag_all_torrents() or {}
        except Exception:  # noqa: BLE001
            snap = {}
        _up = ("uploading", "forcedup", "stalledup", "queuedup", "checkingup")
        rows: List[Dict[str, Any]] = []
        for h, rec in led.items():
            if str((rec or {}).get("taken_by") or "").strip() != KEEP_TASK_ID:
                continue
            live = snap.get(h)
            _state = str(getattr(live, "state", "") or "")
            _prog = float(getattr(live, "progress", 0) or 0) if live is not None else 0.0
            rows.append({
                "hash": h,
                "site": str((rec or {}).get("site") or "") or self._torrent_site_name(getattr(live, "tags", None)),
                "title": str(getattr(live, "title", "") or ""),
                "size_gb": round(float(getattr(live, "size_gb", 0) or (rec or {}).get("size_gb") or 0), 3),
                "sub": str((rec or {}).get("sub") or ""),
                "state": _state,
                "progress": round(_prog, 4),
                "in_qb": live is not None,
                # 「在做种」= 在下载器 + 下完了 + 态在上传侧；stalledUP 也算（有人在连，只是暂没流量）
                "seeding": bool(live is not None and _prog >= 0.999 and _state.lower() in _up),
                "in_library": bool((rec or {}).get("in_library")),
            })
        rows.sort(key=lambda r: (0 if not r["in_qb"] else (1 if not r["seeding"] else 2), -r["size_gb"]))
        _n_bad = sum(1 for r in rows if not r["seeding"])
        return Response(
            success=True,
            message=f"手动保种 {len(rows)} 个（未在做种 {_n_bad} 个）",
            data={"total": len(rows), "not_seeding": _n_bad,
                  "items": rows[:_lim] if _lim > 0 else rows},
        )

    def _tag_act_hold_candidates(self, req: TagReq) -> Response:
        """★ 19.10.42 「手动保种」候选池（只读）：**静默池里所有能挂保种的种**。

        为什么需要它：``hold_list`` 只答「已经挂了哪些」（2026-10-30 存量 18 个），
        而 Master 要的是「从整个静默池里挑」（原话：「才是18个，我要所有静默池里的都能选」）。
        静默池 1000+ 个种此前没有任何勾选入口 —— 挂保种只能去种子池一页页翻。

        口径**不新造**：直接复用 ``_rv_silent_data``（``/silent/pool`` 同一条真值源），
        只把每行裁到选择器需要的字段（全量 1000+ 行原样返回是 700KB+，裁完约 200KB）。

        三条排除：
          ① 已挂在 ``__keep__`` 名下的 —— 它们已不在静默池，重复返回会让「全选」再挂一遍；
          ② 不在下载器的幽灵行 —— ``assign(require_live=True)`` 会静默跳过，选它等于白选；
          ③ 其它职务在岗的不会出现在静默池视图里，无需在此过滤。

        只读：不写账本、不动标签（写入口仍是 ``action=hold``）。
        """
        try:
            data = self._rv_silent_data(0, 0)      # limit=0 → 全部；records=0 → 不带操作记录
        except Exception as e:  # noqa: BLE001
            return Response(success=False, message=f"读取静默池失败: {e}", data={})
        try:
            led = dict(self._tag_state().items() or {})
        except Exception:  # noqa: BLE001
            led = {}
        rows: List[Dict[str, Any]] = []
        _ghost = 0
        for it in data.get("items") or []:
            h = str((it or {}).get("hash") or "").strip().lower()
            if not h:
                continue
            if str((led.get(h) or {}).get("taken_by") or "").strip() == KEEP_TASK_ID:
                continue
            if not it.get("in_qb"):
                _ghost += 1
                continue
            _hr = it.get("hr")
            rows.append({
                "hash": h,
                "site": str(it.get("site") or ""),
                "site_name": str(it.get("site_name") or ""),
                "title": str(it.get("title") or ""),
                "size_gb": round(float(it.get("size_gb") or 0), 3),
                "sub": str(it.get("sub") or ""),
                "state": str(it.get("state") or ""),
                "progress": round(float(it.get("progress") or 0), 4),
                # 「欠 H&R」是选它的最强理由 —— 原样带出来供前端排序/筛选
                "owed_hr": bool((_hr or {}).get("owed_hr")) if isinstance(_hr, dict) else bool(_hr),
                "save_path": str(it.get("save_path") or ""),
                "in_library": bool(it.get("in_library")),
            })
        # 按站点归堆、组内体积降序：同一站/同一目录的种在列表里挨着，挑起来顺手
        rows.sort(key=lambda r: (r["site"], -r["size_gb"]))
        _gb = round(sum(r["size_gb"] for r in rows), 2)
        _n_hr = sum(1 for r in rows if r["owed_hr"])
        return Response(
            success=True,
            message=(f"静默池候选 {len(rows)} 个（欠 H&R {_n_hr} 个 · 共 {_gb} GB）"
                     + (f" · 跳过不在下载器 {_ghost} 个" if _ghost else "")),
            data={"total": len(rows), "size_gb": _gb, "owed_hr": _n_hr,
                  "skipped_ghost": _ghost,
                  "sites": sorted({r["site"] for r in rows if r["site"]}),
                  "items": rows},
        )

    def _tag_act_adopt_orphans(self, req: TagReq) -> Response:
        """灾备：用 qB 上的魔流标签把账本补回来（默认干跑）。"""
        # ★ 19.8.0 灾备恢复：账本被清/迁移后，用 qB 上的「魔流-<站>-静默-*」标签把账本补回来
        #   （补行 → 补特征码 → sync_resources 建资源 → 身份回写资源）。默认干跑。
        _confirm = str(req.confirm or "").strip().lower() in ("1", "true", "yes", "on")
        info = self.adopt_tag_only_seeds(apply=_confirm,
                                         limit=int(req.limit or 0) if str(req.limit or 0).strip().isdigit() else 0)
        if _confirm:
            _msg = (f"孤儿种纳管：候选 {info.get('candidates')} · 已补行 {info.get('adopted')}"
                    f" · 特征码 {info.get('fp_ok')}（缺 {info.get('fp_fail')}）"
                    f" · 身份 资源 {info.get('identity_resource')} / 普通 {info.get('identity_plain')}"
                    f" / 新 {info.get('identity_new')} · 无资源组 {info.get('no_group')}")
        else:
            _msg = (f"孤儿种预演：候选 {info.get('candidates')}（在岗跳过 {info.get('skipped_duty')}）"
                    f"（干跑；加 confirm=1 才写账本）")
        return Response(success=not info.get("errors"), message=_msg, data=info)

    def _tag_act_asset_untag(self, req: TagReq) -> Response:
        """摘「假已整理/假辅种」标记，已在库里的留着。"""
        _ap = req.act == "asset_untag_apply"
        info = self._asset_untag(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=True,
            message=(f"假「已整理/辅种」:带标 {info.get('scanned')} · 已在库(留) {info.get('kept_inlib')}"
                     f" · 待摘 {info.get('fake')} · 已摘 {info.get('removed')}"
                     + ("" if _ap else "（预演，未动 qB）")),
            data=info,
        )

    def _tag_act_asset(self, req: TagReq) -> Response:
        """同步库内资产标记（qB 标签 ↔ 账本对齐）。"""
        info = self.sync_tag_assets(apply=True)
        return Response(success=True, message=f"库内资产 {info.get('asset')} 个（更新 {info.get('changed')}）", data=info)

    def _tag_act_expire(self, req: TagReq) -> Response:
        """静默-新 超时归普通。"""
        moved = req.store.expire_new(timeout=float(self._tags_cfg.get("new_timeout") or TAG_NEW_TIMEOUT))
        return Response(success=True, message=f"静默-新超时归普通 {len(moved)} 个", data={"moved": moved})

    def _tag_act_magicize(self, req: TagReq) -> Response:
        """魔流化：外部种按资源分组改标（预演 / 写入）。"""
        _ap = req.act == "magicize_apply"
        info = self._magicize_plan(limit=req.limit, site_filter=req.site)
        if not info.get("ok"):
            return Response(success=False, message=str(info.get("reason") or "魔流化预演失败"), data=info)
        if not _ap:
            return Response(
                success=True,
                message=(f"魔流化预演：非魔流 {info['torrents']} 个种 / {info['groups']} 个资源"
                         f" → 资源 {info['resource']} 组 · 普通 {info['plain']} 组"
                         f"（未识别 {info['unrecognized']} · 无评分 {info['unrated']}）"),
                data={k: v for k, v in info.items() if k != "plan"},
            )
        res = self._magicize_apply(info.get("plan") or [], limit=req.limit)
        return Response(
            success=bool(res.get("ok")),
            message=(f"魔流化完成：改标 {res.get('magicized')} 个种（失败 {res.get('failed')}，跳过 {res.get('skipped')}）"
                     + (f" / 计划 {info['total']} 个" if info.get("total") else "")),
            data={"plan_summary": {k: v for k, v in info.items() if k != "plan"}, "applied": res},
        )

    def _tag_act_hygiene(self, req: TagReq) -> Response:
        """标签主权巡检：摘别人标签、纳管新种、MP 来源提资源。"""
        info = self._tag_hygiene_round(force=True)
        return Response(
            success=bool(info.get("ok")),
            message=(f"标签主权巡检：摘其他标签 {info.get('cleaned')} · 新纳管 {info.get('adopted')}"
                     f" · MP 来源提资源 {info.get('promoted')}（失败 {info.get('failed')}）"),
            data=info,
        )

    def _tag_act_external_mark(self, req: TagReq) -> Response:
        """给「非插件加进来的种」打 `魔流-外部` 预期标记。"""
        # ★ 11.11.1：识别「非插件加进来的种」（MP 下载器 `MOVIEPILOT` + 已纳管）→ 打 `魔流-外部` 预期标记。
        #   只打标，不做别的处置；默认干跑，apply 才写 qB 标签。
        _ap = req.act == "external_mark_apply"
        info = self._external_mark_round(apply=_ap, limit=int(req.limit or 0))
        return Response(
            success=bool(info.get("ok")),
            message=(f"外部来源标记：识别 {info.get('count')} 个「非插件加进来的种」"
                     f" → 打标 {info.get('marked')} 个（失败 {info.get('failed')}）"
                     + ("" if _ap else "（干跑，未改 qB；加 action=external_mark_apply 才打标）")),
            data=info,
        )

    def _tag_act_clean(self, req: TagReq) -> Response:
        """清理种上的「其他标签」（预演 / 写入）。"""
        _ap = req.act == "clean_apply"
        info = self._tag_clean_plan(limit=int(req.limit or 0))
        if not _ap:
            return Response(
                success=True,
                message=(f"标签清理预演：待摘 {info['total']} 个种的「其他标签」"
                         f"（其中库内资产 {info['assets']} 个，会先记账本再摘）"),
                data={k: v for k, v in info.items() if k != "plan"},
            )
        res = self._tag_clean_apply(info.get("plan") or [], limit=int(req.limit or 0))
        return Response(
            success=bool(res.get("ok")),
            message=(f"标签清理完成：清 {res.get('cleaned')} 个种（失败 {res.get('failed')}"
                     f"，记入库内账本 {res.get('asset_adopted')}）"),
            data={"plan_summary": {k: v for k, v in info.items() if k != "plan"}, "applied": res},
        )

    def _tag_act_music_untag(self, req: TagReq) -> Response:
        """音乐线：摘职务标签 + 退账本占用 + 钉资源身份。"""
        # ★ 15.8.0 音乐线：摘掉音乐种上的「魔力/刷流」职务标签（默认干跑；apply 才写 qB）。
        _ap = req.act == "music_untag_apply"
        info = self._music_untag_duty(apply=_ap, limit=int(req.limit or 0))
        # ★ 15.8.11：账本那一半一起做（只看账本 → 「标签早摘了、账本还占着」也能收敛）
        _led = self._music_ledger_release(apply=_ap, limit=int(req.limit or 0))
        # ★ 15.8.11 同版补丁：身份那一半也一起做（音乐=资源，同点播结算后形态；
        #   不钉的话 ⑦分拣/⑧超时归位把音乐种降成「普通」→ 落进 ⑤普通清理候选）
        _pin = self._music_asset_pin(apply=_ap, limit=int(req.limit or 0))
        info["ledger"] = _led
        info["asset"] = _pin
        _failed = (int(info.get("failed") or 0) + int(_led.get("failed") or 0)
                   + int(_pin.get("failed") or 0))
        return Response(
            success=(bool(info.get("ok")) and bool(_led.get("ok")) and bool(_pin.get("ok"))),
            message=(f"音乐线：扫音乐种 {info.get('scanned')} · 待摘职务 {info.get('candidates')}"
                     f" · 账本占用 {_led.get('candidates')}"
                     f" · 身份待归资源 {_pin.get('candidates')}"
                     + (f" · 已摘 {info.get('cleaned')}、已归还 {_led.get('released')}"
                        f"、已钉资源 {_pin.get('pinned')}（失败 {_failed}）"
                        + (f"、跳过(无资源组) {_pin.get('skipped_no_group')}"
                           if _pin.get("skipped_no_group") else "") if _ap
                        else "（干跑；加 action=music_untag_apply 才写）")),
            data=info,
        )

    def _tag_act_hrbills(self, req: TagReq) -> Response:
        """H&R 账单总览（只读）。"""
        # ★ 10.2.0 下载即开账（影子记账）：只读端点
        info = self._hrbills_stats()
        return Response(success=True, message=f"H&R 账单 {info.get('total')} 张", data=info)

    def _tag_act_hr_dryrun(self, req: TagReq) -> Response:
        """H&R 账单干跑：只算不落库。"""
        info = self._hrbills_dryrun()
        return Response(success=True, message="H&R 账单干跑（只读，不落库）", data=info)

    def _tag_act_hr_tick(self, req: TagReq) -> Response:
        """手动触发账单巡检 / 存量回填（写动作，需 confirm=1）。"""
        # ★ 11.0.0：手动触发账单巡检/存量回填（**写动作**，必须 confirm=1；
        #   与 syncres 等运维动作同风格，不改任何删除/保护判据本身）
        if str(req.confirm or "").strip().lower() not in ("1", "true", "yes"):
            return Response(success=True, message="需要 confirm=1 才执行账单巡检/回填",
                            data={"need_confirm": True})
        info = self._hrbills_tick()
        return Response(success=True,
                        message=f"H&R 账单巡检完成：{info}", data=info)

    def _tag_act_hr_void(self, req: TagReq) -> Response:
        """人工作废账单（摘保护），需 confirm=1，hash 可批量。

        ★ 19.12.43：作废 = 落 ``state=void`` **墓碑**（不再删行），回填不会把同一 hash
        重新开账；``miss`` 里既含「本来就没有」也含「早已作废」。

        ★ 19.12.46（任务 89 · 人工结清保护闭环）：**人工结清账默认不会被作废**
        （``_hrbills_void`` 内拦截，进 ``manual_blocked`` 列表）。要撤销人工结清结论，
        必须显式走**人工作废旁路**，三件套缺一不可：
        ``manual_void=manual-void``（显式作用域串，不是布尔）+ ``by=<操作人>``
        + ``reason=<纠错原因>`` + ``confirm=1``。原始结清审计
        （``settled_by`` / ``settlement_reason`` / ``settled_at``）保留在行上，
        另记一条「人工作废」审计事件，不覆盖历史。
        """
        # ★ 11.7.0：人工作废账单（摘保护）—— 站点侧免罪 / 确认无 H&R 后的落账口子。
        #   写动作，必须 confirm=1；hash 逗号分隔可批量。
        if str(req.confirm or "").strip().lower() not in ("1", "true", "yes"):
            return Response(success=True, message="需要 confirm=1 才作废 H&R 账单",
                            data={"need_confirm": True})
        _raw = str(req.hash or "").strip().lower()
        _hs = [x.strip() for x in _raw.replace(",", " ").split() if x.strip()]
        if not _hs:
            return Response(success=False, message="缺少 hash（可逗号分隔批量）")
        _reason = str(req.reason or "").strip() or "manual"
        # ---- 人工作废旁路凭证（仅当显式声明 manual_void 时才启用）----
        from .hrbills import MANUAL_VOID_SCOPE, _void_ok   # 局部 import：避免模块级循环
        _ov: Optional[Dict[str, Any]] = None
        _scope = str(req.manual_void or "").strip()
        if _scope:
            if _scope != MANUAL_VOID_SCOPE:
                return Response(
                    success=False,
                    message=f"manual_void 取值无效（撤销人工结清须显式传 manual_void={MANUAL_VOID_SCOPE}）")
            _op = self._resolve_operator(req.by, "")
            if not _op.get("ok"):
                return Response(
                    success=False,
                    message=str(_op.get("message")) + "（人工作废必须记录操作人）",
                    data={"error": _op.get("error")})
            if not str(req.reason or "").strip():
                return Response(
                    success=False,
                    message="人工作废人工结清账单必须填写纠错原因（reason 参数）")
            _ov = {"authorization": MANUAL_VOID_SCOPE,
                   "authorized_by": str(_op["by"]),
                   "reason": str(req.reason or "").strip()}
        done, miss, blocked, conflict = [], [], [], []
        for _h in _hs:
            try:
                _b = self._hrbills_void(_h, _reason, manual_override=_ov)
            except Exception:  # noqa: BLE001
                _b = None
            if _void_ok(_b):
                done.append(_h)
            elif isinstance(_b, dict) and _b.get("error") == "manual_protected":
                blocked.append(_h)      # ★ 人工结清：自动作废被拦（非「找不到」）
            elif isinstance(_b, dict) and _b.get("error") == "concurrent_modified":
                # ★ 19.12.47（任务 91）：读→写之间账单被别的写入改过（多半是刚落下的
                #   人工结清）。**不冒充「未找到或已作废」** —— 那是两种完全不同的处置。
                conflict.append(_h)
            else:
                miss.append(_h)
        return Response(success=True,
                        message=(f"账单作废：成功 {len(done)} / 未找到或已作废 {len(miss)}"
                                 + (f" / 人工结清已拦截 {len(blocked)}" if blocked else "")
                                 + (f" / 并发变更未作废 {len(conflict)}（请复核后重试）"
                                    if conflict else "")
                                 + (f"（reason={_reason}；作废后留 void 墓碑，不会被回填重开）")
                                 + ("；撤销人工结清请传 manual_void=manual-void + by= + reason="
                                    if blocked else "")),
                        data={"voided": done, "missing": miss,
                              "manual_blocked": blocked,
                              "conflict": conflict,
                              "manual_override": bool(_ov),
                              "reason": _reason, "state": "void"})

    @staticmethod
    def _resolve_operator(by: Any, site: Any) -> Dict[str, Any]:
        """解析「操作人」：``by`` 优先、兼容旧 ``site``；**绝不静默丢弃**。

        ★ 19.12.46（任务 89）：历史实现只认 ``site``，而任务 85 的文档写的是 ``by=``；
        ``get_tag_model`` 没有 ``**kwargs``，FastAPI 会把未知的 ``by`` 直接扔掉 →
        按文档调用的人以为记了操作人，实际落库是占位串 "manual"。现在两个都接，
        冲突就拒绝（不猜），缺失/空白也拒绝（不兜底）。

        返回 ``{"ok": True, "by": <归一后的操作人>}``，或
        ``{"ok": False, "error": <码>, "message": <中文>}``。
        """
        b = str(by or "").strip()
        s = str(site or "").strip()
        if b and s and b != s:
            return {"ok": False, "error": "operator_conflict",
                    "message": ("by 与 site 取值不一致，拒绝执行"
                                "（site 是旧版操作人参数；请只传 by）")}
        op = b or s
        if not op:
            return {"ok": False, "error": "missing_operator",
                    "message": "缺少操作人：请传 by=（site= 仅作旧版兼容）"}
        return {"ok": True, "by": op[:64]}

    def _tag_act_hrbills_settle_manual(self, req: TagReq) -> Response:
        """★ 19.12.44 人工结清 H&R 账单（自动处理 + 人工兜底）。

        写动作，必须 confirm=1；hash 单个指定（不批量）。
        参数映射：``hash`` → 账单 hash；``reason`` → 结清原因（必填）；
        ``by`` → 操作人 settled_by（**必填**，★ 19.12.46）；``site`` → 旧版操作人参数，
        仅作兼容（与 by 冲突/一致时按 ``_resolve_operator`` 规则处理）。
        幂等：重复结清同一 hash 返回 already=True。void 墓碑拒绝。
        """
        if str(req.confirm or "").strip().lower() not in ("1", "true", "yes"):
            return Response(success=True, message="需要 confirm=1 才人工结清 H&R 账单",
                            data={"need_confirm": True})
        _h = str(req.hash or "").strip().lower()
        if not _h:
            return Response(success=False, message="缺少 hash（人工结清不支持批量）")
        _reason = str(req.reason or "").strip()
        if not _reason:
            return Response(success=False, message="人工结清必须填写原因（reason 参数）")
        # ★ 19.12.46：操作人硬校验（by 优先 / site 兼容 / 冲突或缺失拒绝 / 不用 "manual" 兜底）
        _op = self._resolve_operator(req.by, req.site)
        if not _op.get("ok"):
            return Response(success=False, message=str(_op.get("message")),
                            data={"error": _op.get("error")})
        _by = str(_op["by"])
        try:
            result = self._hrbills_settle_manual(_h, reason=_reason, settled_by=_by)
        except Exception as e:  # noqa: BLE001
            return Response(success=False, message=f"人工结清失败：{e}")
        if result is None:
            return Response(success=False, message="账单不存在")
        if "error" in result:
            return Response(success=False, message=str(result.get("message") or "未知错误"),
                            data=result)
        if result.get("already"):
            return Response(success=True,
                            message=f"账单已人工结清（幂等跳过）hash={_h[:12]}",
                            data=result)
        return Response(success=True,
                        message=(f"人工结清成功 hash={_h[:12]}"
                                 f" · 原状态 {result.get('prev_state')} → settled"
                                 f" · 操作人 {_by} · 原因 {_reason[:40]}"),
                        data=result)

    def _tag_act_hrbills_void_reuse(self, req: TagReq) -> Response:
        """作废存量「辅种账单」（辅种≠真实下载），默认干跑。"""
        # ★ 11.11.1：存量「active 辅种账单」作废（辅种≠真实下载）。默认干跑；confirm=1 才写。
        #   只作废账单、不删种（辅种仍受保护）。
        _confirm = str(req.confirm or "").strip().lower() in ("1", "true", "yes")
        try:
            _lim = int(str(req.limit or "0").strip() or 0)
        except Exception:  # noqa: BLE001
            _lim = 0
        info = self._hrbills_void_reuse(confirm=_confirm, limit=_lim)
        return Response(
            success=True,
            message=(f"辅种账单作废：待作废 {info.get('count')} 张"
                     + (f" · 已作废 {info.get('voided')} 张" if _confirm else "（干跑；加 confirm=1 才写）")),
            data=info,
        )

    def _tag_act_hrbills_purge_unknown(self, req: TagReq) -> Response:
        """清理「规则未定性」僵尸账单（19.12.33 两道门槛后的存量清理），默认干跑。"""
        _confirm = str(req.confirm or "").strip().lower() in ("1", "true", "yes")
        try:
            _lim = int(str(req.limit or "0").strip() or 0)
        except Exception:  # noqa: BLE001
            _lim = 0
        info = self._hrbills_purge_unknown(confirm=_confirm, limit=_lim)
        return Response(
            success=True,
            message=(f"未定性账单清理：待摘 {info.get('count')} 张"
                     + (f" · 已摘 {info.get('dropped')} 张" if _confirm else "（干跑；加 confirm=1 才写）")),
            data=info,
        )

    def _tag_act_hrbills_purge_missing(self, req: TagReq) -> Response:
        """列出/摘除「qB 长期缺席 + 站端没说欠」的孤儿账单（19.12.40），默认干跑。"""
        _confirm = str(req.confirm or "").strip().lower() in ("1", "true", "yes")
        try:
            _lim = int(str(req.limit or "0").strip() or 0)
        except Exception:  # noqa: BLE001
            _lim = 0
        try:
            _days = float(str(req.days or "0").strip() or 0)
        except Exception:  # noqa: BLE001
            _days = 0.0
        info = self._hrbills_purge_missing(confirm=_confirm, limit=_lim, min_days=_days)
        return Response(
            success=True,
            message=(f"孤儿账单清理：待摘 {info.get('count')} 张"
                     f"（其中站端不明 {info.get('site_unknown')} 张）"
                     + (f" · 已摘 {info.get('dropped')} 张" if _confirm else "（干跑；加 confirm=1 才写）")),
            data=info,
        )

    def _tag_act_hr_reconcile(self, req: TagReq) -> Response:
        """站点 myhr 对账（第三视角）：干跑出报告，confirm=1 才重下。"""
        # ★ 11.8.0：站点 myhr 对账（第三视角）。只读报告默认不联网；写动作（同站重下）
        #   必须 confirm=1，且只处理「站点当前仍欠 + 本机没有」的记录。**只加不删**。
        _confirm = str(req.confirm or "").strip().lower() in ("1", "true", "yes")
        _site = str(req.site or "").strip()
        if not _confirm:
            if _site:
                _plan = self._hr_reconcile_apply(_site, tids=req.tids, confirm=False)
                return Response(success=bool(_plan.get("ok")),
                                message=f"站点对账干跑：{_site} 待补种 {_plan.get('would_add', 0)} 条"
                                        f"（未执行；加 confirm=1 才重下）",
                                data=_plan)
            _rep = self._hr_reconcile_report("")
            return Response(success=True, message="站点对账报告（只读）", data=_rep)
        if not _site:
            return Response(success=False, message="写动作必须带 site=<域名>")
        _out = self._hr_reconcile_apply(_site, tids=req.tids, confirm=True)
        return Response(success=bool(_out.get("ok")),
                        message=f"站点对账重下：{_site} 新增 {_out.get('added', 0)} 条"
                                f"（候选 {_out.get('candidates', 0)}）",
                        data=_out)

    def _tag_act_breach_reconcile(self, req: TagReq) -> Response:
        """违约自动核对：拉站点真值 → 不欠就清账、欠就补种。"""
        # ★ 11.12.0 违约自动核对：对每张 breached 账单拉站点真值 → 站点不欠→清账 / 站点欠→补种。
        #   默认干跑；confirm=1 真写（清账 + 重下补种）。可带 site 只处理单站。
        _confirm = str(req.confirm or "").strip().lower() in ("1", "true", "yes")
        _info = self._hrbills_breach_reconcile(site=str(req.site or ""), confirm=_confirm)
        _t = (_info.get("totals") or {})
        return Response(
            success=True,
            message=(f"违约核对：{_t.get('breached', 0)} 张 · 待清账 {_t.get('will_void', 0)}"
                     f" · 待补种 {_t.get('will_reseed', 0)}"
                     f" · 未验证 {_t.get('unverified', 0)}"
                     + (f" · 已清账 {_t.get('voided', 0)} / 已补种 {_t.get('reseeded', 0)}"
                        if _confirm else "（干跑；加 confirm=1 才写）")),
            data=_info,
        )

    def _tag_act_yema(self, req: TagReq) -> Response:
        """野马PT 逐种 H&R：补开账单（只增保护），confirm=1 才写。"""
        # ★ 11.9.0：野马PT 逐种 H&R（站点后台接口）。默认只读报告；写动作（给「本机有+
        #   站点说欠+账本没记」补开账单）必须 confirm=1，**只增保护**。
        _confirm = str(req.confirm or "").strip().lower() in ("1", "true", "yes")
        try:
            _lim = int(str(req.limit or "0").strip() or 0)
        except Exception:  # noqa: BLE001
            _lim = 0
        _out = self._yema_apply(confirm=1 if _confirm else 0, limit=_lim)
        if not _out.get("ok"):
            return Response(success=False, message=str(_out.get("error") or "野马PT 处理失败"),
                            data=_out)
        if _out.get("dry_run"):
            return Response(success=True,
                            message=f"野马PT 补开账单干跑：待开 {_out.get('would_open', 0)} 张"
                                    f"（加 confirm=1 才写）",
                            data=_out)
        return Response(success=True,
                        message=f"野马PT 补开账单：成功 {_out.get('opened', 0)} 张"
                                f"（失败 {len(_out.get('failed') or [])}）",
                        data=_out)

    def _tag_act_yema_absolve(self, req: TagReq) -> Response:
        """野马PT 免罪（扣积分、不可逆），需 tids + confirm=1。"""
        # ★ 11.9.0：野马PT「免罪」（写：扣积分、不可逆）。默认干跑，必须 confirm=1；
        #   tid 用逗号分隔批量（逐条人工点名，不做自动）。
        _confirm = str(req.confirm or "").strip().lower() in ("1", "true", "yes")
        _tids = [x.strip() for x in str(req.tids or "").split(",") if x.strip()]
        if not _tids:
            return Response(success=False, message="缺少 tids=<torrentId[,tid]>")
        _res = [self._yema_absolve(_t, confirm=1 if _confirm else 0) for _t in _tids]
        _ok = sum(1 for r in _res if r.get("written"))
        _mode = "已写" if _confirm else "干跑"
        return Response(success=all(bool(r.get("ok")) for r in _res),
                        message=f"野马PT 免罪（{_mode}）：{len(_tids)} 条；写入 {_ok} 条",
                        data={"mode": _mode, "results": _res})

    def _tag_act_status(self, req: TagReq) -> Response:
        """总览：账本规模 / 状态分布 / 资产 / 资源组 / 分拣规则。"""
        # default: status
        items = req.store.items()
        return Response(success=True, message="ok", data={
            "enabled": bool(self._tags_cfg.get("enabled", True)),
            "new_timeout_hours": round(float(self._tags_cfg.get("new_timeout") or 0) / 3600.0, 2),
            "ledger_count": len(items),
            "by_state": req.store.stats(),
            "stale": req.store.stale_count(),
            "unowned": sum(1 for r in items.values()
                           if not str(r.get("taken_by") or "")
                           and str(r.get("state") or "") in DUTY_STATES),
            "assets": {"count": sum(1 for r in items.values() if is_library_asset(r)),
                       "size_gb": round(sum(float(r.get("size_gb") or 0)
                                            for r in items.values() if is_library_asset(r)), 2)},
            "groups": req.groups.stats(),
            "site_names": self._tag_site_names(),
            "sort_rules": [dict(r) for r in (self._tags_cfg.get("rules") or [])],
            "states": [STATE_BRUSH, STATE_BONUS, STATE_SILENT, STATE_RECOMMEND, STATE_CLAIM],
            "subs": [SUB_NEW, SUB_RESOURCE, SUB_PLAIN],
        })

    def adopt_tag_only_seeds(self, *, apply: bool = False, limit: int = 0) -> Dict[str, Any]:
        """★ 19.8.0 用标签重建「只有标签、账本没行」的种（撞库 / 迁移后的恢复入口）。

        真值源 = 标签（``魔流-<站>-<职务>-<身份>``）：它本来就是账本的**镜像**。账本被清空后，
        标签是唯一幸存的现场事实 —— 所以这里按标签把账本补回来，**只做加法**：

        1. 账本补行：``site`` 取标签站名、``state=静默``（``task_id`` 留空）、身份先记内存；
        2. 补特征码：``get_torrent_fingerprint`` → ``mf_seed.resource_id``（弱码/取不到就不写）；
        3. ``sync_resources(apply=True)`` 建资源/成员/来源站（**复用唯一实现**，不另造真值源）；
        4. 身份回写资源：``资源``/``普通`` 走 ``ResourceLedgerStore.set_identity``
           （落 ``mf_resource.identity``，``_read_seeds`` 再从资源推导种子的 sub）；
           ``新`` 是等待态，``store.put`` 触发的 ``_touch_resource`` 会把它写进资源真列。

        **跳过**：标签职务是刷流/魔力/保种/点播的行（任务在岗，不该由本动作接管）；
        账本已有行一律不动（不覆盖、不改职务）。音乐线身份按 15.8.11 恒为 ``资源``。

        默认干跑（``apply=False`` 只统计候选）；``limit>0`` 只处理前 N 个。
        """
        store = self._tag_state()
        groups = self._tag_groups()
        snap = self._tag_all_torrents() or {}
        ledger = store.items() or {}
        rep: Dict[str, Any] = {
            "apply": bool(apply), "live": len(snap), "ledger": len(ledger),
            "tag_only": 0, "skipped_duty": 0, "skipped_no_site": 0, "candidates": 0,
            "adopted": 0, "fp_ok": 0, "fp_fail": 0,
            "identity_resource": 0, "identity_plain": 0, "identity_new": 0, "no_group": 0,
            "items": [], "errors": [],
        }
        cand: List[Tuple[str, str, str, float]] = []
        for h, t in snap.items():
            hh = str(h or "").strip().lower()
            if not hh or hh in ledger:
                continue
            site = sub = state = ""
            for raw in (getattr(t, "tags", None) or []):
                p = parse_tag(raw)
                if not p:
                    continue
                _st = str(p.get("state") or "")
                if _st not in DUTY_STATES and _st != STATE_SILENT:
                    continue
                state, site, sub = _st, str(p.get("site") or ""), str(p.get("sub") or "")
                break
            if state in DUTY_STATES:                 # 在岗（有任务）→ 不是孤儿，别接管
                rep["skipped_duty"] = int(rep["skipped_duty"]) + 1
                continue
            if state != STATE_SILENT:                # 没有魔流静默标签 → 不猜
                continue
            try:
                if is_music_line(t):                 # 音乐线身份恒为资源（15.8.11）
                    sub = SUB_RESOURCE
            except Exception:  # noqa: BLE001
                pass
            rep["tag_only"] = int(rep["tag_only"]) + 1
            if not site:
                rep["skipped_no_site"] = int(rep["skipped_no_site"]) + 1
            cand.append((hh, site, sub, float(getattr(t, "size_gb", 0) or 0)))
        rep["candidates"] = len(cand)
        todo = cand[: int(limit)] if str(limit or 0).strip().isdigit() and int(limit) > 0 else cand
        if not apply:
            rep["items"] = [{"hash": h, "site": s, "sub": u, "size_gb": sz}
                            for h, s, u, sz in todo[:30]]
            return rep
        for hh, site, sub, size in todo:
            try:
                store.put(hh, {"site": site, "state": STATE_SILENT, "sub": sub,
                               "size_gb": size})
            except Exception as err:  # noqa: BLE001
                rep["errors"].append(f"{hh[:8]}:账本补行失败:{err}")
                continue
            rep["adopted"] = int(rep["adopted"]) + 1
        # 补特征码：复用 backfill_fingerprints（只补「账本里有、缺强码」的种 → 含刚补的行），
        # 它内部已经调了 sync_resources(apply=True) 建资源/成员/来源站。
        try:
            _bf = self.backfill_fingerprints(limit=0) or {}
            rep["fp_ok"] = int(_bf.get("got") or 0)
            rep["fp_fail"] = int(_bf.get("failed") or 0)
            rep["fingerprints"] = _bf
            if not rep["fp_ok"]:                     # 没有新码 → backfill 不会 sync，这里补一次
                rep["resources"] = self.sync_resources(apply=True)
        except Exception as err:  # noqa: BLE001
            rep["errors"].append(f"特征码补齐:{err}")
        for hh, _site, sub, _size in todo:
            try:
                gid = groups.group_of(hh)
            except Exception:  # noqa: BLE001
                gid = ""
            if not gid:
                rep["no_group"] = int(rep["no_group"]) + 1
                continue
            if sub in (SUB_RESOURCE, SUB_PLAIN):
                try:
                    if groups.set_identity(gid, sub, by="recover"):
                        _key = "identity_resource" if sub == SUB_RESOURCE else "identity_plain"
                        rep[_key] = int(rep[_key]) + 1
                except Exception as err:  # noqa: BLE001
                    rep["errors"].append(f"{hh[:8]}:身份回写失败:{err}")
            elif sub == SUB_NEW:
                try:
                    store.put(hh, {"sub": SUB_NEW})
                    rep["identity_new"] = int(rep["identity_new"]) + 1
                except Exception as err:  # noqa: BLE001
                    rep["errors"].append(f"{hh[:8]}:身份回写失败:{err}")
        rep["items"] = [{"hash": h, "site": s, "sub": u, "size_gb": sz}
                        for h, s, u, sz in todo[:30]]
        return rep

    def set_tag_state(self, payload: MagicFlowTagStatePayload) -> Response:
        """手动设置种子状态：改标签 + 写账本（两处一起，失败回滚标签）。"""
        h = str(getattr(payload, "hash", "") or "").strip().lower()
        state = str(getattr(payload, "state", "") or "").strip()
        sub = str(getattr(payload, "sub", "") or "").strip()
        if not h or not state:
            return Response(success=False, message="需要 hash 与 state")
        # ★ 19.10.11：白名单由**岗位注册表**派生（``settable=True`` 的岗位职务 + 静默/推荐）。
        #   认领可手动设 = 人工纳管/退出（设成认领立刻在种；设回静默/魔力立刻退出）。
        #   保种不在白名单：那是「欠 H&R」派生出来的，手动设会被下一轮释放。
        _allow = duty_manual_states()
        if state not in _allow:
            return Response(success=False,
                            message=f"非法状态：{state}（可用 {'/'.join(_allow)}）")
        if state == STATE_SILENT and not sub:
            sub = SUB_PLAIN
        store = self._tag_state()
        live = self._tag_all_torrents().get(h)
        if live is None:
            return Response(success=False, message="下载器里找不到该种子")
        # ★ 19.16.13：**显式指定的站点优先**于标签推断。
        #   反例（实证）：历史误标成发布组名 ``魔流-audies-认领``，手工纠偏时传 site=学校，
        #   旧写法先取标签里的 audies，参数被无声丢掉 ⇒ 「改不动」。
        #   语义上「手动设置」就是人给的值为准；没给（默认空）才沿用标签推断。
        site = (str(getattr(payload, "site", "") or "").strip()
                or self._torrent_site_name(getattr(live, "tags", None)))
        old_tags = [str(x).strip() for x in (getattr(live, "tags", None) or [])]
        # ★ 5.0.0：手动改状态只改**职务**，身份自动沿用（除非显式给了 sub）
        _i_site, _i_sub = identity_of(old_tags)
        if not sub:
            sub = _i_sub or (SUB_RESOURCE if is_asset_tags(old_tags) else SUB_NEW)
        site = site or _i_site
        new_tags = retag(old_tags, site=site, state=state, sub=sub)
        downloader = self._get_downloader()
        if downloader is None or not getattr(downloader, "is_available", False):
            return Response(success=False, message="下载器不可用")
        fn = getattr(downloader, "replace_torrent_tags", None)
        ok = fn(h, new_tags) if callable(fn) else downloader.set_torrent_tags(h, new_tags)
        if not ok:
            return Response(success=False, message="标签写入失败")
        store.put(h, {
            "site": site, "state": state, "sub": sub,
            "manual": True, "title": str(getattr(live, "title", "") or ""),
            "size_gb": float(getattr(live, "size_gb", 0) or 0),
        })
        return Response(success=True, message=f"已设为 {tag_for(site, state, sub)}", data={
            "hash": h, "site": site, "state": state, "sub": sub, "tags": new_tags,
        })

    def tags_watch(self) -> None:
        """标签账本维护（worker）：状态账本快照/对账 · 资源账本 · 特征码补录 · 停止任务退静默。

        注：**静默池本身的托管**（清理/保挂/分拣/H&R/校验）已迁到常驻 worker「静默托管」``silent_host``。

        ★ 19.13.0：本体搬到 ``_tags_watch_body``，这里只剩**节拍判定**
        （否则调度器 interval 在频繁热重载下永远轮不到它，见文件头常量那段）。
        """
        if not self._tags_watch_due():
            return
        self._tags_watch_mark()
        self._tags_watch_body()

    def _tags_watch_due(self) -> bool:
        """距上次真跑是否已满 ``TAGS_WATCH_MINUTES``（持久化时间戳，重载不丢）。

        「宁可少跑，不要重复跑」：本 job 会跑全量 ``sync_resources`` + 账本对账，
        而插件一天能重载几十次 —— 每次加载都跑一遍纯属浪费，还会和旧实例的线程打架。
        """
        try:
            st = self.get_data(TAGS_WATCH_STATE_KEY) or {}
            last = float((st or {}).get("at") or 0.0)
        except Exception:  # noqa: BLE001
            last = 0.0
        if last <= 0:
            return True                     # 从没跑过（首次部署）→ 立刻补一轮
        return (float(time.time()) - last) >= float(TAGS_WATCH_MINUTES) * 60.0

    def _tags_watch_mark(self) -> None:
        """**开跑前**记时刻（不是跑完）。

        为什么要抢在跑之前：本体里有五段独立的 ``try``，中途某段抛异常也不会中断，
        但若「跑完才记」，一旦整体异常就会变成「每次重载都重跑」。宁可少跑一轮。
        """
        try:
            self.save_data(key=TAGS_WATCH_STATE_KEY, value={"at": float(time.time())})
        except Exception as err:  # noqa: BLE001
            self._dbg(f"标签维护:时刻落盘失败:{err}")

    def _tags_watch_body(self) -> None:
        """维护本体（★ 19.13.0 从 ``tags_watch`` 拆出，逐字搬运，行为不变）。"""
        try:
            store = self._tag_state()
            try:
                finfo = self.backfill_fingerprints(limit=40)
                if finfo.get("got"):
                    self._dbg(f"标签维护:特征码补录 {finfo.get('got')} 个（余 {finfo.get('remaining')}）")
            except Exception as err:  # noqa: BLE001
                self._log(f"标签维护:特征码补录失败:{err}", "warning")
            try:
                sinfo = self._settle_disabled_tasks(apply=True)
                if sinfo.get("settled"):
                    self._log(f"魔流:标签维护:停止任务退回静默 {sinfo.get('settled')} 个"
                              f"（{len([x for x in sinfo.get('tasks') or [] if x.get('settled')])} 个任务）")
            except Exception as err:  # noqa: BLE001
                self._log(f"标签维护:停止任务退静默失败:{err}", "warning")
            try:
                _live = list(self._tag_all_torrents().keys())
                rinfo2 = store.reconcile(_live)
                if rinfo2.get("dropped"):
                    self._log(f"魔流:标签维护:账本对账销账 {rinfo2.get('dropped')} 条僵尸记录"
                              f"（待销账 {rinfo2.get('pending')}）")
            except Exception as err:  # noqa: BLE001
                self._log(f"标签维护:账本对账失败:{err}", "warning")
            try:
                rinfo = self.sync_resources(apply=True)
                if rinfo.get("resources"):
                    self._log(f"魔流:标签维护:资源账本 {rinfo.get('resources')} 个"
                              f"（多样 {rinfo.get('multi')} · 入库 {rinfo.get('in_library')} · H&R 账单 {rinfo.get('hr_bills')}）")
            except Exception as err:  # noqa: BLE001
                self._log(f"标签维护:资源同步失败:{err}", "warning")
            # ★ 10.2.0 下载即开账：影子账单巡检（作废/结清，只改账单状态，不影响删除/保护）
            try:
                _hrb = self._hrbills_tick()
                if (_hrb or {}).get("bills"):
                    self._dbg(f"魔流:H&R账单巡检 {_hrb.get('bills')} 张 · 转活跃 {_hrb.get('activated')}"
                              f" · 作废 {_hrb.get('voided')} · 结清 {_hrb.get('settled')}"
                              f" · 降级 {_hrb.get('demoted')}")
            except Exception as _hrb_err:  # noqa: BLE001
                self._log(f"H&R账单巡检失败:{_hrb_err}", "warning")
            # ★ 11.8.0 站点 myhr 对账（第三视角）：**独立于 tick**（tick 是便宜幂等的状态机，
            #   本步是联网重活）→ 自带周期节流 + 每站退避 + 硬时间预算；失败只记不抛。
            #   **只读 + 只报**：绝不自动重下、绝不改账单状态（写动作要 confirm=1）。
            try:
                _rec = self._hr_reconcile_round()
                if (_rec or {}).get("reports"):
                    self._dbg(f"魔流:站点 H&R 对账 {_rec.get('sites')} 站"
                              f" · 需补种 {_rec.get('missing_total')} 条")
            except Exception as _rec_err:  # noqa: BLE001
                _rec = {}
                self._log(f"站点 H&R 对账失败:{_rec_err}", "warning")
            # ★ 11.12.0 违约自动核对：站点不欠→自动清账 / 站点欠→自动补种（复用本轮对账报告，避免重复联网）
            if HR_BREACH_RECONCILE_ENABLED:
                try:
                    _brec = self._hrbills_breach_reconcile(
                        confirm=True, reports=(_rec or {}).get("reports"))
                    _bt = (_brec or {}).get("totals") or {}
                    if _bt.get("breached"):
                        self._dbg(f"魔流:违约自动核对 {_bt.get('breached')} 张 · "
                                  f"清账 {_bt.get('voided')} · 补种 {_bt.get('reseeded')} · "
                                  f"未验证 {_bt.get('unverified')}")
                except Exception as _brec_err:  # noqa: BLE001
                    self._log(f"违约自动核对失败:{_brec_err}", "warning")
            # ★ 11.9.0 野马PT 逐种 H&R 对账（站点后台接口，cookie 鉴权）：同样**独立于 tick**，
            #   自带 6h 周期门 + 失败零写入；只读 + 只增保护（写动作要 confirm=1）。
            try:
                _ym = self._yema_round()
                if (_ym or {}).get("rows_total"):
                    self._dbg(f"魔流:野马PT 逐种 H&R 对账 种 {_ym.get('rows_total')}"
                              f" · 义务 {_ym.get('obligations_total')}"
                              f" · 漏挂 {len(_ym.get('missing_local') or [])}"
                              f" · 漏记 {len(_ym.get('present_no_bill') or [])}")
            except Exception as _ym_err:  # noqa: BLE001
                self._log(f"野马PT 逐种 H&R 对账失败:{_ym_err}", "warning")
            # ★ 15.8.0 音乐线：摘掉音乐种上的「魔力/刷流」职务标签（幂等；音乐不属任何刷流任务）。
            #   ★ 15.8.11 两步一起做：① 摘 qB 职务标签；② 按**账本**归还占用
            #   （原来只摘 qB 标签 → mf_seed.task_id 留着，审计算 tag_only、
            #    并被第 ⑫ 步标签对账每小时把职务标签补回来 → 每小时互打 7 个）。
            try:
                # ★ 19.9.0：先补挂音乐在途（__music__），再摘职务/归还 —— 三段判据互补
                _ma = self._music_assign_pending(apply=True)
                _mu = self._music_untag_duty(apply=True)
                _led = self._music_ledger_release(apply=True)
                # ★ 15.8.11 同版补丁：身份钉「资源」（同点播）；幂等，只在有变化时出声
                _pin = self._music_asset_pin(apply=True)
                if (_ma.get("assigned") or _mu.get("cleaned") or _led.get("released") or _led.get("failed")
                        or _pin.get("pinned") or _pin.get("failed")):
                    self._log(f"魔流:音乐线在途挂伪任务 {_ma.get('assigned')} 个"
                              f"、摘职务标签 {_mu.get('cleaned')} 个"
                              f"、账本归还 {_led.get('released')} 个"
                              f"、身份归资源 {_pin.get('pinned')} 个"
                              f"（扫音乐种 {_mu.get('scanned')}·账本占用 {_led.get('candidates')}"
                              f"·身份待归位 {_pin.get('candidates')}"
                              f"·失败 {int(_mu.get('failed') or 0) + int(_led.get('failed') or 0) + int(_pin.get('failed') or 0)}）")
            except Exception as _mu_err:  # noqa: BLE001
                self._log(f"音乐线摘职务标签失败:{_mu_err}", "warning")
        except Exception as err:  # noqa: BLE001
            self._log(f"标签维护异常:{err}", "warning")


# 动作表：别名 → 处理函数。
# ★ 别名一律**显式列出**，不做 `act.endswith("_apply")` 推断：`triage_apply` / `purge_apply`
#   不看 confirm、`reconcile_apply` 看，推断必错（19.10.28 逐分支核对过）。
# ★ 表里放**函数对象**而不是方法名字符串：拼错名字在 import 时就炸，
#   不用等某个冷门 action 被调用才发现（`getattr(self, name)` 没有这个性质）。
_ACT_ALIASES = (
    (TagsMixin._tag_act_state, "state"),
    (TagsMixin._tag_act_list, "list"),
    (TagsMixin._tag_act_resource, "resource"),
    (TagsMixin._tag_act_reconcile, "reconcile", "tag_reconcile", "reconcile_apply"),
    (TagsMixin._tag_act_triage, "triage", "silent", "triage_apply"),
    (TagsMixin._tag_act_purge, "purge", "purge_incomplete", "purge_apply"),
    (TagsMixin._tag_act_missing, "missing", "missing_files", "missing_apply"),
    (TagsMixin._tag_act_hr, "hr", "hr_guard", "hr_apply"),
    (TagsMixin._tag_act_plain, "plain", "plain_sweep", "plain_apply"),
    (TagsMixin._tag_act_expire_downgrade, "expire_downgrade", "expire_apply"),
    (TagsMixin._tag_act_verify, "verify", "verify_marks", "verify_apply"),
    (TagsMixin._tag_act_resume, "resume", "keep_seed", "resume_apply"),
    (TagsMixin._tag_act_settle, "settle", "settle_idle"),
    (TagsMixin._tag_act_settle_plan, "settle_plan"),
    (TagsMixin._tag_act_hrhost_run, "hrhost_run", "hrhost"),
    (TagsMixin._tag_act_hrhost_plan, "hrhost_plan"),
    (TagsMixin._tag_act_fp, "fp", "fingerprint"),
    (TagsMixin._tag_act_syncres, "syncres", "resource_sync"),
    (TagsMixin._tag_act_assets_recheck, "assets_recheck", "assets_recheck_apply", "recheck"),
    (TagsMixin._tag_act_hold, "hold", "hold_seed", "manual_hold", "unhold", "hold_clear"),
    (TagsMixin._tag_act_hold_list, "hold_list", "keeps", "manual_hold_list", "holdlist"),
    (TagsMixin._tag_act_hold_candidates, "hold_candidates", "hold_pick", "keep_candidates"),
    (TagsMixin._tag_act_adopt_orphans, "adopt_orphans", "orphan_adopt"),
    (TagsMixin._tag_act_asset_untag, "asset_untag", "asset_untag_apply"),
    (TagsMixin._tag_act_asset, "asset"),
    (TagsMixin._tag_act_expire, "expire"),
    (TagsMixin._tag_act_magicize, "magicize", "magicize_plan", "magicize_apply"),
    (TagsMixin._tag_act_hygiene, "hygiene"),
    (TagsMixin._tag_act_external_mark, "external_mark", "external_mark_plan", "external_mark_apply"),
    (TagsMixin._tag_act_clean, "clean", "clean_plan", "clean_apply"),
    (TagsMixin._tag_act_music_untag, "music_untag", "music_untag_plan", "music_untag_apply"),
    (TagsMixin._tag_act_hrbills, "hrbills", "hr_bills"),
    (TagsMixin._tag_act_hr_dryrun, "hr_dryrun", "hrbills_dryrun"),
    (TagsMixin._tag_act_hr_tick, "hr_tick", "hrbills_tick"),
    (TagsMixin._tag_act_hr_void, "hr_void", "hrbills_void"),
    (TagsMixin._tag_act_hrbills_settle_manual, "hrbills_settle_manual", "hr_settle_manual"),
    (TagsMixin._tag_act_hrbills_void_reuse, "hrbills_void_reuse", "hr_void_reuse"),
    (TagsMixin._tag_act_hrbills_purge_unknown, "hrbills_purge_unknown", "hr_purge_unknown"),
    (TagsMixin._tag_act_hrbills_purge_missing, "hrbills_purge_missing", "hr_purge_missing"),
    (TagsMixin._tag_act_hr_reconcile, "hr_reconcile", "hrreconcile"),
    (TagsMixin._tag_act_breach_reconcile, "breach_reconcile", "breachreconcile"),
    (TagsMixin._tag_act_yema, "yema", "yema_apply", "yemaapply"),
    (TagsMixin._tag_act_yema_absolve, "yema_absolve", "yemaabsolve"),
    (TagsMixin._tag_act_status, "status"),
)

TAG_ACTIONS: Dict[str, Any] = {a: fn for fn, *names in _ACT_ALIASES for a in names}
# 别名撞车会让某个动作静默失效（后写的覆盖先写的） → 宁可 import 就炸
if len(TAG_ACTIONS) != sum(len(n) for _f, *n in _ACT_ALIASES):
    raise RuntimeError("TAG_ACTIONS 别名重复")
