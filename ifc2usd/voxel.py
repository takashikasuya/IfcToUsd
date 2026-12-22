"""メッシュの占有ボクセル化と Morton (Z-order) 符号化。

`docs/viewer/spec.md` §1.1, §2 に対応する。ボクセル化はメッシュの表面（既定）
または内部充填（``fill=True``）を占有格子（``origin`` からの整数インデックス
``(ix, iy, iz)``）として返す。占有判定・内部充填とも自前実装（占有格子上の
幾何演算のみで、trimeshのpoint-in-mesh判定には依存しない。Issue #36 / E7-2
参照）。Morton符号化はビット桁のインタリーブによる自前実装。
"""

from __future__ import annotations

from collections import deque
from typing import NamedTuple, Optional, Sequence

import numpy as np
from pxr import Gf, Sdf, Usd, UsdGeom, UsdShade

_JSON_VERSION = 3  # v3: indicesがdelta+RLE符号化された形式（Issue #38 / E7-4）
_UNITS = "m"


class VoxelElement(NamedTuple):
    """ボクセル化対象の1要素（IFCエレメント相当）。"""

    guid: str
    cls: str
    name: Optional[str]
    color: tuple[float, float, float]
    vertices: Sequence[Sequence[float]]
    indices: Sequence[int]


def morton_encode(x: int, y: int, z: int) -> int:
    """3軸の非負整数座標から Morton (Z-order) 符号を計算する。"""
    if x < 0 or y < 0 or z < 0:
        raise ValueError(f"morton_encode requires non-negative coordinates, got ({x}, {y}, {z})")

    bits = max(x.bit_length(), y.bit_length(), z.bit_length(), 1)
    code = 0
    for i in range(bits):
        code |= ((x >> i) & 1) << (3 * i)
        code |= ((y >> i) & 1) << (3 * i + 1)
        code |= ((z >> i) & 1) << (3 * i + 2)
    return code


def morton_decode(code: int) -> tuple[int, int, int]:
    """Morton (Z-order) 符号から3軸の整数座標を復元する。"""
    if code < 0:
        raise ValueError(f"morton_decode requires a non-negative code, got {code}")

    x = y = z = 0
    i = 0
    while code >> (3 * i):
        x |= ((code >> (3 * i)) & 1) << i
        y |= ((code >> (3 * i + 1)) & 1) << i
        z |= ((code >> (3 * i + 2)) & 1) << i
        i += 1
    return x, y, z


def encode_morton_indices(sorted_codes: Sequence[int]) -> dict:
    """ソート済みMortonコード列をdelta + run-length符号化する（Issue #38 / E7-4）。

    spec.md §2はvoxels.jsonの`indices`をソート済みで格納する規定のため、隣接する
    差分（delta）は小さい値・同じ値の繰り返しになりやすい（特に規則的な間隔で
    並ぶボクセル格子）。差分を取ったうえで同じ値が連続する区間をrun-length化
    することで、素朴な整数リストよりJSON出力サイズを削減できる。

    Returns:
        ``{"base": 先頭コード, "deltas": [[delta, 連続回数], ...]}``。
        空リストの場合は ``{"base": None, "deltas": []}``。
    """
    if not sorted_codes:
        return {"base": None, "deltas": []}

    base = sorted_codes[0]
    runs: list[list[int]] = []
    prev = base
    for code in sorted_codes[1:]:
        delta = code - prev
        if runs and runs[-1][0] == delta:
            runs[-1][1] += 1
        else:
            runs.append([delta, 1])
        prev = code
    return {"base": base, "deltas": runs}


def decode_morton_indices(encoded: dict) -> list[int]:
    """`encode_morton_indices` の逆変換。"""
    base = encoded.get("base")
    if base is None:
        return []

    codes = [base]
    for delta, count in encoded.get("deltas", []):
        for _ in range(count):
            codes.append(codes[-1] + delta)
    return codes


def _snap_to_integer(value: np.ndarray, tol: float = 1e-9) -> np.ndarray:
    """浮動小数点誤差で格子線からわずかにずれた値を、最も近い整数へ吸着させる。"""
    rounded = np.round(value)
    return np.where(np.abs(value - rounded) < tol, rounded, value)


def _isclose(a: np.ndarray, b: np.ndarray, tol: float = 1e-9) -> np.ndarray:
    """`math.isclose(a, b, rel_tol=tol, abs_tol=tol)` と等価な判定をnumpy配列上で行う。

    `np.isclose`は既定許容誤差（`rtol=1e-5, atol=1e-8`）も比較の非対称性（`abs(b)`のみ
    参照）も`math.isclose`と異なるため、素朴に置き換えると挙動が変わってしまう。
    ここでは`math.isclose`の定義式（`abs(a-b) <= max(rel_tol*max(|a|,|b|), abs_tol)`）を
    そのままベクトル化する。
    """
    return np.abs(a - b) <= np.maximum(tol * np.maximum(np.abs(a), np.abs(b)), tol)


