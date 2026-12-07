#!/usr/bin/env python3
"""Bake the MuJoCo body tree from client/public/asimov/asimov.xml into
asimov_app/public/asimov/skeleton.json for the digital-twin page.

Run from the repo root or the asimov_app dir:
    python3 asimov_app/build_skeleton.py
The output JSON is committed; the twin page loads it at runtime.
Coordinates stay in the MuJoCo frame (Z-up); the page wraps the robot in a
group rotated -90 deg about X to land in three.js Y-up space.
"""
import json
import os
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "client", "public", "asimov", "asimov.xml")
FALLBACK_SRC = os.path.join(HERE, "public", "asimov", "asimov.xml")
OUT = os.path.join(HERE, "public", "asimov", "skeleton.json")


def floats(text, default):
    if not text:
        return default
    return [float(x) for x in text.split()]


def parse_body(el, mesh_files, joints_out):
    body = {
        "name": el.get("name"),
        "pos": floats(el.get("pos"), [0.0, 0.0, 0.0]),
        "quat": floats(el.get("quat"), [1.0, 0.0, 0.0, 0.0]),  # MuJoCo wxyz
        "joints": [],
        "geoms": [],
        "children": [],
    }
    for child in el:
        if child.tag == "joint":
            j = {
                "name": child.get("name"),
                "type": child.get("type", "hinge"),
                "axis": floats(child.get("axis"), [0.0, 0.0, 1.0]),
                "range": floats(child.get("range"), None),
                "ref": float(child.get("ref", 0.0)),
            }
            body["joints"].append(j)
            joints_out.append({**j, "body": body["name"]})
        elif child.tag == "freejoint":
            j = {"name": child.get("name"), "type": "free", "axis": None,
                 "range": None, "ref": 0.0}
            body["joints"].append(j)
            joints_out.append({**j, "body": body["name"]})
        elif child.tag == "geom" and child.get("type") == "mesh":
            mesh_name = child.get("mesh")
            body["geoms"].append({
                "mesh": mesh_name,
                "file": mesh_files.get(mesh_name),
                "pos": floats(child.get("pos"), [0.0, 0.0, 0.0]),
                "quat": floats(child.get("quat"), [1.0, 0.0, 0.0, 0.0]),
            })
        elif child.tag == "body":
            body["children"].append(parse_body(child, mesh_files, joints_out))
    return body


def main():
    src = SRC if os.path.exists(SRC) else FALLBACK_SRC
    tree = ET.parse(src)
    root = tree.getroot()

    mesh_files = {}
    for mesh in root.iter("mesh"):
        mesh_files[mesh.get("name")] = mesh.get("file")

    worldbody = root.find("worldbody")
    joints_out = []
    roots = [parse_body(b, mesh_files, joints_out)
             for b in worldbody if b.tag == "body"]

    placements = []

    def collect(body):
        for g in body["geoms"]:
            placements.append({"body": body["name"], "mesh": g["mesh"],
                               "file": g["file"]})
        for c in body["children"]:
            collect(c)

    for r in roots:
        collect(r)

    skeleton = {
        "model": root.get("model"),
        "source": "client/public/asimov/asimov.xml (MuJoCo)",
        "meshFiles": mesh_files,
        "roots": roots,
        "joints": joints_out,
        "placements": placements,
        "counts": {
            "bodies": sum(1 for _ in iter_bodies(roots)),
            "meshPlacements": len(placements),
            "joints": len(joints_out),
            "hingeJoints": sum(1 for j in joints_out if j["type"] == "hinge"),
        },
    }
    with open(OUT, "w") as f:
        json.dump(skeleton, f, indent=1)
    print("wrote", OUT)
    print(json.dumps(skeleton["counts"], indent=2))
    missing = [p for p in placements if not p["file"]]
    print("placements without file:", missing)


def iter_bodies(roots):
    for r in roots:
        yield r
        yield from iter_bodies(r["children"])


if __name__ == "__main__":
    main()
