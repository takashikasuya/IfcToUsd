"""`--physics-roles` の articulated（扉の関節 → UsdPhysics.Revolute/PrismaticJoint）のテスト。"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import ifcopenshell
import ifcopenshell.api.geometry
import ifcopenshell.api.root
import ifcopenshell.api.spatial
import numpy as np
import pytest
from pxr import Gf, Usd, UsdGeom, UsdPhysics

sys.path.insert(0, str(Path(__file__).parent))
import generate_fixture  # noqa: E402

from ifc2usd import convert  # noqa: E402
from ifc2usd.physics import load_physics_roles  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "minimal.ifc"


def _build_ifc(path: Path, mm: bool) -> dict:
    """幅 1m・厚 0.05m・高 2m の扉 3 枚（回転×2、引き戸）と、部品用の要素 1 つを作る。"""
    model = generate_fixture.build(millimetres=mm)
    s = 1000.0 if mm else 1.0
    storey = model.by_type("IfcBuildingStorey")[0]
    body = model.by_type("IfcGeometricRepresentationSubContext")[0]
    builder = generate_fixture.ifcopenshell.util.shape_builder.ShapeBuilder(model)
    ids = {}
    for name, cls, x in (
        ("Left", "IfcDoor", 1.0),
        ("Right", "IfcDoor", 3.0),
        ("Slide", "IfcDoor", 5.0),
        ("Frame", "IfcBuildingElementProxy", 1.0),
    ):
        ent = ifcopenshell.api.root.create_entity(model, ifc_class=cls, name=name)
        profile = builder.rectangle(size=np.array([1.0 * s, 0.05 * s]))
        solid = builder.extrude(profile, magnitude=2.0 * s, position=np.array([x * s, 1.0 * s, 0.0]))
        rep = builder.get_representation(body, [solid])
        ifcopenshell.api.geometry.assign_representation(model, product=ent, representation=rep)
        ifcopenshell.api.spatial.assign_container(model, products=[ent], relating_structure=storey)
        ids[name] = ent.GlobalId
    model.write(str(path))
    return ids


def _revolute(origin, direction, opens, lower=0.0, upper=90.0, scale=1.0, state="confirmed"):
    return {
        "type": "revolute", "state": state,
        "source": {"operationType": "SINGLE_SWING_LEFT", "from": "operationType", "geometry": "bbox"},
        "limits": {"unit": "deg", "lower": lower, "upper": upper},
        "lengthUnitScale": scale, "assumptionId": "A-1" if state == "confirmed" else None,
        "axis": {"origin": origin, "direction": direction}, "opensToward": opens,
    }


def _prismatic(direction, upper, scale=1.0):
    return {
        "type": "prismatic", "state": "needs-review",
        "source": {"operationType": "SLIDING_TO_LEFT", "from": "operationType", "geometry": "bbox"},
        "limits": {"unit": "model", "lower": 0.0, "upper": upper},
        "lengthUnitScale": scale, "direction": direction,
    }


def _door(gid, joint, passability="passable"):
    return {"globalId": gid, "role": "articulated", "passability": passability, "joint": joint}


def _roles(path, elements):
    path.write_text(json.dumps({"format": "physics-roles-v1", "elements": elements}))
    return path


def _setup(tmp_path, mm=False):
    ifc = tmp_path / "doors.ifc"
    return ifc, _build_ifc(ifc, mm)


def _joint(stage, gid):
    for prim in stage.GetPrimAtPath("/PhysicsJoints").GetChildren():
        if prim.GetCustomDataByKey("ifcGlobalId") == gid:
            return prim
    raise AssertionError(gid)


def _world_frame0(j):
    """関節の原点と X 軸（ワールド）。body0 が空なので localPos0/Rot0 がワールド。"""
    p = Gf.Vec3d(j.GetLocalPos0Attr().Get())
    r = Gf.Rotation(Gf.Quatd(j.GetLocalRot0Attr().Get()))
    return p, r.TransformDir(Gf.Vec3d(1, 0, 0))


def _frame1_world(j, body):
    """body1 側のフレームをワールドへ直す。frame0 と一致するはず。"""
    m = Gf.Matrix4d(1.0)
    m.SetRotateOnly(Gf.Rotation(Gf.Quatd(j.GetLocalRot1Attr().Get())))
    m.SetTranslateOnly(Gf.Vec3d(j.GetLocalPos1Attr().Get()))
    world = m * UsdGeom.Xformable(body).ComputeLocalToWorldTransform(Usd.TimeCode.Default())
    return world.ExtractTranslation(), world.TransformDir(Gf.Vec3d(1, 0, 0))


def _close(a, b):
    return all(abs(x - y) < 1e-4 for x, y in zip(a, b))


@pytest.mark.parametrize("y_up", [False, True])
def test_revolute_and_prismatic_joints(tmp_path, y_up):
    ifc, ids = _setup(tmp_path)
    s2 = 1 / math.sqrt(2)
    roles = _roles(tmp_path / "r.json", [
        _door(ids["Left"], _revolute([1.0, 1.0, 0.0], [0, 0, 1], [0, 1, 0], 0, 90)),
        _door(ids["Right"], _revolute([4.0, 1.0, 0.0], [0, 0, -1], [0, 1, 0], 0, 100)),
        _door(ids["Slide"], _prismatic([s2, s2, 0], 0.9), "blocked"),
        {"globalId": ids["Frame"], "role": "ignore", "parent": ids["Left"], "joint": None},
    ])
    out = tmp_path / "o.usda"
    convert(ifc, out, y_up=y_up, physics_roles=roles)
    stage = Usd.Stage.Open(str(out))
    root = UsdGeom.Xformable(stage.GetDefaultPrim()).ComputeLocalToWorldTransform(Usd.TimeCode.Default())

    def world(v, point=True):
        v = Gf.Vec3d(*v)
        return tuple(root.Transform(v) if point else root.TransformDir(v))

    jl, jr, js = (_joint(stage, ids[n]) for n in ("Left", "Right", "Slide"))
    assert jl.IsA(UsdPhysics.RevoluteJoint) and jr.IsA(UsdPhysics.RevoluteJoint)
    assert js.IsA(UsdPhysics.PrismaticJoint)

    for prim, gid, origin, direction in (
        (jl, ids["Left"], (1, 1, 0), (0, 0, 1)),
        (jr, ids["Right"], (4, 1, 0), (0, 0, -1)),
        (js, ids["Slide"], None, (s2, s2, 0)),
    ):
        j = UsdPhysics.Joint(prim)
        body = stage.GetPrimAtPath(j.GetBody1Rel().GetTargets()[0])
        assert body.GetName() == "mesh" and body.GetParent().GetCustomDataByKey("GUID") == gid
        assert not j.GetBody0Rel().GetTargets()
        assert body.HasAPI(UsdPhysics.RigidBodyAPI) and body.HasAPI(UsdPhysics.CollisionAPI)
        assert prim.GetAttribute("physics:axis").Get() == "X"
        p0, x0 = _world_frame0(j)
        p1, x1 = _frame1_world(j, body)
        assert _close(x0, world(direction, point=False))
        if origin is not None:
            assert _close(p0, world(origin))
        assert _close(p0, p1) and _close(x0, x1)

    r = UsdPhysics.RevoluteJoint(jl)
    assert (r.GetLowerLimitAttr().Get(), r.GetUpperLimitAttr().Get()) == (0.0, 90.0)
    assert UsdPhysics.RevoluteJoint(jr).GetUpperLimitAttr().Get() == 100.0
    p = UsdPhysics.PrismaticJoint(js)
    assert p.GetLowerLimitAttr().Get() == 0.0
    assert p.GetUpperLimitAttr().Get() == pytest.approx(0.9)

    cd = jl.GetCustomData()
    assert cd["state"] == "confirmed" and cd["assumptionId"] == "A-1"
    assert cd["operationType"] == "SINGLE_SWING_LEFT" and cd["passability"] == "passable"
    assert _close(cd["opensToward"], world((0, 1, 0), point=False))
    assert js.GetCustomDataByKey("state") == "needs-review"
    assert js.GetCustomDataByKey("passability") == "blocked"
    # 部品（parent あり）は剛体にも衝突体にもならない
    frame = next(q for q in stage.Traverse() if q.GetCustomDataByKey("GUID") == ids["Frame"])
    assert not frame.GetChild("mesh").HasAPI(UsdPhysics.CollisionAPI)


def test_millimetre_model_converts_limits_and_origin(tmp_path):
    ifc, ids = _setup(tmp_path, mm=True)
    roles = _roles(tmp_path / "r.json", [
        _door(ids["Slide"], _prismatic([1, 0, 0], 900.0, scale=0.001)),
        _door(ids["Left"], _revolute([1000.0, 1000.0, 0.0], [0, 0, 1], [0, 1, 0], scale=0.001)),
    ])
    out = tmp_path / "o.usda"
    convert(ifc, out, physics_roles=roles)
    stage = Usd.Stage.Open(str(out))
    assert UsdGeom.GetStageMetersPerUnit(stage) == 1.0
    p = UsdPhysics.PrismaticJoint(_joint(stage, ids["Slide"]))
    assert p.GetUpperLimitAttr().Get() == pytest.approx(0.9)
    pos, _ = _world_frame0(UsdPhysics.RevoluteJoint(_joint(stage, ids["Left"])))
    assert _close(pos, (1.0, 1.0, 0.0))


def test_no_articulated_writes_no_joints_and_is_deterministic(tmp_path):
    roles = _roles(tmp_path / "r.json", [])
    a, b = tmp_path / "a.usda", tmp_path / "b.usda"
    convert(FIXTURE, a, physics_roles=roles)
    convert(FIXTURE, b, physics_roles=roles)
    assert a.read_bytes() == b.read_bytes()
    assert "PhysicsJoints" not in a.read_text()
    # joint / passability / parent を持たない古い形式もそのまま読める
    old = _roles(tmp_path / "old.json", [{"globalId": "x", "role": "static"}])
    assert load_physics_roles(old).elements[0].joint is None


def test_new_format_fields_do_not_change_output_without_articulated(tmp_path):
    """joint/passability/parent を足しても、articulated が無ければ出力は旧形式と同一。"""
    model = ifcopenshell.open(str(FIXTURE))
    a, b = sorted(e.GlobalId for e in model.by_type("IfcWall"))[:2]
    old = _roles(tmp_path / "old.json", [
        {"globalId": a, "role": "static", "approximation": "convexHull"},
        {"globalId": b, "role": "ignore"},
    ])
    new = _roles(tmp_path / "new.json", [
        {"globalId": a, "role": "static", "approximation": "convexHull",
         "passability": "blocked", "joint": None},
        {"globalId": b, "role": "ignore", "passability": "passable", "parent": None, "joint": None},
    ])
    o, n = tmp_path / "o.usda", tmp_path / "n.usda"
    convert(FIXTURE, o, physics_roles=old)
    convert(FIXTURE, n, physics_roles=new)
    # 役割表ファイル自体の sha256（ルートの customData）だけは入力が違うので除いて比べる
    def body(p):
        return [ln for ln in p.read_text().splitlines() if "sha256" not in ln.lower()]

    assert body(o) == body(n)
    assert "PhysicsJoints" not in n.read_text()


def test_double_door_two_leaves_mirror_hinges(tmp_path):
    """両開き: 左右の羽根が反対側の縁を軸に、同じ側（+Y）へ開く。"""
    ifc, ids = _setup(tmp_path)
    roles = _roles(tmp_path / "r.json", [
        _door(ids["Left"], _revolute([1.0, 1.0, 0.0], [0, 0, 1], [0, 1, 0], 0, 90)),
        _door(ids["Right"], _revolute([4.0, 1.0, 0.0], [0, 0, -1], [0, 1, 0], 0, 90)),
    ])
    out = tmp_path / "o.usda"
    convert(ifc, out, physics_roles=roles)
    stage = Usd.Stage.Open(str(out))
    frames = []
    for n in ("Left", "Right"):
        prim = _joint(stage, ids[n])
        j = UsdPhysics.Joint(prim)
        body = stage.GetPrimAtPath(j.GetBody1Rel().GetTargets()[0])
        assert body.GetParent().GetCustomDataByKey("GUID") == ids[n]
        p0, x0 = _world_frame0(j)
        p1, x1 = _frame1_world(j, body)
        assert _close(p0, p1) and _close(x0, x1)
        frames.append((p0, x0))
    root = UsdGeom.Xformable(stage.GetDefaultPrim()).ComputeLocalToWorldTransform(Usd.TimeCode.Default())
    assert _close(frames[0][0], root.Transform(Gf.Vec3d(1, 1, 0)))
    assert _close(frames[1][0], root.Transform(Gf.Vec3d(4, 1, 0)))
    assert _close(frames[0][1], [-c for c in frames[1][1]])  # 軸は逆向き


def test_huge_finite_direction_does_not_overflow(tmp_path):
    ifc, ids = _setup(tmp_path)
    roles = _roles(tmp_path / "r.json", [
        _door(ids["Left"], _revolute([1.0, 1.0, 0.0], [1e308, 1e308, 0], [0, 1, 0])),
    ])
    out = tmp_path / "o.usda"
    convert(ifc, out, physics_roles=roles)
    stage = Usd.Stage.Open(str(out))
    root = UsdGeom.Xformable(stage.GetDefaultPrim()).ComputeLocalToWorldTransform(Usd.TimeCode.Default())
    _, x0 = _world_frame0(UsdPhysics.Joint(_joint(stage, ids["Left"])))
    assert _close(x0, root.TransformDir(Gf.Vec3d(1, 1, 0)).GetNormalized())


@pytest.mark.parametrize("passability", [None, "sometimes"])
def test_articulated_requires_valid_passability(tmp_path, passability):
    j = _revolute([1.0, 1.0, 0.0], [0, 0, 1], [0, 1, 0])
    el = {"globalId": "g", "role": "articulated", "joint": j}
    if passability is not None:
        el["passability"] = passability
    with pytest.raises(ValueError, match="passability"):
        load_physics_roles(_roles(tmp_path / "r.json", [el]))
    el["passability"] = None
    with pytest.raises(ValueError, match="needs passability"):
        load_physics_roles(_roles(tmp_path / "r2.json", [el]))


def _bad(tmp_path, ids, mutate):
    joint = _revolute([1.0, 1.0, 0.0], [0, 0, 1], [0, 1, 0])
    mutate(joint)
    return _roles(tmp_path / "bad.json", [_door(ids["Left"], joint)])


@pytest.mark.parametrize("mutate,reason", [
    (lambda j: j.update(type="screw"), "joint type"),
    (lambda j: j.update(state="maybe"), "joint state"),
    (lambda j: j["limits"].update(unit="rad"), "limits unit"),
    (lambda j: j["axis"].update(origin=[1, 2]), "exactly 3"),
    (lambda j: j["axis"].update(direction=[0, 0, float("nan")]), "finite"),
    (lambda j: j["limits"].update(lower=10, upper=5), "lower > "),
    (lambda j: j.update(lengthUnitScale=0), "lengthUnitScale"),
    (lambda j: j["axis"].update(direction=[0, 0, 0]), "must not be zero"),
])
def test_invalid_joint_rejected_with_reason(tmp_path, mutate, reason):
    _, ids = _setup(tmp_path)
    with pytest.raises(ValueError, match=reason):
        load_physics_roles(_bad(tmp_path, ids, mutate))


def test_articulated_requires_door_and_joint(tmp_path):
    ifc, ids = _setup(tmp_path)
    roles = _roles(tmp_path / "r.json", [_door(ids["Frame"], _prismatic([1, 0, 0], 1.0))])
    with pytest.raises(ValueError, match="only valid for IfcDoor"):
        convert(ifc, tmp_path / "o.usda", physics_roles=roles)
    nojoint = _roles(tmp_path / "n.json", [
        {"globalId": ids["Left"], "role": "articulated", "passability": "passable"}])
    with pytest.raises(ValueError, match="needs a joint"):
        load_physics_roles(nojoint)


def test_static_part_with_parent_gets_no_collision(tmp_path):
    ifc, ids = _setup(tmp_path)
    roles = _roles(tmp_path / "r.json", [
        _door(ids["Left"], _revolute([1.0, 1.0, 0.0], [0, 0, 1], [0, 1, 0])),
        {"globalId": ids["Frame"], "role": "static", "parent": ids["Left"], "joint": None},
    ])
    out = tmp_path / "o.usda"
    convert(ifc, out, physics_roles=roles)
    stage = Usd.Stage.Open(str(out))
    frame = next(p for p in stage.Traverse() if p.GetCustomDataByKey("GUID") == ids["Frame"])
    for prim in [frame, *frame.GetChildren()]:
        assert not prim.HasAPI(UsdPhysics.CollisionAPI)
        assert not prim.HasAPI(UsdPhysics.RigidBodyAPI)


@pytest.mark.parametrize("mutate,reason", [
    (lambda j: j["source"].pop("operationType"), "operationType"),
    (lambda j: j["source"].update(operationType=""), "operationType"),
    (lambda j: j["source"].pop("from"), "source.from"),
    (lambda j: j["source"].pop("geometry"), "source.geometry"),
])
def test_incomplete_source_rejected(tmp_path, mutate, reason):
    _, ids = _setup(tmp_path)
    with pytest.raises(ValueError, match=reason):
        load_physics_roles(_bad(tmp_path, ids, mutate))


def test_articulated_with_parent_or_part_with_joint_rejected(tmp_path):
    _, ids = _setup(tmp_path)
    j = _revolute([1.0, 1.0, 0.0], [0, 0, 1], [0, 1, 0])
    el = _door(ids["Left"], j)
    el["parent"] = "missing"
    with pytest.raises(ValueError, match="must not have a parent"):
        load_physics_roles(_roles(tmp_path / "a.json", [el]))
    part = {"globalId": ids["Frame"], "role": "ignore", "parent": ids["Left"], "joint": j}
    with pytest.raises(ValueError, match="joint must be null"):
        load_physics_roles(_roles(tmp_path / "b.json", [part]))
    stat = {"globalId": ids["Frame"], "role": "static", "joint": j}
    with pytest.raises(ValueError, match="only valid for articulated"):
        load_physics_roles(_roles(tmp_path / "c.json", [stat]))


def test_static_with_parent_keeps_collision_without_doors(tmp_path):
    ifc, ids = _setup(tmp_path)
    roles = _roles(tmp_path / "r.json", [
        {"globalId": ids["Frame"], "role": "static", "parent": "whatever"},
    ])
    out = tmp_path / "o.usda"
    convert(ifc, out, physics_roles=roles)
    stage = Usd.Stage.Open(str(out))
    frame = next(p for p in stage.Traverse() if p.GetCustomDataByKey("GUID") == ids["Frame"])
    assert any(p.HasAPI(UsdPhysics.CollisionAPI) for p in [frame, *frame.GetChildren()])


def test_joint_names_do_not_collide_for_dollar_and_underscore():
    from ifc2usd.physics import _joint_name

    assert _joint_name("0abcdefghijklmnopqrst$") != _joint_name("0abcdefghijklmnopqrst_")
    assert _joint_name("a_D") != _joint_name("a$")


@pytest.mark.parametrize("y_up,origin,axis,top", [
    # 扉 Left のメッシュは x 1..2、y 1..1.05、z 0..2（Z-up）。蝶番は x=1, y=1 の縦の縁
    (False, (1.0, 1.0, 0.0), (0.0, 0.0, 1.0), (1.0, 1.0, 2.0)),
    # --y-up は (x, y, z) → (x, z, -y)
    (True, (1.0, 0.0, -1.0), (0.0, 1.0, 0.0), (1.0, 2.0, -1.0)),
])
def test_hinge_axis_matches_mesh_edge_hand_computed(tmp_path, y_up, origin, axis, top):
    """手計算の値と、メッシュの縁（ワールドの bbox）の両方に軸が一致する。"""
    ifc, ids = _setup(tmp_path)
    roles = _roles(tmp_path / "r.json", [
        _door(ids["Left"], _revolute([1.0, 1.0, 0.0], [0, 0, 1], [0, 1, 0])),
    ])
    out = tmp_path / "o.usda"
    convert(ifc, out, y_up=y_up, physics_roles=roles)
    stage = Usd.Stage.Open(str(out))
    j = UsdPhysics.Joint(_joint(stage, ids["Left"]))
    p0, x0 = _world_frame0(j)
    assert _close(p0, origin) and _close(x0, axis)
    body = stage.GetPrimAtPath(j.GetBody1Rel().GetTargets()[0])
    rng = UsdGeom.BBoxCache(Usd.TimeCode.Default(), ["default"]).ComputeWorldBound(body).ComputeAlignedRange()
    corners = [Gf.Vec3d(*(rng.GetMin()[i] if b >> i & 1 == 0 else rng.GetMax()[i] for i in range(3)))
               for b in range(8)]
    # 軸の原点と、軸に沿って扉の高さ 2m 進んだ点が、どちらもメッシュの bbox の角
    assert any(_close(p0, c) for c in corners)
    assert any(_close(top, c) for c in corners)
    assert _close(Gf.Vec3d(*top) - p0, Gf.Vec3d(*axis) * 2.0)


def test_articulated_mesh_defaults_to_convex_hull(tmp_path):
    """動く剛体は三角形メッシュ（none）を持てないので、既定の近似は convexHull。"""
    ifc, ids = _setup(tmp_path)
    roles = _roles(tmp_path / "r.json", [
        _door(ids["Left"], _revolute([1.0, 1.0, 0.0], [0, 0, 1], [0, 1, 0])),
        dict(_door(ids["Right"], _revolute([4.0, 1.0, 0.0], [0, 0, -1], [0, 1, 0])),
             approximation="convexDecomposition"),
        {"globalId": ids["Frame"], "role": "static"},
    ])
    out = tmp_path / "o.usda"
    convert(ifc, out, physics_roles=roles)
    stage = Usd.Stage.Open(str(out))

    def mesh(gid):
        return next(p for p in stage.Traverse() if p.GetCustomDataByKey("GUID") == gid).GetChild("mesh")

    left, right, frame = mesh(ids["Left"]), mesh(ids["Right"]), mesh(ids["Frame"])
    assert left.HasAPI(UsdPhysics.RigidBodyAPI)
    assert UsdPhysics.MeshCollisionAPI(left).GetApproximationAttr().Get() == "convexHull"
    assert UsdPhysics.MeshCollisionAPI(right).GetApproximationAttr().Get() == "convexDecomposition"
    # 静的な衝突体は従来どおり近似を書かない（既定の none = 三角形メッシュ）
    assert not UsdPhysics.MeshCollisionAPI(frame).GetApproximationAttr().HasAuthoredValue()
    assert not frame.HasAPI(UsdPhysics.RigidBodyAPI)


def test_articulated_with_approximation_none_rejected(tmp_path):
    _, ids = _setup(tmp_path)
    el = _door(ids["Left"], _revolute([1.0, 1.0, 0.0], [0, 0, 1], [0, 1, 0]))
    el["approximation"] = "none"
    with pytest.raises(ValueError, match="cannot use approximation 'none'"):
        load_physics_roles(_roles(tmp_path / "r.json", [el]))
