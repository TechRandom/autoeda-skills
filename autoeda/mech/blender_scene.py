"""Runs inside Blender (bpy only, no repo imports): the assembly as a product scene, rendered with Cycles.

    blender --background --factory-startup --python blender_scene.py -- job.json

`autoeda.mech.render` writes job.json and starts this. The scene follows `assembly.json` (the plan the
instructions are written from) with its hierarchy: the whole device turns about `turn_about`; each part
is a group at its pivot, offset and turned by its keys, eased with the same smoothstep. three.js works
y-up and turns in XYZ order (matrix Rx.Ry.Rz); Blender is z-up and its "XYZ" is Rz.Ry.Rx, so the plan's
groups live under one root turned +90 degrees about X and use Blender's "ZYX" order, and each imported
model (which Blender's glTF importer has already made z-up) sits under a -90 degree "fix".

The models come with glTF's default material (metallic 1, roughness 1) whatever they are, so every
material is made again here: printed plastic with its layer lines for the case, brass inserts, steel
screws, the cell's foil, and for the board its own layers (ENIG pads, glossy solder mask that lets the
copper show, silkscreen, FR4) and its parts' bodies and pins, told apart by name and colour.
"""

import json
import math
import sys

import bpy
from mathutils import Euler, Matrix, Vector

JOB = json.loads(open(sys.argv[sys.argv.index("--") + 1], encoding="utf-8").read())
PLAN = JOB["plan"]
MM = 0.001
METAL_NAMES = ("insert", "screw", "shell", "legs", "cover", "terminals", "pads", "key", "contacts", "tails",
               "pins", "lead")


# ---- the plan's poses (keys eased with smoothstep) -------------------------------------------------------

def ease(x):
    return 0.0 if x < 0 else 1.0 if x > 1 else x * x * (3 - 2 * x)


def at(keys, t):
    if t <= keys[0]["t"]:
        return keys[0]
    for a, b in zip(keys, keys[1:]):
        if t < b["t"]:
            k = ease((t - a["t"]) / (b["t"] - a["t"]))
            mix = lambda u, v: u + (v - u) * k  # noqa: E731
            off = [mix(u, v) for u, v in zip(a.get("off") or [0, 0, 0], b.get("off") or [0, 0, 0])]
            return {"off": off, "rx": mix(a.get("rx", 0), b.get("rx", 0)), "tilt": mix(a.get("tilt", 0), b.get("tilt", 0))}
    return keys[-1]


def three_to_blender(v):
    return Vector((v[0], -v[2], v[1]))


def sph(az, el, d=1.0):
    """The page's camera direction (azimuth from +z towards +x, elevation up), in Blender's frame."""
    a, e = math.radians(az), math.radians(el)
    return three_to_blender((d * math.cos(e) * math.sin(a), d * math.sin(e), d * math.cos(e) * math.cos(a)))


# ---- scene ---------------------------------------------------------------------------------------------

def empty(name, parent=None):
    o = bpy.data.objects.new(name, None)
    bpy.context.scene.collection.objects.link(o)
    o.parent = parent
    return o


def build():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    root = empty("root")
    root.rotation_euler = (math.pi / 2, 0, 0)
    about = PLAN.get("turn_about") or PLAN["centre"]
    turn = empty("turn", root)
    turn.rotation_mode = "ZYX"
    world = empty("world", turn)
    world.location = [-v * MM for v in about]
    groups = {}
    for spec in PLAN["parts"]:
        pv = spec.get("pivot") or [0, 0, 0]
        g = empty("group " + spec["name"], world)
        g.rotation_mode = "ZYX"
        inner = empty("inner " + spec["name"], g)
        inner.location = [-v * MM for v in pv]
        fix = empty("fix " + spec["name"], inner)
        fix.rotation_euler = (-math.pi / 2, 0, 0)
        before = set(bpy.data.objects)
        bpy.ops.import_scene.gltf(filepath=JOB["files"][spec["name"]])
        new = [o for o in bpy.data.objects if o not in before]
        for o in new:
            if o.parent is None:
                o.parent = fix
        meshes = [o for o in new if o.type == "MESH"]
        # Textures are laid out from this point (the case's axis, in the part's own frame), so wood grain,
        # weave and turning marks travel with the part and wrap round the axis.
        axis = empty("axis " + spec["name"], fix)
        axis.location = (PLAN["centre"][0] * MM, -PLAN["centre"][2] * MM, 0.0)
        groups[spec["name"]] = {"group": g, "meshes": meshes, "spec": spec, "axis": axis}
    return {"root": root, "turn": turn, "about": about, "groups": groups}


