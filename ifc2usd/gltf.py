"""USD ステージを glTF(GLB) へエクスポートする。

`docs/viewer/spec.md` §4.1 の `scene.json` が GUID で結合するため、各ノードの
`extras` に `guid`/`class`/`name` を必ず付与する。座標系・マテリアル変換は
`IFC_to_GLTF.ipynb` の知見（trimesh の Scene グラフに階層を積み上げ、
マテリアルの diffuse を反映する）を踏まえるが、入力は IFC ではなく
`ifc2usd convert` で構築済みの USD ステージそのもの。
"""

from __future__ import annotations

import numpy as np
import trimesh
from pxr import Usd, UsdGeom, UsdShade

from .usd import MESH_PRIM_NAME, PBR_SHADER_NAME, SPACE_MESH_PRIM_NAME

_DEFAULT_COLOR = (0.5, 0.5, 0.5)
# usd.py の create_materials が実際に設定する既定値と揃える（非金属・完全拡散反射）。
_DEFAULT_METALLIC = 0.0
_DEFAULT_ROUGHNESS = 1.0


def _local_matrix(prim: Usd.Prim) -> np.ndarray:
    """prim自身の親相対ローカル変換行列を、trimesh/numpyの列ベクトル規約で返す。

    Gf.Matrix4d は行ベクトル規約（並進が最終行）のため転置する。
    """
    xformable = UsdGeom.Xformable(prim)
    if not xformable:
        return np.eye(4)
    return np.array(xformable.GetLocalTransformation()).T


def _node_metadata(prim: Usd.Prim) -> dict:
    cd = prim.GetCustomData()
    metadata = {}
    if "GUID" in cd:
        metadata["guid"] = cd["GUID"]
    if "class" in cd:
        metadata["class"] = cd["class"]
    if cd.get("Name") is not None:
        metadata["name"] = cd["Name"]
    return metadata


def _mesh_display_color(mesh: UsdGeom.Mesh) -> tuple[float, float, float]:
    colors = mesh.GetDisplayColorAttr().Get()
    if colors:
        c = colors[0]
        return (c[0], c[1], c[2])
    return _DEFAULT_COLOR


def _surface_shader(stage: Usd.Stage, mat_path):
    """マテリアルの surface 出力をたどってシェーダを得る。

    他ツールが書いた USD ではシェーダ prim 名が ifc2usd の規約と違うため、
    名前決め打ちではなく接続から解決し、たどれなければ規約名へフォールバックする。
    """
    material = UsdShade.Material(stage.GetPrimAtPath(mat_path))
    if material:
        source = material.ComputeSurfaceSource()
        shader = source[0] if isinstance(source, tuple) else source
        if shader:
            return shader

    prim = stage.GetPrimAtPath(mat_path.AppendChild(PBR_SHADER_NAME))
    return UsdShade.Shader(prim) if prim.IsValid() else None


def _mesh_material_properties(
    mesh: UsdGeom.Mesh, stage: Usd.Stage
) -> tuple[float, float, float, float, float, float]:
    """バインドされたマテリアルの diffuseColor/opacity/metallic/roughness を返す。

    マテリアル未バインドの場合は、usd.py の create_mesh が常に設定する
    displayColor にフォールバックする（灰色決め打ちにはしない）。metallic/roughness
    も usd.py の create_materials と同じ既定値(0.0/1.0、非金属)にフォールバックする
    ——これを省略してglTFの pbrMetallicRoughness に metallicFactor/roughnessFactor
    を書かないと、glTF仕様の既定値(いずれも1.0=完全な金属)が採用されてしまう。
    金属は環境マップ由来の鏡面反射でしか光らないため、環境マップの無いこの
    ビューワーのシンプルな指向性/半球照明下では、baseColorFactorが正しくても
    ほぼ真っ黒に描画される（Issue #19のE2Eテストで実際に発見したレンダリング
    バグ）。
    """
    mat_path = UsdShade.MaterialBindingAPI(mesh).GetDirectBinding().GetMaterialPath()
    shader = _surface_shader(stage, mat_path) if mat_path else None
    if shader is None:
        r, g, b = _mesh_display_color(mesh)
        opacities = mesh.GetDisplayOpacityAttr().Get()  # spaceMesh（IfcSpace）だけが持つ
        alpha = float(opacities[0]) if opacities else 1.0
        return (r, g, b, alpha, _DEFAULT_METALLIC, _DEFAULT_ROUGHNESS)

    diffuse_input = shader.GetInput("diffuseColor")
    diffuse = diffuse_input.Get() if diffuse_input else None
    if diffuse is None:
        r, g, b = _mesh_display_color(mesh)
    else:
        r, g, b = diffuse[0], diffuse[1], diffuse[2]

    opacity_input = shader.GetInput("opacity")
    opacity = opacity_input.Get() if opacity_input else None
    alpha = float(opacity) if opacity is not None else 1.0

    metallic_input = shader.GetInput("metallic")
    metallic_value = metallic_input.Get() if metallic_input else None
    metallic = float(metallic_value) if metallic_value is not None else _DEFAULT_METALLIC

    roughness_input = shader.GetInput("roughness")
    roughness_value = roughness_input.Get() if roughness_input else None
    roughness = float(roughness_value) if roughness_value is not None else _DEFAULT_ROUGHNESS

    return (r, g, b, alpha, metallic, roughness)


