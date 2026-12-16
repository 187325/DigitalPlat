#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DigitalPlat (dashboard.digitalplat.org) 自动免费续期脚本。

流程：
  1. 复用 data/cookies.json；失效则用本机 Chrome + Playwright 自动过 Turnstile 登录。
  2. 调 GET /_panel_api/api/domains 拉取账号下全部域名。
  3. 对 free_renewal.available == true 的域名调用
     POST /_panel_api/api/domains/{domain}/renew
     body: {"renewal_type": "free", "years": 1}
     并重新拉取域名验证到期日确实增加。
  4. 只做免费的 +1 年续期，不消耗 credits，不购买/转换域名。

示例：
  py digitalplat_renew.py --dry-run          # 只检查，不续期
  py digitalplat_renew.py                    # 检查并自动免费续期一次
  py digitalplat_renew.py --force-login      # 强制重新登录刷新 cookie
  py digitalplat_renew.py --daemon --at 09:10
  py digitalplat_renew.py --install-task     # 注册 Windows 每日计划任务
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import logging
import logging.handlers
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from curl_cffi import requests as cffi_requests
except ImportError:  # pragma: no cover
    cffi_requests = None  # type: ignore[assignment]

APP_DIR = Path(__file__).resolve().parent
API_PREFIX = "/_panel_api"
DEFAULT_BASE_URL = "https://dashboard.digitalplat.org"
DEFAULT_IMPERSONATE = "chrome136"
LOGIN_PATH = "/auth/login"
CONFIG_FILE = APP_DIR / "config.json"


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------

class DPError(Exception):
    """脚本基础异常。"""


class AuthError(DPError):
    """未登录或会话失效。"""


class LoginError(DPError):
    """自动登录失败。"""


class ApiError(DPError):
    """接口返回非 2xx 或非法响应。"""

    def __init__(
        self,
        status: int,
        message: str,
        code: Optional[str] = None,
        details: Any = None,
        body_text: str = "",
    ) -> None:
        super().__init__(f"HTTP {status}: {message}" + (f" [code={code}]" if code else ""))
        self.status = status
        self.message = message
        self.code = code
        self.details = details
        self.body_text = body_text


# ---------------------------------------------------------------------------
# 配置与工具
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class AppConfig:
    email: str
    password: str
    base_url: str = DEFAULT_BASE_URL
    schedule_time: str = "09:10"
    task_name: str = "DigitalPlatAutoRenew"
    data_dir: Path = APP_DIR / "data"
    log_dir: Path = APP_DIR / "logs"

    @property
    def cookies_path(self) -> Path:
        return self.data_dir / "cookies.json"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def login_result_path(self) -> Path:
        return self.data_dir / "last_login.json"

    @property
    def chrome_profile_dir(self) -> Path:
        return self.data_dir / "chrome_profile"


