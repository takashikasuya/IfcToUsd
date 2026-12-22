"""`convert --include-spaces`（#96）：IfcSpace の形状を USD / GLB に出す。

部屋は回転・移動して置き、その部屋に壁を 1 枚置く（部屋に平行移動を付けると壁まで動く、という失敗を捕まえるため）。
"""

from __future__ import annotations

import json

import ifcopenshell
import ifcopenshell.api.aggregate
import ifcopenshell.api.geometry
import ifcopenshell.api.root
import ifcopenshell.api.spatial
import ifcopenshell.util.shape_builder
import numpy as np
import pytest
import trimesh
from pxr import Usd, UsdGeom

from ifc2usd.cli import convert, main
from ifc2usd.gltf import export_gltf
from ifc2usd.ifc import create_settings, get_space_geometry
from ifc2usd.scene_index import build_scene_json
from ifc2usd.serve import build_serve_directory
from ifc2usd.usd import SPACE_MESH_PRIM_NAME, elements_from_stage

from tests.test_space_geometry import _build_ifc_with_space


def _placement(angle_deg, translation):
    a = np.radians(angle_deg)
    m = np.eye(4)
    m[:2, :2] = [[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]]
    m[:3, 3] = translation
    return m


@pytest.fixture
def ifc(tmp_path):
    model, space = _build_ifc_with_space(space_origin=(0.0, 0.0, 0.0))
    ifcopenshell.api.geometry.edit_object_placement(model, product=space, matrix=_placement(30, (10.0, 20.0, 3.0)))
    wall = ifcopenshell.api.root.create_entity(model, ifc_class="IfcWall", name="Wall In Room")
    body = next(c for c in model.by_type("IfcGeometricRepresentationSubContext"))
    builder = ifcopenshell.util.shape_builder.ShapeBuilder(model)
    solid = builder.extrude(builder.rectangle(size=np.array([2.0, 0.1])), magnitude=2.5)
    ifcopenshell.api.geometry.assign_representation(
        model, product=wall, representation=builder.get_representation(body, [solid])
    )
    ifcopenshell.api.spatial.assign_container(model, products=[wall], relating_structure=space)
    ifcopenshell.api.geometry.edit_object_placement(model, product=wall, matrix=_placement(30, (11.0, 21.0, 3.0)))
    path = tmp_path / "rooms.ifc"
    model.write(str(path))
    return path, space.GlobalId, wall.GlobalId


def _bounds(points):
    points = np.asarray(points, dtype=float)
    return np.array([points.min(axis=0), points.max(axis=0)])


def _usd_world(prim):
    m = UsdGeom.Xformable(prim).ComputeLocalToWorldTransform(Usd.TimeCode.Default())
    return [tuple(m.Transform(tuple(map(float, p)))) for p in UsdGeom.Mesh(prim).GetPointsAttr().Get()]


def _glb_nodes(path):
    """GUID → (extras, ワールド座標の Trimesh)。メッシュを持つノードだけ。"""
    scene = trimesh.load(str(path))
    out = {}
    for name in scene.graph.nodes_geometry:
        matrix, geometry = scene.graph[name]
        extras = scene.graph.transforms.edge_data[(scene.graph.transforms.parents[name], name)].get("metadata", {})
        out[extras["guid"]] = (extras, scene.geometry[geometry].copy().apply_transform(matrix))
    return out


def _expected(ifc_path, y_up=False):
    model = ifcopenshell.open(str(ifc_path))
    [(guid, _, verts, _)] = list(get_space_geometry(create_settings(), model, y_up=y_up))
    return guid, _bounds(verts)


@pytest.mark.parametrize("y_up", [False, True])
def test_space_mesh_is_a_guide_at_its_world_position(ifc, tmp_path, y_up):
    path, space_guid, wall_guid = ifc
    stage = Usd.Stage.Open(str(convert(path, tmp_path / "s.usdc", y_up=y_up, include_spaces=True)))
    [prim] = [p for p in stage.Traverse() if p.GetName() == SPACE_MESH_PRIM_NAME]

    assert prim.GetParent().GetCustomDataByKey("GUID") == space_guid
    assert UsdGeom.Imageable(prim).ComputePurpose() == UsdGeom.Tokens.guide
    guid, expected = _expected(path, y_up)
    assert guid == space_guid
    np.testing.assert_allclose(_bounds(_usd_world(prim)), expected, atol=1e-5)


def test_default_output_has_no_space_geometry(ifc, tmp_path):
    path, _, _ = ifc
    stage = Usd.Stage.Open(str(convert(path, tmp_path / "s.usda")))
    assert not [p for p in stage.Traverse() if p.GetName() == SPACE_MESH_PRIM_NAME]


