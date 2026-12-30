"""Frame sampled motion on what moves, and report views that hide it.

Cameras stay fixed within a view so travel remains readable. Visibility covers
sampled surface points at the sampled frames; it does not judge the motion.
"""
from __future__ import annotations

import bpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Vector

from evidence_settings import studio_settings

MIN_VISIBLE = 0.5  # A subject with less than half its points visible is reported.
MIN_SUBJECT_PIXELS = 48
FRAME_MARGIN = 0.04
STUDIO_FLOOR = "BAS_EvidenceFloor"  # Generated staging can hide a subject but is never one.


def _vertices(obj, limit):
    """Evenly spread evaluated vertices; ordering is stable while topology is."""
    vertices = obj.data.vertices
    count = min(limit, len(vertices))
    return [vertices[index * len(vertices) // count].co for index in range(count)]


def sample_motion(frames, mesh_instances, limit=64):
    """World-space surface points of every visible mesh at each sampled frame."""
    samples = {}
    for frame in frames:
        bpy.context.scene.frame_set(frame)
        seen = {}
        for obj, matrix in mesh_instances():
            index = seen[obj.name] = seen.get(obj.name, -1) + 1
            corners = [matrix @ Vector(corner) for corner in obj.bound_box]
            samples.setdefault((obj.name, index), {})[frame] = (
                [matrix @ point for point in _vertices(obj, limit)], corners)
    return samples


def select_subjects(samples, frames, focus_names=()):
    """Focus meshes when given, otherwise every mesh that moves, deforms or appears."""
    samples = {key: track for key, track in samples.items() if key[0] != STUDIO_FLOOR}
    if focus_names:
        samples = {key: track for key, track in samples.items() if key[0] in focus_names}
    if not samples:
        raise ValueError(f"No {'focus' if focus_names else 'renderable'} mesh is visible at the sampled frames"
                         + (f": {', '.join(sorted(focus_names))}" if focus_names else ""))
    if focus_names:
        return list(samples), "focus_objects"
    corners = [corner for track in samples.values() for _, box in track.values() for corner in box]
    extent = max(max(p[axis] for p in corners) - min(p[axis] for p in corners) for axis in range(3))
    tolerance = max(extent, 1e-6) * 1e-4

    def moves(track):
        if set(track) != set(frames):
            return True
        first = [*track[frames[0]][0], *track[frames[0]][1]]
        for points, box in track.values():
            current = [*points, *box]
            if len(current) != len(first) or any((a - b).length > tolerance for a, b in zip(first, current)):
                return True
        return False

    moving = [key for key, track in samples.items() if moves(track)]
    return (moving, "moving_meshes") if moving else (list(samples), "whole_asset")


def place_camera(camera, direction, target, extent, orthographic):
    settings = studio_settings(extent)
    direction = direction.normalized()
    camera.location = target + direction * settings["camera_distance"]
    camera.rotation_euler = (-direction).to_track_quat("-Z", "Y").to_euler()
    camera.data.type = "ORTHO" if orthographic else "PERSP"
    camera.data.clip_start, camera.data.clip_end = settings["clip_start"], settings["clip_end"]
    if orthographic:
        camera.data.ortho_scale = settings["ortho_scale"]
    else:
        camera.data.lens = 55
    bpy.context.view_layer.update()


def _inside(scene, camera, point, margin=0.0):
    x, y, depth = world_to_camera_view(scene, camera, point)
    return depth > 0 and margin <= x <= 1 - margin and margin <= y <= 1 - margin


def fit_motion(camera, direction, samples, subjects, orthographic):
    """Return one target and extent that contain the subjects at every sampled frame."""
    corners = [corner for key in subjects for _, box in samples[key].values() for corner in box]
    low, high = (Vector([pick(p[axis] for p in corners) for axis in range(3)]) for pick in (min, max))
    target = (low + high) * 0.5
    extent = max(max(high - low), 1e-4)
    for _ in range(24):
        place_camera(camera, direction, target, extent, orthographic)
        if all(_inside(bpy.context.scene, camera, corner, FRAME_MARGIN) for corner in corners):
            break
        extent *= 1.08
    return target, extent


def _see_through(obj, graph, face):
    """Recognize a plain glass or alpha surface; any other shader graph counts as solid."""
    evaluated = obj.evaluated_get(graph)
    index = evaluated.data.polygons[face].material_index
    material = evaluated.material_slots[index].material if index < len(evaluated.material_slots) else None
    if material is None or not material.node_tree:
        return False
    output = material.node_tree.get_output_node("ALL")
    if output is None or not output.inputs["Surface"].is_linked:
        return False
    node = output.inputs["Surface"].links[0].from_node
    if node.type == "BSDF_PRINCIPLED":
        alpha, transmission = node.inputs["Alpha"], node.inputs["Transmission Weight"]
        return ((not alpha.is_linked and alpha.default_value < 0.5)
                or (not transmission.is_linked and transmission.default_value > 0.5))
    return node.type in {"BSDF_GLASS", "BSDF_TRANSPARENT"}


def _blocker(scene, graph, camera, direction, point, solid_names, epsilon):
    """Name the first solid static mesh between a surface point and the camera, if any."""
    ray = direction.normalized() if camera.data.type == "ORTHO" else (camera.location - point).normalized()
    distance = (camera.location - point).dot(ray)
    origin = point + ray * epsilon
    for _ in range(32):
        remaining = distance - (origin - point).dot(ray)
        if remaining <= 0:
            return None
        hit, location, _, face, obj, _ = scene.ray_cast(graph, origin, ray, distance=remaining)
        if not hit:
            return None
        if obj.name in solid_names and not _see_through(obj, graph, face):
            return obj.name
        origin = location + ray * epsilon
    return None


def inspect_view(camera, direction, samples, subjects, frames, extent, resolution):
    """List subjects that the fitted view crops or that static geometry hides."""
    scene = bpy.context.scene
    names = {key[0] for key in subjects}
    budget = max(4, min(64, 20_000 // max(1, len(subjects) * len(frames))))
    hidden, smallest = [], None
    for frame in frames:
        scene.frame_set(frame)
        graph = bpy.context.evaluated_depsgraph_get()
        # Rays also hit helpers that never render, so only sampled meshes can block.
        # Subjects hide parts of themselves in any view and don't count either.
        solid = {key[0] for key, track in samples.items() if frame in track} - names
        projected = []
        for key in subjects:
            if frame not in samples[key]:
                continue
            points, corners = samples[key][frame]
            projected += [world_to_camera_view(scene, camera, corner) for corner in corners]
            points = points[::max(1, len(points) // budget)]
            visible, blockers = 0, {}
            for point in points:
                if not _inside(scene, camera, point):
                    blockers["outside the frame"] = blockers.get("outside the frame", 0) + 1
                    continue
                blocker = _blocker(scene, graph, camera, direction, point, solid, extent * 1e-4)
                if blocker is None:
                    visible += 1
                else:
                    blockers[blocker] = blockers.get(blocker, 0) + 1
            if points and visible / len(points) < MIN_VISIBLE:
                hidden.append({"frame": frame, "object": key[0],
                               "visible_fraction": round(visible / len(points), 3),
                               "hidden_by": max(blockers, key=blockers.get)})
        if projected:
            size = max(max(p[axis] for p in projected) - min(p[axis] for p in projected) for axis in (0, 1))
            smallest = size if smallest is None else min(smallest, size)
    return {"hidden": hidden, "smallest_subject_pixels": round((smallest or 0) * resolution)}


def warnings_for(rendered, clear_views):
    """Actionable text for rendered views that do not show the motion."""
    messages = []
    for name, report in rendered.items():
        if report["hidden"]:
            objects = sorted({entry["object"] for entry in report["hidden"]})
            frames = sorted({entry["frame"] for entry in report["hidden"]})
            causes = sorted({entry["hidden_by"] for entry in report["hidden"]})
            shown = ", ".join(objects[:6]) + (f" and {len(objects) - 6} more" if len(objects) > 6 else "")
            shown_in = [view for view in clear_views if view in rendered]
            advice = (f"Use the {', '.join(shown_in)} motion sheet instead." if shown_in
                      else f"Render animation views {', '.join(clear_views)} instead." if clear_views
                      else "No fixed view shows every moving mesh; add focus objects, hide the blocker in a copy or use an authored camera.")
            messages.append(f"The {name} motion view hides {shown} at frames "
                            f"{', '.join(map(str, frames))} (hidden by {', '.join(causes)}). {advice}")
        if report["smallest_subject_pixels"] < MIN_SUBJECT_PIXELS:
            messages.append(f"The {name} motion view shows the subject only {report['smallest_subject_pixels']} pixels wide "
                            "at its smallest; sample a shorter frame range, set focus objects or raise the resolution.")
    return messages
