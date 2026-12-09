"""voxel.py（メッシュ→表面占有ボクセル化 + Morton符号化）のテスト。

`tests/fixtures/minimal.ifc` の壁2枚を変換した実際のUSDメッシュに対して
ボクセル化を検証する。各壁は薄い（1ボクセル未満の厚み）軸並行ボックスなので、
表面占有ボクセル化は「厚み方向の前後面が断面全体を覆う」ため solid fill と
一致し、期待ボクセル数を解析的に計算できる
（nx = ceil(dim_x/size), ny = ceil(dim_y/size), nz = ceil(dim_z/size)）。
"""

from __future__ import annotations

import math

import numpy as np
import pytest
import trimesh

from ifc2usd.voxel import (
    decode_morton_indices,
    encode_morton_indices,
    morton_decode,
    morton_encode,
    voxelize_mesh,
)
from tests.conftest import wall_mesh_path, world_mesh


# --- Morton (Z-order) 符号化 ---


def test_morton_round_trip():
    for x, y, z in [(0, 0, 0), (1, 2, 3), (10, 0, 5), (2097151, 2097151, 2097151), (0, 1, 0)]:
        code = morton_encode(x, y, z)
        assert morton_decode(code) == (x, y, z)


def test_morton_encode_is_injective_over_small_range():
    seen = set()
    for x in range(6):
        for y in range(6):
            for z in range(6):
                code = morton_encode(x, y, z)
                assert code not in seen
                seen.add(code)


def test_morton_rejects_negative_coordinates():
    with pytest.raises(ValueError):
        morton_encode(-1, 0, 0)


# --- Morton索引配列の delta+RLE 符号化（Issue #38 / E7-4） ---


def test_encode_decode_morton_indices_round_trip():
    codes = sorted({morton_encode(x, y, z) for x in range(4) for y in range(4) for z in range(4)})
    encoded = encode_morton_indices(codes)
    assert decode_morton_indices(encoded) == codes


def test_encode_morton_indices_of_empty_list():
    encoded = encode_morton_indices([])
    assert encoded == {"base": None, "deltas": []}
    assert decode_morton_indices(encoded) == []


def test_encode_morton_indices_of_single_code():
    encoded = encode_morton_indices([42])
    assert encoded == {"base": 42, "deltas": []}
    assert decode_morton_indices(encoded) == [42]


def test_encode_morton_indices_runs_repeated_equal_deltas():
    # 1, 3, 5, 7, 9 -> deltaは全て2 -> 1回のrunにまとまる
    codes = [1, 3, 5, 7, 9]
    encoded = encode_morton_indices(codes)
    assert encoded == {"base": 1, "deltas": [[2, 4]]}
    assert decode_morton_indices(encoded) == codes


# --- 表面占有ボクセル化 ---


def test_voxelize_thin_wall_matches_analytic_box_count(stage):
    """薄い壁（厚み<size）は前後面が断面全体を覆うため fill と一致し、
    nx*ny*nz を解析的に計算できる。"""
    mesh_path = wall_mesh_path(stage, "Wall North")
    vertices, indices = world_mesh(stage, mesh_path)
    size = 0.5

    origin, voxels = voxelize_mesh(vertices, indices, size)

    dims = (5.0, 0.2, 3.0)  # generate_fixture.py の Wall North 寸法
    nx, ny, nz = (math.ceil(d / size) for d in dims)
    assert len(voxels) == nx * ny * nz

    xs = [v[0] for v in voxels]
    ys = [v[1] for v in voxels]
    zs = [v[2] for v in voxels]
    assert (min(xs), max(xs)) == (0, nx - 1)
    assert (min(ys), max(ys)) == (0, ny - 1)
    assert (min(zs), max(zs)) == (0, nz - 1)

    # origin + index*size がワールド座標のAABB最小点と一致する（自動算出時）
    assert tuple(round(v, 6) for v in origin) == (0.0, 0.0, 0.0)


