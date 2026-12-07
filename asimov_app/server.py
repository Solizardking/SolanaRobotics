#!/usr/bin/env python3
"""Asimov companion + digital twin service (Solana Robotics).

Stdlib-only HTTP server. The single third-party dependency is `solders`,
used at boot to RESTORE the robot's display wallet from the
ASIMOV_WALLET_SECRET env var (never generated here, never logged, never
served — only the derived public address is used, for display only).

Routes:
  GET  /                digital twin page (companion PiP + telemetry)
  GET  /hub             assembly docs + ASIMOV-1 glTF viewer + robot state
  GET  /healthz         {"ok": true}
  GET  /api/status      service / wallet / robot-link status (Menlo shape)
  POST /api/chat        chat proxy -> brain /api/opengateway/chat
  POST /api/voice/session  GPT-Live session negotiation (key stays server-side)
  POST /api/twin/state  twin page reports its mode (stand/move/damp)

Safety: this service has NO motion surface. The Menlo robot link is wired
in LiveKit shape only and is NOT CONFIGURED in v1 (MENLO_MANAGER_URL /
MENLO_CREDENTIAL unset) — it fails closed and makes no connection attempts.
"""
import json
import os
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PUBLIC = Path(__file__).resolve().parent / "public"
PORT = int(os.environ.get("PORT", "8080"))
BRAIN_ORIGIN = os.environ.get(
    "BRAIN_ORIGIN",
    "https://solana-robotics-production-7c7b78ff.up.railway.app",
).rstrip("/")
BOOT_TIME = time.time()

# ---------------------------------------------------------------- wallet ---
# Restore-only. The secret is read once at boot, used to derive the public
# address, and dropped. It is never logged, served, or stored.
WALLET_ADDRESS = None
_secret = os.environ.get("ASIMOV_WALLET_SECRET", "").strip()
if not _secret:
    print("ASIMOV_WALLET_SECRET not set — wallet disabled", flush=True)
else:
    try:
        from solders.keypair import Keypair

        _kp = Keypair.from_base58_string(_secret)
        WALLET_ADDRESS = str(_kp.pubkey())
        del _kp
        print(f"wallet restored (display only): {WALLET_ADDRESS}", flush=True)
    except Exception:
        print("ASIMOV_WALLET_SECRET not set — wallet disabled", flush=True)
    del _secret

# ------------------------------------------------------------ robot link ---
# LiveKit shape only (the only mode that can reach a robot from a hosted
# service). Unset in v1 by design: no Manager exists yet, so the link
# reports NOT CONFIGURED and fails closed.
MENLO_CONFIGURED = bool(
    os.environ.get("MENLO_MANAGER_URL") and os.environ.get("MENLO_CREDENTIAL")
)
if not MENLO_CONFIGURED:
    print("MENLO_MANAGER_URL/MENLO_CREDENTIAL not set — robot link disabled "
          "(sim only)", flush=True)

VOICE_CONFIGURED = bool(os.environ.get("OPENAI_API_KEY"))
GPT_LIVE_MODEL = "gpt-live-1.1"

# Joint names for simulated telemetry, read from the baked skeleton.
JOINT_NAMES = []
try:
    _skel = json.loads((PUBLIC / "asimov" / "skeleton.json").read_text())
    JOINT_NAMES = [j["name"] for j in _skel["joints"] if j["type"] == "hinge"]
except Exception:
    JOINT_NAMES = ["waist_yaw_joint"]

# Twin mode as last reported by the twin page (stand/move/damp).
TWIN_STATE = {"mode": "stand", "updated": BOOT_TIME}

# Caches for brain-derived reads.
_cache = {"balance": {"at": 0.0, "value": None}, "brain": {"at": 0.0, "value": None}}


def _fetch_json(url, timeout=4.0):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        time.sleep(0.6)  # one retry — upstream paths can drop a connection
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))


def brain_reachable():
    now = time.time()
    c = _cache["brain"]
    if now - c["at"] < 30:
        return c["value"]
    try:
        data = _fetch_json(BRAIN_ORIGIN + "/api/health", timeout=6.0)
        c["value"] = bool(data.get("ok"))
    except Exception:
        c["value"] = False
    c["at"] = now
    return c["value"]


