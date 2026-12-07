# -*- coding: utf-8 -*-
"""魔流 · live —— 站点监控（可达性、流量兜底、下载中干预）。

（由原 `__init__.py` 拆分为 mixin，逐字搬运，行为不变。）
"""

import time
from datetime import datetime
from typing import Any, Dict, List, Optional


from app.schemas import Response
from app.sdk.logging import logger

from .. import envops
from ..common import SITE_FORMULA_STALE_MAX
from ..live_stats import title_match
from ..persistence import OperationItem
#   ★ 19.10.7：本模块唯一会「产生副作用」的 debug 端点（/debug/sitecap?probe=true）
#      必须过与 debug 面同一道写门，否则「清单说这条会写、代码却不过门」的旧毛病会换这里复现。
#      debug.py 不 import 本模块，顶层导入无环。
from .debug import _dbg_guard_write
from ..sitecap import (
    SiteCap,
    SiteCapRegistry,
    norm_domain,
)
from ..sitestore import get_site_store, slot_callbacks


from ..common import (
    SILENT_HOST_TASK_ID,
    LIVE_AGENT_WAIT_S,
    LIVE_ALERT_COOLDOWN_MIN,
    LIVE_DOWNLOAD_ALERT_MB,
    LIVE_INTERVAL_MINUTES,
    LIVE_RATIO_TARGET,
    enabled_of_run_mode,
    RUN_MODE_SEEDING,
    task_is_running,
    run_mode_of,
)


