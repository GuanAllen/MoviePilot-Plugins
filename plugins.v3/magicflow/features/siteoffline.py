# -*- coding: utf-8 -*-
"""魔流 · siteoffline —— 站点软下线（数据全留，只停调度、不告警，可一键恢复）。

场景：某站长期挂掉（如聆音 HTTP 522 / 监护室病危），不想删站也不想每天被签到失败刷屏。
动作：
  1. 站点标记 offline（存 KV，不碰 MP 站点、不删任何配置）；
  2. 该站名下刷流任务自动切 `stopped`（= 遣散，种子逐个分诊：欠 H&R 的交 __hr_host__
     保种宿主继续挂，其余退回静默池并 **pause 暂停**——静默池本意就是暂停不上传，
     不刷流不告警；200KB/s 是挂种档限速，与静默池无关）；
  3. 该站未结 H&R 账单自动作废（留 void 墓碑，理由 `site_offline`）；
  4. 签到 / 登录跳过该站（记 skipped，不进失败数、不告警、不排重试）；
  5. 恢复时清标记，并把第 2 步改停的任务恢复成原运行状态。

一切「数据留着」：任务配置、订阅、账单（墓碑）、种子都在；只有调度被暂停。
"""

import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from app.schemas import Response

from ..common import RUN_MODE_RUNNING, RUN_MODE_STOPPED, enabled_of_run_mode, run_mode_of

SITE_OFFLINE_KEY = "site_offline_v1"     # { "<site_id>": {site_id, domain, name, since, reason, prev_modes} }
_BILL_ALIVE = ("pending", "active", "breached")


def _host_of(url: Any) -> str:
    try:
        h = (urlparse(str(url or '')).hostname or '').strip().lower()
        if h:
            return h
    except Exception:  # noqa: BLE001
        pass
    s = str(url or '').strip().lower()
    if '://' in s:
        s = s.split('://', 1)[1]
    return s.split('/', 1)[0].split(':', 1)[0]


def _registrable(host: str) -> str:
    parts = [p for p in str(host or '').split('.') if p]
    return '.'.join(parts[-2:]) if len(parts) >= 2 else str(host or '')


def _same_site(a: Any, b: Any) -> bool:
    ha, hb = _host_of(a), _host_of(b)
    if not ha or not hb:
        return False
    if ha == hb:
        return True
    ra, rb = _registrable(ha), _registrable(hb)
    return bool(ra and ra == rb)


