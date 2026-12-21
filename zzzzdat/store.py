"""High-level access: index + archive + decompression + extraction."""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from pathlib import Path

from . import anim, c3, catalog, chars, collision, dae, dolphin, dsp, formats, gx, handpose, layout, musyx, names, song
from .paths import EXTRACT_DIR as _EXTRACT_DIR  # noqa: F401
from .descriptors import (INDEX_PATH, Entry, build_index, coverage, index_path_for, load_index, load_known_names,
                          load_meta, read_dol, save_index, scan_adgc, scan_unreferenced, verify_entries)
from .disc import Archive, Game, current_game, find_archive
from .paths import EXTRACT_DIR, INDEX_DIR
from .lzss import decompress

KNOWN_NAMES_PATH = INDEX_DIR / "known_names.json"

EXT_BY_KIND = {"hvqm4": "h4m", "dsp-adpcm": "adpcm", "textures": "tex", "container": "bin", "musyx": "grp", "songs": "arr", "text": "txt",
               "anim": "anm", "adgc": "adgc", "geopalette": "geo", "dtk-adpcm": "adp", "unknown": "bin", "": "bin"}
DISC_ID_BASE = 10000
CLONE_ID_BASE = 20000


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.+-]+", "_", s).strip("_")[:60]


class Store:
    def __init__(self, index_path: Path | None = None, archive: Archive | None = None, game: Game | None = None):
        self.game = game or current_game()
        self.version = self.game.version
        self.archive = archive or find_archive(self.game)
        self.index_path = Path(index_path) if index_path else index_path_for(self.version)
        self.meta = load_meta(self.index_path)
        self.layout = self.resolve_layout()
        layout.use(self.layout)
        self.entries: list[Entry] = load_index(self.index_path) if self.index_path.exists() else []
        self.apply_overrides()
        self.entries += self.disc_entries()
        runs = catalog.ref_runs(self.entries)
        for e in self.entries:
            if not e.category:   # an index written before categories existed
                e.category = catalog.categorise(e, None, runs)
        self.by_id = {e.id: e for e in self.entries}
        self.paths = names.asset_paths(self.entries)
        self._data: OrderedDict[int, bytes] = OrderedDict()
        self._info: dict[int, formats.FileInfo] = {}
        self._wav: OrderedDict[tuple, bytes] = OrderedDict()
        self._glb: OrderedDict[tuple, bytes] = OrderedDict()
        # one lock per entry so concurrent requests never decode the same
        # entry twice, without serialising unrelated work behind one lock
        self._locks: dict[int, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._cache_lock = threading.Lock()
        self.refine_kinds()

    # ------------------------------------------------------------- build --
    def resolve_layout(self) -> "layout.Layout":
        """This build's table addresses: the ones the index was built with when
        it has them, otherwise found in the DOL now (a second of work, cached
        into the index the next time it is built)."""
        key = self.version.key if self.version else layout.US.key
        saved = self.meta.get("layout")
        if saved:
            l = layout.Layout.from_dict(saved)
            if l.key == key and l.resolved:
                return l
        dol = read_dol(self.game)
        if not dol:
            return layout.Layout(key=key)
        try:
            return layout.resolve(dol, self.archive.size, self.archive, key=key)
        except Exception:
            return layout.Layout(key=key)

    @property
    def indexed(self) -> bool:
        """Whether this build's ZZZZ.dat has been indexed yet. A version the
        user has just pointed at has not (the disc's own files -- the streamed
        music -- are listed without an index, so `entries` is not the test)."""
        return any(e.archive == "ZZZZ.dat" for e in self.entries)

    @property
    def index_stale(self) -> bool:
        """The index does not describe the game in front of it, so its offsets
        cannot be trusted. Either it was built from a bigger ZZZZ.dat (a dump
        the editor has appended to is fine; a smaller archive is trouble), or
        its tables are not where this executable keeps them -- which is how a
        folder that kept no disc header, and so could not be told apart from
        the American build, gives itself away."""
        was = self.meta.get("archive_size")
        if was and self.archive.size < was:
            return True
        if not self.layout.resolved:
            return False
        saved = self.meta.get("layout") or (layout.US.to_dict() if self.index_path == INDEX_PATH else None)
        return bool(saved) and saved.get("subfiles_va") != self.layout.subfiles_va

    @property
    def dolphin_id(self) -> str:
        """The disc id Dolphin names this build's texture folder after."""
        return self.version.game_id if self.version else "GYQE01"

    def lock_for(self, e: Entry) -> threading.Lock:
        with self._locks_guard:
            lk = self._locks.get(e.id)
            if lk is None:
                lk = self._locks[e.id] = threading.Lock()
            return lk

    def refresh_disc_entries(self) -> None:
        """Re-read the dump's .adp files (after a music install/restore)."""
        self.entries = [e for e in self.entries if e.archive != "disc"] + self.disc_entries()
        self.by_id = {e.id: e for e in self.entries}
        for k in [k for k in self._data if k >= DISC_ID_BASE]:
            del self._data[k]
        for k in [k for k in self._info if k >= DISC_ID_BASE]:
            del self._info[k]
        for k in [k for k in self._wav if k[0] >= DISC_ID_BASE]:
            del self._wav[k]

    def apply_overrides(self) -> None:
        """Entries replaced by the editor live somewhere else in this game's
        ZZZZ.dat than the shipped index says; cloned character slots have
        descriptors pointing at other characters' files (see clone.py)."""
        from .edit import load_overrides
        ov = load_overrides(self.game)
        for e in self.entries:
            cur = ov.get(str(e.id))
            if cur:
                e.offset, e.disc_size, e.size = cur["offset"], cur["disc_size"], cur["size"]
        self._clone_ids: set[int] = set()
        self.apply_clones()

    def refine_kinds(self) -> None:
        """Kinds an older index did not know: the character stat file is the
        one 18,144-byte entry among the "unknown" ones, cheap to check here
        rather than waiting for the index to be rebuilt."""
        from . import presets
        for e in self.entries:
            if e.kind == "unknown" and e.size == presets.SIZE and e.archive == "ZZZZ.dat":
                try:
                    if presets.is_roster(self.data(e)):
                        e.kind = "roster"
                except Exception:
                    pass

    def apply_clones(self) -> None:
        """Reflect cloned slots in the index: the slot's own files lose their
        references, shared files gain the slot's references, copied files
        become new entries (ids from CLONE_ID_BASE) and in-place copies take
        the source's description."""
        import copy as _copy
        from .clone import _ref
        from .edit import load_journal
        clones = load_journal(self.game).get("_clones", {})
        if not clones:
            return
        by_off = {e.offset: e for e in self.entries if e.archive == "ZZZZ.dat"}
        by_ref = {}
        for e in self.entries:
            for r in e.refs:
                by_ref[r.split(" ")[0]] = e
        new_entries = []
        for tgt, rec in clones.items():
            tgt = int(tgt)
            def ref_of(x):
                return x["ref"] if "ref" in x else _ref(int(x["va"], 16))
            for x in rec["copied"] + rec["shared"]:
                key = ref_of(x).split(" ")[0]
                e = by_ref.get(key)
                if e:
                    e.refs = [r for r in e.refs if not r.startswith(key)]
            for x in rec["shared"]:
                src = by_off.get(x["src"])
                if src:
                    src.refs.append(ref_of(x))
            for n, x in enumerate(rec["copied"]):
                src = by_off.get(x["src"])
                e = _copy.copy(src) if src else Entry(0, x["offset"], x["disc_size"], x["size"], 4, 11, 4)
                e.id = CLONE_ID_BASE + tgt * 64 + n
                e.offset, e.disc_size, e.size = x["offset"], x["disc_size"], x["size"]
                e.refs = [ref_of(x)]
                e.name = f"{e.offset:08x}"
                new_entries.append(e)
                self._clone_ids.add(e.id)
            for x in rec["inplace"]:
                e = by_ref.get(f"dol:.data:{int(x['va'], 16):#x}")
                src = by_off.get(x["src"])
                if e:
                    if src:
                        e.kind, e.ntex, e.nsec, e.naud, e.label, e.names, e.thumb = src.kind, src.ntex, src.nsec, src.naud, src.label, src.names, src.thumb
                    e.disc_size, e.size = x["disc_size"], x["size"]
                    self._clone_ids.add(e.id)
        self.entries += new_entries

    def modified_ids(self) -> list[int]:
        from .edit import load_overrides
        return [int(k) for k in load_overrides(self.game)] + sorted(getattr(self, "_clone_ids", ()))

    def forget(self, e: Entry) -> None:
        """Drop cached data/info for an entry after it changed on disk."""
        self._data.pop(e.id, None)
        self._info.pop(e.id, None)
        from .thumbs import cache_dir, thumb_dir
        for p in cache_dir(self.game).glob(f"{e.id}_*.png"):
            p.unlink(missing_ok=True)
        (thumb_dir(self.game) / f"{e.id}.png").unlink(missing_ok=True)
        for k in [k for k in self._wav if k[0] == e.id]:
            del self._wav[k]
        for k in [k for k in self._glb if k[0] == e.id]:
            del self._glb[k]

    def disc_entries(self) -> list[Entry]:
        """The streamed .adp music files on the disc, as synthetic entries
        (archive 'disc'). Read from the ISO or from orig/GYQE01/files/."""
        out = []
        # Extracted folder first (it holds installed custom music), else the ISO.
        files = self.game.list_files("snd/")
        for i, (path, size) in enumerate(sorted(files.items())):
            if not path.endswith(".adp"):
                continue
            e = Entry(DISC_ID_BASE + i, 0, size, size, 0, 0, 0, name=path, refs=[f"disc:{path}"],
                      archive="disc", kind="dtk-adpcm", label=path.rsplit("/", 1)[-1], naud=1)
            out.append(e)
        return out

    # ------------------------------------------------------------ lookup --
    def get(self, id_or_name) -> Entry:
        if isinstance(id_or_name, int) or str(id_or_name).isdigit():
            e = self.by_id.get(int(id_or_name))
            if e:
                return e
        for e in self.entries:
            if e.name == id_or_name or e.name == str(id_or_name).lower().lstrip("0x").zfill(8):
                return e
        raise KeyError(f"no entry {id_or_name!r}")

    def zzzz_entries(self) -> list[Entry]:
        return [e for e in self.entries if e.archive == "ZZZZ.dat"]

    # -------------------------------------------------------------- bytes --
    def raw(self, e: Entry) -> bytes:
        if e.archive == "disc":
            data = self.game.read_file(e.name)
            if data is None:
                raise KeyError(f"{e.name} is not in the game")
            return data
        if e.archive != "ZZZZ.dat":
            loc = self.game.file(e.archive)
            if not loc:
                raise KeyError(f"{e.archive} is not in the game")
            p, off, _ = loc
            with open(p, "rb") as f:
                f.seek(off + e.offset)
                return f.read(e.disc_size)
        return self.archive.read(e.offset, e.disc_size)

    def data(self, e: Entry) -> bytes:
        """Decompressed contents (cached for the last few files)."""
        with self._cache_lock:
            if e.id in self._data:
                self._data.move_to_end(e.id)
                return self._data[e.id]
        with self.lock_for(e):
            with self._cache_lock:
                if e.id in self._data:
                    return self._data[e.id]
            raw = self.raw(e)
            out = bytes(decompress(raw, e.lookback_bits, e.repeat_bits, e.size)) if e.compressed else raw[:e.size]
            if len(out) <= 32 << 20:
                with self._cache_lock:
                    self._data[e.id] = out
                    while len(self._data) > 24:
                        self._data.popitem(last=False)
            return out

    def info(self, e: Entry) -> formats.FileInfo:
        fi = self._info.get(e.id)
        if fi is None:
            fi = formats.dtk_info(e.size) if e.archive == "disc" else formats.identify(self.data(e))
            self._info[e.id] = fi
        return fi

    # -------------------------------------------------------------- text --
    def text_bank0(self) -> "Entry | None":
        """The text table the engine reads its own font data from."""
        from . import text
        for e in self.entries:
            if e.kind == "text" and e.archive == "ZZZZ.dat" and text.is_bank0(text.codes_of(self.data(e))):
                return e
        return None

    def _neighbour_by_ref(self, e: "Entry", delta: int) -> "Entry | None":
        """The entry whose descriptor sits `delta` bytes from this one's in the same table."""
        for r in e.refs:
            head = r.split(" ")[0]
            parts = head.split(":")
            if len(parts) != 3 or parts[0] in ("scan", "disc"):
                continue
            want = f"{parts[0]}:{parts[1]}:{int(parts[2], 16) + delta:#x}"
            for o in self.entries:
                if any(x.split(" ")[0] == want for x in o.refs):
                    return o
        return None

    def font(self) -> "textrender.Font | None":
        """The text engine's font: pages, icons, metrics, remap. Built once."""
        from . import text, textrender
        from .descriptors import read_dol
        if "_font" in self.__dict__:
            return self.__dict__["_font"]
        font = None
        bank0 = self.text_bank0()
        pages_e = self._neighbour_by_ref(bank0, -0x10) if bank0 else None
        icons_e = self._neighbour_by_ref(bank0, 0x10) if bank0 else None
        dol = read_dol(self.game) if bank0 else b""
        metrics = textrender.Metrics.find(dol) if dol else None
        if bank0 and pages_e and icons_e and metrics:
            def images(e):
                data = self.data(e)
                out = []
                for _sec, t in self.info(e).all_textures():
                    out.append(textrender.Image(t.width, t.height, bytearray(t.decode_rgba(data))))
                return out
            pages, icons = images(pages_e), images(icons_e)
            strings = text.codes_of(self.data(bank0))
            if len(pages) >= 4 and len(icons) >= 9:
                font = textrender.Font(pages[:4], icons[:9], metrics, text.remap_table(strings), strings[1], strings[5][0] & 0x7FFF)
        self.__dict__["_font"] = font
        return font

    def text_png(self, e: "Entry", n: int, style: int = 0, colour: int = 0xFFFFFFFF) -> bytes:
        from . import text, textrender
        font = self.font()
        if font is None:
            raise ValueError("the font pages or metrics for this build were not found")
        codes = text.codes_of(self.data(e))[n]
        return textrender.render(font, codes, style, colour).png()

    def text_search(self, q: str, limit: int = 200) -> list[dict]:
        """Strings containing q (case-insensitive) across every text table."""
        from . import text
        ql = q.lower()
        out = []
        for e in self.entries:
            if e.kind != "text" or e.archive != "ZZZZ.dat":
                continue
            for n, codes in enumerate(text.codes_of(self.data(e))):
                t = text.plain(codes)
                if ql in t.lower():
                    out.append({"entry": e.id, "n": n, "text": t})
                    if len(out) >= limit:
                        return out
        return out

    # ------------------------------------------------------------ images --
    def texture_png(self, e: Entry, n: int) -> bytes:
        """A texture as PNG, cached on disk per game."""
        from .thumbs import cache_dir
        p = cache_dir(self.game) / f"{e.id}_{n}.png"
        if p.exists() and e.id not in self.modified_ids():
            return p.read_bytes()
        sec, t = self.info(e).all_textures()[n]
        png = t.decode_png(self.data(e))
        try:
            p.write_bytes(png)
        except OSError:
            pass
        return png

    def thumb_png(self, e: Entry, build: bool = False) -> bytes | None:
        """Thumbnail from this game's cache; None until the background build
        has produced it (unless `build`, used when a single card is opened)."""
        from .thumbs import make_thumb_png, thumb_dir
        if not e.ntex:
            return None
        p = thumb_dir(self.game) / f"{e.id}.png"
        if p.exists():
            return p.read_bytes()
        if not build:
            return None
        texs = self.info(e).all_textures()
        png = make_thumb_png(self.data(e), texs[min(e.thumb, len(texs) - 1)][1])
        try:
            p.write_bytes(png)
        except OSError:
            pass
        return png

    def forget_memory(self, e: Entry) -> None:
        self._data.pop(e.id, None)
        self._info.pop(e.id, None)

    # -------------------------------------------------------------- audio --
    def wav(self, e: Entry, n: int = 0, max_seconds: float | None = None) -> bytes:
        """Decode audio stream `n` of an entry to a WAV file (cached)."""
        key = (e.id, n, max_seconds)
        if key in self._wav:
            self._wav.move_to_end(key)
            return self._wav[key]
        streams = self.info(e).audio
        if n >= len(streams):
            raise KeyError(f"entry {e.id} has no audio stream {n}")
        st = streams[n]
        data = self.data(e)
        if st["kind"] == "dtk-adpcm":
            w = dsp.dtk_wav(data, max_seconds)
        elif st["kind"] == "musyx":
            g = self.info(e).musyx
            w = musyx.wav(data, g, g.samples[st["pos"]], max_seconds)
        else:
            _, w = dsp.decode_stream(data, st["pos"], max_seconds)
        self._wav[key] = w
        while len(self._wav) > 8:
            self._wav.popitem(last=False)
        return w

    def stereo_wav(self, e: Entry, n: int) -> bytes:
        """Samples `n` and `n + 1` interleaved as one stereo WAV: the music the
        MusyX groups carry is stored as separate left and right samples."""
        streams = self.info(e).audio
        if n + 1 >= len(streams):
            raise KeyError(f"entry {e.id} has no sample {n + 2} to pair with {n + 1}")
        import struct as _struct
        left, right = self.wav(e, n), self.wav(e, n + 1)
        rate = streams[n]["rate"]
        lp, rp = left[44:], right[44:]
        m = min(len(lp), len(rp)) // 2
        out = bytearray(m * 4)
        out[0::4] = lp[0:m * 2:2]
        out[1::4] = lp[1:m * 2:2]
        out[2::4] = rp[0:m * 2:2]
        out[3::4] = rp[1:m * 2:2]
        return dsp.wav(bytes(out), rate, 2)

    # -------------------------------------------------------------- models --
    def models(self, e: Entry) -> list[dict]:
        """Summaries of every parseable GeoPalette section in an entry."""
        out = []
        fi = self.info(e)
        data = self.data(e)
        for s in fi.sections:
            if s.kind != "geopalette":
                continue
            m = c3.parse_geopalette(data, s.offset)
            if not m or not m.triangle_count:
                continue
            out.append({"section": s.index, "offset": s.offset, "meshes": [mm.name for mm in m.meshes],
                        "triangles": m.triangle_count,
                        "textures": sorted({d.texture for mm in m.meshes for d in mm.draws if d.texture is not None})})
        return out

    def poses(self, e: Entry, section: int | None = None) -> handpose.Poses | None:
        """The hand-pose vertex sets of a hand container (its 0x40001 section)."""
        data = self.data(e)
        secs = self.info(e).sections
        geo = next((s for s in secs if s.kind == "geopalette" and (section is None or s.index == section)), None)
        ps = next((s for s in secs if s.magic == handpose.POSE_VERSION), None)
        if geo is None or ps is None:
            return None
        m = c3.parse_geopalette(data, geo.offset)
        rest = m.meshes[0].positions if m and m.meshes else None
        hp = handpose.parse_poses(data, ps.offset, rest)
        if hp and m and m.meshes:
            hp.groups = [sorted({t[0] for tri in d.tris for t in tri}) for d in m.meshes[0].draws]
        return hp

    def model(self, e: Entry, section: int, posed: bool = True, pose: int | None = None) -> c3.Model:
        data = self.data(e)
        secs = self.info(e).sections
        s = secs[section]
        m = c3.parse_geopalette(data, s.offset)
        if not m:
            raise KeyError(f"section {section} of entry {e.id} is not a GeoPalette")
        if pose is not None and m.meshes:
            hp = self.poses(e, section)
            if hp and 0 <= pose < hp.count and hp.vertices == len(m.meshes[0].positions):
                m.meshes[0].positions = list(hp.blocks[pose])
        if posed:
            bones = self.actor_for(e, section)
            if bones:
                c3.apply_actor(m, bones)
        return m

    def actor_for(self, e: Entry, section: int) -> list[c3.Bone] | None:
        """The skeleton that poses GeoPalette `section`. A pack lists its actors
        in the same order as its GeoPalettes (a stadium: the park's, then the
        sky's), so the n-th actor goes with the n-th GeoPalette when the counts
        match; otherwise the nearest preceding actor, or any actor in the file
        (the prototype packs put it after the geometry)."""
        data = self.data(e)
        secs = self.info(e).sections
        acts = [s for s in secs if s.magic in (c3.ACT_VERSION, 0) and c3.is_actor(data, s.offset)]
        geos = [s for s in secs if s.kind == "geopalette"]
        pick = None
        if acts and len(acts) == len(geos) and any(g.index == section for g in geos):
            pick = acts[[g.index for g in geos].index(section)]
        else:
            order = list(reversed(secs[:section])) + secs[section + 1:]
            pick = next((s for s in order if s.magic in (c3.ACT_VERSION, 0) and c3.is_actor(data, s.offset)), None)
        return c3.parse_actor(data, pick.offset) if pick else None

    @staticmethod
    def _masked_layers(m: c3.Model, texs, data, pngs: dict, modes: dict) -> None:
        """Draws whose first stage is a greyscale mask on black and whose second
        stage is the picture (DK Jungle's grass patches: a white blob masks the
        grass texture onto the dirt). Drawn as it stands the mask is a black
        square with a white cloud in it; here the two stages become one
        texture - the picture's colours, the mask's brightness as alpha."""
        made: dict[tuple, int] = {}
        for mm in m.meshes:
            for d in mm.draws:
                if d.polished or d.overlay is None or d.texture is None or not (d.texture < len(texs) and d.overlay < len(texs)):
                    continue
                # C3 DisplayObject.c reads mode nibbles low to high. 0xCA
                # takes alpha from an intensity map and colour from UV1.
                # Wide rings can consist almost entirely of opaque texels.
                tiled = ((d.tev & 0xff) == 0xca
                         and texs[d.texture][1].fmt in (0, 1) and mm.uvs1
                         and all(len(v) > 4 and v[4] is not None and v[4] < len(mm.uvs1)
                                 for tri in d.tris for v in tri))
                key = (d.texture, d.overlay, bool(tiled))
                if key not in made:
                    mt, pt = texs[d.texture][1], texs[d.overlay][1]
                    mask = mt.decode_rgba(data)
                    n = len(mask) // 4
                    grey = all(abs(mask[i] - mask[i + 1]) < 12 and abs(mask[i] - mask[i + 2]) < 12 for i in range(0, len(mask), 4))
                    black = sum(1 for i in range(0, len(mask), 4) if mask[i] < 16)
                    # an all-black first stage is a black object with a reflection over it (the Chain Chomp), not a mask
                    if not tiled and (not grey or black < n * 0.25 or max(mask[0::4]) < 128
                                      or modes.get(d.texture) not in ("opaque", "add", "beam")):
                        made[key] = -1
                    else:
                        pic = pt.decode_rgba(data)
                        out = bytearray(n * 4)
                        for y in range(mt.height):
                            py = y * pt.height // mt.height
                            for x in range(mt.width):
                                o = (y * mt.width + x) * 4
                                q = (py * pt.width + x * pt.width // mt.width) * 4
                                out[o:o + 3] = pic[q:q + 3]
                                out[o + 3] = mask[o]
                        made[key] = max(max(pngs, default=0) + 1, len(texs) + len([v for v in made.values() if v >= 0]))
                        pngs[made[key]] = gx.to_png(mt.width, mt.height, bytes(out))
                        modes[made[key]] = "alpha"
                if made[key] >= 0:
                    if tiled:
                        if d.overlay not in pngs:
                            picture = texs[d.overlay][1]
                            pngs[d.overlay] = gx.to_png(picture.width, picture.height, picture.decode_rgba(data))
                        d.masked = (d.texture, d.overlay)
                    d.texture, d.overlay = made[key], None

    # -------------------------------------------------------------- songs --
    def midi(self, e: Entry, n: int) -> bytes:
        songs = song.parse_songs(self.data(e))
        if n >= len(songs):
            raise KeyError(f"entry {e.id} has no song {n}")
        return song.to_midi(songs[n], f"{self.file_name(e).rsplit('.', 1)[0]} song {n + 1}")

    def instrument_bank(self):
        """The MusyX song group (type 0) that sequenced songs play on, parsed once."""
        if getattr(self, "_bank", None) is None:
            from .render import Bank
            self._bank = False
            for x in self.zzzz_entries():
                if x.kind == "musyx" and x.label.startswith("Instrument bank"):
                    self._bank = Bank(self.data(x))
                    break
        return self._bank or None

    def song_wav(self, e: Entry, n: int) -> bytes:
        """A song rendered with the instrument bank's samples (cached)."""
        key = (e.id, "song", n)
        if key in self._wav:
            return self._wav[key]
        try:
            import numpy  # noqa: F401
        except ImportError:
            raise RuntimeError("rendering songs needs numpy (pip install numpy)")
        bank = self.instrument_bank()
        if bank is None:
            raise RuntimeError("the instrument bank (MusyX song group) was not found in this game")
        from .render import render
        songs = song.parse_songs(self.data(e))
        # menus.rel's song table (lbl_2_data_128, read by its four-slot menu
        # music player one song at a time) lists the 19-song file's first two
        # songs as MusyX song ids 19 and 20, which select their channel setup;
        # what screen plays which song is not known (the main menu's music is
        # the sampled pair in sound group 32, not a sequence)
        setup = {0: 19, 1: 20}.get(n) if len(songs) == 19 else None
        w = render(songs[n], bank, setup_id=setup)
        with self._cache_lock:
            self._wav[key] = w
            while len(self._wav) > 8:
                self._wav.popitem(last=False)
        return w

    def song_mix_wav(self, e: Entry, ns: tuple[int, ...], loops: int = 1) -> bytes:
        """Several of an entry's songs layered (and optionally looped)."""
        key = (e.id, "mix", ns, loops)
        if key in self._wav:
            return self._wav[key]
        bank = self.instrument_bank()
        if bank is None:
            raise RuntimeError("the instrument bank (MusyX song group) was not found in this game")
        from .render import render_layered
        songs = song.parse_songs(self.data(e))
        setup_of = {0: 19, 1: 20} if len(songs) == 19 else {}
        w = render_layered([(songs[n], setup_of.get(n)) for n in ns if n < len(songs)], bank, loops=loops)
        with self._cache_lock:
            self._wav[key] = w
            while len(self._wav) > 8:
                self._wav.popitem(last=False)
        return w

    def extract_midi(self, e: Entry, dest: Path) -> list[Path]:
        songs = song.parse_songs(self.data(e))
        if not songs:
            return []
        dest.mkdir(parents=True, exist_ok=True)
        out = []
        for n, s in enumerate(songs):
            p = dest / f"{n + 1:02d}_{s.bpm}bpm_{s.seconds:.0f}s.mid"
            p.write_bytes(song.to_midi(s, f"song {n + 1}"))
            out.append(p)
        return out

    # ---------------------------------------------------------- animation --
    def actor(self, e: Entry) -> list[c3.Bone] | None:
        """The skeleton of a container: bones of its first ACT section."""
        data = self.data(e)
        for s in self.info(e).sections:
            if s.magic in (c3.ACT_VERSION, 0) and c3.is_actor(data, s.offset):
                return c3.parse_actor(data, s.offset)
        return None

    def skin(self, e: Entry) -> anim.Skin | None:
        data = self.data(e)
        for s in self.info(e).sections:
            if s.kind == "unknown" and anim.is_skin(data, s.offset):
                return anim.parse_skin(data, s.offset)
        return None

    def skin_for(self, e: Entry, section: int) -> anim.Skin | None:
        """The skin of GeoPalette `section`: in a pack of several objects, the
        skin section between this GeoPalette and the next one (the Piranha
        Plant's, the Klaptrap's); a file with one model has one skin."""
        data = self.data(e)
        secs = self.info(e).sections
        if sum(1 for s in secs if s.kind == "geopalette") < 2:
            return self.skin(e)
        for s in secs[section + 1:]:
            if s.kind == "geopalette":
                break
            if s.kind == "unknown" and anim.is_skin(data, s.offset):
                return anim.parse_skin(data, s.offset)
        return None

    def skin_weights(self, e: Entry, model: c3.Model, bones: list, section: int | None = None) -> dict | None:
        """Per-vertex bone weights for the body mesh, with the vertices the skin
        lists leave between their runs filled in (see `anim.fill_weight_gaps`)."""
        sk = self.skin(e) if section is None else self.skin_for(e, section)
        if not sk:
            return None
        mi = c3.skinned_mesh_index(model, bones) if bones else None
        return anim.fill_weight_gaps(sk, model.meshes[mi].positions) if mi is not None else dict(sk.weights)

    def banks(self, e: Entry) -> list[dict]:
        """Animation banks usable with this entry's skeleton: ANIM sections in
        the file itself, then the character's standalone banks (same slot in
        the DOL sub-file table)."""
        if e.archive != "ZZZZ.dat" or self.actor(e) is None:
            return []
        out = []
        data = self.data(e)
        secs = self.info(e).sections
        geos = [s.index for s in secs if s.kind == "geopalette"]
        bone_ids: dict[int, set[int]] = {}
        for g in geos:
            a = self.actor_for(e, g)
            bone_ids[g] = {b.id for b in a} if a else set()

        def owner(sec: int, ids: set[int]) -> int | None:
            """The GeoPalette a bank belongs to. A prop pack lists each
            object's banks right after its GeoPalette, so the nearest one
            before the bank whose skeleton has every bone the bank moves;
            banks parked at the end of the pack (the Piranha Plant's, the
            Klaptrap's) go to the model whose skeleton fits them best."""
            if len(geos) < 2:
                return None
            if ids:
                for g in reversed([g for g in geos if g < sec]):
                    if ids <= bone_ids[g]:
                        return g
                best = max(geos, key=lambda g: (len(ids & bone_ids[g]) / len(ids), -abs(g - sec)))
                if ids & bone_ids[best]:
                    return best
            prev = [g for g in geos if g < sec]
            return prev[-1] if prev else None
        for s in secs:
            if s.magic == c3.ACT_VERSION and anim.is_bank(data, s.offset):
                b = anim.parse_bank(data, s.offset)
                if b and b.sequences:
                    playable = sum(1 for q in b.sequences if not anim.is_static(q))
                    ids = {tr.bone for q in b.sequences for tr in q.tracks}
                    # a prop pack's banks hold one named sequence each (boat, packun_eat01)
                    named = [q.name for q in b.sequences if q.name and not q.name.startswith("sequence ")]
                    label = named[0] if len(b.sequences) == 1 and named else f"in this file (section {s.index})"
                    out.append({"key": f"{e.id}:{s.index}", "entry": e.id, "section": s.index,
                                "label": label, "sequences": playable,
                                "model": owner(s.index, ids)})
        c = chars.classify_entry(e.refs)
        if c and c.get("slot") is not None:
            for x in self.entries:
                if x.kind != "anim" or x.archive != "ZZZZ.dat":
                    continue
                cx = chars.classify_entry(x.refs)
                if cx and cx.get("slot") == c["slot"]:
                    out.append({"key": f"{x.id}:0", "entry": x.id, "section": 0,
                                "label": f"{cx['character']} {cx['role']} (file {x.id})", "sequences": None})
        return out

    def own_banks(self, e: Entry, section: int, keys: tuple[str, ...]) -> tuple[str, ...]:
        """`keys` without the banks that belong to another model of the same
        pack: a palm tree's bank moves bones 0-9 of whatever skeleton it is
        given, and on the boat's that tears the model apart."""
        if not keys:
            return keys
        other = {b["key"] for b in self.banks(e) if b.get("model") is not None and b["model"] != section}
        return tuple(k for k in keys if k not in other)

    def bank(self, key: str) -> tuple[str, anim.Bank] | None:
        """(label, Bank) for a key from `banks`: '<entry>:<section>'."""
        eid, _, sec = key.partition(":")
        x = self.get(eid)
        data = self.data(x)
        base = 0
        if sec and int(sec) and x.kind == "container":
            base = self.info(x).sections[int(sec)].offset
        b = anim.parse_bank(data, base)
        if not b:
            return None
        if not base:
            from .twins import sequence_names
            names = sequence_names(self, x)
            if names and len(names) == len(b.sequences):
                for s, n in zip(b.sequences, names):
                    s.name = n
        c = chars.classify_entry(x.refs)
        label = f"{c['role']}" if (c and x.kind == "anim") else (f"section {sec}" if base else f"file {x.id}")
        if base and len(b.sequences) == 1:
            label = ""   # a prop pack's bank is one named sequence: the name says it all
        return label, b

    def variants(self, e: Entry) -> list[dict]:
        """Colour variants of a character model: slots sharing its body model
        that have their own texture set, with the entry holding that set."""
        c = chars.classify_entry(e.refs)
        if not c or c.get("slot") is None or c["role"] not in ("model", "body model (ARAM)") and not c["role"].startswith("body model"):
            return []
        sets = {}
        for x in self.entries:
            cx = chars.classify_entry(x.refs)
            if cx and cx.get("role") == "textures (ARAM)":
                sets[cx["slot"]] = x.id
        out = []
        for s in chars.variants_of(c["slot"]):
            t = chars.SLOT_TEXTURE_SET.get(s)
            if t is None:
                continue
            if s in sets:
                out.append({"slot": s, "name": chars.SLOT_NAMES[s], "entry": sets[s]})
        return out

    # attached parts: mesh name -> wrist bone id. Every character rig shares the
    # same ids: 16..20 the left arm, 22..26 the right arm, with the hand meshes
    # modelled from the wrist along +X and the thumb along local +Y. The sides
    # are the character's own: bone 19 sits at +X and bone 25 at -X, and the
    # model faces +Z, so +X is its left. The two wrists roll oppositely (bone
    # 19's local +Y points forward, bone 25's back), which is why hanging a hand
    # on the wrong one turns its thumb to face behind the character.
    PART_BONES = {"L_hand": 19, "R_hand": 25, "L_glove": 19, "R_glove": 25,
                  "L_bat": 19, "R_bat": 25, "L_hand_bat": 19, "R_hand_bat": 25}
    # 'bat' = the hands in their bat pose (handless characters' hand slots hold the bat itself)
    PART_SETS = {"hands": ("L_hand", "R_hand"), "gloves": ("L_glove", "R_glove"),
                 "bat": ("L_hand", "R_hand", "L_bat", "R_bat", "L_hand_bat", "R_hand_bat")}

    @staticmethod
    def part_choices(parts: str) -> dict[str, bool]:
        """The `parts` request -> {mesh name: in its bat pose}. Accepts the
        whole-body sets (hands / gloves / bat) and per-side choices joined by
        commas: L_hand, R_glove, L_bat (the left hand holding the bat)."""
        want: dict[str, bool] = {}
        for tok in parts.split(","):
            tok = tok.strip()
            if not tok:
                continue
            if tok in Store.PART_SETS:
                for n in Store.PART_SETS[tok]:
                    want[n] = tok == "bat"
            elif tok.endswith("_bat"):
                side = tok[:-4]
                for n in (f"{side}_hand", f"{side}_bat", f"{side}_hand_bat"):
                    want[n] = True
            elif tok in Store.PART_BONES:
                want[tok] = False
        return want

    def parts(self, e: Entry) -> list[dict]:
        """Attachable parts for a character model: hand/glove containers in the
        same file, else the slot's items from the master table."""
        if e.archive != "ZZZZ.dat" or self.actor(e) is None:
            return []
        out = []
        data = self.data(e)
        for s in self.info(e).sections:
            if s.kind == "geopalette":
                m = c3.parse_geopalette(data, s.offset)
                if m and all(mm.name in self.PART_BONES for mm in m.meshes) and m.meshes:
                    out.append({"entry": e.id, "section": s.index, "name": m.meshes[0].name})
        c = chars.classify_entry(e.refs)
        if not out and c and c.get("slot") is not None:
            base = chars.MASTER_VA + (chars.ITEMS_BASE + c["slot"] * 7) * 16
            for x in self.entries:
                for r in x.refs:
                    if r.startswith("dol:.data:"):
                        va = int(r.split(":")[2].split(" ")[0], 16)
                        if base <= va < base + 4 * 16 and x.label:
                            name = x.label.split(".")[0].rstrip("0123456789").rstrip("_")
                            if name in self.PART_BONES:
                                out.append({"entry": x.id, "section": None, "name": name})
        return out

    def texture_base(self, e: Entry, section: int) -> int:
        """Where GeoPalette `section`'s texture indices start in the file's
        `all_textures()` list. Usually 0 (one table for the whole pack, the
        stadiums' second small table is never indexed past the first), but in
        the prop packs every object is followed by its own table and its
        draws count from there; that table is the section right after the
        GeoPalette when every index the draws use fits in it (teamstar.gpc has
        such a table too, but its draws index past it, so it stays global)."""
        fi = self.info(e)
        secs = fi.sections
        if section + 1 >= len(secs) or secs[section + 1].kind != "textures":
            return 0
        own = secs[section + 1]
        m = c3.parse_geopalette(self.data(e), secs[section].offset)
        if not m:
            return 0
        mx = max([-1] + [d.texture for mm in m.meshes for d in mm.draws if d.texture is not None])
        if mx >= len(own.textures):
            return 0
        base = len(fi.textures)
        for s in secs:
            if s is own:
                return base
            base += len(s.textures)
        return 0

    def texture_donor(self, e: Entry) -> Entry | None:
        """The body model pack whose texture set a textureless equipment file
        (a slot's hand or glove) draws with."""
        c = chars.classify_entry(e.refs)
        if not c or c.get("slot") is None or c["table"] not in ("master", "hands"):
            return None
        want = chars.SUBFILES_VA + (c["slot"] * chars.TRACKS) * 16
        for x in self.entries:
            for r in x.refs:
                if r.startswith("dol:.data:") and int(r.split(":")[2].split(" ")[0], 16) == want:
                    return x
        return None

    def _part_meshes(self, part: dict, bat: bool = False) -> tuple[list[c3.Mesh], list, bytes]:
        x = self.get(part["entry"])
        data = self.data(x)
        fi = self.info(x)
        if part["section"] is not None:
            sec = fi.sections[part["section"]]
        else:
            sec = next(s for s in fi.sections if s.kind == "geopalette")
        m = c3.parse_geopalette(data, sec.offset)
        if m and bat:
            hp = self.poses(x, sec.index)
            k = hp.bat_pose() if hp else None
            if k is not None and m.meshes and hp.vertices == len(m.meshes[0].positions):
                m.meshes[0].positions = list(hp.blocks[k])
        return (m.meshes if m else []), fi.all_textures(), data

    @staticmethod
    def _decode(texs, data, want) -> tuple[dict, dict]:
        """({index: PNG}, {index: composite kind}) for the textures in `want`,
        decoding each one only once."""
        pngs, modes = {}, {}
        for i, (_sec, t) in enumerate(texs):
            if i in want:
                rgba = t.decode_rgba(data)
                pngs[i] = gx.to_png(t.width, t.height, rgba)
                modes[i] = gx.composite_kind(rgba)
        return pngs, modes

    def export_model(self, e: Entry, section: int, rig: bool = False, parts: str = "",
                     variant: int | None = None, pose: int | None = None) -> tuple:
        """(model, {texture index: PNG}, {texture index: composite kind}, bones)
        for one GeoPalette section, with the attached parts and colour variant
        applied: what the glTF and COLLADA writers both start from."""
        # the section's own skeleton: a prop pack holds one actor per object
        bones = (self.actor_for(e, section) or self.actor(e)) if rig else None
        m = self.model(e, section, posed=not bones, pose=pose)
        data = self.data(e)
        texs = self.info(e).all_textures()
        tex_data = data
        if not texs:
            # hands and gloves carry no textures: they draw with their
            # character's body texture set, so borrow it when viewed alone
            donor = self.texture_donor(e)
            if donor is not None:
                texs, tex_data = self.info(donor).all_textures(), self.data(donor)
        base = self.texture_base(e, section)
        if base:
            # a prop pack (ball.gpc, ball_kage.gpc): each object is followed by
            # its own texture table, and its draws count from that table
            m = c3.Model([c3.Mesh(mm.name, mm.positions, mm.normals, mm.uvs,
                                  [c3.Draw(None if d.texture is None else d.texture + base, d.tris, d.matrix, overlay=d.overlay) for d in mm.draws],
                                  mm.tpl_names, attach=mm.attach) for mm in m.meshes])
        used = {d.texture for mm in m.meshes for d in mm.draws if d.texture is not None}
        used.update(tex for mm in m.meshes for d in mm.draws if d.polished for tex in d.polished[:2])
        pngs, modes = self._decode(texs, tex_data, used)
        if not base:
            self._masked_layers(m, texs, tex_data, pngs, modes)
        if variant is not None:
            # a colour variant: the same model drawn with the slot's texture set
            v = next((x for x in self.variants(e) if x["slot"] == variant), None)
            if v:
                ve = self.get(v["entry"])
                vpngs, vmodes = self._decode(self.info(ve).all_textures(), self.data(ve), used)
                pngs.update(vpngs)
                modes.update(vmodes)
        if bones and parts:
            want = self.part_choices(parts)
            m = c3.Model(list(m.meshes))
            next_tex = len(texs)
            for p in self.parts(e):
                if p["name"] not in want:
                    continue
                meshes, ptexs, pdata = self._part_meshes(p, bat=want[p["name"]])
                # hands and gloves carry no textures of their own: their draws
                # index the character's body texture set (skin, glove leather)
                shift = next_tex if ptexs else 0
                for mm in meshes:
                    mm = c3.Mesh(mm.name, mm.positions, mm.normals, mm.uvs,
                                 [c3.Draw(None if d.texture is None else d.texture + shift, d.tris, d.matrix, overlay=d.overlay) for d in mm.draws],
                                 mm.tpl_names, attach=self.PART_BONES.get(mm.name))
                    m.meshes.append(mm)
                if ptexs:
                    ppngs, pmodes = self._decode(ptexs, pdata, set(range(len(ptexs))))
                    pngs.update({next_tex + i: v for i, v in ppngs.items()})
                    modes.update({next_tex + i: v for i, v in pmodes.items()})
                    next_tex += len(ptexs)
                else:
                    want_tex = {d.texture for mm in meshes for d in mm.draws if d.texture is not None} - set(pngs)
                    bpngs, bmodes = self._decode(texs, tex_data, want_tex)
                    pngs.update(bpngs)
                    modes.update(bmodes)
        return m, pngs, modes, bones

    def glb(self, e: Entry, section: int, rig: bool = False, bank_keys: tuple[str, ...] = (),
            parts: str = "", variant: int | None = None, pose: int | None = None) -> bytes:
        bank_keys = self.own_banks(e, section, bank_keys)
        key = (e.id, section, rig, bank_keys, parts, variant, pose)
        if key in self._glb:
            return self._glb[key]
        m, pngs, modes, bones = self.export_model(e, section, rig, parts, variant, pose)
        if bones:
            banks = [b for b in (self.bank(k) for k in bank_keys) if b]
            g = c3.to_glb(m, pngs, bones=bones, skin_weights=self.skin_weights(e, m, bones, section), banks=banks,
                          tex_modes=modes)
        else:
            g = c3.to_glb(m, pngs, tex_modes=modes)
        self._glb[key] = g
        while len(self._glb) > 8:
            self._glb.popitem(last=False)
        return g

    def collada(self, e: Entry, section: int, stem: str = "model", rig: bool = False,
                bank_keys: tuple[str, ...] = (), parts: str = "", variant: int | None = None,
                pose: int | None = None) -> tuple[str, dict]:
        """(COLLADA document, {texture index: PNG}) for one section. The .dae
        references the PNGs as `<stem>_tex<n>.png`, so they belong beside it."""
        bank_keys = self.own_banks(e, section, bank_keys)
        m, pngs, _modes, bones = self.export_model(e, section, rig, parts, variant, pose)
        names = {i: f"{stem}_tex{i}.png" for i in pngs}
        if bones:
            banks = [b for b in (self.bank(k) for k in bank_keys) if b]
            return dae.to_dae(m, names, bones=bones, skin_weights=self.skin_weights(e, m, bones, section),
                              banks=banks), pngs
        return dae.to_dae(m, names), pngs

    def collada_zip(self, e: Entry, section: int, stem: str = "model", **kw) -> bytes:
        """The .dae and the PNGs it names, in one zip. A COLLADA document points
        at its textures by file name, so on its own - as a browser download of
        the .dae alone used to be - it always opens untextured."""
        return self._dae_zip(stem, *self.collada(e, section, stem, **kw))

    def scene_collada_zip(self, e: Entry, stem: str = "scene") -> bytes:
        """The whole-pack .dae with its PNGs, as `collada_zip` does for one section."""
        return self._dae_zip(stem, *self.scene_collada(e, stem))

    @staticmethod
    def _dae_zip(stem: str, xml: str, pngs: dict) -> bytes:
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(f"{stem}.dae", xml)
            for i, png in pngs.items():
                z.writestr(f"{stem}_tex{i}.png", png)
        return buf.getvalue()

    def write_collada(self, e: Entry, section: int, dest: Path, stem: str, **kw) -> list[Path]:
        """A .dae and the PNGs it names, written together into `dest`."""
        xml, pngs = self.collada(e, section, stem, **kw)
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / f"{stem}.dae"
        p.write_text(xml, encoding="utf-8")
        out = [p]
        for i, png in pngs.items():
            q = dest / f"{stem}_tex{i}.png"
            q.write_bytes(png)
            out.append(q)
        return out

    def scene_collada(self, e: Entry, stem: str = "scene") -> tuple[str, dict]:
        """Every GeoPalette section of a pack in one COLLADA document."""
        m, pngs, _modes = self.scene_model(e)
        return dae.to_dae(m, {i: f"{stem}_tex{i}.png" for i in pngs}), pngs

    def scene_model(self, e: Entry) -> tuple:
        """(model, {texture index: PNG}, {texture index: composite kind}) for
        every GeoPalette section of a pack at once, each posed by its own actor:
        a stadium is its field, sky and extras together."""
        data = self.data(e)
        texs = self.info(e).all_textures()
        meshes: list[c3.Mesh] = []
        posed = [(md, self.model(e, md["section"], posed=True)) for md in self.models(e)]
        # the sky dome is the section that spans far more than the park itself; name it so
        # the viewer can draw it inside-out
        def extent(m):
            ps = [p for mm in m.meshes for p in mm.positions]
            return max(max(p[i] for p in ps) - min(p[i] for p in ps) for i in range(3)) if ps else 0.0
        main_md, main = max(posed, key=lambda x: x[0]["triangles"]) if posed else (None, None)
        main_ext = extent(main) if main else 0.0
        for md, m in posed:
            # a dome: spans more than the park with a tiny fraction of its triangles
            sky = m is not main and main_ext and extent(m) > main_ext and md["triangles"] < main_md["triangles"] * 0.1
            for mm in m.meshes:
                # the sky sections' 加算光, "additive light", is a sun-glare billboard
                glare = sky and ("加算光" in mm.name or "�" in mm.name)
                mm.name = f"s{md['section']} {'glare ' if glare else 'sky ' if sky else ''}{mm.name}"
                meshes.append(mm)
        m = c3.Model(meshes)
        used = {d.texture for mm in m.meshes for d in mm.draws if d.texture is not None}
        pngs, modes = self._decode(texs, data, used)
        self._masked_layers(m, texs, data, pngs, modes)
        return m, pngs, modes

    def scene_glb(self, e: Entry) -> bytes:
        """Every GeoPalette section of a pack in one glTF."""
        key = (e.id, "scene")
        if key in self._glb:
            return self._glb[key]
        m, pngs, modes = self.scene_model(e)
        g = c3.to_glb(m, pngs, tex_modes=modes)
        self._glb[key] = g
        while len(self._glb) > 8:
            self._glb.popitem(last=False)
        return g

    def collision_mesh(self, e: Entry) -> dict:
        """The collision triangles of a stadium pack in the viewer's space (the
        same 180-degree turn about X the static model export applies).

        The table is already in the space the field is drawn in - putting it
        through the actor's placement of the field geometry throws Mario Stadium
        80 units off. (Wario Palace's and Toy Field's panels used to hang above
        their pitch: those parks' actors carry a version word of 0 and went
        unrecognised, so the park was posed with the sky's transform.)"""
        data = self.data(e)
        for s in self.info(e).sections:
            if collision.is_table(s.magic):
                tris, tags, problems = collision.triangles(data[s.offset:s.offset + s.size])
                names = {t: collision.surface_name(t) for t in set(tags)}
                return {"triangles": [[[x, -y, -z] for x, y, z in t] for t in tris], "tags": tags, "names": names, "problems": problems}
        return {"triangles": [], "tags": [], "names": {}, "problems": []}

    MODEL_FORMATS = {"glb": ("glb",), "obj": ("obj",), "dae": ("dae",),
                     "both": ("glb", "obj"), "all": ("glb", "obj", "dae")}

    def extract_models(self, e: Entry, dest: Path, fmt: str = "glb") -> list[Path]:
        want = self.MODEL_FORMATS.get(fmt, (fmt,))
        out = []
        for md in self.models(e):
            dest.mkdir(parents=True, exist_ok=True)
            stem = f"s{md['section']}_{safe_name(md['meshes'][0])}"
            if "glb" in want:
                p = dest / f"{stem}.glb"
                p.write_bytes(self.glb(e, md["section"]))
                out.append(p)
            if "dae" in want:
                out += self.write_collada(e, md["section"], dest, stem)
            if "obj" in want:
                m = self.model(e, md["section"])
                p = dest / f"{stem}.obj"
                p.write_text(c3.to_obj(m, f"{stem}.mtl"), encoding="utf-8")
                out.append(p)
                data = self.data(e)
                texs = self.info(e).all_textures()
                mtl = []
                for i in md["textures"]:
                    if i < len(texs):
                        png = dest / f"{stem}_tex{i}.png"
                        png.write_bytes(texs[i][1].decode_png(data))
                        mtl.append(f"newmtl tex{i}\nKd 1 1 1\nmap_Kd {png.name}\n")
                (dest / f"{stem}.mtl").write_text("".join(mtl), encoding="utf-8")
        return out

    def wav_size(self, e: Entry, n: int = 0, max_seconds: float | None = None) -> int:
        st = self.info(e).audio[n]
        if st["kind"] == "dtk-adpcm":
            return dsp.dtk_wav_size(e.size, max_seconds)
        if st["kind"] == "musyx":
            return len(self.wav(e, n, max_seconds))
        return dsp.dsp_wav_size(self.data(e), st["pos"], max_seconds)

    def wav_stream(self, e: Entry, n: int = 0, max_seconds: float | None = None):
        """Generator of WAV bytes; the complete file is cached when it finishes."""
        key = (e.id, n, max_seconds)
        if key in self._wav:
            yield self._wav[key]
            return
        st = self.info(e).audio[n]
        if st["kind"] == "musyx":
            yield self.wav(e, n, max_seconds)
            return
        data = self.data(e)
        gen = dsp.dtk_wav_stream(data, max_seconds) if st["kind"] == "dtk-adpcm" else dsp.dsp_wav_stream(data, st["pos"], max_seconds)
        parts = []
        for chunk in gen:
            parts.append(chunk)
            yield chunk
        self._wav[key] = b"".join(parts)
        while len(self._wav) > 8:
            self._wav.popitem(last=False)

    def extract_audio(self, e: Entry, dest: Path, max_seconds: float | None = None) -> list[Path]:
        streams = self.info(e).audio
        if not streams:
            return []
        dest.mkdir(parents=True, exist_ok=True)
        out = []
        for n, st in enumerate(streams):
            p = dest / f"{n:02d}_{st['kind']}_{st['rate']}Hz_{st['seconds']}s.wav"
            p.write_bytes(self.wav(e, n, max_seconds))
            out.append(p)
        return out

    def soundfont(self, e: Entry) -> bytes:
        """The entry's MusyX group as a SoundFont 2 bank: its samples with the
        page (or FX) table as presets. Cached, as the decode is not cheap."""
        fi = self.info(e)
        if fi.musyx is None:
            raise KeyError(f"entry {e.id} is not a MusyX group")
        key = (e.id, "sf2", 0)
        if key in self._wav:
            return self._wav[key]
        from . import sf2
        name = e.known or e.label or (fi.names[0] if fi.names else "") or f"MusyX group {fi.musyx.id}"
        b = sf2.build(self.data(e), name)
        with self._cache_lock:
            self._wav[key] = b
            while len(self._wav) > 8:
                self._wav.popitem(last=False)
        return b

    def extract_soundfont(self, e: Entry, dest: Path) -> list[Path]:
        if self.info(e).musyx is None:
            return []
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / (self.file_name(e).rsplit(".", 1)[0] + ".sf2")
        p.write_bytes(self.soundfont(e))
        return [p]

    # ------------------------------------------------------------- naming --
    def file_name(self, e: Entry, ext: str | None = None) -> str:
        ext = ext or EXT_BY_KIND.get(e.kind, "bin")
        sym = safe_name(e.symbol.replace(" ", "_"))
        lab = safe_name((e.known or e.label).rsplit(".", 1)[0]) if (e.known or e.label) else ""
        return f"{e.id:04d}_{e.offset:08x}" + (f"_{lab}" if lab else "") + (f"_{sym}" if sym else "") + f".{ext}"

    # ---------------------------------------------------------- extraction --
    def extract(self, e: Entry, dest: Path = EXTRACT_DIR, raw: bool = False, png: bool = False,
                wav: bool = False, model: str | None = None, dolphin_pack: bool = False,
                sf2: bool = False) -> list[Path]:
        """Write an entry to `dest`: its own bytes plus whatever decoded forms
        are asked for. A MusyX group's own `.grp` is left out once something
        decoded was asked for - the WAVs and the SoundFont carry everything it
        holds; `raw=True` and the Raw file download still write it."""
        dest.mkdir(parents=True, exist_ok=True)
        written = []
        decoded = png or wav or model or dolphin_pack or sf2
        if raw:
            p = dest / self.file_name(e, "lz" if e.compressed else EXT_BY_KIND.get(e.kind, "bin"))
            p.write_bytes(self.raw(e))
            written.append(p)
        elif not (decoded and e.kind == "musyx"):
            p = dest / self.file_name(e)
            p.write_bytes(self.data(e))
            written.append(p)
        if png:
            written += self.extract_textures(e, dest / (self.file_name(e).rsplit(".", 1)[0] + "_tex"))
        if dolphin_pack:
            written += self.extract_textures(e, dest / "dolphin" / self.dolphin_id, dolphin_names=True)
        if wav:
            written += self.extract_audio(e, dest / (self.file_name(e).rsplit(".", 1)[0] + "_wav"))
            written += self.extract_midi(e, dest / (self.file_name(e).rsplit(".", 1)[0] + "_midi"))
        if model:
            written += self.extract_models(e, dest / (self.file_name(e).rsplit(".", 1)[0] + "_model"), model)
        if sf2:
            written += self.extract_soundfont(e, dest)
        return written

    def extract_textures(self, e: Entry, dest: Path, dolphin_names: bool = False) -> list[Path]:
        """Every texture as PNG. With `dolphin_names` the files carry Dolphin's
        dump names (tex1_<w>x<h>_<hash>..._<fmt>.png), so `dest` can be a
        Dolphin custom-texture pack folder; identical textures collapse to one file."""
        data = self.data(e)
        texs = self.info(e).all_textures()
        if not texs:
            return []
        dest.mkdir(parents=True, exist_ok=True)
        out = []
        for n, (sec, t) in enumerate(texs):
            if dolphin_names:
                p = dest / (dolphin.texture_name(data, t) + ".png")
                if p.exists():
                    continue
            else:
                tag = f"s{sec.index}_" if sec else ""
                p = dest / f"{n:03d}_{tag}t{t.index}_{t.width}x{t.height}_{t.fmt_name}.png"
            p.write_bytes(t.decode_png(data))
            out.append(p)
        return out

    def dolphin_names(self, e: Entry) -> list[str]:
        data = self.data(e)
        return [dolphin.texture_name(data, t) for _sec, t in self.info(e).all_textures()]

    def textures_zip(self, e: Entry, dolphin_names: bool = True) -> bytes:
        """A zip of the entry's textures as PNG, Dolphin-named by default."""
        import io
        import zipfile
        data = self.data(e)
        buf = io.BytesIO()
        seen = set()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for n, (sec, t) in enumerate(self.info(e).all_textures()):
                name = (dolphin.texture_name(data, t) if dolphin_names
                        else f"{n:03d}_{'s%d_' % sec.index if sec else ''}t{t.index}_{t.width}x{t.height}_{t.fmt_name}") + ".png"
                if name in seen:
                    continue
                seen.add(name)
                z.writestr(name, t.decode_png(data))
        return buf.getvalue()

    # ---------------------------------------------------------- indexing --
    def rebuild_index(self, verify: bool = True, classify: bool = True, scan: bool = True, log=print) -> None:
        t0 = time.time()
        ents = build_index(self.archive.size, self.game, self.layout)
        log(f"scanned executables: {len(ents)} candidate descriptors")
        if verify:
            ents = verify_entries(ents, self.archive)
            log(f"verified: {len(ents)} entries ({time.time() - t0:.0f}s)")
        if scan:
            adgc = scan_adgc(self.archive, log)
            log(f"AdGCForm scan: {len(adgc)} sound files ({time.time() - t0:.0f}s)")
            ents += adgc
            extra = scan_unreferenced(self.archive, ents, log)
            log(f"unreferenced scan: {len(extra)} streams ({time.time() - t0:.0f}s)")
            ents += extra
            ents.sort(key=lambda e: (e.archive != "ZZZZ.dat", e.offset, e.disc_size))
            for i, e in enumerate(ents):
                e.id = i
        # the community's names are a list of offsets in the US ZZZZ.dat, so
        # they mean nothing on another build
        known = load_known_names(KNOWN_NAMES_PATH) if (self.version is None or self.version.us) else {}
        for e in ents:
            e.known = known.get(e.offset, "") if e.archive == "ZZZZ.dat" else ""
        if classify:
            for i, e in enumerate(ents):
                if e.archive != "ZZZZ.dat":
                    e.kind = "rel"
                    continue
                try:
                    data = self.archive.read(e.offset, e.disc_size)
                    data = bytes(decompress(data, e.lookback_bits, e.repeat_bits, e.size)) if e.compressed else data
                    fi = formats.identify(data)
                except Exception as ex:  # keep going; the entry is still listed
                    log(f"  entry {e.id}: {ex}")
                    e.kind = "error"
                    continue
                e.kind = fi.kind
                e.ntex = len(fi.all_textures())
                e.naud = len(fi.audio)
                texs = fi.all_textures()
                e.thumb = max(range(len(texs)), key=lambda i: texs[i][1].width * texs[i][1].height) if texs else 0
                e.nsec = len(fi.sections)
                e.label = fi.label
                e.names = fi.names[:16]
                e.category = catalog.categorise(e, fi)
                if i % 100 == 0:
                    log(f"  classified {i}/{len(ents)} ({time.time() - t0:.0f}s)")
        if classify:
            from .twins import annotate
            self.entries = ents
            self.by_id = {e.id: e for e in ents}
            self._data.clear()
            self._info.clear()
            annotate(self, ents, log)
            log(f"annotated unreferenced files ({time.time() - t0:.0f}s)")
        cov = coverage(ents, self.archive.size)
        meta = {"archive": self.archive.path.name, "archive_size": self.archive.size,
                "source": self.archive.source, "covered_bytes": cov["covered"],
                "version": self.layout.key, "layout": self.layout.to_dict(),
                "built": time.strftime("%Y-%m-%d %H:%M:%S")}
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        save_index(ents, self.index_path, meta)
        self.meta = meta
        self.entries = ents + self.disc_entries()
        self.by_id = {e.id: e for e in self.entries}
        self._data.clear()
        self._info.clear()
        log(f"wrote {self.index_path} ({len(ents)} entries, {cov['covered'] / 1e6:.1f} of "
            f"{self.archive.size / 1e6:.1f} MB accounted for)")