_FLAT_TOL = 1e-9
_CANDIDATE_CHUNK = 2_000_000
_SAT_EPS = 1e-12


def _sat_axes(w: np.ndarray):
    """三角形ごと（(V,3,3)、格子単位座標）に SAT の10軸と投影区間を前計算する。

    Akenine-Möller の分離軸定理: 三角形法線と、辺×箱軸の9本の軸のどれかで分離
    できれば非交差（箱の3軸はAABB候補で判定済み）。接触のみ（面が箱の境界に
    ちょうど乗る）は交差とみなさない（セルは開区間という従来の規則と同じ）。

    軸は三角形法線と「辺×箱軸」の9本。箱中心 c に対する頂点の投影は
    `dot(v, a) - dot(c, a)` なので、頂点側は三角形単位で1回だけ計算し、
    候補セル単位では `dot(c, a)` だけを評価すればよい（高速化）。
    Returns: axes (10,V,3), pmin/pmax/half/tol/usable (10,V)
    """
    v0, v1, v2 = w[:, 0], w[:, 1], w[:, 2]
    edges = (v1 - v0, v2 - v1, v0 - v2)
    axes = [np.cross(edges[0], edges[1])]
    for e in edges:
        for b in np.eye(3):
            axes.append(np.cross(e, b))
    axes = np.stack(axes)  # (10,V,3)
    norm = np.linalg.norm(axes, axis=2)
    p = np.einsum("vij,kvj->kvi", w, axes)  # (10,V,3)
    half = 0.5 * np.abs(axes).sum(axis=2)
    # 軸が縮退（辺が箱軸と平行）のときは分離判定に使えない。また軸が箱軸のどれかと
    # 平行（非ゼロ成分が1つだけ）なら、その軸での分離はAABB候補で判定済みなので省く
    # （軸に平行な面では10軸のうち実質1本だけが残る）。
    nonzero = (np.abs(axes) > 1e-9 * norm[..., None]).sum(axis=2)
    usable = (norm > 1e-12) & (nonzero >= 2)
    return axes, p.min(axis=2), p.max(axis=2), half, _SAT_EPS * norm, usable


