# -*- coding: utf-8 -*-
"""魔流 · 公共层（常量 / 纯工具 / 模型 / 跨模块状态）。

本模块是**叶子模块**：不 import 插件其它内部模块（除各功能子模块），
任何模块都可以安全 `from ..common import ...`，不会产生循环导入。
"""

__version__ = "19.17.34"

import bisect
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


from app.schemas.types import EventType
from app.sdk.events import eventmanager

from .fingerprint import (
    fingerprint,
    inner_fingerprint,
    load_torrent_entries,
    total_size,
)
# ★ 19.10.11：岗位 id 的**唯一真值在 dutyreg.py**，这里只做转发。
#   dutyreg 只依赖 tags（纯常量），不反向依赖本模块 → 无环；离线测试可直接加载 dutyreg。
from .dutyreg import (  # noqa: F401
    ID_CLAIM,
    ID_CROSSSEED,
    ID_HR_HOST,
    ID_KEEP,
    ID_MUSIC,
    ID_ONDEMAND,
    ID_RSS,
    ID_SILENT_HOST,
    duty_name as _duty_name,
)
# ============================================================
# 以下由 __init__.py 原样搬出（常量 / 工具 / 模型）

# ============================================================

def _torrent_entries_digest(raw: Any) -> Dict[str, Any]:
    """把一个 .torrent 拆成易读摘要（诊断用）：文件数 / 根目录名 / 内外特征码。

    `fp` = 完整特征码（含根目录名）；`inner_fp` = 去掉根目录名后的特征码。
    两者相等说明「同一个 Release、且根目录名也一样」；仅 `inner_fp` 相等
    说明「同一 Release 只是根目录名不同」。
    """
    out: Dict[str, Any] = {"n": 0, "root": "", "fp": None, "inner_fp": None, "size_gb": 0.0}
    try:
        entries = load_torrent_entries(raw)
    except Exception as e:  # noqa: BLE001
        out["err"] = f"解析失败:{e}"
        return out
    if not entries:
        out["err"] = "空文件列表"
        return out
    out["n"] = len(entries)
    try:
        out["fp"] = fingerprint(entries)
        out["inner_fp"] = inner_fingerprint(entries)
    except Exception:  # noqa: BLE001
        pass
    try:
        out["size_gb"] = round(float(total_size(entries)) / (1024 ** 3), 2)
    except Exception:  # noqa: BLE001
        pass
    _ps = [str(p or "").replace("\\", "/").split("/", 1)[0] for p, _ in entries]
    if _ps and len(set(_ps)) == 1:
        out["root"] = _ps[0]
    out["sample"] = [str(p or "") for p, _ in entries[:4]]
    return out


# 候选扩充:站点列表页翻页数(拿更多、更老的种子)。
# 注意:是否能翻页取决于 fork 的 TorrentsChain.browse 是否支持 page 参数(启动时会记日志探测)。
BROWSE_PAGES = 3

# ★ 删除闸门「失败即封」安全默认（唯一删种入口 ``DownloaderAdapter.delete_torrents``）。
#   闸门回调 **缺失**（含热重载后类属性归零 + 裸构造）或 **抛异常** 时，一律 **阻断删除**
#   （不删、返回 0、记错误、台账标注 ``blocked_by=gate_error``）—— 这是安全默认：拿不到
#   「欠 H&R / 跨站来源份 / 已认领 / 手动保留」的硬保护判定就宁可不删。
#   设为 False 可回退到旧行为（fail-open：拿不到闸门 / 闸门异常都放行）。
DELETE_GATE_FAIL_CLOSED = True

SWAP_INTERVAL = 1800.0       # 自动换种最小间隔(秒):换种要抓候选+下载,不宜过频
SWAP_MAX_PER_ROUND = 3       # 单轮最多换几对(安全阀:避免一次性大批换下线)
SWAP_SOFT_MARGIN_MULT = 2.0  # 库内/自有种(软保护)换出所需净收益门槛 = 基础 × 该倍数
SWAP_MAX_IN_GB = 30.0        # 换入候选单个体积上限(GB,默认;任务可覆盖;0=不限)
SWAP_MAX_ADD_GB = 25.0       # 单轮换入累计「多占磁盘」上限(GB):防拿小种换进巨物
SWAP_MAX_OUT_PER_ROUND = 3   # ★ 1换K:单个换入候选最多顶掉几个弱种(k 上限) —— 腾名额靠它
SWAP_DAY_DL_GB = 20.0        # 每任务每日换种「实际下载」上限(GB):按真实下载量计,不是磁盘增量
SWAP_DAY_DL_GB_TOTAL = 40.0  # 全局(所有任务合计)每日换种下载上限(GB):防多任务叠加把流量烧穿
SWAP_MIN_GAIN_PER_GB = 0.05  # 每 GB 下载至少要换回的魔力(/h):过滤「几十GB换零点几/h」的赔本买卖
# 游标深翻:翻页游标上限;超过则回到首页重扫(避免越翻越深拿到无效/超老页面)。
MAX_PAGE_CURSOR = 60
# 分类阶段并发预取 .torrent 的线程数(原为逐个串行,TopN=100 会耗时数分钟)。
# 注意:部分站点(如 PT时间)对下载接口有流控(429),并发过高会大面积失败,
# 故并发限速。
TORRENT_FETCH_WORKERS = 3
TORRENT_DL_RETRIES = 3
# 分类阶段「取种」整段时长上限(秒):超过则不再等待剩余候选(个别请求可能卡死),
# 本轮跳过、下轮重试;避免把整轮拖到运行超时(600s)而触发「判定为卡死」。
TORRENT_FETCH_DEADLINE = 120.0

# ★ 全局（跨任务）资源下载闸门：同一资源（同 infohash / 同完整特征码）只允许下载一次，
#   无论哪个任务发起（MODEL.md「一个资源只从一个站下载」）。防「A 下过 → B 又下一遍」的重复下载。
ADD_GATE_INFLIGHT_TTL = 3 * 3600.0     # 「在飞占用」超时(秒)：任务中断/崩溃后自动释放
ADD_GATE_DONE_TTL = 24 * 3600.0        # 「已下载」记忆窗口(秒)：窗口内其它任务不再重复下载


def dup_gate_keys(info_hash: Any, fingerprint: Any = None) -> List[str]:
    """资源身份的去重键：``h:<infohash>`` / ``fp:<完整特征码>``（只取非空者）。"""
    out: List[str] = []
    _h = str(info_hash or "").strip().lower()
    if _h:
        out.append(f"h:{_h}")
    _fp = str(fingerprint or "").strip().lower()
    if _fp:
        out.append(f"fp:{_fp}")
    return out


# ★ 15.8.9 孤儿站点（任务绑的站点在 MoviePilot 里已被删除）：
#   典型来路 = 用户在 MP 删站但没删魔流任务；状态统计每轮枚举**全部**任务（含 stopped），
#   站点相关处理必然落空（旧版每轮重排一次公式抓取 + 刷一条 WARNING）。
#   判定放这里（叶子层，模块级函数调用）→ 各 feature 不必 `self._` 互调，也不新增隐式耦合。
SITE_EXISTS_TTL = 60.0  # 站点存在性判定结果的短缓存（秒）


class SiteGuard:
    """站点存在性判定 + 孤儿任务「只提示一次」（跨 feature 共用）。

    * 查库失败一律按**存在**处理：孤儿最多迟一轮被识别，而把一次数据库抖动误判成
      「站点已删除」会让整排任务集体变孤儿；
    * 同一 ``(task.id, site_id)`` 只提示一次；站点回来后 ``clear`` 复位（将来再删还能再报）。
    """

    def __init__(self, log: Any = None):
        self._log = log
        self._cache: Dict[int, Tuple[float, bool]] = {}
        self._warned: set = set()
        self._sites_cache: Optional[Tuple[float, Dict[int, Dict[str, str]]]] = None

    def _say(self, msg: str, level: str = "warning") -> None:
        if callable(self._log):
            try:
                self._log(msg, level)
            except Exception:  # noqa: BLE001
                pass

    def exists(self, site_id: Any) -> bool:
        """站点是否仍存在（真值源 = MoviePilot 站点表）。"""
        try:
            sid = int(site_id or 0)
        except (TypeError, ValueError):
            return False
        if not sid:
            return False
        hit = self._cache.get(sid)
        now = time.time()
        if hit and (now - float(hit[0])) < SITE_EXISTS_TTL:
            return bool(hit[1])
        try:
            from app.db.oper.site import SiteOper
            exists = SiteOper().get(sid) is not None
        except Exception as err:  # noqa: BLE001
            self._say(f"站点存在性检查失败(id={sid}):{err}", "warning")
            return True
        self._cache[sid] = (now, exists)
        return exists

    def mp_sites(self) -> Optional[Dict[int, Dict[str, str]]]:
        """★ MoviePilot **当前**站点表（``id → {name, domain}``）；查库异常 → ``None``。

        用于「站点已删除」判定：魔流台账里还在、这张表里已无 = 站点被人在 MP 侧删了。
        与 ``exists`` 同为 60s 记忆化；查库异常返回 ``None``（**判不出就不判删除**，
        宁可漏报一轮，也别把一次数据库抖动当成整排站点被删）。
        """
        now = time.time()
        hit = self._sites_cache
        if hit and (now - float(hit[0])) < SITE_EXISTS_TTL:
            return hit[1]
        try:
            from app.db.oper.site import SiteOper
            rows = SiteOper().list() or []
        except Exception as err:  # noqa: BLE001
            self._say(f"站点集合检查失败:{err}", "warning")
            return None
        out: Dict[int, Dict[str, str]] = {}
        for r in rows:
            try:
                sid = int(getattr(r, "id", 0) or 0)
            except (TypeError, ValueError):
                continue
            if not sid:
                continue
            out[sid] = {
                "name": str(getattr(r, "name", "") or ""),
                "domain": str(getattr(r, "domain", "") or ""),
            }
        self._sites_cache = (now, out)
        return out

    def mp_ids(self) -> Optional[set]:
        """MP 当前站点 id 集合；判不出返回 ``None``（同 ``mp_sites``）。"""
        sites = self.mp_sites()
        return None if sites is None else set(sites.keys())

    def invalidate(self) -> None:
        """★ 事件驱动的强制失效：MP 侧刚发生过站点写入，缓存一律作废。

        站点增删改事件是在 MP **事务提交之后**才广播的，所以事件一到，旧缓存必然是
        过期值。这里只清缓存、不查库 —— 把「下一次读」变成真查，由调用方决定何时读。
        """
        self._cache.clear()
        self._sites_cache = None

    def missing(self, task: Any) -> bool:
        """任务绑的站点是否已被删除（无 site_id → False，不查库）。"""
        try:
            sid = int(getattr(task, "site_id", 0) or 0)
        except (TypeError, ValueError):
            return False
        if not sid:
            return False
        return not self.exists(sid)

    def warn(self, task: Any, site_id: Any = None) -> None:
        """孤儿任务只提示一次（同 task+site），别每轮刷 WARNING。"""
        try:
            sid = int(site_id if site_id is not None else getattr(task, "site_id", 0) or 0)
        except (TypeError, ValueError):
            return
        key = f"{getattr(task, 'id', '') or ''}|{sid}"
        if key in self._warned:
            return
        self._warned.add(key)
        self._say(
            f"任务 [{getattr(task, 'name', '') or key}] 绑定的站点(id={sid})已不存在，"
            f"已跳过其站点相关处理；请删除该任务或改绑其他站点",
            "warning",
        )

    def clear(self, task: Any, site_id: Any = None) -> None:
        """站点回来了 → 复位「只提示一次」标记（任务仍在时将来再删还能再报）。"""
        if not self._warned:
            return
        try:
            sid = int(site_id if site_id is not None else getattr(task, "site_id", 0) or 0)
        except (TypeError, ValueError):
            return
        self._warned.discard(f"{getattr(task, 'id', '') or ''}|{sid}")


