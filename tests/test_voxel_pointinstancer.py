"""PointInstancer ボクセルレイヤーライター（`docs/viewer/spec.md` §3）のテスト。

正本 USD（`tests/fixtures/minimal.ifc` を変換したもの）への reference のみを持つ
独立ファイルを生成し、Stage.Open → variantSet 切替 → positions/protoIndices の
入れ替わりを検証する。正本自体は変更しないことも確認する。
"""

from __future__ import annotations

import filecmp
from pathlib import Path

import pytest
from pxr import Gf, Sdf, Usd, UsdGeom, UsdShade

from ifc2usd import convert
from ifc2usd.usd import elements_from_stage
from ifc2usd.voxel import build_voxel_stage

FIXTURE = Path(__file__).parent / "fixtures" / "minimal.ifc"


@pytest.fixture
def workspace(tmp_path):
    """正本USDとボクセルレイヤーUSDを同じディレクトリに書き出す（reference解決のため）。"""
    structured = tmp_path / "minimal.usda"
    convert(FIXTURE, structured)

    stage = Usd.Stage.Open(str(structured))
    elements = elements_from_stage(stage)

    voxels_path = tmp_path / "minimal_voxels.usda"
    build_voxel_stage(
        elements, sizes=[0.5, 0.25], reference_asset_path="minimal.usda", output_path=str(voxels_path)
    )

    return tmp_path, structured, voxels_path, elements


def test_reference_resolves_and_does_not_modify_canonical_usd(workspace):
    tmp_path, structured, voxels_path, elements = workspace

    # 正本を独立に再変換した結果と、build_voxel_stage実行後の正本ファイルが一致する
    # （正本が一切変更されていないことを保証する）
    control = tmp_path / "control.usda"
    convert(FIXTURE, control)
    assert filecmp.cmp(structured, control, shallow=False)

    stage = Usd.Stage.Open(str(voxels_path))
    # reference が解決され、正本の階層（Site）が見える
    assert stage.GetPrimAtPath("/IFC_Model/Site").IsValid()
    assert stage.GetPrimAtPath("/IFC_Model/Site/Building").IsValid()


def test_point_instancer_purpose_is_proxy(workspace):
    _, _, voxels_path, _ = workspace
    stage = Usd.Stage.Open(str(voxels_path))
    instancer_prim = stage.GetPrimAtPath("/IFC_Model/Voxels")
    assert instancer_prim.IsA(UsdGeom.PointInstancer)
    assert UsdGeom.Imageable(instancer_prim).ComputePurpose() == UsdGeom.Tokens.proxy


def test_variant_switch_changes_positions_and_proto_indices(workspace):
    _, _, voxels_path, elements = workspace
    stage = Usd.Stage.Open(str(voxels_path))
    instancer = UsdGeom.PointInstancer(stage.GetPrimAtPath("/IFC_Model/Voxels"))
    variant_set = instancer.GetPrim().GetVariantSets().GetVariantSet("voxelLOD")

    assert set(variant_set.GetVariantNames()) == {"size_0_5", "size_0_25"}

    variant_set.SetVariantSelection("size_0_5")
    positions_05 = instancer.GetPositionsAttr().Get()
    proto_indices_05 = instancer.GetProtoIndicesAttr().Get()
    assert len(positions_05) == len(proto_indices_05)
    assert len(positions_05) == 60 + 48  # Wall North + Wall East @ 0.5m（既知の解析値）

    variant_set.SetVariantSelection("size_0_25")
    positions_025 = instancer.GetPositionsAttr().Get()
    assert len(positions_025) != len(positions_05)
    assert len(positions_025) > len(positions_05)  # より細かい格子ほどボクセル数は多い


def test_default_variant_selection_is_first_requested_size(workspace):
    _, _, voxels_path, _ = workspace
    stage = Usd.Stage.Open(str(voxels_path))
    instancer = UsdGeom.PointInstancer(stage.GetPrimAtPath("/IFC_Model/Voxels"))
    variant_set = instancer.GetPrim().GetVariantSets().GetVariantSet("voxelLOD")
    assert variant_set.GetVariantSelection() == "size_0_5"


