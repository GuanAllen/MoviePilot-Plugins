# -*- coding: utf-8 -*-
"""魔流 · site_login —— 手动登录站点并更新 Cookie（账号密码不落库）。

两套引擎（19.16.66 起）：
  1. **Altcha（YemaPT）**：站点登录不是真 Cloudflare，而是工作量证明（PoW）。MP 自带的
     「更新 Cookie」是整页扫 `cloudflare` 字眼 → 直接判「需要人机验证」并放弃，
     解不了它。魔流签到模块自带求解器（signin_sites/altcha.py），这里复用。
  2. **NexusPHP 图形验证码**：绝大多数 PT 站（学校等）是 `takelogin.php` + `image.php`
     图形码。纯 HTTP 走完：取图 → 交给 OCR（复用宿主 `OCR_HOST`，默认官方服务）→
     提交 → 取 `c_secure_*` 会话。**不起浏览器**（容器里也没装 Chromium）。

设计口径：
  1. **账号密码只在请求内存里过一遍**——不落库、不写日志、不进 URL（参数走 JSON body）。
  2. 只按「站点自己的登录页」决定引擎：识别不到 Altcha 也识别不到 NexusPHP 表单时，
     明确返回「无法识别登录表单」，不猜接口、不硬试。
  3. 写回走 `SiteOper.update(sid, {cookie, ua})`（与凭据中心一键同步同一条路），
     不调用宿主 HTTP API、不需要 token。
  4. 全程显式动作：API 需 confirm=1 才写 Cookie；缺省只做登录探测、不写。
  5. 图形码失败不硬刷：OCR 空结果只换图不提交（不消耗站点尝试次数）；提交最多 5 次
     （NexusPHP 站普遍「连续失败 20 次封 IP」，5 次留足识别容错又只用掉四分之一额度）。
  6. **一轮用满仍失败 → 该站点冷却 10 分钟**：5 次这个额度只有配合冷却才安全，
     否则用户连点三次就摸到封禁线（记录挂 `shared.module()`，跨热重载不丢）。
"""

import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from fastapi import Body

from app.schemas import Response

# Altcha 系站点：域名片段 → 处理器标识。
# 登录端点/挑战端点按站点族写死——不猜接口，避免误伤别的站。
_SITE_LOGIN_PROFILES = {
    "yemapt.org": {
        "label": "YemaPT",
        "challenge": "api/captcha/generateAltchaChallenge",
        "login": "api/user/login",
        "verify": "api/user/profile",
        "challenge_feature": "login",
        "payload_field": "altchaPayload",
        "totp_field": "totp",          # 二次验证码字段（6 位 TOTP）
        # 会话 Cookie 名：登录响应/Set-Cookie 里认这些名字
        "auth_cookies": ("auth", "b_auth"),
    },
}

# 兜底会话 Cookie 名（不认站点族时也不猜接口，只用于解析 Set-Cookie）
_DEFAULT_AUTH_COOKIES = ("auth", "b_auth", "sid", "session", "sessionid")

# NexusPHP 会话 Cookie 名（takelogin.php 成功时下发）
_NEXUSPHP_AUTH_COOKIES = ("c_secure_uid", "c_secure_pass",
                          "c_secure_ssl", "c_secure_tracker_ssl", "c_secure_login")

# OCR 服务默认地址（与宿主 OcrHelper 一致：OCR_HOST，默认官方服务）
_DEFAULT_OCR_HOST = "https://movie-pilot.org"

# 图形码取图重试次数（OCR 空结果不提交，不消耗站点尝试次数）
_CAPTCHA_FETCH_TRIES = 3
# 提交次数上限（NexusPHP 站普遍「连续失败 20 次封 IP」：5 次≈额度的 1/4）
_CAPTCHA_SUBMIT_TRIES = 5
# 一轮用满仍失败 → 该站点冷却秒数（防连点把 IP 刷到封禁线）
_FAIL_COOLDOWN_SEC = 600


