# -*- coding: utf-8 -*-
"""魔流 · 13 张自有表（MP 官方插件数据库）

设计（Master 2026-09-30 16:51 定稿）：用 MP 官方 `get_database_models()` 建**插件专属库**，
不再把账本塞进 ``plugindata`` 的 kv 行。

    mf_site      站点表
    mf_seed      种子表（很薄：只做关联）
    mf_resource  资源表（中心：身份 + H&R + 体积）
    mf_identity  身份表
    mf_task      任务表（任务类型 / 任务状态）
    mf_deck      满魔套牌存档表（§5.2）
    mf_crossseed 跨站复种表
    mf_reseed    补种记录表
    mf_claim     站点认领/收益表
    mf_run       运行时 kv 表
    mf_bills     H&R 账单表（★ 19.0.0：hr_bills.json + Redis hrbills:* → 本表）
    mf_bill_events H&R 账单审计事件表（★ 任务 98：append-only，只增不改不删）
    mf_deletions 删除台账表（★ 19.0.0：deletions.jsonl → 本表，只增不减）
    mf_journal   操作日志表（★ 19.0.0：operations.json + Redis ops:* → 本表）

- ★ **主键契约（2026-10-10）**：``mf_resource.resource_id`` = **内容寻址主键**
  （种子文件特征码 sha1），**禁改**；写入须过 ``_STRONG_RID`` 断言（见
  ``ledger.py`` 的 ``save_groups`` / ``_touch_resource`` 护栏）；算法若要升级 →
  **显式迁移**（重指纹 + 去重），**绝不当重建处理**。
- ★ **19.0.0 存储收口**（docs/PLAN-ledger-consolidation.md）：最后 3 张仍以
  JSON/Redis 落地的真值表（账单/删除/日志）收进 PG —— **一个后端**；mf_reseed
  补 alive/last_seen/seen_by 生命周期列；JSON 仅作离线（无 app.* 的单测）降级
  路径，生产环境不再有第二个真值源。
- 模型基类由 ``plugin_declarative_base()`` 产出：插件热重载会重新执行本模块 → 每次拿到
  干净的 ``MetaData``，不会重复定义表；
- 表由 MP 在插件启动时一并建立（我们声明了 migrations 目录时才会改走 alembic，这里不用）；
- 所有 JSON 列走 SQLAlchemy ``JSON``（sqlite/postgres 通吃）。
"""

from __future__ import annotations

import threading
from typing import Any, List

from sqlalchemy import JSON as _JSON
from sqlalchemy import Boolean, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

try:  # 生产：走 MP 官方声明式基类（独立 MetaData）
    from app.sdk.database import plugin_declarative_base
except Exception:  # noqa: BLE001  # 本地/离线（无 app.*）时退化为标准基类，便于单测
    from sqlalchemy.orm import DeclarativeBase as _DeclarativeBase

    def plugin_declarative_base():  # type: ignore[misc]
        # ★ 19.12.43：sqlalchemy 2.x 禁止直接拿 DeclarativeBase 当基类
        #   （InvalidRequestError: Cannot use 'DeclarativeBase' directly）——
        #   必须返回一个**子类**。只影响离线单测路径（生产走上面 app.sdk）。
        return type("_MFOfflineBase", (_DeclarativeBase,), {})

Base = plugin_declarative_base()