def _surface_voxels(
    vertices: np.ndarray, triangles: np.ndarray, size: float, origin: np.ndarray
) -> set[tuple[int, int, int]]:
    """各三角形のAABBが格子セルの開区間と重なるものを占有とみなす。

    セル i は開区間 (i*size, (i+1)*size) を占有領域とする。三角形のAABBが
    ちょうど格子線上に乗る退化面（厚み0、例: 軸並行ボックスの各面）は、
    素朴な開区間判定では空区間（lo>hi）になり得る ── その値がメッシュ全体の
    下端/上端と一致するなら「材質はその側にしかない」ことが確定するので
    一意に解決できる（下端なら格子線の上のセル、上端なら下のセルに属する）。
    どちらとも一致しない内部の退化面（稀）は、安全側として両隣接セルに含める。
    このメッシュ全体の下端/上端判定がないと、寸法が格子サイズの整数倍に
    ちょうど揃った形状（例: 1m立方体を0.5m格子で処理）で全面が退化面かつ
    格子線上に乗り、表面が丸ごと消失するバグになる。

    各三角形の候補はAABB内のセルで、その中から三角形と実際に交わるセルだけを占有に
    する（三角形-ボックスの厳密な交差判定、Issue #93）。斜めの大きな三角形でも
    AABBの内部を丸ごと塗らない。面がセルの境界にちょうど乗るだけの接触は交差と
    みなさない（セルは開区間）。軸に平行な平面内の三角形（厚み0）は、上記の退化面
    の解決で選ばれたセルの中で面内だけ判定する。軸並行な長方形面は2三角形の和が
    AABBと一致するので、軸並行形状の結果は従来と変わらない。

    呼び出し側（voxelize_mesh）で `origin` がメッシュのAABB最小点以下である
    ことを検証済みのため、ここでは格子インデックスが負にならない前提で計算する。

    AABB計算・退化面解決・候補セル展開・交差判定はすべてnumpyで一括処理する。
    """
    if len(triangles) == 0:
        return set()

    mesh_min = vertices.min(axis=0)
    mesh_max = vertices.max(axis=0)

    tri_verts = vertices[triangles]  # (T, 3, 3)
    tri_min = tri_verts.min(axis=1)  # (T, 3)
    tri_max = tri_verts.max(axis=1)  # (T, 3)

    lo_raw = _snap_to_integer((tri_min - origin) / size)
    hi_raw = _snap_to_integer((tri_max - origin) / size)
    lo = np.floor(lo_raw).astype(np.int64)
    hi = (np.ceil(hi_raw) - 1).astype(np.int64)

    degenerate = hi < lo  # (T, 3) 軸ごとの退化フラグ
    if np.any(degenerate):
        k = lo.copy()  # 格子線の整数位置（degenerate点 = k*size）。以降のnp.whereは
        # 新しい配列を返すだけでlo/hiをその場変更しないため、kはこの時点の値を保つ。
        at_mesh_min = degenerate & _isclose(tri_min, mesh_min)
        at_mesh_max = degenerate & _isclose(tri_min, mesh_max) & ~at_mesh_min
        interior = degenerate & ~at_mesh_min & ~at_mesh_max

        lo = np.where(at_mesh_min, k, lo)
        hi = np.where(at_mesh_min, k, hi)
        lo = np.where(at_mesh_max, k - 1, lo)
        hi = np.where(at_mesh_max, k - 1, hi)
        lo = np.where(interior, np.maximum(k - 1, 0), lo)
        hi = np.where(interior, k, hi)

    lo = np.maximum(lo, 0)
    valid = ~np.any(hi < lo, axis=1)

    # 候補セル（三角形のAABB内）を全三角形ぶんまとめてnumpyで展開し、三角形-ボックス
    # 交差判定（SAT）を一括で行う。三角形単位のPythonループは無い（候補数が多いときは
    # メモリ上限のため三角形のまとまりごとに分割する）。集合への追加は軸ごとに
    # `.tolist()`してzipする形が最速（2次元配列の`.tolist()`は遅い）。
    voxels: set[tuple[int, int, int]] = set()
    idx = np.nonzero(valid)[0]
    if len(idx) == 0:
        return voxels
    dims = hi[idx] - lo[idx] + 1  # (V, 3)
    counts = dims.prod(axis=1)
    # 軸ごとの厚み0フラグ（軸に平行な平面内の三角形）。
    flat = (tri_max - tri_min)[idx] <= _FLAT_TOL * max(size, 1.0)  # (V, 3)
    # 三角形単位のSAT前計算（フラット軸は頂点座標を0へ射影）。
    w = np.where(flat[:, None, :], 0.0, (tri_verts[idx] - origin) / size)
    axes, pmin, pmax, half, tol, usable = _sat_axes(w)

    # 1三角形の候補数が上限を超える場合も上限内に収まるよう、三角形を最大
    # _CANDIDATE_CHUNK セルの区間（セグメント）へ分割してからまとめる。
    n = len(idx)
    nseg = (counts + _CANDIDATE_CHUNK - 1) // _CANDIDATE_CHUNK
    seg_tri = np.repeat(np.arange(n), nseg)
    seg_first = np.cumsum(nseg) - nseg
    seg_off = (np.arange(len(seg_tri)) - np.repeat(seg_first, nseg)) * _CANDIDATE_CHUNK
    seg_cnt = np.minimum(counts[seg_tri] - seg_off, _CANDIDATE_CHUNK)

    start = 0
    nsegs = len(seg_tri)
    while start < nsegs:
        csum = np.cumsum(seg_cnt[start:])
        take = max(int(np.searchsorted(csum, _CANDIDATE_CHUNK, side="right")), 1)
        sl = slice(start, min(start + take, nsegs))
        start += take

        c = seg_cnt[sl]
        rep = np.repeat(seg_tri[sl], c)
        first = np.cumsum(c) - c
        local = np.arange(int(c.sum())) - np.repeat(first, c) + np.repeat(seg_off[sl], c)
        d = dims[rep]
        lz = local % d[:, 2]
        ly = (local // d[:, 2]) % d[:, 1]
        lx = local // (d[:, 2] * d[:, 1])
        cells = lo[idx[rep]] + np.stack([lx, ly, lz], axis=1)  # (N, 3)

        # セル中心を原点、一辺1の単位箱へ正規化した座標で判定する。軸に平行な平面内の
        # 三角形は、その軸の座標をセル中心面へ射影して面内だけで判定する（解決済みの
        # 退化面セルでは接触が交差扱いにならないため）＝その軸で頂点・セル中心とも0にする。
        cc = np.where(flat[rep], 0.0, cells + 0.5)  # (N,3)
        separated = np.zeros(len(cells), dtype=bool)
        for k in range(10):
            sel = np.nonzero(usable[k][rep])[0]  # この軸が有効な三角形の候補だけ
            if len(sel) == 0:
                continue
            r = rep[sel]
            sk = np.einsum("ij,ij->i", cc[sel], axes[k][r])
            h = half[k][r]
            tl = tol[k][r]
            sep = ((pmin[k][r] - sk) >= h - tl) | ((pmax[k][r] - sk) <= -h + tl)
            separated[sel[sep]] = True
        # 候補が1セルだけの三角形はAABB内に収まるので必ず交差する（SAT不要）。
        keep = ~separated | (counts[rep] == 1)
        cx = cells[keep]
        voxels.update(zip(cx[:, 0].tolist(), cx[:, 1].tolist(), cx[:, 2].tolist()))
    return voxels


_FLOOD_FILL_NEIGHBORS = ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))


