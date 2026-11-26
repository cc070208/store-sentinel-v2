# -*- coding: utf-8 -*-
"""
llm_provider.py
===============
模型接入层（Model Harness）—— 换模型不改业务代码。

设计目标
--------
`agent_logic` 只认一个接口：`LLMClient(cfg).chat(messages) -> str`。
至于背后是 DeepSeek、通义千问、Kimi、智谱、OpenAI，还是本地 Ollama / vLLM，
全部由这里的「服务商注册表 + 适配器」决定。

三层结构
--------
    ProviderSpec   服务商元数据：默认 base_url、常用模型、Key 的环境变量名
    BaseProvider   适配器接口：build_request() / parse_response()
    LLMClient      门面：统一的 chat() / probe() / 错误翻译

为什么用 OpenAI-Compatible 协议做统一协议
----------------------------------------
DeepSeek、Qwen、Kimi、智谱、SiliconFlow、Ollama、vLLM、LM Studio
现在都提供 `/v1/chat/completions` 兼容端点（DeepSeek 官方 SDK 也是这个形态）。
所以一个适配器就能覆盖绝大多数模型；**新增一个服务商，通常只需要在 PROVIDERS 里加一行**。
只有 Azure OpenAI 的 URL 和鉴权头不一样，单独写了一个适配器。

配置优先级（从高到低）
--------------------
    1. 前端「AI 引擎」面板（即时生效，不用重启）
    2. 环境变量：LLM_PROVIDER / LLM_BASE_URL / LLM_MODEL / LLM_API_KEY，
       或各服务商自己的变量（DEEPSEEK_API_KEY、DASHSCOPE_API_KEY …）
    3. llm_config.json（前端点「保存配置」生成）

实现上用标准库 urllib 发请求，不依赖任何 SDK —— 少一层版本漂移，
任何 OpenAI 兼容端点都能直接指过去。
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "llm_config.json")


# ============================================================
# 1. 服务商注册表
# ============================================================
# kind: "openai" = OpenAI 兼容端点；"azure" = Azure 专有鉴权；"mock" = 不调模型
# models 只是「常用预设」，前端允许手填任意模型名，不受此表限制。

@dataclass
class ProviderSpec:
    key: str
    label: str
    base_url: str
    models: list[str] = field(default_factory=list)
    key_env: tuple[str, ...] = ()
    kind: str = "openai"
    api_version: str = ""
    note: str = ""


PROVIDERS: dict[str, ProviderSpec] = {
    "deepseek": ProviderSpec(
        "deepseek", "DeepSeek（深度求索）",
        "https://api.deepseek.com/v1",
        # 2026-07-24 起 deepseek-chat / deepseek-reasoner 已停用，现役只有这两个
        ["deepseek-flash", "deepseek-v4-pro"],
        ("DEEPSEEK_API_KEY", "LLM_API_KEY"),
        note="现役模型：deepseek-flash（V4.1-Flash）/ deepseek-v4-pro",
    ),
    "deepseek_anthropic": ProviderSpec(
        "deepseek_anthropic", "DeepSeek（Anthropic 接口）",
        "https://api.deepseek.com/anthropic",
        ["deepseek-flash", "deepseek-v4-pro"],
        ("DEEPSEEK_API_KEY", "LLM_API_KEY"),
        kind="anthropic",
        note="同一个 Key，走 Anthropic 消息协议（/v1/messages）",
    ),
    "qwen": ProviderSpec(
        "qwen", "通义千问（阿里云百炼）",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        ["qwen-plus", "qwen-max", "qwen-turbo", "qwen-long"],
        ("DASHSCOPE_API_KEY", "QWEN_API_KEY", "LLM_API_KEY"),
        note="百炼的 compatible-mode 端点",
    ),
    "moonshot": ProviderSpec(
        "moonshot", "Kimi（月之暗面）",
        "https://api.moonshot.cn/v1",
        ["moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k"],
        ("MOONSHOT_API_KEY", "LLM_API_KEY"),
    ),
    "zhipu": ProviderSpec(
        "zhipu", "智谱 GLM",
        "https://open.bigmodel.cn/api/paas/v4",
        ["glm-4-flash", "glm-4-air", "glm-4-plus"],
        ("ZHIPU_API_KEY", "GLM_API_KEY", "LLM_API_KEY"),
    ),
    "openai": ProviderSpec(
        "openai", "OpenAI",
        "https://api.openai.com/v1",
        ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini"],
        ("OPENAI_API_KEY", "LLM_API_KEY"),
    ),
    "siliconflow": ProviderSpec(
        "siliconflow", "硅基流动 SiliconFlow",
        "https://api.siliconflow.cn/v1",
        ["Qwen/Qwen2.5-72B-Instruct", "deepseek-ai/DeepSeek-V3"],
        ("SILICONFLOW_API_KEY", "LLM_API_KEY"),
    ),
    "ollama": ProviderSpec(
        "ollama", "本地 Ollama",
        "http://localhost:11434/v1",
        ["qwen2.5:7b", "deepseek-r1:7b", "llama3.1:8b"],
        ("OLLAMA_API_KEY",),
        note="本地部署，Key 可留空",
    ),
    "vllm": ProviderSpec(
        "vllm", "本地 vLLM / LM Studio",
        "http://localhost:8000/v1",
        ["default"],
        (),
        note="本地部署，Key 可留空；LM Studio 默认端口 1234",
    ),
    "azure": ProviderSpec(
        "azure", "Azure OpenAI",
        "",
        [],
        ("AZURE_OPENAI_API_KEY", "LLM_API_KEY"),
        kind="azure",
        api_version="2024-08-01-preview",
        note="Base URL 填资源地址（https://xxx.openai.azure.com），模型填 deployment 名",
    ),
    "custom": ProviderSpec(
        "custom", "自定义（任意 OpenAI 兼容）",
        "",
        [],
        ("LLM_API_KEY",),
        note="自建网关、代理、其他厂商都走这里",
    ),
    "mock": ProviderSpec(
        "mock", "离线规则引擎（不调模型）",
        "", [], (), kind="mock",
        note="无网络/无 Key 时用本地规则推理，结论与模型路径一致",
    ),
}

# 前端下拉顺序
PROVIDER_ORDER = ["deepseek", "deepseek_anthropic", "qwen", "moonshot", "zhipu", "openai",
                  "siliconflow", "ollama", "vllm", "azure", "custom", "mock"]


# ============================================================
# 1.5 API 协议 + 账户（Account）
# ============================================================
# 一个「账户」= 一份独立的 Base URL + Key + 协议 + 该账户下的模型清单。
# 用户可以建多个账户（公司 Key、个人 Key、中转站、本地 Ollama…），
# 每个账户下挂多个模型，最终在一个可搜索的选择器里统一挑。

PROTOCOLS: dict[str, str] = {
    "openai": "OpenAI 对话接口",
    "anthropic": "Anthropic 消息接口",
    "azure": "Azure OpenAI 接口",
    "mock": "离线规则引擎",
}

PROTOCOL_HINTS: dict[str, str] = {
    "openai": "请求 /chat/completions。DeepSeek、通义千问、Kimi、智谱、Ollama、vLLM 及绝大多数中转站都用这个",
    "anthropic": "请求 /v1/messages。Claude 官方及兼容实现（请求体与 OpenAI 不同，系统提示要单独成字段）",
    "azure": "请求 /openai/deployments/{模型}/chat/completions，需要 api-version",
    "mock": "不调用任何模型，用本地规则引擎推理",
}


@dataclass
class Account:
    """一个模型服务账户。"""

    id: str = ""
    name: str = ""
    protocol: str = "openai"
    base_url: str = ""
    api_key: str = ""
    api_version: str = ""
    models: list[str] = field(default_factory=list)
    # 思考模式：""=用服务端默认 / "enabled"=开启 / "disabled"=关闭
    thinking_mode: str = ""
    # 思考强度：""=默认 / "low" / "high" / "max"
    reasoning_effort: str = ""
    # 单次输出上限（不是上下文窗口）。设大不额外计费，但受网关硬上限约束
    max_tokens: int = 8192

    @property
    def is_ready(self) -> bool:
        """配齐了没：有地址，且（有 Key 或 是本机端点）。"""
        if self.protocol == "mock":
            return False
        return bool(self.base_url.strip()) and (
            bool(self.api_key.strip()) or _is_local_host(self.base_url)
        )

    def status_dot(self) -> str:
        return "🟢" if self.is_ready else "⚪"

    def label(self) -> str:
        return self.name or self.id or "未命名账户"

    def to_dict(self, include_key: bool = True) -> dict[str, Any]:
        d = asdict(self)
        if not include_key:
            d["api_key"] = ""
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Account":
        allowed = {f for f in cls.__dataclass_fields__}
        data = {k: v for k, v in (d or {}).items() if k in allowed}
        models = data.get("models")
        data["models"] = [str(m) for m in models if str(m).strip()] if isinstance(models, list) else []
        return cls(**data)


def slugify_id(text: str) -> str:
    """把显示名转成一个合法的 Provider ID（小写字母、数字、-、_）。"""
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", (text or "").strip().lower()).strip("-")
    return s or "provider"


def make_account_from_preset(preset_key: str, name: str = "") -> Account:
    """从内置预设快速建一个账户。"""
    spec = PROVIDERS.get(preset_key, PROVIDERS["custom"])
    acc_id = slugify_id(preset_key if preset_key != "custom" else (name or "my-provider"))
    return Account(
        id=acc_id,
        name=name or spec.label,
        protocol=spec.kind if spec.kind in PROTOCOLS else "openai",
        base_url=spec.base_url,
        api_version=spec.api_version,
        models=list(spec.models),
    )


# ---------- 配置文件 v2：{"version":2, "accounts":[...], "active":{...}} ----------

CONFIG_VERSION = 2


def _load_raw(path: str = CONFIG_PATH) -> dict[str, Any]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _migrate_v1(data: dict[str, Any]) -> tuple[list[Account], dict[str, str]]:
    """
    把旧的单配置格式迁移成一个账户。
    旧格式：{"provider": "deepseek", "base_url": ..., "model": ..., ...}
    """
    provider = str(data.get("provider") or "deepseek")
    spec = PROVIDERS.get(provider, PROVIDERS["custom"])
    model = str(data.get("model") or "")
    acc = Account(
        id=slugify_id(provider),
        name=spec.label,
        protocol=spec.kind if spec.kind in PROTOCOLS else "openai",
        base_url=str(data.get("base_url") or spec.base_url),
        api_key=str(data.get("api_key") or ""),
        api_version=str(data.get("api_version") or spec.api_version),
        models=[model] if model else list(spec.models),
    )
    return [acc], {"account_id": acc.id, "model": model or (acc.models[0] if acc.models else "")}


def load_config(path: str = CONFIG_PATH) -> tuple[list[Account], dict[str, str]]:
    """
    读取账户列表 + 当前选择，自动兼容旧的单配置格式。
    返回 (accounts, {"account_id":..., "model":...})
    """
    data = _load_raw(path)
    if not data:
        return [], {"account_id": "", "model": ""}

    if "accounts" not in data:
        return _migrate_v1(data)

    accounts = [Account.from_dict(a) for a in (data.get("accounts") or []) if isinstance(a, dict)]
    accounts = [a for a in accounts if a.id]
    active = data.get("active") or {}
    return accounts, {
        "account_id": str(active.get("account_id") or ""),
        "model": str(active.get("model") or ""),
    }


def save_config(accounts: list[Account], active: dict[str, str],
                include_key: bool = False, path: str = CONFIG_PATH) -> bool:
    """写配置文件。默认不落 Key（Key 只留在内存里）。"""
    payload = {
        "version": CONFIG_VERSION,
        "accounts": [a.to_dict(include_key=include_key) for a in accounts],
        "active": {
            "account_id": active.get("account_id", ""),
            "model": active.get("model", ""),
        },
    }
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def account_to_config(acc: Account, model: str) -> LLMConfig:
    """账户 + 模型 → 一个可直接发请求的 LLMConfig。"""
    return LLMConfig(
        provider=acc.id,
        protocol=acc.protocol,
        account_name=acc.name,
        api_key=acc.api_key,
        base_url=acc.base_url,
        model=model,
        api_version=acc.api_version,
        models=list(acc.models),
        thinking_mode=acc.thinking_mode,
        reasoning_effort=acc.reasoning_effort,
        max_tokens=int(getattr(acc, "max_tokens", 0) or 8192),
    )


# ============================================================
# 2. 配置对象
# ============================================================

@dataclass
class LLMConfig:
    provider: str = "deepseek"      # 账户 ID（或内置预设 key）
    api_key: str = ""
    base_url: str = ""
    model: str = ""
    temperature: float = 0.2
    max_tokens: int = 8192        # 单次输出上限；思考模型的推理 token 也算在里面
    timeout: int = 45
    json_mode: bool = True          # 是否要求模型返回 JSON（部分端点不支持，失败会自动重试关闭）
    api_version: str = ""           # 仅 Azure 用
    models: list[str] = field(default_factory=list)   # 该账户下的模型清单
    protocol: str = "openai"        # openai | anthropic | azure | mock
    account_name: str = ""          # 账户显示名，仅用于 UI 展示
    thinking_mode: str = ""         # ""=默认 / "enabled" / "disabled"
    reasoning_effort: str = ""      # ""=默认 / "low" / "high" / "max"

    # ---------- 便捷属性 ----------
    @property
    def spec(self) -> ProviderSpec:
        return PROVIDERS.get(self.provider, PROVIDERS["custom"])

    @property
    def is_mock(self) -> bool:
        return self.protocol == "mock" or self.provider == "mock"

    def is_local_endpoint(self) -> bool:
        return _is_local_host(self.base_url)

    def is_usable(self) -> bool:
        """能不能真的发请求。本地端点允许不填 Key。"""
        if self.is_mock:
            return False
        if not self.base_url.strip() or not self.model.strip():
            return False
        return bool(self.api_key.strip()) or self.is_local_endpoint()

    def missing_reason(self) -> str:
        """不可用时给出人话原因，直接显示在侧边栏。"""
        if self.is_mock:
            return "当前为离线规则引擎，不调用模型"
        if not self.base_url.strip():
            return "缺少 API 地址"
        if not self.model.strip():
            return "未选择模型"
        if not self.api_key.strip() and not self.is_local_endpoint():
            return "缺少 API Key"
        return ""

    def label(self) -> str:
        if self.is_mock:
            return "离线规则引擎"
        name = self.account_name or self.spec.label
        return f"{name} · {self.model}"

    # ---------- 序列化 ----------
    def to_dict(self, include_key: bool = False) -> dict[str, Any]:
        d = asdict(self)
        if not include_key:
            d["api_key"] = ""
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LLMConfig":
        allowed = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in (d or {}).items() if k in allowed})

    # ---------- 环境变量 ----------
    @classmethod
    def from_env(cls) -> "LLMConfig":
        """兼容入口：等价于 resolve_config()（环境变量 + 配置文件 + 服务商默认值）。"""
        return resolve_config()

    # ---------- 本地配置文件 ----------
    @staticmethod
    def load_file(path: str = CONFIG_PATH) -> dict[str, Any]:
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def save_file(self, path: str = CONFIG_PATH, include_key: bool = False) -> bool:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.to_dict(include_key=include_key), f, ensure_ascii=False, indent=2)
            return True
        except Exception:
            return False


def load_saved_models(path: str = CONFIG_PATH) -> list[str]:
    """读取本机维护的模型清单（llm_config.json 的 models 数组）。"""
    data = LLMConfig.load_file(path)
    models = data.get("models") or []
    return [str(m) for m in models if str(m).strip()] if isinstance(models, list) else []


def remember_model(model: str, path: str = CONFIG_PATH) -> list[str]:
    """
    把模型名记进本机清单 —— 只动 models 数组，不覆盖 provider / base_url 等其他字段。

    这是「不依赖 API」的第三条路：端点不支持 GET /models（或你懒得每次拉），
    就手动把常用模型名存下来，下次直接从下拉里选。
    """
    model = (model or "").strip()
    if not model:
        return load_saved_models(path)

    data = LLMConfig.load_file(path)
    models = data.get("models")
    if not isinstance(models, list):
        models = []
    models = [str(m) for m in models if str(m).strip()]
    if model not in models:
        models.append(model)
    data["models"] = models
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return models


def forget_model(model: str, path: str = CONFIG_PATH) -> list[str]:
    """从本机清单里移除一个模型名。"""
    data = LLMConfig.load_file(path)
    models = data.get("models")
    if not isinstance(models, list):
        return []
    models = [str(m) for m in models if str(m).strip() and str(m) != (model or "").strip()]
    data["models"] = models
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return models


# ============================================================
# 3. 适配器
# ============================================================

class LLMError(Exception):
    """带错误码的模型调用异常，message 已经是给用户看的人话。"""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def _friendly_error(code: int, body: str) -> str:
    """把 HTTP 错误翻译成能指导操作的中文提示。"""
    hint = {
        400: "请求被拒绝：多为模型名不存在，或该模型不支持 JSON 模式（可在高级选项里关掉）",
        401: "API Key 无效或未授权：请检查 Key 是否填错、是否已过期",
        403: "无权访问：Key 没有该模型的权限，或所在区域被限制",
        404: "接口不存在：Base URL 路径不对（注意有的服务商要带 /v1），或模型名拼错",
        429: "限流或额度不足：稍后重试，或检查账户余额",
        500: "服务端错误：模型服务暂时异常，可稍后重试",
        502: "网关错误：多为代理配置问题",
        503: "服务不可用：模型正在扩容或维护",
    }.get(code, f"HTTP {code}")
    snippet = (body or "").strip().replace("\n", " ")[:180]
    return f"{hint}｜服务端原文：{snippet}" if snippet else hint


def _is_local_host(url: str) -> bool:
    """判断是不是本机/内网地址（本地模型端点不能被系统代理劫持）。"""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").strip()
    except ValueError:
        return False
    if host in ("localhost", "0.0.0.0", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False


# 空 ProxyHandler = 不走任何代理，专门给本地模型用
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _request_json(method: str, url: str, headers: dict, payload: dict | None = None,
                  timeout: int = 45, retries: int = 2) -> dict:
    """
    发 HTTP JSON 请求，带简单重试（429 / 5xx / 网络抖动）。

    只用标准库，避免 SDK 版本差异；urllib 会自动读取 HTTP(S)_PROXY 环境变量。
    例外：本机/内网地址强制绕过代理 —— 否则开了 Clash/v2ray 的用户
    连 http://localhost:11434（Ollama）会被代理转发，报一个莫名其妙的 502。
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    opener = _NO_PROXY_OPENER if _is_local_host(url) else None
    last_err: LLMError | None = None

    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            if opener is not None:
                resp_ctx = opener.open(req, timeout=timeout)
            else:
                resp_ctx = urllib.request.urlopen(req, timeout=timeout)
            with resp_ctx as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                last_err = LLMError(_friendly_error(e.code, body), e.code)
                time.sleep(1.2 * (attempt + 1))
                continue
            raise LLMError(_friendly_error(e.code, body), e.code) from None
        except urllib.error.URLError as e:
            hint = ""
            if _is_local_host(url):
                hint = "（本地端点：请确认模型服务已启动，且端口与 Base URL 一致）"
            reason = str(e.reason).strip().rstrip("。.")
            last_err = LLMError(f"网络不可达：{reason}。请检查 Base URL、网络或代理设置{hint}")
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise last_err from None
        except (TimeoutError, OSError):
            last_err = LLMError(f"请求超时（{timeout}s）：模型响应过慢，可调大超时或换更快的模型")
            if attempt < retries:
                time.sleep(1.0)
                continue
            raise last_err from None
        except json.JSONDecodeError:
            raise LLMError("响应不是合法 JSON：Base URL 可能指向了网页而不是 API 接口") from None

    raise last_err or LLMError("未知错误")