def _fail_slot() -> Dict[str, Any]:
    """进程级「上一轮失败」记录：``{site_id: (ts, tries)}``。

    ★ 放 ``shared.module()`` 而非实例属性：热重载换实例后那份就没了，冷却闸门形同虚设
    （同 yema_index 归属槽的教训）。
    """
    try:
        from ..shared import module as _shared_module  # noqa: WPS433

        mod = _shared_module()
        slot = getattr(mod, "site_login_fail", None)
        if not isinstance(slot, dict):
            slot = {}
            setattr(mod, "site_login_fail", slot)
        return slot
    except Exception:  # noqa: BLE001
        return {}


def _fail_cooldown_left(site_id: Any) -> int:
    """返回该站点剩余冷却秒数（0 = 可立即尝试）。"""
    slot = _fail_slot()
    key = str(site_id)
    rec = slot.get(key)
    if not rec:
        return 0
    try:
        ts, _tries = rec
        left = int(_FAIL_COOLDOWN_SEC - (time.time() - float(ts)))
    except Exception:  # noqa: BLE001
        slot.pop(key, None)
        return 0
    if left <= 0:
        slot.pop(key, None)
        return 0
    return left


def _mark_fail(site_id: Any, tries: int) -> None:
    """记一轮失败（开始冷却）。"""
    _fail_slot()[str(site_id)] = (time.time(), int(tries))


def _clear_fail(site_id: Any) -> None:
    """登录成功即解除冷却。"""
    _fail_slot().pop(str(site_id), None)


def supported_sites() -> List[Dict[str, Any]]:
    """给前端的「可手动登录站点」清单（只回标识，不含任何端点细节）。

    NexusPHP 站不列域名——它是按登录页现场识别的通用引擎，不是写死的白名单。
    """
    out = [{"domain": d, "label": p["label"], "engine": "altcha"}
           for d, p in _SITE_LOGIN_PROFILES.items()]
    out.append({"domain": "*", "label": "NexusPHP（图形验证码，自动识别）", "engine": "nexusphp"})
    return out


def _profile_for(url_or_domain: str) -> Tuple[str, Dict[str, Any]]:
    u = str(url_or_domain or "").lower()
    for domain, prof in _SITE_LOGIN_PROFILES.items():
        if domain in u:
            return domain, prof
    return "", {}


def _site_of(self, site_id: Any):
    """取 MP 站点对象（沿用凭据中心的 SiteOper 路子）。"""
    from app.db.oper.site import SiteOper  # noqa: WPS433

    try:
        return SiteOper().get(int(site_id))
    except Exception:  # noqa: BLE001
        return None


