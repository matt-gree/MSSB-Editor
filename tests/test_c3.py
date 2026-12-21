import math

from zzzzdat import c3


def _bone(offset, parent=0, scale=(1, 1, 1), quat=(0, 0, 0, 1), trans=(0, 0, 0), geo=None):
    return c3.Bone(offset, offset, parent, geo, True, scale, quat, trans)


def test_srt_identity():
    m = c3._srt(_bone(0x20))
    assert m == [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]


def test_quaternion_rotation_and_chain():
    s = math.sqrt(0.5)
    root = _bone(0x20, quat=(s, 0, 0, s))                 # +90 degrees about X
    child = _bone(0x3C, parent=0x20, trans=(0, 1, 0), scale=(2, 2, 2), geo=0)
    c3._compute_world(list((root, child)))
    x, y, z = c3._xform(child.world, (0, 0, 0), 1.0)
    # the child sits 1 unit up its parent's Y, which the root rotates onto +Z
    assert abs(x) < 1e-6 and abs(y) < 1e-6 and abs(z - 1) < 1e-6
    # and its scale is inherited
    px, py, pz = c3._xform(child.world, (1, 0, 0), 0.0)
    assert abs(px - 2) < 1e-6


def test_apply_actor_moves_only_referenced_meshes():
    s = math.sqrt(0.5)
    root = _bone(0x20, quat=(s, 0, 0, s))
    head = _bone(0x3C, parent=0x20, scale=(0.5, 0.5, 0.5), trans=(0, 0, 3), geo=1)
    bones = [root, head]
    c3._compute_world(bones)
    body = c3.Mesh("body", [(0.0, -1.0, 0.0)], [(0.0, 1.0, 0.0)], [], [])
    hd = c3.Mesh("head", [(2.0, 0.0, 0.0)], [(1.0, 0.0, 0.0)], [], [])
    model = c3.Model([body, hd])
    c3.apply_actor(model, bones)
    # skinned body: untouched apart from the upright flip
    assert body.positions[0] == (0.0, 1.0, -0.0)
    # head: scaled, translated, rotated by the chain, then flipped upright
    hx, hy, hz = hd.positions[0]
    assert abs(hx - 1.0) < 1e-6 and abs(hy - 3.0) < 1e-6 and abs(hz) < 1e-6


def test_vertex_layout():
    lay = c3._vertex_layout(0x00002C3C)
    assert lay["stride"] == 7 and lay["pos"] == (0, 2) and lay["norm"] == (2, 2) and lay["uv"] == (4, 2)


def test_primitives_strip_and_quads():
    lay = {"stride": 1, "pos": (0, 1), "norm": (0, 0), "uv": (0, 0)}
    data = bytes([0x98, 0, 4, 0, 1, 2, 3, 0x80, 0, 4, 4, 5, 6, 7, 0x00, 0x61, 1, 2, 3, 4])
    tris = c3._primitives(data, 0, len(data), lay)
    assert len(tris) == 2 + 2
    assert tris[0][0][0] == 0 and tris[1][0][0] == 3   # strip alternates winding: (0,1,2), (3,2,1)
    assert tris[2][0][0] == 4 and tris[3][0][0] == 6   # quad split


def test_glb_is_valid_container():
    m = c3.Model([c3.Mesh("tri", [(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 0), (1, 0), (0, 1)],
                          [c3.Draw(None, [((0, None, 0), (1, None, 1), (2, None, 2))])])])
    glb = c3.to_glb(m)
    assert glb[:4] == b"glTF"
    assert int.from_bytes(glb[8:12], "little") == len(glb)
    assert b'"POSITION"' in glb and b'"TEXCOORD_0"' in glb
    # the parser's index tuples carry a colour index too, which OBJ has no place for
    obj = c3.to_obj(m)
    assert obj.count("\nv ") == 3 and "f 1/1 2/2 3/3" in obj


def _flat_mesh(heights):
    """One horizontal quad per height, each drawn over its own four positions."""
    positions, draws = [], []
    for tex, y in enumerate(heights):
        b = len(positions)
        positions += [(0.0, y, 0.0), (10.0, y, 0.0), (10.0, y, 10.0), (0.0, y, 10.0)]
        v = [(b + i, None, None, None) for i in range(4)]
        draws.append(c3.Draw(tex, [(v[0], v[1], v[2]), (v[0], v[2], v[3])]))
    return c3.Mesh("m", positions, [], [], draws)


def test_decal_levels_stack_coplanar_draws():
    """Markings painted into a surface share its plane; the depth buffer cannot
    separate them, so the writer records which layer each one is."""
    assert c3.decal_levels(_flat_mesh([0.0, 0.0, 0.0])) == [0, 1, 2]
    assert c3.decal_levels(_flat_mesh([0.0, 5.0, 9.0])) == [0, 0, 0]
    # a plane is matched whichever way the later draw is wound
    m = _flat_mesh([0.0, 0.0])
    m.draws[1].tris = [tuple(reversed(t)) for t in m.draws[1].tris]
    assert c3.decal_levels(m) == [0, 1]