def pose(scene, t, explode=None):
    about = scene["about"]
    for name, part in scene["groups"].items():
        spec = part["spec"]
        s = at(spec["keys"], t)
        pv = spec.get("pivot") or [0, 0, 0]
        off = list(s.get("off") or [0, 0, 0])
        if explode:
            off[1] += explode.get(name, 0.0)
        g = part["group"]
        g.location = [(p + o) * MM for p, o in zip(pv, off)]
        g.rotation_euler = (math.radians(s.get("rx", 0)), 0, -math.radians(s.get("tilt", 0)))
        shown = t >= spec["keys"][0]["t"] - 0.001
        g.hide_render = not shown
        for o in part["meshes"]:
            o.hide_render = not shown
    rx = at(PLAN.get("turn") or [{"t": 0, "rx": 0}], t)["rx"]
    turn = scene["turn"]
    turn.rotation_euler = (math.radians(rx), 0, 0)
    turn.location = (about[0] * MM, (about[1] + abs(math.sin(math.radians(rx))) * PLAN.get("turn_lift", 0)) * MM,
                     about[2] * MM)
    bpy.context.view_layer.update()


def explode_offsets(scene, t, order):
    """Lift (mm, the plan's up) for each part so the stack clears by gap_mm: measured on the real
    bounding boxes at the assembled pose, where the plan's up is Blender's z."""
    pose(scene, t)
    span = {}
    for name, part in scene["groups"].items():
        zs = [(o.matrix_world @ Vector(c)).z for o in part["meshes"] for c in o.bound_box]
        if zs:
            span[name] = (min(zs), max(zs))
    gap = order.get("gap_mm", 9.0) * MM
    anchor = order["anchor"]
    out = {anchor: 0.0}
    top, bottom = span[anchor][1], span[anchor][0]
    for name in order.get("up", []):
        if name in span:
            shift = top + gap - span[name][0]
            out[name] = shift / MM
            top = span[name][1] + shift
    for name in order.get("down", []):
        if name in span:
            shift = bottom - gap - span[name][1]
            out[name] = shift / MM
            bottom = span[name][0] + shift
    return out


def visible_corners(scene, settled_at=None):
    """Corners of every shown part; with `settled_at`, only of the parts at their places at that time
    (a step picture is framed on the device, not on a lid set aside 95 mm above it)."""
    pts = []
    for part in scene["groups"].values():
        if settled_at is not None and any(abs(v) > 1.0 for v in at(part["spec"]["keys"], settled_at).get("off") or [0, 0, 0]):
            continue
        for o in part["meshes"]:
            if not o.hide_render:
                pts += [o.matrix_world @ Vector(c) for c in o.bound_box]
    return pts


# ---- materials -----------------------------------------------------------------------------------------

def _inp(node, *names):
    for n in names:
        if n in node.inputs:
            return node.inputs[n]
    return None


def principled(name, color, metal=0.0, rough=0.5, alpha=1.0, coat=0.0, layer_lines=False):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    p = nt.nodes.get("Principled BSDF")
    p.inputs["Base Color"].default_value = (*color[:3], 1.0)
    p.inputs["Metallic"].default_value = metal
    p.inputs["Roughness"].default_value = rough
    p.inputs["Alpha"].default_value = alpha
    if coat and _inp(p, "Coat Weight"):
        _inp(p, "Coat Weight").default_value = coat
        _inp(p, "Coat Roughness").default_value = 0.08
    if layer_lines:
        # 0.2 mm print layers along the part's own z (every printed part here is printed flat on a face
        # normal to it): a wave texture's bands repeat every 2 pi / (20 * scale) units.
        tc = nt.nodes.new("ShaderNodeTexCoord")
        wave = nt.nodes.new("ShaderNodeTexWave")
        wave.wave_type = "BANDS"
        wave.bands_direction = "Z"
        wave.inputs["Scale"].default_value = 2 * math.pi / (20 * JOB.get("layer_mm", 0.2) * MM)
        wave.inputs["Distortion"].default_value = 0.0
        bump = nt.nodes.new("ShaderNodeBump")
        bump.inputs["Strength"].default_value = 0.12
        bump.inputs["Distance"].default_value = 0.00004
        nt.links.new(tc.outputs["Object"], wave.inputs["Vector"])
        nt.links.new(wave.outputs["Fac"], bump.inputs["Height"])
        nt.links.new(bump.outputs["Normal"], p.inputs["Normal"])
    return m


