"""Multi-version headless Blender script templates & AST deadlock guard (MIT).

Generates isolated `-b --factory-startup --python <script>` Python templates tailored to
Blender 3.6 LTS, 4.0, and 4.1+ APIs while enforcing:
- Zero `bpy.app.timers`, `modal_handler_add`, or blocking `input()` calls (headless deadlock ban)
- Per-game version disallow lists (e.g. WWMI bans Blender 4.2.x)
- Per-game coordinate system & vertex-group / vertex-color contracts (EFMI X-mirror, WWMI 8-VG, GIMI A / ZZMI R)
- Strict dry-run staging under `.modfix/sessions/<sid>/staged_scripts/` (never writes into user mod_root)
"""

from __future__ import annotations

import ast
import re
from typing import Any

SUPPORTED_BLENDER_OPERATIONS: tuple[str, ...] = (
    "reexport_validate",
    "normalize_weights",
    "fix_vertex_color_outline",
    "transfer_uv_and_normals",
    "mirror_x_unity_efmi",
)

_DEFAULT_RECOMMENDED_VERSIONS: dict[str, list[str]] = {
    "gimi": ["3.6.12", "4.1.1", "4.3.2"],
    "srmi": ["3.6.12", "4.1.1", "4.3.2"],
    "zzmi": ["3.6.12", "4.1.1", "4.3.2"],
    "wwmi": ["3.6.12", "4.1.1", "4.3.2"],
    "efmi": ["4.1.1", "4.3.2", "3.6.12"],
    "generic": ["4.1.1", "3.6.12", "4.3.2"],
}

_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


def parse_blender_version(version_str: str | None) -> tuple[int, int, int] | None:
    if not version_str:
        return None
    m = _VERSION_RE.search(version_str)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)


def classify_api_tier(version_str: str | None) -> str:
    parsed = parse_blender_version(version_str)
    if parsed is None:
        return "blender_4_1_plus"
    major, minor, _ = parsed
    if major < 4:
        return "blender_3_6"
    if major == 4 and minor == 0:
        return "blender_4_0"
    return "blender_4_1_plus"


