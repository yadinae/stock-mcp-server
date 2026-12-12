"""
Decision-models client — OpenLLM /v1/decisions (replaces the OpenRouter Jev endpoint)

2026-12-12: OpenRouter's Jev was the original backend. On OpenLLM the Jev decision
models are marked available:false ("jev-latest", "free/jev-1.13"), so calibration
decisions now go to OpenLLM's own decisions API:

    POST https://openllm.studyai.ltd/v1/decisions   (Bearer = openllm unified key)

Decision models are NOT chat models: the chat router (/v1/chat/completions,
auto/fusion) never serves them, and they are only reachable through
/v1/decisions. Question types are unchanged from Jev: choice (categorical +
probabilities), score (ordinal levels 0..N-1 + probabilities), noul (0..1 Yes
probability). List what is currently served with GET /v1/decisions/models.

Measured 2026-12-12 on this host (same score question, same state):
  @cf/cloudflare/clef-flash 0.85-2.8s -> 2.05   (gateway default when model omitted)
  THX-01 (halx)             1.2-1.8s  -> 2.76
  clef / nimble / tev1 (aisense) 1.2-4s -> 2.5-2.9
Scores are deterministic per model on identical input (decision cache sidecar).
Old jev-1.13 measured 2026-09-18: ~0.3s/call, $0.000016-0.000026/call.

"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import httpx

logger = logging.getLogger("stock-mcp.decisions")

# Credentials: central secrets (600 perms, single source of truth), env wins if set.
_SECRETS_PATH = os.environ.get("HERMES_SECRETS_PATH",
                               os.path.expanduser("~/.hermes/secrets.json"))
_DEFAULT_BASE = "https://openllm.studyai.ltd"
_DEFAULT_DECISION_MODEL = os.environ.get("STOCK_MCP_DECISION_MODEL",
                                         "@cf/cloudflare/clef-flash")
# Ordered fallback: if the primary decision model errors/times out, try these.
_MODEL_CHAIN: list[str] = [
    _DEFAULT_DECISION_MODEL,
    os.environ.get("STOCK_MCP_DECISION_MODEL_FALLBACK", "THX-01"),
]


def _load_openllm_key() -> str:
    """Read the OpenLLM gateway key from central secrets (openllm.unified_api_key)."""
    try:
        with open(_SECRETS_PATH) as f:
            entry = json.load(f).get("openllm")
        if isinstance(entry, dict):
            return entry.get("unified_api_key") or entry.get("api_key") or ""
        if isinstance(entry, str):
            return entry
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("decisions: failed to load openllm key from %s: %s", _SECRETS_PATH, e)
    return ""


def _decisions_endpoint() -> str:
    base = os.environ.get("OPENLLM_BASE_URL") or _DEFAULT_BASE
    return base.rstrip("/") + "/v1/decisions"


_KEY = os.environ.get("OPENLLM_API_KEY") or _load_openllm_key()


def decide(
    state: str,
    questions: dict[str, dict[str, Any]],
    model: str | None = None,
    timeout_s: float = 30.0,
    retries: int = 2,
) -> dict:
    """
    Ask one or more calibration questions to OpenLLM's decision models.

    Args:
        state: Context text (public stock data, market state). Keep facts clean —
            irrelevant detail degrades accuracy (jaggedness doc).
        questions: {name: question} where question is one of:
            - {"type": "choice", "instructions": "...", "criteria": {cat: desc, ...}}
            - {"type": "score", "instructions": "...", "criteria": [0-desc, 1-desc, ...]}
            - {"type": "noul", "instructions": "...", "description": "..."}
        model: decision model id (see GET /v1/decisions/models). None -> try the
            configured chain (primary then fallback).
        timeout_s: HTTP timeout per attempt.
        retries: retry count on 5xx/429/timeouts (NOT on 4xx — bad question shape
            or an unavailable model won't recover by retrying).

    Returns:
        {"ok": True, "answers": {...}, "model_used": str, "latency_s": float,
         "cost_usd": float|None, "usage": {...}, "raw": {...}} on success;
        {"ok": False, "error": str, "http_code": int|None, "tried": [models], "raw": str}
        on failure.
    """
    if not _KEY:
        return {"ok": False, "error": "openllm key missing in secrets.json",
                "http_code": None, "tried": [], "raw": ""}

    chain = [model] if model else list(_MODEL_CHAIN)
    headers = {"Authorization": f"Bearer {_KEY}", "Content-Type": "application/json"}
    endpoint = _decisions_endpoint()

    tried: list[str] = []
    last_err = ""
    last_code: int | None = None
    for m in chain:
        tried.append(m)
        payload = {"model": m, "state": state, "questions": questions}
        for attempt in range(retries + 1):
            t0 = time.time()
            try:
                resp = httpx.post(endpoint, json=payload, headers=headers, timeout=timeout_s)
                if resp.status_code == 200:
                    d = resp.json()
                    return {
                        "ok": True,
                        "answers": d.get("answers", {}),
                        "model_used": d.get("model", m),
                        "provider": d.get("provider"),
                        "latency_s": round(time.time() - t0, 3),
                        # The decisions API reports token usage, not cost; keep the key
                        # so downstream consumers that read cost_usd keep working.
                        "cost_usd": d.get("usage", {}).get("cost"),
                        "usage": d.get("usage", {}),
                        "raw": d,
                    }
                last_code = resp.status_code
                last_err = resp.text[:400]
                # 4xx = request/model problem: no point retrying, move to next model.
                if resp.status_code < 500 and resp.status_code != 429:
                    logger.warning("decisions: model %s rejected (%s)", m, last_err[:160])
                    break
            except httpx.TimeoutException:
                last_code = 408
                last_err = f"timeout after {timeout_s}s (attempt {attempt + 1})"
            except httpx.HTTPError as e:
                last_code = None
                last_err = f"http error: {e}"
            time.sleep(1.0 * (attempt + 1))

    return {"ok": False, "error": last_err, "http_code": last_code, "tried": tried, "raw": ""}


# Back-compat: callers (scripts/run_funnel.py) still import jev_decide.
jev_decide = decide


def jev_answer_summary(result: dict) -> dict:
    """Flatten a successful decide() result into a compact per-question summary.

    For choice: winning category + probabilities. For score: score + probabilities.
    For noul: noul probability + explanation. "_meta" carries which model answered.
    """
    if not result.get("ok"):
        return {"error": result.get("error")}
    out: dict[str, Any] = {}
    for name, ans in result["answers"].items():
        t = ans.get("type")
        if t == "choice":
            out[name] = {
                "choice": ans.get("choice"),
                "confidence": ans.get("confidence"),
                "probabilities": ans.get("probabilities"),
            }
        elif t == "score":
            out[name] = {
                "score": ans.get("score"),
                "confidence": ans.get("confidence"),
                "probabilities": ans.get("probabilities"),
                # run_funnel renders entry.get("explanation") into its downgrade reason;
                # score answers carry no text, so surface the scale label for the score.
                "explanation": _legend_label(ans),
            }
        elif t == "noul":
            out[name] = {
                "noul": ans.get("noul"),
                "explanation": ans.get("explanation"),
            }
        else:
            out[name] = ans
    out["_meta"] = {"model": result.get("model_used"), "provider": result.get("provider"),
                    "levels": len(_criteria_levels(result))}
    return out


def _legend_label(ans: dict) -> str:
    """Human label of the score's position on the scale (from the answer's legend)."""
    legend = ans.get("legend")
    score = ans.get("score")
    if not isinstance(legend, dict) or score is None:
        return ""
    return legend.get(str(int(round(score))), "") or ""


def _criteria_levels(result: dict) -> list:
    """Legend of the score scale actually used, so callers can sanity-check floors."""
    for ans in result.get("answers", {}).values():
        legend = ans.get("legend")
        if isinstance(legend, dict):
            return [legend[k] for k in sorted(legend, key=lambda x: int(x))]
    return []


def list_decision_models(timeout_s: float = 20.0) -> dict:
    """GET /v1/decisions/models — which decision models are currently available."""
    if not _KEY:
        return {"ok": False, "error": "openllm key missing in secrets.json"}
    url = _decisions_endpoint().replace("/v1/decisions", "/v1/decisions/models")
    try:
        resp = httpx.get(url, headers={"Authorization": f"Bearer {_KEY}"}, timeout=timeout_s)
        resp.raise_for_status()
        data = resp.json().get("data", [])
        return {"ok": True,
                "models": [{"id": m.get("id"), "provider": m.get("provider"),
                            "name": m.get("name"), "available": m.get("available")}
                           for m in data]}
    except (httpx.HTTPError, ValueError) as e:
        return {"ok": False, "error": str(e)}