def wallet_balance():
    """SOL balance via the brain's wallet route; None when unavailable."""
    if not WALLET_ADDRESS:
        return None
    now = time.time()
    c = _cache["balance"]
    if now - c["at"] < 30:
        return c["value"]
    try:
        data = _fetch_json(
            f"{BRAIN_ORIGIN}/api/clawd/wallet/{WALLET_ADDRESS}", timeout=4.0)
        c["value"] = data.get("sol_balance")
    except Exception:
        c["value"] = None
    c["at"] = now
    return c["value"]


def simulated_robot():
    """Menlo SDK read_state shape. All live values are SIMULATED in v1 —
    no robot is connected. `simulated: true` says so in-band."""
    up_min = (time.time() - BOOT_TIME) / 60.0
    battery = max(5.0, 97.0 - up_min * 0.01)  # ~0.6%/h idle drain, simulated
    idx = int(up_min) % len(JOINT_NAMES)
    hottest = {
        "name": JOINT_NAMES[idx],
        "temp_c": round(41.0 + (int(up_min * 7) % 13), 1),
    }
    return {
        "link": "livekit",
        "configured": MENLO_CONFIGURED,
        "mode": TWIN_STATE["mode"],
        "armed": False,
        "faulted": False,
        "battery_pct": round(battery, 1),
        "hottest_joint": hottest,
        "alerts": [],
        "state_age_s": 0.4,
        "simulated": True,
    }


def status_payload():
    wallet = None
    if WALLET_ADDRESS:
        wallet = {
            "address": WALLET_ADDRESS,
            "balance_sol": wallet_balance(),
            "balance_usd": None,
        }
    return {
        "ok": True,
        "service": "asimov",
        "mode": "sim",
        "motion": "disabled",
        "wallet": wallet,
        "robot": simulated_robot(),
        "voice": {
            "provider": "gpt-live",
            "model": GPT_LIVE_MODEL,
            "configured": VOICE_CONFIGURED,
        },
        "brain": {"origin": BRAIN_ORIGIN, "reachable": brain_reachable()},
    }


SYSTEM_PROMPT = """You are the operator companion for ASIMOV-1 (ASV1), the Solana \
Robotics humanoid build. You answer questions about the robot, its assembly, \
and its budget plan. Key facts:
- Assembly flow (docs/ASIMOV_ASSEMBLY_FLOW.md): PREP -> RIGHT LEG (codes 500) \
-> LEFT LEG (600) -> WAIST/PELVIS (200) -> TORSO (100) -> RIGHT ARM + HAND \
(300/350) -> LEFT ARM + HAND (400/450) -> HEAD (700) -> ELECTRICAL -> COMPUTE \
-> SIM PARITY (MuJoCo asimov.xml joint map) -> COMMISSION + $CLAWD robot \
passport. Full kit build: 50-100 hours for an experienced builder.
- $10k plan (docs/PLAN_10K_HARDWARE.md): $10,000 phased build (full retail DIY \
humanoid is ~$15k+). Split: mechanical core $4,200 (42%), actuators/drivers \
$2,400 (24%), compute + sensors $1,600 (16%), electrical/safety $700 (7%), \
cloud/model inference $600 (6%), tools/fixtures $300 (3%), contingency $200 \
(2%). Phases: A foundations wks 1-2, B legs + compute wks 3-6, C torso/waist/one \
arm wks 7-10, D brain + commission wks 11-13.
- Compute: Jetson Orin Nano 8GB (or RPi 5 budget), reasoning brain NVIDIA \
Nemotron 3 Nano Omni (NVFP4 preferred on-prem, ~21GB).
- Identity: $CLAWD robot passport, mint 8cHzQHUS2s2h8TzCmfqPKYiM4dSt4roa3n7MyRLApump.
- SAFETY STANCE: this deployment is simulation/viewer only. Physical motion \
is DISABLED, no robot is connected, and you never claim to move hardware. \
E-stop is dual-channel (motor bus + software) on the real build.
Keep answers short, precise, and grounded in these facts."""


