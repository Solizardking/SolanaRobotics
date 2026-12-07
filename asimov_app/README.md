# asimov_app — Asimov companion + digital twin

One small service (Python stdlib HTTP server; single dependency
`solders`) that serves the public Asimov surfaces for Solana Robotics:

| Route | What |
|-------|------|
| `GET /` | **Digital twin** of the ASV1 (three.js): the robot assembled in the browser from the kit's MuJoCo mesh set, keyboard teleop, DAMP/STAND/MOVE mode machine, live simulated telemetry (joints, currents, temperatures, alerts, event log, subsystem health). The VRM avatar companion rides picture-in-picture on the same page as the twin's operator face/voice with text + voice chat. |
| `GET /hub` | Assembly docs (pre-rendered from `docs/ASIMOV_*.md`, `docs/PLAN_10K_HARDWARE.md`, `docs/NEMOTRON_OMNI.md`), an ASIMOV-1 glTF viewer with the model's joint table, and a **Robot state (Menlo SDK shape)** panel fed by `/api/status`. |
| `GET /healthz` | `{"ok": true}` |
| `GET /api/status` | Service state: mode `sim`, motion `disabled`, wallet (below), robot link state (below), voice config state, brain reachability. |
| `POST /api/chat` | Chat proxy → brain service `POST /api/opengateway/chat` (persona grounded in the hub docs). Normalized to `{reply, brain_ok}`. |
| `POST /api/voice/session` | GPT-Live session negotiation (below). |
| `POST /api/twin/state` | The twin page reports its mode so `/api/status` reflects it. |

Deploy: Railway service with **root directory `asimov_app/`**
(RAILPACK reads `requirements.txt`; start command and healthcheck are in
`railway.toml`). Listens on `$PORT`.

## Safety stance

This deployment is a **simulator / viewer**. Physical motion is disabled,
no robot is connected, and there is no motion surface in the code. The
twin is a *kinematic approximation, not an actuator model*. Space on the
twin page is a sim stop only.

## Environment

See `.env.example`. Summary:

- `BRAIN_ORIGIN` — brain service base URL (chat proxy + wallet balances).
  Default `https://solana-robotics-production-7c7b78ff.up.railway.app`.
- `ASIMOV_WALLET_SECRET` — the robot's own Solana wallet (below).
- `OPENAI_API_KEY` — GPT-Live voice (below). **The single voice blocker.**
- `MENLO_MANAGER_URL` / `MENLO_CREDENTIAL` — future live robot link
  (below). Unset by design in v1.

## The robot's wallet (display only)

The Asimov robot has its own Solana wallet. It is **restored, never
generated**, by this service:

- `ASIMOV_WALLET_SECRET` holds the keypair secret as a **base58 string of
  the 64-byte keypair secret** — the standard Solana keypair format,
  compatible with `solders.Keypair.from_base58_string(...)` (the same
  restore path the brain's Python stack uses).
- The operator generates the keypair **once**, stores it **only** as a
  Railway secret env var, and the service restores it at every boot, so
  the address `str(keypair.pubkey())` is stable across redeploys.
- The secret is used once at boot to derive the public address and then
  dropped. It is never logged, served, or committed. Only the address is
  public: it appears in `/api/status` and on the pages' wallet chip.
- Balance is read through the brain's `GET /api/clawd/wallet/{address}`
  route (SOL; USD not provided by that route, reported as null).
- **Fail closed:** if the env var is absent or malformed, boot logs one
  line (`ASIMOV_WALLET_SECRET not set — wallet disabled`), `/api/status`
  reports `wallet: null`, and the pages show "wallet not configured".
  The service will never generate a keypair itself — a surprise new
  address would strand funds.
- v1 is display only: **no signing, no spending flows.**

## Voice — GPT-Live (OpenAI, `gpt-live-1.1`)

The companion's target voice path is GPT-Live shaped: full-duplex voice
in the browser over WebRTC, with client delegation — delegated work/tool
calls from the live model forward to our backend agent path
(`/api/chat` → brain/OpenGateway).

- `POST /api/voice/session`: if `OPENAI_API_KEY` is set on the service,
  the server negotiates the session with OpenAI server-side (the key
  **never** reaches the browser) and returns the ephemeral session
  material the browser needs to open its WebRTC connection.
- If the key is unset, the route returns `503 {"voice": "not_configured"}`
  and the companion panel shows "Voice not configured — add
  OPENAI_API_KEY". Text chat keeps working.
- Until then, the page offers the browser Web Speech API as an
  **explicitly labelled interim fallback** (speech recognition in,
  speech synthesis out) — it is not GPT-Live.
- `reference.mp3` in `public/assets/` is kept for a future voice-clone
  step; it is not used yet.

## Robot link — Menlo SDK shape, LiveKit transport (not wired in v1)

The robot link is shaped after the official Menlo SDK (`read_state`
fields) with **LiveKit** as the only transport — the only mode that can
reach a robot from a hosted service:

- Inputs are the env pair `MENLO_MANAGER_URL` + `MENLO_CREDENTIAL`.
  Both are **unset in v1** (no real robot/Manager exists yet), so
  `/api/status` reports `robot.configured: false`, the link fails
  closed, and the service makes **no connection attempts**.
- The `robot` object in `/api/status` mirrors the SDK's read_state
  shape: `{link, configured, mode, armed, faulted, battery_pct,
  hottest_joint{name, temp_c}, alerts, state_age_s, simulated}`.
  In v1 the live values are simulated and carry `simulated: true`;
  the hub panel prints SIMULATED next to them.
- The Menlo SDK is **not** pip-installed in v1 (there is no robot to
  talk to); the surface is shaped so the live wiring drops in later.
  Live control, when wired, stays approval-gated — and note the SDK is
  **not an emergency stop**: the real build keeps a dual-channel
  hardware e-stop.

## Assets & provenance

- `public/assets/` — companion avatar set copied from
  `avatar_companion/assets/` (`waifu.vrm`, `idle.fbx`, `anim_1..3.fbx`,
  `background.hdr`, `reference.mp3`).
- `public/model/ASIMOV-1.glb` — model: **ASIMOV-1 sim-ready USD**
  (`Solizardking/asimov-1-simready-usd-bucket`), converted to glTF.
- `public/asimov/` — the twin's sim assets copied from
  `client/public/asimov/`: 28 STL meshes + `asimov.xml` (MuJoCo).
  `skeleton.json` is baked from the XML by `build_skeleton.py`
  (body tree, joint axes/ranges, mesh placements). Note: the XML's
  `pelvis.STL` mesh name resolves through the XML asset table to the
  file `IMU_ORIGIN.STL` — that is the pelvis geometry.
- `public/brand/` — Solana Robotics brand kit assets (Claw Ring symbol,
  lockup). Palette: Solana Purple `#9945FF`, Solana Green `#14F195`,
  Carbon Black `#090909`, Industrial Graphite `#12151B`, Titanium
  Silver `#DBDBDB`, Laboratory White `#F5F7FA`. Type: Space Grotesk /
  Inter / IBM Plex Mono. Look: lab-research instrument — green is
  reserved for live/ok states, purple for primary actions.
- Twin scaffolding pattern follows the browser-sim approach of Pollen
  Robotics' microduck-simulator (MuJoCo-in-browser teleop/viewer
  layout), adapted to a kinematic STL twin.

## Regenerating baked files

```bash
python3 asimov_app/build_skeleton.py   # public/asimov/skeleton.json
python3 asimov_app/build_hub.py        # public/hub.html
```

## Run locally

```bash
cd asimov_app
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python server.py   # http://localhost:8080
```
