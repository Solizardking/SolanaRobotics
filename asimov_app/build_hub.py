#!/usr/bin/env python3
"""Pre-render asimov_app/public/hub.html from the repo's Asimov docs.

Reads docs/ASIMOV_ASSEMBLY_FLOW.md, docs/PLAN_10K_HARDWARE.md,
docs/ASIMOV_INTEGRATION.md and docs/NEMOTRON_OMNI.md, converts them with a
small hand-rolled Markdown->HTML converter, extracts the joint table from
the ASIMOV-1.glb scene extras, and writes a single static hub page.

    python3 asimov_app/build_hub.py
"""
import html
import json
import os
import re
import struct

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.join(HERE, "..")
OUT = os.path.join(HERE, "public", "hub.html")
GLB = os.path.join(HERE, "public", "model", "ASIMOV-1.glb")

DOCS = [
    ("assembly", "Assembly flow", "docs/ASIMOV_ASSEMBLY_FLOW.md"),
    ("plan", "$10k hardware plan", "docs/PLAN_10K_HARDWARE.md"),
    ("integration", "Asimov integration", "docs/ASIMOV_INTEGRATION.md"),
    ("nemotron", "Nemotron Omni", "docs/NEMOTRON_OMNI.md"),
]


# ------------------------------------------------------------- markdown ----
def inline(text):
    text = html.escape(text)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"<em>\1</em>", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', text)
    return text


def md_to_html(md):
    lines = md.split("\n")
    out = []
    i = 0
    in_list = False

    def close_list():
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            close_list()
            lang = stripped[3:].strip()
            buf = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            out.append(f'<pre class="code {html.escape(lang)}">'
                       f"{html.escape(chr(10).join(buf))}</pre>")
            i += 1
            continue
        if not stripped:
            close_list()
            i += 1
            continue
        if stripped.startswith("|") and i + 1 < len(lines) and \
                re.match(r"^\|[\s:|-]+\|$", lines[i + 1].strip()):
            close_list()
            header = [c.strip() for c in stripped.strip("|").split("|")]
            aligns = []
            for c in lines[i + 1].strip().strip("|").split("|"):
                c = c.strip()
                aligns.append("right" if c.endswith(":") and c.startswith(":")
                              else "right" if c.endswith(":") else
                              "center" if c.startswith(":") else "left")
            rows = []
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append([c.strip() for c in
                             lines[i].strip().strip("|").split("|")])
                i += 1
            thead = "".join(
                f'<th style="text-align:{aligns[j] if j < len(aligns) else "left"}">'
                f"{inline(c)}</th>" for j, c in enumerate(header))
            body = ""
            for r in rows:
                body += "<tr>" + "".join(
                    f'<td style="text-align:{aligns[j] if j < len(aligns) else "left"}">'
                    f"{inline(c)}</td>" for j, c in enumerate(r)) + "</tr>"
            out.append(f"<table><thead><tr>{thead}</tr></thead>"
                       f"<tbody>{body}</tbody></table>")
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if m:
            close_list()
            level = min(len(m.group(1)) + 1, 6)
            out.append(f"<h{level}>{inline(m.group(2))}</h{level}>")
            i += 1
            continue
        if re.match(r"^(-{3,}|\*{3,})$", stripped):
            close_list()
            out.append("<hr>")
            i += 1
            continue
        if stripped.startswith(">"):
            close_list()
            out.append(f"<blockquote>{inline(stripped.lstrip('> '))}</blockquote>")
            i += 1
            continue
        m = re.match(r"^(\s*)[-*]\s+(.*)$", line)
        if m:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline(m.group(2))}</li>")
            i += 1
            continue
        m = re.match(r"^\s*\d+[.)]\s+(.*)$", line)
        if m:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline(m.group(1))}</li>")
            i += 1
            continue
        close_list()
        out.append(f"<p>{inline(stripped)}</p>")
        i += 1
    close_list()
    return "\n".join(out)