class SiteRow(Base):
    """站点表。运维/证据链字段一并落在这里（原来散在 site_rules/site_caps/pv_*/bday*）。"""

    __tablename__ = "mf_site"

    site_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(120))
    domain: Mapped[str | None] = mapped_column(String(200), index=True)
    domains: Mapped[Any | None] = mapped_column(_JSON, default=list)      # 别名
    mp_site_id: Mapped[int | None] = mapped_column(Integer)
    iyuu_sid: Mapped[int | None] = mapped_column(Integer)
    base_url: Mapped[str | None] = mapped_column(String(300))
    is_https: Mapped[bool | None] = mapped_column(Boolean)
    # 取种
    framework: Mapped[str | None] = mapped_column(String(40))
    api_channel: Mapped[str | None] = mapped_column(String(40))
    credential: Mapped[Any | None] = mapped_column(_JSON, default=dict)    # 口令/apikey/cookie(密文)
    # 站点规则
    hr: Mapped[bool | None] = mapped_column(Boolean)
    hr_src: Mapped[str | None] = mapped_column(String(40))
    seed_hours: Mapped[float | None] = mapped_column(Float)
    seed_hours_retired: Mapped[float | None] = mapped_column(Float)
    seed_need_hours: Mapped[float | None] = mapped_column(Float)
    seed_cap: Mapped[int | None] = mapped_column(Integer)
    seed_window_hours: Mapped[float | None] = mapped_column(Float)
    exam_avg_hours: Mapped[float | None] = mapped_column(Float)
    # 免费规则
    free_index: Mapped[bool | None] = mapped_column(Boolean)
    free_spstates: Mapped[Any | None] = mapped_column(_JSON, default=list)
    promo_in_list: Mapped[bool | None] = mapped_column(Boolean)
    page_param: Mapped[str | None] = mapped_column(String(40))
    # 运维
    pv_budget: Mapped[int | None] = mapped_column(Integer)
    pv_usage: Mapped[Any | None] = mapped_column(_JSON, default=dict)
    pv_block: Mapped[float | None] = mapped_column(Float)
    signin: Mapped[Any | None] = mapped_column(_JSON, default=dict)
    alerts: Mapped[Any | None] = mapped_column(_JSON, default=dict)
    # ★ 17.5.0 站点生命周期：MP 侧删站 → **只标记不删行**（NULL ≡ active）。
    #   status ∈ {"deleted"}；行与按 mp_site_id 存的标量（pv_budget/pv_block/规则）原样保留，
    #   以便站点在 MP 里被重新加回时**无损恢复**（真值源 = 所有站点引用 − MP 站点表）。
    status: Mapped[str | None] = mapped_column(String(20))
    deleted_at: Mapped[float | None] = mapped_column(Float)
    deleted_reason: Mapped[str | None] = mapped_column(String(40))
    # 证据链
    source: Mapped[str | None] = mapped_column(String(40))
    confidence: Mapped[str | None] = mapped_column(String(20))
    evidence: Mapped[str | None] = mapped_column(Text)
    probed_at: Mapped[float | None] = mapped_column(Float)
    probe_ver: Mapped[int | None] = mapped_column(Integer)
    rule_url: Mapped[str | None] = mapped_column(String(300))
    rule_label: Mapped[str | None] = mapped_column(String(200))
    rule_src: Mapped[str | None] = mapped_column(String(200))
    rule_mail_id: Mapped[str | None] = mapped_column(String(80))
    rule_mail_subject: Mapped[str | None] = mapped_column(String(300))
    # ★ 12.1.0 WS2：site_rules kv → mf_site 真列（新增 3 列 + 兜底 JSON）
    note: Mapped[str | None] = mapped_column(Text)
    exam_evidence: Mapped[str | None] = mapped_column(Text)
    per_torrent_hr: Mapped[bool | None] = mapped_column(Boolean)
    rules_extra: Mapped[Any | None] = mapped_column(_JSON, default=dict)  # 映射后仍未覆盖的键（防丢字段）
    caps: Mapped[Any | None] = mapped_column(_JSON, default=dict)         # site_caps 探测缓存（整条 rec）
    created: Mapped[float | None] = mapped_column(Float)
    updated: Mapped[float | None] = mapped_column(Float)