def site_guard(host: Any) -> SiteGuard:
    """取（并按需创建）挂在插件实例上的 ``SiteGuard``。

    模块级函数（而非 ``self._xxx``）→ 不触发「禁止新增跨文件 self._ 互调」棘轮。
    """
    guard = getattr(host, "_site_guard", None)
    if not isinstance(guard, SiteGuard):
        guard = SiteGuard(getattr(host, "_log", None))
        try:
            host._site_guard = guard
        except Exception:  # noqa: BLE001
            pass
    return guard
# 分类阶段「单次取种」硬超时(秒):若在飞请求连续这么久都没有任何完成(典型=请求卡死/站点限速),
# 则放弃等待剩余候选、立即进入处理阶段,避免个别慢请求把整段拖满。
TORRENT_FETCH_PER_TIMEOUT = 20.0
# ★ 5.12.0 全站辅种（本机驱动）：本机已有文件 → 去各站找同一 Release 落户 + 登记「辅种」职务。
#   与「跨站取种」相反方向：那个是「本机没有 → 去他站免费下」，这个是「本机已有 → 零下载去各站挂」。
RESEED_INTERVAL_MINUTES = 15      # worker 周期（分钟；低频，慢慢喂）
RESEED_BATCH = 10                 # 每轮最多处理多少个「本机种 × 目标站」对
RESEED_DAILY_PER_SITE = 30        # 每站每天最多挂多少辅种（防一口气灌爆站点）
RESEED_MIN_SIZE_GB = 1.0          # 小于该体积的本机种不参与（不值得挂）
# ★ 19.7.92：体积线自动降档的下限（GB）。现场（2026-10-20）：云端反查出 233 个候选
#   全挂在 0.29~0.99GB 的本机种上 → 体积线 1.0 一卡，`plan` 恒为 0（辅种停摆 5 小时）。
#   处置：**不改默认配置**——只在「本轮排不出任何一对」且候选中确有线下的时，按被拦下的
#   最大候选体积降一档复算一次，且不低于本下限（避免为挂小而把配额花光）。
RESEED_DOWNSHIFT_MIN_SIZE_GB = 0.3
RESEED_CLOUD_TTL = 3 * 86400.0    # IYUU 云端反查结果的有效期（秒）
# ★ 19.7.93：IYUU 反查「0 命中」时的冷静期（秒）。现场（2026-10-20 14:32）：
#   IYUU `/reseed/index/index` 返回 code=429「86400 秒窗口内的次数 500 已耗尽」，
#   而 `_reseed_cloud_map` 把空结果**当成新结果写回缓存**（ts 刷新 + by_hash={}）
#   ⇒ 1773 颗本机种、6859 条候选的旧结果被一次限流抹掉，辅种停摆到 TTL(3 天) 才恢复。
#   处置：反查 0 命中且旧结果非空时**保留旧结果、不推进 ts**，并在此冷静期内不再查询。
RESEED_CLOUD_BACKOFF_S = 4 * 3600.0
RESEED_MISS_TTL = 30 * 86400.0    # 特征码不匹配 → 30 天内不再重试该对
RESEED_FAIL_TTL = 86400.0         # 取种失败（流控/网络）→ 1 天后重试
RESEED_OK_TTL = 90 * 86400.0      # ★ 19.0.0：已挂成功记录的保留期（历史参考；去重靠本机实况）
RESEED_CFG_KEY = "reseed_cfg"
RESEED_LEDGER_KEY = "reseed_ledger"
RESEED_DAY_KEY = "reseed_day"
RESEED_CLOUD_KEY = "reseed_cloud"
RESEED_PASSKEY_KEY = "reseed_passkeys"
RSS_PASSKEY_KEY = "rss_passkeys"  # RSS 订阅 passkey（按 site_id）
CREDS_KEY = "site_creds"
# ★ 19.16.71：订阅链接续期（签名 token 型站点会过期，如高清杜比 exp=180 天）
#   为什么不是「每天查一次」：到期间隔以**天**计，且每次动作 = 1 次 POST + 1 次校验，
#   对站点是实打实的请求。12h 醒一次只是读本地凭据算日期，一年真正动手 2 次。
RSS_RENEW_STATE_KEY = "rss_renew_state"   # {"checked_at": ts, "sites": {"19": {...}}}
RSS_RENEW_TICK_MINUTES = 720              # 体检节拍(分钟)：醒来看一眼，未临期就只更新日期
RSS_RENEW_MIN_DAYS = 30                   # 剩余天数低于此值才真续（180 天有效期 → 一年两次）
RSS_RENEW_EXP_DAYS = 180                  # 生成新链接时请求的最长有效期（站点上限）
RSS_RENEW_BOOT_DELAY_SEC = 90.0            # 插件加载后补跑延迟(秒)：首轮=注册+一个周期，靠它兜
# ★ 19.16.89：馒头官方 RSS 没有「期限」参数，站点也不公布有效期，只能靠自己轮换。
#   签发入口是 API `POST /rss/genlink`（x-api-key，无需 Cookie），**参数一变签名就失效**，
#   所以必须在签发时就把 pageSize / tkeys 一起报上去。
RSS_MTEAM_ROTATE_DAYS = 30                 # 每 30 天换签一次（实际在剩 15 天时动作）
RSS_MTEAM_PAGE_SIZE = 50                   # 一次签发 50 条（默认 25，界面上限 50）
RSS_MTEAM_TKEYS = ("ttitle", "tsmalldescr", "tsize")  # 中文副标题三项，缺一条中文就没了

# 19.16.75「站点新种」中文片名：发布名 → 中文名（走识别链，后台逐条补，持久缓存）
RSS_CN_TITLE_KEY = "rss_cn_titles"        # {"<发布名>": {"cn": ..., "tried": ts}}
RSS_CN_BATCH = 8                           # 一轮最多识别几条（单条 1~3s，多了拖慢后台）
RSS_CN_RETRY_SEC = 86400                   # 认不出的隔一天再试，别每次开弹窗都烧 TMDB 配额
IYUU_SITES_CACHE_KEY = "iyuu_sites_cache"  # IYUU 站点表本地缓存（104 站模板）  # 统一凭据：passkey / apikey / rss_url

