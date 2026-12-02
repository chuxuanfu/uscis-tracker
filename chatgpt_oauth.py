"""Official Sign in with ChatGPT for explicit, user-initiated reviews."""

import base64
import contextlib
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
import secrets
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from tracker import ROOT, NoRedirect, dump

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
DISCOVERY = ISSUER + "/.well-known/openid-configuration"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
APP_NAME = "USCIS Tracker"
DYNAMIC_CLIENT = "dynamic_agent_client"
CALLBACK_PATH = "/auth/callback"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPES = {"resource.invoke", "chatgpt.tokens.use.direct"}
PREFERRED_MODELS = ("gpt-6.1-sol", "gpt-6-astra")
MAX_RESPONSE = 2**20


class ReviewError(Exception):
    def __init__(self, message, kind="error", code=None):
        super().__init__(message)
        self.kind = kind
        self.code = code


def encoded(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def decoded(token):
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise ValueError("Invalid token part")
    return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))


def native(action, payload=None):
    executable = ROOT.parent / "MacOS" / "USCISTracker"
    try:
        result = subprocess.run([str(executable), "--chatgpt-native-security", action],
                                input=dump(payload or {}).encode(), capture_output=True, timeout=45, check=False)
        if result.returncode != 0:
            raise ReviewError("macOS 未能完成钥匙串或 OAuth 签名操作。")
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ReviewError("无法连接 USCIS Tracker 的 macOS 安全模块。") from None


@contextlib.contextmanager
def session_lock(store):
    with (store.path / "chatgpt-session.lock").open("a") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReviewError("另一项 ChatGPT 登录或复核仍在进行。") from None
        yield


def credentials():
    result = native("load")
    return result.get("credentials") or {}


def info():
    account = credentials()
    return {
        "connected": bool(account.get("access_token") and PLAN_SCOPES.issubset(account.get("scopes", []))),
        "account": account.get("email") if account.get("email_verified") else None,
    }


def safe_endpoint(url, prefix):
    if not isinstance(url, str):
        raise ReviewError("OpenAI OAuth 返回了无效的服务地址。")
    origin = urllib.parse.urlsplit(prefix)
    link = urllib.parse.urlsplit(url)
    if link.scheme != origin.scheme or link.netloc != origin.netloc or link.query or link.fragment:
        raise ReviewError("OpenAI OAuth 返回了不匹配的服务地址。")
    return url


def error_from(code, status=None):
    code = code if isinstance(code, str) else None
    if code in {"subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable"} or status == 429:
        return ReviewError("ChatGPT 套餐或此应用的用量暂不可用。可到 ChatGPT → Settings → Usage 查看。", "usage", code)
    if code in {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
                "refresh_token_invalidated", "refresh_token_reused", "subscription_sharing_invalid_user"} or status == 401:
        return ReviewError("ChatGPT 授权需要更新。请重新登录。", "login", code)
    return ReviewError("ChatGPT 拒绝了这项请求。请检查账户授权和模型可用性。", "error", code)


def open_response(url, *, payload=None, form=False, token=None, stream=False):
    headers = {"Accept": "text/event-stream" if stream else "application/json"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        data = (urllib.parse.urlencode(payload) if form else dump(payload)).encode()
    if token:
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.~+/-]+=*", token):
            raise ReviewError("ChatGPT 授权凭据格式无效。", "login")
        headers["Authorization"] = "Bearer " + token
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    try:
        return opener.open(urllib.request.Request(url, data=data, headers=headers), timeout=35 if stream else 20)
    except urllib.error.HTTPError as failure:
        with failure:
            error = None
            try:
                body = json.loads(failure.read(65536))
                error = body.get("error")
                error = error.get("code") if isinstance(error, dict) else error
            except (OSError, ValueError, AttributeError):
                pass
            raise error_from(error, failure.code) from None
    except (OSError, urllib.error.URLError):
        raise ReviewError("无法连接 OpenAI。请检查网络后再试。") from None


def json_response(url, **options):
    try:
        with open_response(url, **options) as response:
            raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise ValueError()
        content = json.loads(raw) if raw else {}
        if not isinstance(content, dict):
            raise ValueError()
        return content
    except (OSError, ValueError):
        raise ReviewError("OpenAI 返回了无法读取的响应。") from None


def discovery():
    config = json_response(DISCOVERY)
    if config.get("issuer") != ISSUER:
        raise ReviewError("无法确认 OpenAI OAuth 服务身份。")
    return config