class CrossSeedRow(Base):
    """跨站来源份（他站那份）的 H&R 保种保护账本表（★ 12.1.0 WS2）。

    原来持久化在 plugindata kv ``crossseed_sources``；12.1.0 起并入表（唯一真值源）。
    不复用 ``mf_seed``（避免「来源份」被当成种子账本成员 → 污染静默池/审计）。
    """

    __tablename__ = "mf_crossseed"

    sib_hash: Mapped[str] = mapped_column(String(64), primary_key=True)   # 他站那份的 infohash
    site_b_domain: Mapped[str | None] = mapped_column(String(200), index=True)  # 来源站域名
    site_a: Mapped[str | None] = mapped_column(String(40))          # 目标站名
    site_b: Mapped[str | None] = mapped_column(String(40))          # 来源站名
    a_hash: Mapped[str | None] = mapped_column(String(64))          # 目标站那份 hash
    title: Mapped[str | None] = mapped_column(String(400))
    size_gb: Mapped[float | None] = mapped_column(Float)
    hit_and_run: Mapped[bool | None] = mapped_column(Boolean)
    hours: Mapped[float | None] = mapped_column(Float)
    seed_until: Mapped[float | None] = mapped_column(Float)
    downloader: Mapped[str | None] = mapped_column(String(80))
    seeded_sec: Mapped[float | None] = mapped_column(Float)
    files_shared: Mapped[bool | None] = mapped_column(Boolean)
    task_id: Mapped[str | None] = mapped_column(String(64))
    task_name: Mapped[str | None] = mapped_column(String(200))
    backfilled: Mapped[bool | None] = mapped_column(Boolean)
    done: Mapped[bool | None] = mapped_column(Boolean)
    extra: Mapped[Any | None] = mapped_column(_JSON, default=dict)   # 映射后仍未覆盖的键（resource_id/need_hours/pool 等）
    # ★ 12.2.0：跨站「取种台账」（crossseed_pending kv → 本列；14.0.0 起不再回辅/不落 A 站种子）
    pending: Mapped[Any | None] = mapped_column(_JSON, default=dict)
    created: Mapped[float | None] = mapped_column(Float)
    updated: Mapped[float | None] = mapped_column(Float)


class ResourceRow(Base):
    """资源表（中心）：身份唯一、H&R 唯一、体积唯一。"""

    __tablename__ = "mf_resource"

    resource_id: Mapped[str] = mapped_column(String(64), primary_key=True)   # 文件特征码
    size_gb: Mapped[float | None] = mapped_column(Float)
    files_shared: Mapped[bool | None] = mapped_column(Boolean)
    source_site_id: Mapped[int | None] = mapped_column(Integer, index=True)
    source_hash: Mapped[str | None] = mapped_column(String(64))
    identity: Mapped[str | None] = mapped_column(String(20), index=True)
    identity_at: Mapped[float | None] = mapped_column(Float)
    identity_by: Mapped[str | None] = mapped_column(String(40))
    hrs: Mapped[Any | None] = mapped_column(_JSON, default=list)   # 变长集合：保持 JSON
    grouped: Mapped[bool | None] = mapped_column(Boolean, default=False)  # 是否「下完成组」（账本口径的资源）
    source_site_name: Mapped[str | None] = mapped_column(String(120))     # 站点关联不上时的兜底（原 extra）
    # --- 入库真列（6.1.0 由 library 收敛；2026-10-11：4 列 lib_* 并成 1 个 library JSON）---
    in_library: Mapped[bool | None] = mapped_column(Boolean)
    library: Mapped[Any | None] = mapped_column(_JSON, default=dict)   # {first_at,updated,path,media_id}；**不含** in_library（那是独立 bool 真列）
    # --- 评分（豆瓣，活列）---
    rating: Mapped[float | None] = mapped_column(Float)
    # --- 推荐复核结论（★ 12.0.0 由幽灵字段转真列：随资源记，重启不丢）---
    #    旧写法只 put 进种子内存 rec（seed_row 不落它）→ 重启即丢。
    asset_recheck: Mapped[str | None] = mapped_column(String(20))
    asset_recheck_at: Mapped[float | None] = mapped_column(Float)
    created: Mapped[float | None] = mapped_column(Float)
    updated: Mapped[float | None] = mapped_column(Float)