# ---------------------------------------------------------------- 缓存/日志 TTL
# ★ 12.6.0：原 kv（plugindata）里的「缓存 / 日志」键全部搬进热层（TierCache：内存 + FileCache/Redis）。
#   这些值**不是真值**：丢了最多重建一次，不影响任何判定（Master 2026-10-06 20:50「一次性结束」）。
CACHE_TTL_HISTORY = 90 * 86400.0   # 趋势 / 事件日志 / 采样历史
CACHE_TTL_COUNTER = 30 * 86400.0   # 每日子计数（采集 / 补种）
CACHE_TTL_REPORT = 7 * 86400.0     # 「最近一次结果」类报告 / 站点表缓存
# ---------------------------------------------------------------- 认领（claim）
# 把「我们在做种」的种在站点侧认领掉，换站点权益。CARPT：达标种魔力 ×2；
# 代价：不达标 −100 / 主动放弃 −500。→ 默认关 + 默认干跑 + 写动作必须 confirm。
CLAIM_CFG_KEY = "claim_cfg"                  # 接口层覆盖配置（plugin data）
CLAIM_LEDGER_KEY = "claim_ledger"            # 认领账本 "<site_id>:<hash>" → {...}
CLAIM_PROFILE_KEY = "claim_profile"          # 站点能力（ClaimProfile）缓存
CLAIM_TASK_ID = ID_CLAIM                  # 认领记录归属的伪任务 id（无属地时）
#   ★ 19.10.11：它同时是**认领职务的宿主 id**（`state=认领` 的种 taken_by=它）——
#   「认领」由此与刷流/魔力同构：贴职务轴 + 账本占位（taken_by/lease）+ 名单进出即上下班。
#   与 __hr_host__ 的区别：那个由「欠 H&R」派生、结清即释放；这个由认领承诺派生，名单在才在岗。
#   与 __keep__ 的区别：那个人工点名、只能手动解除；这个全自动。
CLAIM_PROFILE_TTL = 24 * 3600.0              # 能力缓存有效期（秒）
CLAIM_DAILY_PER_SITE = 20                    # 每站每天最多认领多少颗（防一口气灌爆）
CLAIM_BATCH = 5                              # 单轮最多认领多少颗
CLAIM_INTERVAL_SEC = 8.0                     # 两次认领之间的最小间隔（秒，限速）
CLAIM_FAIL_TTL = 24 * 3600.0                 # 失败/名额满/不达标 → 24h 内不重试
CLAIM_SOFT_CAP = 200                         # 单站账本软上限（仅提示，不强制）
CLAIM_HOST_INTERVAL_MINUTES = 15             # ★ 19.7.0：认领保挂 worker 周期（分钟）
MISSING_SCAN_INTERVAL_MINUTES = 30           # ★ 19.12.75：空壳巡检常驻 worker 周期（分钟）
CLAIM_SITE_TTL = 600                        # ★ 19.7.1：站点认领页缓存（秒）
CLAIM_STATE_TTL = 180                        # ★ 19.7.22：/claim 结果缓存新鲜期（秒）
CLAIM_STATE_STALE = 3600                     # ★ 19.7.22：陈旧窗口（秒，窗口内直接返回并后台刷新）
CLAIM_PREWARM_TICK_MINUTES = 10              # ★ 19.17.7：认领缓存预热 worker 节拍（分钟）
CLAIM_PREWARM_AGE = 2400                     # ★ 19.17.7：缓存超过 40min 就提前重建（STALE=60min）
CLAIM_PREWARM_BOOT_DELAY_SEC = 120           # ★ 19.17.7：加载后补跑延迟（秒，避开启动高峰）
SILENT_HOST_INTERVAL_MINUTES = 60  # ⭐「静默托管」常驻 worker 周期(分钟，低频)
HR_HOST_INTERVAL_MINUTES = 15  # ⭐ 14.0.0：H&R 保种宿主 worker 周期（60→15min，Master 03:17）
SITE_LIFECYCLE_INTERVAL_MINUTES = 30  # ⭐ 17.5.0：站点生命周期标记 worker 周期（分钟，低频幂等）
SILENT_HOST_TASK_ID = ID_SILENT_HOST  # ⭐「静默托管」常驻任务在任务列表里的只读条目 id
CROSSSEED_TASK_ID = ID_CROSSSEED  # ⭐ 14.0.0「跨站取种」全局真任务 id（承接取种下载；非伪任务）
CROSSSEED_TASK_NAME = _duty_name(ID_CROSSSEED)
HR_HOST_TASK_ID = ID_HR_HOST  # ⭐「H&R 保种」常驻伪任务 id（欠 H&R 的种归它挂，不归静默池）
ONDEMAND_TASK_ID = ID_ONDEMAND  # ⭐ 15.8.4「点播在途」伪任务 id（点播加种即挂、settle 摘）。
#   目的：让「还没下完的点播种」账本 state=点播 ≠ 静默 → 免疫静默池的暂停闸与清理闸（防误删，Master 18:40 拍板）。
ONDEMAND_TASK_NAME = _duty_name(ID_ONDEMAND)  # 伪任务展示名（写账本 task / _task_id 反查用）
MUSIC_TASK_ID = ID_MUSIC  # ⭐ 19.9.0「音乐在途」伪任务 id（音乐加种即挂、下完/入库摘）。
#   目的同点播：账本 state=音乐 ≠ 静默 → 音乐下载中不靠「progress<1 例外」也天然免疫暂停闸/清理闸。
MUSIC_TASK_NAME = _duty_name(ID_MUSIC)  # 伪任务展示名（写账本 task / _task_id 反查用）
RSS_TASK_ID = ID_RSS  # ⭐ 19.16.92「站点新种」伪任务 id（新种点下载即挂、转资源/入库后摘）。
#   目的同点播：账本 state=新种 ≠ 静默 → 下载中/未理完不被静默池暂停闸与清理闸误伤，
#   同时在站的 H&R 欠债由 __hr_host__ 照常从这里提人（95 > 70）。
RSS_TASK_NAME = _duty_name(ID_RSS)  # 伪任务展示名（写账本 task / _task_id 反查用）
KEEP_TASK_ID = ID_KEEP  # ⭐ 19.9.1「手动保种」伪任务 id（人工点名的种挂这里）。
#   与 __hr_host__ 的区别：那个由「欠 H&R」驱动、结清/规则不欠就自动释放；这个只由接口写入、
#   只能由 `action=unhold` 解除 —— 高价值/待做种的种用它长期做种（不会被 hr_host 收回）。
KEEP_TASK_NAME = _duty_name(ID_KEEP)  # 伪任务展示名（写账本 task / _task_id 反查用）
CLAIM_HOST_TASK_NAME = _duty_name(ID_CLAIM)  # 伪任务展示名
CLAIM_HOST_LEASE_DAYS = 3650       # 认领占位租约（天）：只防「任务分派抢走」，退出走 store.release 显式清
SILENT_HR_SPLIT_ENABLED = True  # ⭐ 11.11.0 回退开关：静默池=全 paused + H&R 拆到 __hr_host__（False=退回旧行为）
# ★ 11.12.0 删除熔断 + 账单一致性断言（Master 2026-10-06：「bug 别再删很多次」；「消违约是正常动作」）
DELETE_BREAKER_ENABLED = True   # 滚动窗口内删除数超阈 → 阻断 + 报警（防失控循环/重复删）
DELETE_BREAKER_MAX = 30         # 滚动窗口内允许的最大删除数（超出即熔断）
DELETE_BREAKER_WINDOW_S = 600.0  # 熔断滚动窗口（秒）
DELETE_BILL_ASSERT = True       # 删除前账单直查：state∈{active,breached} → 硬拦（独立于闸门推导链）
# ★ 11.12.0 违约自动核对：对 breached 账单拉站点真值 → 站点不欠自动清账 / 站点欠自动补种
HR_BREACH_RECONCILE_ENABLED = True
# ★ 11.13.0 H&R 安全垫 + 临近到期预警（Master 2026-10-06 13:02 批准；借鉴「H&R助手」的
#   additional_seed_time / hr_deadline_days，但口径仍是「站点真值 + 账单状态机」）。
HR_SEED_MARGIN_HOURS_DEFAULT = 2.0   # 结清冗余：实际做种需 ≥ need_h + 该值（小时；0=不留垫）
HR_DEADLINE_WARN_HOURS_DEFAULT = 48.0  # 距站点窗口到期 < 该小时数且未达标 → at_risk 预警（小时）
# ★ 15.5.1（Master 2026-10-07 16:35「完成度改成可设置」）：“下载完成”的**完成度阈值**。
#   下载进度 ≥ 该值才计 H&R 义务（默认 0.999 = 下满）。若某站「下载中即计 H&R」，调低即可（如 0.5）。
HR_COMPLETE_RATIO_DEFAULT = 0.999
# 跨站免费取种的旧「回辅」轮询周期(分钟，context 保留)：B/C/D… 站点下完后尽快挂回目标站（现由「跨站取种」分诊 + 全站辅种承接）。
CROSSSEED_INTERVAL_MINUTES = 5
CROSSSEED_TASK_INTERVAL_MINUTES = 30  # ⭐ 14.0.0「跨站取种」全局真任务的 Check 周期（流量兜底 + 生命周期分诊）
CROSSSEED_PV_DAILY_CAP_DEFAULT = 20  # ⭐ 14.0.0 单站「取种」日 PV 上限（0=不限）
# 跨站检索结果的缓存 TTL(秒)：同一关键词 6 小时内不重复检索(省 PV)。
CROSSSEED_CACHE_TTL = 6 * 3600
# 跨站候选池：每轮最多把几个「本站非免费但其他条件合格」的候选拿去跨站取种。
#   —— 每个候选要在本站取一次 .torrent(1 PV)才能拿特征码，所以要封顶。
CROSSSEED_EXTRA_SCAN = 5
# 跨站候选池的构建上限(池子本身可以大一点，实际探测由 CROSSSEED_EXTRA_SCAN 封顶)。
CROSSSEED_POOL_MAX = 12
# ★ 来源份 H&R 保护：来源站未单独指定时的最短保种时长(小时)。
CROSSSEED_SEED_HOURS_DEFAULT = 24.0
# ★ 已知站点 H&R 保种时长默认值（可在设置面板「跨站」页改）。
#   学校 BTSchool 要求挂种 10h（用户实测告知）。
CROSSSEED_SITE_HOURS_DEFAULT = ["pt.btschool.club=240"]
# ★ 站点规则库(3.12.0)：用户不填「域名=小时」也能自动按站保种
RULES_INTERVAL_MINUTES = 7 * 24 * 60     # 站点规则**目标**刷新周期(分钟) -- 每周一次(低频探测)
# ★ 19.10.9：调度**节拍**与目标周期解耦。
#   踩过（2026-10-27）：直接把 interval=10080min 挂成 job → APScheduler 首轮 = 注册时刻 + 一整个
#   周期，而魔流几乎每次部署/热重载都会「移除 + 重新注册」服务，定时器被反复归零。实测 17 小时
#   内 157 次重载、0 次探测 → 规则库永远停在旧值（CARPT 一直「无 H&R 判据」就是这么来的）。
#   现在：job 每 RULES_TICK_MINUTES 醒一次，真正的周期由持久化的 rules_probe_state 门控，
#   重载不会把周期清零；另有一次加载后补跑（见 core._rules_bootstrap_async）。
RULES_TICK_MINUTES = 10                  # 检查节拍(分钟)：醒来看一眼，到点才真探
RULES_RETRY_MIN_MINUTES = 30             # 探测失败后最短重试间隔(分钟)
RULES_RETRY_MAX_MINUTES = 360            # 失败指数退避封顶(分钟)
RULES_BOOT_DELAY_SEC = 60.0              # 插件加载后补跑探测的延迟(秒，避开初始化高峰)
RULES_PROBE_DELAY = (1.5, 3.5)           # 逐站探测之间的随机间隔(秒，礼貌限速)

# ★ 单种上传限速(KB/s)：按「种子当前状态」分档，对每个托管种子单独限速（0 = 不限）。
#   刷流档：正在刷流的种子（要冲量，给足速度，默认 5 MB/s）；
#   挂种档：魔力养护 / 跨站来源份 / 推荐（长期挂着，压低速度，默认 200 KB/s）。
#   注：咖啡等站有「恶意限速判定：单人做种 6h 内稳定 <100Kb/s」→ 挂种档不要低于 200。
SEED_UP_LIMIT_KBPS_DEFAULT = 200.0
BRUSH_SEED_UP_LIMIT_KBPS_DEFAULT = 5120.0
SEED_UP_LIMIT_APPLY_INTERVAL = 600.0      # 最快多久重扫一次（秒），避免频繁全量写