def _mesh_to_trimesh(mesh_prim: Usd.Prim, stage: Usd.Stage) -> trimesh.Trimesh:
    mesh = UsdGeom.Mesh(mesh_prim)
    points = mesh.GetPointsAttr().Get() or []
    point_arr = np.array([(p[0], p[1], p[2]) for p in points], dtype=np.float64)
    indices = np.array(mesh.GetFaceVertexIndicesAttr().Get() or [], dtype=np.int64)

    # 法線は face-varying（indices と同じ長さ、faceVertexIndices 順）で格納されて
    # おり、points（重複除去された頂点位置）とは長さが一致しない。points を
    # indices で展開（面-corner ごとに複製）することで、法線と1:1に揃える。
    exploded_vertices = point_arr[indices]
    faces = np.arange(len(indices)).reshape(-1, 3)

    tri_mesh = trimesh.Trimesh(vertices=exploded_vertices, faces=faces, process=False)

    normals = mesh.GetNormalsAttr().Get()
    if normals and len(normals) == len(exploded_vertices):
        tri_mesh.vertex_normals = np.array([(n[0], n[1], n[2]) for n in normals], dtype=np.float64)

    r, g, b, alpha, metallic, roughness = _mesh_material_properties(mesh, stage)
    pbr = trimesh.visual.material.PBRMaterial(
        baseColorFactor=[r, g, b, alpha],
        metallicFactor=metallic,
        roughnessFactor=roughness,
        alphaMode="BLEND" if alpha < 1.0 else "OPAQUE",
    )
    tri_mesh.visual = trimesh.visual.TextureVisuals(material=pbr)
    return tri_mesh


def _add_node(
    stage: Usd.Stage,
    prim: Usd.Prim,
    parent_node_name: str,
    scene: trimesh.Scene,
    include_spaces: bool,
    parent_correction: np.ndarray,
) -> None:
    node_name = prim.GetName()
    local_matrix = parent_correction @ _local_matrix(prim)
    child_correction = np.eye(4)
    metadata = _node_metadata(prim)

    mesh_prim = stage.GetPrimAtPath(prim.GetPath().AppendChild(MESH_PRIM_NAME))
    space_prim = stage.GetPrimAtPath(prim.GetPath().AppendChild(SPACE_MESH_PRIM_NAME))
    if not mesh_prim.IsValid() and include_spaces and space_prim.IsValid():
        # GUID・class を持つ Space のノード自身にメッシュを付ける（#96）。そのために spaceMesh の平行移動を
        # ノードへ移し、子（部屋に置かれた要素）では打ち消して、ワールドの位置を変えない
        mesh_prim = space_prim
        offset = _local_matrix(space_prim)
        local_matrix = local_matrix @ offset
        child_correction = np.linalg.inv(offset)
    if mesh_prim.IsValid():
        tri_mesh = _mesh_to_trimesh(mesh_prim, stage)
        scene.add_geometry(
            tri_mesh,
            node_name=node_name,
            geom_name=node_name,
            parent_node_name=parent_node_name,
            transform=local_matrix,
            metadata=metadata,
        )
    else:
        scene.graph.update(
            frame_to=node_name, frame_from=parent_node_name, matrix=local_matrix, metadata=metadata
        )

    for child in prim.GetChildren():
        if child.GetName() in (MESH_PRIM_NAME, SPACE_MESH_PRIM_NAME):
            continue
        _add_node(stage, child, node_name, scene, include_spaces, child_correction)


def export_gltf(stage: Usd.Stage, output_path: str, include_spaces: bool = True) -> str:
    """USD ステージを glTF(GLB) へエクスポートし、書き出し先パスを返す。

    ステージに IfcSpace の形状（``convert --include-spaces``）があれば、半透明のメッシュとして Space の
    ノードに付ける。glTF には purpose が無く常に表示されるので、``include_spaces=False`` で省ける。
    """
    scene = trimesh.Scene()
    root = stage.GetDefaultPrim()
    _add_node(stage, root, scene.graph.base_frame, scene, include_spaces, np.eye(4))
    scene.export(str(output_path))
    return str(output_path)