def _stats(c):
    hi, lo = max(c[:3]), min(c[:3])
    return (hi - lo) / hi if hi > 0 else 0.0, 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def _old(mat):
    p = mat.node_tree.nodes.get("Principled BSDF") if mat and mat.node_tree else None
    if not p:
        return (0.5, 0.5, 0.5, 1.0), 1.0, 1.0
    return tuple(p.inputs["Base Color"].default_value), p.inputs["Roughness"].default_value, p.inputs["Alpha"].default_value


GOLD = (1.0, 0.766, 0.336)
CASE = PLAN.get("materials") or {}        # part of the case -> stone | wood | textile | brass
LOOK = PLAN.get("look") or {}
ASSETS = JOB.get("assets")                # tools/render_assets: CC0 scans (ambientCG) and a studio map (Poly Haven)


def _image(nt, folder, kind, colour=False):
    import glob
    import os

    f = glob.glob(os.path.join(ASSETS, "ambientcg", folder, f"*_{kind}.jpg"))[0]
    n = nt.nodes.new("ShaderNodeTexImage")
    n.image = bpy.data.images.load(f, check_existing=True)
    if not colour:
        n.image.colorspace_settings.name = "Non-Color"
    return n


def _coords(nt, axis):
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.object = axis
    return tc.outputs["Object"]


def _new(name):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    return m, m.node_tree, m.node_tree.nodes.get("Principled BSDF")


def _tinted(nt, p, col_node, tint):
    mix = nt.nodes.new("ShaderNodeMix")
    mix.data_type, mix.blend_type = "RGBA", "MULTIPLY"
    mix.inputs["Factor"].default_value = 1.0
    mix.inputs["B"].default_value = (*tint, 1)
    nt.links.new(col_node.outputs["Color"], mix.inputs["A"])
    nt.links.new(mix.outputs["Result"], p.inputs["Base Color"])


def wood(axis, tile=0.22):
    """A scanned board, projected like a block the part was cut from: straight grain across the top,
    an oiled, hand-rubbed finish (satin, never glossy)."""
    m, nt, p = _new("wood")
    folder = LOOK.get("wood", "Wood027")
    mp = nt.nodes.new("ShaderNodeMapping")
    mp.inputs["Scale"].default_value = (1 / tile, 1 / tile, 1 / tile)
    mp.inputs["Location"].default_value = (0.31, 0.17, 0.0)
    nt.links.new(_coords(nt, axis), mp.inputs["Vector"])
    col, rough, nor = _image(nt, folder, "Color", True), _image(nt, folder, "Roughness"), _image(nt, folder, "NormalGL")
    for n in (col, rough, nor):
        n.projection, n.projection_blend = "BOX", 0.15
        nt.links.new(mp.outputs["Vector"], n.inputs["Vector"])
    _tinted(nt, p, col, LOOK.get("wood_tint", (1, 1, 1)))
    rr = nt.nodes.new("ShaderNodeMapRange")
    rr.inputs["To Min"].default_value, rr.inputs["To Max"].default_value = 0.52, 0.74
    nt.links.new(rough.outputs["Color"], rr.inputs["Value"])
    nt.links.new(rr.outputs["Result"], p.inputs["Roughness"])
    nm = nt.nodes.new("ShaderNodeNormalMap")
    nm.inputs["Strength"].default_value = 0.6
    nt.links.new(nor.outputs["Color"], nm.inputs["Color"])
    nt.links.new(nm.outputs["Normal"], p.inputs["Normal"])
    return m