def _exterior_voxels(
    surface: set[tuple[int, int, int]], lo: tuple[int, int, int], hi: tuple[int, int, int]
) -> set[tuple[int, int, int]]:
    """surface を壁とみなし、[lo, hi] を1セル分外側へ広げた領域の隅から6方向
    （面隣接）フラッドフィルで到達できるセル集合を返す（外部判定）。"""
    padded_lo = (lo[0] - 1, lo[1] - 1, lo[2] - 1)
    padded_hi = (hi[0] + 1, hi[1] + 1, hi[2] + 1)

    start = padded_lo
    exterior = {start}
    queue = deque([start])
    while queue:
        cx, cy, cz = queue.popleft()
        for dx, dy, dz in _FLOOD_FILL_NEIGHBORS:
            neighbor = (cx + dx, cy + dy, cz + dz)
            if not (
                padded_lo[0] <= neighbor[0] <= padded_hi[0]
                and padded_lo[1] <= neighbor[1] <= padded_hi[1]
                and padded_lo[2] <= neighbor[2] <= padded_hi[2]
            ):
                continue
            if neighbor in exterior or neighbor in surface:
                continue
            exterior.add(neighbor)
            queue.append(neighbor)
    return exterior


def _fill_voxels(surface: set[tuple[int, int, int]]) -> set[tuple[int, int, int]]:
    """surface のAABB範囲内で、外部から6方向フラッドフィルで到達できないセルを
    内部として追加する（Issue #36 / E7-2）。

    以前は `trimesh.Trimesh.contains()`（レイキャストによるparity判定）に
    依存していたが、`ifc.py` が `weld-vertices=False` で読み込むため各面が
    独自の頂点を持ち、`trimesh` の水密性チェック（頂点インデックスに基づく辺の
    共有判定）は常にFalseになる。実データ(`files/ToyodaLab.ifc`)で調査した
    ところ、この非水密判定は要素の71%で発生するが、実際に真の穴（境界エッジ、
    1つの面にしか属さない辺）を持つのは元々中空/薄板形状で「内部」概念自体が
    無いIfcWindow/IfcDoorのみで、構造要素（IfcWallStandardCase/IfcColumn/
    IfcSlab）は全て水密、IfcFurnishingElement/IfcBuildingElementProxyは複数の
    ボディが接触する非多様体エッジ（1つの辺に3つ以上の面が集まる）を持つが
    境界エッジは0（=真の穴は無い）と判明した。

    フラッドフィルは表面ボクセルシェルに隙間があるかどうかだけに依存し、
    メッシュの位相的水密性やレイキャストparityの数値的不安定性に一切左右
    されないため、この種の「位相チェック上は非水密だが幾何学的には閉じている」
    ケースに頑健。

    既知の限界: 表面ボクセル化が実際に隙間を持つ場合（境界エッジがある形状、
    IfcWindow等）、外部フラッドフィルがその隙間から内部へ「漏れる」ため、
    その要素の内部は充填されない（surfaceのまま）。これは頑健性の欠如では
    なく、そもそも閉じていない形状に対する妥当な結果である
    （tests/test_voxel.pyで再現・検証済み）。
    """
    if not surface:
        return set(surface)

    xs = [v[0] for v in surface]
    ys = [v[1] for v in surface]
    zs = [v[2] for v in surface]
    lo = (min(xs), min(ys), min(zs))
    hi = (max(xs), max(ys), max(zs))

    exterior = _exterior_voxels(surface, lo, hi)

    filled = set(surface)
    for ix in range(lo[0], hi[0] + 1):
        for iy in range(lo[1], hi[1] + 1):
            for iz in range(lo[2], hi[2] + 1):
                cell = (ix, iy, iz)
                if cell not in surface and cell not in exterior:
                    filled.add(cell)
    return filled