def test_one_prototype_per_element_with_display_color(workspace):
    _, _, voxels_path, elements = workspace
    stage = Usd.Stage.Open(str(voxels_path))
    instancer = UsdGeom.PointInstancer(stage.GetPrimAtPath("/IFC_Model/Voxels"))
    variant_set = instancer.GetPrim().GetVariantSets().GetVariantSet("voxelLOD")
    variant_set.SetVariantSelection("size_0_5")

    targets = instancer.GetPrototypesRel().GetTargets()
    assert len(targets) == len(elements) == 2

    colors_by_guid = {el.guid: el.color for el in elements}
    ranges = instancer.GetPrim().GetCustomData()["elementRanges"]
    assert set(ranges.keys()) == {el.guid for el in elements}

    for guid, (start, count) in ranges.items():
        proto_indices = instancer.GetProtoIndicesAttr().Get()
        proto_index = proto_indices[start]
        # そのGUIDの全インスタンスが同じprototype(=同じ色)を指している
        assert all(proto_indices[start + i] == proto_index for i in range(count))
        cube = UsdGeom.Mesh(stage.GetPrimAtPath(targets[proto_index]))
        assert cube  # Mesh（Blender は Cube にマテリアルを割り当てない、#97）
        expected_color = colors_by_guid[guid]
        actual_color = tuple(cube.GetDisplayColorAttr().Get()[0])
        assert tuple(round(c, 3) for c in actual_color) == tuple(round(c, 3) for c in expected_color)
        lo, hi = cube.GetExtentAttr().Get()
        assert tuple(hi - lo) == (0.5, 0.5, 0.5)
        pts = cube.GetPointsAttr().Get()
        assert max(abs(c) for p in pts for c in p) == 0.25
        assert list(cube.GetFaceVertexCountsAttr().Get()) == [4] * 6
        bound, _ = UsdShade.MaterialBindingAPI(cube.GetPrim()).ComputeBoundMaterial()
        assert bound.GetPath() == Sdf.Path("/IFC_Model/VoxelMaterials/DisplayColor")


def test_prototype_faces_point_outward(workspace):
    """立方体の各面の法線（右手系の巻き）が中心から外を向く。"""
    _, _, voxels_path, _ = workspace
    stage = Usd.Stage.Open(str(voxels_path))
    instancer = UsdGeom.PointInstancer(stage.GetPrimAtPath("/IFC_Model/Voxels"))
    mesh = UsdGeom.Mesh(stage.GetPrimAtPath(instancer.GetPrototypesRel().GetTargets()[0]))
    pts = [Gf.Vec3d(p) for p in mesh.GetPointsAttr().Get()]
    idx = list(mesh.GetFaceVertexIndicesAttr().Get())
    assert mesh.GetOrientationAttr().Get() == UsdGeom.Tokens.rightHanded
    assert mesh.GetNormalsInterpolation() == UsdGeom.Tokens.faceVarying
    normals = mesh.GetNormalsAttr().Get()
    for f in range(6):
        a, b, c, d = (pts[i] for i in idx[4 * f:4 * f + 4])
        n = Gf.Cross(b - a, c - a)
        center = (a + b + c + d) / 4
        assert Gf.Dot(n, center) > 0
        for k in range(4):  # faceVarying の法線も同じ向き（角を立てる）
            assert Gf.Dot(Gf.Vec3d(normals[4 * f + k]), n.GetNormalized()) > 0.999


def test_display_color_material_reads_the_primvar(workspace):
    _, _, voxels_path, _ = workspace
    stage = Usd.Stage.Open(str(voxels_path))
    material = UsdShade.Material(stage.GetPrimAtPath("/IFC_Model/VoxelMaterials/DisplayColor"))
    surface = material.ComputeSurfaceSource()[0]
    assert surface.GetIdAttr().Get() == "UsdPreviewSurface"
    source = surface.GetInput("diffuseColor").GetConnectedSources()[0][0].source
    reader = UsdShade.Shader(source.GetPrim())
    assert reader.GetIdAttr().Get() == "UsdPrimvarReader_float3"
    assert reader.GetInput("varname").Get() == "displayColor"


def test_rejects_empty_sizes(tmp_path):
    structured = tmp_path / "minimal.usda"
    convert(FIXTURE, structured)
    stage = Usd.Stage.Open(str(structured))
    elements = elements_from_stage(stage)

    with pytest.raises(ValueError):
        build_voxel_stage(
            elements, sizes=[], reference_asset_path="minimal.usda",
            output_path=str(tmp_path / "voxels.usda"),
        )


def test_duplicate_sizes_do_not_create_duplicate_variants(tmp_path):
    structured = tmp_path / "minimal.usda"
    convert(FIXTURE, structured)
    stage = Usd.Stage.Open(str(structured))
    elements = elements_from_stage(stage)

    voxels_path = tmp_path / "voxels.usda"
    build_voxel_stage(
        elements, sizes=[0.5, 0.5, 0.25], reference_asset_path="minimal.usda",
        output_path=str(voxels_path),
    )

    reopened = Usd.Stage.Open(str(voxels_path))
    instancer = UsdGeom.PointInstancer(reopened.GetPrimAtPath("/IFC_Model/Voxels"))
    variant_set = instancer.GetPrim().GetVariantSets().GetVariantSet("voxelLOD")
    assert set(variant_set.GetVariantNames()) == {"size_0_5", "size_0_25"}


def test_element_ranges_cover_all_positions_without_overlap(workspace):
    _, _, voxels_path, elements = workspace
    stage = Usd.Stage.Open(str(voxels_path))
    instancer = UsdGeom.PointInstancer(stage.GetPrimAtPath("/IFC_Model/Voxels"))
    variant_set = instancer.GetPrim().GetVariantSets().GetVariantSet("voxelLOD")
    variant_set.SetVariantSelection("size_0_5")

    ranges = instancer.GetPrim().GetCustomData()["elementRanges"]
    total = len(instancer.GetPositionsAttr().Get())

    covered = [False] * total
    for start, count in ranges.values():
        for i in range(start, start + count):
            assert not covered[i]
            covered[i] = True
    assert all(covered)