def textile(axis, tile=0.045, radius=0.04):
    """Cloth wrapped round the axis: the weave runs round the circumference a whole number of times,
    so it closes on itself with no seam."""
    m, nt, p = _new("textile")
    folder = LOOK.get("textile", "Fabric039")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    nt.links.new(_coords(nt, axis), sep.inputs["Vector"])
    ang = nt.nodes.new("ShaderNodeMath")
    ang.operation = "ARCTAN2"
    nt.links.new(sep.outputs["Y"], ang.inputs[0])
    nt.links.new(sep.outputs["X"], ang.inputs[1])
    u = nt.nodes.new("ShaderNodeMath")
    u.operation = "MULTIPLY"
    u.inputs[1].default_value = round(2 * math.pi * radius / tile) / (2 * math.pi)
    nt.links.new(ang.outputs[0], u.inputs[0])
    v = nt.nodes.new("ShaderNodeMath")
    v.operation = "MULTIPLY"
    v.inputs[1].default_value = 1 / tile
    nt.links.new(sep.outputs["Z"], v.inputs[0])
    comb = nt.nodes.new("ShaderNodeCombineXYZ")
    nt.links.new(u.outputs[0], comb.inputs["X"])
    nt.links.new(v.outputs[0], comb.inputs["Y"])
    col, rough, nor = _image(nt, folder, "Color", True), _image(nt, folder, "Roughness"), _image(nt, folder, "NormalGL")
    for n in (col, rough, nor):
        nt.links.new(comb.outputs["Vector"], n.inputs["Vector"])
    _tinted(nt, p, col, LOOK.get("textile_tint", (1, 1, 1)))
    nt.links.new(rough.outputs["Color"], p.inputs["Roughness"])
    nm = nt.nodes.new("ShaderNodeNormalMap")
    nm.inputs["Strength"].default_value = 1.5
    nt.links.new(nor.outputs["Color"], nm.inputs["Color"])
    nt.links.new(nm.outputs["Normal"], p.inputs["Normal"])
    if _inp(p, "Sheen Weight"):
        _inp(p, "Sheen Weight").default_value = 0.4
    return m


def stone(axis):
    """A matte mineral coating: fine speckle in the colour, slow mottling, a grain you could feel."""
    m, nt, p = _new("stone")
    colour = tuple(LOOK.get("stone", (0.06, 0.056, 0.052)))
    co = _coords(nt, axis)
    fine = nt.nodes.new("ShaderNodeTexNoise")
    fine.inputs["Scale"].default_value, fine.inputs["Detail"].default_value = 2600.0, 2.0
    slow = nt.nodes.new("ShaderNodeTexNoise")
    slow.inputs["Scale"].default_value, slow.inputs["Detail"].default_value = 55.0, 4.0
    for n in (fine, slow):
        nt.links.new(co, n.inputs["Vector"])
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    c = Vector(colour)
    ramp.color_ramp.elements[0].position, ramp.color_ramp.elements[0].color = 0.32, (*(c * 0.62), 1)
    ramp.color_ramp.elements[1].position, ramp.color_ramp.elements[1].color = 0.70, (*(c * 1.30), 1)
    nt.links.new(fine.outputs["Fac"], ramp.inputs["Fac"])
    mott = nt.nodes.new("ShaderNodeMix")
    mott.data_type, mott.blend_type = "RGBA", "MULTIPLY"
    mott.inputs["Factor"].default_value = 0.35
    nt.links.new(ramp.outputs["Color"], mott.inputs["A"])
    nt.links.new(slow.outputs["Color"], mott.inputs["B"])
    even = nt.nodes.new("ShaderNodeMix")
    even.data_type = "RGBA"
    even.inputs["Factor"].default_value = 0.45
    even.inputs["A"].default_value = (*colour, 1)
    nt.links.new(mott.outputs["Result"], even.inputs["B"])
    nt.links.new(even.outputs["Result"], p.inputs["Base Color"])
    p.inputs["Roughness"].default_value = 0.82
    bump = nt.nodes.new("ShaderNodeBump")
    bump.inputs["Strength"].default_value, bump.inputs["Distance"].default_value = 0.25, 0.00006
    nt.links.new(fine.outputs["Fac"], bump.inputs["Height"])
    nt.links.new(bump.outputs["Normal"], p.inputs["Normal"])
    return m