def chat_reply(messages):
    """Proxy a chat turn to the brain's OpenGateway route and normalize."""
    msgs = [{"role": "system", "content": SYSTEM_PROMPT}]
    for m in messages[-12:]:
        role = m.get("role")
        content = m.get("content")
        if role in ("user", "assistant") and isinstance(content, str):
            msgs.append({"role": role, "content": content[:4000]})
    body = json.dumps({"messages": msgs}).encode()
    req = urllib.request.Request(
        BRAIN_ORIGIN + "/api/opengateway/chat",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {
            "reply": "The brain service is unreachable right now, so I can't "
                     "answer that yet. Text chat will recover when the brain "
                     "is back — nothing here controls hardware either way.",
            "brain_ok": False,
            "error": type(exc).__name__,
        }
    if data.get("ok") and data.get("content"):
        return {"reply": data["content"], "brain_ok": True}
    return {
        "reply": "The brain's model route isn't configured yet "
                 "(server-side key missing), so I can only offer canned "
                 "answers right now. Ask me again once the brain is fully "
                 "wired — the twin and hub keep working meanwhile.",
        "brain_ok": False,
        "error": data.get("error") or data.get("status") or "unconfigured",
    }


def voice_session():
    """Negotiate a GPT-Live (OpenAI Realtime) session server-side.

    The API key never reaches the browser: we create the session here and
    hand back the ephemeral client secret the browser uses for its WebRTC
    SDP exchange. Returns (http_status, payload_dict).
    """
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        return 503, {"voice": "not_configured"}
    body = json.dumps({
        "model": GPT_LIVE_MODEL,
        "voice": "alloy",
        "instructions": SYSTEM_PROMPT,
    }).encode()
    req = urllib.request.Request(
        "https://api.openai.com/v1/realtime/sessions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return 502, {"voice": "error", "upstream_status": exc.code}
    except Exception as exc:
        return 502, {"voice": "error", "error": type(exc).__name__}
    return 200, {"voice": "ready", "model": GPT_LIVE_MODEL, "session": data}


MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".mp3": "audio/mpeg",
    ".vrm": "application/octet-stream",
    ".glb": "model/gltf-binary",
    ".fbx": "application/octet-stream",
    ".hdr": "application/octet-stream",
    ".stl": "model/stl",
    ".xml": "application/xml",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep logs terse
        pass

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            return self._send_json({"ok": True})
        if path == "/api/status":
            return self._send_json(status_payload())
        if path == "/":
            return self._serve_file(PUBLIC / "index.html")
        if path == "/hub":
            return self._serve_file(PUBLIC / "hub.html")
        return self._serve_file(PUBLIC / path.lstrip("/"))

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/chat":
            data = self._read_json_body()
            messages = data.get("messages")
            if not messages and data.get("message"):
                messages = [{"role": "user", "content": str(data["message"])}]
            if not messages:
                return self._send_json(
                    {"reply": "Send a message and I'll answer.", "brain_ok": False},
                    status=400)
            return self._send_json(chat_reply(messages))
        if path == "/api/voice/session":
            status, payload = voice_session()
            return self._send_json(payload, status=status)
        if path == "/api/twin/state":
            data = self._read_json_body()
            mode = str(data.get("mode", "")).lower()
            if mode in ("stand", "move", "damp"):
                TWIN_STATE["mode"] = mode
                TWIN_STATE["updated"] = time.time()
            return self._send_json({"ok": True, "mode": TWIN_STATE["mode"]})
        return self._send_json({"error": "not_found"}, status=404)

    def _serve_file(self, target: Path):
        try:
            resolved = target.resolve()
            if not str(resolved).startswith(str(PUBLIC.resolve())):
                return self._send_json({"error": "forbidden"}, status=403)
            if not resolved.is_file():
                return self._send_json({"error": "not_found"}, status=404)
            body = resolved.read_bytes()
        except Exception:
            return self._send_json({"error": "not_found"}, status=404)
        self.send_response(200)
        self.send_header(
            "Content-Type",
            MIME.get(resolved.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"asimov_app listening on :{PORT} (brain: {BRAIN_ORIGIN})", flush=True)
    server.serve_forever()
