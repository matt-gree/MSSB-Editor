"""Nintendo CharPipeline (C3) GeoPalette models -> triangles, OBJ and glTF.

Layout (all offsets relative to the GeoPalette section start unless noted),
after roeming/MSSB-Export-Models `helper_c3.py`:

    GeoPaletteHeader   u32 version (0x005BBC61), u32 userDataSize, u32 pUserData,
                       u32 numDescriptors, u32 pDescriptorArray
    GeoDescriptor      u32 pDisplayObject, u32 pName
    DisplayObjectLayout (offsets relative to the layout itself)
                       u32 pPosition, u32 pColor, u32 pTexture, u32 pLighting,
                       u32 pDisplay, u8 numTextures, pad[3]
    Position/Normal    u32 pArray, u16 count, u8 quantize, u8 numComponents (+f32 ambient for lighting)
    Texture            u32 pCoords, u16 count, u8 quantize, u8 numComponents, u32 pTplName, u32 pPalette
    Display            u32 pPrimitiveBank, u32 pStateList, u16 numStates
    DisplayState       u8 id, pad[3], u32 setting, u32 pPrimitiveList, u32 byteLength

quantize: high nibble = GX component type (0 = u8, 1 = s8, 2 = u16, 3 = s16,
4 = f32), low nibble = fixed-point fraction bits (ignored for f32). Display state ids: 1 = texture
(bits 0..12 texture index, 13..15 channel, 16..23 wrap modes),
2 = vertex descriptor (13 components x 2 bits, GX order: pos-matrix, pos,
normal, color0, color1, tex0..tex7; 0 = absent, 2 = u8 index, 3 = u16 index),
3 = packed TEV stages, 4 = matrix load. Primitive lists are GX display lists: 0x61 = BP register
(skip 4), 0x00 = nop, 0x80 quads, 0x90 triangles, 0x98 strip, 0xA0 fan
(each followed by u16 vertex count and packed index vertices).
"""
from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field

GEOPALETTE_VERSION = 0x005BBC61

_QUANT = {0: (1, False), 1: (1, True), 2: (2, False), 3: (2, True), 4: (4, True)}  # GX_U8, S8, U16, S16, F32


@dataclass
class Draw:
    texture: int | None
    tris: list[tuple]  # each corner indexes position, normal, UV0, colour and optionally UV1
    matrix: tuple | None = None
    overlay: int | None = None   # a second texture stage (setting byte 1 = 0x20): a reflection map or a decal laid over the base
    tev: int = 0  # packed texture environment modes, low nibble first
    polished: tuple[int, int, int] | None = None  # UV1 overlay, normal lookup and reflection strength
    masked: tuple[int, int] | None = None  # original mask and tiled colour, before the single-map fallback


@dataclass
class Mesh:
    name: str
    positions: list[tuple]
    normals: list[tuple]
    uvs: list[tuple]
    draws: list[Draw]
    tpl_names: list[str] = field(default_factory=list)
    attach: int | None = None   # bone id this mesh hangs from (attached parts such as hands)
    colors: list[tuple] = field(default_factory=list)   # per-vertex RGBA 0..1 (baked lighting, shadows)
    uvs1: list[tuple] = field(default_factory=list)

    @property
    def triangle_count(self) -> int:
        return sum(len(d.tris) for d in self.draws)


@dataclass
class Model:
    meshes: list[Mesh]

    @property
    def triangle_count(self) -> int:
        return sum(m.triangle_count for m in self.meshes)


def _cstr(data: bytes, off: int, limit: int = 128) -> str:
    end = data.find(b"\0", off, off + limit)
    raw = data[off:end if end != -1 else off + limit]
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError:
        # the artists named some objects in Japanese (Shift-JIS): ボート, 加算光
        try:
            return raw.decode("cp932")
        except UnicodeDecodeError:
            return raw.decode("ascii", "replace")


def _array(data: bytes, off: int, count: int, quant: int, ncomp: int, want: int) -> list[tuple]:
    fmt = quant >> 4
    shift = quant & 0xF
    size, signed = _QUANT.get(fmt, (2, True))
    stride = size * ncomp
    out = []
    scale = float(1 << shift)
    for i in range(count):
        base = off + i * stride
        comps = []
        for c in range(want):
            b = data[base + c * size:base + c * size + size]
            if len(b) < size:
                comps.append(0.0)
                continue
            if fmt == 4:
                comps.append(struct.unpack(">f", b)[0])
            else:
                comps.append(int.from_bytes(b, "big", signed=signed) / scale)
        out.append(tuple(comps))
    return out


def _vertex_layout(setting: int) -> dict:
    sizes = []
    for j in range(13):
        v = (setting >> (j * 2)) & 3
        sizes.append({0: 0, 1: 0, 2: 1, 3: 2}[v])
    offs = [sum(sizes[:k]) for k in range(13)]
    return {"stride": sum(sizes), "pos": (offs[1], sizes[1]), "norm": (offs[2], sizes[2]), "uv": (offs[5], sizes[5]),
            "col": (offs[3], sizes[3]), "uv1": (offs[6], sizes[6])}


# GX colour formats, in the order of GXCompType for colours
_COLOR_FMT = {0: ("565", 2), 1: ("rgb8", 3), 2: ("rgbx8", 4), 3: ("rgba4", 2), 4: ("rgba6", 3), 5: ("rgba8", 4)}