# ★ 标签模型（3.13.0）：状态账本 + 文件组账本
TAG_NEW_TIMEOUT = 24 * 3600.0             # 「静默-新」超时自动归「静默-普通」


def _cs_parse_site_hours(raw: Any) -> Dict[str, float]:
    """解析「站点保种时长」配置 → {域名: 小时}。

    接受两种形式：
      - list[str]：``["pt.btschool.club=10", "hdfans.org=24"]``（设置面板用）
      - dict：``{"pt.btschool.club": 10}``（兼容旧/直接写配置）
    域名统一去协议、去路径、转小写；小时钳在 0~720。
    """
    out: Dict[str, float] = {}
    items: List[Any] = []
    if isinstance(raw, dict):
        items = [f"{k}={v}" for k, v in raw.items()]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    elif isinstance(raw, str):
        items = raw.replace("\n", ",").split(",")
    for it in items:
        s = str(it or "").strip()
        if not s or "=" not in s:
            continue
        dom, _, hrs = s.partition("=")
        dom = dom.strip().lower()
        dom = re.sub(r"^https?://", "", dom).split("/")[0].strip()
        if not dom:
            continue
        try:
            val = float(str(hrs).strip())
        except (TypeError, ValueError):
            continue
        out[dom] = max(0.0, min(720.0, val))
    return out

# ★ 推荐甄别(刷流种价值生命周期):独立低频 worker,同样插件级单 worker + 轮转。
RECOMMEND_INTERVAL_MINUTES = 60
RECOMMEND_SCAN_MAX = 15
# ★ 15.8.22：种名只到「季」时，用**下载器文件列表**判定单集/整季（DepWeb/ADWeb 把集号
# 藏进文件名）。每轮最多查 RECOMMEND_FILES_MAX 个；查过缓存 RECOMMEND_FILES_TTL 秒。
RECOMMEND_FILES_MAX = 40
RECOMMEND_FILES_TTL = 30 * 86400
# 推荐/已在库检查:是否额外实时查媒体服务器(链);默认可关(trimemedia 实现会报错刷日志)
RECOMMEND_LIVE_LIBRARY_CHECK = False
# 站点级候选抓取共享缓存 TTL(秒):同站点的多个任务在此时窗内只抓**一份**候选,
# 避免 N 个任务重复打同一站点 → 触发流控(这正是「几十个任务」的主要压力来源)。
# 站点候选缓存 TTL(秒)--★3.7.1 与 PV 预算对齐:同站 1 次/小时,降低配额消耗。
#   改动要点:缓存改由 dtier.TierCache 托管(内存热层 + FileCache 冷层),热重载/重启不丢;
#   缓存 key 含 start_page(修正旧代码只按 site|pages 命中、游标深翻永远读第 0 页的 bug)。
SITE_FETCH_TTL = 3600.0
# 站点 PV 日预算(次/天):0=不限。抓取前查 dtier.PvLedger 今日已用;达到预算就不再打站点。
#   默认 0(不限),按站点覆盖见 settings.pv_budget;对 PTT 这类「300PV/天」的站请设 300。
PV_DEFAULT_DAILY_BUDGET = 0
PV_BUDGET_RESERVE = 20

# ★ 免费索引每轮翻页数：免费池很小且每小时只动几条，稳态 1 页就够。
#   主列表的 browse_pages（任务配置）只用于「非 NexusPHP / 拿不到免费索引」的回退路径。
FREE_INDEX_PAGES = 1          # 预算预留:接近上限时提前收手,给实时/签到留额度
# ★ 全局并发闸门:插件级限制「同时在飞」的 worker 数(刷流/检查/全站辅种合计)。
#   几十个任务若同刻开火,会一起抢线程池 + 集中打站点 → 撞流控;这里做全局封顶。
GLOBAL_WORKER_LIMIT = 6
# 站点抓取失败后的冷却(秒):失败站点在此时窗内不再重试抓取(共享给同站所有任务)。
SITE_FETCH_BACKOFF = 180.0
# 站点魔力公式抓取缓存 TTL(秒);抓取失败时只缓存 SHORT 秒后重试。
SITE_FORMULA_TTL = 3600  # ★ 7.4.0：站点上报时魔是实时值（原 12h → 显示/统计长期不更新）
SITE_FORMULA_RETRY = 30 * 60
# ★ 7.8.1：站点上报「时魔 = 0」时只认这么久的缓存——0 基本都是「站点还没把我们的种
#   算进魔力页」（刚建号 / 刚下种 / 页面缓存），钉 1h 会让 UI 长时间显示 0。
SITE_FORMULA_ZERO_TTL = 300.0
# ★ 2026-10-07（Master 口径）：读路径「直接读缓存里的最近值」——缓存（Redis）里 rete 时魔
#   站点上报时魔最长保留这么久；读到后先给前台展示，后台异步重抓并写回 Redis（stale-while-revalidate）。
#   以前抓到 > TTL(1h) 就当作「无」→ UI 闪 0/缺；现在只要 ≤ STALE_MAX 就先把旧值给 UI。
SITE_FORMULA_STALE_MAX = 6 * 3600
# /status 实时统计(每任务一次下载器查询)缓存 TTL(秒):
# 同一请求内「总览」与「任务列表」会各算一次,缓存可去重;也令 30s 轮询与二次进入更廉价。
STATS_TTL = 20
# 下载器「全部种子按标签分组」快照 TTL(秒):一次拉取全部种子(qB 一次 torrents_info),
# 供所有任务共用(替代「每任务各拉一次全量」)。冷启动 /status 由 N 次全量 → 1 次。
TAG_SNAPSHOT_TTL = 20.0
# 展示用标签快照的「最久可容忍陈旧」秒数：超过就阻塞重拉（防一直吃旧数据）
TAG_SNAPSHOT_STALE_MAX = 300.0
# 站点用户数据行缓存 TTL(秒):SiteOper.get_userdata_latest() 走 DB + 循环找域名,
# 一次 _status_heavy 含 7 任务 = 7 次同表 DB 查询。缓存使本轮 / 跨轮复用,DB 1 次/TTL。
USERDATA_ROW_TTL = 60.0
# 站点/下载器「下拉选项」缓存 TTL(秒):站点表/下载器表几乎不变,随 /status 重复拉取很浪费。
OPTIONS_TTL = 300.0
# ── 媒体资产价值闸门(2026-09-26)───────────────────────────────────────
#  我们是「影视管理」类插件:下了的资源除了刷魔力/刷流,还有「看 / 收藏」的价值。
#  命中下列标签的种子 = 已整理入库 / 跨站辅种(撑分享率)的「真·资产」
#  → 删种时**永不删除**,绝不为提效把主人真正要看/收藏的资源连文件一起删(delete_files 默认 True!)。
MEDIA_ASSET_TAGS: Tuple[str, ...] = ("已整理", "辅种")
#  另外,命中「下载历史」的种子也视为资产(覆盖"手动下的、还没被整理"的情况)。
#  历史集合按任务托管种批量查询,结果在此时长内缓存(秒),避免每轮都打 DB。
MEDIA_ASSET_HISTORY_TTL = 120.0
# 跨站「来源份 hash 集合」缓存 TTL(秒):统计/总览逐任务调它,避免每任务读一次来源份 kv。
# ★ 19.10.21:原为 crossseed.py 里的硬编码 30.0(唯一一处没有走常量的 TTL),提到这里与
#   其他 TTL 同列;过期判定改由 cacheops.value 统一(见 docs/ADR-0001-cacheops.md)。
CS_SRC_HASHES_TTL = 30.0
# H&R「各站点欠账汇总」缓存 TTL(秒):/status 逐任务调一次,9 个统计线程同时到期会
# 各算一遍(曾一天 1300+ 条「统计任务慢」告警),故除 TTL 外还要单飞(见 cacheops.SingleFlight)。
# ★ 19.10.23:原为 hr.py 里的硬编码 300(同一函数里出现两次),提到这里与其他 TTL 同列。
HR_OWED_TTL = 300.0
# ── 限时免费(促销到期)闸门(2026-09-26)──────────────────────────────
#  Pttime 等站的「免费/2X免费」是**限时**促销,到期后继续下按原价计流量。
#  候选已带出剩余免费时间(`SiteCandidateTorrent.free_remaining_sec`):
#  剩余 < 预估下载耗时 + 余量 → 不下(下了就是白送流量/魔力)。
#  参数(速度/余量)在 fetcher.FREE_ASSUMED_SPEED_MBPS / FREE_MIN_MARGIN_SEC。
#  被跳过的候选进 dead 冷却(沿用 `_dead_cooldown`,6h),避免反复评估同一颗。
# /status 整包重数据缓存 TTL(秒)--stale-while-revalidate:命中秒回,过期后台静默刷新。
# 与前端轮询 30s 对齐:TTL=30 → 每轮 30s 轮询只撞一次过期(后台静默刷新,前端秒回)。
STATUS_TTL = 30

# 元数据兜底:每轮最多处理的剧集目录数(其余下轮继续)
FALLBACK_SCAN_MAX = 30

# 云盘归档(夸克冷库):默认轮询周期 / 每轮上限
CLOUD_INTERVAL_MINUTES = 360
CLOUD_SCAN_MAX = 50