class SeedRow(Base):
    """种子表（很薄）：只做关联；身份/H&R/体积全顺 resource_id 查。"""

    __tablename__ = "mf_seed"

    hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    site_id: Mapped[int | None] = mapped_column(Integer, index=True)
    resource_id: Mapped[str | None] = mapped_column(String(64), index=True)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)   # 空 = 静默（不在岗）
    published_at: Mapped[float | None] = mapped_column(Float)             # 站点口径发布时间
    # ★ 2026-10-11（DESIGN-RESOURCE-SEED §2）：来源站判据的「每份事实」，首见落、write-once。
    origin_site: Mapped[str | None] = mapped_column(String(120))          # 真实来源站（=该份所属站）
    added_at: Mapped[float | None] = mapped_column(Float)                 # 加入下载器时刻（qB added_on）
    completed_at: Mapped[float | None] = mapped_column(Float)             # 完成时刻（qB completion_on）
    reused: Mapped[bool | None] = mapped_column(Boolean)                  # 是否复用份（downloaded≈0）
    vfy_miss: Mapped[int] = mapped_column(Integer, default=0)             # 巡检连续未命中
    # ★ 7.0.0 标签退役：之前 6.1.0 的台账/组员/影子真列（state/title/reason/asset/taken_*/verify_*/
    #   crossseed/downloader/ts/created/in_group/m_*/mmbr/rt）统一退役 → 状态走 resource.identity，
    #   体积/H&R 走 resource，发布进度/算职/状态走下载器实况。老库残留列 ORM 不声明 → 不 SELECT，
    #   无害（需清理跑 tools/cleanup_legacy_ledger.py）。
    # ★ 12.2.0：种子面剩余 kv → 薄列（rescue_stall / ondemand_pending）
    rescue: Mapped[Any | None] = mapped_column(_JSON, default=dict)   # {hash: ts}（停滞起算时间）
    pending: Mapped[Any | None] = mapped_column(_JSON, default=dict)  # {hash: {…}}（点播待办）
    updated: Mapped[float | None] = mapped_column(Float)


class IdentityRow(Base):
    """身份表：新 / 资源 / 普通（现为硬编码字面量，收敛到这张表）。"""

    __tablename__ = "mf_identity"

    code: Mapped[str] = mapped_column(String(20), primary_key=True)
    is_asset: Mapped[bool] = mapped_column(Boolean, default=False)     # 是不是「合格资源」
    need_observe: Mapped[bool] = mapped_column(Boolean, default=False)  # 要不要走观察期
    can_cleanup: Mapped[bool] = mapped_column(Boolean, default=True)
    order: Mapped[int] = mapped_column(Integer, default=0)
    label: Mapped[str | None] = mapped_column(String(40))


class TaskRow(Base):
    """任务表：核心列 + 其余参数进 ``params`` JSON（字段太多且常变）。"""

    __tablename__ = "mf_task"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(120))
    site_id: Mapped[int | None] = mapped_column(Integer, index=True)
    task_type: Mapped[str | None] = mapped_column(String(20))       # bonus | brush
    run_mode: Mapped[str | None] = mapped_column(String(20))        # running | seeding | stopped
    enabled: Mapped[bool | None] = mapped_column(Boolean)
    downloader: Mapped[str | None] = mapped_column(String(80))
    brush_tag: Mapped[str | None] = mapped_column(String(60))
    save_path: Mapped[str | None] = mapped_column(String(500))
    params: Mapped[Any | None] = mapped_column(_JSON, default=dict)        # 其余全部任务参数
    updated: Mapped[float | None] = mapped_column(Float)


class DeckRow(Base):
    """满魔套牌存档表（§5.2）：一套牌 = 同 ``deck_id`` 的所有行；**单位是「种子」(hash)**。

    生命周期：打磨期表在动（换种增删行）→ 满魔期冻结打标记（``frozen``）→ 复用期开任务读表、
    按种子 hash 重新标职务（零下载、零重排）。主键 ``(deck_id, seed_id)``。
    """

    __tablename__ = "mf_deck"

    deck_id: Mapped[str] = mapped_column(String(80), primary_key=True)       # 套牌标识（同站同类型可存多套版本）
    seed_id: Mapped[str] = mapped_column(String(64), primary_key=True)       # 牌 = 种子 hash
    site_id: Mapped[int | None] = mapped_column(Integer, index=True)         # 这套牌给哪个站用
    task_type_id: Mapped[str | None] = mapped_column(String(20), index=True)  # bonus | brush
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)      # 哪个任务打出来的
    a_contrib: Mapped[float | None] = mapped_column(Float)                   # 该牌的 A 贡献（复查用）
    size_gb: Mapped[float | None] = mapped_column(Float)
    frozen: Mapped[bool | None] = mapped_column(Boolean, default=False)      # 满魔期冻结标记
    frozen_at: Mapped[float | None] = mapped_column(Float)
    created: Mapped[float | None] = mapped_column(Float)
    updated: Mapped[float | None] = mapped_column(Float)


