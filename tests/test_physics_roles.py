"""`convert --physics-roles`（IMS の physics-roles-v1 → USD Physics）のテスト。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import ifcopenshell
import pytest
from pxr import Usd, UsdPhysics, UsdShade

from ifc2usd import ConvertScope, convert
from ifc2usd.cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "minimal.ifc"


def _guid(name: str) -> str:
    model = ifcopenshell.open(str(FIXTURE))
    return next(e.GlobalId for e in model.by_type("IfcRoot") if getattr(e, "Name", None) == name)


def _write_roles(path: Path, elements: list, **extra) -> Path:
    doc = {"format": "physics-roles-v1", "profile": {"sha256": "p" * 8}, "elements": elements, **extra}
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _mesh_of(stage, guid: str):
    for prim in stage.Traverse():
        if prim.GetCustomDataByKey("GUID") == guid:
            return stage.GetPrimAtPath(prim.GetPath().AppendChild("mesh"))
    raise AssertionError(guid)


@pytest.fixture(scope="module")
def names():
    model = ifcopenshell.open(str(FIXTURE))
    return [e.Name for e in model.by_type("IfcWall")]


@pytest.fixture
def roles_file(tmp_path, names):
    a, b = _guid(names[0]), _guid(names[1])
    mat = {"staticFriction": 0.5, "dynamicFriction": 0.4, "restitution": 0.1, "source": "profile"}
    return _write_roles(
        tmp_path / "roles.json",
        [
            {"globalId": a, "role": "static", "approximation": "convexDecomposition", "material": mat},
            {"globalId": b, "role": "ignore", "approximation": None, "material": None},
        ],
    ), a, b


def test_static_gets_collision_and_others_do_not(tmp_path, roles_file):
    path, a, b = roles_file
    out = tmp_path / "o.usda"
    convert(FIXTURE, out, physics_roles=path)
    stage = Usd.Stage.Open(str(out))
    mesh_a, mesh_b = _mesh_of(stage, a), _mesh_of(stage, b)
    assert mesh_a.HasAPI(UsdPhysics.CollisionAPI)
    assert mesh_a.HasAPI(UsdPhysics.MeshCollisionAPI)
    assert not mesh_a.HasAPI(UsdPhysics.RigidBodyAPI)
    assert UsdPhysics.MeshCollisionAPI(mesh_a).GetApproximationAttr().Get() == "convexDecomposition"
    assert not mesh_b.HasAPI(UsdPhysics.CollisionAPI)
    assert not mesh_b.HasAPI(UsdPhysics.MeshCollisionAPI)


def test_physics_material_bound_with_physics_purpose(tmp_path, roles_file):
    path, a, _ = roles_file
    plain = tmp_path / "plain.usda"
    convert(FIXTURE, plain)
    out = tmp_path / "o.usda"
    convert(FIXTURE, out, physics_roles=path)
    stage = Usd.Stage.Open(str(out))
    mesh = _mesh_of(stage, a)
    bound = UsdShade.MaterialBindingAPI(mesh).ComputeBoundMaterial("physics")[0]
    assert bound.GetPath().GetParentPath() == "/PhysicsMaterials"
    api = UsdPhysics.MaterialAPI(bound.GetPrim())
    assert api.GetStaticFrictionAttr().Get() == pytest.approx(0.5)
    assert api.GetDynamicFrictionAttr().Get() == pytest.approx(0.4)
    assert api.GetRestitutionAttr().Get() == pytest.approx(0.1)
    # 表示用バインドは変わらない
    plain_stage = Usd.Stage.Open(str(plain))
    ref = _mesh_of(plain_stage, a)
    assert (
        UsdShade.MaterialBindingAPI(mesh).ComputeBoundMaterial()[0].GetPath()
        == UsdShade.MaterialBindingAPI(ref).ComputeBoundMaterial()[0].GetPath()
    )


def test_same_material_values_are_shared(tmp_path, names):
    mat = {"staticFriction": 0.6, "dynamicFriction": 0.5, "restitution": 0.0}
    path = _write_roles(
        tmp_path / "r.json",
        [{"globalId": _guid(n), "role": "static", "approximation": "convexHull", "material": mat} for n in names],
    )
    out = tmp_path / "o.usda"
    convert(FIXTURE, out, physics_roles=path)
    stage = Usd.Stage.Open(str(out))
    assert len(stage.GetPrimAtPath("/PhysicsMaterials").GetChildren()) == 1


@pytest.mark.parametrize("y_up,expected", [(False, (0, 0, -1)), (True, (0, -1, 0))])
def test_physics_scene_gravity_follows_up_axis(tmp_path, roles_file, y_up, expected):
    out = tmp_path / "o.usda"
    convert(FIXTURE, out, y_up=y_up, physics_roles=roles_file[0])
    stage = Usd.Stage.Open(str(out))
    scene = UsdPhysics.Scene(stage.GetPrimAtPath("/PhysicsScene"))
    assert tuple(scene.GetGravityDirectionAttr().Get()) == expected
    assert scene.GetGravityMagnitudeAttr().Get() == pytest.approx(9.81)


def test_root_custom_data_records_sha256(tmp_path, roles_file):
    path = roles_file[0]
    out = tmp_path / "o.usda"
    convert(FIXTURE, out, physics_roles=path)
    stage = Usd.Stage.Open(str(out))
    rec = dict(stage.GetDefaultPrim().GetCustomDataByKey("physicsRoles"))
    assert rec["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert rec["format"] == "physics-roles-v1"
    assert rec["profileSha256"] == "pppppppp"


def test_without_option_output_is_unchanged(tmp_path):
    a, b = tmp_path / "a.usda", tmp_path / "b.usda"
    convert(FIXTURE, a)
    convert(FIXTURE, b)
    assert a.read_bytes() == b.read_bytes()
    stage = Usd.Stage.Open(str(a))
    assert not stage.GetPrimAtPath("/PhysicsScene")
    assert stage.GetDefaultPrim().GetCustomDataByKey("physicsRoles") is None


def test_element_without_mesh_in_scope_is_ignored(tmp_path, roles_file, names):
    path, a, b = roles_file
    out = tmp_path / "o.usda"
    convert(FIXTURE, out, scope=ConvertScope(global_ids=(b,)), physics_roles=path)
    stage = Usd.Stage.Open(str(out))
    assert stage.GetPrimAtPath("/PhysicsScene")
    assert not any(p.HasAPI(UsdPhysics.CollisionAPI) for p in stage.Traverse())


_MAT = {"staticFriction": 0.5, "dynamicFriction": 0.4, "restitution": 0.0}


def _bad_files(tmp_path, names):
    good = _guid(names[0])

    def doc(**kw):
        base = {"format": "physics-roles-v1", "elements": [{"globalId": good, "role": "static"}]}
        base.update(kw)
        p = tmp_path / f"bad{len(list(tmp_path.iterdir()))}.json"
        p.write_text(json.dumps(base))
        return p

    # 1e400 は JSON としては正しいが、Python では inf になる
    (tmp_path / "inf.json").write_text(
        '{"format": "physics-roles-v1", "elements": [{"globalId": "%s", "role": "static", '
        '"material": {"staticFriction": 0.5, "dynamicFriction": 0.4, "restitution": 1e400}}]}' % good
    )
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    return {
        "unknown-guid": doc(elements=[{"globalId": "0" * 22, "role": "static"}]),
        "unknown-role": doc(elements=[{"globalId": good, "role": "dynamic"}]),
        "unknown-approx": doc(elements=[{"globalId": good, "role": "static", "approximation": "sphere"}]),
        "format": doc(format="physics-roles-v2"),
        "negative-friction": doc(elements=[{"globalId": good, "role": "static", "material": dict(_MAT, staticFriction=-0.1)}]),
        "infinite-restitution": tmp_path / "inf.json",
        "broken": broken,
        "missing": tmp_path / "nope.json",
    }


@pytest.mark.parametrize(
    "case",
    ["unknown-guid", "unknown-role", "unknown-approx", "format", "negative-friction", "infinite-restitution",
     "broken", "missing"],
)
def test_invalid_input_exits_with_2(tmp_path, names, case):
    path = _bad_files(tmp_path, names)[case]
    with pytest.raises(SystemExit) as exc:
        main(["convert", str(FIXTURE), "-o", str(tmp_path / "o.usda"), "--physics-roles", str(path)])
    assert exc.value.code == 2


def test_cli_end_to_end_and_help(tmp_path, roles_file, capsys):
    out = tmp_path / "o.usda"
    assert main(["convert", str(FIXTURE), "-o", str(out), "--physics-roles", str(roles_file[0])]) == 0
    assert Usd.Stage.Open(str(out)).GetPrimAtPath("/PhysicsScene")
    with pytest.raises(SystemExit):
        main(["convert", "--help"])
    assert "--physics-roles" in capsys.readouterr().out