def _post_json(url: str, headers: dict, payload: dict, timeout: int, retries: int = 2) -> dict:
    """POST 的便捷包装（对话接口用）。"""
    return _request_json("POST", url, headers, payload, timeout, retries)


class BaseProvider:
    """适配器基类：一个服务商 = 一个 build_request 的实现。"""

    def build_request(self, cfg: LLMConfig, messages: list[dict], json_mode: bool,
                      max_tokens: int, tools: list[dict] | None = None
                      ) -> tuple[str, dict, dict]:
        raise NotImplementedError

    def build_models_request(self, cfg: LLMConfig) -> tuple[str, dict]:
        """
        GET /models —— OpenAI 兼容端点都提供这个接口，用来发现该 Key 可用的模型。
        注意：有的厂商不实现，返回 404 时前端会提示「拉取失败，请手填模型名」。
        """
        url = cfg.base_url.strip().rstrip("/")
        if url.endswith("/chat/completions"):
            url = url[: -len("/chat/completions")]
        url = f"{url}/models"

        headers = {"Content-Type": "application/json"}
        if cfg.api_key.strip():
            headers["Authorization"] = f"Bearer {cfg.api_key.strip()}"
        return url, headers

    def parse_response(self, resp: dict) -> str:
        raise NotImplementedError

    def extract_model(self, resp: dict) -> str:
        """
        响应体里回传的 model 字段 —— 判断"这次实际用了哪个模型"的唯一可信来源。
        请求里的 model 只是"我要什么"，响应里的 model 才是"实际给了什么"。
        """
        if isinstance(resp, dict):
            return str(resp.get("model") or "")
        return ""

    def extract_finish(self, resp: dict) -> str:
        try:
            return str(resp["choices"][0].get("finish_reason") or "")
        except (KeyError, IndexError, TypeError, AttributeError):
            return ""