def test_glb_materials_carry_the_composite_mode():
    import json
    import struct
    m = _flat_mesh([0.0, 0.0])
    png = b"\x89PNG\r\n\x1a\n"        # the writer only embeds the bytes, it does not read them
    glb = c3.to_glb(c3.Model([m]), {0: png, 1: png}, tex_modes={0: "opaque", 1: "add"})
    n = struct.unpack_from("<I", glb, 12)[0]
    doc = json.loads(glb[20:20 + n])
    base, decal = doc["materials"]
    assert "extras" not in base and base.get("alphaMode", "OPAQUE") == "OPAQUE"
    assert decal["extras"] == {"decal": 1, "blend": "add"} and decal["alphaMode"] == "BLEND"
    assert len(doc["images"]) == 2      # one per texture, not one per material


def test_independent_texture_coordinates():
    import json
    import struct
    # Same first corner except for its UV1 index on the second triangle.
    layout = c3._vertex_layout(0x3ccc)
    corners = [(0, 0, 0, 0), (1, 0, 1, 1), (2, 0, 2, 2),
               (0, 0, 0, 3), (2, 0, 2, 2), (1, 0, 1, 1)]
    data = b"\x90\x00\x06" + b"".join(struct.pack(">4H", *c) for c in corners)
    tris = c3._primitives(data, 0, len(data), layout)
    assert tris[1][0] == (0, None, 0, 0, 3)
    mesh = c3.Mesh("test", [(0, 0, 0), (1, 0, 0), (0, 0, 1)], [], [(0, 0), (1, 0), (0, 1)],
                   [c3.Draw(2, tris, masked=(0, 1))], uvs1=[(0, 0), (2, 0), (0, 2), (4, -1)])
    glb = c3.to_glb(c3.Model([mesh]), {0: b"mask", 1: b"colour", 2: b"fallback"}, tex_modes={2: "alpha"})
    end = 20 + struct.unpack_from("<I", glb, 12)[0]
    doc = json.loads(glb[20:end])
    prim = doc["meshes"][0]["primitives"][0]
    uv1 = doc["accessors"][prim["attributes"]["TEXCOORD_1"]]
    assert uv1["count"] == 4
    offset = doc["bufferViews"][uv1["bufferView"]]["byteOffset"]
    assert struct.unpack_from("<ff", glb, end + 8 + offset + 24) == (4, -1)
    mat = doc["materials"][prim["material"]]
    assert mat["extras"]["maskedLayer"] == {"mask": 1, "color": 2}
    assert mat["pbrMetallicRoughness"]["baseColorTexture"]["index"] == 0


def test_feathered_relief_between_decals_retains_draw_order():
    m = _flat_mesh([0.0] * 4)
    m.positions[8] = (0, 0.23, 0)
    assert c3.decal_levels(m) == [0, 1, 0, 2]  # solid geometry writes its own depth
    m.colors = [(1, 1, 1, 0.8)]
    m.draws[2].tris = [tuple((*v[:3], 0) for v in tri) for tri in m.draws[2].tris]
    assert c3.decal_levels(m) == [0, 1, 2, 3]
    m.positions[12:16] = [(x + 1, y, z) for x, y, z in m.positions[12:16]]
    assert c3.decal_levels(m) == [0, 1, 0, 2]  # unrelated decal
    m.positions[12:16] = m.positions[:4]
    m.positions[8] = (0, 5, 0)
    assert c3.decal_levels(m) == [0, 1, 0, 2]


def test_polished_layer_keeps_separate_uv_and_reflection_strength():
    import json
    import struct

    tri = tuple((i, 0, i, 0, 2-i) for i in range(3))
    draws = [c3.Draw(4, [tri], tev=0x71, polished=(1, 35, weight)) for weight in (35, 50)]
    mesh = c3.Mesh("gold", [(0, 0, 0), (1, 0, 0), (0, 0, 1)], [(0, 1, 0)],
                   [(0, 0), (1, 0), (0, 1)], draws, uvs1=[(0, 0), (0, 0.5), (0.5, 0)])
    glb = c3.to_glb(c3.Model([mesh]), {4: b"gold", 1: b"shade", 35: b"reflection"})
    doc = json.loads(glb[20:20 + struct.unpack_from("<I", glb, 12)[0]])
    assert len(doc["images"]) == 3
    for prim, strength in zip(doc["meshes"][0]["primitives"], (35, 50), strict=True):
        assert "TEXCOORD_1" in prim["attributes"]
        mat = doc["materials"][prim["material"]]
        assert mat["extras"]["polishedLayer"] == {"overlay": 1, "lookup": 2, "strength": strength}
        assert mat.get("alphaMode", "OPAQUE") == "OPAQUE"