class LiveMixin:
    """live 功能集（原 MagicFlow 方法原样搬入）。"""

    # ---------------------------------------------------------
    # 站点实时数据 + 站点流量监控
    #   MoviePilot 的站点账号数据靠它自己的「站点数据刷新」(默认 6h)写库 → 魔流拿它做
    #   决策(任务目标达标 / 救号分享率 / 兑换提醒 / 下载量异常)太滞后。这里直连站点用户栏
    #   拿实时值(站点级缓存 + single-flight,抓不到回退 MP 数据),并监控「下载量在涨」。
    # ---------------------------------------------------------
    def _live_site_name(self, site_id: int) -> str:
        try:
            site = self._get_site(int(site_id))
        except Exception:  # noqa: BLE001
            site = None
        if not site:
            return f"站点 {site_id}"
        return str(
            getattr(site, "name", "") or getattr(site, "domain", "") or f"站点 {site_id}"
        ).strip() or f"站点 {site_id}"

    def _live_sites(self, enabled_only: bool = False, only_site_id: int = 0,
                    include_all: bool = False) -> Dict[int, Dict[str, Any]]:
        """收集站点（含各任务本地托管数）。

        - `enabled_only=True`:只取「在跑」的任务（运行中 + 做种中；只有 stopped 跳过），供监控 worker 用，避免打闲置站点。
        - `only_site_id`:只要指定站点(供前端只看当前任务站点)。
        - `include_all=True`:★ 2026-11-28 —— 站点信息不该跟任务挂钩。除任务站外，
          把 MP 已配站点全部补进来（`tasks=[]`）。**只给人看的 `/live` 用**；
          `live_watch` 走 `enabled_only=True`，不因此多打闲置站点。
        """
        out: Dict[int, Dict[str, Any]] = {}
        # 19.17.26：已软下线站不出现在实时站点清单（简历 / 站点流量）。它的任务是我们
        #   主动留着的（数据全留），不能因此又把站拉回列表。
        try:
            _off_fn = getattr(self, '_offline_map', None)
            _off = _off_fn() if callable(_off_fn) else {}
        except Exception:  # noqa: BLE001
            _off = {}
        _off_ids = set(str(k) for k in (_off or {}).keys())
        try:
            stats_by_id = self._runtime_stats_bulk(list(self._task_configs.values()))
        except Exception:  # noqa: BLE001
            stats_by_id = {}
        for task in self._task_configs.values():
            # ★ X11：不再用派生字段 enabled，一律走契约①的访问器。
            _mode = run_mode_of(task)
            if enabled_only and _mode == "stopped":
                continue
            try:
                sid = int(getattr(task, "site_id", 0) or 0)
            except (TypeError, ValueError):
                sid = 0
            if not sid or (only_site_id and sid != int(only_site_id)):
                continue
            if _off_ids and str(sid) in _off_ids:
                continue
            item = out.setdefault(
                sid,
                {
                    "site_id": sid,
                    "site_name": self._live_site_name(sid),
                    "local_managed": 0,
                    "has_running": False,
                    "tasks": [],
                },
            )
            managed = int((stats_by_id.get(task.id) or {}).get("seeding_count", 0) or 0)
            item["local_managed"] += managed
            item["tasks"].append(
                {
                    "id": task.id,
                    "name": task.name,
                    "managed": managed,
                    "running": _mode == "running",
                }
            )
            if _mode == "running":
                item["has_running"] = True
        # ★ 15.16.1：显式指定站点时（站点报表弹窗「站点流量」块 / AI `/agent/live?site_id=`），
        #   即使该站**没有魔流任务**也要能取其实时账号数据 —— 采集层本就支持按 site_id 直连，
        #   此前只遍历 `_task_configs` → 无任务的站（如大青虫）永远取不到数。
        if only_site_id and int(only_site_id) not in out:
            sid = int(only_site_id)
            try:
                _name = self._live_site_name(sid)
            except Exception:  # noqa: BLE001
                _name = ""
            if _name:
                out[sid] = {
                    "site_id": sid,
                    "site_name": _name,
                    "local_managed": 0,
                    "has_running": False,
                    "tasks": [],
                }
        # ★ 2026-11-28：只要 MP 里有这个站，/live 就该有它 —— 不再要求「有魔流任务」。
        #   无任务的站 `tasks=[]`、`local_managed=0`，实时数据交给采集层按 sid 直取。
        if include_all:
            try:
                all_sites = self._list_sites() or []
            except Exception:  # noqa: BLE001
                all_sites = []
            for s in all_sites:
                try:
                    sid = int((s or {}).get("id") or 0)
                except (TypeError, ValueError):
                    sid = 0
                if not sid:
                    continue
                if only_site_id and sid != int(only_site_id):
                    continue
                if sid in out:
                    continue
                name = str((s or {}).get("name") or (s or {}).get("domain") or "").strip()
                out[sid] = {
                    "site_id": sid,
                    "site_name": name or self._live_site_name(sid),
                    "local_managed": 0,
                    "has_running": False,
                    "tasks": [],
                }
        return out

    def _hd_apikey(self, site_id: int) -> str:
        try:
            site = self._get_site(int(site_id))
            pk = str(getattr(site, "apikey", "") or "").strip()
            if pk:
                return pk
        except Exception:  # noqa: BLE001
            pass
        try:
            return str(self._cred_get(int(site_id), "apikey") or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _hd_api_json(self, site_id: int, path: str) -> Optional[Dict[str, Any]]:
        """HDDolby 官方 API 取 JSON（该站抓页面要过盾，只有 API 能稳定读数据）。

        URL 入口由 ``envops.hd_api_base`` 决定（换域名后 API 从 ``api.*`` 搬到主站，
        见 19.11.5）；无域名 / 无 apikey / 非 200 / 解析失败一律返回 ``None``，
        由调用方决定降级，**不抛**。
        """
        import json as _json
        from app.sdk.network import RequestUtils  # noqa: WPS433

        try:
            site = self._get_site(int(site_id))
            dom = str(getattr(site, "domain", "") or "").strip().lower()
            key = self._hd_apikey(site_id)
            if not dom or not key:
                return None
            cli = RequestUtils(headers={"x-api-key": key, "Accept": "application/json"}, timeout=15)
            # ★ 19.11.5：API 入口收进 envops（HDDolby 换域名后 API 从 api.* 搬到主站）
            r = cli.get_res(envops.hd_api_base(site, dom) + "/" + str(path or "").lstrip("/"))
            if int(getattr(r, "status_code", 0) or 0) != 200:
                return None
            return _json.loads(getattr(r, "text", "") or "{}")
        except Exception:  # noqa: BLE001
            return None

    def _live_hd_api(self, site_id: int) -> Dict[str, Any]:
        """HDDolby：走官方 API（x-api-key），不用 cookie。"""
        d = self._hd_api_json(site_id, "api/v1/user/data") or {}
        rows = d.get("data") or []
        if d.get("status") != 0 or not rows:
            return {}
        u = rows[0]
        try:
            up = float(u.get("uploaded") or 0)
            down = float(u.get("downloaded") or 0)
            bonus = float(u.get("seedbonus") or 0)
            # ★ 19.12.7：`sebonus` 是**做种积分总额**（= 考核要的那个 10000），
            #   不是「每小时」。以前直接塞给 bonus_per_hour → 界面「时魔」显示 3690/h，
            #   纯属编造。站点 API 没有时魔字段 → 老老实实 None（读不到就是读不到）。
            bph = None
        except (TypeError, ValueError):
            return {}
        seed_n = 0
        seed_size = 0.0
        peers = self._hd_api_json(site_id, "api/v1/user/peers") or {}
        if peers.get("status") == 0:
            for p in peers.get("data") or []:
                seed_n += 1
                try:
                    seed_size += float(p.get("size") or 0)
                except (TypeError, ValueError):
                    pass
        dom = ""
        _api_base = ""
        try:
            _site_obj = self._get_site(int(site_id))
            dom = str(getattr(_site_obj, "domain", "") or "")
            _api_base = envops.hd_api_base(_site_obj, dom)
        except Exception:  # noqa: BLE001
            dom = ""
        # ★ 19.7.83：新手考核按数据推算（不再写死）
        #   下载量 = downloaded/1024³；做种积分 = sebonus；
        #   上传量 = API uploaded；
        #   做种率 = 做种体积 / 站点下载量（★ 19.12.7 修）。
        # ★ 19.12.7：做种率此前一律记 None → 恒判「未通过」，与站点实测相反
        #   （高清杜比页面明写「做种率：已通过」）。分母不能用 qB 的 downloaded
        #   （含其它 tracker 流量），但**站点 API 的 downloaded 本身就是站点口径**，
        #   做种体积也来自站点 peers 接口 → 两边同源，可以直接算。
        _GB2 = 1024.0 ** 3
        _down_gb = down / _GB2
        _up_api_gb = up / _GB2
        _up_qb = 0.0
        _act_down = 0.0
        try:
            _dl = self._get_downloader("qbittorrent")
            _groups, _ = _dl.get_torrents_by_tag()
            _seen = set()
            for _tag, _rows in (_groups or {}).items():
                if not str(_tag).startswith("魔流-HDDolby"):
                    continue
                for _t in _rows or []:
                    _h = str(getattr(_t, "hash", "") or "")
                    if _h and _h in _seen:
                        continue
                    if _h:
                        _seen.add(_h)
                    _up_qb += float(getattr(_t, "uploaded", 0) or 0)
                    _act_down += float(getattr(_t, "downloaded", 0) or 0)
        except Exception:  # noqa: BLE001
            pass
        _up_gb = _up_api_gb
        # 做种率：站点口径 = 做种体积 / 站点下载量（两边都取自站点 API，同源）。
        # ★ 19.12.7：以前写死 None，等于**恒判未通过**；站点侧早就是「已通过」。
        #   下载量为 0（新号还没下过）时按「无穷大」处理 → 直接算通过。
        _seed_ratio = None
        if seed_size > 0:
            _seed_ratio = (seed_size / down) if down > 0 else float("inf")
        _items = []
        for _label, _cur, _tgt, _unit in (
            ("下载量", _down_gb, 30.0, "GB"),
            ("上传量", _up_gb, 30.0, "GB"),
        ):
            _short = max(0.0, _tgt - _cur)
            _items.append({"label": _label, "cur": round(_cur, 2), "target": _tgt,
                           "unit": _unit, "pass": _short <= 0.01,
                           "short_gb": round(_short, 2) if _short > 0.01 else 0.0})
        if _seed_ratio is None:
            _items.append({"label": "做种率", "cur": None, "target": 6.0,
                           "unit": "", "pass": False, "short_num": None,
                           "note": "站点未返回做种体积，算不出做种率"})
        else:
            _short_seed = max(0.0, 6.0 - _seed_ratio)
            _cur_seed = "∞" if _seed_ratio == float("inf") else round(_seed_ratio, 2)
            _items.append({"label": "做种率", "cur": _cur_seed, "target": 6.0,
                           "unit": "", "pass": _short_seed <= 0.01,
                           "short_num": round(_short_seed, 2) if _short_seed > 0.01 else 0.0,
                           "note": "做种体积 ÷ 站点下载量（均取站点 API）"})
        _sebonus = 0.0
        try:
            _sebonus = float(u.get("sebonus") or 0)
        except (TypeError, ValueError):
            _sebonus = 0.0
        _short_bonus = max(0.0, 10000.0 - _sebonus)
        _items.append({"label": "做种积分", "cur": round(_sebonus, 1), "target": 10000.0,
                       "unit": "", "pass": _short_bonus <= 0.01,
                       "short_num": round(_short_bonus, 1) if _short_bonus > 0.01 else 0.0})
        # 考核截止：加入时间 + 35 天。
        # ★ 19.12.7：原来写 36 天 → 剩余天数永远比站点多 1 天（实测站点
        #   「离新人考核结束还有 17天23时」，插件算 19.0）。真值：2026-10-18 16:33
        #   加入 → 2026-11-22 16:33 截止，正好 35 天。
        _days_left = None
        try:
            from datetime import datetime as _dt, timedelta as _td

            _join = _dt.strptime(str(u.get("added") or ""), "%Y-%m-%d %H:%M:%S")
            _days_left = round((_join + _td(days=35) - _dt.now()).total_seconds() / 86400.0, 1)
        except Exception:  # noqa: BLE001
            _days_left = None
        _exam = {"items": _items,
                 "failed": [i["label"] for i in _items if not i["pass"]],
                 "days_left": _days_left, "hardcoded": False,
                 "source": "computed",
                 # ★ 19.12.7：本站「考核要的积分」和「站点魔力字段」**不是同一个计数器**
                 #   （做种积分 sebonus ≠ 鲸币 seedbonus）。下游建考核任务时结算读的是
                 #   站点魔力 → 必须让它知道这两个数不能互相顶替，否则会以为过线=考核过。
                 "bonus_diverged": abs(_sebonus - bonus) > 0.001,
                 # ★ 19.12.7：原来这里写了两个 "sebonus"（前一个是站点魔力，被后者覆盖），
                 #   排查时极易看错。现在把两个计数器分开命名：本站有 **鲸币(seedbonus)**
                 #   与 **做种积分(sebonus)** 两个币种，考核要的是后者。
                 "raw": {"uploaded": up, "downloaded": down,
                         "seedbonus": bonus, "sebonus": _sebonus,
                         "qb_uploaded": _up_qb, "qb_downloaded": _act_down,
                         "seeding_size": seed_size}}
        return {
            "exam": _exam,
            "ok": True, "site_id": int(site_id), "source": "api",
            "url": _api_base + "/api/v1/user/data",
            "ts": time.time(), "uid": str(u.get("id") or ""),
            "username": u.get("username"), "logged_in": True,
            "upload": up, "download": down,
            "ratio": round(up / down, 2) if down else 0.0,
            "bonus": bonus, "bonus_per_hour": bph,
            "seeding": seed_n, "seeding_size": seed_size,
            # ★ 19.11.18：入站时间（升级要求 interval 门槛的输入）
            "join_time": str(u.get("added") or "") or None,
            "message_unread": int(u.get("unread_messages") or 0),
            "fields": ["ratio", "upload", "download", "seeding", "bonus", "uid", "logged_in"],
            "src": {"uid": "api", "upload": "api", "download": "api",
                    "ratio": "api", "bonus": "api", "seeding": "api",
                    "seeding_size": "api", "bonus_per_hour": "api"},
        }

    def _live_snapshot(
        self,
        site_id: int,
        local_managed: Optional[int] = None,
        force: bool = False,
        block: bool = True,
        wait: Optional[float] = None,
    ) -> Dict[str, Any]:
        """实时数据 + 速率 + 告警 的组合快照(绝不抛出)。

        ★ 19.2.0：block=False → live 走**纯缓存读**（UI 秒开，绝不现抓）；
        worker 路径保持 block=True（继续真抓 = 天然的预热器）。
        ★ 19.2.2：wait 非 None → **限时真抓**（wait>0 最多等 wait 秒；wait<=0 纯缓存），
        供 AI 入口 /agent/live 缺省用（见 get_live_state）。
        """
        try:
            _hd = self._live_hd_api(int(site_id)) if "hddolby" in str(getattr(self._get_site(int(site_id)), "domain", "") or "").lower() else {}
        except Exception:  # noqa: BLE001
            _hd = {}
        if _hd:
            return {"live": self._fill_level_next(int(site_id), _hd), "rates": {}, "alerts": [], "level": "ok"}
        try:
            snap = self._live.snapshot(
                int(site_id),
                cfg=dict(self._live_cfg or {}),
                local_managed=local_managed,
                force=force,
                block=block,
                wait=wait,
            )
        except Exception as err:  # noqa: BLE001
            self._log(f"站点实时数据获取失败(站点 {site_id}):{err}", "warning")
            return {"live": {"ok": False}, "rates": {}, "alerts": [], "level": "ok"}
        # ★★ 19.1.0：站点账号读侧收口 —— 实时为主源，缺项按 公式通道(时魔) → MP 快照(做种) 补齐
        snap["live"] = self._fill_level_next(int(site_id), self._live_account_fill(int(site_id), snap.get("live") or {}))
        # ★ 15.12.0：站点日报（长期趋势/归因用）——挂在快照这一层，worker 与手动 /live 都覆盖；
        #   同日同值不重复落盘。公开方法，不新增跨文件私调。
        try:
            live = snap.get("live") or {}
            if live.get("ok"):
                self.trend_day("site", str(int(site_id)), {
                    "bonus": live.get("bonus_per_hour"),
                    "seeds": live.get("seeding"),
                    "bonus_now": live.get("bonus"),
                    "ratio": live.get("ratio"),
                })
        except Exception:  # noqa: BLE001
            pass
        return snap

    def _live_account_fill(self, site_id: int, live: Dict[str, Any]) -> Dict[str, Any]:
        """★★ 19.1.0：站点账号「单一真值源」读侧收口。

        实时抓取（站点主页面：用户栏 + 页头 H&R 计数）是**主源**；NexusPHP 用户栏
        多数站不印「时魔 /h」、部分站不印「做种」——缺项按 公式通道（时魔）→ MP
        站点快照（做种/下载中）补齐，并在 ``live['src']`` 里**逐项标注来源**，
        供 UI/AI 的判定依据链。只补空值，**绝不覆盖**实时抓到的数。
        """
        if not isinstance(live, dict) or not live.get("ok"):
            return live
        src = live.get("src")
        if not isinstance(src, dict):
            src = {}
            live["src"] = src
        dom = ""
        try:
            site = self._get_site(int(site_id))
            dom = str(getattr(site, "domain", "") or "").strip().lower()
        except Exception:  # noqa: BLE001
            dom = ""
        # ① 时魔 /h：实时页基本没有 → 取「站点公式」通道（同域，Redis 冷/热层）
        if live.get("bonus_per_hour") is None and dom:
            try:
                cap = self._cache_formula().get(dom, SITE_FORMULA_STALE_MAX)
                extra = getattr(cap, "extra", None) or {}
                bph = extra.get("total_bonus_per_hour")
                if bph is None:
                    bph = extra.get("current_bonus_per_hour")
                if bph is not None:
                    live["bonus_per_hour"] = float(bph)
                    src["bonus_per_hour"] = "formula"
            except Exception:  # noqa: BLE001
                pass
        # ② 做种 / 下载中：实时页缺 → 取 MP 站点快照兜底（不触网）
        if live.get("seeding") is None or live.get("leeching") is None:
            try:
                u = self._site_user_stats(int(site_id)) or {}
                if live.get("seeding") is None and u.get("seeding") is not None:
                    live["seeding"] = int(u.get("seeding") or 0)
                    src["seeding"] = "mp"
                if live.get("leeching") is None and u.get("leeching") is not None:
                    live["leeching"] = int(u.get("leeching") or 0)
                    src["leeching"] = "mp"
            except Exception:  # noqa: BLE001
                pass
        # ③ 站点账号用户名：实时页不印用户名，取 MP 站点用户数据（按 domain 精确匹配）。
        #    19.16.46：PT 履历要显示「站点账号」，/live 原本只有 uid，这里补真值。
        if not live.get("username"):
            try:
                urow = self._userdata_row(int(site_id))
                nm = str(self._ud_get(urow, "username", "") or "").strip()
                if nm:
                    live["username"] = nm
                    src["username"] = "mp-userdata"
            except Exception:  # noqa: BLE001
                pass
        for key in ("uid", "username", "upload", "download", "ratio", "bonus", "hr"):
            if live.get(key) is not None:
                src.setdefault(key, "live")
        return live

    def _fill_level_next(self, site_id: int, live: Dict[str, Any]) -> Dict[str, Any]:
        """★ 19.11.18：等级 / 升级要求收口（抄 PT-depiler 的站点等级模型）。

        ① 等级缺失且有 uid → 补抓 userdetails 认等级（HDDolby 的 API 路径也走这里补）；
        ② 有等级 + 该域在等级表里 → ``live["level_next"]``（下一级门槛 + 还差多少）。
        认不出 / 没表 → **什么都不加**（UI 显示「未知」，不拿推算值冒充，铁律 6）。
        """
        if not isinstance(live, dict) or not live.get("ok"):
            return live
        dom = ""
        try:
            dom = str(getattr(self._get_site(int(site_id)), "domain", "") or "")
        except Exception:  # noqa: BLE001
            dom = ""
        if not live.get("level") and live.get("uid"):
            try:
                det = self._live.fetch_user_details(int(site_id), int(live["uid"]))
                src = live.setdefault("src", {})
                if det.get("level"):
                    live["level"] = det["level"]
                    src["level"] = "details"
                for _k in ("seeding_bonus", "join_time"):
                    if det.get(_k) is not None and live.get(_k) is None:
                        live[_k] = det[_k]
                        src[_k] = "details"
            except Exception:  # noqa: BLE001
                pass
        try:
            from ..level_req import next_level_unmet, reqs_for_domain  # noqa: WPS433
            reqs = reqs_for_domain(dom)
            if reqs and live.get("level"):
                nxt = next_level_unmet(
                    {
                        "upload": live.get("upload"),
                        "download": live.get("download"),
                        "ratio": live.get("ratio"),
                        "ratio_inf": live.get("ratio_inf"),
                        "bonus": live.get("bonus"),
                        "seeding_bonus": live.get("seeding_bonus"),
                        "seeding": live.get("seeding"),
                        "join_time": live.get("join_time"),
                        "seeding_size": live.get("seeding_size"),
                    },
                    reqs,
                    live.get("level"),
                )
                if nxt:
                    live["level_next"] = nxt
        except Exception:  # noqa: BLE001
            pass
        return live

    def get_live_state(self, force: bool = False, site_id: int = 0,
                       block: bool = False, fresh: bool = False,
                       wait: Optional[float] = None) -> Response:
        """站点实时数据 + 流量监控快照(只读,不做任何写操作)。

        `site_id` 给出时只返回该站点(前端只看当前任务的站点,少打站点)。

        ★ 19.2.0：**UI 只读缓存**（block=False）—— 请求线程绝不现抓站点，命中即秒回；
        未命中 / 过期回 warming / 旧值 + stale，后台 single-flight 预热补齐。
        「打开插件」这一次调用同时充当预热触发器（按 live_warm_ts 整体 5 分钟节流）。

        ★ 19.2.1：新增 ``fresh``（与 ``block=True`` 等价）→ **现抓真值**（= 19.2.0 之前行为）。
        ★ 19.11.19：``fresh`` 不再只是 block —— 必须**连同 ``force`` 一起给**，绕过 TTL
          缓存现抓。旧实现 fresh 只阻塞不 force，未过期缓存直接回旧值：19.11.18 修好
          做种积分解析后 ``/live?fresh=1`` 仍一直读到旧缓存里的 99（三站同值、join_time
          却是新解析的），直到 TTL 过期才恢复 —— 「现抓真值」名不副实。
        ★★ 铁律：缓存读（``get_cached_or_warm`` / ``block=False``）**只服务人看的 UI**；
        任何**后端决策 / 写路径 / AI 真值读**一律 ``block=True`` / ``fresh=True``，或直接
        ``self._live.get()``。UI 路由 ``/live`` 默认（不传 fresh/block）保持纯缓存秒开。
        ★ 19.2.2：新增 wait（秒）→ **限时真抓**：wait>0 后台刷一次并最多等 wait 秒，
        拿到新值回新值，没等到回上次值 + cached/stale/age_s/warming（无缓存则 ok=False+warming）；
        wait<=0 等价纯缓存。AI 入口 /agent/live 缺省即用 LIVE_AGENT_WAIT_S。
        """
        _wait: Optional[float] = None
        if wait is not None:
            try:
                _wait = float(wait)
            except (TypeError, ValueError):
                _wait = None
        # ★ 19.2.2：wait 给出 → 走**限时真抓**（bounded）；不再走 block/fresh 的不限时真抓。
        _bounded = _wait is not None
        _fresh = bool(fresh or block) and not _bounded
        # ★ 19.11.19：真值读 = 阻塞 + 绕过 TTL 缓存（见 docstring）
        _force = bool(force) or _fresh
        # ★ 2026-11-28：/live 覆盖 MP 全部已配站点（无任务的站也列），不再只认任务站。
        sites = self._live_sites(only_site_id=int(site_id or 0), include_all=True)
        if _fresh or _bounded:
            # ★ 19.2.1：真抓路径不排队后台预热 —— 本次同步 get 已是真值，
            #   再触发 request_refresh 会对同站并发双抓 / 双计 PV。
            # ★ 19.2.2：限时真抓同理（get_bounded 内部已负责发起 / 搭上一次后台刷新）。
            warm: Dict[str, Any] = {"skipped": "fresh" if _fresh else "bounded"}
        else:
            # ★ 19.2.0：非阻塞预热 —— 覆盖所有任务站点（含本次请求的那一个）。
            #   warm_all 自带 live_warm_ts 节流（默认 300s），不会把站点打爆。
            try:
                warm = self._live.warm_all(list(self._live_sites(include_all=True).keys()))
            except Exception as err:  # noqa: BLE001
                warm = {"error": str(err)}
        rows: List[Dict[str, Any]] = []
        for sid, meta in sites.items():
            snap = self._live_snapshot(
                sid, local_managed=meta.get("local_managed"), force=_force,
                block=_fresh, wait=_wait,
            )
            rows.append(
                {
                    "site_id": sid,
                    "site_name": meta.get("site_name"),
                    "local_managed": meta.get("local_managed"),
                    "tasks": meta.get("tasks") or [],
                    "live": snap.get("live") or {},
                    "rates": snap.get("rates") or {},
                    "alerts": snap.get("alerts") or [],
                    "level": snap.get("level") or "ok",
                    # ★ 19.16.51：站点报表里的登录凭据有效期（零请求、不回 cookie 原文）
                    "credential": self._cookie_expiry_of(sid),
                }
            )
        return Response(
            success=True,
            data={
                "cfg": {
                    "enabled": bool(self._live_cfg.get("enabled", True)),
                    "interval_minutes": float(self._live_cfg.get("interval") or LIVE_INTERVAL_MINUTES),
                    "download_alert_mb": float(self._live_cfg.get("download_alert_mb") or LIVE_DOWNLOAD_ALERT_MB),
                    "ratio_target": float(self._live_cfg.get("ratio_target") or LIVE_RATIO_TARGET),
                    "auto_stop": bool(self._live_cfg.get("auto_stop", False)),
                    "kill_unfree": bool(self._live_cfg.get("kill_unfree", True)),
                    "kill_delete_files": bool(self._live_cfg.get("kill_delete_files", True)),
                    "notify": bool(self._live_cfg.get("notify", True)),
                    "exam_enabled": bool(self._live_cfg.get("exam_enabled", False)),
                },
                "sites": rows,
                "warm": warm,
                "ts": time.time(),
            },
        )

    def _live_kill_unfree(self, site_id: int, site_name: str) -> Dict[str, Any]:
        """★ 下载量异常增长时:去站点「正在下载」列表,把**非免费**的种子从下载器干掉。

        安全阀(三重):1 只动**下载中**的种(state ∈ QB_DOWNLOADING_STATES);
        2 名称必须完全匹配;3 体积必须对得上(±2%)--避免误删同名资源。
        """
        out: Dict[str, Any] = {"checked": 0, "killed": [], "errors": []}
        # 豁免:该站存在「考核下载模式」任务 → 下非免费种是**有意为之**,绝不清理
        try:
            for _t in self._task_configs.values():
                if int(getattr(_t, "site_id", 0) or 0) == int(site_id) and self._exam_download_active(_t):
                    out["skipped"] = f"考核下载任务「{_t.name}」进行中,豁免"
                    self._log(
                        f"魔流:[站点监控] {site_name} 有考核下载任务进行中 → 跳过「清非免费下载种」", "info"
                    )
                    return out
        except Exception:  # noqa: BLE001
            pass
        try:
            leech = self._live.leeching(int(site_id), force=True)
        except Exception as err:  # noqa: BLE001
            out["errors"].append(f"取正在下载列表失败:{err}")
            return out
        if not leech.get("ok"):
            out["errors"].append(f"取正在下载列表失败:{leech.get('error')}")
            return out
        rows = [r for r in (leech.get("rows") or []) if not r.get("free")]
        out["checked"] = len(rows)
        if not rows:
            return out
        try:
            downloader = self._get_downloader()
            dl_torrents, err = downloader.get_torrents(status="downloading")
        except Exception as err:  # noqa: BLE001
            out["errors"].append(f"读下载器失败:{err}")
            return out
        if err:
            out["errors"].append(f"读下载器失败:{err}")
            return out
        # ★ 豁免「跨站取种的种」：它们是**故意**下载的（免费，有专门兜底在管），
        #   别让通用「清非免费下载种」按名字误伤（站点那条促销标记偶尔读不到）。
        try:
            _cs_skip = set(self._crossseed_pending().items().keys()) | self._crossseed_source_hashes()
        except Exception:  # noqa: BLE001
            _cs_skip = set()
        # 名称匹配(站上标题常见「点 vs 空格」「带年代」差异 → 走归一化模糊匹配)+ 体积校对
        victims: List[str] = []
        name_by_hash: Dict[str, Any] = {}
        for row in rows:
            row_name = str(row.get("name") or "")
            row_size = float(row.get("size") or 0)
            if not row_name:
                continue
            for t in dl_torrents or []:
                t_title = str(getattr(t, "title", "") or "")
                if not t_title or not title_match(row_name, t_title):
                    continue
                try:
                    t_size = float(getattr(t, "size", 0) or 0)
                except (TypeError, ValueError):
                    t_size = 0.0
                if row_size > 0 and t_size > 0 and abs(t_size - row_size) / max(row_size, 1.0) > 0.02:
                    continue
                h = str(getattr(t, "hash", "") or "").strip().lower()
                if h and h in _cs_skip:
                    continue
                if h and h not in victims:
                    victims.append(h)
                    name_by_hash[h] = {"hash": h, "name": t_title, "size": t_size}
        if not victims:
            return out
        try:
            ok, err2 = downloader.delete_torrents(
                hashes=victims, delete_file=bool(self._live_cfg.get("kill_delete_files", True))
            )
            if err2:
                out["errors"].append(str(err2))
        except Exception as err:  # noqa: BLE001
            out["errors"].append(f"删除失败:{err}")
            return out
        for h in victims:
            info2 = name_by_hash.get(h) or {}
            out["killed"].append({"hash": h, "name": info2.get("name", ""), "size": info2.get("size", 0.0)})
        if out["killed"]:
            self._log(
                f"站点监控 [{site_name}] 下载量异常 → 清除非免费下载种 {len(out['killed'])} 个:"
                + ";".join(f"{k['name'][:60]}" for k in out["killed"][:5]),
                "warning",
            )
        return out

    def live_watch(self) -> None:
        """站点流量监控(worker):采样 → 告警(可配自动止损)。

        ⚠ 自动止损仅把该站「运行中」的任务切到「做种中」(停调度、只保做种),
        **不删种、不搬种**,与主人「先尽量刷流」的纪律一致。
        """
        if not bool(self._live_cfg.get("enabled", True)):
            return
        try:
            self._live_watch_impl()
        except Exception as err:  # noqa: BLE001
            self._log(f"站点流量监控异常:{err}", "warning")
        # ★ 15.13.0：事件通知扫描（容量 / H&R 临期 / 产出骤降 / 每日日报；自带 10 分钟节流）
        try:
            self.notify_sweep()
        except Exception as err:  # noqa: BLE001
            logger.warning(f"魔流通知扫描异常（忽略）：{err}")

    def _live_watch_impl(self) -> None:
        sites = self._live_sites(enabled_only=True)
        if not sites:
            return
        try:
            seen = slot_callbacks(self, "live_alerts")[0]() or {}
        except Exception:  # noqa: BLE001
            seen = {}
        if not isinstance(seen, dict):
            seen = {}
        now = time.time()
        cooldown = float(LIVE_ALERT_COOLDOWN_MIN) * 60.0
        changed = False
        for sid, meta in sites.items():
            snap = self._live_snapshot(sid, local_managed=meta.get("local_managed"))
            live = snap.get("live") or {}
            if not live.get("ok"):
                continue
            fresh: List[Dict[str, Any]] = []
            for alert in snap.get("alerts") or []:
                key = f"{sid}:{alert.get('kind')}"
                if now - float(seen.get(key, 0) or 0) < cooldown:
                    continue
                seen[key] = now
                changed = True
                fresh.append(alert)
            if not fresh:
                continue
            name = str(meta.get("site_name") or f"站点 {sid}")
            # ★ 下载量异常增长 → 去站点「正在下载」列表,把非免费的种从下载器干掉
            #   ★ X11(3.37.7):动手只限「运行中」任务所在的站(运行中有刷流下载=可能白烧);
            #     「做种中」的站只采样/告警、不动手(做种模式本就不该有插件发起的下载)。
            kill_info = ""
            killed_rows: List[Dict[str, Any]] = []
            if (
                bool(meta.get("has_running"))
                and self._promo_guard_on()
                and bool(self._live_cfg.get("kill_unfree", True))
                and any(a.get("kind") == "download_rising" for a in fresh)
            ):
                kres = self._live_kill_unfree(sid, name)
                killed = kres.get("killed") or []
                killed_rows = [k for k in killed if isinstance(k, dict)]
                if killed:
                    gb = sum(float(k.get("size") or 0) for k in killed) / (1024 ** 3)
                    kill_info = (
                        f"已清除非免费下载种 {len(killed)} 个({gb:.2f}GB):"
                        + "、".join(str(k.get("name") or "")[:50] for k in killed[:3])
                    )
                elif kres.get("errors"):
                    kill_info = "清除非免费下载种失败:" + ";".join(kres["errors"][:2])
            for alert in fresh:
                self._log(
                    f"站点监控 [{name}] {alert.get('text')}",
                    "warning" if alert.get("level") == "warn" else "info",
                )
            if self._store:
                try:
                    self._store.journal.record(
                        task_id=str((meta.get("tasks") or [{}])[0].get("id") or ""),
                        kind="live",
                        items=[
                            OperationItem(
                                hash="",
                                title=f"站点流量监控 · {name}",
                                reason=";".join(
                                    [str(a.get("text") or "") for a in fresh]
                                    + ([kill_info] if kill_info else [])
                                ),
                            )
                        ],
                    )
                except Exception as err:  # noqa: BLE001
                    self._log(f"记录站点监控事件失败:{err}", "warning")
            # ★ 止损删掉的种：逐条落「操作记录」（Master：清理逻辑必须有操作记录 + 详情）
            if killed_rows and self._store:
                _tid = str((meta.get("tasks") or [{}])[0].get("id") or SILENT_HOST_TASK_ID)
                self._journal_deletions({_tid: [
                    OperationItem(
                        hash=str(k.get("hash") or ""),
                        title=str(k.get("name") or ""),
                        reason=f"站点监控[{name}]：站内下载量异常增长，该种非免费（白烧流量）→ 删除",
                        size_gb=round(float(k.get("size") or 0.0) / (1024 ** 3), 3),
                        source="live",
                    )
                    for k in killed_rows
                ]}, log_prefix="站点监控止损")
            if bool(self._live_cfg.get("notify", True)):
                try:
                    gb = 1024 ** 3
                    self.post_message(
                        title=f"魔流·站点监控({name})",
                        text="\n".join(
                            [f"· {a.get('text')}" for a in fresh]
                            + ([f"· {kill_info}"] if kill_info else [])
                        )
                        + (
                            "\n\n实时:"
                            f"上传 {float(live.get('upload') or 0) / gb:.2f}GB / "
                            f"下载 {float(live.get('download') or 0) / gb:.2f}GB / "
                            f"分享率 {live.get('ratio')}"
                        ),
                    )
                except Exception as err:  # noqa: BLE001
                    self._log(f"站点监控通知失败:{err}", "warning")
            # 自动止损:下载量在涨 → 该站任务切「做种中」(停调度、不删种)
            if bool(self._live_cfg.get("auto_stop", False)) and any(
                a.get("kind") == "download_rising" for a in fresh
            ):
                stopped: List[str] = []
                for tinfo in meta.get("tasks") or []:
                    task = self._task_configs.get(str(tinfo.get("id") or ""))
                    if task is None or not task_is_running(task):
                        continue
                    task.run_mode = RUN_MODE_SEEDING
                    task.enabled = enabled_of_run_mode(RUN_MODE_SEEDING)
                    stopped.append(task.name)
                    self._spawn_run_mode_apply(task, "seeding")
                if stopped:
                    self._log(
                        f"站点监控 [{name}] 下载量异常增长 → 自动切「做种中」:{'、'.join(stopped)}",
                        "warning",
                    )
                    try:
                        self._save_config()
                        self._refresh_scheduler()
                        self._invalidate_summary()
                    except Exception as err:  # noqa: BLE001
                        self._log(f"自动止损应用失败:{err}", "warning")
        if changed:
            try:
                slot_callbacks(self, "live_alerts")[1](value=seen)
            except Exception:  # noqa: BLE001
                pass

    def sitecaps(self) -> SiteCapRegistry:
        """站点类型/能力注册表(懒加载;识别结果持久化在 ``mf_site.caps``)。"""
        reg = getattr(self, "_site_cap_reg", None)
        if reg is None:
            _st = get_site_store(self)
            _get, _save = _st.callbacks("site_caps")
            over: Dict[str, Any] = {}
            try:
                raw = _st.get("sitecap_override")
                if isinstance(raw, dict):
                    over = raw
            except Exception:  # noqa: BLE001
                over = {}
            reg = self._site_cap_reg = SiteCapRegistry(
                get_data=_get,
                save_data=_save,
                override=over,
                fetch_provider=self,
            )
        return reg

    def _site_cap(self, site_id: int, probe: bool = False) -> SiteCap:
        """取某站的类型/能力(无站点对象时返回未知)。"""
        try:
            site = self._get_site(int(site_id))
        except Exception:  # noqa: BLE001
            site = None
        if site is None:
            return SiteCap(domain="")

        def _gate() -> bool:
            # 探针也要走 PV 闸门:被封/超预算就不打站点(否则又是一条绕过配额的路)
            sid = int(site_id)
            if self._pv_block_reason(sid):
                return False
            if not self._pv_allow(sid, "sitecap", want=1):
                self._log(
                    f"魔流 站点 {getattr(site, 'domain', sid)} 识别探针跳讨"
                    f"(PV 预算将尽 {self._pv_ledger().today_total(sid)}/{self._pv_budget(sid)})",
                    "warning",
                )
                return False
            self._pv_spend(sid, "sitecap", 1)
            return True

        return self.sitecaps().ensure(site, probe=bool(probe), gate=_gate)

    def debug_site_caps(self, probe: bool = False, confirm: int = 0) -> Response:
        """站点类型/能力识别结果;``probe=true`` 时对未识别/过期的站联网探测一次。

        ★ 19.10.7：``probe=true`` 会**逐个站联网探测**，每次走 PV 闸门扣一次配额 →
        这是 GET + 有副作用的典型（顺手刷一次就把当日刮削预算吃掉一部分，且不可撤销）。
        故 ``probe=true`` 必须显式 ``confirm=1``；``probe=false`` 是纯读缓存，永不拦。
        """
        if probe:
            _deny = _dbg_guard_write("/debug/sitecap?probe=true（联网探测，消耗站点 PV 配额）",
                                     confirm)
            if _deny is not None:
                return _deny
        try:
            caps = self.sitecaps()
            rows: List[Dict[str, Any]] = []
            for item in self._list_sites():
                sid = item.get("id")
                if sid is None:
                    continue
                try:
                    site = self._get_site(int(sid))
                except Exception:  # noqa: BLE001
                    site = None
                if site is None:
                    continue
                # 与探测路径保持同一套 key（都用 Site.domain 规范化），避免同一站存成两条
                dom = norm_domain(getattr(site, "domain", "") or item.get("domain") or "")
                cap = self._site_cap(int(sid), probe=bool(probe)) if probe else caps.get(dom)
                row = cap.to_dict()
                row["site_id"] = sid
                row["site_name"] = item.get("name") or ""
                rows.append(row)
            return Response(success=True, data={"items": rows})
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"站点识别失败:{err}")
