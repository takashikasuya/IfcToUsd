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

from pxr import Gf, Usd, UsdGeom, UsdPhysics, UsdShade

logger = logging.getLogger("ifc2usd")

FORMAT = "physics-roles-v1"
ROLES = ("static", "ignore", "needs-review", "articulated")
PASSABILITY = ("blocked", "passable")
JOINT_TYPES = ("revolute", "prismatic")
JOINT_STATES = ("needs-review", "confirmed")
JOINT_UNITS = {"revolute": "deg", "prismatic": "model"}
JOINTS_PATH = "/PhysicsJoints"
APPROXIMATIONS = ("convexHull", "convexDecomposition", "none")
# 動く剛体（扉）は三角形メッシュ（none）の衝突を持てない（PhysX など）。既定は凸包にする
ARTICULATED_APPROXIMATION = "convexHull"
GRAVITY = 9.81
SCENE_PATH = "/PhysicsScene"
MATERIALS_PATH = "/PhysicsMaterials"


@dataclass(frozen=True)
class PhysicsJoint:
    """IMS の ``joint``。座標・長さは IFC の長さ単位の世界（モデル）座標のまま持つ。"""

    type: str  # revolute | prismatic
    state: str  # needs-review | confirmed
    operation_type: str
    lower: float
    upper: float
    length_unit_scale: float
    assumption_id: str | None
    origin: tuple[float, float, float] | None  # revolute のみ
    direction: tuple[float, float, float]  # revolute: axis.direction / prismatic: direction
    opens_toward: tuple[float, float, float] | None  # revolute のみ


@dataclass(frozen=True)
class PhysicsElement:
    global_id: str
    role: str
    approximation: str | None = None
    material: tuple[float, float, float] | None = None  # static, dynamic, restitution
    passability: str | None = None
    parent: str | None = None
    joint: PhysicsJoint | None = None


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


def _finite(value, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"physics-roles: {what} must be a finite number")
    return float(value)


def _vec3(value, what: str) -> tuple[float, float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"physics-roles: {what} must have exactly 3 numbers")
    x, y, z = (_finite(v, what) for v in value)
    return (x, y, z)