def load_config(path: Path = CONFIG_FILE) -> AppConfig:
    raw: Dict[str, Any] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise DPError(f"读取配置文件失败 {path}: {exc}") from exc
    email = os.environ.get("DIGITALPLAT_EMAIL") or raw.get("email") or ""
    password = os.environ.get("DIGITALPLAT_PASSWORD") or raw.get("password") or ""
    if not email or not password:
        raise DPError(
            "缺少账号或密码：请在 config.json 填写 email/password，"
            "或设置环境变量 DIGITALPLAT_EMAIL / DIGITALPLAT_PASSWORD"
        )
    base_url = (os.environ.get("DIGITALPLAT_BASE_URL") or raw.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
    data_dir = Path(raw.get("data_dir") or "data")
    log_dir = Path(raw.get("log_dir") or "logs")
    if not data_dir.is_absolute():
        data_dir = APP_DIR / data_dir
    if not log_dir.is_absolute():
        log_dir = APP_DIR / log_dir
    return AppConfig(
        email=str(email).strip(),
        password=str(password),
        base_url=base_url,
        schedule_time=str(raw.get("schedule_time") or "09:10"),
        task_name=str(raw.get("task_name") or "DigitalPlatAutoRenew"),
        data_dir=data_dir,
        log_dir=log_dir,
    )


def ensure_dirs(*dirs: Path) -> None:
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def parse_date(value: Any) -> Optional[dt.date]:
    """解析 20270106 / 2027-01-06 / ISO 时间字符串为 date。"""
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    try:
        if len(s) == 8 and s.isdigit():
            return dt.date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            return dt.date(int(s[0:4]), int(s[5:7]), int(s[8:10]))
        # 处理 2027-01-06T00:00:00Z
        if "T" in s and len(s) >= 10:
            return dt.date.fromisoformat(s[:10])
    except ValueError:
        return None
    return None


def fmt_date(value: Any) -> str:
    d = parse_date(value)
    if d:
        return d.isoformat()
    return str(value) if value else "未知"


def days_until(value: Any, today: Optional[dt.date] = None) -> Optional[int]:
    d = parse_date(value)
    if not d:
        return None
    today = today or dt.date.today()
    return (d - today).days


def setup_logger(log_dir: Path, verbose: bool = False) -> logging.Logger:
    ensure_dirs(log_dir)
    logger = logging.getLogger("digitalplat_renew")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in list(logger.handlers):
        try:
            h.close()
        except Exception:
            pass
    logger.handlers.clear()
    logger.propagate = False

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    fh = logging.FileHandler(log_dir / "renewal.log", encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


# ---------------------------------------------------------------------------
# API 客户端
# ---------------------------------------------------------------------------

class DigitalPlatClient:
    """带 cookie / CSRF 处理的 DigitalPlat API 客户端。"""

    def __init__(self, base_url: str, cookies_path: Optional[Path] = None, logger: Optional[logging.Logger] = None) -> None:
        if cffi_requests is None:
            raise DPError("缺少依赖 curl_cffi，请先执行: py -m pip install curl_cffi playwright")
        self.base_url = base_url.rstrip("/")
        self.cookies_path = cookies_path
        self.logger = logger or logging.getLogger("digitalplat_renew")
        self.session = cffi_requests.Session(impersonate=DEFAULT_IMPERSONATE)
        self.csrf_token: Optional[str] = None
        self.cookie_count = 0

    # ---- cookie ----
    def load_cookies(self) -> bool:
        if not self.cookies_path or not self.cookies_path.exists():
            return False
        raw = read_json(self.cookies_path, None)
        if not isinstance(raw, list):
            return False
        return self.load_cookies_list(raw)

    def load_cookies_list(self, cookies: Sequence[Dict[str, Any]]) -> bool:
        # 清空旧 jar，避免残留过期 cookie 干扰
        try:
            self.session.cookies.clear()
        except Exception:
            pass
        count = 0
        seen = set()
        for c in cookies:
            if not isinstance(c, dict):
                continue
            name = c.get("name")
            value = c.get("value")
            domain = c.get("domain") or "dashboard.digitalplat.org"
            path = c.get("path") or "/"
            if not name or value is None:
                continue
            if "digitalplat.org" not in str(domain):
                continue
            key = (str(name), str(value), str(domain), str(path))
            if key in seen:
                continue
            seen.add(key)
            try:
                self.session.cookies.set(str(name), str(value), domain=str(domain), path=str(path))
                count += 1
            except Exception as exc:
                self.logger.debug("设置 cookie 失败 %s: %s", name, exc)
        self.cookie_count = count
        self.csrf_token = None
        return count > 0

    # ---- 请求 ----
    def _api_url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        if not path.startswith("/"):
            path = "/" + path
        if path.startswith(API_PREFIX + "/"):
            return self.base_url + path
        return self.base_url + API_PREFIX + path

    def _header_csrf(self) -> Optional[str]:
        for c in self.session.cookies.jar:
            if c.name == "panel_csrf_token":
                return c.value
        return None

    def get_csrf(self, force: bool = False) -> Optional[str]:
        if self.csrf_token and not force:
            return self.csrf_token
        # 优先走服务端接口刷新，保证与 cookie 同步
        try:
            r = self.session.get(
                self._api_url("/api/security/csrf"),
                headers={"Accept": "application/json"},
                timeout=20,
            )
            if r.status_code == 200:
                data = r.json()
                token = data.get("csrf_token")
                if isinstance(token, str) and token:
                    self.csrf_token = token
                    return token
        except Exception as exc:
            self.logger.debug("获取 CSRF 失败，尝试 cookie: %s", exc)
        token = self._header_csrf()
        if token:
            self.csrf_token = token
        return token

    def _parse_json(self, r: Any) -> Optional[Dict[str, Any]]:
        try:
            data = r.json()
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def request(
        self,
        method: str,
        path: str,
        json_body: Optional[Dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
        timeout: int = 30,
        allow_csrf_retry: bool = True,
        max_retries: int = 2,
    ) -> Dict[str, Any]:
        method = method.upper()
        mutating = method not in ("GET", "HEAD", "OPTIONS", "TRACE")
        url = self._api_url(path)
        headers: Dict[str, str] = {
            "Accept": "application/json",
            "Origin": self.base_url,
            "Referer": self.base_url + "/domains",
        }
        if mutating:
            csrf = self.get_csrf()
            if csrf:
                headers["X-CSRF-Token"] = csrf
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        # 网络抖动 / 429 / 5xx 自动重试；POST 始终复用同一个 Idempotency-Key，
        # 因此即使服务端已处理但响应丢失，重试也不会重复续期。
        r = None
        last_exc: Optional[Exception] = None
        for attempt in range(max(0, int(max_retries)) + 1):
            try:
                r = self.session.request(
                    method,
                    url,
                    json=json_body if json_body is not None else None,
                    headers=headers,
                    timeout=timeout,
                )
            except Exception as exc:
                last_exc = exc
                r = None
                if attempt >= max_retries:
                    break
                delay = min(2.0 * (2 ** attempt), 8.0)
                self.logger.warning("请求异常 %s %s（%s），%.0f 秒后重试 %d/%d", method, path, exc, delay, attempt + 1, max_retries)
                time.sleep(delay)
                continue

            if r.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                delay = 2.0 * (2 ** attempt)
                ra = None
                try:
                    ra = r.headers.get("Retry-After") if getattr(r, "headers", None) else None
                except Exception:
                    ra = None
                if ra:
                    try:
                        delay = max(1.0, min(float(ra), 15.0))
                    except (TypeError, ValueError):
                        pass
                self.logger.warning("服务端临时错误 HTTP %s %s %s，%.0f 秒后重试 %d/%d", r.status_code, method, path, delay, attempt + 1, max_retries)
                time.sleep(delay)
                continue
            break

        if r is None:
            raise DPError(f"请求失败 {method} {path}: {last_exc}") from last_exc

        body = self._parse_json(r)
        if 200 <= r.status_code < 300:
            if body is None:
                raise ApiError(r.status_code, "响应不是合法 JSON 对象", body_text=getattr(r, "text", "")[:1000])
            return body

        code = None
        message = f"接口错误（{r.status_code}）"
        details = None
        if body:
            code = body.get("code")
            message = str(body.get("error") or body.get("message") or message)
            details = body.get("details")

        if r.status_code == 401:
            raise AuthError(message)
        if code == "csrf_failed" and mutating and allow_csrf_retry:
            self.logger.debug("CSRF 校验失败，刷新 token 后重试一次")
            self.get_csrf(force=True)
            return self.request(
                method,
                path,
                json_body=json_body,
                idempotency_key=idempotency_key,
                timeout=timeout,
                allow_csrf_retry=False,
            )
        raise ApiError(r.status_code, message, code=code, details=details, body_text=getattr(r, "text", "")[:2000])

    # ---- 业务接口 ----
    def auth_me(self) -> Dict[str, Any]:
        data = self.request("GET", "/api/auth/me")
        user = data.get("user")
        if not isinstance(user, dict):
            raise AuthError("GET /api/auth/me 未返回用户信息")
        return user

    def list_domains(self) -> List[Dict[str, Any]]:
        domains: List[Dict[str, Any]] = []
        page = 1
        seen = set()
        while page <= 100:
            data = self.request("GET", f"/api/domains?page={page}&per_page=100")
            batch = data.get("domains")
            if not isinstance(batch, list):
                raise ApiError(200, "GET /api/domains 响应缺少 domains 数组")
            for item in batch:
                if isinstance(item, dict) and item.get("domain") and item["domain"] not in seen:
                    seen.add(item["domain"])
                    domains.append(item)
            pagination = data.get("pagination") or {}
            if not pagination.get("has_more"):
                break
            page += 1
        return domains

    def get_domain(self, domain: str) -> Dict[str, Any]:
        q = urllib.parse.quote(domain, safe="")
        data = self.request("GET", f"/api/domains/{q}")
        obj = data.get("domain")
        if not isinstance(obj, dict):
            raise ApiError(200, f"GET /api/domains/{domain} 响应缺少 domain 字段")
        return obj

    def renew_free(self, domain: str) -> Dict[str, Any]:
        q = urllib.parse.quote(domain, safe="")
        idem = str(uuid.uuid4())
        data = self.request(
            "POST",
            f"/api/domains/{q}/renew",
            json_body={"renewal_type": "free", "years": 1},
            idempotency_key=idem,
        )
        obj = data.get("domain")
        if not isinstance(obj, dict):
            raise ApiError(200, "续期响应缺少 domain 字段", body_text=json.dumps(data, ensure_ascii=False)[:2000])
        return obj


# ---------------------------------------------------------------------------
# 自动登录（Chrome + Playwright + Turnstile）
# ---------------------------------------------------------------------------

def find_chrome_executable() -> str:
    env = os.environ.get("CHROME_PATH")
    if env and Path(env).exists():
        return env
    if sys.platform == "win32":
        candidates = [
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        ]
    elif sys.platform == "darwin":
        candidates = [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
    else:
        candidates = [
            Path("/usr/bin/google-chrome"),
            Path("/usr/bin/google-chrome-stable"),
            Path("/usr/bin/chromium"),
            Path("/usr/bin/chromium-browser"),
        ]
    for c in candidates:
        try:
            if c.exists():
                return str(c)
        except OSError:
            continue
    raise LoginError("找不到 Chrome/Edge，可用环境变量 CHROME_PATH 指定浏览器路径")


def free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def kill_process_tree(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
    except Exception:
        pass


def _turnstile_token(page: Any) -> Optional[str]:
    try:
        tok = page.evaluate(
            "(() => { try { return (window.turnstile && window.turnstile.getResponse) ? window.turnstile.getResponse() : null; } catch (e) { return null; } })()"
        )
        if isinstance(tok, str) and len(tok) > 20:
            return tok
    except Exception:
        pass
    return None


def _find_turnstile_box(page: Any) -> Optional[Dict[str, float]]:
    """在 iframe 列表里找 Cloudflare Turnstile 的可见框。"""
    try:
        frames = list(page.frames)
    except Exception:
        return None
    for frame in frames:
        try:
            if "challenges.cloudflare.com" not in (frame.url or ""):
                continue
            el = frame.frame_element()
            box = el.bounding_box()
        except Exception:
            continue
        if not box:
            continue
        w, h = float(box.get("width", 0)), float(box.get("height", 0))
        if w >= 180 and 25 <= h <= 160:
            return box
    return None


def _click_turnstile_checkbox(page: Any, box: Dict[str, float], logger: logging.Logger) -> None:
    x = float(box["x"]) + 26.0
    y = float(box["y"]) + 39.0
    logger.info("点击 Turnstile 复选框 (x=%.0f, y=%.0f)", x, y)
    page.mouse.move(x, y, steps=10)
    page.wait_for_timeout(120)
    page.mouse.down()
    page.wait_for_timeout(90)
    page.mouse.up()


def _wait_for_token_and_solve(page: Any, logger: logging.Logger, wait_checkbox_s: int = 25, wait_token_s: int = 75) -> str:
    """先等 Turnstile 组件充分初始化，再点一次复选框，然后等待 token。"""
    token = _turnstile_token(page)
    if token:
        return token
    start = time.time()
    clicked = False
    token_deadline: Optional[float] = None
    while True:
        now = time.time()
        token = _turnstile_token(page)
        if token:
            logger.info("Turnstile token 已获取（%d 字符）", len(token))
            return token
        if not clicked and now - start >= wait_checkbox_s:
            box = _find_turnstile_box(page)
            if box:
                _click_turnstile_checkbox(page, box, logger)
                clicked = True
                token_deadline = time.time() + wait_token_s
            elif now - start >= wait_checkbox_s + 25:
                break
        if clicked and token_deadline is not None and now >= token_deadline:
            break
        page.wait_for_timeout(500)
    raise LoginError("Turnstile 验证超时，未获取到 token")


def _browser_login_once(page: Any, base_url: str, email: str, password: str, logger: logging.Logger) -> Dict[str, Any]:
    logger.info("打开登录页 %s%s", base_url, LOGIN_PATH)
    page.goto(base_url + LOGIN_PATH, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector('input[name="email"]', timeout=40000)
    except Exception as exc:
        raise LoginError(f"登录页未出现邮箱输入框（可能被重定向或页面改版）: {exc}") from exc

    page.click('input[name="email"]')
    page.keyboard.type(email, delay=35)
    page.click('input[name="password"]')
    page.keyboard.type(password, delay=35)

    token = _wait_for_token_and_solve(page, logger)

    result = page.evaluate(
        """async ({baseUrl, email, password, token}) => {
            const readCookie = (name) => {
                const prefix = name + '=';
                const hit = document.cookie.split(';').map(s => s.trim()).find(s => s.startsWith(prefix));
                if (!hit) return null;
                try { return decodeURIComponent(hit.slice(prefix.length)); } catch (e) { return hit.slice(prefix.length); }
            };
            let csrf = readCookie('panel_csrf_token');
            if (!csrf) {
                const cr = await fetch('/_panel_api/api/security/csrf', {credentials: 'include', cache: 'no-store'});
                const cj = await cr.json().catch(() => null);
                if (cj && cj.csrf_token) csrf = cj.csrf_token;
            }
            const headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Origin': location.origin,
                'Referer': location.href,
            };
            if (csrf) headers['X-CSRF-Token'] = csrf;
            const r = await fetch('/_panel_api/api/auth/login', {
                method: 'POST',
                credentials: 'include',
                cache: 'no-store',
                headers,
                body: JSON.stringify({email, password, turnstile_token: token}),
            });
            const text = await r.text();
            let body = null;
            try { body = JSON.parse(text); } catch (e) {}
            return {status: r.status, body, text};
        }""",
        {"baseUrl": base_url, "email": email, "password": password, "token": token},
    )
    status = int(result.get("status") or 0)
    body = result.get("body") if isinstance(result.get("body"), dict) else {}
    text = str(result.get("text") or "")
    logger.debug("登录接口返回 HTTP %s: %s", status, text[:500])

    if status == 200 and body.get("ok", False):
        needs_2fa = bool(body.get("requires_2fa") or body.get("two_factor_required") or body.get("requires_email_code"))
        if needs_2fa:
            raise LoginError("账号启用了两步验证，需要人工输入邮箱验证码，脚本无法全自动完成")
        return {"status": status, "body": body, "text": text}
    err = body.get("error") or body.get("message") or text[:300] or "未知错误"
    code = body.get("code")
    if code and "two_factor" in str(code).lower() or "2fa" in str(code).lower():
        raise LoginError(f"账号需要两步验证：{err}")
    raise LoginError(f"登录接口失败 HTTP {status}: {err}")


def browser_login(config: AppConfig, logger: logging.Logger) -> List[Dict[str, Any]]:
    """启动 Chrome，自动填写账号密码、点 Turnstile，提交登录并返回浏览器 cookie 列表。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise LoginError("缺少依赖 playwright，请先执行: py -m pip install playwright") from exc

    chrome = find_chrome_executable()
    ensure_dirs(config.data_dir, config.chrome_profile_dir)
    port = free_loopback_port()
    logger.info("启动 Chrome（CDP 端口 %d）自动登录...", port)

    args = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={config.chrome_profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-popup-blocking",
        "--disable-blink-features=AutomationControlled",
        "--ignore-certificate-errors",
        "--window-size=1300,950",
        "--window-position=60,60",
        "about:blank",
    ]
    if sys.platform.startswith("linux"):
        # 容器/CI 里 /dev/shm 往往很小，必须禁用共享内存；root 用户跑 Chrome 必须 --no-sandbox
        args.insert(-1, "--disable-dev-shm-usage")
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            args.insert(-1, "--no-sandbox")
    if sys.platform == "win32":
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    cookies: List[Dict[str, Any]] = []
    last_error: Optional[Exception] = None
    try:
        cdp_url = f"http://127.0.0.1:{port}"
        ready = False
        for _ in range(60):
            if proc.poll() is not None:
                raise LoginError("Chrome 启动后立即退出（可能是用户数据目录被占用）")
            try:
                with urllib.request.urlopen(cdp_url + "/json/version", timeout=2) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.5)
        if not ready:
            raise LoginError("等待 Chrome CDP 端口就绪超时")

        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(cdp_url)
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_viewport_size({"width": 1280, "height": 880})
            max_attempts = 3
            for attempt in range(1, max_attempts + 1):
                try:
                    login = _browser_login_once(page, config.base_url, config.email, config.password, logger)
                    logger.info("浏览器登录请求成功，用户: %s", (login.get("body") or {}).get("user", {}).get("username") or config.email)
                    page.wait_for_timeout(1500)
                    raw_cookies = ctx.cookies()
                    cookies = [
                        {k: c.get(k) for k in ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")}
                        for c in raw_cookies
                        if "digitalplat.org" in str(c.get("domain") or "")
                    ]
                    # 保存不含密码的登录摘要
                    body = login.get("body") or {}
                    atomic_write_json(
                        config.login_result_path,
                        {
                            "time": dt.datetime.now().isoformat(timespec="seconds"),
                            "status": login.get("status"),
                            "ok": body.get("ok"),
                            "user": body.get("user"),
                        },
                    )
                    break
                except LoginError as exc:
                    last_error = exc
                    logger.warning("第 %d/%d 次登录失败: %s", attempt, max_attempts, exc)
                    if "两步验证" in str(exc):
                        raise
                    if attempt < max_attempts:
                        page.wait_for_timeout(2000)
            else:
                raise LoginError(f"自动登录失败: {last_error}")
            try:
                browser.close()
            except Exception:
                pass
    finally:
        kill_process_tree(proc)
        # 给 Chrome 一点时间释放 profile 锁
        time.sleep(0.8)

    if not cookies:
        raise LoginError("登录成功但未捕获到 digitalplat.org cookie")
    atomic_write_json(config.cookies_path, cookies)
    logger.info("已保存 %d 个 cookie 到 %s", len(cookies), config.cookies_path)
    return cookies


def ensure_authenticated(
    client: DigitalPlatClient,
    config: AppConfig,
    logger: logging.Logger,
    force_login: bool = False,
) -> Dict[str, Any]:
    """校验/刷新会话，返回 /api/auth/me 的 user 对象。"""
    if not force_login and client.load_cookies():
        try:
            user = client.auth_me()
            if user.get("email") and str(user.get("email")).lower() != config.email.lower():
                logger.warning("cookie 对应账号 %s 与配置账号不一致，重新登录", user.get("email"))
            else:
                logger.info("复用已保存 cookie，账号: %s", user.get("username") or user.get("email"))
                return user
        except AuthError as exc:
            logger.info("已保存 cookie 失效（%s），重新登录", exc)
        except DPError as exc:
            logger.warning("校验 cookie 失败（%s），重新登录", exc)

    cookies = browser_login(config, logger)
    client.load_cookies_list(cookies)
    try:
        user = client.auth_me()
    except DPError as exc:
        raise LoginError(f"浏览器登录后 cookie 仍无法访问 /api/auth/me: {exc}") from exc
    logger.info("自动登录成功，账号: %s（域名 %s/%s）", user.get("username") or user.get("email"), user.get("used_domains"), user.get("max_domains"))
    return user


# ---------------------------------------------------------------------------
# 续期逻辑
# ---------------------------------------------------------------------------

def renewal_available(domain_obj: Dict[str, Any]) -> bool:
    fr = domain_obj.get("free_renewal")
    return bool(isinstance(fr, dict) and fr.get("available") is True)


def free_renewal_opens_at(domain_obj: Dict[str, Any]) -> Optional[str]:
    fr = domain_obj.get("free_renewal")
    if isinstance(fr, dict):
        val = fr.get("opens_at") or fr.get("opensAt")
        return str(val) if val else None
    return None


class Renewer:
    """检查域名并在免费续期可用时执行续期。"""

    def __init__(
        self,
        client: DigitalPlatClient,
        config: AppConfig,
        logger: logging.Logger,
        dry_run: bool = False,
        only_domains: Optional[Iterable[str]] = None,
        sleep_fn: Any = time.sleep,
    ) -> None:
        self.client = client
        self.config = config
        self.logger = logger
        self.dry_run = dry_run
        self.only_domains = {d.strip().lower() for d in (only_domains or []) if d and d.strip()}
        self.sleep_fn = sleep_fn

    def _state_update(self, domain: str, patch: Dict[str, Any]) -> None:
        state = read_json(self.config.state_path, {})
        if not isinstance(state, dict):
            state = {}
        domains = state.get("domains")
        if not isinstance(domains, dict):
            domains = {}
            state["domains"] = domains
        cur = domains.get(domain) if isinstance(domains.get(domain), dict) else {}
        cur.update(patch)
        cur["last_checked_at"] = dt.datetime.now().isoformat(timespec="seconds")
        domains[domain] = cur
        state["last_run_at"] = dt.datetime.now().isoformat(timespec="seconds")
        atomic_write_json(self.config.state_path, state)

    def renew_domain(self, domain_obj: Dict[str, Any]) -> Dict[str, Any]:
        """执行一次免费续期并验证。返回结果条目。"""
        domain = str(domain_obj["domain"])
        old_expiry_raw = domain_obj.get("expiry_date")
        old_expiry = fmt_date(old_expiry_raw)
        idem = str(uuid.uuid4())
        self.logger.info("[%s] 免费续期可用，开始调用续期接口（到期日 %s）", domain, old_expiry)

        q = urllib.parse.quote(domain, safe="")
        resp = self.client.request(
            "POST",
            f"/api/domains/{q}/renew",
            json_body={"renewal_type": "free", "years": 1},
            idempotency_key=idem,
        )
        updated = resp.get("domain")
        if not isinstance(updated, dict):
            raise ApiError(200, "续期接口响应缺少 domain 字段", body_text=json.dumps(resp, ensure_ascii=False)[:2000])

        new_expiry_raw = updated.get("expiry_date")
        new_expiry = fmt_date(new_expiry_raw)

        # 独立 GET 一次确认到期日确实更新（避免只信 POST 响应）
        verified: Optional[Dict[str, Any]] = None
        try:
            self.sleep_fn(1.0)
            verified = self.client.get_domain(domain)
            v_exp = verified.get("expiry_date")
            if v_exp:
                new_expiry_raw = v_exp
                new_expiry = fmt_date(v_exp)
        except Exception as exc:
            self.logger.warning("[%s] 续期后复查域名失败，以 POST 响应为准: %s", domain, exc)

        old_d = parse_date(old_expiry_raw)
        new_d = parse_date(new_expiry_raw)
        increased = bool(old_d and new_d and new_d > old_d)
        if not increased:
            raise DPError(f"续期接口返回成功，但到期日未变化（{old_expiry} -> {new_expiry}），请人工检查账号")

        self.logger.info("[%s] 免费续期成功：%s -> %s", domain, old_expiry, new_expiry)
        return {
            "domain": domain,
            "action": "renewed",
            "old_expiry": old_expiry,
            "new_expiry": new_expiry,
            "free_available": True,
            "status": (verified or updated).get("status") or domain_obj.get("status"),
            "idempotency_key": idem,
        }

    def run(self, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        domains = self.client.list_domains()
        if self.only_domains:
            domains = [d for d in domains if str(d.get("domain", "")).lower() in self.only_domains]
            found = {str(d.get("domain", "")).lower() for d in domains}
            missing = sorted(self.only_domains - found)
            if missing:
                self.logger.warning("指定域名未在账号中找到: %s", ", ".join(missing))

        results: List[Dict[str, Any]] = []
        today = dt.date.today()
        for d in domains:
            domain = str(d.get("domain") or "")
            if not domain:
                continue
            expiry = fmt_date(d.get("expiry_date"))
            available = renewal_available(d)
            opens_at = free_renewal_opens_at(d)
            base_entry: Dict[str, Any] = {
                "domain": domain,
                "status": d.get("status"),
                "lifecycle_type": d.get("lifecycle_type"),
                "expiry_date": expiry,
                "free_available": available,
                "free_opens_at": fmt_date(opens_at) if opens_at else None,
            }

            if not available:
                days = days_until(opens_at, today)
                if opens_at:
                    suffix = f"，约 {days} 天后开放" if days is not None and days >= 0 else ""
                    self.logger.info("[%s] 到期 %s | 免费续期暂不可用，开放日期 %s%s", domain, expiry, fmt_date(opens_at), suffix)
                else:
                    self.logger.info("[%s] 到期 %s | 免费续期不可用（无开放时间信息）", domain, expiry)
                entry = {**base_entry, "action": "skipped"}
                results.append(entry)
                self._state_update(domain, {"last_result": "skipped", "expiry_date": expiry, "free_available": False, "free_opens_at": entry["free_opens_at"]})
                continue

            if self.dry_run:
                self.logger.info("[%s] 到期 %s | 免费续期现在可用（DRY-RUN，不调用续期）", domain, expiry)
                entry = {**base_entry, "action": "dry_run_would_renew"}
                results.append(entry)
                self._state_update(domain, {"last_result": "dry_run_would_renew", "expiry_date": expiry, "free_available": True})
                continue

            try:
                entry = self.renew_domain(d)
                entry.update({
                    "status": entry.get("status") or d.get("status"),
                    "lifecycle_type": d.get("lifecycle_type"),
                    "free_opens_at": fmt_date(opens_at) if opens_at else None,
                })
                results.append(entry)
                self._state_update(domain, {
                    "last_result": "renewed",
                    "last_renewed_at": dt.datetime.now().isoformat(timespec="seconds"),
                    "old_expiry": entry.get("old_expiry"),
                    "expiry_date": entry.get("new_expiry"),
                    "free_available": False,
                })
            except AuthError:
                raise
            except Exception as exc:
                msg = str(exc)
                self.logger.error("[%s] 免费续期失败: %s", domain, msg)
                entry = {**base_entry, "action": "failed", "error": msg}
                results.append(entry)
                self._state_update(domain, {"last_result": "failed", "last_error": msg, "expiry_date": expiry, "free_available": True})

        summary = {
            "time": dt.datetime.now().isoformat(timespec="seconds"),
            "dry_run": self.dry_run,
            "account": None if not user else {
                "email": user.get("email"),
                "username": user.get("username"),
                "used_domains": user.get("used_domains"),
                "max_domains": user.get("max_domains"),
                "credit_balance_usd": user.get("credit_balance_usd"),
            },
            "checked": len(results),
            "renewed": sum(1 for r in results if r["action"] == "renewed"),
            "failed": sum(1 for r in results if r["action"] == "failed"),
            "skipped": sum(1 for r in results if r["action"] == "skipped"),
            "would_renew": sum(1 for r in results if r["action"] == "dry_run_would_renew"),
            "domains": results,
        }
        self.logger.info(
            "本轮完成：检查 %d 个域名，续期成功 %d，失败 %d，跳过 %d%s",
            summary["checked"],
            summary["renewed"],
            summary["failed"],
            summary["skipped"],
            f"，dry-run 可续期 {summary['would_renew']}" if self.dry_run else "",
        )
        return summary


# ---------------------------------------------------------------------------
# 计划任务 / 守护进程
# ---------------------------------------------------------------------------

def parse_hhmm(value: str) -> Tuple[int, int]:
    try:
        hh, mm = value.strip().split(":")
        h, m = int(hh), int(mm)
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError
        return h, m
    except Exception as exc:
        raise DPError(f"时间格式无效（应为 HH:MM）: {value}") from exc


def next_run_time(at_time: str) -> dt.datetime:
    h, m = parse_hhmm(at_time)
    now = dt.datetime.now()
    cand = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if cand <= now:
        cand += dt.timedelta(days=1)
    return cand


def install_windows_task(config: AppConfig, at_time: str, logger: logging.Logger) -> None:
    if sys.platform != "win32":
        logger.error("--install-task 仅支持 Windows；Linux/macOS 请用 crontab 定时执行 %s", Path(__file__).resolve())
        raise SystemExit(2)
    parse_hhmm(at_time)
    python_exe = sys.executable
    script = str(Path(__file__).resolve())
    tr = f'"{python_exe}" "{script}" --once'
    cmd = [
        "schtasks", "/Create",
        "/TN", config.task_name,
        "/SC", "DAILY",
        "/ST", at_time,
        "/TR", tr,
        "/F",
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="gbk", errors="replace")
    if r.returncode != 0:
        logger.error("注册计划任务失败: %s %s", r.stdout.strip(), r.stderr.strip())
        raise SystemExit(r.returncode)
    logger.info("已注册每日计划任务 %s，每天 %s 执行", config.task_name, at_time)
    logger.info("查看: schtasks /Query /TN \"%s\"", config.task_name)


def uninstall_windows_task(config: AppConfig, logger: logging.Logger) -> None:
    if sys.platform != "win32":
        logger.error("--uninstall-task 仅支持 Windows")
        raise SystemExit(2)
    r = subprocess.run(["schtasks", "/Delete", "/TN", config.task_name, "/F"], capture_output=True, text=True, encoding="gbk", errors="replace")
    if r.returncode != 0:
        logger.error("删除计划任务失败: %s %s", r.stdout.strip(), r.stderr.strip())
        raise SystemExit(r.returncode)
    logger.info("已删除计划任务 %s", config.task_name)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run_cycle(config: AppConfig, logger: logging.Logger, args: argparse.Namespace) -> Dict[str, Any]:
    client = DigitalPlatClient(config.base_url, config.cookies_path, logger)
    user = ensure_authenticated(client, config, logger, force_login=bool(getattr(args, "force_login", False)))
    renewer = Renewer(
        client,
        config,
        logger,
        dry_run=bool(getattr(args, "dry_run", False)),
        only_domains=getattr(args, "domain", None),
    )
    try:
        return renewer.run(user)
    except AuthError as exc:
        # 运行途中会话失效：重新登录后重试一次
        logger.info("运行中会话失效（%s），重新登录后重试一次", exc)
        user = ensure_authenticated(client, config, logger, force_login=True)
        return Renewer(
            client,
            config,
            logger,
            dry_run=bool(getattr(args, "dry_run", False)),
            only_domains=getattr(args, "domain", None),
        ).run(user)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="DigitalPlat 自动免费续期脚本")
    p.add_argument("--once", action="store_true", help="执行一次检查（默认行为，供计划任务使用）")
    p.add_argument("--dry-run", action="store_true", help="只检查并显示状态，不调用续期接口")
    p.add_argument("--force-login", action="store_true", help="忽略已保存 cookie，强制重新用浏览器登录")
    p.add_argument("--domain", action="append", default=[], help="只处理指定域名，可多次传入")
    p.add_argument("--json", action="store_true", dest="json_output", help="在 stdout 输出 JSON 结果（日志仍写文件）")
    p.add_argument("--verbose", "-v", action="store_true", help="输出调试日志")
    p.add_argument("--daemon", action="store_true", help="常驻运行，每天到 --at 指定时间检查一次")
    p.add_argument("--at", default=None, help="每日检查时间 HH:MM，默认读取 config.json 的 schedule_time")
    p.add_argument("--install-task", action="store_true", help="注册 Windows 每日计划任务")
    p.add_argument("--uninstall-task", action="store_true", help="删除 Windows 每日计划任务")
    p.add_argument("--config", default=str(CONFIG_FILE), help="配置文件路径")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(Path(args.config))
    except DPError as exc:
        print(f"[配置错误] {exc}", file=sys.stderr)
        return 2
    ensure_dirs(config.data_dir, config.log_dir)
    logger = setup_logger(config.log_dir, verbose=args.verbose)
    if args.json_output:
        # --json 时 stdout 只输出纯 JSON，日志仍完整写入 logs/renewal.log
        for h in list(logger.handlers):
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                logger.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass
    at_time = args.at or config.schedule_time

    try:
        if args.install_task:
            install_windows_task(config, at_time, logger)
            return 0
        if args.uninstall_task:
            uninstall_windows_task(config, logger)
            return 0

        if args.daemon:
            logger.info("进入守护模式，每天 %s 检查一次（Ctrl+C 退出）", at_time)
            while True:
                try:
                    summary = run_cycle(config, logger, args)
                    if args.json_output:
                        print(json.dumps(summary, ensure_ascii=False))
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    logger.exception("本轮执行异常: %s", exc)
                nxt = next_run_time(at_time)
                logger.info("下一次执行时间: %s", nxt.strftime("%Y-%m-%d %H:%M:%S"))
                while True:
                    remain = (nxt - dt.datetime.now()).total_seconds()
                    if remain <= 0:
                        break
                    try:
                        time.sleep(min(30.0, remain))
                    except KeyboardInterrupt:
                        logger.info("收到退出信号，结束守护模式")
                        return 0

        summary = run_cycle(config, logger, args)
        if args.json_output:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary.get("failed", 0) == 0 else 1

    except KeyboardInterrupt:
        logger.info("已取消")
        return 130
    except LoginError as exc:
        logger.error("登录失败: %s", exc)
        return 2
    except AuthError as exc:
        logger.error("认证失败: %s", exc)
        return 2
    except DPError as exc:
        logger.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