# ------------------------------------------------------------------ glb ----
def glb_joints(path):
    with open(path, "rb") as f:
        data = f.read()
    chunk_len = struct.unpack("<I", data[12:16])[0]
    gltf = json.loads(data[20:20 + chunk_len])
    scene = gltf["scenes"][gltf.get("scene", 0)]
    extras = scene.get("extras", {})
    return extras.get("name", "ASIMOV-1"), extras.get("joints", [])


# -------------------------------------------------------------- template ---
TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ASIMOV Hub · Solana Robotics</title>
<link rel="icon" href="/brand/symbol-favicon-color.svg">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;700&family=Inter:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
:root{
  --carbon:#090909; --graphite:#12151B; --panel:#151923; --line:#232936;
  --silver:#DBDBDB; --lab:#F5F7FA; --dim:#9aa3b2;
  --purple:#9945FF; --green:#14F195; --red:#ff5470; --amber:#ffb454;
}
*{box-sizing:border-box}
body{margin:0;background:var(--carbon);color:var(--lab);
  font-family:Inter,system-ui,sans-serif;font-size:15px;line-height:1.55}
a{color:var(--green);text-decoration:none}
a:hover{text-decoration:underline}
header.brand{position:sticky;top:0;z-index:20;display:flex;align-items:center;
  gap:12px;padding:10px 20px;background:rgba(9,9,9,.92);
  border-bottom:1px solid var(--line);backdrop-filter:blur(6px)}
header.brand img{width:30px;height:30px}
header.brand .name{font-family:"Space Grotesk",sans-serif;font-weight:700;
  letter-spacing:.14em;font-size:15px}
header.brand .name span{color:var(--green)}
header.brand nav{margin-left:auto;display:flex;gap:14px;font-size:13px}
header.brand nav a{color:var(--silver)}
main{max-width:1020px;margin:0 auto;padding:28px 20px 80px}
h1{font-family:"Space Grotesk",sans-serif;font-size:30px;letter-spacing:.04em}
h2{font-family:"Space Grotesk",sans-serif;font-size:21px;margin-top:8px}
h3{font-size:16px;color:var(--silver)}
.doc h2{font-size:22px;border-bottom:1px solid var(--line);padding-bottom:6px}
.doc h3{font-size:17px}
.doc h4,.doc h5,.doc h6{font-size:15px;color:var(--silver)}
table{border-collapse:collapse;width:100%;margin:14px 0;font-size:13.5px;
  font-family:"IBM Plex Mono",monospace}
th,td{border:1px solid var(--line);padding:6px 9px;vertical-align:top}
th{background:var(--graphite);color:var(--silver);font-weight:500}
code{font-family:"IBM Plex Mono",monospace;background:var(--graphite);
  padding:1px 5px;border-radius:4px;font-size:.92em}
pre.code{background:var(--graphite);border:1px solid var(--line);
  padding:12px 14px;border-radius:8px;overflow-x:auto;
  font-family:"IBM Plex Mono",monospace;font-size:12.5px;line-height:1.5}
blockquote{border-left:3px solid var(--purple);margin:12px 0;
  padding:4px 14px;color:var(--silver);background:rgba(153,69,255,.06)}
hr{border:none;border-top:1px solid var(--line);margin:22px 0}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;
  padding:16px 18px;margin:18px 0}
.panel h2{margin-top:0}
.kv{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));
  gap:8px 18px;font-family:"IBM Plex Mono",monospace;font-size:13px}
.kv b{color:var(--dim);font-weight:400;display:block;font-size:11px;
  text-transform:uppercase;letter-spacing:.08em}
.simtag{display:inline-block;color:var(--amber);border:1px solid var(--amber);
  border-radius:4px;padding:0 6px;font-size:11px;margin-left:8px;
  font-family:"IBM Plex Mono",monospace}
.ok{color:var(--green)} .bad{color:var(--red)}
.mono{font-family:"IBM Plex Mono",monospace;font-size:13px;word-break:break-all}
#viewer{width:100%;height:440px;background:var(--graphite);
  border:1px solid var(--line);border-radius:10px;overflow:hidden}