def brass(axis):
    """Turned and brushed: fine circular lines round the axis, as a lathe and an abrasive pad leave them."""
    m, nt, p = _new("brass")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    nt.links.new(_coords(nt, axis), sep.inputs["Vector"])
    xy = nt.nodes.new("ShaderNodeCombineXYZ")
    nt.links.new(sep.outputs["X"], xy.inputs["X"])
    nt.links.new(sep.outputs["Y"], xy.inputs["Y"])
    r = nt.nodes.new("ShaderNodeVectorMath")
    r.operation = "LENGTH"
    nt.links.new(xy.outputs["Vector"], r.inputs[0])
    rz = nt.nodes.new("ShaderNodeCombineXYZ")
    nt.links.new(r.outputs["Value"], rz.inputs["X"])
    nt.links.new(sep.outputs["Z"], rz.inputs["Y"])
    lines = nt.nodes.new("ShaderNodeTexNoise")
    lines.inputs["Scale"].default_value, lines.inputs["Detail"].default_value = 9000.0, 3.0
    nt.links.new(rz.outputs["Vector"], lines.inputs["Vector"])
    p.inputs["Base Color"].default_value = (0.78, 0.55, 0.22, 1)
    p.inputs["Metallic"].default_value = 1.0
    rr = nt.nodes.new("ShaderNodeMapRange")
    rr.inputs["To Min"].default_value, rr.inputs["To Max"].default_value = 0.26, 0.46
    nt.links.new(lines.outputs["Fac"], rr.inputs["Value"])
    nt.links.new(rr.outputs["Result"], p.inputs["Roughness"])
    bump = nt.nodes.new("ShaderNodeBump")
    bump.inputs["Strength"].default_value, bump.inputs["Distance"].default_value = 0.08, 0.00002
    nt.links.new(lines.outputs["Fac"], bump.inputs["Height"])
    nt.links.new(bump.outputs["Normal"], p.inputs["Normal"])
    return m


CASE_MAKERS = {"wood": wood, "textile": textile, "stone": stone, "brass": brass}


def classify(part, obj, mat):
    """(kind, colour) for one material on one object."""
    col, rough, alpha = _old(mat)
    sat, lum = _stats(col)
    names = (obj.name + " " + (obj.parent.name if obj.parent else "")).lower()
    if part in CASE:
        return "case " + CASE[part], col
    if part in ("base", "lid", "knob", "slider", "cloth"):
        return "printed", col
    if part == "inserts":
        return "brass", col
    if part == "screws":
        return "steel", col
    if part == "battery":
        return ("tape", col) if col[0] > col[2] * 2 else ("foil", col)
    if part == "pcb" and rough < 0.99:          # KiCad's own board layers carry real PBR values
        if alpha < 0.95:
            return ("silk", col) if lum > 0.8 else ("mask", col)
        if col[0] == col[1] == col[2]:
            return "copper", col
        return "fr4", col
    if any(n in names for n in METAL_NAMES):
        return "metal", col
    gold = col[0] > 0.45 and col[0] > col[1] > col[2] and col[2] / col[0] < 0.45 and 0.5 < col[1] / col[0] < 0.8
    if gold:
        return "gold", col
    if sat < 0.21 and 0.3 < lum < 0.95:
        return "metal", col
    return "body", col


def make(kind, col):
    if kind == "printed":
        return principled("printed", col, 0.0, 0.48, layer_lines=JOB.get("finish", "printed") == "printed")
    if kind == "brass":
        return principled("brass", (0.89, 0.62, 0.27), 1.0, 0.32)
    if kind == "steel":
        return principled("steel", (0.30, 0.31, 0.33), 1.0, 0.28)
    if kind == "foil":
        return principled("foil", (0.42, 0.44, 0.47), 0.85, 0.38)
    if kind == "tape":
        return principled("tape", (0.62, 0.25, 0.02), 0.0, 0.3, coat=0.3)
    if kind == "silk":
        return principled("silk", (0.85, 0.85, 0.82), 0.0, 0.7)
    if kind == "mask":
        return principled("mask", (0.006, 0.09, 0.03), 0.0, 0.35, alpha=0.88, coat=0.6)
    if kind == "copper":
        return principled("enig", GOLD, 1.0, 0.22)
    if kind == "fr4":
        return principled("fr4", (0.36, 0.34, 0.16), 0.0, 0.7)
    if kind == "gold":
        return principled("gold", GOLD, 1.0, 0.25)
    if kind == "metal":
        return principled("tin", tuple(min(1.0, c * 1.05) for c in col[:3]), 1.0, 0.3)
    return principled("body", col, 0.0, 0.42 if _stats(col)[1] < 0.1 else 0.5)


