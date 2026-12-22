"""IFC → USD 変換の CLI エントリポイント。

サブコマンド構成: ``convert`` / ``voxelize`` / ``export-gltf`` / ``benchmark`` / ``serve``。
後方互換のため、サブコマンド名を省略した旧来の呼び出し
(``ifc2usd <ifc> ...``) は ``convert`` として扱う。

例:
    uv run ifc2usd files/ToyodaLab.ifc
    uv run ifc2usd convert files/ToyodaLab.ifc -o output/model.usdc --y-up --verbose
    uv run ifc2usd voxelize output/model.usdc --size 0.5
    uv run ifc2usd export-gltf output/model.usdc
    uv run ifc2usd serve output/model.usdc
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import webbrowser
from pathlib import Path
from time import perf_counter

import ifcopenshell
from pxr import Usd, UsdGeom
from tqdm import tqdm

from . import __version__
from .gltf import export_gltf
from .ifc import GeometryData, create_settings, get_geometry, get_space_geometry, get_space_shapes
from .mapping import MappingValidationError
from .performance import run_benchmark
from .serve import build_serve_directory, make_server
from .space_heatmap import build_space_voxel_json
from .twin import TwinClient, build_twin_json
from .twin_proxy import TwinProxy, load_twin_config
from .physics import load_physics_roles, validate_against_ifc
from .scope import ConvertScope, resolve_scope
from .usd import build_stage, elements_from_stage
from .voxel import (
    VoxelElement,
    build_voxel_json,
    build_voxel_stage,
    populate_voxel_cache,
    scene_origin,
)

logger = logging.getLogger("ifc2usd")

_USD_EXTENSIONS = (".usd", ".usda", ".usdc")


def convert(
    ifc_path: Path,
    output_path: Path,
    y_up: bool = False,
    scope: ConvertScope | None = None,
    physics_roles: Path | None = None,
    include_spaces: bool = False,
) -> Path:
    """IFC ファイルを構造化された USD ステージへ変換して書き出す。

    ``scope`` を渡すと、その階・要素だけを出力する（空間の階層は保つ。``ifc2usd.scope``）。
    見つからない GlobalId などの不正な範囲は ValueError。
    ``physics_roles`` に IMS の physics-roles-v1 JSON を渡すと USD Physics を書く（不正は ValueError）。
    ``include_spaces`` で IfcSpace の形状も書く（``spaceMesh``、purpose = guide。#96）。
    """
    if include_spaces and scope is not None and scope.storey is None:
        raise ValueError("--include-spaces cannot be used with --global-ids (the list cannot contain spaces)")
    physics = load_physics_roles(physics_roles) if physics_roles is not None else None
    logger.info("Opening IFC: %s", ifc_path)
    ifc_file = ifcopenshell.open(str(ifc_path))
    if physics is not None:
        validate_against_ifc(physics, ifc_file)
    scope_ids = resolve_scope(ifc_file, scope) if scope is not None else None
    if scope_ids is not None:
        logger.info("Scope %s: %d elements", scope.record(), len(scope_ids))

    settings = create_settings()

    geometries: dict = {}
    materials: dict = {}
    for verts, indices, norms, info, material, color, translate in tqdm(
        get_geometry(settings, ifc_file, materials, scope_ids), desc="Reading geometry"
    ):
        faces = [3] * (len(indices) // 3)
        geometries[info["GlobalId"]] = GeometryData(
            faces, verts, indices, material, color, norms, translate
        )

    logger.info("Extracted %d geometries, %d materials", len(geometries), len(materials))

    spaces = dict(get_space_shapes(settings, ifc_file, scope_ids)) if include_spaces else None
    if spaces is not None:
        logger.info("Extracted %d IfcSpace geometries", len(spaces))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    build_stage(
        ifc_file,
        geometries,
        materials,
        str(output_path),
        y_up=y_up,
        scope_ids=scope_ids,
        scope_record=scope.record() if scope is not None else None,
        physics=physics,
        spaces=spaces,
    )
    logger.info("Wrote USD: %s", output_path)
    return output_path


def _default_output(ifc_path: Path) -> Path:
    return Path("output") / f"{ifc_path.stem}_structured.usdc"


def _add_convert_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("ifc_path", type=Path, help="Path to the input .ifc file")
    parser.add_argument(
        "-o", "--output", type=Path, default=None,
        help="Output .usd/.usda/.usdc path (default: output/<name>_structured.usdc)",
    )
    parser.add_argument("--y-up", action="store_true", help="Use Y-UP axis instead of the IFC default Z-UP")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--storey", metavar="GLOBALID",
        help="Only output elements in this IfcBuildingStorey (and the spaces under it); "
        "the spatial hierarchy is kept",
    )
    scope.add_argument(
        "--global-ids", type=Path, metavar="FILE",
        help="Only output the elements listed in FILE (one GlobalId per line; blank lines and "
        "lines starting with # are ignored) and their aggregated parts",
    )
    parser.add_argument(
        "--physics-roles", type=Path, metavar="FILE",
        help="IMS physics-roles-v1 JSON: write USD Physics (static colliders on the mesh prims of "
        "role=static elements, physics materials, /PhysicsScene)",
    )
    parser.add_argument(
        "--include-spaces", action="store_true",
        help="Also write IfcSpace geometry as <Space>/spaceMesh prims (purpose=guide); "
        "cannot be combined with --global-ids",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")


def _read_global_ids(path: Path, parser: argparse.ArgumentParser) -> tuple[str, ...]:
    if not path.is_file():
        parser.error(f"GlobalId list not found: {path}")
    ids = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            ids.append(line)
    if not ids:
        parser.error(f"GlobalId list is empty: {path}")
    return tuple(ids)


def _configure_logging(verbose: bool) -> None:
    # force=True: 同一プロセス内で複数のサブコマンドが呼ばれても
    # （テストスイートなど）毎回のverbose設定を確実に反映させる。
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
        force=True,
    )


def _run_convert(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    _configure_logging(args.verbose)
    if not args.ifc_path.is_file():
        parser.error(f"IFC file not found: {args.ifc_path}")

    scope = None
    if args.storey is not None:
        scope = ConvertScope(storey=args.storey)
    elif args.global_ids is not None:
        scope = ConvertScope(global_ids=_read_global_ids(args.global_ids, parser))

    output_path = args.output or _default_output(args.ifc_path)
    try:
        convert(
            args.ifc_path, output_path, y_up=args.y_up, scope=scope, physics_roles=args.physics_roles,
            include_spaces=args.include_spaces,
        )
    except ValueError as exc:
        # 範囲の誤り（見つからない GlobalId など）は使い方の誤りとして終了コード 2
        parser.error(str(exc))
    return 0


def _default_voxel_output(input_path: Path) -> Path:
    return Path("output") / f"{input_path.stem}_voxels"


def _add_voxelize_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "input_path", type=Path,
        help="Path to a converted .usd/.usda/.usdc (recommended) or a source .ifc file",
    )
    parser.add_argument(
        "--size", type=float, action="append", dest="sizes",
        help="Voxel size in meters (repeatable for multiple LODs; default: 0.5)",
    )
    parser.add_argument(
        "--fill", action="store_true", help="Include interior fill in addition to surface occupancy"
    )
    parser.add_argument(
        "-o", "--output", type=Path, default=None,
        help="Output base path without extension (default: output/<name>_voxels)",
    )
    parser.add_argument(
        "--profile", type=Path, default=None,
        help="Write detailed voxelization phase timings as JSON",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")


def _run_voxelize(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    total_started = perf_counter()
    _configure_logging(args.verbose)
    if not args.input_path.is_file():
        parser.error(f"input file not found: {args.input_path}")

    sizes = args.sizes or [0.5]
    suffix = args.input_path.suffix.lower()

    output_base = args.output or _default_voxel_output(args.input_path)
    output_base.parent.mkdir(parents=True, exist_ok=True)
    usd_open_seconds = 0.0
    elements_from_stage_seconds = 0.0

    if suffix in _USD_EXTENSIONS:
        reference_path = args.input_path
        phase_started = perf_counter()
        stage = Usd.Stage.Open(str(reference_path))
        usd_open_seconds = perf_counter() - phase_started
        phase_started = perf_counter()
        elements = elements_from_stage(stage)
        elements_from_stage_seconds = perf_counter() - phase_started
    elif suffix == ".ifc":
        # PointInstancerレイヤー（.usda）は正本USDへの相対referenceを持つため、
        # 変換元USDはtempディレクトリではなく出力先の隣に永続化する
        # （tempに置くとreferenceが壊れたリンクになってしまう）。
        reference_path = output_base.parent / f"{args.input_path.stem}_structured.usdc"
        convert(args.input_path, reference_path)
        phase_started = perf_counter()
        stage = Usd.Stage.Open(str(reference_path))
        usd_open_seconds = perf_counter() - phase_started
        phase_started = perf_counter()
        elements = elements_from_stage(stage)
        elements_from_stage_seconds = perf_counter() - phase_started
    else:
        parser.error(f"unsupported input file type: {suffix or args.input_path}")

    if not elements:
        parser.error(f"no voxelizable elements found in: {args.input_path}")

    up_axis = str(UsdGeom.GetStageUpAxis(stage))
    source_name = reference_path.name

    # JSON と PointInstancer は同じ (要素, LOD) をボクセル化するので結果を共有する
    voxel_cache: dict = {}
    occupancy_by_size: dict[str, float] = {}
    if args.profile is not None:
        origin = scene_origin(elements)
        for size in dict.fromkeys(sizes):
            phase_started = perf_counter()
            populate_voxel_cache(elements, size, origin, args.fill, voxel_cache)
            occupancy_by_size[str(size)] = perf_counter() - phase_started

    phase_started = perf_counter()
    result = build_voxel_json(
        elements,
        sizes=sizes,
        source={"usd": source_name, "generator": f"ifc2usd {__version__}"},
        up_axis=up_axis,
        fill=args.fill,
        cache=voxel_cache,
    )
    json_build_seconds = perf_counter() - phase_started
    json_path = output_base.with_suffix(".json")
    phase_started = perf_counter()
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    json_write_seconds = perf_counter() - phase_started
    logger.info("Wrote voxel JSON: %s", json_path)

    usda_path = output_base.with_suffix(".usda")
    reference_asset_path = os.path.relpath(reference_path, start=usda_path.parent)
    phase_started = perf_counter()
    build_voxel_stage(
        elements,
        sizes=sizes,
        reference_asset_path=reference_asset_path,
        output_path=str(usda_path),
        up_axis=up_axis,
        fill=args.fill,
        cache=voxel_cache,
    )
    point_instancer_build_seconds = perf_counter() - phase_started
    logger.info("Wrote voxel PointInstancer layer: %s", usda_path)

    if args.profile is not None:
        profile = {
            "version": 1,
            "totalSeconds": perf_counter() - total_started,
            "phases": {
                "usdOpenSeconds": usd_open_seconds,
                "elementsFromStageSeconds": elements_from_stage_seconds,
                "occupancyBySizeSeconds": occupancy_by_size,
                "jsonBuildSeconds": json_build_seconds,
                "jsonWriteSeconds": json_write_seconds,
                "pointInstancerBuildSeconds": point_instancer_build_seconds,
            },
        }
        args.profile.parent.mkdir(parents=True, exist_ok=True)
        args.profile.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
        logger.info("Wrote voxel profile: %s", args.profile)
    return 0


def _default_space_voxel_output(input_path: Path) -> Path:
    return Path("output") / f"{input_path.stem}_space_voxels.json"


def _add_space_voxelize_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("input_path", type=Path, help="Path to the source .ifc file (for IfcSpace geometry)")
    parser.add_argument(
        "--reference", type=Path, required=True,
        help=(
            "Path to the converted .usd/.usda/.usdc for this IFC (used only to derive the shared "
            "voxel origin/up-axis that voxels.json already uses; never modified)"
        ),
    )
    parser.add_argument(
        "--size", type=float, action="append", dest="sizes",
        help="Voxel size in meters (repeatable for multiple LODs; default: 0.5)",
    )
    parser.add_argument(
        "-o", "--output", type=Path, default=None,
        help="Output JSON path (default: output/<name>_space_voxels.json)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")


def _run_space_voxelize(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    _configure_logging(args.verbose)
    if not args.input_path.is_file():
        parser.error(f"IFC file not found: {args.input_path}")
    if not args.reference.is_file():
        parser.error(f"reference USD file not found: {args.reference}")

    sizes = args.sizes or [0.5]

    stage = Usd.Stage.Open(str(args.reference))
    reference_elements = elements_from_stage(stage)
    if not reference_elements:
        parser.error(f"no voxelizable elements found in reference USD: {args.reference}")
    # E9-5: 空間ボクセルは正本のvoxels.jsonと同じシーン共有originを使う
    # （digital-twin-spec.md §5.4）。空間だけから独立に原点を求めると、
    # ビューワー上で建物本体と位置がずれてしまう。
    origin = scene_origin(reference_elements)
    up_axis = str(UsdGeom.GetStageUpAxis(stage))

    ifc_file = ifcopenshell.open(str(args.input_path))
    settings = create_settings()
    spaces = [
        VoxelElement(guid=guid, cls="IfcSpace", name=name, color=(0.6, 0.6, 0.6), vertices=verts, indices=indices)
        for guid, name, verts, indices in get_space_geometry(settings, ifc_file, y_up=(up_axis == "Y"))
    ]
    if not spaces:
        parser.error(f"no IfcSpace geometry found in: {args.input_path}")

    try:
        result = build_space_voxel_json(
            spaces,
            sizes=sizes,
            origin=origin,
            source={
                "ifc": args.input_path.name,
                "reference": args.reference.name,
                "generator": f"ifc2usd {__version__}",
            },
            up_axis=up_axis,
        )
    except ValueError as exc:
        # voxelize_mesh は各空間のAABB最小点がoriginを下回ると生のValueErrorを
        # 送出する（例: 空間ジオメトリが--referenceの通常要素の範囲より外側に
        # はみ出す非典型的なモデル）。CLIとしては分かりやすいエラーで終了させる。
        parser.error(f"failed to voxelize space geometry: {exc}")

    output_path = args.output or _default_space_voxel_output(args.input_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Wrote space voxels: %s", output_path)
    return 0


def _default_gltf_output(input_path: Path) -> Path:
    return Path("output") / f"{input_path.stem}.glb"


def _add_export_gltf_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("usd_path", type=Path, help="Path to a converted .usda/.usd/.usdc file")
    parser.add_argument(
        "-o", "--output", type=Path, default=None,
        help="Output .glb path (default: output/<name>.glb)",
    )
    parser.add_argument(
        "--no-spaces", action="store_true",
        help="Leave out IfcSpace geometry (present only if the USD was converted with --include-spaces)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")


def _run_export_gltf(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    _configure_logging(args.verbose)
    if not args.usd_path.is_file():
        parser.error(f"USD file not found: {args.usd_path}")

    stage = Usd.Stage.Open(str(args.usd_path))
    output_path = args.output or _default_gltf_output(args.usd_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    export_gltf(stage, str(output_path), include_spaces=not args.no_spaces)
    logger.info("Wrote GLB: %s", output_path)
    return 0


def _add_benchmark_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("ifc_path", type=Path, help="Path to the input .ifc file")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("output") / "report",
        help="Report directory (default: output/report)",
    )
    parser.add_argument(
        "--size",
        type=float,
        action="append",
        dest="sizes",
        help="Voxel size in meters (repeatable; default: 0.5)",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Previous metrics.json used to calculate comparison deltas",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")


def _run_benchmark(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    _configure_logging(args.verbose)
    if not args.ifc_path.is_file():
        parser.error(f"IFC file not found: {args.ifc_path}")
    if args.baseline is not None and not args.baseline.is_file():
        parser.error(f"baseline metrics file not found: {args.baseline}")
    sizes = tuple(args.sizes or [0.5])
    if any(size <= 0 for size in sizes):
        parser.error("voxel sizes must be positive")

    try:
        run_benchmark(
            args.ifc_path,
            args.output,
            voxel_sizes=sizes,
            baseline_path=args.baseline,
        )
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        parser.error(f"benchmark failed: {exc}")
    logger.info("Wrote performance report: %s", args.output)
    return 0


def _add_serve_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("usd_path", type=Path, help="Path to a converted .usda/.usd/.usdc file")
    parser.add_argument("--port", type=int, default=8000, help="Port to listen on (default: 8000)")
    parser.add_argument(
        "--no-open", action="store_true", help="Do not open a browser automatically"
    )
    parser.add_argument(
        "--sdf-slices", action="store_true",
        help="Also compute per-element narrow-band SDF horizontal slices (E5-3) for viewer overlay",
    )
    parser.add_argument(
        "--twin", type=Path, default=None,
        help=(
            "Path to a twin-config.json (Building OS connection + metrics + mapping.json "
            "path) to enable live digital-twin mode (E9-3)"
        ),
    )
    parser.add_argument(
        "--space-voxels", type=Path, default=None,
        help=(
            "Path to a space voxels JSON produced by 'ifc2usd space-voxelize' to enable the "
            "space/voxel heatmap (E9-5); only useful together with --twin"
        ),
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")


def _run_serve(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    _configure_logging(args.verbose)
    if not args.usd_path.is_file():
        parser.error(f"USD file not found: {args.usd_path}")

    space_voxels_json = None
    if args.space_voxels:
        if not args.space_voxels.is_file():
            parser.error(f"space voxels file not found: {args.space_voxels}")
        try:
            space_voxels_json = json.loads(args.space_voxels.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            parser.error(f"invalid space voxels file {args.space_voxels}: {exc}")
        if not isinstance(space_voxels_json.get("lods"), list) or "origin" not in space_voxels_json:
            parser.error(
                f"invalid space voxels file {args.space_voxels}: missing/malformed 'lods' or 'origin' "
                "(expected the JSON produced by 'ifc2usd space-voxelize')"
            )

    twin_json = None
    twin_proxy = None
    if args.twin:
        if not args.twin.is_file():
            parser.error(f"twin config file not found: {args.twin}")
        try:
            twin_config = load_twin_config(args.twin)
        except (json.JSONDecodeError, KeyError, FileNotFoundError, MappingValidationError) as exc:
            parser.error(f"invalid twin config {args.twin}: {exc}")
        twin_json = build_twin_json(
            twin_config["metrics"],
            twin_config["bindings"],
            poll_interval_seconds=twin_config["poll_interval_seconds"],
            stale_threshold_seconds=twin_config["stale_threshold_seconds"],
        )
        client = TwinClient(twin_config["base_url"], token=twin_config["token"])
        twin_proxy = TwinProxy(
            client, twin_config["bindings"], ttl_seconds=twin_config["poll_interval_seconds"]
        )

    with tempfile.TemporaryDirectory(prefix="ifc2usd_serve_") as tmpdir:
        workdir = Path(tmpdir)
        build_serve_directory(
            args.usd_path,
            workdir,
            sdf_slices=args.sdf_slices,
            twin=twin_json,
            space_voxels=space_voxels_json,
        )

        try:
            server = make_server(workdir, port=args.port, twin_proxy=twin_proxy)
        except OSError as exc:
            parser.error(f"could not listen on port {args.port}: {exc}")

        host, port = server.server_address[:2]
        url = f"http://{host}:{port}/"
        logger.info("Serving %s at %s (Ctrl+C to stop)", args.usd_path, url)

        if not args.no_open:
            webbrowser.open(url)

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            logger.info("Stopping server")
        finally:
            server.server_close()

    return 0


# サブコマンド名 -> (引数登録関数, 実行関数, help文字列)。
# _build_parser と _normalize_argv の両方がここを唯一の正本として参照するため、
# 新しいサブコマンド（voxelize/export-gltf/serve）を追加する際はここに1エントリ
# 加えるだけでよく、登録漏れによる `args._run` の AttributeError や
# `_normalize_argv` の判定漏れが構造的に起きない。
_COMMANDS: dict[str, tuple] = {
    "convert": (
        _add_convert_arguments,
        _run_convert,
        "Convert an IFC model into a structured OpenUSD stage (default command).",
    ),
    "voxelize": (
        _add_voxelize_arguments,
        _run_voxelize,
        "Voxelize a converted USD stage (or IFC file) into occupancy voxel JSON.",
    ),
    "export-gltf": (
        _add_export_gltf_arguments,
        _run_export_gltf,
        "Export a converted USD stage to a glTF (GLB) file.",
    ),
    "space-voxelize": (
        _add_space_voxelize_arguments,
        _run_space_voxelize,
        "Voxelize IfcSpace geometry (E9-5 space/voxel heatmap prerequisite) into occupancy voxel JSON.",
    ),
    "benchmark": (
        _add_benchmark_arguments,
        _run_benchmark,
        "Measure cold conversion, artifacts, and viewer performance into a versioned report.",
    ),
    "serve": (
        _add_serve_arguments,
        _run_serve,
        "Serve a converted USD stage as a local web viewer.",
    ),
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ifc2usd", description="Convert an IFC model into a structured OpenUSD stage."
    )
    subparsers = parser.add_subparsers(dest="command")

    for name, (add_arguments, run, help_text) in _COMMANDS.items():
        subparser = subparsers.add_parser(name, help=help_text)
        add_arguments(subparser)
        subparser.set_defaults(_run=run, _parser=subparser)

    return parser


def _normalize_argv(argv: list[str]) -> list[str]:
    """サブコマンド省略時（旧来の呼び出し）に "convert" を補う。

    既知の制限: 先頭引数がサブコマンド名（例 "convert"）と完全に一致する場合は
    サブコマンド呼び出しとして扱う。ただし、その名前と同名のファイルが実在する
    場合（例: 拡張子なしで "convert" という名前の IFC ファイル）は、パスとして
    扱う旧来呼び出しを優先する。
    """
    if not argv:
        return argv
    first = argv[0]
    if first in ("-h", "--help"):
        return argv
    if first in _COMMANDS and not Path(first).is_file():
        return argv
    return ["convert", *argv]


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    argv = _normalize_argv(argv)

    parser = _build_parser()
    args = parser.parse_args(argv)

    if getattr(args, "command", None) is None:
        parser.error("a command is required (e.g. 'convert')")

    return args._run(args, args._parser)


if __name__ == "__main__":
    sys.exit(main())