def _colors(data: bytes, off: int, count: int, quant: int) -> list[tuple]:
    fmt, size = _COLOR_FMT.get(quant >> 4, ("rgba8", 4))
    out = []
    for i in range(count):
        b = data[off + i * size:off + i * size + size]
        if len(b) < size:
            break
        if fmt == "565":
            v = int.from_bytes(b, "big")
            out.append(((v >> 11) / 31, ((v >> 5) & 63) / 63, (v & 31) / 31, 1.0))
        elif fmt == "rgb8":
            out.append((b[0] / 255, b[1] / 255, b[2] / 255, 1.0))
        elif fmt == "rgbx8":
            out.append((b[0] / 255, b[1] / 255, b[2] / 255, 1.0))
        elif fmt == "rgba4":
            v = int.from_bytes(b, "big")
            out.append(((v >> 12) / 15, ((v >> 8) & 15) / 15, ((v >> 4) & 15) / 15, (v & 15) / 15))
        elif fmt == "rgba6":
            v = int.from_bytes(b, "big")
            out.append(((v >> 18) / 63, ((v >> 12) & 63) / 63, ((v >> 6) & 63) / 63, (v & 63) / 63))
        else:
            out.append((b[0] / 255, b[1] / 255, b[2] / 255, b[3] / 255))
    return out


def _read_idx(v: bytes, spec: tuple) -> int | None:
    off, size = spec
    return int.from_bytes(v[off:off + size], "big") if size else None


def _primitives(data: bytes, off: int, length: int, layout: dict) -> list[tuple]:
    tris = []
    end = off + length
    p = off
    stride = layout["stride"]
    while p < end:
        cmd = data[p]
        p += 1
        if cmd == 0x61:
            p += 4
            continue
        if cmd == 0x00:
            continue
        kind = cmd >> 3
        if kind not in (0x10, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17) or stride == 0:
            break  # unknown command: stop rather than mis-parse
        n = struct.unpack_from(">H", data, p)[0]
        p += 2
        verts = []
        for _ in range(n):
            v = data[p:p + stride]
            p += stride
            corner = (_read_idx(v, layout["pos"]), _read_idx(v, layout["norm"]), _read_idx(v, layout["uv"]),
                      _read_idx(v, layout.get("col", (0, 0))))
            if layout.get("uv1", (0, 0))[1]:
                corner += (_read_idx(v, layout["uv1"]),)
            verts.append(corner)
        if kind == 0x10:
            for i in range(0, len(verts) - 3, 4):
                a, b, c, d = verts[i:i + 4]
                tris += [(a, b, c), (c, d, a)]
        elif kind == 0x12:
            for i in range(0, len(verts) - 2, 3):
                tris.append(tuple(verts[i:i + 3]))
        elif kind == 0x13:
            for i in range(len(verts) - 2):
                a, b, c = verts[i:i + 3]
                tris.append((a, b, c) if i % 2 == 0 else (c, b, a))
        elif kind == 0x14:
            for i in range(1, len(verts) - 1):
                tris.append((verts[0], verts[i], verts[i + 1]))
        # lines / points: ignored
    return tris


def parse_geopalette(data: bytes, base: int) -> Model | None:
    if base + 20 > len(data):
        return None
    version, _uds, _pud, ndesc, pdesc = struct.unpack_from(">IIIII", data, base)
    # the stadium field packs of Wario Palace and Toy Field carry a version word of 0
    if version not in (GEOPALETTE_VERSION, 0) or ndesc == 0 or ndesc > 512 or pdesc != 0x14:
        return None
    meshes = []
    for i in range(ndesc):
        pobj, pname = struct.unpack_from(">II", data, base + pdesc + i * 8)
        name = _cstr(data, base + pname) if pname else f"mesh{i}"
        dol = base + pobj
        ppos, pcol, ptex, plight, pdisp, ntex = struct.unpack_from(">IIIIIB", data, dol)
        positions = normals = uvs = uvs1 = colors = []
        tpl_names = []
        if pcol:
            a, cnt, q, nc = struct.unpack_from(">IHBB", data, dol + pcol)
            colors = _colors(data, dol + a, cnt, q)
        if ppos:
            a, cnt, q, nc = struct.unpack_from(">IHBB", data, dol + ppos)
            positions = _array(data, dol + a, cnt, q, nc, 3)
        if plight:
            a, cnt, q, nc = struct.unpack_from(">IHBB", data, dol + plight)
            normals = _array(data, dol + a, cnt, q, nc, 3)
        if ptex:
            for t in range(ntex):
                a, cnt, q, nc, pn, _pp = struct.unpack_from(">IHBBII", data, dol + ptex + t * 16)
                if pn and dol + pn < len(data):
                    nm = _cstr(data, dol + pn)
                    if nm and nm.isprintable() and nm.isascii():
                        tpl_names.append(nm)
                if t == 0:
                    uvs = _array(data, dol + a, cnt, q, nc, 2)
                elif t == 1:
                    uvs1 = _array(data, dol + a, cnt, q, nc, 2)
        draws = []
        if pdisp:
            pbank, pstates, nstates = struct.unpack_from(">IIH", data, dol + pdisp)
            layout = None
            tex = None
            overlay = None
            mtx = None
            tev = 0
            channel1 = None
            channels = {}
            flags = strength = 0
            for s in range(nstates):
                sid, pad8, pad16, setting, plist, blen = struct.unpack_from(">BBHIII", data, dol + pstates + s * 16)
                if sid == 1:
                    # Texture bindings persist across primitive lists. A draw
                    # can select a new TEV mode without rebinding channel 1.
                    channel = (setting >> 13) & 7
                    channels[channel] = (setting & 0x1fff, pad16)
                    if channel == 0:
                        tex = setting & 0x1fff
                    elif channel == 1:
                        channel1 = overlay = setting & 0x1fff
                elif sid == 2:
                    layout = _vertex_layout(setting)
                elif sid == 3:
                    tev, strength, flags = setting, pad8, pad16
                elif sid == 4:
                    mtx = (setting >> 16, setting & 0xFFFF)
                if plist and layout:
                    tris = _primitives(data, dol + plist, blen, layout)
                    if tris:
                        second = channel1 if (tev & 0xff) == 0xca else overlay
                        # Custom_SetState 1,7 followed by fn_800B9AB0. Only
                        # handle the ordinary interpolating bindings here.
                        polished = None
                        if (tev == 0x71 and flags & 0x80 and strength and normals and ntex >= 3
                                and 1 in channels and 2 in channels and not (channels[1][1] or channels[2][1])
                                and all(len(v) > 4 and v[4] is not None and v[4] < len(uvs1)
                                        for tri in tris for v in tri)):
                            polished = (channels[1][0], channels[2][0], strength)
                        draws.append(Draw(tex, tris, mtx, overlay=second, tev=tev, polished=polished))
                        overlay = None
        meshes.append(Mesh(name, positions, normals, uvs, draws, tpl_names, colors=colors, uvs1=uvs1))
    return Model(meshes)


