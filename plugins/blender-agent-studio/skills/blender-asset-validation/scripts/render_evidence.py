"""Render fixed multiview evidence for a Blender asset."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

import bpy
import numpy as np
from mathutils import Vector

# Blender --python does not consistently put the script directory on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from evidence_settings import EVIDENCE_SETTINGS_VERSION, resolve_presentation, studio_settings
from inspect_asset import load_asset, script_args
from motion_framing import fit_motion, inspect_view, sample_motion, select_subjects, warnings_for


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--resolution", type=int, default=384)
    parser.add_argument("--views", default="perspective,front,back,left,right,top",
                        help="Comma-separated fixed views; use perspective,front for a quick repair preview.")
    parser.add_argument("--focus-objects", default="[]", help="JSON array of exact mesh names used only for framing; all geometry remains visible.")
    parser.add_argument("--frames", default="")
    parser.add_argument("--animation-views", default="perspective",
                        help="Fixed views for every sampled frame; benchmark motion uses perspective,left,back.")
    parser.add_argument("--material-mode", choices=("source", "vrchat-fit"), default="source")
    parser.add_argument("--hide-objects", default="")
    parser.add_argument("--hide-objects-json", default="[]", help="JSON array of names for explicitly isolated asset evidence.")
    parser.add_argument("--head-texture", default="")
    parser.add_argument("--presentation", choices=("auto", "neutral", "dark", "light"), default="auto")
    return parser.parse_args(script_args())


def renderable_objects():
    """Find directly linked render-visible objects, including collection instancers."""
    seen = set()

    def visit(layer):
        if layer.exclude or layer.collection.hide_render:
            return
        for obj in layer.collection.objects:
            if not obj.hide_render and obj.name not in seen:
                seen.add(obj.name)
                yield obj
        for child in layer.children:
            yield from visit(child)

    yield from visit(bpy.context.view_layer.layer_collection)


def renderable_mesh_instances():
    """Include evaluated meshes under visible instancers even if their source layer is excluded."""
    visible = {obj.name for obj in renderable_objects()}
    graph = bpy.context.evaluated_depsgraph_get()
    for instance in graph.object_instances:
        obj = instance.object
        owner = instance.parent if instance.is_instance else obj
        if (obj.type == "MESH" and not obj.hide_render and instance.show_self
                and owner is not None and owner.original.name in visible):
            yield obj, instance.matrix_world.copy()


def renderable_mesh_objects():
    """Yield unique original mesh sources for material and focus checks."""
    seen = set()
    for obj, _ in renderable_mesh_instances():
        if obj.name not in seen:
            seen.add(obj.name)
            yield obj.original


def scene_bounds(names: set[str] | None = None) -> tuple[Vector, Vector]:
    points: list[Vector] = []
    for obj, matrix in renderable_mesh_instances():
        if names and obj.name not in names:
            continue
        points.extend(matrix @ Vector(corner) for corner in obj.bound_box)
    if not points:
        raise RuntimeError("No renderable mesh bounds found")
    mins = Vector(tuple(min(point[axis] for point in points) for axis in range(3)))
    maxs = Vector(tuple(max(point[axis] for point in points) for axis in range(3)))
    return mins, maxs


def look_at(obj: bpy.types.Object, target: Vector) -> None:
    obj.rotation_euler = (target - obj.location).to_track_quat("-Z", "Y").to_euler()


def create_camera() -> bpy.types.Object:
    camera_data = bpy.data.cameras.new("BAS_EvidenceCamera")
    camera = bpy.data.objects.new("BAS_EvidenceCamera", camera_data)
    bpy.context.scene.collection.objects.link(camera)
    bpy.context.scene.camera = camera
    return camera


def add_area_light(
    name: str,
    location: Vector,
    target: Vector,
    energy: float,
    size: float,
) -> bpy.types.Object:
    data = bpy.data.lights.new(name=name, type="AREA")
    data.energy = energy
    data.shape = "DISK"
    data.size = size
    obj = bpy.data.objects.new(name, data)
    bpy.context.scene.collection.objects.link(obj)
    obj.location = location
    look_at(obj, target)
    return obj


def diagnostic_material(name: str, color: tuple[float, float, float, float]) -> bpy.types.Material:
    material = bpy.data.materials.new(name)
    material.diffuse_color = color
    material.use_nodes = True
    shader = material.node_tree.nodes.get("Principled BSDF")
    shader.inputs["Base Color"].default_value = color
    shader.inputs["Roughness"].default_value = 0.68
    shader.inputs["Metallic"].default_value = 0.0
    return material


def diagnostic_head_material(texture_path: Path | None) -> bpy.types.Material:
    skin = diagnostic_material("BAS_DiagnosticSkin", (0.42, 0.18, 0.14, 1.0))
    if texture_path is None:
        return skin
    if not texture_path.is_file():
        raise FileNotFoundError(texture_path)
    image = bpy.data.images.load(str(texture_path), check_existing=True)
    texture = skin.node_tree.nodes.new("ShaderNodeTexImage")
    texture.image = image
    shader = skin.node_tree.nodes.get("Principled BSDF")
    skin.node_tree.links.new(texture.outputs["Color"], shader.inputs["Base Color"])
    return skin


def apply_vrchat_fit_materials(head_texture: Path | None = None) -> None:
    skin = diagnostic_head_material(head_texture)
    hair = diagnostic_material("BAS_DiagnosticHair", (0.045, 0.075, 0.14, 1.0))
    accent = diagnostic_material("BAS_DiagnosticAccessory", (0.32, 0.12, 0.42, 1.0))
    for obj in bpy.context.scene.objects:
        if obj.type != "MESH":
            continue
        lowered = obj.name.lower()
        material = skin if lowered.startswith("head_") else accent if "horn" in lowered or "bow" in lowered else hair
        obj.data.materials.clear()
        obj.data.materials.append(material)


def subject_luminance() -> float | None:
    """Area-weighted constant base-color hint; final images still need review.

    Texture-driven colors cannot be inferred reliably from shader defaults.
    Skip them so auto does not pretend to evaluate an arbitrary shader graph.
    """
    total = weight = 0.0
    depsgraph = bpy.context.evaluated_depsgraph_get()
    for obj in renderable_mesh_objects():
        evaluated = obj.evaluated_get(depsgraph)
        mesh = evaluated.to_mesh()
        try:
            transform = evaluated.matrix_world.to_3x3()
            determinant = abs(transform.determinant())
            normal_transform = transform.inverted_safe().transposed()
            for polygon in mesh.polygons:
                index = polygon.material_index
                mat = evaluated.material_slots[index].material if index < len(evaluated.material_slots) else None
                if mat is None:
                    continue
                color = mat.diffuse_color
                if mat.use_nodes:
                    shader = next((node for node in mat.node_tree.nodes if node.type == 'BSDF_PRINCIPLED'), None)
                    if shader is None or shader.inputs['Base Color'].is_linked:
                        continue
                    color = shader.inputs['Base Color'].default_value
                # Transform the polygon area vector, including nonuniform scale.
                area = polygon.area * determinant * (normal_transform @ polygon.normal).length
                total += area * (0.2126 * color[0] + 0.7152 * color[1] + 0.0722 * color[2])
                weight += area
        finally:
            evaluated.to_mesh_clear()
    return total / weight if weight else None


def configure_scene(center: Vector, extent: float, minimum_z: float, diagnostic: bool, presentation: str = "neutral") -> None:
    scene = bpy.context.scene
    settings = studio_settings(extent, diagnostic, presentation)
    # An evidence render must not inherit the authored beauty lighting or grade.
    for obj in list(scene.objects):
        if obj.type == "LIGHT":
            bpy.data.objects.remove(obj, do_unlink=True)
    engine_items = scene.render.bl_rna.properties["engine"].enum_items
    engine_ids = {item.identifier for item in engine_items}
    if "BLENDER_EEVEE" in engine_ids:
        scene.render.engine = "BLENDER_EEVEE"
    elif "BLENDER_EEVEE_NEXT" in engine_ids:
        scene.render.engine = "BLENDER_EEVEE_NEXT"
    else:
        scene.render.engine = "BLENDER_WORKBENCH"
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"
    scene.render.film_transparent = False
    scene.render.resolution_percentage = 100
    scene.render.use_file_extension = True
    scene.render.image_settings.color_depth = "8"
    scene.render.use_compositing = False
    scene.render.use_sequencer = False
    scene.render.use_border = False
    scene.render.pixel_aspect_x = scene.render.pixel_aspect_y = 1.0
    scene.view_settings.view_transform = "AgX"
    scene.view_settings.exposure = -1.0 if diagnostic else 0.0
    scene.view_settings.gamma = 1.0
    scene.view_settings.use_curve_mapping = False
    try:
        scene.view_settings.look = "AgX - Medium High Contrast"
    except TypeError:
        pass
    if diagnostic:
        scene.view_settings.look = "AgX - Medium High Contrast"
        scene.view_settings.exposure = -1.0

    world = bpy.data.worlds.new("BAS_EvidenceWorld")
    scene.world = world
    world.use_nodes = True
    background = world.node_tree.nodes.get("Background")
    background.inputs["Color"].default_value = (0.035, 0.045, 0.06, 1.0)
    background.inputs["Strength"].default_value = 0.35

    bpy.ops.mesh.primitive_plane_add(
        size=settings["floor_size"],
        location=(center.x, center.y, minimum_z - settings["floor_offset"]),
    )
    floor = bpy.context.object
    floor.name = "BAS_EvidenceFloor"
    material = bpy.data.materials.new("BAS_EvidenceFloorMaterial")
    material.diffuse_color = settings["floor_color"]
    material.use_nodes = True
    shader = material.node_tree.nodes.get("Principled BSDF")
    shader.inputs["Base Color"].default_value = settings["floor_color"]
    shader.inputs["Roughness"].default_value = 0.82
    floor.data.materials.append(material)

    add_area_light(
        "BAS_Key",
        center + Vector((extent * 2.2, -extent * 2.4, extent * 2.8)),
        center,
        settings["light_powers"][0],
        extent * 2.0,
    )
    add_area_light(
        "BAS_Fill",
        center + Vector((-extent * 2.5, -extent * 0.6, extent * 1.4)),
        center,
        settings["light_powers"][1],
        extent * 2.4,
    )
    add_area_light(
        "BAS_Rim",
        center + Vector((extent * 0.4, extent * 2.5, extent * 2.0)),
        center,
        settings["light_powers"][2],
        extent * 1.7,
    )


def render_view(
    camera: bpy.types.Object,
    name: str,
    direction: Vector,
    target: Vector,
    extent: float,
    output_dir: Path,
    resolution: int,
    orthographic: bool,
) -> Path:
    settings = studio_settings(extent)
    distance = settings["camera_distance"]
    camera.location = target + direction.normalized() * distance
    look_at(camera, target)
    camera.data.type = "ORTHO" if orthographic else "PERSP"
    camera.data.clip_start = settings["clip_start"]
    camera.data.clip_end = settings["clip_end"]
    if orthographic:
        camera.data.ortho_scale = settings["ortho_scale"]
    else:
        camera.data.lens = 55

    scene = bpy.context.scene
    scene.render.resolution_x = resolution
    scene.render.resolution_y = resolution
    scene.render.filepath = str(output_dir / f"{name}.png")
    floor = bpy.data.objects.get("BAS_EvidenceFloor")
    previous_hidden = floor.hide_render if floor else False
    if floor and name == "bottom":
        floor.hide_render = True
    try:
        bpy.ops.render.render(write_still=True)
    finally:
        if floor:
            floor.hide_render = previous_hidden
    return Path(scene.render.filepath)


def create_contact_sheet(paths: list[Path], output_path: Path, resolution: int) -> None:
    columns = 3
    rows = math.ceil(len(paths) / columns)
    sheet = np.zeros((rows * resolution, columns * resolution, 4), dtype=np.float32)
    for index, path in enumerate(paths):
        image = bpy.data.images.load(str(path), check_existing=False)
        try:
            pixels = np.empty(len(image.pixels), dtype=np.float32)
            image.pixels.foreach_get(pixels)
            pixels = pixels.reshape((resolution, resolution, 4))
            row = rows - 1 - index // columns
            column = index % columns
            sheet[
                row * resolution : (row + 1) * resolution,
                column * resolution : (column + 1) * resolution,
                :,
            ] = pixels
        finally:
            bpy.data.images.remove(image)

    output = bpy.data.images.new(
        "BAS_ContactSheet",
        width=columns * resolution,
        height=rows * resolution,
        alpha=True,
    )
    output.pixels.foreach_set(sheet.ravel())
    output.filepath_raw = str(output_path)
    output.file_format = "PNG"
    output.save()
    bpy.data.images.remove(output)


def main() -> None:
    args = parse_args()
    input_path = Path(args.input).resolve()
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    resolution = max(128, min(int(args.resolution), 1024))
    frames = [int(value) for value in args.frames.split(",") if value.strip()]
    requested_views = [value.strip() for value in args.views.split(",") if value.strip()]
    animation_views = [value.strip() for value in args.animation_views.split(",") if value.strip()]
    legacy_views = {"perspective", "front", "back", "left", "right", "top"}
    allowed_views = legacy_views | {"bottom"}
    if not requested_views or len(set(requested_views)) != len(requested_views) or not set(requested_views) <= allowed_views:
        raise ValueError("Views must be unique fixed names: perspective,front,back,left,right,top,bottom")
    if not animation_views or len(set(animation_views)) != len(animation_views) or not set(animation_views) <= legacy_views:
        raise ValueError("Animation views must be unique fixed names: perspective,front,back,left,right,top")

    if not input_path.is_file():
        raise FileNotFoundError(input_path)
    load_asset(input_path)
    hidden_list = json.loads(args.hide_objects_json)
    if not isinstance(hidden_list, list) or not all(isinstance(name, str) and name for name in hidden_list):
        raise ValueError("hide-objects-json must be a JSON array of mesh names")
    hidden_names = {name.strip().casefold() for name in args.hide_objects.split(",") if name.strip()} | {name.casefold() for name in hidden_list}
    for obj in bpy.context.scene.objects:
        if obj.name.casefold() in hidden_names:
            obj.hide_render = True
            obj.hide_viewport = True
    diagnostic = args.material_mode == "vrchat-fit"
    if diagnostic:
        apply_vrchat_fit_materials(Path(args.head_texture).resolve() if args.head_texture else None)

    luminance = subject_luminance()
    presentation = resolve_presentation(args.presentation, luminance)
    focus_list = json.loads(args.focus_objects)
    if not isinstance(focus_list, list) or not all(isinstance(name, str) and name for name in focus_list):
        raise ValueError("focus-objects must be a JSON array of exact mesh names")
    focus_names = set(focus_list)
    visible_meshes = {obj.name for obj in renderable_mesh_objects()}
    if focus_names - visible_meshes:
        raise ValueError(f"Unknown or hidden focus meshes: {sorted(focus_names - visible_meshes)}")
    mins, maxs = scene_bounds()
    center = (mins + maxs) * 0.5
    size = maxs - mins
    extent = max(float(size.x), float(size.y), float(size.z), 1e-4)
    target = center + Vector((0.0, 0.0, float(size.z) * 0.04))
    studio_extent = extent
    configure_scene(center, extent, float(mins.z), diagnostic, presentation)
    if "bottom" in requested_views:
        add_area_light("BAS_UndersideFill", center + Vector((0, 0, -extent * 2)), center, extent * extent * 80, extent)
    if focus_names:
        focus_min, focus_max = scene_bounds(focus_names)
        target = (focus_min + focus_max) * 0.5
        extent = max(max(focus_max - focus_min), 1e-4)
    camera = create_camera()

    views = [
        ("perspective", Vector((1.4, -1.7, 1.2)), False),
        ("front", Vector((0.0, -1.0, 0.05)), True),
        ("back", Vector((0.0, 1.0, 0.05)), True),
        ("left", Vector((-1.0, 0.0, 0.05)), True),
        ("right", Vector((1.0, 0.0, 0.05)), True),
        ("top", Vector((0.0, 0.0, 1.0)), True),
        ("bottom", Vector((0.0, 0.0, -1.0)), True),
    ]
    view_by_name = {view[0]: view for view in views}
    views = [view_by_name[name] for name in requested_views]
    paths = [
        render_view(
            camera,
            name,
            direction,
            target,
            extent,
            output_dir,
            resolution,
            orthographic,
        )
        for name, direction, orthographic in views
    ]
    contact_sheet = output_dir / "contact_sheet.png"
    create_contact_sheet(paths, contact_sheet, resolution)

    animation_paths_by_view = {name: [] for name in animation_views}
    motion = None
    if frames:
        # Still views keep the saved pose's framing. Motion views must instead
        # contain the moving parts at every sample, or travel leaves the picture.
        bpy.context.scene.render.resolution_x = bpy.context.scene.render.resolution_y = resolution
        samples = sample_motion(frames, renderable_mesh_instances)
        subjects, subject_source = select_subjects(samples, frames, focus_names)
        framing, reports = {}, {}
        for name in sorted(legacy_views, key=list(view_by_name).index):
            _, direction, orthographic = view_by_name[name]
            framing[name] = fit_motion(camera, direction, samples, subjects, orthographic)
            reports[name] = inspect_view(camera, direction, samples, subjects, frames,
                                         framing[name][1], resolution)
        clear_views = [name for name, report in reports.items() if not report["hidden"]]
        rendered = {name: reports[name] for name in animation_views}
        motion = {
            "subjects": sorted({name for name, _ in subjects}),
            "subject_source": subject_source,
            "views": rendered,
            "clear_views": clear_views,
            "warnings": warnings_for(rendered, clear_views),
            "limitation": "Sampled surface points at sampled frames; visibility does not establish motion quality or timing.",
        }
        for frame in frames:
            bpy.context.scene.frame_set(frame)
            for view in animation_views:
                _, direction, orthographic = view_by_name[view]
                animation_paths_by_view[view].append(render_view(
                    camera,
                    f"frame_{frame:04d}" if view == "perspective" else f"{view}_frame_{frame:04d}",
                    direction,
                    *framing[view],
                    output_dir,
                    resolution,
                    orthographic,
                ))

    animation_sheets = {}
    for view, view_paths in animation_paths_by_view.items():
        if view_paths:
            filename = "animation_contact_sheet.png" if view == "perspective" else f"animation_{view}_contact_sheet.png"
            sheet = output_dir / filename
            create_contact_sheet(view_paths, sheet, resolution)
            animation_sheets[view] = str(sheet)
    animation_paths = animation_paths_by_view.get("perspective", [])
    animation_contact_sheet = animation_sheets.get("perspective")

    manifest: dict[str, Any] = {
        "schema_version": 2,
        "evidence_settings_version": EVIDENCE_SETTINGS_VERSION,
        "studio": studio_settings(studio_extent, diagnostic, presentation),
        "requested_presentation": args.presentation,
        "subject_luminance_hint": luminance,
        "render_engine": bpy.context.scene.render.engine,
        "view_transform": bpy.context.scene.view_settings.view_transform,
        "exposure": bpy.context.scene.view_settings.exposure,
        "input": str(input_path),
        "blender_version": bpy.app.version_string,
        "resolution": resolution,
        "requested_views": requested_views,
        "evidence_scope": "detail_preview" if focus_names else ("full_multiview" if legacy_views <= set(requested_views) else "partial_preview"),
        "focus_objects": sorted(focus_names),
        "geometry_hidden_for_focus": False,
        "underside_floor_hidden": "bottom" in requested_views,
        "material_mode": args.material_mode,
        "hidden_objects": sorted(hidden_names),
        "head_texture": str(Path(args.head_texture).resolve()) if args.head_texture else None,
        "bounds": {
            "min": [round(float(value), 6) for value in mins],
            "max": [round(float(value), 6) for value in maxs],
            "dimensions": [round(float(value), 6) for value in size],
        },
        "views": [str(path) for path in paths],
        "contact_sheet": str(contact_sheet),
        "animation_frames": [
            {"frame": frame, "path": str(path)}
            for frame, path in zip(frames if animation_paths else [], animation_paths, strict=True)
        ],
        "animation_contact_sheet": (
            str(animation_contact_sheet) if animation_contact_sheet else None
        ),
        "animation_views": {
            view: {"frames": [{"frame": frame, "path": str(path)}
                              for frame, path in zip(frames, view_paths, strict=True)],
                   "contact_sheet": animation_sheets.get(view)}
            for view, view_paths in animation_paths_by_view.items()
        },
        "motion_visibility": motion,
    }
    manifest_path = output_dir / "evidence.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"BLENDER_AGENT_STUDIO_EVIDENCE={manifest_path}")
    for warning in motion["warnings"] if motion else []:
        print(f"BLENDER_AGENT_STUDIO_WARNING={warning}")


if __name__ == "__main__":
    main()
