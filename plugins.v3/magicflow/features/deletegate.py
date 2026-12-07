# -*- coding: utf-8 -*-
"""魔流 · deletegate —— 删除唯一入口（Master 2026-10-05：「删除令出一门」）。

背景：删种调用点原本散布在 cleanup / silent / crossseed / recommend / actions…
多个模块，各写各的日志；每次排障都得回各模块翻，且保护口径容易分叉（实测事故：CARPT 37 个
H&R 补种被任务「超保留上限」路径删掉，因为该路径的保护集合与删除候选口径不一致）。

这里把「删种」收成**一个物理入口 + 一份统一台账**：

- 物理入口：``DownloaderAdapter.delete_torrents``（插件内所有删种都经它）挂上本闸门的
  ``gate`` 回调 —— 任何路径要删种，先过它。
- 统一台账（★ 19.0.0 真值源）：``mf_deletions`` 表（离线降级写 ``<data_dir>/deletions.jsonl``），每行一条（**含被拦截的、含失败的**）：
  ``ts / hash / site / title / source / reason / delete_file / ok / blocked / err``。
  排查「谁删了 X」→ 只读这一个文件，按 hash grep。

闸门硬拦（**任何路径都不得删**，全局口径、不依赖单任务）：
  手动保留 / 已认领（保种承诺）/ 欠 H&R 义务（含跨站来源份，账单口径）/ **库内资产（★ 12.3.0）**。

★ P3（fail-closed）：第 1~2 类（手动保留 / 已认领）的**保护集合读取失败**
  不再被吞成「无保护」——任一类取不到 → ``logger.error`` 记具体异常，且**本批 hash 全部
  按「被拦」返回**（理由前缀 ``保护集合读取失败(<类名>): <err>``）。这样物理删除入口靠既有
  外层 fail-closed 语义（``downloader_ops`` 闸门异常 → 全阻断）直接整批拦住，无需改动
  ``downloader_ops.py``；只读诊断/报表路径也会显示「被拦 + 读取失败原因」。
  第 4 类（欠 H&R 义务）与第 5 类（库内资产）的既有兜底语义**未动**。

★ 17.4.0：第 5 类「库内资产」有**两条互不代偿**的具名豁免通道（都只跳第 5 类，其余 4 类照拦）：
  - ``_delete_gate_manual`` ← ``delete_torrents(allow_library_asset=True)``：**手动删库内资产**
    （``delete_file=True``，会真删媒体库文件），调用方 = 库内资产列表入口。
  - ``_delete_gate_strip``  ← ``delete_torrents(allow_strip_asset=True)``：**只摘种、不删文件**
    （``delete_file=False``，文件留在库里）—— 第 5 类的保护目的（防丢文件）不适用，
    调用方 = 已删除站点处置入口（``features/siteops.py::deleted_site_act``）。
  ★ 15.8.11 同版补丁：**音乐线**（qB 分类=音乐）身份=「资源」（同点播），按 Master 口径
  「身份标签的要求要跟点播的资源一样 / 支持手动删除**未下完**的种子」→ 音乐线**只在「下载中」
  豁免本第 5 步**（与上面 15.8.5 的在途点播一一对应，Master 明确限定「未下完」）；
  下完即身份=资源，与其它资源同口径受本闸门保护。顺带：身份改动会让 ⑨资产刷新自动把资源组
  库记写成 ``in_library=true``，所以在途音乐种若不豁免，就会「身份=资源 → 库内资产 → 删不掉」。

（「未下完」「推荐中」属于各清理路径的**策略性**保护，仍由各行其责；
  换种（暂停不删）也走这里做硬拦，但台账记 ``delete_file`` 与来源。）

要新增一类「永不删」→ 只改本文件的 ``_delete_gate``。
要新增一条「具名豁免通道」（只跳某一类硬拦）→ 加一个 ``_delete_gate_xxx`` 方法
+ ``delete_torrents`` 的对应参数（**默认关**，既有调用方行为零变化），别复用既有通道代偿。
"""

import json as _json
import logging
import sys as _sys
import threading as _threading      # ★ 熔断窗口锁（只锁 deque/dict，不锁网络 IO）
import time as _time
from typing import Any, Dict, Iterable, List, Set

from ..common import (
    begin_decision_round,
    note_snapshot_pull,
    DELETE_BREAKER_ENABLED,
    DELETE_BREAKER_MAX,
    DELETE_BREAKER_WINDOW_S,
    DELETE_BILL_ASSERT,
    ONDEMAND_TASK_ID,
    RSS_TASK_ID,
)
from ..common import hr_incomplete, hr_complete_ratio_of
from ..tags import (is_library_asset, is_music_line, STATE_ONDEMAND, STATE_RSS,
                    STATE_HR, STATE_KEEP)
from ..dutyops import claim_hashes


# 运行时导入（只有 MoviePilot 环境有 app.sdk）：离线单测无 app 包 → 退回标准 logging
logger = logging.getLogger("magicflow")
try:  # noqa: BLE001
    from app.sdk.logging import logger as _mp_logger  # noqa: WPS433
    logger = _mp_logger