# ---------------------------------------------------------------- decals --
# The game paints markings, scuffs, shadows and lettering as extra draws lying
# exactly in the surface below them, in the order they should appear. GX just
# obeys that order; a depth buffer cannot separate identical depths, so the
# writer has to record which layer sits on top or the two tear into each other.


def _plane_of(m: "Mesh", d: "Draw", eps: float):
    """(normal, offset) when every vertex of a draw lies in one plane, else None.
    The normal is sign-canonical so two coplanar draws compare equal whichever
    way round they are wound."""
    idx = {v[0] for tri in d.tris for v in tri if v[0] is not None and v[0] < len(m.positions)}
    if len(idx) < 3:
        return None
    pts = [m.positions[i] for i in idx]
    best, normal = 0.0, None
    for tri in d.tris:
        p = [m.positions[v[0]] for v in tri if v[0] is not None and v[0] < len(m.positions)]
        if len(p) < 3:
            continue
        u = [p[1][k] - p[0][k] for k in range(3)]
        v = [p[2][k] - p[0][k] for k in range(3)]
        n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
        ln = (n[0] * n[0] + n[1] * n[1] + n[2] * n[2]) ** 0.5
        if ln > best:
            best, normal = ln, tuple(c / ln for c in n)
    if normal is None or best <= 0:
        return None
    if next((c for c in normal if abs(c) > 1e-6), 1.0) < 0:
        normal = tuple(-c for c in normal)
    off = sum(normal[k] * pts[0][k] for k in range(3))
    for q in pts:
        if abs(sum(normal[k] * q[k] for k in range(3)) - off) > eps:
            return None
    return normal, off


def _raised_inlay(m: Mesh, i: int, plane, eps: float) -> bool:
    """A shallow, alpha-edged relief framed by the next horizontal marking.

    In Wario Palace the sand, pitching mound and sun rays are successive
    draws. The raised middle of the mound fails the ordinary plane test,
    but its rim shares the floor and must draw after the translucent sand.
    """
    corners = [v for tri in m.draws[i].tris for v in tri]
    if not any(len(v) > 3 and v[3] is not None and v[3] < len(m.colors)
               and m.colors[v[3]][3] < 0.99 for v in corners):
        return False

    def points(draw):
        return [m.positions[v[0]] for tri in draw.tris for v in tri
                if v[0] is not None and v[0] < len(m.positions)]

    relief = points(m.draws[i])
    if not relief:
        return False
    x, y, z = zip(*relief)
    width = min(max(x) - min(x), max(z) - min(z))
    if abs(min(y) - plane[1]) > eps or max(y) - plane[1] > width * 0.05:
        return False
    # Exclude unrelated scenery and slopes between two field decals.
    u, _, v = zip(*points(m.draws[i + 1]))
    return all(min(b) <= min(a) and max(b) >= max(a)
               and abs(min(a) + max(a) - min(b) - max(b)) <= 2 * eps
               for a, b in [(x, u), (z, v)])


def decal_levels(m: "Mesh") -> list[int]:
    """How many earlier draws of this mesh already lie in each draw's own plane:
    0 for a surface, 1 upwards for the layers painted onto it."""
    if not m.positions or len(m.draws) < 2:
        return [0] * len(m.draws)
    extent = max(max(p[k] for p in m.positions) - min(p[k] for p in m.positions) for k in range(3))
    eps = max(extent, 1.0) * 1e-4
    planes: list = []
    out = []
    draws = [_plane_of(m, d, eps) if d.tris else None for d in m.draws]
    for i, pl in enumerate(draws):
        if pl is None and i and out[-1] and i + 1 < len(draws):
            following = draws[i + 1]
            if (following and following[0][1] > 0.99999 and planes[-1][0][1] > 0.99999
                    and abs(planes[-1][1] - following[1]) <= eps and _raised_inlay(m, i, following, eps)):
                pl = following
        level = 0
        if pl is not None:
            n, off = pl
            for pn, poff in planes:
                if abs(sum(n[k] * pn[k] for k in range(3))) > 0.9999 and abs(off - poff) <= eps:
                    level += 1
            planes.append(pl)
        out.append(level)
    return out


