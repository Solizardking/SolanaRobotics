"""Meta Mesh for the Brain — FastAPI backend for the Solana robot harness.

This is the Render backend described in ``docs/solana_robot_harness.md``. It
is a *non-executing* harness: it reads live Solana chain state, Helius DAS
metadata, Birdeye/DexScreener prices, and OpenAI-compatible model routes
(GitLawb OpenGateway, OpenRouter, xAI), then emits deterministic,
approval-gated proposals. It holds no private keys, never signs, and never
submits transactions. Wallet signing routes deliberately refuse in this
public demo deployment.

Only the Python standard library plus FastAPI/uvicorn/pydantic (see
``requirements-api.txt``) are used; all outbound HTTP goes through urllib.
"""

from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# --------------------------------------------------------------------------
# Constants and configuration
# --------------------------------------------------------------------------

PACKAGE_DIR = Path(__file__).resolve().parent
BRAIN_DIR = PACKAGE_DIR.parent

API_NAME = os.getenv("META_MESH_API_NAME", "Meta Mesh for the Brain")
SERVICE_NAME = "solana-robot-harness"
CLAWD_MINT = "8cHzQHUS2s2h8TzCmfqPKYiM4dSt4roa3n7MyRLApump"
WSOL_MINT = "So11111111111111111111111111111111111111112"
SOLANA_CLUSTER = os.getenv("SOLANA_CLUSTER", "mainnet")
PUBLIC_RPC_URL = "https://api.mainnet-beta.solana.com"

SAFETY_BOUNDARY = (
    "Meta Mesh for the Brain is a non-executing harness. It holds no private "
    "keys, signs no transactions, submits no transactions, and executes no "
    "trades autonomously. Every buy/sell/burn output is a proposal with "
    "approval_required=true, intended for a human operator and an external "
    "wallet. Phoenix perps plans default to paper mode; live modes require "
    "explicit operator confirmation flags. Missing provider data lowers "
    "confidence and is reported as missing evidence rather than invented."
)

HANDOFF_VERIFICATION_FIELDS = [
    "route or venue",
    "price impact",
    "slippage",
    "minimum received or maximum spent",
    "fees",
    "timestamp",
    "expiry",
]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


# --------------------------------------------------------------------------
# Provider configuration (booleans only — key values never leave this module)
# --------------------------------------------------------------------------


def rpc_source() -> tuple[str, str]:
    """Return (url, source_name) for the standard Solana RPC endpoint."""
    if env("RPC_URL"):
        return env("RPC_URL"), "RPC_URL"
    if env("SOLANA_RPC_URL"):
        return env("SOLANA_RPC_URL"), "SOLANA_RPC_URL"
    if env("HELIUS_RPC_URL"):
        return env("HELIUS_RPC_URL"), "HELIUS_RPC_URL"
    return PUBLIC_RPC_URL, "public_mainnet_beta"


def rpc_url() -> str:
    return rpc_source()[0]


def helius_rpc_url() -> str | None:
    if env("HELIUS_RPC_URL"):
        return env("HELIUS_RPC_URL")
    key = env("HELIUS_API_KEY")
    if not key:
        return None
    host = "devnet.helius-rpc.com" if SOLANA_CLUSTER == "devnet" else "mainnet.helius-rpc.com"
    return f"https://{host}/?api-key={key}"


def opengateway_key() -> str:
    return env("OPENGATEWAY_KEY") or env("GITLAWB")


def provider_config() -> dict[str, bool]:
    """Which providers are configured — booleans only, never key values."""
    gobot_path = env("GOBOT_REPO_PATH")
    return {
        "solana_rpc_custom": bool(env("RPC_URL") or env("SOLANA_RPC_URL")),
        "helius_das": bool(helius_rpc_url()),
        "birdeye": bool(env("BIRDEYE_API_KEY")),
        "massive": bool(env("MASSIVE_API_KEY")),
        "xai": bool(env("XAI_API_KEY")),
        "opengateway": bool(opengateway_key()),
        "openrouter": bool(env("OPENROUTER_API_KEY")),
        "gobot": bool(gobot_path and Path(gobot_path).is_dir()),
        "phoenix_vulcan_planning": True,
        "plasma_context": True,
    }


# --------------------------------------------------------------------------
# Minimal HTTP client (urllib only)
# --------------------------------------------------------------------------