class ReseedRow(Base):
    """全站辅种账本表（★ 12.2.0：``reseed_ledger`` kv → 表）。

    主键 ``key`` = ``"<iyuu_sid>:<hash>"``（已试过的「站点:目标 hash」对）；``st`` ∈ miss/fail/ok，
    ``ts`` → ``updated``（最近一次触碰）。miss/fail 按 TTL 过期即丢（读侧过滤，见 features/reseed.py）。
    ★ 19.0.0 补生命周期三列：``alive=False`` = 目标 hash 已不在下载器（对账器刷新），
    ``last_seen/seen_by`` 记最近一轮看到它的时刻/途径 —— 治「辅种挂了但种没了仍报 ok」。
    """

    __tablename__ = "mf_reseed"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    site_id: Mapped[int | None] = mapped_column(Integer, index=True)   # IYUU sid
    hash: Mapped[str | None] = mapped_column(String(64), index=True)   # 目标 infohash（小写）
    st: Mapped[str | None] = mapped_column(String(24))
    note: Mapped[str | None] = mapped_column(String(200))
    alive: Mapped[bool | None] = mapped_column(Boolean, default=True)
    last_seen: Mapped[float | None] = mapped_column(Float)
    seen_by: Mapped[str | None] = mapped_column(String(40))
    created: Mapped[float | None] = mapped_column(Float)
    updated: Mapped[float | None] = mapped_column(Float)


class RssRow(Base):
    """站点种子目录缓存表（★ 19.7.x：派生缓存，非真值表）。

    把站点浏览/搜索/RSS 拉下来的「每颗种的下载凭据」沉淀成可命中的目录，
    治「RSS 只给最新 N 条 / API 下载每小时限额」这类站的辅种取种瓶颈。

    - 主键 ``(site_id, tid)``：MP 站点 id × 站点种子 id，幂等 upsert；
    - ``download_url`` 优先存**可直接复用**的下载链接（HDDolby 类：RSS 的
      downhash 或带签名直链）；缺凭据时存 ``title/size/pub_at`` 供名单/去重；
    - ``seen_at`` = 最近一次入库时间；保留 TTL 由读侧过滤（派生缓存，
      不走账单式归档）。
    - ★ 派生缓存（同 ``hr_tid_index``）：**不进 LEDGER_TABLES 真值表清单**，
      仅进 ALL_MODELS 由 MP 自动建表。
    """

    __tablename__ = "mf_rss"

    site_id: Mapped[int] = mapped_column(Integer, primary_key=True)   # MP site_id
    tid: Mapped[str] = mapped_column(String(40), primary_key=True)   # 站点种子 id
    title: Mapped[str | None] = mapped_column(String(500))
    size: Mapped[float | None] = mapped_column(Float)                # GB
    #: ★ 19.16.56 字节级精确体积（YemaPT 自建索引的匹配判据）。
    #: ``size`` 是 GB 浮点（保留 2 位后精度不够做「同一份文件」判定），这里存原始字节数；
    #: float64 精确表示 < 2^53 的整数，百 GB 级种子无精度损失。
    size_bytes: Mapped[float | None] = mapped_column(Float)
    downhash: Mapped[str | None] = mapped_column(String(200))        # HDDolby 类：RSS downhash
    download_url: Mapped[str | None] = mapped_column(String(800))    # 可复用直链（无则空）
    pub_at: Mapped[float | None] = mapped_column(Float)              # 站点发布时间
    created: Mapped[float | None] = mapped_column(Float)
    updated: Mapped[float | None] = mapped_column(Float)