def voxelize_mesh(
    vertices: Sequence[Sequence[float]],
    indices: Sequence[int],
    size: float,
    origin: Sequence[float] | None = None,
    fill: bool = False,
) -> tuple[tuple[float, float, float], set[tuple[int, int, int]]]:
    """三角形メッシュを占有ボクセル化する。

    Args:
        vertices: ワールド座標の頂点列。
        indices: 三角形の頂点インデックス（flat, 3個ずつ組）。
        size: ボクセル一辺の長さ（m）。
        origin: ボクセル格子原点（ワールド座標）。省略時はメッシュのAABB最小点。
        fill: True の場合、表面占有に加えて内部（外部フラッドフィルで到達不能な
            セル）も占有とする。

    Returns:
        (使用した origin, 占有格子インデックス (ix, iy, iz) の集合)

    Raises:
        ValueError: `size` が正でない、頂点に非有限値（NaN/Inf）が含まれる、
            または指定 `origin` がメッシュのAABB最小点を上回っている場合
            （シーン共有originはメッシュ自身の範囲を含んでいなければならない）。
    """
    if size <= 0:
        raise ValueError(f"size must be positive, got {size}")

    verts = np.asarray(vertices, dtype=np.float64)
    if not np.all(np.isfinite(verts)):
        raise ValueError("vertices must be finite (no NaN/Inf)")
    triangles = np.asarray(indices, dtype=np.int64).reshape(-1, 3)

    mesh_min = verts.min(axis=0)
    if origin is None:
        origin_arr = mesh_min
    else:
        origin_arr = np.asarray(origin, dtype=np.float64)
        if np.any(mesh_min < origin_arr - 1e-9):
            raise ValueError(
                f"origin {tuple(origin_arr)} must be <= the mesh's own bounds min {tuple(mesh_min)}"
            )

    surface = _surface_voxels(verts, triangles, size, origin_arr)

    if fill:
        occupied = _fill_voxels(surface)
    else:
        occupied = surface

    return tuple(origin_arr.tolist()), occupied


def scene_origin(elements: Sequence[VoxelElement]) -> tuple[float, float, float]:
    """複数要素のワールド座標頂点から、共有originとなるシーン全体のAABB最小点を求める。"""
    mins = []
    for el in elements:
        if not len(el.vertices):
            continue
        verts = np.asarray(el.vertices, dtype=np.float64)
        if not np.all(np.isfinite(verts)):
            # NaN/Inf は np.min に伝播し、他の正常な要素の origin まで汚染するため
            # ここで検出する（voxelize_mesh 自身の検証は要素ごとで、原点計算より後）。
            raise ValueError(f"element {el.guid!r} has non-finite vertices")
        mins.append(verts.min(axis=0))
    if not mins:
        raise ValueError("scene_origin requires at least one element with vertices")
    return tuple(np.min(mins, axis=0).tolist())


def _voxels_for(element, size, origin, fill, cache):
    """要素・LODごとの占有ボクセルを返す。

    ``cache`` を渡すと JSON と PointInstancer の両ライターで結果を使い回せる
    （Issue #63）。origin/fillもキーに含め、異なる格子条件の結果が混ざらないようにする。
    """
    if cache is None:
        return voxelize_mesh(element.vertices, element.indices, size, origin=origin, fill=fill)[1]

    key = (element.guid, size, tuple(origin), fill)
    voxels = cache.get(key)
    if voxels is None:
        voxels = voxelize_mesh(element.vertices, element.indices, size, origin=origin, fill=fill)[1]
        cache[key] = voxels
    return voxels


def populate_voxel_cache(
    elements: Sequence[VoxelElement],
    size: float,
    origin: Sequence[float],
    fill: bool,
    cache: dict,
) -> None:
    """Populate one LOD's occupancy results for reuse by all voxel writers."""
    for element in elements:
        if len(element.vertices):
            _voxels_for(element, size, origin, fill, cache)