def verify_identity(token, requested_client, nonce, access, signature=native):
    try:
        first, second, third = token.split(".")
        header, claims = json.loads(decoded(first)), json.loads(decoded(second))
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise ValueError()
        jwks = json_response(safe_endpoint(discovery().get("jwks_uri"), ISSUER))
        key = next(row for row in jwks["keys"] if row.get("kid") == header["kid"] and row.get("kty") == "RSA"
                   and row.get("use", "sig") == "sig" and row.get("alg", "RS256") == "RS256")
        if not signature("verify", {"modulus": key["n"], "exponent": key["e"], "signed": first + "." + second,
                                    "signature": third}).get("valid"):
            raise ValueError()
        audience = claims.get("aud")
        valid_audience = audience == requested_client or (
            isinstance(audience, list) and requested_client in audience and
            (len(audience) == 1 or claims.get("azp") == requested_client))
        now = time.time()
        expiry, issued = claims.get("exp"), claims.get("iat")
        if (not valid_audience or claims.get("iss") != ISSUER or claims.get("nonce") != nonce
            or type(expiry) not in {int, float} or not expiry > now - 30
            or type(issued) not in {int, float} or not issued <= now + 30
            or not isinstance(claims.get("sub"), str) or not claims["sub"]):
            raise ValueError()
        if "at_hash" in claims and claims["at_hash"] != encoded(hashlib.sha256(access.encode()).digest()[:16]):
            raise ValueError()
        return {"subject": claims["sub"], "email": claims.get("email") if isinstance(claims.get("email"), str) else None,
                "email_verified": claims.get("email_verified") is True}
    except (KeyError, ValueError, TypeError, AttributeError, StopIteration):
        raise ReviewError("未能验证 ChatGPT 登录身份。请重新授权。", "login") from None


def token_record(result, client, current):
    access, refresh, ttl = (result.get(key) for key in ("access_token", "refresh_token", "expires_in"))
    scope = result.get("scope", " ".join(current.get("scopes", [])))
    scopes = set(scope.split()) if isinstance(scope, str) else set()
    if not PLAN_SCOPES.issubset(scopes):
        raise ReviewError("尚未授权 Tracker 使用 ChatGPT 套餐。", "login")
    if (not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh
        or type(ttl) not in {int, float} or not 0 < ttl <= 86400
        or str(result.get("token_type", "")).lower() != "bearer"):
        raise ReviewError("OpenAI 未提供完整的 ChatGPT 套餐凭据。", "login")
    return {**current, "client_id": client, "access_token": access, "refresh_token": refresh,
            "expires_at": time.time() + ttl, "scopes": sorted(scopes)}


def callback_result(target, expected_state, previous):
    location = urllib.parse.urlsplit(target)
    if location.path != CALLBACK_PATH or location.netloc:
        return None
    params = urllib.parse.parse_qs(location.query, max_num_fields=12, keep_blank_values=True)
    if any(len(values) != 1 for values in params.values()):
        return None
    state = params.get("state", [""])[0]
    if not hmac.compare_digest(state.encode(), expected_state.encode()):
        return None
    if "error" in params:
        return {"error": True}
    code = params.get("code", [""])[0]
    client = params.get("client_id", [previous or ""])[0]
    if (not code or len(code) > 8192 or not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", client)
        or client == DYNAMIC_CLIENT or previous and previous != client):
        return {"error": True}
    return {"code": code, "client_id": client}


