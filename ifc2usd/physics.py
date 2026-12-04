"""IMS の ``physics-roles-v1`` を読み、USD Physics（静的な衝突体）として書く。

役割は IMS が決める。ここではクラス名からの推測はせず、表に無い要素には何も付けない。
``role: static`` の要素の ``mesh`` prim に CollisionAPI / MeshCollisionAPI を付ける（RigidBodyAPI は
付けない。剛体の無い衝突体は静的、という USD Physics の規約）。
"""

from __future__ import annotations

import hashlib
import json
import math
import logging
from dataclasses import dataclass, field
from pathlib import Path

from pxr import Gf, UsdPhysics, UsdShade

logger = logging.getLogger("ifc2usd")

FORMAT = "physics-roles-v1"
ROLES = ("static", "ignore", "needs-review")
APPROXIMATIONS = ("convexHull", "convexDecomposition", "none")
GRAVITY = 9.81
SCENE_PATH = "/PhysicsScene"
MATERIALS_PATH = "/PhysicsMaterials"


@dataclass(frozen=True)
class PhysicsElement:
    global_id: str
    role: str
    approximation: str | None = None
    material: tuple[float, float, float] | None = None  # static, dynamic, restitution


@dataclass(frozen=True)
class PhysicsRoles:
    elements: tuple[PhysicsElement, ...]
    record: dict = field(default_factory=dict)


def _number(value, what: str) -> float:
    """摩擦・反発係数。IMS の physics-roles-v1 と同じく、有限で 0 以上の数だけを受ける。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"physics-roles: {what} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"physics-roles: {what} must be a finite number >= 0")
    return number


def load_physics_roles(path: Path) -> PhysicsRoles:
    """役割表を読んで検証する。不正は ValueError。"""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ValueError(f"physics-roles file not readable: {path} ({exc.strerror or exc})") from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"physics-roles file is not valid JSON: {path} ({exc})") from exc
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError(f"physics-roles format must be {FORMAT!r}: {path}")
    items = doc.get("elements")
    if not isinstance(items, list):
        raise ValueError("physics-roles: 'elements' must be a list")

    elements = []
    for i, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("globalId"), str):
            raise ValueError(f"physics-roles: elements[{i}] needs a string globalId")
        gid = item["globalId"]
        role = item.get("role")
        if role not in ROLES:
            raise ValueError(f"physics-roles: unknown role {role!r} for {gid}")
        approx = item.get("approximation")
        if approx is not None and approx not in APPROXIMATIONS:
            raise ValueError(f"physics-roles: unknown approximation {approx!r} for {gid}")
        material = None
        mat = item.get("material")
        if mat is not None:
            if not isinstance(mat, dict):
                raise ValueError(f"physics-roles: material of {gid} must be an object")
            material = (
                _number(mat.get("staticFriction"), f"staticFriction of {gid}"),
                _number(mat.get("dynamicFriction"), f"dynamicFriction of {gid}"),
                _number(mat.get("restitution"), f"restitution of {gid}"),
            )
        elements.append(PhysicsElement(gid, role, approx, material))

    profile = doc.get("profile")
    profile_sha = profile.get("sha256") if isinstance(profile, dict) else None
    record = {
        "format": FORMAT,
        "profileSha256": profile_sha if isinstance(profile_sha, str) else "",
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    return PhysicsRoles(tuple(elements), record)


def validate_against_ifc(roles: PhysicsRoles, ifc_file) -> None:
    """IFC に無い GlobalId があれば ValueError。"""
    known = {e.GlobalId for e in ifc_file.by_type("IfcRoot")}
    unknown = sorted({e.global_id for e in roles.elements} - known)
    if unknown:
        raise ValueError(
            f"physics-roles: GlobalId not found in IFC: {', '.join(unknown[:5])}"
            + (" ..." if len(unknown) > 5 else "")
        )


def _material_name(values: tuple[float, float, float]) -> str:
    return "pm_" + hashlib.sha1(repr(values).encode()).hexdigest()[:12]


def apply_physics(stage, roles: PhysicsRoles, mesh_paths: dict, y_up: bool) -> None:
    """``mesh_paths``（GlobalId → mesh prim パス）に役割表を適用し、PhysicsScene を定義する。"""
    scene = UsdPhysics.Scene.Define(stage, SCENE_PATH)
    axis = Gf.Vec3f(0.0, -1.0, 0.0) if y_up else Gf.Vec3f(0.0, 0.0, -1.0)
    scene.CreateGravityDirectionAttr(axis)
    scene.CreateGravityMagnitudeAttr(GRAVITY)

    phys_materials: dict = {}
    applied = skipped = 0
    for el in sorted(roles.elements, key=lambda e: e.global_id):
        if el.role != "static":
            continue
        path = mesh_paths.get(el.global_id)
        if path is None:
            skipped += 1
            continue
        mesh_prim = stage.GetPrimAtPath(path)
        UsdPhysics.CollisionAPI.Apply(mesh_prim)
        mesh_col = UsdPhysics.MeshCollisionAPI.Apply(mesh_prim)
        if el.approximation is not None:
            mesh_col.CreateApproximationAttr(el.approximation)
        applied += 1

        if el.material is not None:
            mat = phys_materials.get(el.material)
            if mat is None:
                if not stage.GetPrimAtPath(MATERIALS_PATH):
                    stage.DefinePrim(MATERIALS_PATH, "Scope")
                mat = UsdShade.Material.Define(stage, f"{MATERIALS_PATH}/{_material_name(el.material)}")
                api = UsdPhysics.MaterialAPI.Apply(mat.GetPrim())
                api.CreateStaticFrictionAttr(el.material[0])
                api.CreateDynamicFrictionAttr(el.material[1])
                api.CreateRestitutionAttr(el.material[2])
                phys_materials[el.material] = mat
            UsdShade.MaterialBindingAPI.Apply(mesh_prim)
            UsdShade.MaterialBindingAPI(mesh_prim).Bind(
                mat, UsdShade.Tokens.weakerThanDescendants, "physics"
            )
    logger.info("Physics: %d static colliders, %d without mesh in stage (ignored)", applied, skipped)