def build_voxel_json(
    elements: Sequence[VoxelElement],
    sizes: Sequence[float],
    source: Optional[dict] = None,
    up_axis: str = "Z",
    fill: bool = False,
    cache: Optional[dict] = None,
) -> dict:
    """`docs/viewer/spec.md` §2 のボクセル JSON（v3）を構築する。

    全要素・全LODで共有する単一の `origin`（シーン全体のワールドAABB最小点）を
    用いるため、`origin + index*size` はどの要素・どのLODでも同じワールド座標系
    に一致する。頂点を持たない要素は出力から除外する。ボクセル化した結果
    占有ボクセルが0個になった要素は、`indices` を空（`encode_morton_indices([])`）
    として出力する（他のLODには出現するのにこのLODでは要素自体が消えてしまうと、
    ビューワー側で「このLODに存在しない」のか「存在するが空」なのか区別できなく
    なるため）。`indices` は素朴な整数リストではなく `encode_morton_indices` に
    よるdelta+RLE符号化（Issue #38 / E7-4、大規模モデルでのJSON出力サイズ削減）。
    """
    origin = scene_origin(elements)

    # 重複サイズは同じLODを無駄に再計算し、JSONにも重複エントリを生むだけなので
    # 順序を保ったまま除去する（build_voxel_stageと同じ扱い）。
    unique_sizes = list(dict.fromkeys(sizes))

    lods = []
    for size in unique_sizes:
        lod_elements = []
        for el in elements:
            if not len(el.vertices):
                continue
            voxels = _voxels_for(el, size, origin, fill, cache)
            indices = sorted(morton_encode(*v) for v in voxels)
            lod_elements.append(
                {
                    "guid": el.guid,
                    "class": el.cls,
                    "name": el.name,
                    "color": list(el.color),
                    "indices": encode_morton_indices(indices),
                }
            )
        lods.append({"size": size, "elements": lod_elements})

    return {
        "version": _JSON_VERSION,
        "units": _UNITS,
        "upAxis": up_axis,
        "source": source or {},
        "origin": list(origin),
        "lods": lods,
    }


def convert_v1_voxel_json(v1: dict, up_axis: str = "Z") -> dict:
    """ノートブック形式のボクセルJSON v1を現行スキーマへ変換する（spec.md §2の
    後方互換規定、Issue #17 / E1-5）。

    v1は `GLTF_to_Voxel.ipynb` が出力する形式:
    `voxelSize`(一辺スカラー)、`offset`(floor(ワールド最小点/voxelSize)の整数格子
    座標)、要素ごとの `color`(pymorton.interleave3(R,G,B)、各0-255のMorton符号化
    整数)、`indices`(offset起点格子のMorton符号)、`metadata`(属性の重複格納)。

    現行スキーマへの対応:
    - `origin` = `offset * voxelSize`（ワールド座標, m）。indicesはoffset起点格子の
      符号のまま現行スキーマのorigin起点格子と同一の格子を指すため、値の再計算は
      不要（ソート後 `encode_morton_indices` で符号化するのみ）。
    - Morton符号化された色は morton_decode で(R,G,B)へ復号し、0-1へ正規化する。
      pymorton.interleave3 はxを最下位ビットに置く規約で、morton_encode/decodeと
      ビット順が一致する（pymorton実ソースとのランダム化一致テストで確認済み）。
      なおpymortonは各軸を10bitへマスクする(n &= 0x3ff)ため、正規のv1ファイルの
      符号は色・空間とも最大2^30-1に収まる。逆に言うと、格子が一辺1024セルを
      超えたノートブック実行はv1生成時点でエイリアスした壊れたデータを出力して
      おり、どんな変換でも復元できない（この関数の責任範囲外の既知の制約）。
    - `metadata` は現行スキーマへ持ち込まない（spec.md §2: 属性はGUIDでUSD/scene.json
      側を参照し、JSONへ重複格納しない）。
    - v1自身は座標系情報を持たない（ノートブックはglTFシーンをそのまま
      ボクセル化しており上軸はソース依存）ため、up_axisは呼び出し側指定とする。

    Raises:
        ValueError: v1形式のマーカー（voxelSize/offset）を持たない入力の場合。
    """
    if "voxelSize" not in v1 or "offset" not in v1:
        raise ValueError(
            "not a v1 voxel JSON (missing 'voxelSize'/'offset'); "
            "v2 files need no conversion"
        )

    size = v1["voxelSize"]
    offset = v1["offset"]
    origin = [component * size for component in offset]

    elements = []
    for el in v1.get("elements", []):
        r, g, b = morton_decode(el["color"])
        elements.append(
            {
                "guid": el["guid"],
                "class": el["class"],
                "name": el.get("name"),
                "color": [r / 255, g / 255, b / 255],
                "indices": encode_morton_indices(sorted(el["indices"])),
            }
        )

    return {
        "version": _JSON_VERSION,
        "units": _UNITS,
        "upAxis": up_axis,
        "source": {"generator": "ifc2usd convert_v1_voxel_json", "convertedFrom": "v1"},
        "origin": origin,
        "lods": [{"size": size, "elements": elements}],
    }


def _variant_name(size: float) -> str:
    return f"size_{size}".replace(".", "_")


# 一辺 1 の立方体（中心が原点）。面は外向き（rightHanded）
_CUBE_POINTS = [(-0.5, -0.5, -0.5), (0.5, -0.5, -0.5), (0.5, 0.5, -0.5), (-0.5, 0.5, -0.5),
                (-0.5, -0.5, 0.5), (0.5, -0.5, 0.5), (0.5, 0.5, 0.5), (-0.5, 0.5, 0.5)]