def materials(scene):
    cache = {}
    for name, part in scene["groups"].items():
        for o in part["meshes"]:
            for slot in o.material_slots:
                kind, col = classify(name, o, slot.material)
                if kind.startswith("case "):
                    key = (kind, name)
                    if key not in cache:
                        maker = CASE_MAKERS.get(kind[5:])
                        ready = ASSETS or kind[5:] in ("stone", "brass")      # wood and cloth need their scans
                        cache[key] = maker(part["axis"]) if maker and ready else make("printed", col)
                else:
                    key = (kind, tuple(round(c, 3) for c in col[:3]))
                    if key not in cache:
                        cache[key] = make(kind, col)
                slot.material = cache[key]
    return sorted({k[0] for k in cache})


# ---- studio --------------------------------------------------------------------------------------------

def cove(az, centre, floor_z):
    """A seamless backdrop: floor, a curved sweep and a wall, behind the subject as the camera sees it."""
    u0, r, far, h, seg = 0.28, 0.6, 3.0, 2.5, 24
    prof = [(-far, 0.0), (u0, 0.0)]
    prof += [(u0 + r * math.sin(math.pi / 2 * i / seg), r - r * math.cos(math.pi / 2 * i / seg)) for i in range(1, seg + 1)]
    prof += [(u0 + r, h)]
    verts = [(x, u, z) for (u, z) in prof for x in (-far, far)]
    faces = [(2 * i, 2 * i + 1, 2 * i + 3, 2 * i + 2) for i in range(len(prof) - 1)]
    me = bpy.data.meshes.new("studio cove")
    me.from_pydata(verts, [], faces)
    me.shade_smooth()
    ob = bpy.data.objects.get("studio cove")
    if ob:
        mats = list(ob.data.materials)
        old = ob.data
        ob.data = me
        bpy.data.meshes.remove(old)
        for m in mats:
            me.materials.append(m)
    else:
        ob = bpy.data.objects.new("studio cove", me)
        bpy.context.scene.collection.objects.link(ob)
        ob.data.materials.append(principled("backdrop", LOOK.get("backdrop") or JOB.get("backdrop", (0.62, 0.62, 0.6)), 0.0, 0.85))
    ob.location = (centre.x, centre.y, floor_z)
    ob.rotation_euler = (0, 0, math.radians(az))


def light(name, size, watts, colour=(1.0, 1.0, 1.0)):
    name = "studio light " + name               # imported models have objects called "key", "cover"...
    ob = bpy.data.objects.get(name)
    if ob is None:
        ld = bpy.data.lights.new(name, "AREA")
        ld.shape = "DISK"
        ob = bpy.data.objects.new(name, ld)
        bpy.context.scene.collection.objects.link(ob)
    ob.data.size, ob.data.energy, ob.data.color = size, watts, colour
    return ob


def aim(ob, target):
    ob.rotation_euler = (target - ob.location).to_track_quat("-Z", "Y").to_euler()


def lights(az, centre, scale):
    """Key from the front left, a big soft fill from the right, a rim from behind, a soft top: placed
    round the camera's azimuth so every shot is lit alike. `scale` is the subject's size in metres."""
    s = max(scale, 0.05) / 0.1
    for name, daz, el, d, size, w, col in (("key", -55, 42, 0.8, 0.45, 13, (1.0, 0.97, 0.93)),
                                          ("fill", 70, 14, 0.9, 0.9, 3.5, (0.92, 0.96, 1.0)),
                                          ("rim", 175, 38, 0.7, 0.35, 10, (1.0, 1.0, 1.0)),
                                          ("top", 0, 88, 0.9, 1.0, 3, (1.0, 1.0, 1.0))):
        ob = light(name, size * s, w * s * s, col)
        ob.location = centre + sph(az + daz, el, d * s)
        aim(ob, centre)


