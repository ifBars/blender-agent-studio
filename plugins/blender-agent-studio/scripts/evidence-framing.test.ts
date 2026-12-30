import { expect, test } from "bun:test";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { Client } from "@modelcontextprotocol/client";
import { StdioClientTransport } from "@modelcontextprotocol/client/stdio";
import { runBlender } from "./blender-process.ts";

const blender = process.env.BLENDER_EXECUTABLE ?? Bun.which("blender");
test.skipIf(!blender)("focused underside evidence preserves the source and reports its limited scope", async () => {
  const root = resolve(import.meta.dir, "..");
  const temporary = await mkdtemp(join(tmpdir(), "bas-focus-test-"));
  const client = new Client({ name: "focus-test", version: "1" });
  try {
    const script = join(temporary, "fixture.py");
    const asset = join(temporary, "asset.blend");
    await writeFile(script, `import bpy,sys\nbpy.ops.wm.read_factory_settings(use_empty=True)\nbpy.ops.mesh.primitive_cube_add(size=1)\nbpy.context.object.name='Joint'\nbpy.ops.mesh.primitive_cube_add(size=0.2,location=(0.6,0,0))\nbpy.context.object.name='Neighbor'\nbpy.ops.wm.save_as_mainfile(filepath=sys.argv[-1])\n`);
    expect((await runBlender({ blenderPath: blender!, scriptPath: script, scriptArgs: [asset] })).exitCode).toBe(0);
    const before = await readFile(asset);
    await client.connect(new StdioClientTransport({ command: "bun", args: [join(root, "mcp/server.ts")], cwd: root, stderr: "pipe" }));
    const outputDir = join(temporary, "evidence");
    const result = await client.callTool({ name: "blender_render_evidence", arguments: {
      assetPath: asset, outputDir, blenderPath: blender, views: ["bottom", "front"], focusObjects: ["Joint"], resolution: 128, presentation: "neutral", timeoutMs: 120_000,
    } });
    expect(result.isError, JSON.stringify(result.content).slice(0, 1200)).not.toBe(true);
    const manifest = JSON.parse(await readFile(join(outputDir, "evidence.json"), "utf8"));
    expect(manifest.evidence_scope).toBe("detail_preview");
    expect(manifest.focus_objects).toEqual(["Joint"]);
    expect(manifest.geometry_hidden_for_focus).toBe(false);
    expect(manifest.underside_floor_hidden).toBe(true);
    expect(await readFile(asset)).toEqual(before);
    const invalid = await client.callTool({ name: "blender_render_evidence", arguments: {
      assetPath: asset, outputDir: join(temporary, "invalid"), blenderPath: blender,
      focusObjects: ["Missing"], resolution: 128,
    } });
    expect(invalid.isError).toBe(true);
  } finally { await client.close(); await rm(temporary, { recursive: true, force: true }); }
}, 180_000);

test.skipIf(!blender)("motion sheets follow travel, return inline and warn about a blocked view", async () => {
  const root = resolve(import.meta.dir, "..");
  const temporary = await mkdtemp(join(tmpdir(), "bas-motion-view-"));
  const client = new Client({ name: "motion-view-test", version: "1" });
  try {
    const script = join(temporary, "fixture.py");
    const asset = join(temporary, "asset.blend");
    await writeFile(script, `import bpy,sys
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.mesh.primitive_cube_add(size=1)
hopper=bpy.context.object
hopper.name='Hopper'
for frame,x in ((1,0),(20,6)):
    hopper.location.x=x
    hopper.keyframe_insert('location',frame=frame)
bpy.ops.mesh.primitive_cube_add(size=1,location=(3,-3,0))
wall=bpy.context.object
wall.name='Wall'
wall.scale=(12,0.1,4)
bpy.context.scene.frame_set(1)
bpy.ops.wm.save_as_mainfile(filepath=sys.argv[-1])
`);
    expect((await runBlender({ blenderPath: blender!, scriptPath: script, scriptArgs: [asset] })).exitCode).toBe(0);
    const before = await readFile(asset);
    await client.connect(new StdioClientTransport({ command: "bun", args: [join(root, "mcp/server.ts")], cwd: root, stderr: "pipe" }));
    const outputDir = join(temporary, "evidence");
    const result = await client.callTool({ name: "blender_render_evidence", arguments: {
      assetPath: asset, outputDir, blenderPath: blender, views: ["top"], resolution: 128, presentation: "neutral",
      animationFrames: [1, 20], animationViews: ["front"], timeoutMs: 150_000,
    } }, { timeout: 170_000 });
    expect(result.isError, JSON.stringify(result.content).slice(0, 1200)).not.toBe(true);
    const { manifest, warnings } = result.structuredContent as any;
    expect(manifest.motion_visibility.subjects).toEqual(["Hopper"]);
    expect(manifest.motion_visibility.views.front.hidden.map((entry: any) => [entry.frame, entry.hidden_by])).toEqual([[1, "Wall"], [20, "Wall"]]);
    expect(manifest.motion_visibility.clear_views).toContain("back");
    expect(warnings).toHaveLength(2);
    expect(warnings[0]).toContain("hidden by Wall");
    expect(warnings[1]).toContain("sample a shorter frame range");
    // The still sheet and the requested motion sheet reach the model directly.
    expect((result.content as any[]).filter(item => item.type === "image")).toHaveLength(2);
    expect(await readFile(asset)).toEqual(before);
  } finally { await client.close(); await rm(temporary, { recursive: true, force: true }); }
}, 180_000);