def _json(res: Any) -> Dict[str, Any]:
    try:
        d = res.json()
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _text(res: Any) -> str:
    try:
        return str(getattr(res, "text", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _cookie_to_dict(cookie: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in str(cookie or "").split(";"):
        if "=" not in part:
            continue
        k, _, v = part.strip().partition("=")
        if k:
            out[k] = v
    return out


def _cookie_header(jar: Dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in (jar or {}).items())


def _merge_cookies(jar: Dict[str, str], res: Any) -> None:
    """把响应里的 Set-Cookie 并进自管 jar（不依赖 requests.Session）。"""
    if res is None:
        return
    try:
        cj = getattr(res, "cookies", None)
        if not cj:
            return
        data = cj.get_dict() if hasattr(cj, "get_dict") else dict(cj)
        for k, v in (data or {}).items():
            if k:
                jar[str(k)] = str(v)
    except Exception:  # noqa: BLE001
        pass


def _session_cookie_from(res: Any, names: Tuple[str, ...]) -> str:
    """从登录响应里拼出会话 Cookie：优先响应 JSON 的 auth 字段，其次 Set-Cookie。"""
    # ① 响应 JSON 里的会话字段
    j = _json(res)
    data = j.get("data") if isinstance(j.get("data"), dict) else j
    found: Dict[str, str] = {}
    for name in names:
        v = data.get(name) if isinstance(data, dict) else None
        if v:
            found[name] = str(v)
    if found:
        return "; ".join(f"{k}={v}" for k, v in found.items())

    # ② Set-Cookie 头（requests/httpx 兼容）
    jar: Dict[str, str] = {}
    try:
        headers = getattr(res, "headers", {}) or {}
        raw = headers.get_list("set-cookie") if hasattr(headers, "get_list") else [str(headers.get("set-cookie", ""))]
        for line in raw:
            kv = str(line).split(";", 1)[0].strip()
            if "=" in kv:
                k, _, v = kv.partition("=")
                k = k.strip()
                if k and any(k == n or k.lower() == n.lower() for n in names):
                    jar[k] = v.strip()
    except Exception:  # noqa: BLE001
        pass
    return "; ".join(f"{k}={v}" for k, v in jar.items())


# ── NexusPHP 图形验证码 ─────────────────────────────────────

def _parse_imagehash(html: str) -> str:
    """从登录页取 imagehash：优先隐藏域，其次验证码图片地址。"""
    t = str(html or "")
    for pat in (r'name="imagehash"\s+value="([^"]+)"',
                r'imagehash=([0-9a-fA-F]{8,})'):
        m = re.search(pat, t, re.I)
        if m:
            return m.group(1)
    return ""


def _ocr_host() -> str:
    """OCR 服务地址：优先宿主运行期配置（与 MP 自家 OcrHelper 同口径）。"""
    host = ""
    try:
        from app.runtime.settings import get_runtime_setting  # noqa: WPS433

        host = str(get_runtime_setting("OCR_HOST") or "")
    except Exception:  # noqa: BLE001
        host = ""
    return (host or _DEFAULT_OCR_HOST).rstrip("/")


def _ocr_captcha(image: Any, ua: str, timeout: int = 30) -> str:
    """把验证码图片字节交给 OCR 服务（raw bytes 接口，与宿主完全一致）。"""
    if not image:
        return ""
    try:
        from app.utils.http import RequestUtils  # noqa: WPS433

        res = RequestUtils(ua=ua or "", timeout=timeout,
                           content_type="application/octet-stream").post_res(
            url=_ocr_host() + "/captcha/image", data=image)
    except Exception:  # noqa: BLE001
        return ""
    return str(_json(res).get("result") or "").strip()


class SiteLoginMixin:
    """手动登录站点更新 Cookie —— 供插件主类混入。"""

    def _site_login_log(self, msg: str) -> None:
        try:
            self._log(msg, "info")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    def _site_login_finish(self, site: Any, site_id: Any, cookie: str, ua: str,
                           confirm: Any, engine: str) -> Response:
        """统一的收尾：干跑 / 写回 MP 站点。"""
        if not cookie:
            return Response(success=False, message="登录成功但未能取得会话 Cookie（站点返回结构可能变了）")
        _clear_fail(site_id)          # 成功即解除该站点冷却
        name = getattr(site, "name", site_id)
        base_data = {"site_id": int(site_id), "cookie_len": len(cookie), "engine": engine}
        if str(confirm).strip().lower() not in ("1", "true", "yes"):
            return Response(success=True,
                            message="登录并验活成功（干跑，未写入）。确认请带 confirm=1。",
                            data={**base_data, "written": False})
        try:
            from app.db.oper.site import SiteOper  # noqa: WPS433

            obj = SiteOper().update(int(site_id), {"cookie": cookie, "ua": ua})
            if obj is None:
                return Response(success=False, message="Cookie 写回失败：站点不存在")
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"Cookie 写回失败：{err}")

        self._site_login_log(f"站点 {name} 手动登录成功（{engine}），Cookie 已更新（{len(cookie)} 字节）")
        return Response(success=True, message="登录成功，Cookie 已更新。可立即重试签到。",
                        data={**base_data, "written": True})

    def _site_login_altcha(self, site: Any, site_id: Any, url: str, prof: Dict[str, Any],
                           username: str, password: str, totp: str, ua: str,
                           timeout: int, confirm: Any) -> Response:
        """Altcha 引擎：取挑战 → 本地解 PoW → 提交登录 → 验活。"""
        from app.utils.http import RequestUtils  # noqa: WPS433

        base = url if "://" in url else f"https://{url}"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "User-Agent": ua,
        }
        req = RequestUtils(headers=headers, timeout=timeout, referer=base)

        # ① 取 Altcha 挑战（未登录也能取）
        try:
            ch_res = req.post_res(
                url=urljoin(base, prof["challenge"]),
                json={"feature": prof["challenge_feature"]},
            )
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"登录失败：获取人机验证异常（{err}）")
        cj = _json(ch_res)
        challenge = cj.get("data") if cj.get("success") else None
        if not challenge:
            return Response(success=False, message=f"登录失败：人机验证下发失败（{cj.get('errorMessage') or '未知错误'}）")

        # ② 本地求解 PoW
        try:
            from ..signin_sites import altcha  # noqa: WPS433
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"登录失败：求解器不可用（{err}）")
        payload = altcha.solve_payload(challenge)
        if not payload:
            return Response(success=False, message="登录失败：人机验证未能求解（超时或格式不符）")

        # ③ 提交登录（可选二次验证码，字段按站点族写死；未知字段站点会忽略）
        body: Dict[str, Any] = {
            "username": str(username).strip(),
            "password": str(password),
            prof["payload_field"]: payload,
        }
        totp_s = str(totp or "").strip()
        if totp_s:
            body[prof["totp_field"]] = totp_s
        try:
            res = req.post_res(url=urljoin(base, prof["login"]), json=body)
        except Exception as err:  # noqa: BLE001
            return Response(success=False, message=f"登录失败：{err}")
        if res is None:
            return Response(success=False, message="登录失败：无法打开站点")
        rj = _json(res)
        if not rj.get("success"):
            emsg = str(rj.get("errorMessage") or rj.get("message") or "")
            return Response(success=False, message=f"登录失败：{emsg or ('账号密码错误或验证未通过（状态码 %s）' % res.status_code)}")

        # ④ 拼会话 Cookie 并验活
        new_cookie = _session_cookie_from(res, prof["auth_cookies"])
        if not new_cookie:
            return Response(success=False, message="登录成功但未能取得会话 Cookie（站点返回结构可能变了）")
        try:
            probe = RequestUtils(
                headers=headers, timeout=timeout, cookies=new_cookie, referer=base
            ).get_res(urljoin(base, prof["verify"]))
            ok = bool(_json(probe).get("success")) if probe is not None else False
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            return Response(success=False, message="登录已提交，但新会话验活未通过，未写入（请稍后重试）")

        return self._site_login_finish(site, site_id, new_cookie, ua, confirm, "altcha")

    def _site_login_nexusphp(self, site: Any, site_id: Any, url: str,
                             username: str, password: str, ua: str,
                             timeout: int, confirm: Any) -> Response:
        """NexusPHP 引擎：取图 → OCR → 提交 takelogin.php → 取 c_secure_* 会话。"""
        from app.utils.http import RequestUtils  # noqa: WPS433

        # ⓪ 冷却闸门：上一轮已用满提交额度，短时间再点只会继续累积站点失败计数
        left = _fail_cooldown_left(site_id)
        if left > 0:
            return Response(success=False, message=(
                f"登录暂停：该站点上一轮连续失败已中止，为免触发站点封 IP 策略，"
                f"请约 {max(1, (left + 59) // 60)} 分钟后再试（也可先在 MP 站点设置里手动更新 Cookie）。"
            ))

        base = url if "://" in url else f"https://{url}"
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "User-Agent": ua,
        }
        req = RequestUtils(headers=headers, timeout=timeout, referer=base)
        jar: Dict[str, str] = {}

        def _get(path: str, params: Optional[Dict[str, Any]] = None):
            res = req.get_res(urljoin(base, path), params=params,
                              cookies=_cookie_header(jar) or None)
            _merge_cookies(jar, res)
            return res

        def _post(path: str, data: Dict[str, Any], follow: bool = True):
            res = req.post_res(urljoin(base, path), data=data,
                               cookies=_cookie_header(jar) or None,
                               allow_redirects=follow)
            _merge_cookies(jar, res)
            return res

        # ① 登录页（不带站点 Cookie，确保看到的是游客表单）
        page = _get("login.php")
        if page is None:
            return Response(success=False, message="登录失败：无法打开站点登录页")
        html = _text(page)
        if "takelogin.php" not in html:
            if "已经登录" in html:
                return Response(success=False, message="站点显示当前已登录；如需刷新 Cookie，请先在 MP 站点设置里清空 Cookie 再试。")
            return Response(success=False, message=(
                "该站点登录表单无法识别（既不是 Altcha 系，也不是 NexusPHP 表单），"
                "请在 MP 站点设置里手动更新 Cookie。"
            ))

        imagehash = _parse_imagehash(html)
        submit_tries = 0
        last_err = ""
        while True:
            # ② 取图形码（OCR 空结果只换图、不提交 → 不消耗站点尝试次数）
            code = ""
            if imagehash:
                for _ in range(_CAPTCHA_FETCH_TRIES):
                    img = _get("image.php", params={"action": "regimage", "imagehash": imagehash})
                    raw = getattr(img, "content", b"") if img is not None else b""
                    code = _ocr_captcha(raw, ua)
                    if code:
                        break
                    fresh = _get("login.php")
                    imagehash = _parse_imagehash(_text(fresh)) or imagehash
                if not code:
                    return Response(success=False, message=(
                        "登录失败：图形验证码自动识别未成功（OCR 未给出结果），"
                        "可稍后重试，或在 MP 站点设置里手动更新 Cookie。"
                    ))

            # ③ 提交
            form: Dict[str, Any] = {"username": str(username).strip(), "password": str(password)}
            if imagehash and code:
                form["imagestring"] = code
                form["imagehash"] = imagehash
            submit_tries += 1
            res = _post("takelogin.php", form, follow=False)
            if res is None:
                return Response(success=False, message="登录失败：提交登录表单无响应")
            if all(jar.get(n) for n in _NEXUSPHP_AUTH_COOKIES[:2]):
                break
            body = _text(res)
            lowered = body.lower()
            if re.search(r"验证码[^。！!<]{0,8}(错误|有误|不正确|无效)", body) or "invalid captcha" in lowered:
                last_err = "图形验证码未被站点接受"
            elif "用户名或密码错误" in body or "账号或密码错误" in body or \
                    ("password" in lowered and "incorrect" in lowered):
                return Response(success=False, message="登录失败：账号或密码错误")
            else:
                last_err = "站点未下发会话 Cookie（登录被拒或需要额外验证）"
            if submit_tries >= _CAPTCHA_SUBMIT_TRIES:
                _mark_fail(site_id, submit_tries)
                return Response(success=False, message=(
                    f"登录失败：{last_err}。已尝试 {submit_tries} 次，未继续（站点有连续失败封 IP 策略），"
                    f"该站点 {_FAIL_COOLDOWN_SEC // 60} 分钟内暂停自动重试。"
                    "请确认账号密码，或先在 MP 站点设置里手动更新 Cookie。"
                ))
            fresh = _get("login.php")
            imagehash = _parse_imagehash(_text(fresh)) or imagehash

        # ④ 验活：用新会话打开首页，认 logout 入口
        cookie = _cookie_header(jar)
        ok = False
        try:
            probe = RequestUtils(headers=headers, timeout=timeout,
                                 cookies=cookie, referer=base).get_res(urljoin(base, "index.php"))
            ok = probe is not None and "logout.php" in _text(probe)
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            return Response(success=False, message="登录已提交，但新会话验活未通过，未写入（请稍后重试）")

        return self._site_login_finish(site, site_id, cookie, ua, confirm, "nexusphp")

    def site_login(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Response:
        """手动登录站点：识别引擎（Altcha / NexusPHP）→ 登录 →（confirm 时）写回新 Cookie。

        ★ 全部参数走 JSON body（单个 dict），密码不进 URL / 日志 / 存储。
        """
        p: Dict[str, Any] = payload if isinstance(payload, dict) else {}
        site_id = p.get("site_id")
        username = str(p.get("username") or "")
        password = str(p.get("password") or "")
        totp = str(p.get("totp") or "")
        confirm = p.get("confirm")

        if str(site_id or "").strip() in ("", "0"):
            return Response(success=False, message="请先选择站点")
        if not username.strip() or not password:
            return Response(success=False, message="账号和密码不能为空")

        site = _site_of(self, site_id)
        if site is None:
            return Response(success=False, message="站点不存在（请确认 site_id 正确）")
        url = str(getattr(site, "url", "") or getattr(site, "domain", "") or "").strip()
        ua = str(getattr(site, "ua", "") or "").strip() or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        timeout = int(getattr(site, "timeout", 0) or 0) or 20

        domain, prof = _profile_for(url)
        if prof:
            return self._site_login_altcha(site, site_id, url, prof, username, password,
                                           totp, ua, timeout, confirm)
        return self._site_login_nexusphp(site, site_id, url, username, password,
                                         ua, timeout, confirm)
