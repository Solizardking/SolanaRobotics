"""pay.solanarobotics.org: a way for robots to get paid for their work.

Four rails, one ledger:

* x402      HTTP 402 challenge, payment retried in X-PAYMENT / PAYMENT-SIGNATURE.
* x402.wtf  the facilitator that verifies and settles the x402 payment.
* AP2       a mandate (spending permission) that bounds what an agent may pay.
* MPP       Machine Payments Protocol challenge/credential (Tempo method).

Honesty rules, matching the x402.wtf stack:
* No recipient is ever invented. Without PAY_TO_ADDRESS the paid endpoint
  answers 503 pay_to_not_configured.
* A payment is only "settled" when the facilitator answers success with a
  transaction id. Nothing here moves funds itself.
* MPP settlement needs a Tempo RPC verifier that is not wired in: the challenge
  is issued, a credential is parsed, and the answer is a structured 501.
* Jobs are simulated. Physical motion is disabled.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/api/pay", tags=["pay"])

SOLANA_MAINNET = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
TEMPO_USD = "0x20c0000000000000000000006a37DA5C996874BE"  # OUSD on Tempo (testnet)

_LOCK = threading.Lock()
_LEDGER: list[dict[str, Any]] = []
_MANDATES: dict[str, dict[str, Any]] = {}
_USED_PROOFS: set[str] = set()
_MPP_SECRET = (os.environ.get("PAY_MPP_SECRET") or secrets.token_hex(32)).encode()

# Robot work. Prices are USDC base units (6 decimals).
JOBS: dict[str, dict[str, Any]] = {
    "inspect": {
        "title": "Site inspection", "robot": "CLAWD-ASV-1", "price": 10_000,
        "unit": "per scan", "desc": "Walk a defined route and return a tagged photo and sensor report.",
    },
    "pick-place": {
        "title": "Pick and place", "robot": "CLAWD-ASV-1", "price": 50_000,
        "unit": "per cycle", "desc": "Move one item between two named stations with a confirmed grip.",
    },
    "survey": {
        "title": "Area survey", "robot": "SURVEY-02", "price": 250_000,
        "unit": "per zone", "desc": "Map a zone and publish an occupancy grid.",
    },
    "telemetry": {
        "title": "Telemetry stream", "robot": "CLAWD-ASV-1", "price": 1_000,
        "unit": "per minute", "desc": "Signed joint, battery and load telemetry, one minute of samples.",
    },
}


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _cfg() -> dict[str, str]:
    return {
        "pay_to": _env("PAY_TO_ADDRESS"),
        "network": _env("PAY_NETWORK", SOLANA_MAINNET),
        "asset": _env("PAY_ASSET", USDC_MINT),
        "facilitator": _env("PAY_FACILITATOR_URL", "https://x402.wtf").rstrip("/"),
        "mpp_recipient": _env("PAY_MPP_RECIPIENT"),
    }


def _b64(obj: Any) -> str:
    return base64.b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode()


def _b64url(obj: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode().rstrip("=")


def _unb64(s: str) -> Any:
    s = s.strip()
    pad = "=" * (-len(s) % 4)
    try:
        raw = base64.b64decode(s + pad)
    except Exception:
        raw = base64.urlsafe_b64decode(s + pad)
    return json.loads(raw)


def _http_json(url: str, body: dict | None = None, timeout: int = 15) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, headers={"content-type": "application/json", "user-agent": "solana-robotics-pay/1"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except Exception:
            return e.code, {"error": f"http_{e.code}"}
    except Exception as e:  # network down, DNS, timeout
        return 0, {"error": "facilitator_unreachable", "detail": str(e)[:160]}


def _requirement(job_id: str, resource: str) -> dict[str, Any]:
    c = _cfg()
    job = JOBS[job_id]
    req: dict[str, Any] = {
        "scheme": "exact",
        "network": c["network"],
        "asset": c["asset"],
        "payTo": c["pay_to"],
        "maxAmountRequired": str(job["price"]),
        "amount": str(job["price"]),
        "maxTimeoutSeconds": 120,
        "resource": resource,
        "description": f'{job["title"]} by {job["robot"]} ({job["unit"]})',
        "mimeType": "application/json",
        "extra": {"jobId": job_id, "robot": job["robot"]},
    }
    # Solana: the facilitator pays fees; its feePayer comes from /supported.
    status, sup = _http_json(c["facilitator"] + "/supported", timeout=6)
    if status == 200 and isinstance(sup, dict):
        for k in sup.get("kinds", []):
            if k.get("network") == c["network"] and k.get("extra"):
                req["extra"] = {**k["extra"], **req["extra"]}
                break
    return req


def _record(entry: dict[str, Any]) -> dict[str, Any]:
    entry = {"id": uuid.uuid4().hex[:12], "at": int(time.time()), **entry}
    with _LOCK:
        _LEDGER.append(entry)
        del _LEDGER[:-500]
    return entry


def _earnings() -> dict[str, Any]:
    by_robot: dict[str, dict[str, Any]] = {}
    with _LOCK:
        rows = list(_LEDGER)
    for r in rows:
        if r.get("status") not in ("settled", "simulated"):
            continue
        key = r["robot"]
        e = by_robot.setdefault(key, {"robot": key, "settled": 0, "simulated": 0, "jobs": 0})
        e[r["status"]] += int(r["amount"])
        e["jobs"] += 1
    return {"robots": list(by_robot.values()), "unit": "USDC base units (6 decimals)"}


# ----------------------------------------------------------------- catalog

@router.get("/status")
def status() -> dict[str, Any]:
    c = _cfg()
    return {
        "ok": True,
        "simulation_only": True,
        "physical_motion": "disabled",
        "rails": {
            "x402": {"configured": bool(c["pay_to"]), "network": c["network"], "asset": c["asset"]},
            "x402_wtf": {"facilitator": c["facilitator"]},
            "ap2": {"configured": True, "mandates": len(_MANDATES)},
            "mpp": {"configured": bool(c["mpp_recipient"]), "method": "tempo", "settlement": "not_wired"},
        },
    }


@router.get("/jobs")
def jobs() -> dict[str, Any]:
    return {"jobs": [{"id": k, **v, "price_usdc": v["price"] / 1_000_000} for k, v in JOBS.items()]}


@router.get("/ledger")
def ledger() -> dict[str, Any]:
    with _LOCK:
        rows = list(reversed(_LEDGER[-50:]))
    return {"entries": rows, "earnings": _earnings()}


# ------------------------------------------------------------------- AP2

@router.post("/ap2/mandates")
def create_mandate(body: dict[str, Any] = Body(...)) -> JSONResponse:
    """A mandate bounds what a buyer agent may spend: cap, expiry, allowed jobs."""
    c = _cfg()
    if not c["pay_to"]:
        return JSONResponse({"error": "pay_to_not_configured"}, status_code=503)
    try:
        cap = int(body.get("max_amount", 0))
        ttl = int(body.get("ttl_seconds", 3600))
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid_number"}, status_code=400)
    allowed = body.get("jobs") or list(JOBS)
    if cap <= 0 or not 0 < ttl <= 86_400 or any(j not in JOBS for j in allowed):
        return JSONResponse({"error": "invalid_mandate"}, status_code=400)
    m = {
        "mandate_id": "ap2_" + uuid.uuid4().hex[:16],
        "agent": str(body.get("agent", "unnamed-agent"))[:80],
        "pay_to": c["pay_to"], "token_mint": c["asset"], "network": c["network"],
        "max_amount": cap, "spent": 0, "jobs": allowed,
        "expires_at": int(time.time()) + ttl,
    }
    with _LOCK:
        _MANDATES[m["mandate_id"]] = m
    return JSONResponse(m, status_code=201)


@router.get("/ap2/mandates/{mandate_id}")
def get_mandate(mandate_id: str) -> JSONResponse:
    m = _MANDATES.get(mandate_id)
    return JSONResponse(m if m else {"error": "mandate_not_found"}, status_code=200 if m else 404)


def _check_mandate(mandate_id: str, job_id: str, amount: int) -> str | None:
    m = _MANDATES.get(mandate_id)
    if not m:
        return "mandate_not_found"
    if time.time() >= m["expires_at"]:
        return "mandate_expired"
    if job_id not in m["jobs"]:
        return "job_not_in_mandate"
    if m["spent"] + amount > m["max_amount"]:
        return "mandate_cap_exceeded"
    return None


# ------------------------------------------------------------------- MPP

def _mpp_challenge(job_id: str) -> str | None:
    c = _cfg()
    if not c["mpp_recipient"]:
        return None
    request = {
        "amount": str(JOBS[job_id]["price"]), "currency": TEMPO_USD,
        "recipient": c["mpp_recipient"], "description": JOBS[job_id]["title"],
    }
    exp = int(time.time()) + 300
    cid = hmac.new(_MPP_SECRET, f"{job_id}|{exp}|{_b64url(request)}".encode(), hashlib.sha256).hexdigest()[:32]
    return (f'Payment id="{cid}", realm="pay.solanarobotics.org", method="tempo", '
            f'intent="charge", request="{_b64url(request)}", expires="{exp}"')


# ------------------------------------------------------------- the paywall

@router.post("/jobs/{job_id}/run")
def run_job(job_id: str, request: Request, body: dict[str, Any] | None = Body(default=None)) -> JSONResponse:
    if job_id not in JOBS:
        return JSONResponse({"error": "unknown_job"}, status_code=404)
    job = JOBS[job_id]
    c = _cfg()
    resource = str(request.url.replace(query=""))
    hdr = request.headers
    xpay = hdr.get("x-payment") or hdr.get("payment-signature")
    mpp = hdr.get("authorization", "")
    mandate_id = hdr.get("x-ap2-mandate")

    # ---- MPP credential
    if mpp.lower().startswith("payment "):
        try:
            cred = _unb64(mpp[8:])
        except Exception:
            return JSONResponse({"error": "invalid_mpp_credential"}, status_code=400)
        _record({"rail": "mpp", "job": job_id, "robot": job["robot"], "amount": job["price"],
                 "status": "rejected", "reason": "mpp_settlement_not_wired"})
        return JSONResponse({
            "error": "mpp_settlement_not_wired",
            "detail": "Credential parsed; this deployment has no Tempo verifier, so nothing was accepted or charged.",
            "credential_keys": sorted(cred)[:8] if isinstance(cred, dict) else [],
        }, status_code=501)

    if not c["pay_to"]:
        return JSONResponse({"error": "pay_to_not_configured",
                             "detail": "Set PAY_TO_ADDRESS. Use /api/pay/demo/run for the simulated flow."},
                            status_code=503)

    # ---- no payment: issue the challenge
    if not xpay:
        req = _requirement(job_id, resource)
        challenge = {"x402Version": 2, "error": "payment_required",
                     "resource": {"url": resource, "description": req["description"]}, "accepts": [req]}
        headers = {"PAYMENT-REQUIRED": _b64(challenge)}
        mc = _mpp_challenge(job_id)
        if mc:
            headers["WWW-Authenticate"] = mc
        body_v1 = {"x402Version": 1, "error": "payment_required", "accepts": [req],
                   "ap2": {"header": "X-AP2-Mandate", "create": "/api/pay/ap2/mandates"}}
        return JSONResponse(body_v1, status_code=402, headers=headers)

    # ---- x402 payment: AP2 bounds, then verify and settle at the facilitator
    try:
        payload = _unb64(xpay)
    except Exception:
        return JSONResponse({"error": "invalid_payment_header"}, status_code=400)
    req = _requirement(job_id, resource)
    if mandate_id:
        why = _check_mandate(mandate_id, job_id, job["price"])
        if why:
            _record({"rail": "ap2", "job": job_id, "robot": job["robot"], "amount": job["price"],
                     "status": "rejected", "reason": why})
            return JSONResponse({"error": why}, status_code=403)
    proof = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    if proof in _USED_PROOFS:
        return JSONResponse({"error": "payment_replay"}, status_code=409)

    version = int(payload.get("x402Version", 1)) if isinstance(payload, dict) else 1
    fbody = {"x402Version": version, "paymentPayload": payload, "paymentRequirements": req}
    code, ver = _http_json(c["facilitator"] + "/verify", fbody)
    if code != 200 or not isinstance(ver, dict) or not ver.get("isValid"):
        reason = (ver or {}).get("invalidReason") or (ver or {}).get("error") or f"verify_http_{code}"
        _record({"rail": "x402", "job": job_id, "robot": job["robot"], "amount": job["price"],
                 "status": "rejected", "reason": str(reason)[:120]})
        return JSONResponse({"error": "payment_invalid", "reason": reason}, status_code=402)
    code, st = _http_json(c["facilitator"] + "/settle", fbody, timeout=30)
    if code != 200 or not isinstance(st, dict) or not st.get("success"):
        reason = (st or {}).get("errorReason") or (st or {}).get("error") or f"settle_http_{code}"
        _record({"rail": "x402", "job": job_id, "robot": job["robot"], "amount": job["price"],
                 "status": "rejected", "reason": str(reason)[:120]})
        return JSONResponse({"error": "settlement_failed", "reason": reason}, status_code=402)

    with _LOCK:
        _USED_PROOFS.add(proof)
        if mandate_id and mandate_id in _MANDATES:
            _MANDATES[mandate_id]["spent"] += job["price"]
    entry = _record({"rail": "ap2+x402" if mandate_id else "x402", "job": job_id, "robot": job["robot"],
                     "amount": job["price"], "status": "settled", "tx": st.get("transaction", ""),
                     "payer": st.get("payer") or ver.get("payer", "")})
    return JSONResponse(_result(job_id, entry), headers={"X-PAYMENT-RESPONSE": _b64(st)})


def _result(job_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    job = JOBS[job_id]
    return {
        "job": job_id, "robot": job["robot"], "mode": "simulation", "physical_motion": "disabled",
        "result": {"ok": True, "summary": f'{job["title"]} completed in simulation.',
                   "telemetry": {"battery_pct": 94, "load_pct": 32, "mission_pct": 100}},
        "receipt": entry,
    }


# ------------------------------------------------------------------- demo

@router.post("/demo/run")
def demo_run(body: dict[str, Any] = Body(...)) -> JSONResponse:
    """Simulated payment: no wallet, no funds, no facilitator. Clearly labelled."""
    job_id = str(body.get("job", ""))
    if job_id not in JOBS:
        return JSONResponse({"error": "unknown_job"}, status_code=404)
    job = JOBS[job_id]
    rail = str(body.get("rail", "x402"))
    if rail not in ("x402", "mpp", "ap2"):
        return JSONResponse({"error": "unknown_rail"}, status_code=400)
    entry = _record({"rail": rail, "job": job_id, "robot": job["robot"], "amount": job["price"],
                     "status": "simulated", "tx": "sim_" + secrets.token_hex(6), "payer": "demo-agent"})
    return JSONResponse(_result(job_id, entry))