# ── 站点实时数据 + 站点流量监控(2026-09-26)────────────────────────────
#  MoviePilot 的站点账号数据走它自己的「站点数据刷新」任务(默认 6 小时一轮),
#  对展示够用,但对魔流的**决策**(任务目标达标 / 救号分享率 / 兑换提醒 / 下载量异常增长)太滞后。
#  这里直连站点用户栏页拿实时值,站点级缓存 + single-flight;抓不到自动回退 MP 数据。
LIVE_DEFAULT_TTL = 1800.0           # 抓取缓存 TTL(秒)--30min 缓存,同站 30min 内最多 1 次真实抓取
LIVE_INTERVAL_MINUTES = 30          # 看门狗轮询周期(分钟),避免 PTT 300PV/天 配额迅速耗尽
# 站点签到 / 模拟登录(借鉴「站点自动签到」插件)
SIGNIN_INTERVAL_MINUTES = 360       # 签到 worker 全量轮询周期(分钟)--同站当天已成功自动跳过
SIGNIN_TICK_MINUTES = 15            # 签到 worker 调度节拍(分钟)：只为「按 PV 节奏补失败重试」，空闲 tick 不发请求
SIGNIN_RETRY_KEYWORD = "错误|失败"   # 失败文案命中则（当天延后）重试一次
SIGNIN_QUEUE = 5                    # 并发站点数
LIVE_DOWNLOAD_ALERT_MB = 50.0       # 下载量增长告警阈值(MB/分钟)
LIVE_RATIO_TARGET = 0.5             # 分享率目标线(低于则告警)
LIVE_ALERT_COOLDOWN_MIN = 30        # 同类告警去重窗口(分钟),避免刷屏
# ★ 19.2.2：AI 入口 /agent/live 缺省「限时真抓」的等待上限(秒) —— 过期 / 未命中时
#   后台发起一次真抓并最多等这么久；拿到新值回新值，超时回上次缓存值 + 标记
#   （无缓存则 ok=false + warming），绝不把调用方挂 30~60s。UI /live 仍是纯缓存。
LIVE_AGENT_WAIT_S = 10.0
# 官种(official)列表抓取:缓存 TTL 与翻页数。
# 官种加成是「单种自身」的加成,会影响选种/删种排序,值得缓存抓取;
# 后宫加成依赖他人种子(用户级),与「选哪一颗」无关,不参与决策,故不抓取。
SITE_OFFICIAL_TTL = 12 * 3600
SITE_OFFICIAL_STALE_TTL = 7 * 86400   # 封禁/超预算时允许使用的「过期但可用」官种列表上限
OFFICIAL_PAGES = 2

# 下载限速:已下沉到 downloader_ops 的「自适应限速闸门」(_dl_gate / _dl_note_flow_control)。
# 命中流控时间隔指数加大、成功则回落;所有 .torrent 下载(含 SDK 与回落路径)统一走它。
# 旧的 _torrent_dl_throttle 已废弃(保留常量供参考)。


# ============================================================
# 复用:按「体积接近」预筛本机种子
# ============================================================

def _has_media_asset_tag(torrent: Any, extra_tags: Any = None) -> bool:
    """种子是否带「媒体资产」标签(已整理 / 辅种,或任务自定义排除标签)→ 删种时永不删除。"""
    tags = getattr(torrent, "tags", None) or []
    if not tags:
        return False
    if any(t in MEDIA_ASSET_TAGS for t in tags):
        return True
    if extra_tags and any(t in extra_tags for t in tags):
        return True
    return False


def _torrent_hash(torrent: Any) -> str:
    """取种子 infohash(小写)。"""
    return str(getattr(torrent, "hash", "") or "").strip().lower()


def torrent_data_key(torrent: Any) -> str:
    """种子「数据路径」key（判「同数据 / 共用目录」的**唯一口径**）：优先 qB ``content_path``，
    退回 ``save_path/标题``。

    ★ 坑（2026-10-07 修）：``TorrentInfo`` **没有 ``name`` 字段**（qB 的 ``name`` 映射到
    ``title``）→ 取 ``getattr(t, "name", "")`` **恒空** ⇒ ① 「共用目录 → 只删条目、不删文件」
    的护栏形同虚设（会连别人正在用的文件一起删）；② 资产目录兜底匹配退化成「同 save_path
    就算」→ 同目录下所有种都被误判成「库内资产」（静默池清理候选凭空消失）。
    """
    cp = str(getattr(torrent, "content_path", "") or "").strip().rstrip("/")
    if cp:
        return cp
    sp = str(getattr(torrent, "save_path", "") or "").rstrip("/")
    nm = str(getattr(torrent, "title", "") or getattr(torrent, "name", "") or "").strip()
    return (sp + "/" + nm) if (sp and nm) else ""


class _SizeIndex:
    """本机种子按体积索引,支持「邻近体积」查询。

    站点列表页给出的体积是**显示文本**(如 "67.93 GB"),经 `parse_size` 转成
    「四舍五入到 0.01GB」的近似字节,而下载器里的是**精确字节** → 原来用「精确相等」
    预筛几乎永远命中不了,导致跨站存量辅种恒为 0。这里改成按容差取邻近体积,
    真正是否同一资源仍由**文件列表特征码**精确判定(放宽预筛不会误辅种)。
    """

    __slots__ = ("_items", "_sizes", "_tol")

    def __init__(self, torrents: List[Any], tol: float = 0.05):
        self._tol = max(float(tol or 0.0), 0.0)
        items = []
        for t in torrents or []:
            try:
                s = int(getattr(t, "size", 0) or 0)
            except (TypeError, ValueError):
                s = 0
            if s > 0:
                items.append((s, t))
        items.sort(key=lambda x: x[0])
        self._items = items
        self._sizes = [s for s, _ in items]

    def near(self, size: int) -> List[Any]:
        """返回本机「体积与 size 相差在容差内」的种子列表(可能为空)。"""
        try:
            size = int(size or 0)
        except (TypeError, ValueError):
            return []
        if size <= 0 or not self._sizes:
            return []
        tol = self._tol
        lo = int(size * (1.0 - tol))
        hi = int(size * (1.0 + tol)) + 1
        a = bisect.bisect_left(self._sizes, lo)
        b = bisect.bisect_right(self._sizes, hi)
        return [t for _, t in self._items[a:b]]

    def __len__(self) -> int:
        return len(self._items)


# ============================================================
# 任务配置模型
# ============================================================