def test_building_elements_do_not_change(ifc, tmp_path):
    """部屋の形状は、要素を読む側（ボクセル化・scene.json）と壁の位置に影響しない。"""
    path, _, wall_guid = ifc
    plain = Usd.Stage.Open(str(convert(path, tmp_path / "plain.usdc")))
    rooms = Usd.Stage.Open(str(convert(path, tmp_path / "rooms.usdc", include_spaces=True)))
    [a], [b] = elements_from_stage(plain), elements_from_stage(rooms)
    assert a.guid == b.guid == wall_guid
    np.testing.assert_allclose(a.vertices, b.vertices)
    assert build_scene_json(plain) == build_scene_json(rooms)


@pytest.mark.parametrize("y_up", [False, True])
def test_glb_has_the_room_on_the_space_node(ifc, tmp_path, y_up):
    path, space_guid, wall_guid = ifc
    stage = Usd.Stage.Open(str(convert(path, tmp_path / "s.usdc", y_up=y_up, include_spaces=True)))
    export_gltf(stage, str(tmp_path / "with.glb"))
    export_gltf(stage, str(tmp_path / "without.glb"), include_spaces=False)
    rooms, plain = _glb_nodes(tmp_path / "with.glb"), _glb_nodes(tmp_path / "without.glb")

    assert set(rooms) == {space_guid, wall_guid}
    assert set(plain) == {wall_guid}
    extras, mesh = rooms[space_guid]
    assert (extras["class"], extras["name"]) == ("IfcSpace", "Room 101")
    np.testing.assert_allclose(mesh.bounds, _expected(path, y_up)[1], atol=1e-5)
    assert mesh.volume == pytest.approx(4.0 * 3.0 * 3.0, rel=1e-5)  # 面は外向き
    assert mesh.visual.material.alphaMode == "BLEND"
    # 部屋に置かれた壁は動かない
    np.testing.assert_allclose(rooms[wall_guid][1].bounds, plain[wall_guid][1].bounds, atol=1e-5)
    np.testing.assert_allclose(plain[wall_guid][1].bounds, _bounds(elements_from_stage(stage)[0].vertices), atol=1e-5)


def test_viewer_leaves_rooms_out(ifc, tmp_path):
    path, _, wall_guid = ifc
    usd = convert(path, tmp_path / "s.usdc", include_spaces=True)
    work = tmp_path / "work"
    work.mkdir()
    build_serve_directory(usd, work)
    assert set(_glb_nodes(work / "s.glb")) == {wall_guid}
    lod = json.loads((work / "s_voxels.json").read_text(encoding="utf-8"))["lods"][0]
    assert [e["guid"] for e in lod["elements"]] == [wall_guid]


def test_cli(ifc, tmp_path):
    path, space_guid, wall_guid = ifc
    usd = tmp_path / "s.usdc"
    assert main(["convert", str(path), "-o", str(usd), "--include-spaces"]) == 0
    assert main(["export-gltf", str(usd), "-o", str(tmp_path / "a.glb")]) == 0
    assert main(["export-gltf", str(usd), "-o", str(tmp_path / "b.glb"), "--no-spaces"]) == 0
    assert set(_glb_nodes(tmp_path / "a.glb")) == {space_guid, wall_guid}
    assert set(_glb_nodes(tmp_path / "b.glb")) == {wall_guid}

    ids = tmp_path / "ids.txt"
    ids.write_text(wall_guid, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["convert", str(path), "-o", str(usd), "--include-spaces", "--global-ids", str(ids)])
    assert exc.value.code == 2


def test_storey_scope(ifc, tmp_path):
    path, space_guid, _ = ifc
    model = ifcopenshell.open(str(path))
    storey = model.by_type("IfcBuildingStorey")[0]
    building = model.by_type("IfcBuilding")[0]
    other = ifcopenshell.api.root.create_entity(model, ifc_class="IfcBuildingStorey", name="Empty")
    ifcopenshell.api.aggregate.assign_object(model, products=[other], relating_object=building)
    model.write(str(path))
    for guid, expected in ((storey.GlobalId, [space_guid]), (other.GlobalId, [])):
        usd = tmp_path / f"scoped{len(expected)}.usdc"  # 同じ名前だと開いたままの層が返る
        assert main(["convert", str(path), "-o", str(usd), "--include-spaces", "--storey", guid]) == 0
        stage = Usd.Stage.Open(str(usd))
        found = [p.GetParent().GetCustomDataByKey("GUID") for p in stage.Traverse() if p.GetName() == SPACE_MESH_PRIM_NAME]
        assert found == expected