except Exception:  # noqa: BLE001
    pass


def _mark_read_failure(why: "Dict[str, str]", hs: "List[str]", label: str,
                       err: BaseException) -> None:
    """★ P3 fail-closed：某类硬保护的**保护集合读取失败** ⇒ 本批 hash 全部按「被拦」返回。

    为什么不是「取不到就当没有保护」：第 1~3 类都是「本批 hash ∩ 保护集合」的判定，
    保护集合一旦读失败就**不完整**；而删除的触发场景恰恰是磁盘清理（清理的压力方向是
    「保护变少、候选变多」）。所以任何「拿不准」都必须落到「拦」，绝不落到「放行」。

    做法：把本批**每一个** hash 都写进返回字典（理由带前缀 ``保护集合读取失败(<label>):``），
    已带更具体理由的（``setdefault``）保留原理由。于是：

      * 物理删除入口：``downloader_ops.delete_torrents`` 不需要改 —— 闸门正常返回「全拦」
        集合，受保护的一个都不删；
      * 只读诊断/报表：显示「被拦 + 读取失败原因」，不是崩溃、也不是静默放行。

    ``label``：类名（``手动保留`` / ``跨站来源份`` / ``已认领``）。
    """
    _detail = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
    # ★ P3：本项目 features/ 统一 f-string（logger 走 app.runtime.log，不认 %s 占位符：
    #   旧写法 `logger.error("…%s…%d…", …)` 会把占位符原样打进日志、丢掉 label/detail）。
    logger.error(
        f"删除闸门：{label} 保护集合读取失败 → 本批 {len(hs)} 个 hash 全部按「被拦」处理：{_detail}"
    )
    _reason = f"保护集合读取失败({label}): {_detail}"
    for h in hs:
        why.setdefault(h, _reason)