class OpenAICompatProvider(BaseProvider):
    """覆盖 DeepSeek / Qwen / Kimi / 智谱 / SiliconFlow / Ollama / vLLM / 任意自建网关。"""

    def build_request(self, cfg, messages, json_mode, max_tokens, tools=None):
        url = cfg.base_url.strip().rstrip("/")
        if not url.endswith("/chat/completions"):
            url = f"{url}/chat/completions"

        headers = {"Content-Type": "application/json"}
        if cfg.api_key.strip():
            headers["Authorization"] = f"Bearer {cfg.api_key.strip()}"

        payload: dict[str, Any] = {
            "model": cfg.model.strip(),
            "messages": messages,
            "temperature": cfg.temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        # 工具调用：传了就带上，不传不出现 —— 老调用方完全无感
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        # 思考模式（DeepSeek V4 等支持）：
        #   开关 {"thinking": {"type": "enabled"/"disabled"}}
        #   强度 {"reasoning_effort": "low"/"high"/"max"}
        # 只在用户显式设置时才带，避免不支持该参数的厂商直接 400。
        if cfg.thinking_mode in ("enabled", "disabled"):
            payload["thinking"] = {"type": cfg.thinking_mode}
        if cfg.reasoning_effort:
            payload["reasoning_effort"] = cfg.reasoning_effort

        return url, headers, payload

    def parse_response(self, resp: dict) -> str:
        try:
            msg = resp["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"响应结构不符合预期：{json.dumps(resp, ensure_ascii=False)[:200]}") from None
        # 推理类模型（deepseek-reasoner 等）可能只给 reasoning_content
        content = msg.get("content") or msg.get("reasoning_content") or ""
        if not content:
            raise LLMError("模型返回了空内容")
        return content


class AnthropicProvider(BaseProvider):
    """
    Anthropic Messages 协议（/v1/messages）。

    和 OpenAI 的差异（这也是为什么必须单独写适配器）：
      1. 鉴权头是 `x-api-key`，不是 `Authorization: Bearer`
      2. 必须带 `anthropic-version` 头
      3. system 提示不能放在 messages 里，要提到顶层 `system` 字段
      4. 没有 response_format，JSON 输出只能靠 Prompt 约束
      5. 响应体是 content 数组，文本在 content[].text
    """

    def build_request(self, cfg, messages, json_mode, max_tokens, tools=None):
        # Anthropic 的工具协议与 OpenAI 不同，暂不翻译；调用方会拿到明确的报错
        url = cfg.base_url.strip().rstrip("/")
        if not url.endswith("/messages"):
            url = f"{url}/messages" if url.endswith("/v1") else f"{url}/v1/messages"

        headers = {
            "Content-Type": "application/json",
            "anthropic-version": (cfg.api_version or "2023-06-01").strip(),
        }
        if cfg.api_key.strip():
            headers["x-api-key"] = cfg.api_key.strip()

        system_text = "\n\n".join(m["content"] for m in messages if m.get("role") == "system")
        chat_msgs = [{"role": m["role"], "content": m["content"]}
                     for m in messages if m.get("role") != "system"]

        payload: dict[str, Any] = {
            "model": cfg.model.strip(),
            "max_tokens": max_tokens,
            "temperature": cfg.temperature,
            "messages": chat_msgs,
        }
        if system_text:
            payload["system"] = system_text

        # 思考参数在 Anthropic 协议下各家写法不同：
        #   DeepSeek 的 Anthropic 端点：{"reasoning": {"effort": "none/low/high/max"}}
        #                              + {"output_config": {"effort": "low/high/max"}}
        #   真正的 Claude：{"thinking": {"type": "enabled", "budget_tokens": N}}
        # 为了不把 Claude 打挂，这里只对 DeepSeek 的端点注入它自己的写法。
        if "deepseek.com" in cfg.base_url.lower():
            if cfg.thinking_mode == "disabled":
                payload["reasoning"] = {"effort": "none"}
            elif cfg.thinking_mode == "enabled":
                payload["reasoning"] = {"effort": cfg.reasoning_effort or "high"}
            if cfg.reasoning_effort:
                payload["output_config"] = {"effort": cfg.reasoning_effort}

        return url, headers, payload

    def build_models_request(self, cfg):
        url = cfg.base_url.strip().rstrip("/")
        if url.endswith("/messages"):
            url = url[: -len("/messages")]
        if not url.endswith("/v1"):
            url = f"{url}/v1"
        return f"{url}/models", {
            "Content-Type": "application/json",
            "anthropic-version": (cfg.api_version or "2023-06-01").strip(),
            "x-api-key": cfg.api_key.strip(),
        }

    def parse_response(self, resp: dict) -> str:
        blocks = resp.get("content")
        if not isinstance(blocks, list):
            raise LLMError(f"响应结构不符合预期：{json.dumps(resp, ensure_ascii=False)[:200]}")
        text = "".join(
            b.get("text", "") for b in blocks
            if isinstance(b, dict) and b.get("type", "text") == "text"
        )
        if not text.strip():
            raise LLMError("模型返回了空内容")
        return text

    def extract_finish(self, resp: dict) -> str:
        return str((resp or {}).get("stop_reason") or "")


class AzureOpenAIProvider(BaseProvider):
    """Azure 的 URL 带 deployment 和 api-version，鉴权头是 api-key 而不是 Bearer。"""

    def build_request(self, cfg, messages, json_mode, max_tokens, tools=None):
        base = cfg.base_url.strip().rstrip("/")
        ver = (cfg.api_version or "2024-08-01-preview").strip()
        url = f"{base}/openai/deployments/{cfg.model.strip()}/chat/completions?api-version={ver}"

        headers = {"Content-Type": "application/json", "api-key": cfg.api_key.strip()}
        payload: dict[str, Any] = {
            "messages": messages,
            "temperature": cfg.temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        return url, headers, payload

    def build_models_request(self, cfg):
        base = cfg.base_url.strip().rstrip("/")
        ver = (cfg.api_version or "2024-08-01-preview").strip()
        return f"{base}/openai/models?api-version={ver}", {
            "Content-Type": "application/json",
            "api-key": cfg.api_key.strip(),
        }

    def parse_response(self, resp: dict) -> str:
        return OpenAICompatProvider().parse_response(resp)


# 适配器按「协议」注册，而不是按厂商 —— 厂商有几十个，协议只有几个
_ADAPTERS: dict[str, BaseProvider] = {
    "openai": OpenAICompatProvider(),
    "anthropic": AnthropicProvider(),
    "azure": AzureOpenAIProvider(),
}


def get_adapter(cfg: LLMConfig) -> BaseProvider:
    return _ADAPTERS.get(cfg.protocol, _ADAPTERS["openai"])


# ============================================================
# 4. 门面：LLMClient
# ============================================================

@dataclass
class ChatResult:
    """
    一次调用的完整结果 —— 不只是文本。

    关键在 model_returned：这是**服务端响应体里回传的 model 字段**，
    才是"这次到底用了哪个模型"的唯一可信证据。
    中转站改写模型名、厂商把别名路由到具体版本，都只能从这里看出来。
    """

    text: str = ""
    model_requested: str = ""
    model_returned: str = ""
    usage: dict = field(default_factory=dict)
    latency_ms: int = 0
    finish_reason: str = ""
    reasoning_tokens: int = 0

    @property
    def model_matches(self) -> bool:
        """服务端没回显时视为无法判断，按一致处理（不误报）。"""
        if not self.model_returned:
            return True
        return self.model_returned.strip() == self.model_requested.strip()

    @property
    def total_tokens(self) -> int:
        # 说明：total_tokens 含推理 token；推理占比高说明"思考"在烧钱
        for k in ("total_tokens", "total_token_count"):
            if isinstance(self.usage, dict) and self.usage.get(k):
                return int(self.usage[k])
        return 0

    def model_line(self) -> str:
        """给 UI 用的一行说明。"""
        if not self.model_returned:
            return f"请求 {self.model_requested}（服务端未回显模型名）"
        if self.model_matches:
            return f"{self.model_returned} ✓ 与请求一致"
        return f"⚠️ 请求 {self.model_requested}，服务端实际为 {self.model_returned}"


@dataclass
class ProbeResult:
    ok: bool
    latency_ms: int = 0
    message: str = ""
    reply: str = ""
    model_requested: str = ""
    model_returned: str = ""
    total_tokens: int = 0
    reasoning_tokens: int = 0

    def model_line(self) -> str:
        if not self.model_returned:
            return f"请求 {self.model_requested}（服务端未回显）" if self.model_requested else ""
        if self.model_returned.strip() == self.model_requested.strip():
            return f"{self.model_returned} ✓ 与请求一致"
        return f"⚠️ 请求 {self.model_requested}，服务端实际为 {self.model_returned}"


class LLMClient:
    """
    业务层唯一需要认识的类。

        client = LLMClient(cfg)
        text = client.chat(messages)            # 只要文本
        r    = client.chat_full(messages)       # 文本 + 服务端实际模型 + token 用量
        p    = client.probe()                   # 连通性自检
    """

    def __init__(self, cfg: LLMConfig):
        self.cfg = cfg
        self.adapter = get_adapter(cfg)

    # ---------- 工具调用 ----------
    def chat_tools(self, messages: list[dict], tools: list[dict],
                   max_tokens: int | None = None) -> dict:
        """
        带工具的一次请求，返回原始 message（可能含 tool_calls）。

        只对 OpenAI 兼容协议实现：DeepSeek / Qwen / Kimi / 智谱 / Ollama / vLLM
        都走这条。Anthropic 的 tools 结构不同，硬翻译只会埋坑，直接给明确报错。
        """
        if self.cfg.is_mock:
            raise LLMError("当前为离线规则引擎，不调用模型")
        if not self.cfg.is_usable():
            raise LLMError(f"配置不完整：{self.cfg.missing_reason()}")
        if not isinstance(self.adapter, OpenAICompatProvider):
            raise LLMError(
                f"{self.cfg.protocol} 协议暂不支持工具调用，请把账户切到 OpenAI 兼容端点")
        tokens = max_tokens or self.cfg.max_tokens
        u, h, p = self.adapter.build_request(self.cfg, messages, False, tokens, tools=tools)
        resp = _post_json(u, h, p, self.cfg.timeout)
        try:
            return resp["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise LLMError(
                f"响应结构不符合预期：{json.dumps(resp, ensure_ascii=False)[:200]}") from None

    # ---------- 主入口 ----------
    def chat(self, messages: list[dict], json_mode: bool | None = None,
             max_tokens: int | None = None) -> str:
        """只要文本（兼容旧调用）。"""
        return self.chat_full(messages, json_mode=json_mode, max_tokens=max_tokens).text

    def chat_full(self, messages: list[dict], json_mode: bool | None = None,
                  max_tokens: int | None = None) -> ChatResult:
        """完整结果：文本 + 服务端回显的模型名 + token 用量 + 延迟。"""
        if self.cfg.is_mock:
            raise LLMError("当前为离线规则引擎，不调用模型")
        if not self.cfg.is_usable():
            raise LLMError(f"配置不完整：{self.cfg.missing_reason()}")

        want_json = self.cfg.json_mode if json_mode is None else json_mode
        tokens = max_tokens or self.cfg.max_tokens

        t0 = time.perf_counter()

        # 输出上限降档序列。max_tokens 是「**本次最多输出多少**」，不是上下文窗口，
        # 设大了不额外计费（按实际用量结算），但不少网关有硬上限（常见 8192），
        # 传超了直接 400。所以按「用户设定值 → 8192 → 4096」依次退让，
        # 让"把额度调宽"这件事不会因为端点限制而失败。
        _caps = [tokens] + [c for c in (8192, 4096) if tokens > c]

        def _send(_json: bool, _tok: int):
            u, h, p = self.adapter.build_request(self.cfg, messages, _json, _tok)
            return _post_json(u, h, p, self.cfg.timeout)

        resp, last_err = None, None
        for _tok in _caps:
            try:
                resp = _send(want_json, _tok)
                break
            except LLMError as e:
                last_err = e
                _msg = str(e).lower()
                if e.code == 400 and ("max_tokens" in _msg or "too large" in _msg or "range" in _msg):
                    continue                      # 上限被拒 → 换小一档再试
                if e.code == 400 and want_json:
                    # 兼容性兜底：部分端点（如某些 Ollama 版本）不支持 response_format
                    resp = _send(False, _tok)
                    break
                raise
        if resp is None:
            raise last_err if last_err is not None else LLMError("请求失败：无响应")
        latency_ms = int((time.perf_counter() - t0) * 1000)

        usage = (resp.get("usage") or {}) if isinstance(resp, dict) else {}
        # 推理 token：思考模式烧掉的那部分，单独拎出来方便判断"钱花在哪"
        _detail = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
        reasoning_tokens = 0
        if isinstance(_detail, dict):
            reasoning_tokens = int(_detail.get("reasoning_tokens") or 0)
        if not reasoning_tokens and isinstance(usage, dict):
            reasoning_tokens = int(usage.get("reasoning_tokens") or 0)

        return ChatResult(
            text=self.adapter.parse_response(resp),
            model_requested=self.cfg.model,
            model_returned=self.adapter.extract_model(resp),
            usage=usage,
            latency_ms=latency_ms,
            finish_reason=self.adapter.extract_finish(resp),
            reasoning_tokens=reasoning_tokens,
        )

    # ---------- 连通性自检 ----------
    def probe(self) -> ProbeResult:
        """
        发一条最小请求，同时验证三件事：
          1. Key / 地址 / 模型名是否匹配
          2. 服务端**实际**用的是哪个模型（响应体回显）
          3. 耗时与 token 用量
        """
        t0 = time.perf_counter()
        try:
            r = self.chat_full(
                [{"role": "user", "content": "只回复两个字：正常"}],
                json_mode=False,
                max_tokens=16,
            )
            ms = int((time.perf_counter() - t0) * 1000)
            return ProbeResult(
                ok=True,
                latency_ms=ms,
                message=f"连接成功（{ms} ms）",
                reply=r.text.strip()[:60],
                model_requested=r.model_requested,
                model_returned=r.model_returned,
                total_tokens=r.total_tokens,
                reasoning_tokens=r.reasoning_tokens,
            )
        except LLMError as e:
            ms = int((time.perf_counter() - t0) * 1000)
            return ProbeResult(False, ms, str(e), "", self.cfg.model, "")
        except Exception as e:  # 兜底，绝不让 UI 崩
            ms = int((time.perf_counter() - t0) * 1000)
            return ProbeResult(False, ms, f"{type(e).__name__}: {e}", "", self.cfg.model, "")

    # ---------- 模型发现 ----------
    def list_models(self) -> list[str]:
        """
        GET {base_url}/models，拉取当前 Key 可用的模型清单。

        这是 OpenAI 兼容协议的标准端点（DeepSeek 也是 GET https://api.deepseek.com/models），
        所以「模型」一栏不必写死枚举 —— 让用户从真实清单里挑，或直接手填。
        """
        if self.cfg.is_mock:
            raise LLMError("离线规则引擎没有模型列表")
        if not self.cfg.base_url.strip():
            raise LLMError("请先填写 Base URL")

        url, headers = self.adapter.build_models_request(self.cfg)
        resp = _request_json("GET", url, headers, None, min(self.cfg.timeout, 20))

        items = resp.get("data") if isinstance(resp, dict) else None
        if items is None and isinstance(resp, dict):
            items = resp.get("models") or []
        if not isinstance(items, list):
            raise LLMError("响应里没有模型列表：该端点可能不支持 GET /models")

        out: list[str] = []
        for m in items:
            if isinstance(m, dict):
                mid = m.get("id") or m.get("model") or m.get("name")
            elif isinstance(m, str):
                mid = m
            else:
                mid = None
            if mid:
                out.append(str(mid))
        if not out:
            raise LLMError("该端点返回了空的模型列表，请手填模型名")
        return sorted(set(out))


# ============================================================
# 5. 配置解析（前端 > 环境变量 > 文件）
# ============================================================

def resolve_config(ui_overrides: dict[str, Any] | None = None) -> LLMConfig:
    """
    从「账户列表 + 当前选择」解析出一个可以直接发请求的 LLMConfig。

    优先级：前端指定 > 配置文件里的 active > 第一个账户；
    环境变量只作为 Key / 地址的兜底（适合 CI 或不想把 Key 落盘的场景）。
    """
    accounts, active = load_config()
    ui = ui_overrides or {}

    # ---------- ① 选账户 ----------
    want = (ui.get("provider") or "").strip()
    if want:
        acc = next((a for a in accounts if a.id == want), None)
        if acc is None:
            acc = make_account_from_preset(want) if want in PROVIDERS else None
    elif accounts:
        acc = next((a for a in accounts if a.id == active.get("account_id")), accounts[0])
    else:
        acc = None

    if acc is None:
        # 一个账户都没有：给个未配置的占位，UI 会提示去填 Key
        acc = make_account_from_preset("deepseek")

    # ---------- ② 选模型 ----------
    model = (ui.get("model") or "").strip()
    if not model and acc.id == active.get("account_id"):
        model = (active.get("model") or "").strip()
    if not model:
        model = acc.models[0] if acc.models else ""

    cfg = account_to_config(acc, model)

    # ---------- ③ 环境变量兜底 ----------
    if not cfg.api_key.strip():
        cfg.api_key = os.getenv("LLM_API_KEY", "").strip()
        if not cfg.api_key:
            for env_name in PROVIDERS.get(acc.id, PROVIDERS["custom"]).key_env:
                v = os.getenv(env_name, "").strip()
                if v:
                    cfg.api_key = v
                    break
    if os.getenv("LLM_BASE_URL", "").strip():
        cfg.base_url = os.getenv("LLM_BASE_URL").strip()
    if os.getenv("LLM_MODEL", "").strip():
        cfg.model = os.getenv("LLM_MODEL").strip()
    if os.getenv("LLM_TEMPERATURE", "").strip():
        cfg.temperature = float(os.getenv("LLM_TEMPERATURE"))
    if os.getenv("LLM_MAX_TOKENS", "").strip():
        cfg.max_tokens = int(os.getenv("LLM_MAX_TOKENS"))
    if os.getenv("LLM_TIMEOUT", "").strip():
        cfg.timeout = int(os.getenv("LLM_TIMEOUT"))
    if os.getenv("LLM_JSON_MODE", "").strip():
        cfg.json_mode = os.getenv("LLM_JSON_MODE") not in ("0", "false", "False")

    # ---------- ④ 前端显式覆盖 ----------
    for k, v in ui.items():
        if v is not None and v != "":
            setattr(cfg, k, v)

    return cfg


def default_config_for(provider: str) -> dict[str, str]:
    """切换服务商时，用来重置 Base URL / 模型输入框的默认值。"""
    spec = PROVIDERS.get(provider, PROVIDERS["custom"])
    return {
        "base_url": spec.base_url,
        "model": spec.models[0] if spec.models else "",
        "api_version": spec.api_version,
    }