def world():
    w = bpy.data.worlds.new("studio")
    bpy.context.scene.world = w
    w.use_nodes = True
    nt = w.node_tree
    bg = nt.nodes.get("Background")
    env = nt.nodes.new("ShaderNodeTexEnvironment")
    import os

    path = bpy.utils.system_resource("DATAFILES", path="studiolights/world/studio.exr")
    better = os.path.join(ASSETS or "", "hdri", "studio_small_08_2k.hdr")
    if ASSETS and os.path.exists(better):
        path = better
    try:
        env.image = bpy.data.images.load(path)
        nt.links.new(env.outputs["Color"], bg.inputs["Color"])
    except Exception:  # noqa: BLE001 - a plain grey world still lights the scene
        bg.inputs["Color"].default_value = (0.5, 0.5, 0.5, 1)
    bg.inputs["Strength"].default_value = JOB.get("world_strength", 0.12)


def camera():
    cd = bpy.data.cameras.new("studio camera")
    cd.lens = JOB.get("lens_mm", 90)
    cd.sensor_width = 36
    ob = bpy.data.objects.new("studio camera", cd)
    bpy.context.scene.collection.objects.link(ob)
    bpy.context.scene.camera = ob
    return ob


def frame(cam, pts, az, el, margin=1.14, fstop=None):
    """Point the camera from (az, el) and stand it back until every visible corner fits, plus margin."""
    lo = Vector([min(p[i] for p in pts) for i in range(3)])
    hi = Vector([max(p[i] for p in pts) for i in range(3)])
    centre = (lo + hi) / 2
    cam.location = centre + sph(az, el, 1.0)
    aim(cam, centre)
    bpy.context.view_layer.update()
    flat = [c for p in pts for c in p]
    loc, _ = cam.camera_fit_coords(bpy.context.evaluated_depsgraph_get(), flat)
    d = (Vector(loc) - centre).length * margin
    cam.location = centre + sph(az, el, d)
    aim(cam, centre)
    fstop = fstop if fstop is not None else JOB.get("fstop", 0)
    cam.data.dof.use_dof = bool(JOB.get("fstop", 0)) and fstop > 0
    cam.data.dof.focus_distance = d - 0.3 * (hi - lo).length / 2   # the near half, where the eye goes
    cam.data.dof.aperture_fstop = fstop or 8
    return centre, lo, hi


def engine(samples, size):
    sc = bpy.context.scene
    sc.render.engine = "CYCLES"
    prefs = bpy.context.preferences.addons["cycles"].preferences
    device = "CPU"
    for kind in ("OPTIX", "CUDA"):
        try:
            prefs.compute_device_type = kind
            prefs.get_devices()
            gpus = [d for d in prefs.devices if d.type == kind]
            if gpus:
                for d in prefs.devices:
                    d.use = d.type == kind
                device = kind
                break
        except TypeError:
            continue
    sc.cycles.device = "GPU" if device != "CPU" else "CPU"
    sc.cycles.samples = samples
    sc.cycles.use_adaptive_sampling = True
    sc.cycles.adaptive_threshold = 0.01
    sc.cycles.use_denoising = True
    # Denoise on the GPU: left to itself Cycles ran OpenImageDenoise on the CPU, 23 s of a 26 s frame.
    if device != "CPU":
        if hasattr(sc.cycles, "denoising_use_gpu"):
            sc.cycles.denoising_use_gpu = True
        if device == "OPTIX":
            sc.cycles.denoiser = "OPTIX"
    sc.cycles.max_bounces = 8
    sc.cycles.transparent_max_bounces = 16
    sc.render.resolution_x, sc.render.resolution_y = size
    sc.render.resolution_percentage = 100
    sc.render.film_transparent = False
    sc.render.use_persistent_data = True
    sc.render.image_settings.file_format = "PNG"
    sc.render.image_settings.color_mode = "RGB"
    try:
        sc.view_settings.view_transform = "AgX"
        sc.view_settings.look = JOB.get("look", "AgX - Medium High Contrast")
    except TypeError:
        pass
    sc.view_settings.exposure = JOB.get("exposure", LOOK.get("exposure", 0.0))   # a dark colourway is shot darker
    return device


# ---- shots ---------------------------------------------------------------------------------------------