class DeleteGateMixin:
    """删除唯一入口：闸门判定 + 统一台账。"""

    # -------------------- 闸门：谁绝不能删 --------------------

    def _delete_gate(self, hashes: Iterable[str], snap: Any = None) -> Set[str]:
        """返回 ``hashes`` 中**受硬保护、绝不能删**的子集（全局口径）。

        与 ``_protection_sets`` 的 ``hard`` 同源，但**不需要单任务上下文**，因此可以在
        唯一的物理删种入口处无条件执行 —— 无论调用方是谁、保护集合算得对不对。

        ``snap``：本轮已拉好的 qB 全量快照（可选，同一轮内复用）。
        拦截理由见 ``_delete_gate_detail``（诊断 / 排查用）。
        """
        return set(self._delete_gate_detail(hashes, snap=snap).keys())

    def _delete_gate_manual(self, hashes: Iterable[str], snap: Any = None) -> Set[str]:
        """★ 15.8.15：「手动删除库内资产」专用闸门 —— **只跳过第 5 类（库内资产）**。

        与 ``_delete_gate`` 一字不差地执行 手动保留 / 跨站来源份（H&R 保种期）/ 已认领 /
        欠 H&R 义务 四类硬拦（以及在途点播、音乐线下中两条豁免）。

        唯一的调用方 = ``DownloaderAdapter.delete_torrents(allow_library_asset=True)``，
        由「库内资产」列表入口（``features/assets.py::assets_delete``）显式传入；其余任何
        删种路径都走严格闸门 ``_delete_gate``，本闸门不会自动生效。
        """
        return set(self._delete_gate_detail(hashes, snap=snap, allow_asset=True).keys())

    def _delete_gate_strip(self, hashes: Iterable[str], snap: Any = None) -> Set[str]:
        """★ 17.4.0：「只摘种（不删文件）」专用闸门 —— **只跳过第 5 类（库内资产）**。

        拦什么与 ``_delete_gate_manual`` **逐字相同**（手动保留 / 跨站来源份 / 已认领 /
        欠 H&R 义务 四类硬拦 + 在途点播、音乐线下中两条豁免），差别只在**语义与调用方**。

        为什么不复用 ``_delete_gate_manual``：那一类的语义是「**手动删库内资产**」
        （配 ``delete_file=True``，会真删媒体库文件）；本闸门对应的操作是 ``delete_file=False``
        —— **只摘种、文件留在库里**，第 5 类「库内资产（已入库，永不删）」的保护目的
        （防「媒体库里就没文件了」，见 ``_delete_gate_detail`` 第 5 类注释）**根本不适用**，
        所以另开一条语义正确的具名通道，而不是借「删库内资产」那个闸门代偿。

        唯一的调用方 = ``DownloaderAdapter.delete_torrents(allow_strip_asset=True)``，
        由「已删除站点」处置入口（``features/siteops.py::deleted_site_act``）显式传入；
        其余任何删种路径都走严格闸门 ``_delete_gate``，本闸门不会自动生效。
        """
        return set(self._delete_gate_detail(hashes, snap=snap, allow_strip_asset=True).keys())

    def _delete_gate_detail(self, hashes: Iterable[str], force_error: bool = False, snap: Any = None,
                            allow_asset: bool = False,
                            allow_strip_asset: bool = False) -> "Dict[str, str]":
        """返回 ``{hash: 拦截理由}``；未拦截的不出现。理由取值：

        手动保留 / 已认领（保种承诺）/ 欠 H&R 义务（含跨站来源份）/ 库内资产 /
        ``保护集合读取失败(<类名>): <err>``（★ P3 fail-closed，见 ``_mark_read_failure``）。

        ``force_error=True``：**故障注入**——强制抛异常，供离线测试与线上自检
        验证删除入口的 fail-closed 兜底。

        ``allow_asset=True``：★ 15.8.15 **只跳过第 5 类「库内资产」**（库内资产手动删除入口
        专用），其余 4 类硬拦与两条豁免逐字不变。默认 ``False`` ⇒ 与历史行为完全一致。

        ``allow_strip_asset=True``：★ 17.4.0 **同样只跳过第 5 类**，但语义是「只摘种、不删文件」
        （见 ``_delete_gate_strip``）。与 ``allow_asset`` **互不代偿**：两者是两条各自具名的通道，
        合并只影响「跳不跳第 5 类」这一件事，其余 4 类硬拦在任一取值下都照拦。
        默认 ``False`` ⇒ 与历史行为完全一致。
        """
        # ★ 故障注入入口（仅用于测试 / 自检，不影响正常调用）：
        #   删种入口拿到闸门异常 → fail-closed 会全阻断。用它可验证「拦得住」。
        if force_error:
            raise RuntimeError("delete gate self-test forced error")
        hs = [str(h or "").strip().lower() for h in (hashes or []) if str(h or "").strip()]
        if not hs:
            return {}
        why: Dict[str, str] = {}

        # 1) 手动保留（跨所有任务取并集）
        #    ★ P3 fail-closed：**取值失败 ≠ 无保护**。这是「本批 hash ∩ 保护并集」判定，
        #    并集一旦读失败就**不完整**；删除的触发场景恰是磁盘清理（保护只会变少），
        #    所以「拿不准」必须落到「拦」。**内层不再 `continue`**：任一 task 桶读失败
        #    = 我们不知道那个桶里有没有本批 hash ⇒ **整类不可信** ⇒ 本批全部被拦。
        try:
            store = getattr(self, "_store", None)
            if store is not None:
                _tids = list((getattr(self, "_task_configs", None) or {}).keys())
                _tids.append("")  # 兼容历史按空 task_id 存的保留
                _man: set = set()
                for _tid in _tids:
                    _man |= set(store.get_protected_torrents(_tid) or set())
                _mans = {str(x).strip().lower() for x in _man}
                for h in hs:
                    if h in _mans:
                        why.setdefault(h, "手动保留")
        except Exception as _e:  # noqa: BLE001
            _mark_read_failure(why, hs, "手动保留", _e)

        # 2) ★ 19.10.11 **已移除「跨站来源份」这一档** —— 来源份的保护改由 **H&R 账单**承担。
        #    旧形态：来源份自己算工时（`CrossSeedSources` 的 seeded_sec vs hours），
        #    另开一档判「是否还在保种期」——与第 4 档（账单 need_h vs seeded_h）**同一件事
        #    算两遍**，两份快照还会漂（站点规则一改，两档结论相反）。
        #    现形态：来源份下完那一刻开账单（`_hrbills_open(crossseed=True)`，直接 active），
        #    工时真值源只剩账单 `seeded_h` 一处 → 由第 4 档统一拦。
        #    （`_crossseed_source_hashes()` 仍在，只作**清理候选豁免**用，不再是删除判据。）

        # 3) 已认领（保种承诺：删了 → 站点判不达标 → 扣魔力）
        try:
            _cl = claim_hashes(self)
            for h in hs:
                if h in _cl:
                    why.setdefault(h, "已认领（保种承诺）")
        except Exception as _e:  # noqa: BLE001
            _mark_read_failure(why, hs, "已认领", _e)

        # 4) 欠 H&R 义务（★ 9.0.0：**按资源判** —— 债挂在资源上，用「来源站那个种」的做种时长判；
        #    没有资源 / 来源站无 H&R / 账单已结清 → 不拦。不再要求「站点可确定」。）
        _rest = [h for h in hs if h not in why]
        if _rest:
            begin_decision_round()
            if snap is None:
                try:
                    snap = self._tag_all_torrents() or {}
                except Exception:  # noqa: BLE001
                    snap = {}
                note_snapshot_pull(1)
            try:
                _ridx = self._resource_source_index()
            except Exception:  # noqa: BLE001
                _ridx = {}
            # ★ 性能（任务 111）：账单**一次读全量**再逐条内存查 —— 原来每个种各开一次
            #   DB 会话（实测 1741 个种 = 14.0s，占 /agent/assets 全部耗时）。
            #   all_result() 读不到（UNKNOWN/异常）→ None → 退回逐条路径，fail-safe 语义不变。
            _bills_batch = None
            try:
                _bs = self._hrbills_store()
                _br = _bs.all_result() if hasattr(_bs, "all_result") else None
                if isinstance(_br, dict) and str(_br.get("status") or "") in ("found", "absent"):
                    # key 归一化：DB 主键存小写，历史数据可能混大小写 → 统一 lower 再查。
                    _bills_batch = {str(_k).strip().lower(): _v
                                    for _k, _v in (_br.get("value") or {}).items()}
            except Exception:  # noqa: BLE001
                _bills_batch = None
            for h in _rest:
                t = snap.get(h)
                if t is None:
                    continue
                try:
                    owed, _need, _seeded, _src = self._hr_obligation(
                        "", t, snap=snap, bills=_bills_batch)
                except Exception:  # noqa: BLE001
                    owed, _need, _seeded, _src = False, 0.0, 0.0, ""
                if owed:
                    why[h] = f"欠 H&R 义务（{_src or '来源站未知'}·未挂满 {_seeded:.1f}/{_need:.1f}h）"

        # 5) ★ 12.3.0 库内资产（已入库）——**任何路径都不许删**。
        #    这是「静默池阶段2清旧」的前置硬拦：库内资产一旦被清理路径误删，媒体库里
        #    的文件就没了宿主（qB 数据被删）。真值源 = 资源库 ``in_library`` / 身份「资源」
        #    （``is_library_asset``）——qB 的 已整理/辅种 标签会因「标签主权」被摘，不能当判据。
        # ★ 15.8.15：``allow_asset=True`` → **整段跳过第 5 类**（库内资产手动删除的唯一豁免通道）。
        # ★ 17.4.0：``allow_strip_asset=True`` → **同样整段跳过第 5 类**，但那是「只摘种、
        #   不删文件」的具名通道（见 ``_delete_gate_strip``）——两条通道互不代偿，只共用
        #   「跳不跳第 5 类」这一个开关；下面 1)~4) 四类硬拦在任一取值下都照拦。
        _rest = [h for h in hs if h not in why] if not (allow_asset or allow_strip_asset) else []
        if _rest:
            _led: Dict[str, Any] = {}
            try:
                _led = dict((self._tag_state() or {}).items() or {})
            except Exception:  # noqa: BLE001
                _led = {}
            _groups = None
            for h in _rest:
                rec = _led.get(h) or {}
                # ★ 15.8.5：**在途点播**（state=点播 / taken_by=__ondemand__）尚未结算入库，
                #   只是「将成为资源」——不算库内资产。否则它被 ``_od_assign`` 打上的
                #   ``sub=资源`` 会让「点播移除」被本闸门自己硬拦（15.8.4 引入的死结）。
                #   结算（``_od_release`` → state=静默）后才按资源身份受本闸门保护。
                # ★ 19.16.92：**在途新种**（state=新种 / taken_by=__rss__）同理 —— 它加种时
                #   也被打了 ``sub=资源``，尚未结算入库，不能算库内资产，否则删除被自己硬拦。
                if str(rec.get("state") or "") in (STATE_ONDEMAND, STATE_RSS) \
                        or str(rec.get("taken_by") or "") in (ONDEMAND_TASK_ID, RSS_TASK_ID):
                    continue
                # ★ 15.8.11 同版补丁：**音乐线**（qB 分类=音乐）身份也是「资源」（同点播），
                #   但 Master 口径是「身份标签的要求要跟点播的资源一样 / 支持手动删除**未下完**的
                #   种子」→ 与上面 15.8.5 的在途点播一一对应，**只豁免「下载中」（progress<1）**：
                #   未下完的音乐种必须删得掉（否则身份=资源 → 库内资产 → 死结）；下完即身份=资源，
                #   与其它资源同口径受本闸门保护。
                #   判据取不到 progress（如快照里没有这个种）→ 不豁免，按 fail-closed 走原硬拦。
                _mt = (snap or {}).get(h)
                if is_music_line(_mt):
                    _mp = _mt.get("progress") if isinstance(_mt, dict) \
                        else getattr(_mt, "progress", None)
                    if _mp is not None and float(_mp or 0) < 0.999:
                        continue
                # ★ 15.8.16：未下完（progress<1）= 文件已不在 → 非有效「库内资产」宿主 → 不保护
                #   （删得掉）。此前只对音乐线豁免，这里统一到全部库内资产：
                #   「真正要保护的是数据，未下完的种没数据可保护」（Master 2026-10-11）。
                #   判据取不到 progress → 不豁免，fail-closed 走原硬拦。
                if _mt is not None:
                    _mp = _mt.get("progress") if isinstance(_mt, dict) \
                        else getattr(_mt, "progress", None)
                    if _mp is not None and float(_mp or 0) < 0.999:
                        continue
                try:
                    if is_library_asset(rec):
                        why[h] = "库内资产（已入库，永不删）"
                        continue
                except Exception:  # noqa: BLE001
                    pass
                try:  # 兜底：种子账本没带 in_library 时，回资源库查它所属资源组
                    if _groups is None:
                        _groups = self._tag_groups()
                    gid = _groups.group_of(h)
                    if gid:
                        grp = (_groups.items() or {}).get(gid) or {}
                        if bool((grp.get("library") or {}).get("in_library")):
                            why[h] = "库内资产（已入库，永不删）"
                except Exception:  # noqa: BLE001
                    pass
        return why

    # -------------------- ★ 11.12.0：账单一致性断言 + 删除熔断 --------------------

    def _delete_bill_assert(self, hashes: Iterable[str]) -> "Dict[str, str]":
        """★ 11.12.0 删除前**账单直查**（独立于闸门推导链）。

        闸门（``_delete_gate_detail``）的欠 H&R 判定走 ``_hr_obligation``（资源级、要推）。
        这条**绕开一切推导**：只要 ``hr_bills.json`` 里该种有 ``state∈{active,breached}``
        （=有未结清的 H&R 账单） → 一律硬拦。

        目的：防「闸门推导链被 bug 绕过」——如 2026-10-05 15:08 的事故中，任务路径
        把「qB 虚高做种时长」当成「已达标」而放行删除，直查账单可当场拦下（账单 state 仍 active）。

        返回 ``{hash: 拦截理由}``（未命中不出现）。
        """
        why: "Dict[str, str]" = {}
        if not DELETE_BILL_ASSERT:
            return why
        hs = [str(h or "").strip().lower() for h in (hashes or []) if str(h or "").strip()]
        if not hs:
            return why
        # ★ 19.12.36：**先查「保种类职务」**——迁移（下完即判、欠则摘原任务标挂 H&R 标）
        #   之后，「欠 H&R」在账本上的直接证据就是 ``state=H&R``。这一条独立于
        #   ``_hr_obligation`` 推导链（与闸门第 4 档形成两份互不代偿的证据），
        #   推导链被 bug 绕过时仍能靠职务记录拦住。
        # ★ 19.12.38（职务拆分）：``保种``(STATE_KEEP, __keep__) 与 ``H&R``(STATE_HR,
        #   __hr_host__) 已是**两个**职务。这里必须两条都查 —— 拆开前 keep 的种是靠
        #   「state=保种」这一档被拦的；只改常量不改这里，手动保种的种会当场失去删除保护。
        try:
            _led = dict(self._tag_state().items() or {})
        except Exception:  # noqa: BLE001
            _led = {}
        for h in hs:
            _rec = _led.get(h) or {}
            _st = str(_rec.get("state") or "")
            _site = _rec.get("site") or "站点未知"
            if _st == STATE_HR:
                why.setdefault(h, f"H&R 保种职务（{_site}·未挂满）")
            elif _st == STATE_KEEP:
                why.setdefault(h, f"手动保种职务（{_site}·人工点名，不自动释放）")
        # ★ 15.5.0：未下载完成的种无 H&R 义务 → 不拦（Master 2026-10-07 16:19）。
        #   真值源：qB 快照 progress（读不到 / 不在下载器 → 不豁免，fail-safe）。
        _snap: Dict[str, Any] = {}
        try:
            _snap = self._tag_all_torrents() or {}
        except Exception:  # noqa: BLE001
            _snap = {}
        store = None
        try:
            store = self._hrbills_store()
        except Exception:  # noqa: BLE001
            store = None
        if store is None:
            # ★ 任务 111（HR-03 / F10）：取不到账单存储（异常/未初始化）同样属于 UNKNOWN，
            #   不得等价于「没有账单」放行删除 —— fail-closed 整批拦。
            for h in hs:
                why.setdefault(h, "账单存储不可用（保守拦截 H&R）")
            return why
        for h in hs:
            # ★ 任务 111（HR-03 / F10）：账单存储必须读三态。UNKNOWN（DB 抖动/超时/
            #   读取异常）**不能**当成「没有账单」放行删除 —— 这里 fail-closed 硬拦。
            if hasattr(store, "get_result"):
                try:
                    res = store.get_result(h)
                    from .hrbills import _hr_read_ok  # noqa: WPS433
                except Exception:  # noqa: BLE001
                    res = None
                    _hr_read_ok = None
                if _hr_read_ok is None or str((res or {}).get("status") or "") not in ("found", "absent"):
                    why.setdefault(h, "账单存储不可用（保守拦截 H&R）")
                    continue
                b = res.get("value")
            else:
                # 兼容无三态 API 的旧存储（测试桩/第三方）：异常仍按 UNKNOWN 保守拦；
                # 读成功但无行 = 旧口径的「无账单」，与三态 ABSENT 等价。
                try:
                    b = store.get(h)
                except Exception:  # noqa: BLE001
                    why.setdefault(h, "账单存储不可用（保守拦截 H&R）")
                    continue
            if not (isinstance(b, dict) and str(b.get("state") or "") in ("active", "breached")):
                continue
            # ★ 2026-10-10：对齐 ``_hr_obligation`` —— **只有明确 H&R 规则才算欠**；
            #   rule=unknown 不拦（否则会与保护/迁移口径矛盾，形成“删不掉”的死循环）。
            from .hrbills import RULE_SITE_HR, RULE_HIT_AND_RUN
            if str(b.get("rule") or "") not in (RULE_SITE_HR, RULE_HIT_AND_RUN):
                continue
            # ★ 15.5.0/15.5.1：未达完成度的种无 H&R 义务 → 不拦。
            #   阈值 = 站点覆盖 > 全局默认；真值源 = qB 快照 progress
            #   （读不到 / 不在下载器 → 不豁免，fail-safe）。
            _t = _snap.get(h)
            if _t is not None:
                try:
                    if hr_incomplete(_t, hr_complete_ratio_of(self, str(b.get("site") or ""))):
                        continue
                except Exception:  # noqa: BLE001
                    pass
            # ★ 19.12.36：``setdefault`` —— 已按「保种职务」拦下的保留原理由（更直接）
            why.setdefault(h, (f"欠 H&R 账单（直查 state={b.get('state')}·rule={b.get('rule')}·"
                               f"site={b.get('site')}）"))
        return why

    def _delete_breaker_check(self, hashes: Iterable[str], delete_file: bool = False,
                              reason: str = "", source: str = "") -> "tuple":
        """★ 11.12.0 删除熔断：滚动窗口内删除数超阈 → 阻断整批 + 报警（fail-closed）。

        返回 ``(blocked_set, info_dict)``。设计要点：
          - **窗口计数**：模块级滚动队列记录最近 ``DELETE_BREAKER_WINDOW_S`` 秒内实际放行的
            删除时间戳（热重载会重置——可接受，只影响极端边界）；
          - **预估**：``window_count + len(本批) > MAX`` → 熔断；
          - **预占 + 事后校准**（★ 19.10.5）：未超阈时先按放行量**预占**额度（防并发超发），
            返回 ``info["ticket"]``；``delete_torrents`` 真删完后调
            ``_delete_breaker_settle(ticket, 实删数)`` **归还**未消耗的部分；
          - **报警**：一旦熔断，写 ``delete_breaker.json``（审计）+ 返回 ``tripped=True``；
          - **fail-closed**：本函数抛异常时由调用方（``delete_torrents``）全阻断。

        仅防「失控循环 / 同一轮删爆」这类 bug 形态；正常批量删（≤阈）不受影响。
        """
        import time as _t
        info: "Dict[str, Any]" = {"enabled": bool(DELETE_BREAKER_ENABLED),
                                  "window_s": float(DELETE_BREAKER_WINDOW_S),
                                  "max": int(DELETE_BREAKER_MAX), "tripped": False}
        hs = [str(h or "").strip().lower() for h in (hashes or []) if str(h or "").strip()]
        now = _t.time()
        win = float(DELETE_BREAKER_WINDOW_S)
        # ★ 19.10.5：「过期清理 → 计数 → 判定 → 预占」四步必须在同一把锁内完成。
        #   拆开会有竞态：两线程同时读到 window_count=25、各批 5 个 → 双双放行 → 实删 35 > 30。
        #   锁内只有 deque/dict 操作（微秒级），**不含**任何网络 IO；
        #   ``_breaker_audit`` 要写文件，特意挪到锁外。
        _ticket = 0
        with _DELETE_WINDOW_LOCK:
            while _DELETE_WINDOW and (now - _DELETE_WINDOW[0]) > win:
                _DELETE_WINDOW.popleft()
            info["window_count"] = len(_DELETE_WINDOW)
            if not DELETE_BREAKER_ENABLED or not hs:
                return set(), info
            if (len(_DELETE_WINDOW) + len(hs)) > int(DELETE_BREAKER_MAX):
                info["tripped"] = True
                info["reason"] = (f"滚动窗口 {win:.0f}s 内删除数将达 "
                                  f"{len(_DELETE_WINDOW) + len(hs)} > 上限 {DELETE_BREAKER_MAX}")
            else:
                # 预占（真正删完后由 delete_torrents 按实删数归还多余部分）
                _DELETE_WINDOW.extend([now] * len(hs))
                _ticket = _delete_window_ticket(now, len(hs))
        if _ticket == 0:
            # 熔断 / 未启用 / 空批 → 没有预占，无需票根
            if not info.get("tripped"):
                return set(), info
            try:
                self._breaker_audit(info, hs, reason, source)
            except Exception:  # noqa: BLE001
                pass
            return set(hs), info
        info["ticket"] = _ticket
        return set(), info

    def _delete_breaker_settle(self, ticket: Any, actually_deleted: int) -> int:
        """★ 19.10.5 熔断补记入口：``downloader_ops.delete_torrents`` 删完后回调。

        与 ``_delete_breaker_check`` 走**同一款鸭子类型通道**（``getattr(self, ...)``），
        两侧都不需要互相 import。

        返回归还条数。**任何异常一律吞掉并返回 0**：熔断记账绝不能影响删种结果。
        """
        try:
            return int(_delete_window_settle(ticket, actually_deleted) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _breaker_audit(self, info: "Dict[str, Any]", hashes: "List[str]",
                       reason: str, source: str) -> None:
        """熔断审计：<data_dir>/delete_breaker.json（只记最近若干次，滚动保留）。"""
        try:
            store = getattr(self, "_store", None)
            d = getattr(store, "data_dir", None) or self.get_data_path()
        except Exception:  # noqa: BLE001
            d = None
        if d is None:
            return
        p = d / "delete_breaker.json"
        try:
            hist = _json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
            if not isinstance(hist, list):
                hist = []
        except Exception:  # noqa: BLE001
            hist = []
        hist.append({"ts": _time.strftime("%Y-%m-%d %H:%M:%S"), "reason": reason,
                     "source": str(source or ""), "count": len(hashes),
                     "hashes": [str(h)[:40] for h in list(hashes)[:50]],
                     "detail": str(info.get("reason") or "")})
        hist = hist[-50:]
        try:
            p.write_text(_json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def _deletions_log_path(self):
        """JSONL 兜底路径（★ 19.0.0：真值源已是 ``mf_deletions`` 表，此文件仅离线降级时写）。"""
        try:
            store = getattr(self, "_store", None)
            d = getattr(store, "data_dir", None)
            if d is None:
                d = self.get_data_path()
            return (d / "deletions.jsonl") if d is not None else None
        except Exception:  # noqa: BLE001
            return None

    def _deletions_write_pg(self, rows: List[Dict[str, Any]]) -> bool:
        """把删除台账行写进 ``mf_deletions`` 表（真值源）。

        返回 False = 没写进（离线无 DB / PG 异常）→ 调用方回退 JSONL。
        记账不能影响删种本身：一切异常都吞掉。
        """
        try:
            from .. import db as mfdb  # noqa: WPS433
        except Exception:  # noqa: BLE001
            return False
        if not mfdb.db_available():
            return False
        try:
            now = _time.time()
            sess = mfdb.db_session()
            if sess is None:
                return False
            with sess:
                for r in rows:
                    sess.add(mfdb.DeletionRow(
                        ts=str(r.get("ts") or ""),
                        at=now,
                        hash=str(r.get("hash") or "").strip().lower(),
                        site=str(r.get("site") or "")[:200],
                        title=str(r.get("title") or "")[:400],
                        source=str(r.get("source") or "")[:120],
                        reason=str(r.get("reason") or "")[:200],
                        delete_file=bool(r.get("delete_file")),
                        ok=bool(r.get("ok")),
                        blocked=bool(r.get("blocked")),
                        blocked_by=str(r.get("blocked_by") or "")[:60],
                        err=str(r.get("err") or ""),
                    ))
                sess.commit()
            return True
        except Exception:  # noqa: BLE001
            return False

    def _delete_log_cb(
        self,
        hashes: Iterable[str],
        delete_file: bool,
        reason: str,
        source: str,
        error: Any,
        blocked: Iterable[str],
        blocked_by: str = "",
    ) -> None:
        """统一删除台账回调（由 ``DownloaderAdapter.delete_torrents`` 调用）。

        ★ 19.0.0：真值源 = ``mf_deletions`` 表（PG）；离线无 DB 时回退 ``deletions.jsonl``。
        每行一条。失败静默 —— 记账不能影响删种本身。
        ``blocked_by``：阻断原因分类（如 ``"gate_error"`` = 闸门缺失/异常触发的 fail-closed 全阻断）。
        """
        try:
            ts = _time.strftime("%Y-%m-%d %H:%M:%S")
            _src = str(source or "").strip() or self._delete_caller_source()
            _rsn = str(reason or "").strip()
            _err = str(error or "").strip()
            _bby = str(blocked_by or "").strip()
            title = ""
            rows = []
            _hs = [str(h or "").strip().lower() for h in (hashes or []) if str(h or "").strip()]
            _blk = [str(h or "").strip().lower() for h in (blocked or []) if str(h or "").strip()]
            # 标题/站点：顺带补上，方便直接读
            _meta = {}
            try:
                snap = self._tag_all_torrents() or {}
                ledger = dict(self._tag_state().items() or {})
                for h in set(_hs) | set(_blk):
                    t = snap.get(h)
                    if t is not None:
                        title = str(getattr(t, "title", "") or getattr(t, "name", "") or "")
                    rec = ledger.get(h) or {}
                    _meta[h] = {
                        "site": str(rec.get("site") or ""),
                        "title": title[:80],
                    }
            except Exception:  # noqa: BLE001
                pass
            for h in _hs:
                rows.append({
                    "ts": ts, "hash": h, "site": (_meta.get(h) or {}).get("site", ""),
                    "title": (_meta.get(h) or {}).get("title", ""),
                    "source": _src, "reason": _rsn, "delete_file": bool(delete_file),
                    "ok": True, "blocked": False, "err": _err, "blocked_by": _bby,
                })
            for h in _blk:
                rows.append({
                    "ts": ts, "hash": h, "site": (_meta.get(h) or {}).get("site", ""),
                    "title": (_meta.get(h) or {}).get("title", ""),
                    "source": _src, "reason": _rsn, "delete_file": bool(delete_file),
                    "ok": False, "blocked": True, "err": "", "blocked_by": _bby,
                })
            if not rows:
                return
            # ★ 19.0.0：先写 PG 真值源；写不进（离线/异常）→ 回退 JSONL（降级不丢账）。
            if self._deletions_write_pg(rows):
                return
            _path = self._deletions_log_path()
            if _path is None:
                return
            try:
                _path.parent.mkdir(parents=True, exist_ok=True)
            except Exception:  # noqa: BLE001
                pass
            with open(_path, "a", encoding="utf-8") as f:
                f.write("\n".join(_json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _delete_caller_source() -> str:
        """从调用栈推断删除来源 ``模块.函数``（调用方没传 source 时的兜底）。

        跳过 downloader_ops 自身与 threading 包装帧，取第一个「魔流插件内」的调用帧。
        """
        try:
            f = _sys._getframe(1)  # noqa: SLF001
            _skip = ("downloader_ops", "deletegate")
            while f is not None:
                mod = str(f.f_globals.get("__name__", ""))
                fn = str(f.f_code.co_name)
                if "magicflow" in mod and not any(s in mod for s in _skip):
                    short = mod.split("magicflow")[-1].lstrip(".")
                    return f"{short or 'magicflow'}.{fn}"
                f = f.f_back
        except Exception:  # noqa: BLE001
            pass
        return "unknown"


# ---------------------------------------------------------------------------
# ★ 11.12.0 删除熔断：模块级滚动窗口（进程内，热重载重置）
# ---------------------------------------------------------------------------
import collections as _collections

_DELETE_WINDOW = _collections.deque()  # 元素：实际放行删除的时间戳（float）

# ---------------------------------------------------------------------------
# ★ 19.10.5 熔断补记：预占 → 事后按实删数校准
#
# 机制：``_delete_breaker_check`` 通过时「预占」len(hs) 个时间戳（防并发超发），
#       ``delete_torrents`` 真正删完后用票根「归还」未消耗掉的部分（防计数虚高）。
# 锁：只保护 deque/dict 操作（微秒级），**不含**任何网络 IO。
# ---------------------------------------------------------------------------
_DELETE_WINDOW_LOCK = _threading.Lock()
#: 预占票根：ticket_id -> [ts, ...]（本次调用预占的时间戳，用于事后归还）
_DELETE_WINDOW_TICKETS: "Dict[int, List[float]]" = {}
_DELETE_TICKET_SEQ = [0]


def _delete_window_ticket(now: float, n: int) -> int:
    """登记预占票根（**调用方必须已持有 ``_DELETE_WINDOW_LOCK``**）。

    返回 ticket id（>0）。顺带清掉窗口外的未结算票（调用方崩了没走 settle 的情况），
    防止 ``_DELETE_WINDOW_TICKETS`` 无限增长。
    """
    _DELETE_TICKET_SEQ[0] += 1
    _ticket = _DELETE_TICKET_SEQ[0]
    _DELETE_WINDOW_TICKETS[_ticket] = [now] * n
    for _k in [k for k, v in _DELETE_WINDOW_TICKETS.items()
               if v and (now - v[-1]) > float(DELETE_BREAKER_WINDOW_S)]:
        _DELETE_WINDOW_TICKETS.pop(_k, None)
    return _ticket


def _delete_window_settle(ticket: Any, actually_deleted: int) -> int:
    """按**实删数**归还预占额度。返回归还条数。

    - **幂等**：``pop`` 拿票根，同一 ticket 重复调用只有第一次生效；
    - ticket 为 0 / 非法 / 已结算 / 查不到 → 返回 0，无任何副作用；
    - 只按「实删」占位：被 gate/bill 拦下的、删除失败的、整批异常的，一律归还。
    """
    try:
        _t = int(ticket or 0)
    except (TypeError, ValueError):
        return 0
    if _t <= 0:
        return 0
    with _DELETE_WINDOW_LOCK:
        _ts = _DELETE_WINDOW_TICKETS.pop(_t, None)
        if not _ts:
            return 0
        _kept = min(len(_ts), max(0, int(actually_deleted or 0)))
        _back = len(_ts) - _kept
        for _v in (_ts[_kept:] if _back > 0 else []):
            try:
                _DELETE_WINDOW.remove(_v)
            except ValueError:      # 已被过期清理带走 → 少还一条，无害
                break
        # ★ 口径打点（一行，便于 grep 聚合；用于后续按分布定 DELETE_BREAKER_MAX）
        try:
            logger.info(f"[删除口径] applied={len(_ts)} deleted={_kept} "
                        f"returned={_back} window={len(_DELETE_WINDOW)}")
        except Exception:  # noqa: BLE001
            pass
        return _back