_CUBE_FACES = [0, 3, 2, 1, 4, 5, 6, 7, 0, 1, 5, 4, 1, 2, 6, 5, 2, 3, 7, 6, 3, 0, 4, 7]
_CUBE_NORMALS = [(0, 0, -1), (0, 0, 1), (0, -1, 0), (1, 0, 0), (0, 1, 0), (-1, 0, 0)]  # 面の順


def _define_cube_mesh(stage, path, size: float):
    """一辺 ``size`` の立方体（中心が原点）の Mesh。Cube と同じ形を、どの DCC でもマテリアルが効く Mesh で。"""
    mesh = UsdGeom.Mesh.Define(stage, path)
    h = float(size)
    mesh.CreatePointsAttr([Gf.Vec3f(x * h, y * h, z * h) for x, y, z in _CUBE_POINTS])
    mesh.CreateFaceVertexCountsAttr([4] * 6)
    mesh.CreateFaceVertexIndicesAttr(_CUBE_FACES)
    mesh.CreateSubdivisionSchemeAttr().Set(UsdGeom.Tokens.none)
    # 面ごとの法線（faceVarying）。無いと Blender などが頂点で平均して角の丸い箱に描く
    mesh.CreateNormalsAttr([Gf.Vec3f(*n) for n in _CUBE_NORMALS for _ in range(4)])
    mesh.SetNormalsInterpolation(UsdGeom.Tokens.faceVarying)
    mesh.CreateExtentAttr().Set([Gf.Vec3f(-h / 2, -h / 2, -h / 2), Gf.Vec3f(h / 2, h / 2, h / 2)])
    return mesh


def _display_color_material(stage, scope_path):
    """``primvars:displayColor`` を diffuseColor に使う UsdPreviewSurface のマテリアル（全 prototype で共通）。
    usdview（Storm）・Blender（Attribute ノードになる）などで要素の色が出る。"""
    UsdGeom.Scope.Define(stage, scope_path)
    material = UsdShade.Material.Define(stage, scope_path.AppendChild("DisplayColor"))
    surface = UsdShade.Shader.Define(stage, material.GetPath().AppendChild("PreviewSurface"))
    surface.CreateIdAttr("UsdPreviewSurface")
    reader = UsdShade.Shader.Define(stage, material.GetPath().AppendChild("DisplayColorReader"))
    reader.CreateIdAttr("UsdPrimvarReader_float3")
    reader.CreateInput("varname", Sdf.ValueTypeNames.String).Set("displayColor")
    reader.CreateInput("fallback", Sdf.ValueTypeNames.Float3).Set(Gf.Vec3f(0.5, 0.5, 0.5))
    color = reader.CreateOutput("result", Sdf.ValueTypeNames.Float3)
    surface.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).ConnectToSource(color)
    surface.CreateInput("roughness", Sdf.ValueTypeNames.Float).Set(0.8)
    surface.CreateInput("metallic", Sdf.ValueTypeNames.Float).Set(0.0)
    material.CreateSurfaceOutput().ConnectToSource(surface.ConnectableAPI(), "surface")
    return material


