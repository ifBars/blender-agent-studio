"""Live Blender regressions for instance framing and shared surface evaluation."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
try:
    import bpy
except ModuleNotFoundError as error:
    if error.name != "bpy":
        raise
    bpy = None
if bpy is not None:
    from mathutils import Vector
    import render_evidence as render
    import inspect_attachments as attachments
    import motion_framing as motion


@unittest.skipIf(bpy is None, "requires Blender Python")
class ReviewRegressions(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)

    def test_excluded_source_collection_instances_use_instance_transforms(self):
        source = bpy.data.collections.new("Source")
        bpy.context.scene.collection.children.link(source)
        bpy.ops.mesh.primitive_cube_add(size=2)
        cube = bpy.context.object
        for collection in list(cube.users_collection):
            collection.objects.unlink(cube)
        source.objects.link(cube)
        bpy.context.view_layer.layer_collection.children[source.name].exclude = True
        for x in (10, 20):
            instance = bpy.data.objects.new(f"Instance{x}", None)
            instance.instance_type = "COLLECTION"
            instance.instance_collection = source
            instance.location.x = x
            bpy.context.scene.collection.objects.link(instance)
        bpy.context.view_layer.update()
        low, high = render.scene_bounds()
        self.assertAlmostEqual(low.x, 9)
        self.assertAlmostEqual(high.x, 21)
        bpy.data.objects["Instance20"].hide_render = True
        bpy.context.view_layer.update()
        low, high = render.scene_bounds()
        self.assertAlmostEqual(high.x, 11)

    def test_hidden_ancestor_does_not_expand_bounds(self):
        bpy.ops.mesh.primitive_cube_add(size=2)
        hidden = bpy.data.collections.new("Hidden")
        bpy.context.scene.collection.children.link(hidden)
        hidden.hide_render = True
        bpy.ops.mesh.primitive_cube_add(size=100)
        helper = bpy.context.object
        for collection in list(helper.users_collection):
            collection.objects.unlink(helper)
        hidden.objects.link(helper)
        bpy.context.view_layer.update()
        low, high = render.scene_bounds()
        self.assertAlmostEqual(high.x - low.x, 2)

    def test_surface_topology_is_computed_once_per_object_and_frame(self):
        bpy.ops.mesh.primitive_cube_add(size=2)
        obj = bpy.context.object
        specs = [{"id": str(i), "objectName": obj.name, "vertexIndices": [i]} for i in range(8)]
        with patch.object(attachments, "topology", wraps=attachments.topology) as signature:
            cache = {}
            bindings = [attachments.bind(spec, cache) for spec in specs]
            self.assertEqual(signature.call_count, 1)
            for frame in (1, 2):
                bpy.context.scene.frame_set(frame)
                report = attachments.sample(bindings)
                self.assertEqual([a["id"] for a in report["objects"]], ["bas:surface:" + str(i) for i in range(8)])
                for anchor, vertex in zip(report["objects"], obj.data.vertices):
                    self.assertEqual([row[3] for row in anchor["world_matrix"][:3]], list(vertex.co))
            self.assertEqual(signature.call_count, 3)
            obj.data.vertices.add(1)
            obj.data.update()
            bpy.context.view_layer.update()
            with self.assertRaisesRegex(ValueError, "topology changed"):
                attachments.sample(bindings)

    VIEWS = {"perspective": ((1.4, -1.7, 1.2), False), "front": ((0, -1, 0.05), True), "back": ((0, 1, 0.05), True)}

    def cube(self, name, size=1.0, location=(0, 0, 0), keys=()):
        bpy.ops.mesh.primitive_cube_add(size=size, location=location)
        obj = bpy.context.object
        obj.name = name
        for frame, value in keys:
            obj.location = value
            obj.keyframe_insert("location", frame=frame)
        return obj

    def review(self, frames, view, focus=()):
        samples = motion.sample_motion(frames, render.renderable_mesh_instances)
        subjects, source = motion.select_subjects(samples, frames, focus)
        camera = render.create_camera()
        scene = bpy.context.scene
        scene.render.resolution_x = scene.render.resolution_y = 256
        direction, orthographic = self.VIEWS[view]
        direction = Vector(direction)
        target, extent = motion.fit_motion(camera, direction, samples, subjects, orthographic)
        report = motion.inspect_view(camera, direction, samples, subjects, frames, extent, 256)
        return {key[0] for key in subjects}, source, target, report

    def test_motion_camera_contains_travel_that_starts_outside_the_saved_pose(self):
        self.cube("Floor", 20, (0, 0, -10.5))
        self.cube("Hopper", 1, keys=((1, (0, 0, 0)), (20, (6, 0, 0))))
        bpy.context.scene.frame_set(1)
        subjects, source, target, report = self.review([1, 10, 20], "perspective")
        self.assertEqual((subjects, source), ({"Hopper"}, "moving_meshes"))
        self.assertAlmostEqual(target.x, 3, places=4)
        self.assertEqual(report["hidden"], [])
        self.assertGreater(report["smallest_subject_pixels"], 20)

    def test_static_wall_is_reported_only_for_the_view_it_blocks(self):
        wall = self.cube("Wall", 1, (0, -3, 0))
        wall.scale = (12, 0.2, 12)
        self.cube("Hand", 1, keys=((1, (0, 0, 0)), (10, (1, 0, 0))))
        _, _, _, front = self.review([1, 10], "front")
        self.assertEqual([(entry["frame"], entry["object"], entry["hidden_by"]) for entry in front["hidden"]],
                         [(1, "Hand", "Wall"), (10, "Hand", "Wall")])
        _, _, _, back = self.review([1, 10], "back")
        self.assertEqual(back["hidden"], [])
        message, = motion.warnings_for({"front": front}, ["back"])
        self.assertIn("hidden by Wall", message)
        self.assertIn("Render animation views back instead", message)
        # Glass shows what is behind it.
        glass = render.diagnostic_material("Glass", (1, 1, 1, 1))
        shader = glass.node_tree.nodes.get("Principled BSDF")
        shader.inputs["Transmission Weight"].default_value = 1
        wall.data.materials.append(glass)
        _, _, _, front = self.review([1, 10], "front")
        self.assertEqual(front["hidden"], [])
        shader.inputs["Transmission Weight"].default_value = 0
        _, _, _, front = self.review([1, 10], "front")
        self.assertEqual(len(front["hidden"]), 2)
        # An unused glass node or a driven transmission input leaves the wall solid.
        spare = glass.node_tree.nodes.new("ShaderNodeBsdfGlass")
        _, _, _, front = self.review([1, 10], "front")
        self.assertEqual(len(front["hidden"]), 2)
        glass.node_tree.nodes.remove(spare)
        shader.inputs["Transmission Weight"].default_value = 1
        value = glass.node_tree.nodes.new("ShaderNodeValue")
        glass.node_tree.links.new(value.outputs[0], shader.inputs["Transmission Weight"])
        _, _, _, front = self.review([1, 10], "front")
        self.assertEqual(len(front["hidden"]), 2)
        self.assertIn("Use the back motion sheet", motion.warnings_for({"front": front, "back": back}, ["back"])[0])
        # Helpers that never render cannot hide anything, alone or by collection.
        helpers = bpy.data.collections.new("Helpers")
        bpy.context.scene.collection.children.link(helpers)
        for collection in list(wall.users_collection):
            collection.objects.unlink(wall)
        helpers.objects.link(wall)
        helpers.hide_render = True
        bpy.context.view_layer.update()
        _, _, _, front = self.review([1, 10], "front")
        self.assertEqual(front["hidden"], [])
        helpers.hide_render = False
        wall.hide_render = True
        bpy.context.view_layer.update()
        _, _, _, front = self.review([1, 10], "front")
        self.assertEqual(front["hidden"], [])

    def test_deformation_counts_as_motion_and_static_assets_keep_whole_framing(self):
        self.cube("Body", 1)
        self.cube("Prop", 1, (3, 0, 0))
        self.assertEqual(self.review([1, 10], "front")[:2], ({"Body", "Prop"}, "whole_asset"))
        body = bpy.data.objects["Body"]
        body.shape_key_add(name="Basis")
        key = body.shape_key_add(name="Squash")
        for point in key.data:
            point.co.z *= 0.5
        for frame, value in ((1, 0), (10, 1)):
            key.value = value
            key.keyframe_insert("value", frame=frame)
        self.assertEqual(self.review([1, 10], "front")[:2], ({"Body"}, "moving_meshes"))
        self.assertEqual(self.review([1, 10], "front", {"Prop"})[:2], ({"Prop"}, "focus_objects"))

    def test_generated_studio_floor_is_never_a_subject(self):
        cube = self.cube("Asset", 1)
        low, high = render.scene_bounds()
        render.configure_scene((low + high) / 2, 1, low.z, False)
        subjects, source, target, report = self.review([1, 20], "front")
        self.assertEqual((subjects, source), ({"Asset"}, "whole_asset"))
        self.assertGreater(report["smallest_subject_pixels"], 100)
        # The floor's size must not raise the threshold for small movements.
        for frame, x in ((1, 0), (20, 0.01)):
            cube.location.x = x
            cube.keyframe_insert("location", frame=frame)
        self.assertEqual(self.review([1, 20], "front")[:2], ({"Asset"}, "moving_meshes"))

    def test_focus_mesh_hidden_at_every_sample_is_named(self):
        self.cube("Body", 1)
        prop = self.cube("Prop", 1, (3, 0, 0))
        for frame, hidden in ((1, False), (10, True), (20, True)):
            prop.hide_render = hidden
            prop.keyframe_insert("hide_render", frame=frame)
        with self.assertRaisesRegex(ValueError, "visible at the sampled frames: Prop"):
            self.review([10, 20], "front", {"Prop"})


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