def test_voxelize_with_shared_origin_offsets_indices(stage):
    """壁2枚を共有originでボクセル化すると、東壁は原点からのオフセット分だけ
    グリッドインデックスがずれる（JSON v2でのシーン共有originを想定）。"""
    size = 0.5
    shared_origin = (0.0, 0.0, 0.0)

    north_vertices, north_indices = world_mesh(stage, wall_mesh_path(stage, "Wall North"))
    east_vertices, east_indices = world_mesh(stage, wall_mesh_path(stage, "Wall East"))

    _, north_voxels = voxelize_mesh(north_vertices, north_indices, size, origin=shared_origin)
    _, east_voxels = voxelize_mesh(east_vertices, east_indices, size, origin=shared_origin)

    # Wall East は x=5.0 起点、寸法 (0.2, 4.0, 3.0)
    east_xs = {v[0] for v in east_voxels}
    assert east_xs == {round(5.0 / size)}  # ix = floor(5.0/0.5) = 10

    dims = (0.2, 4.0, 3.0)
    ny, nz = (math.ceil(d / size) for d in dims[1:])
    assert len(east_voxels) == ny * nz

    # 2枚の壁のボクセルは重ならない
    assert north_voxels.isdisjoint(east_voxels)


def test_voxelize_fill_mode_matches_surface_for_thin_wall(stage):
    """薄い壁は内部空洞がないため、fill=Trueでも表面占有と同じ結果になる。"""
    mesh_path = wall_mesh_path(stage, "Wall North")
    vertices, indices = world_mesh(stage, mesh_path)
    size = 0.5

    _, surface_voxels = voxelize_mesh(vertices, indices, size)
    _, fill_voxels = voxelize_mesh(vertices, indices, size, fill=True)

    assert fill_voxels == surface_voxels


# --- 格子サイズと寸法がちょうど整数倍で揃う退化ケース ---


def _duplicated_vertex_box(extents, translation) -> tuple[list, list]:
    """weld-vertices=False を模した、面ごとに独立した頂点を持つボックスメッシュ。"""
    box = trimesh.creation.box(extents=extents)
    box.apply_translation(translation)
    verts = box.vertices[box.faces].reshape(-1, 3)
    indices = np.arange(len(verts))
    return verts.tolist(), indices.tolist()


def test_voxelize_surface_of_grid_aligned_cube_is_not_empty():
    """全ての面がちょうど格子線上に乗る形状（例: 1m立方体を0.5m格子で処理）でも
    表面が消失しない（各面がメッシュ全体の下端/上端かどうかで一意に解決される）。"""
    vertices, indices = _duplicated_vertex_box([1.0, 1.0, 1.0], [0.5, 0.5, 0.5])
    size = 0.5

    _, surface = voxelize_mesh(vertices, indices, size)

    # 1m立方体を0.5m格子（2x2x2=8セル）で処理すると、全セルが境界面に触れる
    assert len(surface) == 8
    assert {ix for ix, _, _ in surface} == {0, 1}
    assert {iy for _, iy, _ in surface} == {0, 1}
    assert {iz for _, _, iz in surface} == {0, 1}


def test_voxelize_fill_of_grid_aligned_cube_fills_interior():
    vertices, indices = _duplicated_vertex_box([1.0, 1.0, 1.0], [0.5, 0.5, 0.5])
    size = 0.25  # 4x4x4=64セル、中心2x2x2=8セルが内部

    _, surface = voxelize_mesh(vertices, indices, size)
    _, filled = voxelize_mesh(vertices, indices, size, fill=True)

    assert len(surface) == 64 - 8  # 中空シェル
    assert len(filled) == 64  # 内部充填で全セル


# --- Issue #36 (E7-2): 非watertightメッシュへの頑健化 ---


def _open_box_missing_one_face(extents, translation) -> tuple[list, list]:
    """weld-vertices=False を模しつつ、上面（法線 +Z）の2三角形を除去した
    真に穴（境界エッジ）を持つ箱。"""
    box = trimesh.creation.box(extents=extents)
    box.apply_translation(translation)
    keep = ~np.all(np.isclose(box.face_normals, [0.0, 0.0, 1.0]), axis=1)
    faces = box.faces[keep]
    verts = box.vertices[faces].reshape(-1, 3)
    indices = np.arange(len(verts))
    return verts.tolist(), indices.tolist()