@dataclass
class MagicFlowTaskConfig:
    """魔流任务配置。"""
    id: str = ""
    name: str = ""
    enabled: bool = True
    site_id: int = 0
    site_domain: str = ""
    site_name: str = ""
    downloader: str = "qbittorrent"
    brush_tag: str = ""
    save_path: str = ""
    # 任务类型:bonus=刷魔力(默认);brush=刷流
    task_type: str = "bonus"
    # 运行状态(三态):running=运行中(调度开、种子正常下载/做种)
    #   seeding=做种中(停调度 + 未完成种暂停 + 已完成种继续做种)
    #   stopped=已停止(停调度 + 全部托管种暂停,保文件可逆)
    # enabled 为其派生值:enabled = (run_mode == "running")
    run_mode: str = "running"

    # 调度配置
    brush_interval: int = 5      # 刷流间隔(分钟)
    check_interval: int = 1      # 检查间隔(分钟)
    cron_expression: str = ""    # Cron 表达式(可选)
    active_time_range: str = ""  # 活跃时间段,如 "00:00-23:59"

    # 魔力配置(None = 自动推算)
    min_bonus_per_hour: Optional[float] = None   # 每小时最低魔力产出(None=按种子分布自动)
    max_keep_torrents: Optional[int] = None      # 最多保留种子数(None=按保种体积推算/不限)
    bonus_protect_threshold: Optional[float] = None  # 魔力保护阈值(None=站点当前魔力)
    min_bonus_to_keep: float = 0.0               # 最低魔力保留值(保底)
    disk_size_gb: Optional[float] = None         # 保种体积上限(GB,None=不限)
    refill_when_empty: bool = True               # 清理后主动补种
    max_add_per_run: int = 10                    # 单轮最多新增种子数(无总量上限时的每轮名额)
    max_download_concurrent: int = 10            # 本任务同时「下载中」上限(queued 不计)
    top_n: int = 30                              # 每轮参与排序处理的候选上限(≈ 每轮新增名额的 3 倍)
    browse_pages: int = 3                        # 每轮站点列表翻页数(游标深翻)

    # 存量复用(辅种)
    # ★ 自动换种:名额/磁盘/站点上限吃紧时,按边际魔力把低价值托管种换成高价值候选(程序自己决定换哪个)
    #   3.36.0 起**默认关**;且换入默认只做「零下载辅种」——绝不为几个魔力下载几十 GB 流量。
    # 跨站免费取种（3.9.0）：目标站的种子若不免费，去他站找免费同一 Release 下回来（下完由「跨站取种」分诊）
    crossseed_enabled: bool = False              # 开关（默认关，开了才会走跨站）
    crossseed_max_per_round: int = 3             # 每轮最多发起几个跨站取种
    crossseed_max_size_gb: float = 20.0          # 单个种子大小上限（GB）
    crossseed_max_sites: int = 6                 # 每个候选最多探测几个站（PV 上限）

    # 无进度清理
    cleanup_no_progress: bool = True             # 每次运行清理「没进度」的种子
    no_progress_minutes: int = 30                # 加入下载器超过该分钟数仍无进度才清理

    # 慢速清理(用「下载速度 ÷ 体积」估算,长期下不完的种子占着下载名额)
    cleanup_slow_progress: bool = True           # 清理「下载过慢」的种子
    slow_progress_grace_minutes: int = 60        # 加入后多少分钟内不判「慢」(给新种起步时间)
    slow_progress_max_hours: float = 48.0        # 按当前速度预计还要超过该小时数才下完 → 判「过慢」

    # 促销失效清理:下载中的种子若站点已不再免费(促销过期/非免费)→ 删,避免白拉流量
    purge_unfree_incomplete: bool = True         # 下载中但站点已不再免费 → 清理(回站点核对促销)

    # 自动恢复被暂停的已完成种子(暂停 = 0 产出)
    auto_resume_paused: bool = True

    # 刷流模式(task_type=brush):以「上传产出」为准的清理
    brush_grace_minutes: int = 15    # 新种加入后多少分钟内不判「无上传」
    upload_idle_minutes: int = 10    # 连续多少分钟上传低于门槛 → 清理(0=自动≈2×检查间隔)
    upload_min_kbps: int = 200       # 平均上传速率门槛(KB/s):低于此值视为「无上传」
    brush_min_leechers: int = 1      # 刷流选种标准:最小下载人数(有下载需求才下)
    brush_seed_days: int = 2         # 刷流:做种满 N 天清理换新(0=回退「无上传」判定)
    # 产出换种(刷流):单种已上传达标 / 分享率达标 → 清理换新(None=不看)
    rotate_upload_gb: Optional[float] = None
    rotate_ratio: Optional[float] = None
    # 选种排除订阅命中(刷流)
    except_subscribe: bool = True

    # 完美种保护:非零魔 ∧ 站内做种人数≤上限 ∧ 做种周数≥下限 的优质老种永久保留
    protect_perfect: bool = True
    perfect_max_seeders: int = 3
    perfect_min_weeks: float = 4.0

    # 任务目标:达到后任务自动停止(bonus=站点魔力值;brush=站点上传量 GB;None=未设)
    goal_value: Optional[float] = None

    # 考核下载模式(新手考核的「下载增量」项):本站下载量新增目标(GB)。
    # >0 且 allow_unfree_download=True 时,刷流会**允许下载非免费种**(优先大体积),
    # 直到站点下载增量凑够 download_target_gb 就自动转「做种中」(停下载、保种)。
    download_target_gb: Optional[float] = None
    allow_unfree_download: bool = False

    # Ti 口径:publish(默认,= 自发布时间,站点文档口径;配合站点真实 Ni 与站点 A 吻合)
    #          seed_time(= qB 做种时长;无发布时间时的回落值)
    ti_source: str = "publish"

    # 已处理去重
    seen_cooldown_hours: float = 24.0            # 同一候选在多少小时内不重复拉取(0=不跳过)

    # 魔力公式参数(高级,None=用站点默认 / NexusPHP 标准式)
    bonus_t0: Optional[float] = None       # 生存时间参数 T0
    bonus_n0: Optional[int] = None         # 做种人数参数 N0
    bonus_b0: Optional[float] = None       # 每小时魔力上限 B0
    bonus_l: Optional[float] = None        # 曲线参数 L
    bonus_zero_weight: Optional[float] = None  # 零魔种子权重 Wi

    # 选种配置
    size: str = ""        # 大小范围,如 "1-50"(GB)
    seeder: str = ""      # 做种人数范围,如 "1-20"
    pubtime: str = ""     # 发布时间范围(分钟)
    include: str = ""     # 包含正则
    exclude: str = ""     # 排除正则
    freeleech: str = "free"   # 只下免费(系统硬规则);仅 "2xfree" 可进一步收窄
    hr: str = ""          # H&R 过滤

    # 删除配置
    min_seed_time: int = 0      # 最低做种时间(小时)
    min_ratio: float = 0.0      # 最低分享率
    delete_files: bool = True   # 删除时是否删除文件
    exclude_zero_bonus: bool = True  # 排除零魔种子
    delete_except_tags: str = ""  # 永不删除的标签(逗号分隔,叠加「已整理/辅种」之上)

    # RSS 配置
    rss_support: bool = False   # 是否使用 RSS 模式

    # 限速配置
    up_speed: Optional[int] = None   # 上传限速(KB/s)
    dl_speed: Optional[int] = None   # 下载限速(KB/s)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "enabled": self.enabled,
            "site_id": self.site_id,
            "site_domain": self.site_domain,
            "site_name": self.site_name,
            "downloader": self.downloader,
            "brush_tag": self.brush_tag,
            "save_path": self.save_path,
            "task_type": self.task_type,
            "run_mode": self.run_mode,
            "brush_interval": self.brush_interval,
            "check_interval": self.check_interval,
            "cron_expression": self.cron_expression,
            "active_time_range": self.active_time_range,
            "min_bonus_per_hour": self.min_bonus_per_hour,
            "max_keep_torrents": self.max_keep_torrents,
            "bonus_protect_threshold": self.bonus_protect_threshold,
            "min_bonus_to_keep": self.min_bonus_to_keep,
            "disk_size_gb": self.disk_size_gb,
            "refill_when_empty": self.refill_when_empty,
            "max_add_per_run": self.max_add_per_run,
            "max_download_concurrent": self.max_download_concurrent,
            "top_n": self.top_n,
            "browse_pages": self.browse_pages,
            "crossseed_enabled": self.crossseed_enabled,
            "crossseed_max_per_round": self.crossseed_max_per_round,
            "crossseed_max_size_gb": self.crossseed_max_size_gb,
            "crossseed_max_sites": self.crossseed_max_sites,
            "cleanup_no_progress": self.cleanup_no_progress,
            "no_progress_minutes": self.no_progress_minutes,
            "cleanup_slow_progress": self.cleanup_slow_progress,
            "slow_progress_grace_minutes": self.slow_progress_grace_minutes,
            "slow_progress_max_hours": self.slow_progress_max_hours,
            "purge_unfree_incomplete": self.purge_unfree_incomplete,
            "auto_resume_paused": self.auto_resume_paused,
            "brush_grace_minutes": self.brush_grace_minutes,
            "upload_idle_minutes": self.upload_idle_minutes,
            "upload_min_kbps": self.upload_min_kbps,
            "brush_min_leechers": self.brush_min_leechers,
            "brush_seed_days": self.brush_seed_days,
            "rotate_upload_gb": self.rotate_upload_gb,
            "rotate_ratio": self.rotate_ratio,
            "except_subscribe": self.except_subscribe,
            "protect_perfect": self.protect_perfect,
            "perfect_max_seeders": self.perfect_max_seeders,
            "perfect_min_weeks": self.perfect_min_weeks,
            "goal_value": self.goal_value,
            "download_target_gb": self.download_target_gb,
            "allow_unfree_download": self.allow_unfree_download,
            "ti_source": self.ti_source,
            "seen_cooldown_hours": self.seen_cooldown_hours,
            "bonus_t0": self.bonus_t0,
            "bonus_n0": self.bonus_n0,
            "bonus_b0": self.bonus_b0,
            "bonus_l": self.bonus_l,
            "bonus_zero_weight": self.bonus_zero_weight,
            "size": self.size,
            "seeder": self.seeder,
            "pubtime": self.pubtime,
            "include": self.include,
            "exclude": self.exclude,
            "freeleech": self.freeleech,
            "hr": self.hr,
            "min_seed_time": self.min_seed_time,
            "min_ratio": self.min_ratio,
            "delete_files": self.delete_files,
            "delete_except_tags": self.delete_except_tags,
            "exclude_zero_bonus": self.exclude_zero_bonus,
            "rss_support": self.rss_support,
            "up_speed": self.up_speed,
            "dl_speed": self.dl_speed,
        }

    @staticmethod
    def from_dict(d: dict) -> "MagicFlowTaskConfig":
        config = MagicFlowTaskConfig()
        for key, value in (d or {}).items():
            if hasattr(config, key):
                setattr(config, key, value)
        # run_mode 为「运行状态」唯一真源;历史配置缺该字段时按 enabled 回退。
        raw = d or {}
        mode = normalize_run_mode(raw.get("run_mode"), raw.get("enabled", True))
        config.run_mode = mode
        config.enabled = enabled_of_run_mode(mode)
        return config


# ============================================================
# 插件主类
# ============================================================

# ★ 整理完成事件订阅（「库记」的权威来源）：直接抄本机在用的写法（episodegroupmeta/personmeta）
try:
    from app.sdk.events import eventmanager as _mf_eventmanager
    from app.schemas.types import EventType as _MFEventType
    _MF_EVENTS_READY = True
except Exception:  # noqa: BLE001
    _mf_eventmanager = None
    _MFEventType = None
    _MF_EVENTS_READY = False

# 热重载会产生新实例：只让「当前活跃实例」处理事件，避免旧实例重复写账本
_MF_ACTIVE: Any = None


def _mf_on_event(event_name: str):
    """安全注册事件处理器；没有事件总线时退化成普通方法。"""
    def _deco(fn):
        if _MF_EVENTS_READY and _MFEventType is not None:
            try:
                _etype = getattr(_MFEventType, event_name)
                return _mf_eventmanager.register(_etype)(fn)
            except Exception:  # noqa: BLE001
                return fn
        return fn
    return _deco


# ============================================================
# 跨模块可变状态（唯一真值在 common，其它模块只经访问器读写）

# ============================================================

def _mf_set_active(obj: Any) -> None:
    """记录当前活跃插件实例（热重载后旧实例不再处理事件）。"""
    global _MF_ACTIVE
    _MF_ACTIVE = obj

def _mf_active_is(obj: Any) -> bool:
    """给定实例是否为当前活跃实例。"""
    return _MF_ACTIVE is obj


# ============================================================
# ★ 契约①：任务状态机（运行状态唯一真值源 = run_mode）
# ============================================================
# 三态语义（与 UI 一致）：
#   running  运行中 —— 调度开：刷流/补种/清理 + 盯站
#   seeding  做种中 —— 调度停，但**继续盯站/纳管**（不刷流流程）
#   stopped  已停止 —— 停调度、托管种暂停（保文件、可逆）
#
# 铁律：
#   * `run_mode` 是唯一真值源；`enabled` 只是它的派生镜像（enabled = running）。
#   * 任何模块**不得**直接读 `.enabled` 做判断，一律用下面的访问器；
#     写法（赋值）只能经 `enabled_of_run_mode()`。
#   * 新增运行状态必须先在此登记，再动其它代码。
RUN_MODE_RUNNING = "running"
RUN_MODE_SEEDING = "seeding"
RUN_MODE_STOPPED = "stopped"
RUN_MODES: Tuple[str, ...] = (RUN_MODE_RUNNING, RUN_MODE_SEEDING, RUN_MODE_STOPPED)


def normalize_run_mode(mode: Any, enabled: Any = None) -> str:
    """规整运行状态到三态之一；非法/缺失时按 `enabled` 回退（默认 running）。"""
    text = str(mode or "").strip().lower()
    if text in RUN_MODES:
        return text
    if enabled is None:
        return RUN_MODE_RUNNING
    return RUN_MODE_RUNNING if bool(enabled) else RUN_MODE_STOPPED


def enabled_of_run_mode(mode: Any, enabled: Any = None) -> bool:
    """`enabled` 的唯一算法：只有「运行中」才算 enabled。"""
    return normalize_run_mode(mode, enabled) == RUN_MODE_RUNNING


def run_mode_of(task: Any) -> str:
    """读任务的运行状态（历史配置缺 run_mode 时按 enabled 回退）。"""
    return normalize_run_mode(
        getattr(task, "run_mode", "") or "",
        getattr(task, "enabled", True),
    )


def task_is_participating(task: Any) -> bool:
    """任务是否参与调度域（running 或 seeding；= 未被用户停止）。"""
    return run_mode_of(task) != RUN_MODE_STOPPED


def task_is_running(task: Any) -> bool:
    """任务是否「运行中」（会跑刷流/补种/清理流程）。"""
    return run_mode_of(task) == RUN_MODE_RUNNING