def callback_in_browser(host_id, previous=None, *, wait=180):
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    accepted = None

    class Callback(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def log_message(self, *args):
            return

        def do_GET(self):
            nonlocal accepted
            try:
                result = callback_result(self.path, state, previous) if self.headers.get("Host") == host else None
            except ValueError:
                result = None
            message = "Return to USCIS Tracker to continue." if result else "This sign-in request is invalid."
            self.send_response(200 if result else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(message.encode())
            if result:
                accepted = result

    try:
        with HTTPServer(("127.0.0.1", 0), Callback) as listener:
            listener.timeout = .5
            host = f"127.0.0.1:{listener.server_port}"
            redirect = f"http://{host}{CALLBACK_PATH}"
            params = {"client_id": previous or DYNAMIC_CLIENT, "ext_agent_host_id": host_id,
                      "response_type": "code", "redirect_uri": redirect, "scope": SCOPES, "resource": RESOURCE,
                      "state": state, "nonce": nonce, "code_challenge_method": "S256",
                      "code_challenge": encoded(hashlib.sha256(verifier.encode()).digest())}
            if not previous:
                params["agent_name_hint"] = APP_NAME
            address = AUTHORIZE + "?" + urllib.parse.urlencode(params)
            opened = subprocess.run(["/usr/bin/open", address], capture_output=True, timeout=10, check=False)
            if opened.returncode:
                raise ReviewError("未能打开系统浏览器。请在 macOS 登录会话中重试。", "login")
            deadline = time.monotonic() + wait
            while not accepted and time.monotonic() < deadline:
                listener.handle_request()
    except (OSError, subprocess.TimeoutExpired):
        raise ReviewError("当前会话无法打开 ChatGPT 登录回调。请从 Finder 启动 App 后重试。", "login") from None
    if not accepted or accepted.get("error"):
        raise ReviewError("未完成 ChatGPT 授权。可从复核窗口重试。", "login")
    return accepted, verifier, redirect, nonce


def sign_in(store):
    with session_lock(store):
        current = credentials()
        with store.lock(blocking=True), contextlib.closing(store.open()) as con, con:
            host = store.get(con, "chatgpt_host_id")
            if not host:
                host = uuid.uuid4().urn
                store.set(con, "chatgpt_host_id", host)
        callback, verifier, redirect, nonce = callback_in_browser(host, current.get("client_id"))
        client = callback["client_id"]
        result = json_response(TOKEN, form=True, payload={
            "grant_type": "authorization_code", "client_id": client, "code": callback["code"],
            "code_verifier": verifier, "redirect_uri": redirect, "resource": RESOURCE,
        })
        record = token_record(result, client, {})
        identity = verify_identity(result.get("id_token", ""), client, nonce, record["access_token"])
        if current.get("subject") and current["subject"] != identity["subject"]:
            raise ReviewError("登录账户与本机已授权账户不同。可先断开旧连接。", "login")
        native("save", {"credentials": {**record, **identity}})
        return {"connected": True, "account": identity["email"] if identity["email_verified"] else None}


def sign_out(store):
    with session_lock(store):
        current = credentials()
        revoked = True
        if current.get("refresh_token"):
            try:
                url = safe_endpoint(discovery().get("revocation_endpoint"), ISSUER)
                json_response(url, form=True, payload={"token": current["refresh_token"],
                    "token_type_hint": "refresh_token", "client_id": current["client_id"]})
            except ReviewError:
                revoked = False
        native("remove")
        return {"connected": False, "status": "已断开 ChatGPT" if revoked else
                "本机已断开。远端撤销未确认，可在 ChatGPT 设置中移除授权。"}


def access_token():
    # All callers hold the session lock, including when rotating a refresh token.
    current = credentials()
    if not current.get("access_token") or not PLAN_SCOPES.issubset(current.get("scopes", [])):
        raise ReviewError("请先用 ChatGPT 登录并授权使用套餐。", "login")
    if current["expires_at"] > time.time() + 45:
        return current["access_token"]
    try:
        response = json_response(TOKEN, form=True, payload={"grant_type": "refresh_token", "client_id": current["client_id"],
                                  "refresh_token": current["refresh_token"], "resource": RESOURCE})
        refreshed = token_record(response, current["client_id"], current)
    except ReviewError as error:
        if error.kind == "login":
            native("save", {"credentials": {key: current[key] for key in ("client_id", "subject", "email", "email_verified") if key in current}})
        raise
    native("save", {"credentials": refreshed})
    return refreshed["access_token"]


def model_for(token):
    catalog = json_response(RESOURCE + "/models", token=token)
    by_slug = {row.get("slug") for row in catalog.get("models", []) if isinstance(row, dict) and row.get("visibility") == "list"}
    model = next((name for name in PREFERRED_MODELS if name in by_slug), None)
    if not model:
        raise ReviewError("当前 ChatGPT 账户的套餐模型列表未提供 Tracker 配置的模型。")
    return model


def events(response):
    parts, size = [], 0
    for line in iter(lambda: response.readline(MAX_RESPONSE + 1), b""):
        size += len(line)
        if size > MAX_RESPONSE:
            raise ReviewError("ChatGPT 复核响应超过大小限制。")
        if line.rstrip(b"\r\n").startswith(b"data:"):
            parts.append(line.rstrip(b"\r\n")[5:].lstrip())
        elif not line.strip() and parts:
            event, parts = b"\n".join(parts), []
            if event != b"[DONE]":
                value = json.loads(event)
                if isinstance(value, dict):
                    yield value


def response_text(model, token, instruction, payload, schema):
    started = time.monotonic()
    request = {"model": model, "instructions": instruction, "input": [{"role": "user", "content": dump(payload)}],
               "store": False, "stream": True,
               "text": {"format": {"type": "json_schema", "name": "uscis_second_review", "strict": True, "schema": schema}}}
    try:
        with open_response(RESOURCE + "/responses", payload=request, token=token, stream=True) as stream:
            chunks = []
            for event in events(stream):
                if time.monotonic() - started > 120:
                    raise ReviewError("ChatGPT 复核超时。可稍后手动重试。")
                kind = event.get("type")
                if kind == "response.output_text.delta" and isinstance(event.get("delta"), str):
                    chunks.append(event["delta"])
                if kind in {"response.failed", "error"}:
                    nested = (event.get("response") or {}).get("error") or {}
                    raise error_from(nested.get("code") or event.get("code"))
                if kind in {"response.incomplete", "response.refusal.delta", "response.refusal.done"}:
                    raise ReviewError("ChatGPT 未返回可保存的完整复核报告。")
                if kind == "response.completed":
                    if not chunks:
                        break
                    usage = (event.get("response") or {}).get("usage") or {}
                    return "".join(chunks), {"wall_s": round(time.monotonic() - started, 3), "model": model,
                                            "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens")}
    except (ValueError, OSError, AttributeError, TypeError):
        raise ReviewError("ChatGPT 连接中断或返回了无法读取的复核报告。") from None
    raise ReviewError("ChatGPT 未返回可保存的完整复核报告。")
