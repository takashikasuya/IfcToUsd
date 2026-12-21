"""法線が三角形の巻き順と一致し、要素の回転が掛かっていること（#95）。

IFC の要素の配置の回転は頂点に焼き込んでいる（``usd.append_prim``）。法線にも同じ回転を掛け、
符号は IfcOpenShell の出力のまま（巻き順と同じ向き）にする。USD の faceVarying の ``normals`` と、
``export-gltf`` の GLB の ``NORMAL`` の両方で、全三角形について ``dot(面の法線, 頂点の法線) > 0`` を確かめる。
"""

from __future__ import annotations

import json
import math
import struct
from pathlib import Path

import numpy as np
import ifcopenshell.api.geometry
from pxr import Gf, Usd, UsdGeom

from ifc2usd import convert
from ifc2usd.gltf import export_gltf

import generate_fixture


def _rotated_fixture(path: Path, yaw_deg: float = 30.0) -> Path:
    """フィクスチャの壁 1 枚（Wall East）の配置を Z 軸まわりに回して書く。"""
    model = generate_fixture.build()
    wall = next(w for w in model.by_type("IfcWall") if w.Name == "Wall East")
    a = math.radians(yaw_deg)
    m = np.eye(4)
    m[:3, :3] = [[math.cos(a), -math.sin(a), 0], [math.sin(a), math.cos(a), 0], [0, 0, 1]]
    m[:3, 3] = [10.0, 3.0, 0.0]
    ifcopenshell.api.geometry.edit_object_placement(model, product=wall, matrix=m)
    model.write(str(path))
    return path


def _usd_face_checks(stage):
    """全メッシュの全面について (面の法線と normals の内積の最小, 面の数) を返す。"""
    worst, faces = 1.0, 0
    for prim in stage.Traverse():
        if not prim.IsA(UsdGeom.Mesh):
            continue
        mesh = UsdGeom.Mesh(prim)
        assert mesh.GetNormalsInterpolation() == UsdGeom.Tokens.faceVarying
        pts = mesh.GetPointsAttr().Get()
        idx = mesh.GetFaceVertexIndicesAttr().Get()
        counts = mesh.GetFaceVertexCountsAttr().Get()
        nrm = mesh.GetNormalsAttr().Get()
        assert mesh.GetOrientationAttr().Get() == UsdGeom.Tokens.rightHanded
        start = 0
        for c in counts:
            v = [Gf.Vec3d(pts[i]) for i in idx[start:start + c]]
            g = Gf.Cross(v[1] - v[0], v[2] - v[0])
            if g.GetLength() > 1e-9:
                g = g.GetNormalized()
                for k in range(c):
                    worst = min(worst, Gf.Dot(g, Gf.Vec3d(nrm[start + k]).GetNormalized()))
                faces += 1
            start += c
    return worst, faces


def test_usd_normals_follow_winding_and_rotation(tmp_path):
    usda = tmp_path / "rotated.usda"
    convert(_rotated_fixture(tmp_path / "rotated.ifc"), usda)
    stage = Usd.Stage.Open(str(usda))
    worst, faces = _usd_face_checks(stage)
    assert faces > 0
    # 平らな押し出しの壁なので、頂点の法線は面の法線と（ほぼ）同じ向き
    assert worst > 0.99


def test_rotated_wall_normals_are_rotated(tmp_path):
    """回した壁の側面の法線が、回転後の向き（30°）を向いている。"""
    usda = tmp_path / "rotated.usda"
    convert(_rotated_fixture(tmp_path / "rotated.ifc"), usda)
    stage = Usd.Stage.Open(str(usda))
    horizontal = set()
    for prim in stage.Traverse():
        if not prim.IsA(UsdGeom.Mesh) or "Wall East" not in str(prim.GetParent().GetCustomData().get("Name", "")):
            continue
        for n in UsdGeom.Mesh(prim).GetNormalsAttr().Get():
            if abs(n[2]) < 1e-6:
                horizontal.add(round(math.degrees(math.atan2(n[1], n[0])) % 90.0, 3))
    # 回していなければ側面の法線は 0° / 90° …（% 90 で 0）。回した壁では 30°
    assert horizontal == {30.0}


def _glb(path: Path):
    data = path.read_bytes()
    jlen = struct.unpack("<I", data[12:16])[0]
    gltf = json.loads(data[20:20 + jlen])
    bin_start = 20 + jlen + 8
    return gltf, data[bin_start:]


def _accessor(gltf, binary, i):
    acc = gltf["accessors"][i]
    view = gltf["bufferViews"][acc["bufferView"]]
    off = view.get("byteOffset", 0) + acc.get("byteOffset", 0)
    width = {"SCALAR": 1, "VEC3": 3}[acc["type"]]
    fmt = {5126: "f", 5125: "I", 5123: "H", 5121: "B"}[acc["componentType"]]
    size = struct.calcsize("<" + fmt)
    stride = view.get("byteStride", size * width)
    out = []
    for k in range(acc["count"]):
        vals = struct.unpack_from("<" + fmt * width, binary, off + k * stride)
        out.append(vals if width > 1 else vals[0])
    return out


def test_glb_normals_follow_winding(tmp_path):
    usda = tmp_path / "rotated.usda"
    convert(_rotated_fixture(tmp_path / "rotated.ifc"), usda)
    out = tmp_path / "rotated.glb"
    export_gltf(Usd.Stage.Open(str(usda)), str(out))
    gltf, binary = _glb(out)
    worst, tris = 1.0, 0
    for mesh in gltf["meshes"]:
        for prim in mesh["primitives"]:
            pos = np.array(_accessor(gltf, binary, prim["attributes"]["POSITION"]))
            nrm = np.array(_accessor(gltf, binary, prim["attributes"]["NORMAL"]))
            idx = _accessor(gltf, binary, prim["indices"]) if "indices" in prim else list(range(len(pos)))
            for t in range(0, len(idx), 3):
                a, b, c = idx[t:t + 3]
                g = np.cross(pos[b] - pos[a], pos[c] - pos[a])
                if np.linalg.norm(g) < 1e-9:
                    continue
                s = nrm[a] + nrm[b] + nrm[c]
                worst = min(worst, float(np.dot(g / np.linalg.norm(g), s / np.linalg.norm(s))))
                tris += 1
    assert tris > 0
    assert worst > 0.99