def _loads(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return raw.decode("utf-8", errors="replace")[:2000]


def http_request(
    url: str,
    *,
    payload: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> tuple[int, Any]:
    """Return (http_status, parsed_body). HTTP errors are returned, not raised.

    A status of 0 means the request never completed (DNS/TLS/timeout); the
    body then carries an ``error`` string. Secret-bearing URLs are never
    included in returned bodies.
    """
    hdrs = {"User-Agent": "solana-robot-harness/0.1", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
        method = "POST"
    # GETs are idempotent: one retry on a transport failure (status 0),
    # because sandbox/proxy egress intermittently truncates responses.
    attempts = 2 if method == "GET" else 1
    last: tuple[int, Any] = (0, {"error": "request not attempted"})
    for _ in range(attempts):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, _loads(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read() if exc.fp is not None else b""
            except Exception:
                raw = b""
            return exc.code, _loads(raw)
        except (urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            # HTTPException covers IncompleteRead/RemoteDisconnected from
            # truncating proxies: a failed read is data, not a crash.
            last = (0, {"error": f"request failed: {exc.__class__.__name__}: {exc}"})
    return last


class RpcError(RuntimeError):
    pass


_RPC_STATE: dict[str, Any] = {"working_url": None, "working_source": None}


def rpc_candidates() -> list[tuple[str, str]]:
    """Configured RPC endpoints in documented precedence order.

    The docs name RPC_URL, else SOLANA_RPC_URL, else HELIUS_RPC_URL, else the
    public endpoint. An endpoint that cannot answer (TLS failure, 429, ...)
    is treated as absent and the next one is tried; the endpoint that
    actually answered is memoized and reported as the sample source.
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name in ("RPC_URL", "SOLANA_RPC_URL", "HELIUS_RPC_URL"):
        url = env(name)
        if url and url not in seen:
            out.append((url, name))
            seen.add(url)
    if PUBLIC_RPC_URL not in seen:
        out.append((PUBLIC_RPC_URL, "public_mainnet_beta"))
    return out


def _rpc_once(url: str, method: str, params: list[Any] | None,
              timeout: float) -> Any:
    status, body = http_request(
        url,
        payload={"jsonrpc": "2.0", "id": 1, "method": method,
                 "params": params or []},
        timeout=timeout,
    )
    if status == 200 and isinstance(body, dict) and "result" in body:
        return body["result"]
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        raise RpcError(f"{method}: {body['error'].get('message', 'rpc error')}")
    raise RpcError(f"{method}: http {status}")


def solana_rpc(method: str, params: list[Any] | None = None, *, url: str | None = None,
               timeout: float = 20.0) -> Any:
    if url is not None:
        return _rpc_once(url, method, params, timeout)
    candidates = rpc_candidates()
    working = _RPC_STATE.get("working_url")
    if working:
        candidates.sort(key=lambda c: 0 if c[0] == working else 1)
    last_error = "no rpc candidates configured"
    for cand_url, source_name in candidates:
        try:
            result = _rpc_once(cand_url, method, params, timeout)
        except Exception as exc:
            last_error = f"{exc} (via {source_name})"
            continue
        _RPC_STATE["working_url"] = cand_url
        _RPC_STATE["working_source"] = source_name
        return result
    _RPC_STATE["working_url"] = None
    _RPC_STATE["working_source"] = None
    raise RpcError(last_error)


# --------------------------------------------------------------------------
# Live chain sample
# --------------------------------------------------------------------------


def chain_sample() -> dict[str, Any]:
    """Sample live Solana chain state. Partial data is reported as-is; when
    the RPC is unreachable the sample is marked unavailable — never faked."""
    sample: dict[str, Any] = {
        "status": "unavailable",
        "source": rpc_source()[1],
        "cluster": SOLANA_CLUSTER,
        "slot": None,
        "block_height": None,
        "epoch_info": None,
        "tps": None,
        "version": None,
        "health": None,
        "sampled_at": utcnow(),
    }

    def attempt(method: str, params: list[Any] | None = None) -> Any:
        try:
            return solana_rpc(method, params, timeout=12)
        except Exception:
            return None

    slot = attempt("getSlot")
    if slot is None:
        sample["error"] = "solana rpc unreachable"
        return sample
    sample["slot"] = slot
    if _RPC_STATE.get("working_source"):
        sample["source"] = _RPC_STATE["working_source"]
    sample["block_height"] = attempt("getBlockHeight")
    sample["epoch_info"] = attempt("getEpochInfo")
    sample["version"] = attempt("getVersion")
    sample["health"] = attempt("getHealth")
    samples = attempt("getRecentPerformanceSamples", [5])
    if isinstance(samples, list) and samples:
        total_tx = sum(int(s.get("numTransactions", 0)) for s in samples)
        total_secs = sum(int(s.get("samplePeriodSecs", 0)) for s in samples)
        if total_secs > 0:
            sample["tps"] = round(total_tx / total_secs, 2)
    sample["status"] = "ok"
    return sample


# --------------------------------------------------------------------------
# Token evidence: RPC mint account, Helius DAS, price
# --------------------------------------------------------------------------


def rpc_mint_info(mint: str) -> dict[str, Any]:
    try:
        result = solana_rpc(
            "getAccountInfo", [mint, {"encoding": "jsonParsed"}], timeout=12
        )
    except Exception as exc:
        return {"status": "unavailable", "error": str(exc)}
    value = (result or {}).get("value") if isinstance(result, dict) else None
    if not value:
        return {"status": "not_found", "error": "account not found on this cluster"}
    parsed = (((value.get("data") or {}).get("parsed") or {}).get("info") or {})
    return {
        "status": "available",
        "account": {
            "lamports": value.get("lamports"),
            "owner_program": value.get("owner"),
            "executable": value.get("executable"),
            "mint": {
                "supply": parsed.get("supply"),
                "decimals": parsed.get("decimals"),
                "mint_authority": parsed.get("mintAuthority"),
                "freeze_authority": parsed.get("freezeAuthority"),
                "is_initialized": parsed.get("isInitialized"),
            },
        },
    }


def helius_asset(mint: str) -> dict[str, Any]:
    url = helius_rpc_url()
    if not url:
        return {"status": "not_configured"}
    status, body = http_request(
        url,
        payload={"jsonrpc": "2.0", "id": "meta-mesh", "method": "getAsset",
                 "params": {"id": mint}},
        timeout=15,
    )
    if status == 200 and isinstance(body, dict) and isinstance(body.get("result"), dict):
        asset = body["result"]
        token_info = asset.get("token_info") or {}
        metadata = ((asset.get("content") or {}).get("metadata") or {})
        return {
            "status": "available",
            "asset": {
                "id": asset.get("id"),
                "interface": asset.get("interface"),
                "burnt": asset.get("burnt"),
                "mutable": asset.get("mutable"),
                "name": metadata.get("name"),
                "symbol": metadata.get("symbol"),
                "token_info": {
                    "symbol": token_info.get("symbol"),
                    "decimals": token_info.get("decimals"),
                    "supply": token_info.get("supply"),
                    "price_info": token_info.get("price_info"),
                },
            },
        }
    err = body.get("error") if isinstance(body, dict) else None
    return {"status": "error", "error": str(err or f"http {status}")[:300]}


def dexscreener_price(mint: str) -> dict[str, Any] | None:
    status, body = http_request(
        f"https://api.dexscreener.com/latest/dex/tokens/{mint}", timeout=15
    )
    if status != 200 or not isinstance(body, dict):
        return None
    pairs = [p for p in (body.get("pairs") or []) if p.get("chainId") == "solana"]
    if not pairs:
        return None
    best = max(pairs, key=lambda p: ((p.get("liquidity") or {}).get("usd") or 0))
    try:
        price = float(best.get("priceUsd"))
    except (TypeError, ValueError):
        return None
    return {
        "price_usd": price,
        "source": "dexscreener",
        "dex": best.get("dexId"),
        "pair_address": best.get("pairAddress"),
        "liquidity_usd": (best.get("liquidity") or {}).get("usd"),
        "volume_24h_usd": (best.get("volume") or {}).get("h24"),
        "fdv_usd": best.get("fdv"),
    }


def token_price(mint: str) -> dict[str, Any]:
    """Birdeye when configured, DexScreener public API as fallback.

    Returns a status dict; ``price_usd`` is only present when a real source
    answered — prices are never invented.
    """
    key = env("BIRDEYE_API_KEY")
    birdeye_error: str | None = None
    if key:
        status, body = http_request(
            f"https://public-api.birdeye.so/defi/price?address={mint}",
            headers={"X-API-KEY": key, "x-chain": "solana"},
            timeout=15,
        )
        data = body.get("data") if isinstance(body, dict) else None
        if status == 200 and isinstance(data, dict) and data.get("value") is not None:
            return {
                "status": "available",
                "price_usd": data.get("value"),
                "source": "birdeye",
                "liquidity_usd": data.get("liquidity"),
                "updated_at": data.get("updateHumanTime"),
            }
        birdeye_error = f"birdeye http {status}"
    fallback = dexscreener_price(mint)
    if fallback:
        out = {"status": "available", **fallback}
        if birdeye_error:
            out["birdeye_error"] = birdeye_error
        return out
    return {
        "status": "unavailable",
        "source": None,
        "price_usd": None,
        "error": birdeye_error or "no price source answered",
    }


# --------------------------------------------------------------------------
# OpenAI-compatible model routes (OpenGateway, OpenRouter, xAI)
# --------------------------------------------------------------------------


def classify_model_error(status: int, body: Any) -> str:
    text = json.dumps(body)[:500].lower() if body is not None else ""
    if status == 402 or "insufficient" in text or "credit" in text:
        return "insufficient_credits"
    if status in (401, 403):
        return "auth_error"
    if status == 429:
        return "rate_limited"
    return "error"


def openai_chat(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    extra: dict[str, Any] | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """One chat-completions call. Failures are data, never exceptions."""
    payload: dict[str, Any] = {"model": model, "messages": messages}
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if extra:
        payload.update(extra)
    status, body = http_request(
        base_url.rstrip("/") + "/chat/completions",
        payload=payload,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=timeout,
    )
    if status == 200 and isinstance(body, dict):
        choices = body.get("choices") or []
        content = None
        if choices:
            content = ((choices[0].get("message") or {}).get("content"))
        return {
            "status": "ok",
            "http_status": status,
            "model": body.get("model") or model,
            "content": content,
            "text": content,
            "usage": body.get("usage"),
        }
    err = body.get("error") if isinstance(body, dict) else body
    return {
        "status": classify_model_error(status, body),
        "http_status": status,
        "model": model,
        "content": None,
        "text": None,
        "error": str(err)[:500],
    }


def build_messages(payload: dict[str, Any]) -> list[dict[str, str]] | None:
    messages = payload.get("messages")
    if isinstance(messages, list) and messages:
        out = []
        for m in messages:
            if isinstance(m, dict) and m.get("content") is not None:
                out.append({"role": str(m.get("role", "user")),
                            "content": str(m["content"])})
        if out:
            return out
    prompt = payload.get("prompt") or payload.get("text") or ""
    if str(prompt).strip():
        return [{"role": "user", "content": str(prompt)}]
    return None


def chat_route(payload: dict[str, Any], provider: str) -> dict[str, Any]:
    """Shared implementation for the OpenRouter / OpenGateway chat routes."""
    if provider == "openrouter":
        key = env("OPENROUTER_API_KEY")
        base = env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
        model = payload.get("model") or env(
            "OPENROUTER_MODEL", "poolside/laguna-xs-2.1:free")
        key_env = "OPENROUTER_API_KEY"
    else:
        key = opengateway_key()
        base = env("OPENGATEWAY_BASE_URL", "https://opengateway.gitlawb.com/v1")
        model = payload.get("model") or env("OPENGATEWAY_MODEL", "mimo-v2.5-pro")
        key_env = "OPENGATEWAY_KEY (or GITLAWB)"
    if not key:
        return {
            "ok": False,
            "status": "unconfigured",
            "provider": provider,
            "error": f"{key_env} is not configured on the server; "
                     "the model route is unavailable.",
            "content": None,
            "text": None,
        }
    messages = build_messages(payload)
    if messages is None:
        return {
            "ok": False,
            "status": "invalid_request",
            "provider": provider,
            "error": "provide 'prompt' or a non-empty 'messages' list.",
            "content": None,
            "text": None,
        }
    extra: dict[str, Any] = {}
    if provider == "opengateway" and isinstance(payload.get("route"), dict):
        extra["route"] = payload["route"]
    result = openai_chat(
        base, key, str(model), messages,
        temperature=payload.get("temperature"),
        max_tokens=payload.get("max_tokens"),
        extra=extra or None,
    )
    return {"ok": result["status"] == "ok", "provider": provider, **result}


def opengateway_live_check() -> dict[str, Any]:
    """Tiny live probe so preflight can distinguish a configured key from
    live auth/credit failures. Only runs when a key is configured."""
    if not opengateway_key():
        return {"attempted": False, "status": "unconfigured",
                "detail": "OPENGATEWAY_KEY/GITLAWB is not configured."}
    result = chat_route(
        {"prompt": "ping", "max_tokens": 4,
         "model": env("OPENGATEWAY_MODEL", "mimo-v2.5-pro")},
        "opengateway",
    )
    if result.get("status") == "ok":
        detail = "OpenGateway answered the probe call."
    elif result.get("status") == "insufficient_credits":
        detail = "Key is configured but GitLawb credits need to be topped up."
    else:
        detail = f"probe failed: {result.get('status')} {result.get('error', '')}"[:300]
    return {"attempted": True, "status": result.get("status"),
            "http_status": result.get("http_status"), "detail": detail}


# --------------------------------------------------------------------------
# Preflight
# --------------------------------------------------------------------------

ASSET_CHECKS: dict[str, str] = {
    "readme": "README.md",
    "harness_docs": "docs/solana_robot_harness.md",
    "console_index": "docs/index.html",
    "demo_site_index": "demo_site/index.html",
    "fund_page": "demo_site/fund.html",
    "brain2qwerty_v1": "brain2qwerty_v1",
    "brain2qwerty_v2": "brain2qwerty_v2",
    "solana_studies": "studies/solana.py",
    "rig_onchain_kit": "rig-onchain-kit-main",
    "solana_keychain": "solana-keychain",
    "env_example": ".env.example",
    "render_blueprint": "render.yaml",
    "requirements_api": "requirements-api.txt",
}


def build_preflight(*, live_opengateway_check: bool = False,
                    live_rpc_check: bool = False) -> dict[str, Any]:
    assets = {name: (BRAIN_DIR / rel).exists() for name, rel in ASSET_CHECKS.items()}
    providers = provider_config()
    key_providers = {
        "helius_das": "HELIUS_API_KEY or HELIUS_RPC_URL",
        "birdeye": "BIRDEYE_API_KEY",
        "massive": "MASSIVE_API_KEY",
        "xai": "XAI_API_KEY",
        "opengateway": "OPENGATEWAY_KEY or GITLAWB",
        "openrouter": "OPENROUTER_API_KEY",
    }
    missing = [key_providers[k] for k, label in key_providers.items()
               if not providers.get(k)]
    recommendations: list[str] = []
    if not providers["solana_rpc_custom"]:
        recommendations.append(
            "Set RPC_URL or SOLANA_RPC_URL for a dedicated Solana RPC "
            "endpoint; the public mainnet-beta endpoint is the fallback.")
    for label in missing:
        recommendations.append(f"Set {label} to enable that evidence source.")
    if not assets["solana_studies"]:
        recommendations.append(
            "studies/solana.py is absent from this checkout; Solana study "
            "metadata is served as static research context instead.")
    out: dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "service": API_NAME,
        "package": SERVICE_NAME,
        "generated_at": utcnow(),
        "cluster": SOLANA_CLUSTER,
        "assets": assets,
        "providers": providers,
        "rpc_source": rpc_source()[1],
        "missing_credentials": missing,
        "recommendations": recommendations,
        "execution": {
            "holds_private_keys": False,
            "signs_transactions": False,
            "submits_transactions": False,
            "autonomous_execution": False,
            "max_trade_usd": 0.0,
        },
        "safety_boundary": SAFETY_BOUNDARY,
    }
    if live_opengateway_check:
        out["opengateway_live_check"] = opengateway_live_check()
    if live_rpc_check:
        out["live_rpc_check"] = chain_sample()
    return out


# --------------------------------------------------------------------------
# Static research context metadata
# --------------------------------------------------------------------------

RESEARCH_CONTEXT: dict[str, Any] = {
    "service": "Meta Mesh research context",
    "note": (
        "Static metadata describing the neuroscience side of the mesh. "
        "Brain2Qwerty output is treated as decoded text input to the "
        "harness — not mind reading — and carries no execution authority."
    ),
    "brain2qwerty_v1": {
        "name": "Brain2Qwerty v1",
        "kind": "keystroke-level decoder",
        "description": (
            "Decodes typed keystrokes from non-invasive brain recordings "
            "(EEG/MEG) with a convolutional + transformer architecture."
        ),
        "package": "brain2qwerty_v1/",
        "dataset": "SpanishBCBL",
        "status": "preserved research package",
    },
    "brain2qwerty_v2": {
        "name": "Brain2Qwerty v2",
        "kind": "sentence-level decoder",
        "description": (
            "Decodes full natural sentences from non-invasive brain "
            "recordings using CTC segmentation, contrastive learning, and "
            "LLM rescoring."
        ),
        "package": "brain2qwerty_v2/",
        "dataset": "SpanishBCBL (v2 data under embargo until journal publication)",
        "status": "preserved research package",
    },
    "spanishbcbl": {
        "name": "SpanishBCBL",
        "kind": "dataset / study",
        "description": (
            "Spanish sentence-typing brain-recording dataset collected by "
            "BCBL (Basque Center on Cognition, Brain and Language); the "
            "training/evaluation corpus for Brain2Qwerty v1 and v2."
        ),
        "url": "https://huggingface.co/datasets/bcbl190626/SpanishBCBL",
        "loader": "studies/spanishbcbl.py registers the study and loaders",
    },
    "englishbcbl": {
        "name": "EnglishBCBL",
        "kind": "dataset / study context",
        "description": (
            "English-language companion study context to SpanishBCBL in the "
            "BCBL decoding programme; referenced as research context for "
            "cross-language decoder evaluation."
        ),
        "status": "research context metadata only",
    },
    "tribe_v2": {
        "name": "TRIBE v2",
        "kind": "brain-encoding research context",
        "description": (
            "Research context on brain-activity encoding models included "
            "for the brain side of the mesh; metadata only, no model is "
            "served by this harness."
        ),
        "status": "research context metadata only",
    },
    "decomeg": {
        "name": "DECOMEG",
        "kind": "MEG decoding research context",
        "description": (
            "Decoding-from-MEG research context paired with the SpanishBCBL "
            "programme; metadata only, no decoder is executed by this API."
        ),
        "status": "research context metadata only",
    },
    "publications": [
        "https://www.nature.com/articles/s41593-026-02303-2",
        "https://facebookresearch.github.io/brain2qwerty/assets/brain2qwerty_v2.pdf",
    ],
}


# --------------------------------------------------------------------------
# GOBot read-only discovery profile
# --------------------------------------------------------------------------

GOBOT_SURFACES: dict[str, list[str]] = {
    "ooda": ["ooda"],
    "strategy": ["strategy", "strategies"],
    "risk": ["risk"],
    "solana_connectors": ["solana"],
    "hardware": ["hardware", "sensor"],
    "zk_privacy": ["zk", "privacy", "proof"],
}


def gobot_profile() -> dict[str, Any]:
    raw = env("GOBOT_REPO_PATH")
    if not raw:
        return {
            "available": False,
            "reason": "GOBOT_REPO_PATH is not configured on the server.",
            "read_only": True,
            "executes_commands": False,
        }
    root = Path(raw).expanduser()
    if not root.is_dir():
        return {
            "available": False,
            "reason": "GOBOT_REPO_PATH does not point at an existing directory.",
            "read_only": True,
            "executes_commands": False,
        }
    surfaces: dict[str, list[str]] = {k: [] for k in GOBOT_SURFACES}
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in {".git", "vendor", "node_modules", "target"}]
        for name in filenames:
            scanned += 1
            if scanned > 20000:
                break
            rel = str((Path(dirpath) / name).relative_to(root)).lower()
            for surface, needles in GOBOT_SURFACES.items():
                if any(n in rel for n in needles) and len(surfaces[surface]) < 25:
                    surfaces[surface].append(rel)
        if scanned > 20000:
            break
    return {
        "available": True,
        "repo_path": str(root),
        "files_scanned": scanned,
        "surfaces": surfaces,
        "read_only": True,
        "executes_commands": False,
        "note": ("Read-only file discovery. The harness reads GOBot OODA, "
                 "strategy, risk, Solana connector, hardware, and ZK "
                 "surfaces as evidence context only; it runs no Go commands."),
    }


# --------------------------------------------------------------------------
# Plasma AMM venue profile (read-only context)
# --------------------------------------------------------------------------


def plasma_profile(inspect_rpc: bool = False) -> dict[str, Any]:
    profile: dict[str, Any] = {
        "name": "Plasma",
        "kind": "AMM venue context",
        "chain": "solana-mainnet",
        "role": "sandwich-resistant AMM",
        "program_id": None,
        "program_id_note": (
            "The Plasma mainnet program id is not recorded in the harness "
            "documentation shipped in this repo, so it is reported as null "
            "rather than invented."
        ),
        "execution_boundary": (
            "Read-only venue context. The harness does not build or submit "
            "Plasma swaps."
        ),
        "builds_swaps": False,
        "submits_transactions": False,
    }
    if inspect_rpc:
        sample = chain_sample()
        profile["rpc_inspection"] = {
            "status": sample["status"],
            "slot": sample["slot"],
            "health": sample["health"],
            "source": sample["source"],
        }
    return profile


# --------------------------------------------------------------------------
# Mission ledger (JSONL)
# --------------------------------------------------------------------------


def ledger_path() -> Path:
    raw = env("META_MESH_LEDGER_PATH", "runs/meta-mesh-api-ledger.jsonl")
    path = Path(raw).expanduser()
    return path if path.is_absolute() else BRAIN_DIR / path


def append_ledger(entry: dict[str, Any]) -> Path:
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, default=str) + "\n")
    return path


def read_ledger() -> list[dict[str, Any]]:
    path = ledger_path()
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


# --------------------------------------------------------------------------
# Mission cycle (POST /api/mesh/analyze)
# --------------------------------------------------------------------------


class AnalyzeRequest(BaseModel):
    intent: str | None = None
    prompt: str | None = None
    decoded_text: str | None = None
    voice_transcript: str | None = None
    gui_notes: str | None = None
    token_address: str | None = None
    token_addresses: list[str] = Field(default_factory=list)
    media_urls: list[str] = Field(default_factory=list)
    audio_urls: list[str] = Field(default_factory=list)
    image_urls: list[str] = Field(default_factory=list)
    video_urls: list[str] = Field(default_factory=list)
    gui_urls: list[str] = Field(default_factory=list)
    use_xai: bool = False
    use_opengateway: bool = False
    include_plasma: bool = False
    include_gobot: bool = False
    gobot_notes: str | None = None
    record_to_ledger: bool = False
    cycles: int | None = None
    interval_seconds: float | None = None


def _collect_tokens(req: AnalyzeRequest) -> list[str]:
    out: list[str] = []
    candidates = ([req.token_address] if req.token_address else []) + list(
        req.token_addresses or [])
    for cand in candidates:
        cand = str(cand).strip()
        if cand and cand not in out:
            out.append(cand)
        if len(out) >= 10:
            break
    return out


def _collect_media(req: AnalyzeRequest) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    observations: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    groups = {
        "media": req.media_urls, "audio": req.audio_urls,
        "image": req.image_urls, "video": req.video_urls, "gui": req.gui_urls,
    }
    for kind, urls in groups.items():
        for url in urls or []:
            url = str(url).strip()
            if url.startswith("http://") or url.startswith("https://"):
                observations.append({
                    "kind": kind, "url": url,
                    "status": "recorded_as_observation",
                    "note": "Operator-supplied public URL; enrichment only, "
                            "never authorization.",
                })
            else:
                rejected.append({
                    "kind": kind, "value": url,
                    "reason": "only public http(s) URLs are accepted; "
                              "local file paths are rejected by the API",
                })
    return observations, rejected


def _evidence_prompt(intent: str, mint: str, ev: dict[str, Any]) -> str:
    compact = {
        "rpc": ev["rpc"].get("status"),
        "helius": ev["helius"].get("status"),
        "price": ev["price"],
    }
    return (
        "You are an evidence-only analyst for a non-executing Solana research "
        "harness. Summarize the evidence for token "
        f"{mint} given operator intent: {intent or '(none)'}. "
        f"Evidence status: {json.dumps(compact, default=str)[:800]}. "
        "State what is missing. Never recommend executing a trade; all "
        "outputs require human approval."
    )


def _model_analysis(req: AnalyzeRequest, intent: str,
                    tokens_evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """At most one model call per cycle (per token for OpenGateway, which the
    docs attach to each proposal). Failures become evidence notes."""
    if req.use_opengateway:
        if not opengateway_key():
            return {"provider": "opengateway", "status": "not_configured",
                    "per_token": {}}
        per_token: dict[str, Any] = {}
        for ev in tokens_evidence:
            result = openai_chat(
                env("OPENGATEWAY_BASE_URL", "https://opengateway.gitlawb.com/v1"),
                opengateway_key(),
                env("OPENGATEWAY_MODEL", "mimo-v2.5-pro"),
                [{"role": "user",
                  "content": _evidence_prompt(intent, ev["token_address"], ev)}],
                max_tokens=300, timeout=45,
            )
            per_token[ev["token_address"]] = result
        overall = "ok" if any(r.get("status") == "ok" for r in per_token.values()) \
            else (next(iter(per_token.values())).get("status") if per_token else "skipped")
        return {"provider": "opengateway", "status": overall, "per_token": per_token}
    if req.use_xai:
        if not env("XAI_API_KEY"):
            return {"provider": "xai", "status": "not_configured", "per_token": {}}
        per_token = {}
        for ev in tokens_evidence:
            result = openai_chat(
                "https://api.x.ai/v1", env("XAI_API_KEY"),
                env("XAI_MODEL", "grok-4-latest"),
                [{"role": "user",
                  "content": _evidence_prompt(intent, ev["token_address"], ev)}],
                max_tokens=300, timeout=45,
            )
            per_token[ev["token_address"]] = result
        overall = "ok" if any(r.get("status") == "ok" for r in per_token.values()) \
            else (next(iter(per_token.values())).get("status") if per_token else "skipped")
        return {"provider": "xai", "status": overall, "per_token": per_token}
    if env("OPENROUTER_API_KEY") and intent:
        summary = {
            ev["token_address"]: {
                "rpc": ev["rpc"].get("status"),
                "helius": ev["helius"].get("status"),
                "price_status": ev["price"].get("status"),
                "price_source": ev["price"].get("source"),
            } for ev in tokens_evidence
        }
        result = openai_chat(
            env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
            env("OPENROUTER_API_KEY"),
            env("OPENROUTER_MODEL", "poolside/laguna-xs-2.1:free"),
            [{"role": "user", "content": (
                "You are an evidence-only analyst for a non-executing Solana "
                f"research harness. Operator intent: {intent}. Token evidence "
                f"status: {json.dumps(summary, default=str)[:1200]}. Summarize "
                "what the evidence supports and what is missing. Never "
                "recommend executing a trade; all outputs require approval.")}],
            max_tokens=300, timeout=45,
        )
        return {"provider": "openrouter", "status": result.get("status"),
                "result": result}
    return {"provider": None, "status": "not_requested", "per_token": {}}


def _token_confidence(ev: dict[str, Any], chain_ok: bool) -> float:
    conf = 0.10
    if chain_ok:
        conf += 0.15
    if ev["rpc"].get("status") == "available":
        conf += 0.20
    if ev["helius"].get("status") == "available":
        conf += 0.20
    if ev["price"].get("status") == "available":
        conf += 0.15
    return round(min(conf, 0.95), 2)


def run_mission_cycle(req: AnalyzeRequest) -> dict[str, Any]:
    cycle_id = uuid.uuid4().hex[:12]
    intent = next(
        (v.strip() for v in [req.intent, req.prompt, req.decoded_text,
                             req.voice_transcript] if v and v.strip()),
        "",
    )
    tokens = _collect_tokens(req)
    observations, rejected_media = _collect_media(req)
    chain = chain_sample()
    chain_ok = chain.get("status") == "ok"

    tokens_evidence: list[dict[str, Any]] = []
    for mint in tokens:
        tokens_evidence.append({
            "token_address": mint,
            "rpc": rpc_mint_info(mint),
            "helius": helius_asset(mint),
            "price": token_price(mint),
        })

    model = _model_analysis(req, intent, tokens_evidence)
    per_token_model: dict[str, Any] = model.get("per_token") or {}

    missing: list[str] = []
    if not chain_ok:
        missing.append("chain: solana rpc sample unavailable")
    if not intent:
        missing.append("intent: no intent, prompt, decoded text, or voice "
                       "transcript was provided")
    if not tokens:
        missing.append("tokens: no token mint was provided to ground the mission")

    proposals: list[dict[str, Any]] = []
    handoffs: list[dict[str, Any]] = []
    matrix: list[dict[str, Any]] = []
    ranked: list[dict[str, Any]] = []
    lower_intent = intent.lower()
    if "burn" in lower_intent:
        action = "burn_proposal"
    elif "sell" in lower_intent:
        action = "sell_proposal"
    elif "buy" in lower_intent:
        action = "buy_proposal"
    else:
        action = "review_proposal"

    for idx, ev in enumerate(tokens_evidence):
        mint = ev["token_address"]
        conf = _token_confidence(ev, chain_ok)
        if model.get("status") == "ok":
            conf = round(min(conf + 0.05, 0.95), 2)
        token_missing: list[str] = []
        if ev["rpc"].get("status") != "available":
            token_missing.append(f"rpc mint account unavailable for {mint}")
        if ev["helius"].get("status") == "not_configured":
            token_missing.append("helius DAS not configured on the server")
        elif ev["helius"].get("status") != "available":
            token_missing.append(f"helius DAS lookup failed for {mint}")
        if ev["price"].get("status") != "available":
            token_missing.append(f"no live price source answered for {mint}")
        missing.extend(token_missing)

        proposal_evidence: dict[str, Any] = {
            "rpc_status": ev["rpc"].get("status"),
            "helius_status": ev["helius"].get("status"),
            "price_status": ev["price"].get("status"),
            "price_source": ev["price"].get("source"),
        }
        if model.get("provider") == "opengateway":
            proposal_evidence["opengateway_response"] = per_token_model.get(
                mint, {"status": model.get("status")})
        elif model.get("provider") == "xai":
            proposal_evidence["xai_response"] = per_token_model.get(
                mint, {"status": model.get("status")})
        proposals.append({
            "proposal_id": f"prop_{cycle_id}_{idx}",
            "token_address": mint,
            "action": action,
            "approval_required": True,
            "confidence": conf,
            "chain_slot": chain.get("slot"),
            "market_snapshot": ev["price"] if ev["price"].get("status") == "available" else None,
            "risk_summary": (
                "Evidence-only proposal. No quote, route, or transaction has "
                "been built; amounts are intentionally absent until an "
                "operator verifies the handoff fields externally."
            ),
            "evidence": proposal_evidence,
            "transaction": None,
            "signature": None,
            "execution_boundary": (
                "Approval required. The harness holds no keys and signs or "
                "submits nothing; execution, if approved, happens in an "
                "external wallet."
            ),
        })
        handoffs.append({
            "token_address": mint,
            "proposal_id": f"prop_{cycle_id}_{idx}",
            "approval_required": True,
            "contains_transaction": False,
            "contains_key_material": False,
            "contains_submit_instruction": False,
            "external_verification_fields": HANDOFF_VERIFICATION_FIELDS,
            "evidence_summary": proposal_evidence,
            "note": ("Review packet for an external quote, paper order, or "
                     "wallet review. Verify every listed field outside the "
                     "harness before any action."),
        })
        price_row = ev["price"]
        if price_row.get("status") == "available":
            birdeye_status = ("available (birdeye)" if price_row.get("source") == "birdeye"
                              else "available (dexscreener fallback)")
        else:
            birdeye_status = ("not_configured" if not env("BIRDEYE_API_KEY")
                              else "unavailable")
        if req.use_xai:
            xai_status = str((per_token_model.get(mint) or {}).get(
                "status", model.get("status")))
        elif model.get("provider") == "openrouter":
            xai_status = f"model analysis via openrouter: {model.get('status')}"
        else:
            xai_status = "not_requested"
        matrix.append({
            "token_address": mint,
            "rpc": ev["rpc"].get("status"),
            "helius": ev["helius"].get("status"),
            "birdeye": birdeye_status,
            "xai": xai_status,
            "media": f"present ({len(observations)})" if observations else "none",
            "phoenix": "not_requested",
            "plasma": "included" if req.include_plasma else "not_requested",
            "gobot": ("included" if req.include_gobot else "not_requested"),
            "missing_critical_evidence": token_missing,
        })
        ranked.append({"token_address": mint, "confidence": conf,
                       "action": action, "approval_required": True})
    ranked.sort(key=lambda r: r["confidence"], reverse=True)
    for i, row in enumerate(ranked):
        row["rank"] = i + 1

    if tokens_evidence:
        confidence = max(p["confidence"] for p in proposals)
    else:
        confidence = round(0.10 + (0.15 if chain_ok else 0.0)
                           + (0.05 if intent else 0.0), 2)
    if not tokens:
        safest = ("Provide a token mint so the mission can be grounded in "
                  "on-chain evidence before any proposal is drafted.")
    elif missing:
        safest = ("Collect the missing evidence listed here, then re-run the "
                  "cycle before routing anything to an operator.")
    else:
        safest = ("Route the proposal(s) to a human operator for external "
                  "verification using the operator_handoff packet; the "
                  "harness will not sign or submit anything.")

    cycle: dict[str, Any] = {
        "kind": "meta_mesh_mission_cycle",
        "cycle_id": cycle_id,
        "service": API_NAME,
        "generated_at": utcnow(),
        "inputs": {
            "intent": intent or None,
            "decoded_text": req.decoded_text,
            "voice_transcript": req.voice_transcript,
            "gui_notes": req.gui_notes,
            "token_addresses": tokens,
            "use_xai": req.use_xai,
            "use_opengateway": req.use_opengateway,
            "include_plasma": req.include_plasma,
            "include_gobot": req.include_gobot,
        },
        "observations": observations,
        "rejected_media": rejected_media,
        "chain": chain,
        "tokens": tokens_evidence,
        "model_analysis": {k: v for k, v in model.items() if k != "per_token"}
        if model.get("provider") != "openrouter" else model,
        "proposals": proposals,
        "watchlist_response": ranked,
        "evidence_matrix": matrix,
        "operator_handoff": handoffs,
        "optimal_response": {
            "summary": (
                f"Mission cycle {cycle_id}: sampled the live chain, gathered "
                f"evidence for {len(tokens)} token(s), and drafted "
                f"{len(proposals)} approval-gated proposal(s). No execution "
                "of any kind was performed."
            ),
            "confidence": confidence,
            "missing_evidence": missing,
            "safest_next_action": safest,
            "approval_required": True,
            "execution_boundary": SAFETY_BOUNDARY,
            "operator_next_steps": [
                "Review the evidence_matrix for missing or degraded sources.",
                "Verify the operator_handoff fields externally before any "
                "wallet action.",
                "Approve or reject each proposal explicitly; nothing runs "
                "automatically.",
            ],
        },
        "safety_boundary": SAFETY_BOUNDARY,
    }
    automation: dict[str, Any] = {}
    if req.include_plasma:
        automation["plasma"] = plasma_profile()
    if req.include_gobot:
        automation["gobot_runtime"] = gobot_profile()
        if req.gobot_notes:
            automation["gobot_notes"] = req.gobot_notes
    if automation:
        cycle["automation_context"] = automation
    if req.record_to_ledger:
        path = append_ledger(cycle)
        cycle["recorded_to_ledger"] = True
        cycle["ledger_path"] = str(path)
    return cycle


# --------------------------------------------------------------------------
# Phoenix/Vulcan perps plan (planning artifact only — never executes)
# --------------------------------------------------------------------------


class PerpsPlanRequest(BaseModel):
    strategy: str = "twap"
    symbol: str = "SOL"
    side: str = "buy"
    notional_usdc: float | None = None
    slices: int = 5
    interval_seconds: int = 60
    mode: str = "paper"
    center_on_mark: bool = False
    width_pct: float | None = None
    levels_per_side: int | None = None
    tokens_per_level: float | None = None


MODE_LABELS = {
    "paper": "Paper (live prices, no wallet or chain activity)",
    "dry-run": "Dry run (plan only, no submission)",
    "confirm-each": "Live — operator confirms each step",
    "auto-execute": "Live — auto-execute under guardrails",
}


def build_perps_plan(req: PerpsPlanRequest) -> dict[str, Any]:
    vulcan = env("VULCAN_BIN", "vulcan")
    mode = (req.mode or "paper").lower()
    live = mode in ("confirm-each", "auto-execute")
    required_flags: list[str] = []
    if live:
        required_flags = ["--allow-live", "--operator-confirmed"]
        if mode == "auto-execute":
            required_flags.append("--allow-auto-execute")
    commands: list[str] = [
        f"{vulcan} perps ticker --symbol {req.symbol}",
        f"{vulcan} perps book --symbol {req.symbol}",
    ]
    plan: dict[str, Any] = {
        "strategy": req.strategy,
        "symbol": req.symbol,
        "side": req.side,
        "mode": mode,
        "mode_label": MODE_LABELS.get(mode, mode),
        "executes": False,
        "autonomous_execution": False,
        "signs_transaction": False,
        "submits_transaction": False,
        "requires_human_approval": live,
        "approval_gate": {
            "required_operator_flags": required_flags,
            "note": ("Live modes stay unexecuted in this API response; an "
                     "operator must run the plan through the gated CLI with "
                     "these flags." if live else
                     "Paper/dry-run plan; no confirmation flags required "
                     "because nothing executes."),
        },
        "safety_boundary": SAFETY_BOUNDARY,
        "rpc_url_env": "RPC_URL is passed to generated commands when set"
        if env("RPC_URL") else "RPC_URL is not set",
    }
    if req.strategy == "grid":
        grid = {
            "center_on_mark": req.center_on_mark,
            "width_pct": req.width_pct,
            "levels_per_side": req.levels_per_side,
            "tokens_per_level": req.tokens_per_level,
        }
        plan["grid"] = grid
        commands.append(
            f"{vulcan} perps grid --symbol {req.symbol} --side {req.side} "
            f"--width-pct {req.width_pct} "
            f"--levels-per-side {req.levels_per_side} "
            f"--tokens-per-level {req.tokens_per_level} --mode {mode}")
    else:
        slices = max(1, int(req.slices or 5))
        per_slice = (round(req.notional_usdc / slices, 4)
                     if req.notional_usdc else None)
        plan["twap"] = {
            "notional_usdc": req.notional_usdc,
            "slices": slices,
            "interval_seconds": req.interval_seconds,
            "per_slice_usdc": per_slice,
        }
        commands.append(
            f"{vulcan} perps twap --symbol {req.symbol} --side {req.side} "
            f"--notional-usdc {per_slice} --slices {slices} "
            f"--interval-seconds {req.interval_seconds} --mode {mode}")
    mark = token_price(WSOL_MINT) if req.symbol.upper() == "SOL" else {
        "status": "unavailable", "price_usd": None}
    plan["mark_price"] = mark.get("price_usd")
    plan["mark_price_source"] = mark.get("source")
    plan["technical_analysis"] = {
        "status": "not_computed",
        "note": "The plan endpoint drafts commands only; indicators are "
                "computed by the operator tooling, not this harness.",
    }
    plan["commands"] = commands
    plan["steps"] = [{"index": i + 1, "command": c, "executes": False}
                     for i, c in enumerate(commands)]
    return {"ok": True, "kind": "phoenix_vulcan_perps_plan", "plan": plan}


# --------------------------------------------------------------------------
# $CLAWD token / wallet reads and the terminal agent blueprint
# --------------------------------------------------------------------------


def clawd_stats() -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "mint": CLAWD_MINT,
        "cluster": SOLANA_CLUSTER,
        "generated_at": utcnow(),
    }
    try:
        supply = solana_rpc("getTokenSupply", [CLAWD_MINT], timeout=15)
        value = supply.get("value") if isinstance(supply, dict) else None
        if value:
            out["supply"] = {
                "amount": value.get("amount"),
                "decimals": value.get("decimals"),
                "ui_amount": value.get("uiAmount"),
                "ui_amount_string": value.get("uiAmountString"),
            }
            out["decimals"] = value.get("decimals")
            out["ok"] = True
    except Exception as exc:
        out["supply_error"] = str(exc)
    try:
        largest = solana_rpc(
            "getTokenLargestAccounts", [CLAWD_MINT], timeout=15)
        accounts = (largest or {}).get("value") if isinstance(largest, dict) else None
        if isinstance(accounts, list):
            out["largest_accounts"] = [
                {"address": a.get("address"), "amount": a.get("amount"),
                 "ui_amount": a.get("uiAmount"),
                 "ui_amount_string": a.get("uiAmountString")}
                for a in accounts[:10]
            ]
    except Exception as exc:
        out["largest_accounts_error"] = str(exc)
    price = token_price(CLAWD_MINT)
    out["price"] = {
        "value": price.get("price_usd"),
        "source": price.get("source"),
        "status": price.get("status"),
        "liquidity_usd": price.get("liquidity_usd"),
    }
    out["price_usd"] = price.get("price_usd")
    return out


def clawd_wallet_summary(wallet_address: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "wallet_address": wallet_address,
        "mint": CLAWD_MINT,
        "generated_at": utcnow(),
    }
    try:
        lamports = solana_rpc("getBalance", [wallet_address], timeout=15)
        value = lamports.get("value") if isinstance(lamports, dict) else lamports
        if isinstance(value, int):
            out["sol_balance_lamports"] = value
            out["sol_balance"] = value / 1_000_000_000
            out["ok"] = True
    except Exception as exc:
        out["sol_error"] = str(exc)
    try:
        result = solana_rpc(
            "getTokenAccountsByOwner",
            [wallet_address,
             {"mint": CLAWD_MINT},
             {"encoding": "jsonParsed"}],
            timeout=15,
        )
        accounts = (result or {}).get("value") if isinstance(result, dict) else None
        total = 0.0
        total_raw = 0
        count = 0
        if isinstance(accounts, list):
            for acct in accounts:
                info = ((((acct.get("account") or {}).get("data") or {})
                         .get("parsed") or {}).get("info") or {})
                token_amount = info.get("tokenAmount") or {}
                if token_amount.get("uiAmount") is not None:
                    total += float(token_amount["uiAmount"])
                if token_amount.get("amount"):
                    total_raw += int(token_amount["amount"])
                count += 1
        out["clawd"] = {
            "balance": total,
            "balance_raw": str(total_raw),
            "accounts": count,
        }
        out["ok"] = True
    except Exception as exc:
        out["clawd_error"] = str(exc)
    return out


class ClawdAgentRequest(BaseModel):
    wallet_address: str | None = None
    wallet: str | None = None
    prompt: str | None = None
    target_usd: float | None = None
    max_balance_pct: float | None = None


def clawd_agent(payload: ClawdAgentRequest) -> dict[str, Any]:
    wallet_address = payload.wallet_address or payload.wallet
    stats = clawd_stats()
    price = stats.get("price_usd")
    wallet = (clawd_wallet_summary(wallet_address) if wallet_address else {
        "ok": False,
        "status": "no_wallet",
        "note": "No wallet_address was provided; token stats only.",
    })
    balance = ((wallet.get("clawd") or {}).get("balance")
               if isinstance(wallet, dict) else None)
    balance_usd = (balance * price) if (balance is not None and price) else None
    cap_usd: float | None = None
    if balance_usd is not None:
        caps = []
        if payload.target_usd is not None:
            caps.append(float(payload.target_usd))
        if payload.max_balance_pct is not None:
            caps.append(balance_usd * float(payload.max_balance_pct) / 100.0)
        cap_usd = min(caps) if caps else balance_usd
    suggested_tokens = (round(cap_usd / price, 6)
                        if (cap_usd is not None and price) else None)
    blueprint = {
        "action": "burn_suggestion",
        "mint": CLAWD_MINT,
        "wallet_address": wallet_address,
        "wallet_clawd_balance": balance,
        "wallet_clawd_value_usd": balance_usd,
        "suggested_burn_usd": (round(cap_usd, 4) if cap_usd is not None else None),
        "suggested_burn_tokens": suggested_tokens,
        "caps": {"target_usd": payload.target_usd,
                 "max_balance_pct": payload.max_balance_pct},
        "approval_required": True,
        "contains_serialized_transaction": False,
        "signer": None,
        "submit_path": None,
        "note": ("Review blueprint only. An external wallet must build, "
                 "review, and sign any burn itself; this harness holds no "
                 "keys and never signs or submits."),
    }
    model_note: dict[str, Any] = {"provider": None, "status": "not_requested"}
    if payload.prompt:
        context = (
            "You are the Meta Mesh terminal agent for the $CLAWD token. "
            f"Wallet {wallet_address or '(none)'} holds {balance} CLAWD "
            f"(~${balance_usd} at the sampled price). A burn blueprint capped "
            f"at ${cap_usd} has been drafted and REQUIRES approval. Operator "
            f"says: {payload.prompt}. Reply briefly, restating that nothing "
            "executes without wallet confirmation."
        )
        if env("OPENROUTER_API_KEY"):
            result = openai_chat(
                env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
                env("OPENROUTER_API_KEY"),
                env("OPENROUTER_MODEL", "poolside/laguna-xs-2.1:free"),
                [{"role": "user", "content": context}],
                max_tokens=300, timeout=45)
            model_note = {"provider": "openrouter", **result}
        elif opengateway_key():
            result = openai_chat(
                env("OPENGATEWAY_BASE_URL", "https://opengateway.gitlawb.com/v1"),
                opengateway_key(),
                env("OPENGATEWAY_MODEL", "mimo-v2.5-pro"),
                [{"role": "user", "content": context}],
                max_tokens=300, timeout=45)
            model_note = {"provider": "opengateway", **result}
        else:
            model_note = {"provider": None, "status": "unconfigured",
                          "note": "No model route is configured; the "
                                  "blueprint above is deterministic."}
    return {
        "ok": True,
        "status": "ok",
        "generated_at": utcnow(),
        "wallet_address": wallet_address,
        "wallet": wallet,
        "token": {
            "mint": CLAWD_MINT,
            "supply": stats.get("supply"),
            "price_usd": price,
            "price_source": (stats.get("price") or {}).get("source"),
            "largest_accounts": stats.get("largest_accounts"),
        },
        "burn_blueprint": blueprint,
        "model_analysis": model_note,
        "safety_boundary": SAFETY_BOUNDARY,
    }


# --------------------------------------------------------------------------
# FastAPI application
# --------------------------------------------------------------------------

app = FastAPI(title=API_NAME, version="0.1.0")

_cors_raw = env("CORS_ALLOWED_ORIGINS", "*")
_cors_origins = [o.strip() for o in _cors_raw.split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "status": "ok",
        "service": API_NAME,
        "package": SERVICE_NAME,
        "time": utcnow(),
        "cluster": SOLANA_CLUSTER,
    }


@app.get("/api/preflight")
def preflight(live_opengateway_check: bool = False,
              live_rpc_check: bool = False) -> dict[str, Any]:
    return build_preflight(live_opengateway_check=live_opengateway_check,
                           live_rpc_check=live_rpc_check)


@app.get("/api/mesh/status")
def mesh_status() -> dict[str, Any]:
    return {
        "ok": True,
        "service": API_NAME,
        "generated_at": utcnow(),
        "providers": provider_config(),
        "chain": chain_sample(),
        "safety_boundary": SAFETY_BOUNDARY,
    }


@app.get("/api/mesh/research")
def mesh_research() -> dict[str, Any]:
    return RESEARCH_CONTEXT


@app.get("/api/gobot/profile")
def gobot() -> dict[str, Any]:
    return gobot_profile()


@app.post("/api/mesh/analyze")
def mesh_analyze(req: AnalyzeRequest) -> dict[str, Any]:
    return run_mission_cycle(req)


@app.post("/api/mission/loop")
def mission_loop(req: AnalyzeRequest) -> dict[str, Any]:
    cycles = req.cycles if req.cycles is not None else 1
    cycles = max(1, min(int(cycles), 5))
    interval = req.interval_seconds or 0.0
    interval = max(0.0, min(float(interval), 2.0))
    results = []
    for i in range(cycles):
        if i > 0 and interval > 0:
            time.sleep(interval)
        results.append(run_mission_cycle(req))
    return {
        "ok": True,
        "kind": "meta_mesh_mission_loop",
        "generated_at": utcnow(),
        "cycles_requested": cycles,
        "cycles_run": len(results),
        "interval_seconds": interval,
        "results": results,
        "optimal_response": results[-1]["optimal_response"] if results else None,
        "safety_boundary": SAFETY_BOUNDARY,
    }


@app.post("/api/openrouter/chat")
def openrouter_chat(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    return chat_route(payload or {}, "openrouter")


@app.post("/api/brain/speak")
def brain_speak(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    return chat_route(payload or {}, "openrouter")


@app.post("/api/opengateway/chat")
def opengateway_chat(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    return chat_route(payload or {}, "opengateway")


@app.get("/api/clawd/stats")
def clawd_stats_route() -> dict[str, Any]:
    return clawd_stats()


@app.get("/api/clawd/wallet/{wallet_address}")
def clawd_wallet_route(wallet_address: str) -> dict[str, Any]:
    return clawd_wallet_summary(wallet_address)


@app.post("/api/clawd/agent")
def clawd_agent_route(payload: ClawdAgentRequest) -> dict[str, Any]:
    return clawd_agent(payload)


@app.post("/api/terminal/clawd")
def terminal_clawd_route(payload: ClawdAgentRequest) -> dict[str, Any]:
    return clawd_agent(payload)


@app.get("/api/wallet/status")
def wallet_status() -> dict[str, Any]:
    return {
        "ok": True,
        "backend": env("SOLANA_WALLET_BACKEND", "memory"),
        "configured": False,
        "holds_private_keys": False,
        "signing_enabled": False,
        "note": ("This public demo deployment holds no keys and cannot sign. "
                 "Wallet signing exists only as a separate, local, "
                 "operator-confirmed flow outside this API."),
        "safety_boundary": SAFETY_BOUNDARY,
    }


def _signing_refused(action: str) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "ok": False,
            "status": "refused",
            "error": "signing_disabled",
            "action": action,
            "detail": (
                "Signing is disabled in this public demo deployment by "
                "design. The harness is non-executing and holds no private "
                "keys; wallet create/sign/submit actions require a separate "
                "local operator-confirmed flow and are never served here."
            ),
            "safety_boundary": SAFETY_BOUNDARY,
        },
    )


@app.post("/api/wallet/create")
def wallet_create(payload: dict[str, Any] = Body(default={})) -> JSONResponse:
    return _signing_refused("wallet_create")


@app.post("/api/wallet/sign-transaction")
def wallet_sign(payload: dict[str, Any] = Body(default={})) -> JSONResponse:
    return _signing_refused("sign_transaction")


@app.post("/api/wallet/sign-and-send-transaction")
def wallet_sign_and_send(
        payload: dict[str, Any] = Body(default={})) -> JSONResponse:
    return _signing_refused("sign_and_send_transaction")


@app.post("/api/perps/plan")
def perps_plan(req: PerpsPlanRequest) -> dict[str, Any]:
    return build_perps_plan(req)


@app.get("/api/plasma/profile")
def plasma(inspect_rpc: bool = False) -> dict[str, Any]:
    return plasma_profile(inspect_rpc=inspect_rpc)


@app.get("/api/ledger")
def ledger() -> dict[str, Any]:
    entries = read_ledger()
    return {"ok": True, "count": len(entries), "entries": entries}


@app.get("/api/ledger/approvals")
def ledger_approvals() -> dict[str, Any]:
    approvals: list[dict[str, Any]] = []
    for entry in read_ledger():
        for proposal in entry.get("proposals") or []:
            approvals.append({
                **proposal,
                "cycle_id": entry.get("cycle_id"),
                "cycle_generated_at": entry.get("generated_at"),
            })
    return {"ok": True, "count": len(approvals), "approvals": approvals}


@app.get("/api/ledger/decisions")
def ledger_decisions() -> dict[str, Any]:
    decisions = [
        {"cycle_id": e.get("cycle_id"), "generated_at": e.get("generated_at"),
         "optimal_response": e.get("optimal_response")}
        for e in read_ledger() if e.get("optimal_response")
    ]
    return {"ok": True, "count": len(decisions), "decisions": decisions}


@app.get("/api/ledger/handoffs")
def ledger_handoffs() -> dict[str, Any]:
    handoffs: list[dict[str, Any]] = []
    for entry in read_ledger():
        for packet in entry.get("operator_handoff") or []:
            handoffs.append({
                **packet,
                "cycle_id": entry.get("cycle_id"),
                "cycle_generated_at": entry.get("generated_at"),
            })
    return {"ok": True, "count": len(handoffs), "handoffs": handoffs}


@app.get("/api/root-health")
def root_health(request: Request) -> dict[str, Any]:
    # Tiny JSON probe that stays available even though "/" serves the demo.
    return {"ok": True, "service": API_NAME, "time": utcnow()}


@app.get("/brain")
def brain_3d_page() -> FileResponse:
    # The Brain 3D page lives in the console docs folder (it is also served
    # at /console/brain3d.html); this top-level route gives the homepage
    # card a stable URL. brain3d.html references its script as
    # /console/src/brain3d.js, which resolves identically from here, and
    # the page talks to the same-origin /api by default.
    return FileResponse(BRAIN_DIR / "docs" / "brain3d.html",
                        media_type="text/html")


@app.get("/fund")
def fund_page() -> FileResponse:
    # The Open Robotics Fund portal is a demo-site page; serve it at the
    # top-level /fund route the homepage card names. Payment collection
    # stays disabled on the page until a treasury + funding policy exist.
    return FileResponse(BRAIN_DIR / "demo_site" / "fund.html",
                        media_type="text/html")


# Static mounts come last so /api always wins. /console (the docs folder,
# hosting the Meta Mesh console) must be mounted before "/" or the demo
# site mount would swallow it.
from .pay import router as _pay_router  # noqa: E402

app.include_router(_pay_router)
from .mcp import router as _mcp_router  # noqa: E402

app.include_router(_mcp_router)
_docs_dir = BRAIN_DIR / "docs"
_demo_dir = BRAIN_DIR / "demo_site"
_hardware_dir = BRAIN_DIR / "hardware_site"
if _docs_dir.is_dir():
    app.mount("/console", StaticFiles(directory=str(_docs_dir), html=True),
              name="console")
if _demo_dir.is_dir():
    app.mount("/", StaticFiles(directory=str(_demo_dir), html=True),
              name="demo_site")


# Host-based sites at the domain root, from brain/<dir>:
#   hardware.solanarobotics.org -> hardware_site (Solana Hardware Kit)
#   pay.solanarobotics.org      -> pay_site (robots get paid: x402, MPP, AP2)
# Any other host keeps the demo site. /api stays shared.
_HOST_SITES = {}
for _prefix, _dirname in (("hardware.", "hardware_site"), ("pay.", "pay_site")):
    _d = BRAIN_DIR / _dirname
    if _d.is_dir():
        _HOST_SITES[_prefix] = StaticFiles(directory=str(_d), html=True)

if _HOST_SITES:
    _asgi_app = app

    async def _host_router(scope, receive, send):
        if scope["type"] == "http" and not scope["path"].startswith(("/api", "/mcp", "/.well-known/mcp")):
            host = dict(scope["headers"]).get(b"host", b"").decode().lower()
            for prefix, site in _HOST_SITES.items():
                if host.startswith(prefix):
                    return await site(scope, receive, send)
        return await _asgi_app(scope, receive, send)

    app = _host_router  # type: ignore[assignment]