#viewer canvas{display:block}
.note{color:var(--dim);font-size:13px}
.safety{border-left:3px solid var(--amber);padding:6px 14px;
  background:rgba(255,180,84,.06);color:var(--silver);font-size:13.5px}
footer{color:var(--dim);font-size:12.5px;border-top:1px solid var(--line);
  margin-top:40px;padding-top:14px}
</style>
</head>
<body>
<header class="brand">
  <img src="/brand/symbol-dark-bg.svg" alt="Solana Robotics — Claw Ring mark">
  <div class="name">ASIMOV <span>·</span> SOLANA ROBOTICS</div>
  <nav>
    <a href="/">Digital twin</a>
    <a href="#model">Model</a>
    <a href="#state">Robot state</a>
    <a href="#assembly">Assembly</a>
    <a href="#plan">$10k plan</a>
  </nav>
</header>
<main>
  <h1>Asimov hub</h1>
  <p class="note">Build documentation, model viewer and service state for the
  ASV1 humanoid. This deployment is a <b>simulator / viewer</b>:
  physical motion is disabled and no robot is connected.</p>

  <section class="panel" id="state">
    <h2>Robot state <span class="note">(Menlo SDK shape)</span>
      <span class="simtag">SIMULATED</span></h2>
    <div class="kv" id="robot-state"><div>Loading /api/status…</div></div>
    <p class="note" style="margin-top:12px">
      Live control requires a Menlo Manager credential
      (<code>MENLO_MANAGER_URL</code> / <code>MENLO_CREDENTIAL</code>) and
      stays approval-gated — unset by design in this deployment, so the link
      fails closed. Note: the SDK is <b>not</b> an emergency stop; a real
      build keeps a dual-channel hardware e-stop.
    </p>
    <div class="kv" id="wallet-state" style="margin-top:10px"></div>
  </section>

  <section id="model">
    <h2>ASIMOV-1 model</h2>
    <div id="viewer"></div>
    <p class="note">Model: ASIMOV-1 sim-ready USD
      (<code>Solizardking/asimov-1-simready-usd-bucket</code>), converted to
      glTF. Drag to orbit, scroll to zoom. The interactive twin on the
      <a href="/">main page</a> is assembled from the kit's MuJoCo mesh set
      (28 STL meshes + <code>asimov.xml</code> from
      <code>client/public/asimov/</code>).</p>
    <h3>Joints (from the model's scene metadata)</h3>
    <table>
      <thead><tr><th>Joint</th><th>Axis</th><th>Lower</th><th>Upper</th>
      <th>Connects</th></tr></thead>
      <tbody>__JOINT_ROWS__</tbody>
    </table>
  </section>

__DOC_SECTIONS__

  <footer>
    Solana Robotics · ASIMOV-1 (ASV1) · Simulator/viewer mode — physical
    motion disabled. Companion face/voice and the digital twin live on the
    <a href="/">main page</a>.
  </footer>
</main>

<script type="importmap">
{ "imports": {
    "three": "https://cdn.jsdelivr.net/npm/three@0.177.0/build/three.module.js",
    "three/addons/": "https://cdn.jsdelivr.net/npm/three@0.177.0/examples/jsm/"
} }
</script>
<script type="module">
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

const el = document.getElementById('viewer');
const scene = new THREE.Scene();
scene.background = new THREE.Color(0x12151B);
const camera = new THREE.PerspectiveCamera(45, el.clientWidth / el.clientHeight, 0.01, 100);
const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setSize(el.clientWidth, el.clientHeight);
el.appendChild(renderer.domElement);
scene.add(new THREE.AmbientLight(0xffffff, 0.7));
const key = new THREE.DirectionalLight(0xffffff, 1.6);
key.position.set(2, 3, 2); scene.add(key);
const rim = new THREE.DirectionalLight(0x14F195, 0.8);
rim.position.set(-2, 1, -2); scene.add(rim);
const grid = new THREE.GridHelper(4, 20, 0x9945FF, 0x232936);
scene.add(grid);
const controls = new OrbitControls(camera, renderer.domElement);
new GLTFLoader().load('/model/ASIMOV-1.glb', (gltf) => {
  const obj = gltf.scene;
  scene.add(obj);
  const box = new THREE.Box3().setFromObject(obj);
  const center = box.getCenter(new THREE.Vector3());
  const size = box.getSize(new THREE.Vector3()).length();
  controls.target.copy(center);
  camera.position.set(center.x + size * 0.7, center.y + size * 0.35, center.z + size * 0.9);
  camera.lookAt(center);
}, undefined, (err) => {
  el.innerHTML = '<p style="padding:16px">Model failed to load.</p>';
  console.error(err);
});
(function tick(){
  requestAnimationFrame(tick);
  controls.update();
  renderer.render(scene, camera);
})();
window.addEventListener('resize', () => {
  camera.aspect = el.clientWidth / el.clientHeight;
  camera.updateProjectionMatrix();
  renderer.setSize(el.clientWidth, el.clientHeight);
});
</script>
<script>
function kv(label, value){ return `<div><b>${label}</b>${value}</div>`; }
fetch('/api/status').then(r => r.json()).then(s => {
  const r = s.robot || {};
  const hj = r.hottest_joint || {};
  document.getElementById('robot-state').innerHTML = [
    kv('Link', r.link + (r.configured ? ' · configured' : ' · NOT CONFIGURED')),
    kv('Mode', r.mode + ' (sim)'),
    kv('Armed', String(r.armed)),
    kv('Faulted', String(r.faulted)),
    kv('Battery', (r.battery_pct ?? '—') + ' % (simulated)'),
    kv('Hottest joint', `${hj.name ?? '—'} · ${hj.temp_c ?? '—'} °C (simulated)`),
    kv('State age', (r.state_age_s ?? '—') + ' s (simulated)'),
    kv('Alerts', (r.alerts && r.alerts.length) ? r.alerts.join(', ') : 'none'),
    kv('Motion', s.motion),
    kv('Voice', `${s.voice.provider} ${s.voice.model} · ` +
       (s.voice.configured ? '<span class="ok">configured</span>'
                           : '<span class="bad">not configured</span>')),
  ].join('');
  const w = s.wallet;
  document.getElementById('wallet-state').innerHTML = w
    ? kv('Asimov wallet (display only)',
         `<span class="mono">${w.address}</span><br>` +
         (w.balance_sol == null ? 'balance unavailable'
                                : w.balance_sol + ' SOL'))
    : kv('Asimov wallet', 'wallet not configured');
}).catch(() => {
  document.getElementById('robot-state').innerHTML =
    '<div class="bad">/api/status unreachable</div>';
});
</script>
</body>
</html>
"""


def main():
    sections = []
    for anchor, title, rel in DOCS:
        with open(os.path.join(REPO, rel)) as f:
            md = f.read()
        sections.append(
            f'<section class="doc" id="{anchor}">\n{md_to_html(md)}\n</section>')
    name, joints = glb_joints(GLB)
    rows = []
    for j in joints:
        lo = j.get("lowerLimit", "—")
        hi = j.get("upperLimit", "—")
        connects = " → ".join(
            x for x in [j.get("body0"), j.get("body1")] if x) or "—"
        rows.append(
            f"<tr><td>{html.escape(str(j.get('name', '—')))}</td>"
            f"<td>{html.escape(str(j.get('axis', '—')))}</td>"
            f"<td>{lo}</td><td>{hi}</td>"
            f"<td>{html.escape(connects)}</td></tr>")
    page = TEMPLATE.replace("__DOC_SECTIONS__", "\n".join(sections))
    page = page.replace("__JOINT_ROWS__", "\n".join(rows))
    with open(OUT, "w") as f:
        f.write(page)
    print(f"wrote {OUT} ({len(page)} bytes, {len(joints)} GLB joints, "
          f"model name: {name})")


if __name__ == "__main__":
    main()