def _parse_joint(joint, gid: str) -> PhysicsJoint:
    if not isinstance(joint, dict):
        raise ValueError(f"physics-roles: joint of {gid} must be an object")
    jtype = joint.get("type")
    if jtype not in JOINT_TYPES:
        raise ValueError(f"physics-roles: unknown joint type {jtype!r} for {gid}")
    state = joint.get("state")
    if state not in JOINT_STATES:
        raise ValueError(f"physics-roles: unknown joint state {state!r} for {gid}")
    source = joint.get("source")
    if not isinstance(source, dict):
        raise ValueError(f"physics-roles: joint source of {gid} must be an object")
    op = source.get("operationType")
    if not isinstance(op, str) or not op:
        raise ValueError(f"physics-roles: joint source.operationType of {gid} must be a non-empty string")
    for key in ("from", "geometry"):
        if source.get(key) is None:
            raise ValueError(f"physics-roles: joint source.{key} of {gid} is required")
    limits = joint.get("limits")
    if not isinstance(limits, dict):
        raise ValueError(f"physics-roles: joint limits of {gid} must be an object")
    if limits.get("unit") != JOINT_UNITS[jtype]:
        raise ValueError(
            f"physics-roles: unknown limits unit {limits.get('unit')!r} for {jtype} joint of {gid} "
            f"(expected {JOINT_UNITS[jtype]!r})"
        )
    lower = _finite(limits.get("lower"), f"limits.lower of {gid}")
    upper = _finite(limits.get("upper"), f"limits.upper of {gid}")
    if lower > upper:
        raise ValueError(f"physics-roles: limits.lower > limits.upper for {gid}")
    scale = _finite(joint.get("lengthUnitScale"), f"lengthUnitScale of {gid}")
    if scale <= 0:
        raise ValueError(f"physics-roles: lengthUnitScale of {gid} must be > 0")
    assumption = joint.get("assumptionId")
    if state == "confirmed" and not isinstance(assumption, str):
        raise ValueError(f"physics-roles: confirmed joint of {gid} needs assumptionId")
    if jtype == "revolute":
        axis = joint.get("axis")
        if not isinstance(axis, dict):
            raise ValueError(f"physics-roles: axis of {gid} must be an object")
        origin = _vec3(axis.get("origin"), f"axis.origin of {gid}")
        direction = _vec3(axis.get("direction"), f"axis.direction of {gid}")
        opens = _vec3(joint.get("opensToward"), f"opensToward of {gid}")
    else:
        origin = opens = None
        direction = _vec3(joint.get("direction"), f"direction of {gid}")
    if math.sqrt(sum(c * c for c in direction)) < 1e-9:
        raise ValueError(f"physics-roles: joint direction of {gid} must not be zero")
    return PhysicsJoint(
        jtype, state, op if isinstance(op, str) else "", lower, upper, scale,
        assumption if isinstance(assumption, str) else None, origin, direction, opens,
    )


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
        passability = item.get("passability")
        if passability is not None and passability not in PASSABILITY:
            raise ValueError(f"physics-roles: unknown passability {passability!r} for {gid}")
        if role == "articulated" and passability is None:
            raise ValueError(
                f"physics-roles: articulated element {gid} needs passability "
                f"({'/'.join(sorted(PASSABILITY))})"
            )
        parent = item.get("parent")
        if parent is not None and not isinstance(parent, str):
            raise ValueError(f"physics-roles: parent of {gid} must be a string GlobalId")
        joint = item.get("joint")
        if role == "articulated" and joint is None:
            raise ValueError(f"physics-roles: articulated element {gid} needs a joint")
        if role == "articulated" and approx == "none":
            raise ValueError(
                f"physics-roles: articulated element {gid} cannot use approximation 'none' "
                f"(a dynamic rigid body needs convexHull or convexDecomposition)"
            )
        if role == "articulated" and parent is not None:
            raise ValueError(f"physics-roles: articulated element {gid} must not have a parent")
        if joint is not None and parent is not None:
            raise ValueError(f"physics-roles: door part {gid} has a parent, so its joint must be null")
        if joint is not None and role != "articulated":
            raise ValueError(f"physics-roles: joint is only valid for articulated elements ({gid} is {role})")
        if joint is not None:
            joint = _parse_joint(joint, gid)
        elements.append(PhysicsElement(gid, role, approx, material, passability, parent, joint))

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
    for e in roles.elements:
        if e.role == "articulated" and e.global_id in known:
            entity = ifc_file.by_guid(e.global_id)
            if not entity.is_a("IfcDoor"):
                raise ValueError(
                    f"physics-roles: articulated is only valid for IfcDoor, "
                    f"but {e.global_id} is {entity.is_a()}"
                )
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
    articulated: list = []
    doors = {e.global_id for e in roles.elements if e.role == "articulated"}
    for el in sorted(roles.elements, key=lambda e: e.global_id):
        if el.role not in ("static", "articulated"):
            continue
        if el.parent in doors:
            continue  # 扉の部品は衝突から外す（README 参照）。扉が無ければ従来どおり
        path = mesh_paths.get(el.global_id)
        if path is None:
            skipped += 1
            continue
        mesh_prim = stage.GetPrimAtPath(path)
        if el.role == "articulated":
            UsdPhysics.RigidBodyAPI.Apply(mesh_prim)
            articulated.append((el, mesh_prim))
        UsdPhysics.CollisionAPI.Apply(mesh_prim)
        mesh_col = UsdPhysics.MeshCollisionAPI.Apply(mesh_prim)
        approximation = el.approximation
        if el.role == "articulated" and approximation is None:
            approximation = ARTICULATED_APPROXIMATION
        if approximation is not None:
            mesh_col.CreateApproximationAttr(approximation)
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

    if articulated:
        cache = UsdGeom.XformCache(Usd.TimeCode.Default())
        meters_per_unit = UsdGeom.GetStageMetersPerUnit(stage) or 1.0
        for el, mesh_prim in articulated:
            _write_joint(stage, el, mesh_prim, cache, meters_per_unit)
        logger.info("Physics: %d articulated joints", len(articulated))