class SiteOfflineMixin:
    """站点软下线：标记 / 列表 / 恢复。"""

    # ---------------------------------------------------------------- 存储
    def _offline_map(self) -> Dict[str, Any]:
        try:
            data = self.get_data(SITE_OFFLINE_KEY)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _save_offline_map(self, m: Dict[str, Any]) -> None:
        try:
            self.save_data(key=SITE_OFFLINE_KEY, value=dict(m or {}))
        except Exception as err:  # noqa: BLE001
            try:
                self._log(f'站点下线状态保存失败：{err}', 'warning')
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- 判据
    def _filter_offline_rows(self, rows: Any) -> List[Dict[str, Any]]:
        """从站点行里剔掉已下线站（给 ``core._list_sites`` 用：一次读 KV，不逐行读）。

        行形如 ``{id, name, domain}``（``envops.list_sites`` 口径）；也兼容
        ``{site_id, ...}``。按 id 命中优先，其次按域名（含注册域）比对。
        """
        out: List[Dict[str, Any]] = list(rows or [])
        try:
            m = self._offline_map()
        except Exception:  # noqa: BLE001
            return out
        if not m:
            return out
        keep: List[Dict[str, Any]] = []
        for r in out:
            if not isinstance(r, dict):
                keep.append(r)
                continue
            sid = r.get('id')
            if sid is None:
                sid = r.get('site_id')
            sid_s = str(sid if sid is not None else '').strip()
            dom = str(r.get('domain') or '')
            hit = bool(sid_s) and sid_s in m
            if not hit and dom:
                hit = any(_same_site(dom, (v or {}).get('domain')) for v in m.values())
            if not hit:
                keep.append(r)
        return keep

    def _drop_offline_ids(self, ids: Any) -> List[int]:
        """从 site_id 列表里剔掉已下线站（点播/音乐这类「显式传站点集」的入口用）。

        显式 ``site_ids`` 不走 ``_list_sites()``，所以单独过一道闸，避免前端缓存里
        残留的旧 id 仍然去查死站。
        """
        out: List[int] = []
        try:
            m = self._offline_map()
        except Exception:  # noqa: BLE001
            m = {}
        off = set(str(k) for k in (m or {}).keys())
        for x in (ids or []):
            try:
                i = int(x)
            except (TypeError, ValueError):
                continue
            if i and str(i) not in off:
                out.append(i)
        return out

    def _invalidate_options_cache(self) -> None:
        """下线/恢复后清掉 ``/status`` 的站点下拉缓存（OPTIONS_TTL=300s），
        否则前端要等 5 分钟才看不到/看得到该站。"""
        try:
            self._options_cache = None
        except Exception:  # noqa: BLE001
            pass
        # 认领整页进 Redis 缓存（键含版本+代际）：不抬代际，下线后仍会显示旧站点行
        try:
            bump = getattr(self, '_claim_state_bump', None)
            if callable(bump):
                bump()
        except Exception:  # noqa: BLE001
            pass

    def site_is_offline(self, site_id: Any = None, domain: Any = '') -> bool:
        """该站是否已下线。site_id 优先，其次按域名（含注册域）匹配。"""
        m = self._offline_map()
        if not m:
            return False
        sid = str(site_id if site_id is not None else '').strip()
        if sid and sid in m:
            return True
        dom = str(domain or '').strip()
        if dom:
            for rec in m.values():
                if _same_site(dom, (rec or {}).get('domain')):
                    return True
        return False

    # ---------------------------------------------------------------- 列表
    def get_site_offline(self) -> Response:
        """站点 + 下线状态的看板数据（只读）。"""
        try:
            m = self._offline_map()
            sites = self._list_sites_all() if callable(getattr(self, '_list_sites_all', None)) else []
            rows: List[Dict[str, Any]] = []
            for s in (sites or []):
                if not isinstance(s, dict):
                    continue
                sid = str(s.get('id') or s.get('site_id') or '')
                dom = str(s.get('domain') or '')
                rec = m.get(sid) or None
                if not rec and dom:
                    for v in m.values():
                        if _same_site(dom, (v or {}).get('domain')):
                            rec = v
                            break
                rows.append({
                    'site_id': sid,
                    'site_name': str(s.get('name') or ''),
                    'domain': dom,
                    'offline': bool(rec),
                    'since': (rec or {}).get('since') or 0,
                    'since_text': time.strftime('%Y-%m-%d %H:%M', time.localtime(float((rec or {}).get('since') or 0)))
                                  if rec and (rec or {}).get('since') else '',
                    'reason': str((rec or {}).get('reason') or ''),
                })
            rows.sort(key=lambda r: (not r['offline'], r['site_name']))
            return Response(success=True, data={
                'items': rows,
                'total': len(rows),
                'offline_count': sum(1 for r in rows if r['offline']),
            })
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f'站点下线状态读取失败：{err}')

    # ---------------------------------------------------------------- 下线
    def set_site_offline(self, site_id: str = "", reason: str = "") -> Response:
        """站点软下线：停任务（遣散种子退静默）+ 作废未结 H&R 账单 + 记标记。数据全留。"""
        try:
            sid = str(site_id or '').strip()
            if not sid:
                return Response(success=False, message='缺少 site_id')
            site = self._get_site(int(sid)) if str(sid).isdigit() else None
            if not site:
                return Response(success=False, message='站点不存在')
            dom = str(getattr(site, 'domain', '') or '')
            name = str(getattr(site, 'name', '') or dom or sid)

            # 1) 该站刷流任务 → stopped（记原状态供恢复），并逐个遣散种子退静默
            # ★ 19.17.26：重复下线时不能把「原运行状态」覆盖成 stopped（否则恢复只能回到
            #   停用）。已有记录里的 prev_modes 优先，只补新出现的任务。
            m0 = self._offline_map()
            old_rec = m0.get(sid) or {}
            old_prev = dict((old_rec or {}).get('prev_modes') or {})
            prev_modes: Dict[str, str] = {}
            settled = 0
            touched = False
            for t in list(getattr(self, '_task_configs', {}).values()):
                if str(getattr(t, 'site_id', '')) != sid:
                    continue
                mode = run_mode_of(t)
                tid = str(getattr(t, 'id', ''))
                if mode != RUN_MODE_STOPPED:
                    prev_modes[tid] = mode
                else:
                    # ★ 19.17.27：任务本来就已经停着（上一次下线没恢复干净）时，别把
                    #   stopped 当「原运行状态」存下来 —— 存空串（未知），恢复时回落 running。
                    prev_modes[tid] = str(old_prev.get(tid) or '')
                if mode != RUN_MODE_STOPPED:
                    t.run_mode = RUN_MODE_STOPPED
                    t.enabled = False
                    touched = True
                try:
                    info = self._tag_settle_idle(t) or {}
                    settled += int(info.get('settled') or 0)
                except Exception:  # noqa: BLE001
                    pass
            if touched:
                try:
                    self._save_config()
                    self._refresh_scheduler()
                except Exception as err:  # noqa: BLE001
                    self._log(f'下线站点后刷新调度失败：{err}', 'warning')

            # 2) 该站未结 H&R 账单 → 作废（留墓碑，理由 site_offline）
            voided = 0
            try:
                store = self._hrbills_store()
                bills = store.all() if callable(getattr(store, 'all', None)) else {}
                for h, b in (bills or {}).items():
                    if not isinstance(b, dict):
                        continue
                    if str(b.get('state') or '') not in _BILL_ALIVE:
                        continue
                    if not _same_site(str(b.get('site') or ''), dom):
                        continue
                    res = self._hrbills_void(str(h), 'site_offline', evidence={'site_id': sid, 'domain': dom})
                    if res and not (isinstance(res, dict) and res.get('error')):
                        voided += 1
            except Exception as err:  # noqa: BLE001
                self._log(f'下线站点作废 H&R 账单失败：{err}', 'warning')

            # 3) 记标记（复用开头读到的 m0/old_rec，避免二次读 KV 覆盖并发写入）
            m = self._offline_map()
            old = old_rec or (m.get(sid) or {})
            m[sid] = {
                'site_id': sid,
                'domain': dom,
                'name': name,
                'since': float(old.get('since') or time.time()),
                'reason': str(reason or '').strip()[:200],
                'prev_modes': prev_modes,
            }
            self._save_offline_map(m)
            self._invalidate_options_cache()
            # ★ 19.17.27：任务状态是「结构性变更」，必须丢 /status 旧快照，
            #   否则前端仍显示下线前的任务状态（恢复后同样处理）。
            try:
                if callable(getattr(self, '_invalidate_summary', None)):
                    self._invalidate_summary(drop=True)
            except Exception:  # noqa: BLE001
                pass
            return Response(success=True, message=(
                f'{name} 已下线：停用任务 {len(prev_modes)} 个、遣散种子 {settled} 个、'
                f'作废 H&R 账单 {voided} 条（配置与种子均保留）'), data={
                    'site_id': sid, 'domain': dom, 'tasks': len(prev_modes),
                    'settled': settled, 'voided': voided})
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f'站点下线失败：{err}')

    # ---------------------------------------------------------------- 恢复
    def set_site_online(self, site_id: str = "") -> Response:
        """恢复站点：清标记，并把下线时改停的任务恢复成原运行状态。"""
        try:
            sid = str(site_id or '').strip()
            m = self._offline_map()
            rec = m.pop(sid, None)
            if not rec:
                # 兼容按域名存/按 id 查的错位：扫一遍域名
                site = self._get_site(int(sid)) if str(sid).isdigit() else None
                dom = str(getattr(site, 'domain', '') or '') if site else ''
                for k, v in list(m.items()):
                    if dom and _same_site(dom, (v or {}).get('domain')):
                        rec = m.pop(k)
                        break
            if not rec:
                return Response(success=False, message='该站未处于下线状态')
            restored = 0
            skipped = 0
            modes: Dict[str, str] = dict(rec.get('prev_modes') or {})
            # ★ 19.17.27 兜底：旧记录可能漏项或为空（下线时任务本来就停着，prev 改记空串）。
            #   把该站现有任务全部纳入；状态未知或 stopped 一律按「恢复运行」处理 ——
            #   「站点上线」的语义就是把该站调度还回来；真要停用，上线后再单独停。
            try:
                for t in list(getattr(self, '_task_configs', {}).values()):
                    if str(getattr(t, 'site_id', '')) != sid:
                        continue
                    tid = str(getattr(t, 'id', '') or '')
                    if tid and tid not in modes:
                        modes[tid] = ''
            except Exception as err:  # noqa: BLE001
                self._log(f'恢复站点时枚举任务失败：{err}', 'warning')
            for tid, mode in modes.items():
                t = self._get_task_config(str(tid)) if callable(getattr(self, '_get_task_config', None)) else None
                if not t:
                    skipped += 1
                    continue
                want = str(mode or '').strip()
                if not want or want == RUN_MODE_STOPPED:
                    want = RUN_MODE_RUNNING
                t.run_mode = want
                t.enabled = enabled_of_run_mode(want)
                restored += 1
            if restored:
                try:
                    self._save_config()
                    self._refresh_scheduler()
                except Exception as err:  # noqa: BLE001
                    self._log(f'恢复站点后刷新调度失败：{err}', 'warning')
            self._save_offline_map(m)
            self._invalidate_options_cache()
            try:
                if callable(getattr(self, '_invalidate_summary', None)):
                    self._invalidate_summary(drop=True)
            except Exception:  # noqa: BLE001
                pass
            name = str((rec or {}).get('name') or sid)
            try:
                self._log(f'站点上线：{name} 任务恢复 {restored} 个（未找到 {skipped} 个）', 'info')
            except Exception:  # noqa: BLE001
                pass
            return Response(success=True,
                            message=f'{name} 已恢复上线（任务恢复 {restored} 个；H&R 账单需自行复核）')
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f'站点恢复失败：{err}')