# ============================================================
# ★ 未完成下载无 H&R 义务（Master 2026-10-07 16:19「没有下完的内容没有 h&r 我可以删除」）
# ============================================================
def hr_incomplete(torrent: Any, ratio: Any = None) -> bool:
    """该种是否**尚未达到「完成」完成度**（``progress < ratio``）—— 未完成 ⇒ **无 H&R 义务**。

    Master 拍板：未下完的内容在站上不计（未达 H&R 触发阈），所以清理面/删除闸门
    对「未完成」的种不应以 H&R 为由硬拦。

    ``ratio``：“完成”的**完成度阈值**（0~1；``None`` → ``HR_COMPLETE_RATIO_DEFAULT``）。
    Master 2026-10-07 16:35：「完成度改成可设置，如果真有那种，我们加个完成度的判定就好了」
    → 若某站「下载中即计 H&R」，把设置里的阈值调低（如 0.5）即可。

    **fail-safe**：progress 读不到 / 非法 / 为 None → 返回 ``False``（当作已完成，**不豁免**）。

    ★ 单一真值源：H&R 判定链（``features/hr.py::_hr_obligation[_by_seed]``）与
    删除断言（``features/deletegate.py::_delete_bill_assert``）共用本函数。
    """
    try:
        p = getattr(torrent, "progress", None)
    except Exception:  # noqa: BLE001
        return False
    if p is None:
        return False
    try:
        return float(p) < float(ratio if ratio is not None else HR_COMPLETE_RATIO_DEFAULT)
    except (TypeError, ValueError):
        return False


def hr_complete_ratio_of(obj: Any, dom: Any = "", default: Any = None) -> float:
    """从插件实例取「完成度阈值」（``obj._hr_complete_ratio(dom)``）；取不到 → 默认常量。

    ★ 站点覆盖 > 全局默认：某站「下载中即计 H&R」（例：20%）→ 站点规则库给
    ``complete_ratio=0.2`` 即可（正常站继续走全局 0.999）。
    """
    _d = HR_COMPLETE_RATIO_DEFAULT if default is None else default
    try:
        return float(obj._hr_complete_ratio(dom))
    except Exception:  # noqa: BLE001
        try:
            return float(obj._hr_complete_ratio())
        except Exception:  # noqa: BLE001
            try:
                return float(_d)
            except (TypeError, ValueError):
                return HR_COMPLETE_RATIO_DEFAULT


# ★ 19.10.11：「已下完」的**结构判定**阈值 —— 与 H&R 可配阈值 ``HR_COMPLETE_RATIO_DEFAULT`` 是两回事。
#   这里回答的是「本机文件全不全」（辅种源能不能用 / 能不能入库 / 清理时该用 seeding_time 还是 age），
#   **不随站点配置变化**：某站「下载中即计 H&R」只影响义务，不影响文件是否完整。
DOWNLOAD_DONE_RATIO = 0.999


def torrent_done(torrent: Any, ratio: Any = None) -> bool:
    """结构判定：该种**已下完**（文件完整）—— 与 H&R 义务口径无关。

    ★ 与 ``hr_incomplete`` 的分工（别混用）：
      · ``hr_incomplete(t, ratio)`` —— 「站上算不算完成、有没有 H&R 义务」，
        ``ratio`` **可配**（站点覆盖 > 全局默认），fail-safe 是**不豁免**（读不到 → 当有义务）；
      · 本函数 —— 「本机文件全不全」，阈值固定 ``DOWNLOAD_DONE_RATIO``，
        fail-safe 是**当作未下完**（读不到 → False：不去辅种、不入库、不写历史）。

    适用：辅种源校验、下完才入库 / 写历史、清理时取 seeding_time 还是 age。
    **不适用**：任何「要不要计 H&R 义务」的判断 —— 那些必须走 ``hr_incomplete``
    或 ``hr_complete_ratio_of``，否则用户把阈值调低会失效
    （``tools/test_p4_hr_conservative.py`` [E] 段有源码护栏守着 hr.py / core.py）。

    ⚠ 反向 fail-safe 的调用点（读不到 progress 要**放行**，如 ``reuse._reuse_local_complete``）
    **不要**换成这个函数 —— 那是另一个语义，换了会静默改变行为。
    """
    try:
        p = getattr(torrent, "progress", None)
    except Exception:  # noqa: BLE001
        return False
    if p is None:
        return False
    try:
        return float(p) >= float(ratio if ratio is not None else DOWNLOAD_DONE_RATIO)
    except (TypeError, ValueError):
        return False


def site_type_rows(indexers: Any) -> List[Dict[str, Any]]:
    """把 MoviePilot 站点索引器列表归一成「站点 → 分类类型」清单（纯函数，2026-10-10）。

    用途：``GET /agent/sites/types``（人机同源）——让 AI / UI **一眼看清每个站的
    ``movie/tv/music`` 分类 id**（各站**不统一**，见 ``docs/site-type-map.md``）与站点
    自声明的 ``media_type``。**只读 MP 真值**（``SitesHelper().get_indexers()`` 的
    ``category`` / ``media_type`` 字段，与搜索层 ``IndexerModule`` 同源）。

    ★ 红线（Master 2026-10-10）：**类型真值一律用 MP** —— 本函数只做「读 + 归一」，
    **绝不自己造分类、不替 MP 判类型、不私自回退**。

    输入：``get_indexers()`` 的原始 ``list[dict]``（缺字段 / 异常输入一律容忍）。
    输出：``[{id, name, domain, declared_media_type, movie[], tv[], music[],
    supports{movie,tv,music}, category_count}]``，站点 id 升序（缺 id 排后）。
    分类项 = ``{id, cat, desc}``（同 MP ``category`` schema）。
    """
    rows: List[Dict[str, Any]] = []

    def _bucket(cat: Any, key: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for item in (cat.get(key) or []) if isinstance(cat, dict) else []:
            if not isinstance(item, dict):
                continue
            cid = item.get("id")
            if cid is None:
                continue
            out.append({
                "id": cid,
                "cat": str(item.get("cat") or ""),
                "desc": str(item.get("desc") or ""),
            })
        return out

    def _mt(raw: Any) -> str:
        if raw is None:
            return ""
        if isinstance(raw, (list, tuple)):
            return ",".join(str(x) for x in raw)
        return str(raw)

    for it in indexers or []:
        if not isinstance(it, dict):
            continue
        cat = it.get("category")
        movie = _bucket(cat, "movie")
        tv = _bucket(cat, "tv")
        music = _bucket(cat, "music")
        rows.append({
            "id": it.get("id"),
            "name": str(it.get("name") or ""),
            "domain": str(it.get("domain") or "").strip().lower(),
            "declared_media_type": _mt(it.get("media_type")),
            "movie": movie,
            "tv": tv,
            "music": music,
            "supports": {"movie": bool(movie), "tv": bool(tv), "music": bool(music)},
            "category_count": len(movie) + len(tv) + len(music),
        })

    def _key(row: Dict[str, Any]):
        sid = row.get("id")
        return (0, sid) if isinstance(sid, int) else (1, str(sid or ""))

    rows.sort(key=_key)
    return rows


# ============================================================
# ★ 决策路径「一轮只拉一次 qB 全量快照」（P0 性能重构，2026-10-05）
# ============================================================
# 决策快照必须每轮入口显式重拉（阻塞版 ``_tag_all_torrents``），再**显式传参**给下游
# 决策函数（形如 ``snap=None`` 的可选参数）；调用方传了就复用，没传就照旧自己拉
# （向后兼容）。这里只提供「同一轮内复用」的**观测**（计数 + 计时），
# **不做跨轮 SWR 缓存** —— 决策新鲜度红线：决策=阻塞、展示=SWR。
class SnapshotRound:
    """决策轮快照复用跟踪器（模块级工厂单例，**纯观测**，不含决策状态）。"""

    __slots__ = ("_round_id", "_pulls", "_started", "_open")

    def __init__(self) -> None:
        self._round_id = 0
        self._pulls = 0
        self._started = 0.0
        self._open = False

    def begin(self) -> int:
        """标记新一轮决策开始：归零计数 + 记时。返回轮次 id。

        ★ 若当前已有一轮**未收尾**（嵌套调用，如一轮里再进删除闸门），
        则不重置 —— 否则内层会把外层的 `pulls` 清零，观测失真。
        """
        if self._open:
            return self._round_id
        self._round_id += 1
        self._pulls = 0
        self._started = time.time()
        self._open = True
        return self._round_id

    def end(self) -> Dict[str, Any]:
        """标记当前轮收尾；返回本轮观测。"""
        out = self.stats()
        self._open = False
        return out

    def note_pull(self, n: int = 1) -> None:
        """本轮内发生一次决策快照拉取（计数 +n）。"""
        self._pulls += int(n or 0)

    def stats(self) -> Dict[str, Any]:
        """本轮观测：``{round_id, pulls, elapsed_ms}``。"""
        return {
            "round_id": self._round_id,
            "pulls": self._pulls,
            "elapsed_ms": round((time.time() - self._started) * 1000.0, 1) if self._started else 0.0,
        }


def _get_snapshot_round() -> "SnapshotRound":
    """模块级工厂：跨热重载存活的快照轮跟踪器单例（走 ``shared.singleton``，非决策状态）。

    ★ 19.10.25 起槽位从「模块属性 ``mod.snapshot_round``」换成「注册表 ``instances``」。
      没有做旧槽迁移：它只装本轮拉取计数，重建等于归零，下一次 ``begin_decision_round``
      本来就会重置 —— 与 19.10.17 那次「静默换语义」不同，这里换的是计数起点，不影响判定。
    """
    from . import shared
    return shared.singleton("snapshot_round", SnapshotRound, SnapshotRound)


def begin_decision_round() -> int:
    """新一轮决策开始：归零快照计数并记时。返回轮次 id。"""
    return _get_snapshot_round().begin()


def note_snapshot_pull(n: int = 1) -> None:
    """本轮内发生一次决策快照拉取（计数 +n）。"""
    _get_snapshot_round().note_pull(n)


def decision_round_stats() -> Dict[str, Any]:
    """本轮决策快照拉取观测：``{round_id, pulls, elapsed_ms}``。"""
    return _get_snapshot_round().stats()


def end_decision_round() -> Dict[str, Any]:
    """标记当前决策轮收尾（后续 ``begin`` 才会新开一轮）。"""
    return _get_snapshot_round().end()


# ============================================================
# ★ 不泄密：凭据脱敏（**单一真值源**，UI 出口 / AI 出口共用）
# ============================================================
#: 键名命中即视为密文：非空字符串值 → ``"***"``，并补 ``<key>_set=True`` 保住「是否已配置」。
SECRET_KEYS = frozenset({
    "token", "iyuu_token", "cloud_openlist_token", "cloud_token", "cookie", "site_cookie",
    "passkey", "downhash", "authkey", "rsskey",
    "credential", "credentials", "apikey", "api_key", "apikeys",
    "password", "passwd", "secret", "private_key", "access_token", "refresh_token",
    "user_agent", "ua", "authorization",
})

#: 掩码哨兵：出口回显的密文值。保存路径遇到「空 或 本哨兵」= **不修改**，
#: 防止「出口回显掩码 → 前端原样存回 → 真值被写成 `***`」。
SECRET_MASK = "***"


def is_secret_key(key: Any) -> bool:
    """键名是否属凭据面（大小写不敏感、忽略首尾空白；非字符串 → False）。"""
    return isinstance(key, str) and key.strip().lower() in SECRET_KEYS


def is_secret_blank(value: Any) -> bool:
    """值是否「空 或 掩码」——保存路径据此判定为「不修改」。"""
    if value is None:
        return True
    text = str(value).strip()
    return not text or text == SECRET_MASK


def redact_secrets(obj: Any) -> Any:
    """递归剥密（纯函数）：密文键的**非空字符串**值 → ``"***"``。

    - 布尔/数字/空值原样保留（``{"token": False}`` = 未配置 → 不遮）
    - 被遮的键补 ``<key>_set: True``，保证「是否已配置」仍可判定
    - dict/list 递归；其它类型原样返回
    - 键名大小写不敏感，但**保留原键名**出口
    """
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            key = k.strip().lower() if isinstance(k, str) else ""
            if key in SECRET_KEYS and isinstance(v, str) and v.strip():
                out[k] = SECRET_MASK
                out[key + "_set"] = True
            else:
                out[k] = redact_secrets(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact_secrets(x) for x in obj]
    return obj


#: 「IYUU 站点密钥表」字段名（`src/utils.js::normalizeIyuuSites` 的 KEYS 同集合）。
#: 单独列出、**不并进** `SECRET_KEYS`：`uid` 是通用短键名，进全局表会误伤别处
#: 同名的**显示字段**（如站点 uid 列表）；只在密钥表这一处按字段名遮。
IYUU_SECRET_FIELDS = ("passkey", "uid", "downhash", "authkey", "rsskey")


def mask_secret_fields(mapping: Any) -> Dict[str, Any]:
    """遮「IYUU 密钥表」一行：`IYUU_SECRET_FIELDS` 的非空值 → `***` + `<field>_set=True`。

    非密钥字段走 `redact_secrets`（保证嵌在里面的 `token` 之类也被遮）。
    """
    out: Dict[str, Any] = {}
    for k, v in dict(mapping or {}).items():
        key = str(k or "").strip().lower()
        if key in IYUU_SECRET_FIELDS or is_secret_key(key):
            if isinstance(v, str) and v.strip():
                out[k] = SECRET_MASK
                out[key + "_set"] = True
            else:
                out[k] = v if v is not None else ""
        else:
            out[k] = redact_secrets(v)
    return out


#: URL 查询串里属「口令」的参数名 —— 仅用于**诊断回显**时遮值（不影响 URL 的实际用途）。
_URL_SECRET_PARAMS = frozenset({
    "passkey", "authkey", "rsskey", "downhash", "key", "token", "apikey", "api_key",
    "secret", "password", "passwd", "uid", "hash", "sign", "sig",
})


def mask_url_secrets(url: Any) -> str:
    """把 URL 查询串里口令类参数的值换成 ``***``（**只改值**，路径/参数名/顺序不变）。

    用于「诊断回显」（如全站辅种的 `url_sample`）：站点下载链常带 `?passkey=…`，
    整条回给浏览器/日志就等于把口令又抄了一遍；遮值后仍能看出链接拼没拼对。
    """
    text = str(url or "")
    if "?" not in text:
        return text
    head, _, query = text.partition("?")
    frag = ""
    if "#" in query:
        query, _, frag = query.partition("#")
    parts: List[str] = []
    for part in query.split("&"):
        if not part:
            continue
        name, sep, _val = part.partition("=")
        if sep and name.strip().lower() in _URL_SECRET_PARAMS:
            parts.append(f"{name}={SECRET_MASK}")
        else:
            parts.append(part)
    out = head + "?" + "&".join(parts)
    return out + ("#" + frag if frag else "")


#: 「长口令串」候选：连续 ≥16 位字母/数字/下划线/连字符（passkey/hash/apikey 的常见形态）。
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]{16,}")