# ------------------------------------------------------------------ OBJ --

def to_obj(model: Model, mtl_name: str | None = None) -> str:
    lines = []
    if mtl_name:
        lines.append(f"mtllib {mtl_name}")
    vbase = nbase = tbase = 0
    for m in model.meshes:
        lines.append(f"o {m.name}")
        for x, y, z in m.positions:
            lines.append(f"v {x} {y} {z}")
        for x, y, z in m.normals:
            lines.append(f"vn {x} {y} {z}")
        for u, v in m.uvs:
            lines.append(f"vt {u} {1 - v}")
        for k, d in enumerate(m.draws):
            lines.append(f"g {m.name}_{k}")
            if d.texture is not None:
                lines.append(f"usemtl tex{d.texture}")
            for tri in d.tris:
                parts = []
                for p, n, t, *_col in tri:   # the colour index is not an OBJ concept
                    if p is None:
                        break
                    s = str(p + 1 + vbase)
                    if t is not None or n is not None:
                        s += "/" + (str(t + 1 + tbase) if t is not None else "")
                    if n is not None:
                        s += "/" + str(n + 1 + nbase)
                    parts.append(s)
                if len(parts) == 3:
                    lines.append("f " + " ".join(parts))
        vbase += len(m.positions)
        nbase += len(m.normals)
        tbase += len(m.uvs)
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------- glTF --

def skinned_mesh_index(model: Model, bones: list) -> int | None:
    """The mesh no bone carries and that actually draws: the body the skin file
    deforms. Attached parts such as hands hang off a bone instead."""
    attached = {b.geo for b in bones if b.geo is not None}
    return next((i for i, m in enumerate(model.meshes)
                 if i not in attached and m.positions and any(d.tris for d in m.draws)), None)