def _dotted_attr_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    cur: ast.AST | None = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def verify_headless_script_safety(source: str) -> tuple[bool, list[str]]:
    """AST-verify that a generated Blender script compiles and avoids headless-mode deadlocks."""
    issues: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return False, [f"SyntaxError: {exc}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            dotted = _dotted_attr_name(node)
            if dotted:
                if dotted == "bpy.app.timers" or dotted.startswith("bpy.app.timers."):
                    issues.append("Forbidden headless deadlock API: bpy.app.timers")
                elif dotted.endswith(".modal_handler_add"):
                    issues.append(f"Forbidden interactive modal API in headless mode: {dotted}")
                elif dotted == "bpy.ops.wm.splash":
                    issues.append("Forbidden UI splash operator in headless mode")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "input":
            issues.append("Forbidden blocking input() call in headless script")

    return len(issues) == 0, sorted(set(issues))


def build_blender_profile(
    game_id: str,
    game_rules: dict[str, Any],
    blender_version: str | None = None,
    max_influences_override: int | None = None,
) -> dict[str, Any]:
    gid = game_id.lower()
    arch = game_rules.get("architecture_constraints", {})
    bin_c = game_rules.get("binary_contracts", {})

    disallowed = [str(v) for v in arch.get("blender_disallowed_versions", [])]
    recommended = [
        v
        for v in _DEFAULT_RECOMMENDED_VERSIONS.get(gid, _DEFAULT_RECOMMENDED_VERSIONS["generic"])
        if not any(v.startswith(bad) for bad in disallowed)
    ]
    effective_version = blender_version or (recommended[0] if recommended else "4.1.1")
    api_tier = classify_api_tier(effective_version)

    supports_8vg = bool(arch.get("supports_8vg_blend_remap", False))
    max_influences = max_influences_override or (8 if supports_8vg else 4)
    max_bones = int(arch.get("max_bone_palette_no_truncation", 256))
    outline_channel = str(game_rules.get("vertex_color_outline_channel", "A")).upper()
    outline_range = game_rules.get("vertex_color_outline_range", [80, 130])
    coord_sys = str(bin_c.get("coordinate_system", "standard_dx_right_handed"))

    blocked = bool(
        blender_version and any(blender_version.strip().startswith(bad) for bad in disallowed)
    )
    return {
        "game_id": gid,
        "requested_version": blender_version,
        "target_version": effective_version,
        "api_tier": api_tier,
        "disallowed_versions": disallowed,
        "recommended_versions": recommended,
        "blocked": blocked,
        "max_influences": max_influences,
        "max_bone_palette": max_bones,
        "outline_channel": outline_channel,
        "outline_range": outline_range,
        "coordinate_system": coord_sys,
    }


def _common_header(operation: str, profile: dict[str, Any]) -> str:
    return f'''"""Auto-generated modfix-mcp headless Blender script ({operation}).
Target game: {profile["game_id"]} | Blender API tier: {profile["api_tier"]} ({profile["target_version"]})
Safety: Headless -b safe (no timer hooks, no modal operators, no interactive prompts).
"""

import json
import pathlib
import sys
import bpy

GAME_ID = {profile["game_id"]!r}
API_TIER = {profile["api_tier"]!r}
MAX_INFLUENCES = {int(profile["max_influences"])}
MAX_BONE_PALETTE = {int(profile["max_bone_palette"])}


def parse_cli_args():
    argv = sys.argv
    extra = argv[argv.index("--") + 1 :] if "--" in argv else []
    opts = {{}}
    i = 0
    while i < len(extra):
        if extra[i].startswith("--") and i + 1 < len(extra):
            opts[extra[i][2:]] = extra[i + 1]
            i += 2
        else:
            i += 1
    return opts


def load_input_scene(input_path):
    p = pathlib.Path(input_path)
    ext = p.suffix.lower()
    if ext == ".blend":
        bpy.ops.wm.open_mainfile(filepath=str(p))
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=str(p))
    elif ext in (".gltf", ".glb"):
        bpy.ops.import_scene.gltf(filepath=str(p))
    else:
        raise ValueError(f"Unsupported input mesh format: {{ext}}")


def write_report(report_path, payload):
    if not report_path:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    rp = pathlib.Path(report_path)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
'''


def render_headless_script(
    operation: str,
    profile: dict[str, Any],
    *,
    outline_value: int | None = None,
) -> str:
    """Render a version-adapted headless Blender script for the requested mesh operation."""
    if operation not in SUPPORTED_BLENDER_OPERATIONS:
        raise ValueError(
            f"Unsupported Blender operation '{operation}'. "
            f"Expected one of: {list(SUPPORTED_BLENDER_OPERATIONS)}"
        )

    header = _common_header(operation, profile)
    api_tier = profile["api_tier"]

    if operation == "reexport_validate":
        body = '''
def main():
    opts = parse_cli_args()
    if opts.get("input"):
        load_input_scene(opts["input"])
    meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
    summary = []
    issues = []
    for obj in meshes:
        me = obj.data
        vg_count = len(obj.vertex_groups)
        max_infl = max((len(v.groups) for v in me.vertices), default=0)
        color_layers = (
            [a.name for a in me.color_attributes]
            if hasattr(me, "color_attributes")
            else [v.name for v in getattr(me, "vertex_colors", [])]
        )
        uv_layers = [u.name for u in me.uv_layers]
        if vg_count > MAX_BONE_PALETTE:
            issues.append(f"{obj.name}: vertex groups ({vg_count}) exceed palette limit {MAX_BONE_PALETTE}")
        if max_infl > MAX_INFLUENCES:
            issues.append(f"{obj.name}: max influences ({max_infl}) exceed {MAX_INFLUENCES}")
        if not uv_layers:
            issues.append(f"{obj.name}: missing UV map")
        summary.append({
            "name": obj.name,
            "vertices": len(me.vertices),
            "polygons": len(me.polygons),
            "vertex_groups": vg_count,
            "max_influences": max_infl,
            "uv_layers": uv_layers,
            "color_layers": color_layers,
        })
    report = {
        "operation": "reexport_validate",
        "blender_version": ".".join(str(x) for x in bpy.app.version),
        "game_id": GAME_ID,
        "mesh_count": len(meshes),
        "meshes": summary,
        "issues": issues,
        "ok": len(issues) == 0,
    }
    write_report(opts.get("report"), report)
    sys.exit(0 if report["ok"] else 2)


if __name__ == "__main__":
    main()
'''
    elif operation == "normalize_weights":
        body = '''
def main():
    opts = parse_cli_args()
    if opts.get("input"):
        load_input_scene(opts["input"])
    processed = []
    palette_warnings = []
    for obj in bpy.context.scene.objects:
        if obj.type != "MESH":
            continue
        me = obj.data
        if len(obj.vertex_groups) > MAX_BONE_PALETTE:
            palette_warnings.append(
                f"{obj.name}: {len(obj.vertex_groups)} groups exceed {MAX_BONE_PALETTE}"
            )
        clamped_verts = 0
        for v in me.vertices:
            pairs = sorted(((g.group, g.weight) for g in v.groups if g.weight > 0.0), key=lambda x: x[1], reverse=True)
            if len(pairs) > MAX_INFLUENCES:
                for grp_idx, _ in pairs[MAX_INFLUENCES:]:
                    obj.vertex_groups[grp_idx].remove([v.index])
                pairs = pairs[:MAX_INFLUENCES]
                clamped_verts += 1
            total = sum(w for _, w in pairs)
            if total > 1e-6:
                for grp_idx, w in pairs:
                    obj.vertex_groups[grp_idx].add([v.index], w / total, "REPLACE")
        processed.append({"name": obj.name, "clamped_vertices": clamped_verts})
    if opts.get("output"):
        out_p = pathlib.Path(opts["output"])
        out_p.parent.mkdir(parents=True, exist_ok=True)
        bpy.ops.wm.save_as_mainfile(filepath=str(out_p))
    write_report(
        opts.get("report"),
        {
            "operation": "normalize_weights",
            "game_id": GAME_ID,
            "max_influences": MAX_INFLUENCES,
            "max_bone_palette": MAX_BONE_PALETTE,
            "processed": processed,
            "palette_warnings": palette_warnings,
            "ok": len(palette_warnings) == 0,
        },
    )
    sys.exit(0)


if __name__ == "__main__":
    main()
'''
    elif operation == "fix_vertex_color_outline":
        ch = profile["outline_channel"]
        default_val = 100
        if isinstance(profile.get("outline_range"), list) and len(profile["outline_range"]) == 2:
            default_val = int((profile["outline_range"][0] + profile["outline_range"][1]) // 2)
        val_u8 = default_val if outline_value is None else max(0, min(255, int(outline_value)))
        body = f'''
OUTLINE_CHANNEL = "{ch}"
OUTLINE_VALUE_U8 = {val_u8}
CHANNEL_INDEX = {{"R": 0, "G": 1, "B": 2, "A": 3}}[OUTLINE_CHANNEL]


def ensure_color_layer(me):
    if hasattr(me, "color_attributes"):
        if not me.color_attributes:
            me.color_attributes.new(name="COLOR", type="BYTE_COLOR", domain="CORNER")
        return me.color_attributes.active_color or me.color_attributes[0]
    if not me.vertex_colors:
        me.vertex_colors.new(name="COLOR")
    return me.vertex_colors.active


def main():
    opts = parse_cli_args()
    if opts.get("input"):
        load_input_scene(opts["input"])
    target_f = OUTLINE_VALUE_U8 / 255.0
    updated = []
    for obj in bpy.context.scene.objects:
        if obj.type != "MESH":
            continue
        layer = ensure_color_layer(obj.data)
        for item in layer.data:
            c = list(item.color)
            c[CHANNEL_INDEX] = target_f
            item.color = c
        updated.append({{"name": obj.name, "elements": len(layer.data)}})
    if opts.get("output"):
        out_p = pathlib.Path(opts["output"])
        out_p.parent.mkdir(parents=True, exist_ok=True)
        bpy.ops.wm.save_as_mainfile(filepath=str(out_p))
    write_report(
        opts.get("report"),
        {{
            "operation": "fix_vertex_color_outline",
            "game_id": GAME_ID,
            "channel": OUTLINE_CHANNEL,
            "value_u8": OUTLINE_VALUE_U8,
            "updated": updated,
            "ok": True,
        }},
    )
    sys.exit(0)


if __name__ == "__main__":
    main()
'''
    elif operation == "transfer_uv_and_normals":
        if api_tier in ("blender_3_6", "blender_4_0"):
            normals_helper = '''
def apply_split_normals(mesh_data, loop_normals):
    mesh_data.use_auto_smooth = True
    mesh_data.calc_normals_split()
    mesh_data.normals_split_custom_set(loop_normals)
'''
        else:
            normals_helper = '''
def apply_split_normals(mesh_data, loop_normals):
    # Blender 4.1+ applies custom split normals directly without legacy smooth flags
    mesh_data.normals_split_custom_set(loop_normals)
'''
        body = (
            normals_helper
            + '''

def main():
    opts = parse_cli_args()
    if opts.get("input"):
        load_input_scene(opts["input"])
    src_name = opts.get("source_mesh")
    dst_name = opts.get("target_mesh")
    meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
    src_obj = bpy.data.objects.get(src_name) if src_name else (meshes[0] if len(meshes) >= 2 else None)
    dst_obj = bpy.data.objects.get(dst_name) if dst_name else (meshes[1] if len(meshes) >= 2 else None)
    if src_obj is None or dst_obj is None:
        write_report(opts.get("report"), {"operation": "transfer_uv_and_normals", "ok": False, "error": "Need source and target mesh"})
        sys.exit(2)
    mod = dst_obj.modifiers.new(name="ModfixDataTransfer", type="DATA_TRANSFER")
    mod.object = src_obj
    mod.use_loop_data = True
    mod.data_types_loops = {"CUSTOM_NORMAL", "UV"}
    mod.loop_mapping = "POLYINTERP_NEAREST"
    bpy.context.view_layer.objects.active = dst_obj
    bpy.ops.object.modifier_apply(modifier=mod.name)
    loop_normals = [tuple(l.normal) for l in dst_obj.data.loops]
    apply_split_normals(dst_obj.data, loop_normals)
    if opts.get("output"):
        out_p = pathlib.Path(opts["output"])
        out_p.parent.mkdir(parents=True, exist_ok=True)
        bpy.ops.wm.save_as_mainfile(filepath=str(out_p))
    write_report(
        opts.get("report"),
        {
            "operation": "transfer_uv_and_normals",
            "api_tier": API_TIER,
            "source_mesh": src_obj.name,
            "target_mesh": dst_obj.name,
            "ok": True,
        },
    )
    sys.exit(0)


if __name__ == "__main__":
    main()
'''
        )
    else:  # mirror_x_unity_efmi
        body = '''
def main():
    opts = parse_cli_args()
    if opts.get("input"):
        load_input_scene(opts["input"])
    mirrored = []
    for obj in bpy.context.scene.objects:
        if obj.type != "MESH":
            continue
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        obj.scale.x *= -1.0
        bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.mesh.flip_normals()
        bpy.ops.object.mode_set(mode="OBJECT")
        mirrored.append(obj.name)
    if opts.get("output"):
        out_p = pathlib.Path(opts["output"])
        out_p.parent.mkdir(parents=True, exist_ok=True)
        bpy.ops.wm.save_as_mainfile(filepath=str(out_p))
    write_report(
        opts.get("report"),
        {
            "operation": "mirror_x_unity_efmi",
            "game_id": GAME_ID,
            "coordinate_system": "unity_left_handed_x_mirror_for_blender",
            "mirrored_meshes": mirrored,
            "ok": True,
        },
    )
    sys.exit(0)


if __name__ == "__main__":
    main()
'''
    return header + body