class RunRow(Base):
    """运行标量表（★ 12.2.0：无实体归属的全局运行态 kv → 表）。

    ``key`` 主键（signin_last_full / signin_retry / signin_keepalive / keepalive_alert_day /
    crossseed_ban 等）+ ``value`` JSON + ``updated``。
    """

    __tablename__ = "mf_run"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any | None] = mapped_column(_JSON, default=None)
    created: Mapped[float | None] = mapped_column(Float)
    updated: Mapped[float | None] = mapped_column(Float)


class ClaimRow(Base):
    """认领账本表（★ 12.2.0：``claim_ledger`` kv → 表）。

    主键 ``key`` = ``"<site_id>:<hash>"``；``st`` ∈ ok/already/full/unmet/fail/abandoned，
    ``ts`` → ``updated``（最近一次触碰）。ok/already 永久保留，full/unmet/fail 走 TTL 过期
    （读侧过滤在 features/claim.py::_claim_ledger，本表**原样**存，不做过滤）。
    """

    __tablename__ = "mf_claim"

    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    site_id: Mapped[int | None] = mapped_column(Integer, index=True)
    hash: Mapped[str | None] = mapped_column(String(64), index=True)
    tid: Mapped[str | None] = mapped_column(String(64))
    st: Mapped[str | None] = mapped_column(String(16))
    benefit: Mapped[str | None] = mapped_column(String(200))
    note: Mapped[str | None] = mapped_column(String(200))
    task_id: Mapped[str | None] = mapped_column(String(64))
    title: Mapped[str | None] = mapped_column(String(300))
    created: Mapped[float | None] = mapped_column(Float)
    updated: Mapped[float | None] = mapped_column(Float)


class BillRow(Base):
    """H&R 账单表（★ 19.0.0：hr_bills.json + Redis hrbills:* → 本表，唯一真值源）。

    主键 = hash（1 颗种 1 张账单）。``fp`` = 文件指纹（= mf_resource.resource_id），
    开账/回填**强制反查填充**——修 18.x 回填硬写空串（hrbills.py:773）导致账单只能
    靠 hash 挂、种一删就成孤儿的根因。
    生命周期：``alive=False`` = 实物已消失（对账器刷新）；settled 不再永久沉淀，
    按 TTL 归档（读侧过滤）。
    """

    __tablename__ = "mf_bills"

    hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    site: Mapped[str | None] = mapped_column(String(200), index=True)  # 规范化域名
    rule: Mapped[str | None] = mapped_column(String(24))               # site_hr | hit_and_run | unknown
    state: Mapped[str | None] = mapped_column(String(24), index=True)  # pending | active | settled | void | breached
    fp: Mapped[str | None] = mapped_column(String(64), index=True)     # = mf_resource.resource_id（强制填）
    need_h: Mapped[float | None] = mapped_column(Float)                # 需做种时长（小时）
    seeded_h: Mapped[float | None] = mapped_column(Float)              # 已做种时长（小时）
    progress: Mapped[float | None] = mapped_column(Float)              # 0-1
    last_progress: Mapped[float | None] = mapped_column(Float)
    last_progress_at: Mapped[float | None] = mapped_column(Float)
    title: Mapped[str | None] = mapped_column(String(400))
    opened_at: Mapped[float | None] = mapped_column(Float)
    opened_by: Mapped[str | None] = mapped_column(String(24))          # open | backfill | reconcile
    src: Mapped[str | None] = mapped_column(String(24))                # ★ 19.12.43：义务判定来源（跨站开账的 hsrc）
    settled_at: Mapped[float | None] = mapped_column(Float)
    settlement_method: Mapped[str | None] = mapped_column(String(24))  # ★ 19.12.44: auto|manual, None=auto
    settled_by: Mapped[str | None] = mapped_column(String(64))         # ★ 19.12.44: 人工结清操作人
    settlement_reason: Mapped[str | None] = mapped_column(String(200)) # ★ 19.12.44: 人工结清原因
    settle_block: Mapped[str | None] = mapped_column(String(24))       # ★ 19.12.43：结清被挡原因 site_owed | site_unknown
    settle_block_at: Mapped[float | None] = mapped_column(Float)       # ★ 19.12.43：被挡时刻
    breached_at: Mapped[float | None] = mapped_column(Float)
    voided_at: Mapped[float | None] = mapped_column(Float)
    void_reason: Mapped[str | None] = mapped_column(String(60))
    alive: Mapped[bool | None] = mapped_column(Boolean, default=True)
    last_seen: Mapped[float | None] = mapped_column(Float)
    seen_by: Mapped[str | None] = mapped_column(String(40))
    missing_since: Mapped[float | None] = mapped_column(Float)         # ★ 19.12.43：qB 缺席起点（缺席 TTL 闸门）
    stalled_at: Mapped[float | None] = mapped_column(Float)            # ★ 19.12.43：停滞标记（在 qB 但无进度）
    created: Mapped[float | None] = mapped_column(Float)
    updated: Mapped[float | None] = mapped_column(Float)