def _joint_name(global_id: str) -> str:
    # 単射な符号化: '_' -> "__"、'$' -> "_D"（'$' と '_' が同じ prim 名に潰れない）
    return "joint_" + "".join(
        c if c.isalnum() else "__" if c == "_" else "_D" if c == "$" else "_X%02x" % ord(c)
        for c in global_id
    )


def _write_joint(stage, el: PhysicsElement, body, cache, meters_per_unit: float) -> None:
    """扉 1 枚ぶんの関節 prim を ``/PhysicsJoints`` に書く。

    座標は IFC の長さ単位 → メートル（``lengthUnitScale``）→ stage の単位（metersPerUnit）と直し、
    メッシュが載っている /IFC_Model の変換（``--y-up`` の回転）を通してワールドへ置く。
    body0 は空（世界に固定）なので localPos0/localRot0 はワールド、localPos1/localRot1 は扉本体の
    mesh prim のローカルで、どちらも関節の X 軸が動作軸に一致する向きに揃える。
    """
    joint = el.joint
    k = joint.length_unit_scale / meters_per_unit
    root_xf = cache.GetLocalToWorldTransform(stage.GetDefaultPrim())

    if not stage.GetPrimAtPath(JOINTS_PATH):
        stage.DefinePrim(JOINTS_PATH, "Scope")
    path = f"{JOINTS_PATH}/{_joint_name(el.global_id)}"
    if joint.type == "revolute":
        usd_joint = UsdPhysics.RevoluteJoint.Define(stage, path)
        origin_model = Gf.Vec3d(*joint.origin) * k
        usd_joint.CreateLowerLimitAttr(joint.lower)  # 度のまま
        usd_joint.CreateUpperLimitAttr(joint.upper)
    else:
        usd_joint = UsdPhysics.PrismaticJoint.Define(stage, path)
        origin_model = Gf.Vec3d(0.0, 0.0, 0.0)
        usd_joint.CreateLowerLimitAttr(joint.lower * k)  # stage の長さ単位へ
        usd_joint.CreateUpperLimitAttr(joint.upper * k)

    # 方向ベクトルは回転のみ、点は平行移動も受ける
    # 最大成分で割ってから正規化する（有限だが巨大な値で二乗和が溢れて軸が狂うのを防ぐ）
    raw_dir = Gf.Vec3d(*joint.direction)
    raw_dir /= max(abs(c) for c in joint.direction)
    direction_world = root_xf.TransformDir(raw_dir).GetNormalized()
    origin_world = root_xf.Transform(origin_model)
    frame0 = Gf.Matrix4d(1.0)
    frame0.SetRotateOnly(Gf.Rotation(Gf.Vec3d(1.0, 0.0, 0.0), direction_world))
    frame0.SetTranslateOnly(origin_world)
    frame1 = frame0 * cache.GetLocalToWorldTransform(body).GetInverse()

    usd_joint.CreateAxisAttr("X")
    usd_joint.CreateBody0Rel()
    usd_joint.CreateBody1Rel().SetTargets([body.GetPath()])
    usd_joint.CreateLocalPos0Attr(Gf.Vec3f(frame0.ExtractTranslation()))
    usd_joint.CreateLocalRot0Attr(Gf.Quatf(frame0.ExtractRotationQuat()))
    usd_joint.CreateLocalPos1Attr(Gf.Vec3f(frame1.ExtractTranslation()))
    usd_joint.CreateLocalRot1Attr(Gf.Quatf(frame1.ExtractRotationQuat()))

    prim = usd_joint.GetPrim()
    prim.SetCustomDataByKey("state", joint.state)
    prim.SetCustomDataByKey("operationType", joint.operation_type)
    prim.SetCustomDataByKey("passability", el.passability or "")
    prim.SetCustomDataByKey("assumptionId", joint.assumption_id or "")
    prim.SetCustomDataByKey("ifcGlobalId", el.global_id)
    if joint.opens_toward is not None:
        peak = max(abs(c) for c in joint.opens_toward) or 1.0
        opens = root_xf.TransformDir(Gf.Vec3d(*joint.opens_toward) / peak).GetNormalized()
        prim.SetCustomDataByKey("opensToward", Gf.Vec3d(opens))