def mask_long_tokens(text: Any, min_len: int = 16) -> str:
    """把文本里的长口令串遮成 ``***``（诊断片段回显用；短词/标签不动，保住可读性）。"""
    pat = _LONG_TOKEN_RE if min_len == 16 else re.compile(rf"[A-Za-z0-9_\-]{{{int(min_len)},}}")
    return pat.sub(SECRET_MASK, str(text or ""))


def payload_ver(payload: Any, drop_keys: Tuple[str, ...] = ()) -> str:
    """内容指纹（16 位 sha1 前缀）：给「数据没变就别重传」用（19.12.62）。

    为什么不是 HTTP ETag / Last-Modified：浏览器与中间层（FRP、宿主的响应包装）
    对 304 的处理不受我们控制，而这条链路是 `插件前端 → 宿主 → 反代`，任何一个
    环节把条件请求吃掉，前端就会拿到空体。改成**应用层版本号**后，判据完全在我们
    自己手里：前端带上上次的 `ver`，服务端算完比对，不同才回全量。

    `drop_keys` 用来剔除**纯随时间长跑**的字段（如 `site_bonus_age_s` 这类
    「距上次采样过去多少秒」）。它们每轮询一次就变一个值，留着会让指纹永远变，
    优化直接归零；剔除只影响指纹，下发的全量里照样有这些字段。

    `sort_keys` + 紧凑分隔符保证同一份数据每次得到同一个值；`default=str` 让
    偶发的 datetime / Decimal 之类不至于抛异常（宁可退化也不报错）。
    """
    raw = json.dumps(_ver_project(payload, frozenset(drop_keys)), ensure_ascii=False,
                     sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


#: 19.12.63 —— 服务端快照差分。
#:
#: 指纹只回答「变没变」，差分回答「变了哪几个叶子」。把 payload 展平成
#: ``路径 JSON 数组字符串 → 叶子值``（如 ``["tasks",12,"state"]``），
#: 路径用 JSON 编码而不是点号拼接，是因为站点名 / 域名做 key 时会带点号，
#: 点号路径会歧义；数组下标用整数，前端按段逐层走即可。
#:
#: **判据是「结构完全一致」**：只要叶子路径集合发生增减（新增/删除任务、
#: 阶段链多一个节点），就不发补丁、直接回全量。这样前端补丁只需做赋值，
#: 永远不用猜「这个数组该不该缩容」，不可能出现半应用状态。
def payload_leaves(payload: Any, drop_keys: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """展平 payload；返回 ``{路径JSON: 叶子值}``。不修改入参。"""
    out: Dict[str, Any] = {}
    _walk_leaves(_ver_project(payload, frozenset(drop_keys)), (), out)
    return out


def _walk_leaves(obj: Any, path: Tuple[Any, ...], out: Dict[str, Any]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            _walk_leaves(v, path + (str(k),), out)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _walk_leaves(v, path + (i,), out)
    else:
        out[json.dumps(list(path), ensure_ascii=False, separators=(",", ":"))] = obj


def _same_leaf(a: Any, b: Any) -> bool:
    """严格比较叶子：类型不同即视为变化（避免 true/1 在 json 里不同而 == 相同）。"""
    if type(a) is not type(b):
        return False
    if isinstance(a, float) and a != a and b != b:  # 双 NaN
        return True
    return bool(a == b)


def payload_patch(old: Dict[str, Any], new: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """结构一致时返回「变化的叶子」补丁；结构变化返回 None（调用方回全量）。

    返回空 dict 表示内容完全没变（等价于 `changed:false`）。
    """
    if len(old) != len(new) or set(old) != set(new):
        return None
    return {k: v for k, v in new.items() if not _same_leaf(old[k], v)}


def _ver_project(obj: Any, drop: "frozenset[str]") -> Any:
    """按 `drop` 剔除键后重建结构（不修改入参）。"""
    if not drop:
        return obj
    if isinstance(obj, dict):
        return {k: _ver_project(v, drop) for k, v in obj.items() if k not in drop}
    if isinstance(obj, (list, tuple)):
        return [_ver_project(v, drop) for v in obj]
    return obj


# ★ 19.16.95：「9kg」带图新种（馒头成人区）。**独立板块**，不是第二个点播：
#   数据源是馒头官方订阅（API 签发），链接里带 `categories=` 筛选；XML 描述直接带封面图。
#   链接由插件自存（不写 MP 站点 rss 列），到期前带分类**重签**，不靠手工粘贴。
RSS9KG_KEY = "rss_9kg"                     # {"cats","links":{"0":{url,minted_at},"410":{…}},"names","site_id","page_size","at"}
RSS9KG_DEFAULT_CATS = "432,431,429,410,436"  # 馒头 9kg 常用分类（界面上可改）
RSS9KG_PAGE_SIZE = 100                      # 一次签发/抓取多少条：**每个分类各自一页 100 条**
RSS9KG_TTL = 300.0                          # 新鲜窗口（秒）：超过就算旧，但旧数据仍先给
RSS9KG_STALE_TTL = 30 * 60.0                # ★ 19.17.18 可复用窗口：过期数据留 30 分钟，
                                            #   先返回再后台重抓，打开/刷新都不用等站点
RSS9KG_COVER_TTL = 7 * 86400.0              # 封面磁盘缓存：同一张图只抓一次
RSS9KG_COVER_MAX_BYTES = 8 * 1024 * 1024    # 单张上限，超了按「不是封面」丢弃
RSS9KG_MINT_AHEAD_DAYS = 5                  # 剩 5 天就重签（和普通订阅的 15 天分开：
                                            #   9kg 只有这一个链接在用，早签早安心）