def test_voxelize_fill_is_robust_to_touching_non_manifold_bodies():
    """接触する2つの立方体（weld-vertices=False で頂点非共有のため、接触面が
    二重に存在し非多様体エッジとなる形状）でも、フラッドフィルは各立方体の
    内部を正しく充填する。実データ(files/ToyodaLab.ifc)のIfcFurnishingElement/
    IfcBuildingElementProxyで見られる、複数ボディが接触する非多様体形状の
    再現（真の穴＝境界エッジは持たない）。trimeshのcontains()によるレイキャスト
    parity判定は、この種の非多様体形状でレイ方向依存の誤判定を起こし得るが、
    フラッドフィルは表面ボクセルシェルの隙間の有無のみに依存するため頑健。"""
    verts_a, indices_a = _duplicated_vertex_box([1.0, 1.0, 1.0], [0.5, 0.5, 0.5])
    verts_b, indices_b = _duplicated_vertex_box([1.0, 1.0, 1.0], [1.5, 0.5, 0.5])
    offset = len(verts_a)
    vertices = verts_a + verts_b
    indices = indices_a + [i + offset for i in indices_b]
    size = 0.25  # 立方体1個あたり4x4x4=64セル(内部8セル)、合計8x4x4=128セル

    _, surface = voxelize_mesh(vertices, indices, size)
    _, filled = voxelize_mesh(vertices, indices, size, fill=True)

    assert len(surface) == (64 - 8) * 2
    assert len(filled) == 128


def test_voxelize_fill_of_box_missing_one_face_leaves_interior_unfilled():
    """真の穴（境界エッジ）を持つ形状（上面が欠損した箱）では、外部フラッド
    フィルがその穴から内部へ「漏れる」ため内部は充填されない。これは頑健性の
    欠如ではなく、そもそも閉じていない形状に対する妥当な結果であり、
    Issue #36 / E7-2 の既知の限界として明示的にテストする。"""
    vertices, indices = _open_box_missing_one_face([1.0, 1.0, 1.0], [0.5, 0.5, 0.5])
    size = 0.25

    _, surface = voxelize_mesh(vertices, indices, size)
    _, filled = voxelize_mesh(vertices, indices, size, fill=True)

    assert filled == surface


# --- 入力検証 ---


def test_voxelize_rejects_non_positive_size(stage):
    vertices, indices = world_mesh(stage, wall_mesh_path(stage, "Wall North"))
    with pytest.raises(ValueError):
        voxelize_mesh(vertices, indices, size=0)
    with pytest.raises(ValueError):
        voxelize_mesh(vertices, indices, size=-0.5)


def test_voxelize_rejects_non_finite_vertices(stage):
    vertices, indices = world_mesh(stage, wall_mesh_path(stage, "Wall North"))
    bad_vertices = list(vertices)
    bad_vertices[0] = (float("nan"), 0.0, 0.0)
    with pytest.raises(ValueError):
        voxelize_mesh(bad_vertices, indices, size=0.5)


def test_voxelize_rejects_origin_above_mesh_bounds(stage):
    """共有originはメッシュ自身の範囲を含んでいなければならない。"""
    vertices, indices = world_mesh(stage, wall_mesh_path(stage, "Wall North"))
    with pytest.raises(ValueError):
        voxelize_mesh(vertices, indices, size=0.5, origin=(10.0, 10.0, 10.0))


# --- Issue #93: 斜めの面の厳密な三角形-ボックス交差判定 ---


def _rotated_box(extents, angle_deg, translation=(0.0, 0.0, 0.0)):
    box = trimesh.creation.box(extents=extents)
    box.apply_transform(trimesh.transformations.rotation_matrix(math.radians(angle_deg), [0, 0, 1]))
    box.apply_translation(translation)
    return box.vertices[box.faces].reshape(-1, 3), np.arange(len(box.faces) * 3)