def to_glb(model: Model, textures: dict[int, bytes] | None = None, bones: list | None = None,
           skin_weights: dict | None = None, banks: list | None = None,
           tex_modes: dict[int, str] | None = None) -> bytes:
    """Build a binary glTF 2.0 with one primitive per draw and embedded PNG textures.

    With `bones` (from `parse_actor`, unposed model) the file carries the
    skeleton as a node hierarchy: rigid meshes hang from their bone, the
    skinned mesh (per-vertex `skin_weights`, bone indices in pre-order, see
    anim.py) gets a glTF skin, and each (label, Bank) in `banks` becomes a set
    of glTF animations named "label / sequence". Without bones the meshes are
    exported flat, as `apply_actor` left them.

    `tex_modes` says how each texture wants compositing (`gx.composite_kind`),
    which becomes the material's alphaMode; a draw lying in an earlier draw's
    plane is a decal and carries its layer in `extras.decal` (plus
    `extras.blend = "add"` for paint on a black ground), so a viewer can order
    and blend the stack the way the console's draw order did."""
    textures = textures or {}
    bufs = bytearray()
    views = []
    accessors = []
    meshes = []
    nodes = []
    images = []
    gtextures = []
    materials = []
    mat_for: dict[tuple, int] = {}
    tex_index: dict[int, int] = {}
    tex_modes = tex_modes or {}

    def add_view(blob: bytes, target: int | None = None) -> int:
        while len(bufs) % 4:
            bufs.append(0)
        views.append({"buffer": 0, "byteOffset": len(bufs), "byteLength": len(blob), **({"target": target} if target else {})})
        bufs.extend(blob)
        return len(views) - 1

    def add_accessor(view: int, count: int, ctype: int, atype: str, mn=None, mx=None) -> int:
        acc = {"bufferView": view, "componentType": ctype, "count": count, "type": atype}
        if mn is not None:
            acc["min"], acc["max"] = mn, mx
        accessors.append(acc)
        return len(accessors) - 1

    def gltf_texture(tex: int) -> int:
        if tex not in tex_index:
            images.append({"bufferView": add_view(textures[tex]), "mimeType": "image/png"})
            gtextures.append({"source": len(images) - 1, "sampler": 0})
            tex_index[tex] = len(gtextures) - 1
        return tex_index[tex]

    def material(tex: int | None, decal: int = 0, see_through: bool = False, glow: bool = False,
                 masked: tuple | None = None, polished: tuple | None = None) -> int:
        """`see_through` when the draw's own vertex colours carry alpha below 1:
        the game fades those polygons (the mown stripes on a field are painted at
        a third of full strength), which an OPAQUE material would throw away."""
        key = (tex, decal, see_through, glow, masked, polished)
        if key in mat_for:
            return mat_for[key]
        kind = tex_modes.get(tex, "opaque")
        name = f"tex{tex}" if tex is not None else "untextured"
        mat = {"name": name + (f"_decal{decal}" if decal else "") + ("_fade" if see_through else ""),
               "doubleSided": True,
               "pbrMetallicRoughness": {"metallicFactor": 0.0, "roughnessFactor": 1.0}}
        if see_through:
            mat["alphaMode"] = "BLEND"
        if tex is not None and tex in textures:
            mat["pbrMetallicRoughness"]["baseColorTexture"] = {"index": gltf_texture(tex)}
            # a gradient in the alpha only means "see through me" on a layer laid
            # over another surface. On a surface of its own it is part of how the
            # console shaded the texture, and blending it turns solid scenery
            # translucent - Wario Palace's statues are a greyscale atlas whose
            # palette is two thirds part-alpha.
            if kind == "alpha" or (kind in ("blend", "add") and decal):
                mat["alphaMode"] = "BLEND"
            elif kind == "mask" or (kind == "blend" and not see_through):
                mat["alphaMode"], mat["alphaCutoff"] = "MASK", 0.5
        extras = {}
        if decal:
            extras["decal"] = decal
        if (kind == "add" and decal) or glow:
            extras["blend"] = "add"
        elif tex is None and see_through:
            # no texture, only a white-to-clear vertex fade: a shaft of light (DK Jungle's
            # sun rays). How strong the game draws it is set in code; a third is a guess.
            extras["blend"] = "add"
            extras["dim"] = 0.35
        if masked:
            # Standard glTF still has the single-map fallback. Viewers that
            # know C3 can sample both originals, each with its own coordinates.
            extras["maskedLayer"] = {"mask": gltf_texture(masked[0]), "color": gltf_texture(masked[1])}
        if polished:
            overlay, lookup, strength = polished
            extras["polishedLayer"] = {"overlay": gltf_texture(overlay), "lookup": gltf_texture(lookup),
                                       "strength": strength}
        if extras:
            mat["extras"] = extras
        materials.append(mat)
        mat_for[key] = len(materials) - 1
        return mat_for[key]

    skinned_mesh = skinned_mesh_index(model, bones) if (bones and skin_weights) else None
    if skinned_mesh is not None:
        # a few vertices of every body sit in no skin table (18 of Mario's
        # 628); bound to the root they stretch to the origin as the body
        # moves, so give each the weights of its nearest weighted vertex
        m0 = model.meshes[skinned_mesh]
        covered = [v for v in range(len(m0.positions)) if v in skin_weights]
        if covered:
            fill: dict[int, list] = {}
            for v in range(len(m0.positions)):
                if v in skin_weights:
                    continue
                p = m0.positions[v]
                near = min(covered, key=lambda c: sum((m0.positions[c][k] - p[k]) ** 2 for k in range(3)))
                fill[v] = skin_weights[near]
            if fill:
                skin_weights = {**skin_weights, **fill}
    mesh_node_of: dict[int, int] = {}
    for mi, m in enumerate(model.meshes):
        prims = []
        levels = decal_levels(m)
        # light effects, which the console added to the scene: a flare (a
        # light-on-black texture that is not a decal on some surface) and a beam -
        # a white or pale-gradient texture on a draw whose vertex colours fade to
        # black, in a mesh with flares or one that is nothing but beams (solid
        # white trim shaded to black is common: Peach's castle). Mario Stadium's light towers, Toy Field's spotlights.
        # Drawn solid they are black blobs and grey cones.
        def fades(d) -> bool:
            cs = {v[3] for t in d.tris for v in t if len(v) > 3 and v[3] is not None and v[3] < len(m.colors)}
            return any(0.299 * m.colors[c][0] + 0.587 * m.colors[c][1] + 0.114 * m.colors[c][2] < 0.02 for c in cs)
        def solid(d) -> bool:
            """No vertex alpha: a white layer that fades out by alpha is a shadow laid on the field, not a beam."""
            return all(m.colors[v[3]][3] > 0.99 for t in d.tris for v in t if len(v) > 3 and v[3] is not None and v[3] < len(m.colors))
        flares = [tex_modes.get(d.texture) == "add" and not levels[i] for i, d in enumerate(m.draws)]
        pale = ("white", "beam")
        only_light = all(tex_modes.get(d.texture) in pale for d in m.draws)
        glows = [flares[i] and len(m.colors) > 1
                 or (tex_modes.get(d.texture) in pale and not levels[i] and solid(d) and fades(d)
                     and (any(flares) or (only_light and tex_modes.get(d.texture) == "beam")))
                 for i, d in enumerate(m.draws)]
        for di, d in enumerate(m.draws):
            vmap: dict[tuple, int] = {}
            pos, nrm, uv, uv1, col, idx = [], [], [], [], [], []
            masked = d.masked if d.masked and all(t in textures for t in d.masked) and m.uvs1 else None
            polished = (d.polished if d.polished and d.texture in textures and m.uvs1
                        and all(t in textures for t in d.polished[:2]) else None)
            joints, weights = [], []
            has_n = any(v[1] is not None for tri in d.tris for v in tri) and m.normals
            has_t = any(v[2] is not None for tri in d.tris for v in tri) and m.uvs
            # vertex colours carry the baked lighting; a single colour for the whole mesh is left out
            has_c = any(len(v) > 3 and v[3] is not None for tri in d.tris for v in tri) and len(m.colors) > 1
            for tri in d.tris:
                for key in tri:
                    if key[0] is None or key[0] >= len(m.positions):
                        idx.append(0)
                        continue
                    if key not in vmap:
                        vmap[key] = len(pos)
                        pos.append(m.positions[key[0]])
                        if mi == skinned_mesh:
                            ws = (skin_weights.get(key[0]) or [(0, 1.0)])[:4]
                            ws += [(0, 0.0)] * (4 - len(ws))
                            joints.append([b for b, _ in ws])
                            weights.append([w for _, w in ws])
                        if has_n:
                            n = m.normals[key[1]] if key[1] is not None and key[1] < len(m.normals) else (0.0, 1.0, 0.0)
                            nrm.append(n)
                        if has_t:
                            t = m.uvs[key[2]] if key[2] is not None and key[2] < len(m.uvs) else (0.0, 0.0)
                            uv.append(t)
                        if masked or polished:
                            uv1.append(m.uvs1[key[4]])
                        if has_c:
                            c = m.colors[key[3]] if key[3] is not None and key[3] < len(m.colors) else (1.0, 1.0, 1.0, 1.0)
                            col.append(c)
                    idx.append(vmap[key])
            if not pos:
                continue
            pblob = b"".join(struct.pack("<fff", *p) for p in pos)
            mn = [min(p[i] for p in pos) for i in range(3)]
            mx = [max(p[i] for p in pos) for i in range(3)]
            attrs = {"POSITION": add_accessor(add_view(pblob, 34962), len(pos), 5126, "VEC3", mn, mx)}
            if has_n:
                attrs["NORMAL"] = add_accessor(add_view(b"".join(struct.pack("<fff", *_unit(n)) for n in nrm), 34962), len(nrm), 5126, "VEC3")
            if has_t:
                attrs["TEXCOORD_0"] = add_accessor(add_view(b"".join(struct.pack("<ff", *t) for t in uv), 34962), len(uv), 5126, "VEC2")
            if masked or polished:
                coords = b"".join(struct.pack("<ff", *t) for t in uv1)
                attrs["TEXCOORD_1"] = add_accessor(add_view(coords, 34962), len(uv1), 5126, "VEC2")
            if has_c:
                attrs["COLOR_0"] = add_accessor(add_view(b"".join(struct.pack("<4f", *c) for c in col), 34962), len(col), 5126, "VEC4")
            if mi == skinned_mesh:
                attrs["JOINTS_0"] = add_accessor(add_view(b"".join(struct.pack("<4H", *j) for j in joints), 34962), len(joints), 5123, "VEC4")
                attrs["WEIGHTS_0"] = add_accessor(add_view(b"".join(struct.pack("<4f", *w) for w in weights), 34962), len(weights), 5126, "VEC4")
            iblob = b"".join(struct.pack("<I", i) for i in idx)
            faded = has_c and any(c[3] < 0.99 for c in col)
            prims.append({"attributes": attrs, "indices": add_accessor(add_view(iblob, 34963), len(idx), 5125, "SCALAR"),
                          "material": material(d.texture, levels[di], faded, glows[di], masked, polished), "mode": 4})
        if prims:
            meshes.append({"name": m.name, "primitives": prims})
            nodes.append({"mesh": len(meshes) - 1, "name": m.name})
            mesh_node_of[mi] = len(nodes) - 1

    scene_nodes = list(range(len(nodes)))
    skins = []
    animations = []
    if bones:
        scene_nodes, skins, animations = _rig(nodes, bones, mesh_node_of, skinned_mesh, banks or [],
                                              add_view, add_accessor, model.meshes)
    doc = {"asset": {"version": "2.0", "generator": "zzzzdat"}, "scene": 0,
           "scenes": [{"nodes": scene_nodes}], "nodes": nodes, "meshes": meshes,
           "materials": materials, "accessors": accessors, "bufferViews": views,
           "buffers": [{"byteLength": len(bufs)}],
           "samplers": [{"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497}]}
    if skins:
        doc["skins"] = skins
    if animations:
        doc["animations"] = animations
    if images:
        doc["images"] = images
        doc["textures"] = gtextures
    js = json.dumps(doc, separators=(",", ":")).encode()
    while len(js) % 4:
        js += b" "
    while len(bufs) % 4:
        bufs.append(0)
    total = 12 + 8 + len(js) + 8 + len(bufs)
    return (b"glTF" + struct.pack("<II", 2, total) + struct.pack("<I", len(js)) + b"JSON" + js
            + struct.pack("<I", len(bufs)) + b"BIN\0" + bytes(bufs))


def _rig(nodes: list, bones: list, mesh_node_of: dict, skinned_mesh, banks: list, add_view, add_accessor,
         model_meshes: list | None = None):
    """Append bone nodes (and a root that turns the actor upright) to `nodes`;
    return (scene root nodes, skins, animations). Bone node order is the
    pre-order traversal so skin joint indices need no remapping."""
    from .anim import FRAME_RATE, bone_order, is_static
    order = bone_order(bones)
    node_of: dict[int, int] = {}   # bone offset -> node index
    for b in order:
        node_of[b.offset] = len(nodes)
        nodes.append({"name": f"bone{b.id}", "translation": list(b.trans), "rotation": list(b.quat),
                      "scale": list(b.scale), "children": []})
    for b in order:
        pb = node_of.get(b.parent) if b.parent else None
        if pb is not None and b.inherit:
            nodes[pb]["children"].append(node_of[b.offset])
    flip = len(nodes)
    nodes.append({"name": "actor", "rotation": [1.0, 0.0, 0.0, 0.0], "children": []})  # 180 deg about X
    for b in order:
        pb = node_of.get(b.parent) if b.parent else None
        if pb is None or not b.inherit:
            nodes[flip]["children"].append(node_of[b.offset])
    by_id_all = {b.id: b for b in bones}
    for mi, ni in mesh_node_of.items():
        owner = next((b for b in order if b.geo == mi), None)
        att = model_meshes[mi].attach if model_meshes else None
        if att is not None and att in by_id_all:
            nodes[node_of[by_id_all[att].offset]]["children"].append(ni)
        elif owner and mi != skinned_mesh:
            nodes[node_of[owner.offset]]["children"].append(ni)
        else:
            nodes[flip]["children"].append(ni)
    for n in nodes:
        if "children" in n and not n["children"]:
            del n["children"]
    skins = []
    if skinned_mesh is not None and skinned_mesh in mesh_node_of:
        ibm = b"".join(_mtx_column_major(_invert(b.world)) for b in order)
        skins.append({"joints": [node_of[b.offset] for b in order], "skeleton": flip,
                      "inverseBindMatrices": add_accessor(add_view(ibm), len(order), 5126, "MAT4")})
        nodes[mesh_node_of[skinned_mesh]]["skin"] = 0
    by_id = {b.id: b for b in bones}
    animations = []
    for label, bank in banks:
        for seq in bank.sequences:
            if is_static(seq):
                continue          # a placeholder that holds the rest pose: nothing to play
            samplers, channels = [], []
            for tr in seq.tracks:
                b = by_id.get(tr.bone)
                if b is None or not tr.keys:
                    continue
                times = b"".join(struct.pack("<f", k.time / FRAME_RATE) for k in tr.keys)
                tacc = add_accessor(add_view(times), len(tr.keys), 5126, "SCALAR",
                                    [tr.keys[0].time / FRAME_RATE], [tr.keys[-1].time / FRAME_RATE])
                if tr.keys[0].quat is not None:
                    q = b"".join(struct.pack("<4f", *(k.quat or (0, 0, 0, 1))) for k in tr.keys)
                    samplers.append({"input": tacc, "output": add_accessor(add_view(q), len(tr.keys), 5126, "VEC4"),
                                     "interpolation": "STEP" if tr.quat_step else "LINEAR"})
                    channels.append({"sampler": len(samplers) - 1, "target": {"node": node_of[b.offset], "path": "rotation"}})
                if tr.keys[0].trans is not None:
                    t = b"".join(struct.pack("<3f", *(k.trans or (0, 0, 0))) for k in tr.keys)
                    samplers.append({"input": tacc, "output": add_accessor(add_view(t), len(tr.keys), 5126, "VEC3"),
                                     "interpolation": "STEP" if tr.trans_step else "LINEAR"})
                    channels.append({"sampler": len(samplers) - 1, "target": {"node": node_of[b.offset], "path": "translation"}})
                if tr.keys[0].scale is not None:
                    sc = b"".join(struct.pack("<3f", *(k.scale or (1, 1, 1))) for k in tr.keys)
                    samplers.append({"input": tacc, "output": add_accessor(add_view(sc), len(tr.keys), 5126, "VEC3"),
                                     "interpolation": "STEP" if tr.trans_step else "LINEAR"})
                    channels.append({"sampler": len(samplers) - 1, "target": {"node": node_of[b.offset], "path": "scale"}})
            if channels:
                animations.append({"name": f"{label} / {seq.name}" if label else seq.name, "samplers": samplers, "channels": channels})
    return [flip], skins, animations


def _mtx_column_major(m: list) -> bytes:
    return b"".join(struct.pack("<f", m[r][c]) for c in range(4) for r in range(4))


def _invert(m: list) -> list:
    """Inverse of an affine 4x4 (rows = [R|t] and [0 0 0 1])."""
    a = [row[:3] for row in m[:3]]
    det = (a[0][0] * (a[1][1] * a[2][2] - a[1][2] * a[2][1]) - a[0][1] * (a[1][0] * a[2][2] - a[1][2] * a[2][0])
           + a[0][2] * (a[1][0] * a[2][1] - a[1][1] * a[2][0]))
    if abs(det) < 1e-12:
        return [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
    inv = [[(a[1][1] * a[2][2] - a[1][2] * a[2][1]) / det, (a[0][2] * a[2][1] - a[0][1] * a[2][2]) / det, (a[0][1] * a[1][2] - a[0][2] * a[1][1]) / det],
           [(a[1][2] * a[2][0] - a[1][0] * a[2][2]) / det, (a[0][0] * a[2][2] - a[0][2] * a[2][0]) / det, (a[0][2] * a[1][0] - a[0][0] * a[1][2]) / det],
           [(a[1][0] * a[2][1] - a[1][1] * a[2][0]) / det, (a[0][1] * a[2][0] - a[0][0] * a[2][1]) / det, (a[0][0] * a[1][1] - a[0][1] * a[1][0]) / det]]
    t = [m[r][3] for r in range(3)]
    out = [inv[r] + [-sum(inv[r][k] * t[k] for k in range(3))] for r in range(3)]
    out.append([0.0, 0.0, 0.0, 1.0])
    return out


def _unit(n):
    x, y, z = n
    l = (x * x + y * y + z * z) ** 0.5
    return (x / l, y / l, z / l) if l > 1e-9 else (0.0, 1.0, 0.0)


# ---------------------------------------------------------------- actors --
# ACT (actor) sections share the 0x007B7960 version word with ANIM banks.
# Layout (Nintendo CharPipeline ACTLayout, offsets relative to the section):
#   0x00 version  0x04 u16 actorID, u16 totalBones  0x08 DSTree{offset 0xc, root 0x20}
#   0x10 geoPalette id  0x14 u16 skinFileID ...  bones from 0x20, 0x1c each:
#   u32 pControl, DSBranch{prev,next,parent,children}, u16 geoFileID (0xffff = none),
#   u16 boneID, u8 inheritanceFlag, u8 drawingPriority
# CTRLControl (0x34): u8 type flags (1 scale, 2 euler, 4 quat, 8 translation),
#   pad[3], Vec scale, Quaternion (x,y,z,w), Vec translation, pad.

ACT_VERSION = 0x007B7960


@dataclass
class Bone:
    offset: int
    id: int
    parent: int  # offset, 0 = root
    geo: int | None
    inherit: bool
    scale: tuple
    quat: tuple
    trans: tuple
    world: list | None = None
    children: int = 0  # offset of the first child (DSBranch), 0 = none
    next: int = 0      # offset of the next sibling, 0 = none


def is_actor(data: bytes, base: int) -> bool:
    if base + 0x20 > len(data):
        return False
    v, _a, off, root = struct.unpack_from(">IIII", data, base)
    # Wario Palace's and Toy Field's park actors carry a version word of 0, as
    # their GeoPalettes do...
    nb = struct.unpack_from(">H", data, base + 6)[0]
    sane = root == 0x20 and 0 < nb < 512 and base + 0x20 + nb * 0x1C <= len(data)
    if v == 0:
        # ...and a stale pointer where the 0xC belongs; the first bone's control offset vouches for it
        ctrl = struct.unpack_from(">I", data, base + 0x20)[0] if sane else 0
        return sane and 0x20 + nb * 0x1C <= ctrl < 0x10000 and base + ctrl + 44 <= len(data)
    return v == ACT_VERSION and off == 0xC and sane


def parse_actor(data: bytes, base: int) -> list[Bone] | None:
    if not is_actor(data, base):
        return None
    nb = struct.unpack_from(">H", data, base + 6)[0]
    bones = []
    for i in range(nb):
        off = 0x20 + i * 0x1C
        ctrl, _prev, nxt, parent, child, geo, bid, inh, _prio = struct.unpack_from(">IIIIIHHBB", data, base + off)
        typ = data[base + ctrl]
        scale = struct.unpack_from(">3f", data, base + ctrl + 4)
        quat = struct.unpack_from(">4f", data, base + ctrl + 16)
        trans = struct.unpack_from(">3f", data, base + ctrl + 32)
        if not typ & 1:
            scale = (1.0, 1.0, 1.0)
        if not typ & 4:
            quat = (0.0, 0.0, 0.0, 1.0)
        if not typ & 8:
            trans = (0.0, 0.0, 0.0)
        bones.append(Bone(off, bid, parent, None if geo == 0xFFFF else geo, bool(inh), scale, quat, trans,
                          children=child, next=nxt))
    _compute_world(bones)
    return bones


def _srt(b: Bone) -> list:
    x, y, z, w = b.quat
    sx, sy, sz = b.scale
    r = [[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
         [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
         [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]]
    m = [[r[i][0] * sx, r[i][1] * sy, r[i][2] * sz, b.trans[i]] for i in range(3)]
    m.append([0.0, 0.0, 0.0, 1.0])
    return m


def _mul(a: list, b: list) -> list:
    return [[sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def _compute_world(bones: list[Bone]) -> None:
    by_off = {b.offset: b for b in bones}

    def world(b: Bone) -> list:
        if b.world is None:
            local = _srt(b)
            p = by_off.get(b.parent) if b.parent else None
            b.world = _mul(world(p), local) if (p and b.inherit) else local
        return b.world

    for b in bones:
        world(b)


def skeleton_root(bones: list[Bone]) -> Bone | None:
    """The root bone that actually carries the hierarchy (has children)."""
    parents = {b.parent for b in bones if b.parent}
    roots = [b for b in bones if not b.parent]
    for r in roots:
        if r.offset in parents:
            return r
    return roots[0] if roots else None


def apply_actor(model: "Model", bones: list[Bone]) -> None:
    """Move each mesh into actor space using its bone's world matrix. Meshes no
    bone points at (skinned bodies such as mario_body) are already stored in
    actor space and are left alone."""
    for i, m in enumerate(model.meshes):
        b = next((b for b in bones if b.geo == i), None)
        if b:
            w = b.world
            m.positions = [_xform(w, p, 1.0) for p in m.positions]
            m.normals = [_unit(_xform(w, n, 0.0)) for n in m.normals]
        # actor space has the character standing along -Y; turn it upright
        # (180 degrees about X keeps the winding intact)
        m.positions = [(x, -y, -z) for x, y, z in m.positions]
        m.normals = [(x, -y, -z) for x, y, z in m.normals]


def _xform(m: list, v: tuple, w: float) -> tuple:
    x, y, z = v
    return tuple(m[i][0] * x + m[i][1] * y + m[i][2] * z + m[i][3] * w for i in range(3))