class BillEventRow(Base):
    """H&R 账单审计事件表（★ 任务 98）：**append-only 历史档案**。

    为什么必须有这张表：``mf_bills`` 是「1 hash = 1 行」的**当前结论** schema，
    结清审计只有行上 4 个标量列（``settled_at`` / ``settlement_method`` /
    ``settled_by`` / ``settlement_reason``）。一次
    ``manual settle → 站端翻案重开 → auto settle → 再人工 settle`` 循环后，行上
    只剩最后一次的值，中间每一次结论都不可逆丢失；而 ``_emit_event`` 只是 300 条
    热层环形缓冲，不是档案。纠错重开更是「推翻人工结论」的强动作，必须留下
    「谁、何时、凭哪份 myhr 证据、推翻了哪一次结清」的不可变记录。

    契约：
      - **只 INSERT，绝不 UPDATE / DELETE**（无对外改写入口）；
      - ``bill_snapshot`` 保存事件发生**之前**的结清四列 + 规则/工时快照
        —— 原人工结清记录的可追溯副本，行上四列即使被清空也不丢；
      - ``evidence_*`` 只对「站端纠错重开」有值；人工/自动事件留空；
      - ``dedup_key`` 唯一索引 = 同一纠错事件的业务幂等键（连续 tick 不重复记）；
      - 事件写入必须与 ``mf_bills`` 的 CAS 状态变更在**同一事务 / 同一把锁**内，
        失败时整次状态变更一起失败，不允许「状态改了但历史没记」；
      - 表由 ``ledger._ensure_columns`` 的 ``create_all`` 自动建立，历史库无需手写
        SQL；旧账单无事件行时展示层按「兼容历史」渲染（不假造事件）。

    ``event_type`` 取值：``manual_settled`` / ``auto_settled`` / ``reopened`` /
    ``manual_void`` / ``auto_void`` / ``legacy_manual_settled``（历史账单补录）。
    """

    __tablename__ = "mf_bill_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hash: Mapped[str | None] = mapped_column(String(64), index=True)
    event_type: Mapped[str | None] = mapped_column(String(32), index=True)
    at: Mapped[float | None] = mapped_column(Float, index=True)      # 事件时刻
    actor: Mapped[str | None] = mapped_column(String(64))             # 操作人；自动事件记 system/hrbills_tick
    reason: Mapped[str | None] = mapped_column(String(300))
    prev_state: Mapped[str | None] = mapped_column(String(24))
    new_state: Mapped[str | None] = mapped_column(String(24))
    bill_snapshot: Mapped[Any | None] = mapped_column(_JSON, default=dict)
    evidence_source: Mapped[str | None] = mapped_column(String(120))  # myhr.php:<domain> / manual / tick
    evidence_at: Mapped[float | None] = mapped_column(Float)          # 对账报告 rep["at"]
    evidence_digest: Mapped[Any | None] = mapped_column(_JSON, default=dict)
    dedup_key: Mapped[str | None] = mapped_column(String(160), unique=True, index=True)