@pytest.mark.parametrize("angle", [30, 45])
def test_rotated_thin_wall_columns_bounded_and_bbox_corners_empty(angle):
    size = 0.25
    verts, idx = _rotated_box([20.0, 0.2, 3.8], angle, (15.0, 15.0, 2.0))
    _, vox = voxelize_mesh(verts, idx, size)
    cols = {(x, y) for x, y, _ in vox}
    assert len(cols) <= (20.0 + 2 * size) * (0.2 + 2 * size) / size**2
    xs = [c[0] for c in cols]
    ys = [c[1] for c in cols]
    bbox_cells = (max(xs) - min(xs) + 1) * (max(ys) - min(ys) + 1)
    assert len(cols) < 0.2 * bbox_cells
    # 壁は一方の対角に沿うので、外接箱のもう一方の対角の隅は空
    assert (min(xs), max(ys)) not in cols or (max(xs), min(ys)) not in cols


def test_unrotated_box_matches_aabb_rule():
    size = 0.25
    verts, idx = _rotated_box([20.0, 0.2, 3.8], 0, (10.0, 5.0, 2.0))
    _, vox = voxelize_mesh(verts, idx, size)
    lo, hi = verts.min(axis=0), verts.max(axis=0)
    n = np.ceil((hi - lo) / size - 1e-9).astype(int)
    expect = {(x, y, z) for x in range(n[0]) for y in range(n[1]) for z in range(n[2])}
    assert vox == expect


def test_random_triangle_sample_points_are_occupied():
    rng = np.random.default_rng(0)
    size = 0.5
    for _ in range(30):
        tri = rng.uniform(0, 6, size=(3, 3))
        origin = tri.min(axis=0)
        _, vox = voxelize_mesh(tri, [[0, 1, 2]], size, origin=tuple(origin))
        a, b, c = tri
        pts = [a, b, c, (a + b) / 2, (b + c) / 2, (c + a) / 2, (a + b + c) / 3]
        for _ in range(20):
            u, v = rng.uniform(size=2)
            if u + v > 1:
                u, v = 1 - u, 1 - v
            pts.append(a + u * (b - a) + v * (c - a))
        for p in pts:
            cell = tuple(np.floor((p - origin) / size).astype(int))
            assert cell in vox, (cell, p)


def test_tilted_slab_far_bbox_corner_is_empty():
    verts = np.array([[0, 0, 0], [10, 0, 0], [10, 10, 10], [0, 10, 10]], float)
    _, vox = voxelize_mesh(verts, [[0, 1, 2], [0, 2, 3]], 1.0)
    assert (5, 0, 9) not in vox and (5, 9, 0) not in vox
    assert len(vox) < 10 * 10 * 10 / 2


def test_fill_rotated_solid_box_fills_interior():
    verts, idx = _rotated_box([6.0, 6.0, 6.0], 30, (10.0, 10.0, 10.0))
    _, surface = voxelize_mesh(verts, idx, 0.5)
    _, filled = voxelize_mesh(verts, idx, 0.5, fill=True)
    center = tuple(np.floor((np.array([10.0, 10.0, 10.0]) - verts.min(axis=0)) / 0.5).astype(int))
    assert center in filled and center not in surface
    assert len(filled) > len(surface)


def test_sat_near_boundary_overlap_not_dropped():
    """境界すれすれ（1e-10）の正の重なりを許容誤差で落とさない（Issue #93 レビュー）。"""
    from ifc2usd import voxel

    verts = np.array([(0, 0, 0), (2, 0, 0), (0, 2.000000001, 0)], dtype=float)
    tris = np.array([[0, 1, 2]])
    assert (1, 1, 0) in voxel._surface_voxels(verts, tris, 1.0, np.zeros(3))


def test_surface_voxels_splits_huge_single_triangle(monkeypatch):
    """1三角形の候補数が上限を超えても分割して同じ結果になる。"""
    from ifc2usd import voxel

    verts = np.array([(0, 0, 0.3), (6, 1, 5.1), (1, 6, 2.2)], dtype=float)
    tris = np.array([[0, 1, 2]])
    ref = voxel._surface_voxels(verts, tris, 0.5, np.zeros(3))
    monkeypatch.setattr(voxel, "_CANDIDATE_CHUNK", 7)
    assert voxel._surface_voxels(verts, tris, 0.5, np.zeros(3)) == ref
