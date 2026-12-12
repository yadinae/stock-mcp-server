"""
LLM 适配器 — 为 AI 审计员/辩论模块提供 LLM 调用能力

配置来源: ~/.hermes/scripts/llm_provider.json（与雪球定时任务共享）
API key 不落在配置文件里：api_key_source="secrets.json:<key>" 从中央 secrets 读，
api_key_env 指定的环境变量优先覆盖。
2026-12-12: 旧机硬编码 /home/agentuser 路径改为按 HERMES_HOME/$HOME 解析。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Optional

import httpx

logger = logging.getLogger("stock-mcp.llm_agnes")

_HERMES_HOME = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
_PROVIDER_CONFIG = os.environ.get("LLM_PROVIDER_CONFIG",
                                  f"{_HERMES_HOME}/scripts/llm_provider.json")
_PROVIDER_CONFIG_FALLBACK = f"{_HERMES_HOME}/scripts/xueqiu_articles/llm_config.json"
_SECRETS_PATH = os.environ.get("HERMES_SECRETS_PATH", f"{_HERMES_HOME}/secrets.json")

# Agnes (CN endpoint) is the provider of record on this host.
_DEFAULT_BASE_URL = "https://api.agnes-ai.cn/v1"
_DEFAULT_MODEL = "agnes-3.0-flash"


def _secret_value(ref: str) -> str:
    """Resolve a "secrets.json:<key>" reference against the central secrets file."""
    if not ref.startswith("secrets.json:"):
        return ""
    key = ref.split(":", 1)[1].strip()
    try:
        with open(_SECRETS_PATH) as f:
            return json.load(f).get(key, "") or ""
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("llm_agnes: cannot read %s from secrets: %s", key, e)
        return ""


def _resolve_api_key(provider: dict) -> str:
    """inline api_key > secrets.json reference > env override.

    secrets wins over AGNES_API_KEY on purpose: the root .env value on this host is
    rejected by api.agnes-ai.cn, while secrets.json:agnes_api_key is verified live.
    """
    if provider.get("api_key"):
        return provider["api_key"]
    from_secret = _secret_value(provider.get("api_key_source", ""))
    if from_secret:
        return from_secret
    for var in (provider.get("api_key_env"), "AGNES_API_KEY"):
        if var and os.environ.get(var):
            return os.environ[var]
    return ""


def _load_provider() -> dict:
    """加载统一 LLM provider 配置"""
    for path in (_PROVIDER_CONFIG, _PROVIDER_CONFIG_FALLBACK):
        if os.path.exists(path):
            try:
                with open(path) as f:
                    return json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                logger.warning("llm_agnes: bad provider config %s: %s", path, e)
    logger.warning("llm_agnes: no provider config found, using Agnes defaults")
    return {
        "base_url": os.environ.get("LLM_BASE_URL", _DEFAULT_BASE_URL),
        "api_key_env": "AGNES_API_KEY",
        "model": os.environ.get("LLM_MODEL", _DEFAULT_MODEL),
    }


_PROVIDER = _load_provider()
LLM_API_URL = _PROVIDER["base_url"].rstrip("/") + "/chat/completions"
LLM_API_KEY = _resolve_api_key(_PROVIDER)
LLM_MODEL = os.environ.get("LLM_MODEL") or _PROVIDER.get("model", _DEFAULT_MODEL)


def agnes_llm_call(
    prompt: str,
    system_prompt: str = "你是威科夫量价分析审计员。只输出 JSON，不要解释。",
    max_tokens: int = 1024,
    temperature: float = 0.3,
) -> str:
    """
    调用 Agnes LLM

    Args:
        prompt: 用户提示
        system_prompt: 系统提示
        max_tokens: 最大输出 token
        temperature: 温度

    Returns:
        LLM 输出文本
    """
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]

    payload = {
        "model": LLM_MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }

    import time as _time
    last_err = None
    for attempt in range(3):
        try:
            resp = httpx.post(
                LLM_API_URL,
                json=payload,
                headers={
                    "Authorization": f"Bearer {LLM_API_KEY}",
                    "Content-Type": "application/json",
                    # opencode-go 强制要求 x-opencode-session header
                    "x-opencode-session": "hermes-stock-mcp",
                },
                timeout=120,  # mimo-v2.5 推理模型响应较慢
            )
            resp.raise_for_status()
            data = resp.json()

            content = data.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
            reasoning = data.get("choices", [{}])[0].get("message", {}).get("reasoning_content", "") or ""

            # 推理模型（deepseek-flash/mimo 等）可能把实际输出放在 reasoning_content
            # content 为空时，直接用 reasoning 作为结果（不限于 JSON 提取）
            if not content.strip() and reasoning.strip():
                # 尝试从 reasoning 中提取 JSON（如果有）
                if "{" in reasoning:
                    try:
                        start = reasoning.index("{")
                        end = reasoning.rindex("}") + 1
                        content = reasoning[start:end]
                    except ValueError:
                        content = reasoning
                else:
                    content = reasoning

            return content.strip()

        except httpx.HTTPStatusError as e:
            last_err = e
            if e.response.status_code == 429 and attempt < 2:
                wait = 15 * (attempt + 1)
                logger.warning("Agnes API 429 限流 (第%d次)，等待 %ds 重试...", attempt + 1, wait)
                _time.sleep(wait)
                continue
            logger.error("Agnes API HTTP error: %s", e)
            raise
        except (httpx.HTTPError, httpx.RequestError) as e:
            last_err = e
            if attempt < 2:
                logger.warning("Agnes API 异常 (%s)，重试...", str(e)[:50])
                _time.sleep(3)
                continue
            logger.error("Agnes API error: %s", e)
            raise


def create_auditor_with_llm(
    veto_threshold: float = 0.6,
    prompt_template: Optional[str] = None,
):
    """
    创建带 LLM 的 AI 审计员

    Args:
        veto_threshold: VETO 最低置信度
        prompt_template: 自定义 Prompt 模板

    Returns:
        AIAuditor 实例
    """
    from core.ai_auditor import AIAuditor

    def llm_fn(prompt: str) -> str:
        return agnes_llm_call(prompt)

    return AIAuditor(
        llm_fn=llm_fn,
        prompt_template=prompt_template,
        veto_threshold=veto_threshold,
    )


def test_agnes_connection() -> dict:
    """测试 Agnes API 连通性"""
    try:
        result = agnes_llm_call("回复 OK 两个字", max_tokens=50)
        return {"status": "ok", "response": result}
    except (httpx.HTTPError, httpx.RequestError) as e:
        return {"status": "error", "error": str(e)}