def main():
    scene = build()
    kinds = materials(scene)
    world()
    cam = camera()
    report = {"materials": kinds, "stills": [], "device": None}
    total = PLAN["steps"][-1]["end"]
    lifts = explode_offsets(scene, total, JOB["explode"]) if JOB.get("explode") else None
    report["explode_mm"] = {k: round(v, 1) for k, v in (lifts or {}).items()}

    for shot in JOB.get("shots", []):
        t = total if shot.get("t") is None else shot["t"]
        report["device"] = engine(JOB.get("samples", 384), JOB.get("size", [1920, 1280]))
        pose(scene, t, lifts if shot.get("explode") else None)
        pts = (visible_corners(scene, t) if shot.get("frame") == "settled" else None) or visible_corners(scene)
        centre, lo, hi = frame(cam, pts, shot["az"], shot["el"], shot.get("margin", 1.14), shot.get("fstop"))
        cove(shot["az"], centre, lo.z - 0.0001)
        lights(shot["az"], centre, (hi - lo).length)
        bpy.context.scene.render.filepath = shot["file"]
        bpy.ops.render.render(write_still=True)
        report["stills"].append(shot["file"])

    video = JOB.get("video")
    if video:
        fps = video.get("fps", 30)
        sc = bpy.context.scene
        report["device"] = engine(video.get("samples", 64), video.get("size", [1920, 1080]))
        n = int(round(total * fps)) + 1
        sc.frame_start, sc.frame_end, sc.render.fps = 0, n - 1, fps
        # The camera of the page (az, el, view_distance, a 32 degree vertical field), drifting slowly round.
        cam.data.sensor_fit = "VERTICAL"
        cam.data.angle_y = math.radians(video.get("fov_deg", 32))
        cam.data.dof.use_dof = False
        target = three_to_blender([v * MM for v in PLAN["centre"]])
        dist = PLAN["view_distance"] * MM * video.get("distance", 1.0)
        lo_z = None
        for f in range(n):
            t = f / fps
            pose(scene, t)
            pts = visible_corners(scene)
            if pts:
                z = min(p.z for p in pts)
                lo_z = z if lo_z is None else min(lo_z, z)
            az = video.get("az0", 25) + (video.get("az1", 45) - video.get("az0", 25)) * t / total
            cam.location = target + sph(az, video.get("el", 28), dist)
            aim(cam, target)
            # A part not yet shown is shrunk to nothing, not hidden: a change of visibility makes Cycles
            # rebuild the whole scene every frame (5 s a frame), a change of transform does not.
            for p in scene["groups"].values():
                g = p["group"]
                g.scale = (1, 1, 1) if not g.hide_render else (1e-5, 1e-5, 1e-5)
                g.hide_render = False
                for o in p["meshes"]:
                    o.hide_render = False
                g.keyframe_insert("scale", frame=f)
            objs = [scene["turn"], cam] + [p["group"] for p in scene["groups"].values()]
            for o in objs:
                o.keyframe_insert("location", frame=f)
                o.keyframe_insert("rotation_euler", frame=f)
        for o in bpy.data.objects:
            ad = o.animation_data
            if ad and ad.action:
                for fc in _fcurves(ad):
                    for kp in fc.keyframe_points:
                        kp.interpolation = "CONSTANT" if fc.data_path == "scale" else "LINEAR"
        mid = (video.get("az0", 25) + video.get("az1", 45)) / 2
        cove(mid, target, (lo_z if lo_z is not None else target.z - 0.05) - 0.002)
        lights(mid, target, 0.12)
        sc.render.use_file_extension = True
        if video.get("check"):                    # a few moments as stills, to check the motion cheaply
            for t in video["check"]:
                sc.frame_set(int(round(t * fps)))
                sc.render.filepath = f"{video['frames']}/check_{t:05.1f}.png"
                bpy.ops.render.render(write_still=True)
            report["checked"] = video["check"]
        else:
            sc.render.filepath = video["frames"] + "/f"
            # Frames already on disk are kept, so a stopped run goes on where it was.
            sc.render.use_overwrite = False
            sc.render.use_placeholder = True
            if video.get("range"):
                sc.frame_start, sc.frame_end = video["range"]
            bpy.ops.render.render(animation=True)
            report["frames"] = n
    print("AUTOEDA-RENDER " + json.dumps(report))


def _fcurves(ad):
    """F-curves of an action: Blender 5 keeps them in layered channelbags."""
    act = ad.action
    if hasattr(act, "fcurves") and len(getattr(act, "fcurves", [])):
        return list(act.fcurves)
    out = []
    for layer in getattr(act, "layers", []):
        for strip in layer.strips:
            for bag in strip.channelbags:
                out += list(bag.fcurves)
    return out


main()
