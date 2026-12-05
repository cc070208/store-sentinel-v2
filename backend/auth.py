"""登录与令牌（本项目唯一的身份签发点）。

为什么单独一个模块，而不是塞进 main.py：
    签发、校验、密码哈希三件事都必须只有一份实现。
    分散在路由里，早晚会出现"某个接口用旧的校验方式"这类越权。

设计取舍（都写在这里，避免后人猜）：

1. 密码用 **PBKDF2-HMAC-SHA256 + 每用户随机 salt**，标准库实现。
   不用裸 sha256：不加盐的哈希在彩虹表面前等于明文；也不引第三方库，
   因为这条链路要能在最精简的环境里跑起来。

2. 令牌是 **HMAC 签名的自包含 token**（payload 里带 email/role/exp），
   不落库、不依赖 session 存储。这样：
     · 后端重启不掉登录（只要 SECRET 不变）
     · 多进程部署天然可用，不用共享 session
   代价是**无法单条吊销** —— 要立即失效只能换 SECRET（所有人重登）。
   等到需要"踢掉某个人"时再引入黑名单，现在不值得为它上 Redis。

3. `AUTH_MODE` 三档，由环境决定，调用方不能自选：
     · token  —— 只认 Authorization: Bearer（生产默认）
     · header —— 认 X-User-Email（仅本地调试；头可伪造，等于无认证）
     · cf     —— 认 Cloudflare Access 注入的邮箱头（需域名 + 证书）
   兼容老部署：未显式设置时，TRUST_CLOUDFLARE_ACCESS=true 走 cf，否则走 header。
   **服务器上必须显式设 AUTH_MODE=token**，否则前面那些按店隔离都是纸糊的。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

# ---------------- 基础参数 ----------------

PBKDF2_ROUNDS = 200_000          # 约 60~100ms/次，登录可接受，暴力破解很贵
SALT_BYTES = 16
TOKEN_TTL = 8 * 3600             # 8 小时，够一个工作日；过期重登，不做静默续期


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def auth_mode() -> str:
    """当前鉴权模式。显式 AUTH_MODE 优先，否则按旧开关推导。"""
    mode = _env("AUTH_MODE").lower()
    if mode in ("token", "header", "cf"):
        return mode
    trust_cf = _env("TRUST_CLOUDFLARE_ACCESS").lower() in ("1", "true", "yes", "on")
    return "cf" if trust_cf else "header"


def _secret() -> bytes:
    """令牌签名密钥。

    优先环境变量；没有则读/生成一个本地文件，保证**重启后已签发的 token 仍然有效**。
    随机生成 + 只落一次，比用硬编码默认值安全得多 —— 硬编码等于谁看代码谁能签 token。
    """
    raw = _env("SENTINEL_SECRET_KEY")
    if raw:
        return raw.encode("utf-8")

    path = Path(_env("SENTINEL_SECRET_FILE") or
                (Path(__file__).resolve().parent.parent / "data" / ".auth_secret"))
    try:
        if path.exists():
            data = path.read_text(encoding="utf-8").strip()
            if data:
                return data.encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        gen = secrets.token_urlsafe(48)
        path.write_text(gen, encoding="utf-8")
        try:
            path.chmod(0o600)
        except Exception:
            pass
        return gen.encode("utf-8")
    except Exception:
        # 落盘失败（只读文件系统等）：退化为进程内随机密钥。
        # 后果是重启后所有人要重登一次，比"用固定默认密钥"安全。
        return secrets.token_urlsafe(48).encode("utf-8")


# ---------------- 密码 ----------------

def hash_password(password: str, salt: str | None = None) -> str:
    """返回 `pbkdf2_sha256$轮数$salt$hash`，一行存得下，自带算法标识。"""
    if not password:
        raise ValueError("密码不能为空")
    s = salt or secrets.token_hex(SALT_BYTES)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             s.encode("utf-8"), PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${s}${dk.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    """常数时间比较；格式不对一律当验证失败，不抛异常（避免把内部结构暴露给前端）。"""
    if not password or not stored:
        return False
    try:
        algo, rounds, salt, expect = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 salt.encode("utf-8"), int(rounds))
        return hmac.compare_digest(dk.hex(), expect)
    except Exception:
        return False


def needs_rehash(stored: str | None) -> bool:
    """轮数升级后，下次登录顺手重算一次（无需强制改密码）。"""
    try:
        algo, rounds, _, _ = str(stored).split("$")
        return algo != "pbkdf2_sha256" or int(rounds) < PBKDF2_ROUNDS
    except Exception:
        return True


# ---------------- 令牌 ----------------

def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _sign(body: bytes) -> str:
    return _b64e(hmac.new(_secret(), body, hashlib.sha256).digest())


def issue_token(email: str, role: str, ttl: int = TOKEN_TTL) -> str:
    payload = {"sub": email, "role": role, "exp": int(time.time()) + int(ttl),
               "iat": int(time.time())}
    body = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
                 .encode("utf-8"))
    return f"{body}.{_sign(body.encode('ascii'))}"


def read_token(token: str | None) -> dict | None:
    """验签 + 校验过期。任何异常都返回 None（调用方统一当"未登录"处理）。"""
    if not token or "." not in token:
        return None
    body, _, sig = token.partition(".")
    try:
        if not hmac.compare_digest(_sign(body.encode("ascii")), sig):
            return None
        payload = json.loads(_b64d(body))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    if int(payload.get("exp") or 0) < int(time.time()):
        return None
    if not payload.get("sub"):
        return None
    return payload