class DeletionRow(Base):
    """删除台账表（★ 19.0.0：deletions.jsonl → 本表，只增不减，审计唯一入口）。

    行结构与原 JSONL 逐字段一致：``ts`` 保持「YYYY-MM-DD HH:MM:SS」字符串（展示口径
    不变），``at`` 为 epoch 秒（范围查询/保留期裁剪用）。成功行 ok=True、拦截行
    ok=False + blocked=True（口径同 deletegate._delete_log_cb）。
    """

    __tablename__ = "mf_deletions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[str | None] = mapped_column(String(32))
    at: Mapped[float | None] = mapped_column(Float, index=True)
    hash: Mapped[str | None] = mapped_column(String(64), index=True)
    site: Mapped[str | None] = mapped_column(String(200))
    title: Mapped[str | None] = mapped_column(String(400))
    source: Mapped[str | None] = mapped_column(String(120))
    reason: Mapped[str | None] = mapped_column(String(200))
    delete_file: Mapped[bool | None] = mapped_column(Boolean)
    ok: Mapped[bool | None] = mapped_column(Boolean)
    blocked: Mapped[bool | None] = mapped_column(Boolean)
    blocked_by: Mapped[str | None] = mapped_column(String(60))
    err: Mapped[str | None] = mapped_column(Text)


class JournalRow(Base):
    """操作日志表（★ 19.0.0：operations.json + Redis ops:* → 本表）。

    一行 = 一条 OperationRecord（persistence.py::OperationRecord.to_dict 同构，
    items 整包 JSON）。``operation_id`` 加索引而非主键（防脏数据重复），读侧按
    id 倒序取最新。
    """

    __tablename__ = "mf_journal"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    request_id: Mapped[str | None] = mapped_column(String(64))
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    kind: Mapped[str | None] = mapped_column(String(40))               # selection | deletion | protection | unprotection | reseed | cloud
    state: Mapped[str | None] = mapped_column(String(24))              # submitting | accepted | completed | failed
    items: Mapped[Any | None] = mapped_column(_JSON, default=list)
    created_at: Mapped[float | None] = mapped_column(Float, index=True)
    resolved_at: Mapped[float | None] = mapped_column(Float)
    error_message: Mapped[str | None] = mapped_column(Text)
    duration: Mapped[float | None] = mapped_column(Float)


ALL_MODELS: List[type] = [
    SiteRow, ResourceRow, SeedRow, IdentityRow, TaskRow, DeckRow, CrossSeedRow,
    ReseedRow, RssRow, RunRow, ClaimRow, BillRow, BillEventRow, DeletionRow, JournalRow,
]


# ------------------------------------------------------------------ 19.0.0：DB 句柄绑定
# 给非 LedgerBackend 路径的存储（HrBillsStore / OperationJournal / 删除台账）提供统一
# 会话入口：插件 init 时 bind_database() 一次；离线（无 app.* 的单测/工具）恒 None →
# 各存储判空回退 JSON 文件模式（现有测试全绿，行为不变）。绑定幂等；热重载后重绑。
_DB_HANDLE: Any = None
_DB_BIND_LOCK = threading.Lock()


def bind_database(db: Any) -> None:
    """绑定插件数据库句柄（app.plugins.PluginDatabase；幂等）。"""
    global _DB_HANDLE
    with _DB_BIND_LOCK:
        _DB_HANDLE = db


def unbind_database() -> None:
    """解绑（仅测试隔离用；生产不调）。"""
    global _DB_HANDLE
    with _DB_BIND_LOCK:
        _DB_HANDLE = None


def db_available() -> bool:
    return _DB_HANDLE is not None


def db_session():
    """取会话上下文管理器；未绑定/取不到 → None（调用方必须判空并走降级路径）。"""
    if _DB_HANDLE is None:
        return None
    try:
        return _DB_HANDLE.session()
    except Exception:  # noqa: BLE001
        return None