def build_voxel_stage(
    elements: Sequence[VoxelElement],
    sizes: Sequence[float],
    reference_asset_path: str,
    output_path: str,
    reference_prim_path: str = "/IFC_Model",
    up_axis: str = "Z",
    fill: bool = False,
    cache: Optional[dict] = None,
) -> str:
    """`docs/viewer/spec.md` §3 の PointInstancer ボクセルレイヤーを構築し、
    `output_path` へ書き出す。

    正本 USD（`reference_asset_path`）への reference のみを持つ独立したレイヤーで、
    正本自体は書き換えない。`reference_asset_path` は `output_path` から見た
    相対パスにすること。

    書き出しは `stage.GetRootLayer().Save()` を用いる（内部の実装詳細だが
    重要な注意点）。`Usd.Stage.Export()` はステージを「現在選択中のvariantで
    合成された1枚のフラットな結果」として書き出すため、variantSet自体（他の
    variantの内容や `variantSets`/`variants` の合成情報）が失われる。variantを
    ビューワー側で切り替え可能な形で保持するには、raw な root layer をそのまま
    書き出す必要がある。この関数がその区別を吸収するため、呼び出し側は本関数の
    返り値（書き出し先パス）だけを見ればよい。

    要素（GUID）ごとに1 prototype（一辺 size の立方体 Mesh、displayColor 付き）を割り当て、
    全 prototype に `displayColor` を読む共通マテリアル（`VoxelMaterials/DisplayColor`、
    UsdPreviewSurface + UsdPrimvarReader_float3）を割り当てる。Cube（UsdGeom.Cube）にしないのは、
    Blender の USD 読み込みが Cube にマテリアルを割り当てず、displayColor があっても灰色で
    描くため（#97）。
    `customData["elementRanges"]` に GUID -> [start, count]（positions/
    protoIndices 内でのインスタンス範囲）を記録し、ビューワーからの逆引きを
    可能にする。LODサイズごとに `voxelLOD` variantSet の1 variantを対応させ、
    既定 variant は `sizes` の先頭とする。
    """
    if not sizes:
        raise ValueError("sizes must be non-empty")
    # 重複サイズは同じvariant名を再定義し、ボクセル化を無駄に繰り返すだけなので
    # 順序を保ったまま除去する。
    unique_sizes = list(dict.fromkeys(sizes))

    origin = scene_origin(elements)

    # In-memoryスタッシュ（CreateInMemory）だと、直後のAddReference()がanon:層の
    # 識別子を基準に相対パス解決を試みて失敗し、"Could not open asset"警告が
    # stderrに出る（実害はなく、Export後に正しいディレクトリから開けば解決するが、
    # 毎回のvoxelize実行でユーザーに紛らわしい警告を見せてしまう）。output_path
    # を最初からルートレイヤーのアンカーにすることで、参照解決が最初から成立する。
    stage = Usd.Stage.CreateNew(str(output_path))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y if up_axis == "Y" else UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)

    root_path = Sdf.Path(reference_prim_path)
    root = UsdGeom.Xform.Define(stage, root_path)
    root.GetPrim().GetReferences().AddReference(reference_asset_path, root_path)
    stage.SetDefaultPrim(root.GetPrim())

    voxels_path = root_path.AppendChild("Voxels")
    instancer = UsdGeom.PointInstancer.Define(stage, voxels_path)
    UsdGeom.Imageable(instancer.GetPrim()).CreatePurposeAttr().Set(UsdGeom.Tokens.proxy)

    prototypes_path = voxels_path.AppendChild("Prototypes")
    UsdGeom.Scope.Define(stage, prototypes_path)
    material = _display_color_material(stage, root_path.AppendChild("VoxelMaterials"))

    variant_set = instancer.GetPrim().GetVariantSets().AddVariantSet("voxelLOD")

    for size in unique_sizes:
        variant_name = _variant_name(size)
        variant_set.AddVariant(variant_name)
        variant_set.SetVariantSelection(variant_name)
        with variant_set.GetVariantEditContext():
            positions: list = []
            proto_indices: list = []
            proto_targets: list = []
            ranges: dict = {}

            for el in elements:
                if not len(el.vertices):
                    continue
                voxels = _voxels_for(el, size, origin, fill, cache)
                voxel_list = sorted(voxels)

                start = len(positions)
                ranges[el.guid] = [start, len(voxel_list)]
                if not voxel_list:
                    # このLODでは占有ボクセル0個。prototype/instanceは作らず
                    # rangeのみ記録する（JSON v2ライターと同じ「静かに消さない」方針）。
                    continue

                proto_index = len(proto_targets)
                for ix, iy, iz in voxel_list:
                    positions.append(
                        Gf.Vec3f(
                            origin[0] + (ix + 0.5) * size,
                            origin[1] + (iy + 0.5) * size,
                            origin[2] + (iz + 0.5) * size,
                        )
                    )
                    proto_indices.append(proto_index)

                cube_path = prototypes_path.AppendChild(f"{variant_name}_Element_{proto_index}")
                cube = _define_cube_mesh(stage, cube_path, size)
                cube.GetDisplayColorAttr().Set([Gf.Vec3f(*el.color)])
                UsdShade.MaterialBindingAPI.Apply(cube.GetPrim()).Bind(material)
                proto_targets.append(cube_path)

            instancer.CreatePositionsAttr().Set(positions)
            instancer.CreateProtoIndicesAttr().Set(proto_indices)
            instancer.CreatePrototypesRel().SetTargets(proto_targets)
            instancer.GetPrim().SetCustomDataByKey("elementRanges", ranges)

    variant_set.SetVariantSelection(_variant_name(unique_sizes[0]))

    # stage.Export()ではなくroot layer(Sdf.Layer)自体をSaveする。
    # Usd.Stage.Export()は「現在選択中のvariantで合成された1枚のフラットな
    # 結果」を書き出すためvariantSet自体が失われるが、Sdf.Layer.Save()は
    # レイヤーの生の記述（variantSet/variants含む）をそのまま書き出す。
    stage.GetRootLayer().Save()
    return str(output_path)
