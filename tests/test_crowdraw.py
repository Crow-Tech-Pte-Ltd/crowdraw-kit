import base64
import io
import json
from pathlib import Path
import plistlib
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch
import zipfile
import zlib

import crowdraw


ROOT = Path(__file__).resolve().parents[1]


def records(layers):
    for layer in layers:
        yield layer
        yield from records(layer.get("children", []))


def raw_lzfse(stream):
    out = bytearray()
    while stream.read(4) == b"bvx-":
        length, = struct.unpack("<I", stream.read(4))
        block = stream.read(length)
        if len(block) != length:
            raise AssertionError("truncated raw LZFSE block")
        out.extend(block)
    if stream.getvalue()[stream.tell()-4:stream.tell()] != b"bvx$" or stream.read(1):
        raise AssertionError("expected one LZFSE end marker at EOF")
    return out


def vector(*objects, **properties):
    return {"kind": "vector", "objects": list(objects), **properties}


def rectangle(fill, width=8, height=8, **style):
    return {"kind": "rectangle", "center": [4, 4], "size": [width, height],
            "style": {"fill": fill, **style}}


def small_scene(*layers, **canvas):
    return {"canvas": {"width": 8, "height": 8, **canvas}, "layers": list(layers)}


def fixture_png(width, height, kind, scanlines, *, interlace=0, transparency=None):
    # Build image bytes independently of the writer's PNG output and filtering.
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name+data))
    parts = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, kind, 0, 0, interlace))]
    if transparency is not None:
        parts.append(chunk(b"tRNS", transparency))
    data = zlib.compress(scanlines)
    parts.extend([chunk(b"IDAT", data[:3]), chunk(b"IDAT", data[3:]), chunk(b"IEND", b"")])
    return b"".join(parts)


class PackageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.output = self.folder/"art.crowdraw"
        self.preview = self.folder/"art.png"

    def inspect(self, file, scene):
        with zipfile.ZipFile(file) as package:
            self.assertIsNone(package.testzip())
            m = json.loads(package.read("document.json"))
            c = scene.get("canvas", {})
            self.assertEqual((m["width"], m["height"]), (c.get("width", 2048), c.get("height", 2048)))
            self.assertEqual(m["dpi"], c.get("dpi", 264))
            self.assertEqual(m["name"], c.get("name", "Untitled Artwork"))
            self.assertEqual(m["format"], "crowdraw")
            self.assertEqual(str(uuid.UUID(m["id"])).upper(), m["id"])
            self.assertRegex(m["created"], r"^\d{4}-\d\d-\d\dT.*Z$")
            by_id = {layer["id"]: layer for layer in records(m["layers"])}
            self.assertEqual(len(by_id), len(list(records(m["layers"]))))
            is_vector = any(layer["kind"] == "vector" for layer in by_id.values())
            self.assertEqual(m["version"], 4 if is_vector else 1)
            compare = list(records(scene["layers"]))
            self.assertEqual(len(compare), len(by_id))
            payloads = {}
            entries = {"document.json", "thumbnail.png"}
            for (key, layer), expected in zip(by_id.items(), compare):
                self.assertEqual(str(uuid.UUID(key)).upper(), key)
                self.assertEqual(layer["kind"], expected["kind"])
                self.assertFalse(layer["hasMask"])
                props = layer["properties"]
                self.assertEqual(props["name"], expected.get("name", layer["kind"].title()))
                self.assertEqual(props["opacity"], expected.get("opacity", 1))
                self.assertEqual(props["blendMode"], crowdraw.BLEND_MODES.index(expected.get("blendMode", "Normal")))
                self.assertIs(props["isVisible"], expected.get("visible", True))
                self.assertIs(props["isClippingMask"], expected.get("clip", False))
                if layer["kind"] == "group":
                    self.assertEqual(len(layer["children"]), len(expected["children"]))
                    continue
                path = f"layers/{key}.rgba"
                entries.add(path)
                pixels = raw_lzfse(io.BytesIO(package.read(path)))
                self.assertEqual(len(pixels), m["width"]*m["height"]*4)
                alpha = pixels[3::4]
                for channel in range(3):
                    self.assertTrue(all(c <= a for c, a in zip(pixels[channel::4], alpha)))
                if layer["kind"] == "vector":
                    path = f"layers/{key}.vector"
                    entries.add(path)
                    vector_data = package.read(path)
                    self.assertTrue(vector_data.startswith(b"bplist00"))
                    plist = plistlib.loads(vector_data)
                    self.assertEqual(plist["version"], 1)
                    self.assertEqual(len(plist["objects"]), len(expected["objects"]))
                    ids = {str(uuid.UUID(obj["id"])).upper() for obj in plist["objects"]}
                    self.assertEqual(len(ids), len(plist["objects"]))
                    for obj in plist["objects"]:
                        self.assertEqual(len(obj["geometry"]), 1)
                        for paint in ("fill", "stroke"):
                            for value in obj["style"].get(paint, {}).values():
                                self.assertEqual(value, struct.unpack("<f", struct.pack("<f", value))[0],
                                                 "Swift PropertyListDecoder requires exact Float32 fields")
                    payloads[props["name"]] = (pixels, plist)
                else:
                    payloads[props["name"]] = (pixels, None)
            self.assertEqual(set(package.namelist()), entries)
            self.assertTrue(all(e.compress_type == zipfile.ZIP_DEFLATED for e in package.infolist()))
            if by_id:
                self.assertIn(m["activeLayerID"], by_id)
                self.assertNotEqual(by_id[m["activeLayerID"]]["kind"], "group")
            tw, th, _ = crowdraw.decode_png(package.read("thumbnail.png"))
            self.assertEqual(max(tw, th), min(768, max(m["width"], m["height"])))
        return payloads

    def test_every_showcase_package_and_regenerated_preview(self):
        examples = sorted((ROOT/"examples").glob("*.crowdraw"))
        self.assertGreaterEqual(len(examples), 3)
        for path in examples:
            with self.subTest(art=path.name):
                scene_file = path.with_suffix(".json")
                scene = json.loads(scene_file.read_text(encoding="utf-8"))
                checked_in = self.inspect(path, scene)
                crowdraw.build(scene_file, self.output, self.preview)
                rebuilt = self.inspect(self.output, scene)
                self.assertEqual(rebuilt.keys(), checked_in.keys())
                for name in rebuilt:
                    self.assertEqual(rebuilt[name][0], checked_in[name][0])
                generated_png = crowdraw.decode_png(self.preview.read_bytes())
                showcase_png = crowdraw.decode_png(path.with_suffix(".png").read_bytes())
                self.assertEqual(generated_png, showcase_png)

    def test_multiblock_raw_lzfse(self):
        pixels = bytes(range(256)) * 4100
        with zipfile.ZipFile(self.output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            crowdraw.write_layer(archive, "layer.rgba", pixels)
        with zipfile.ZipFile(self.output) as archive:
            framed = archive.read("layer.rgba")
        self.assertEqual(framed[8+1024*1024:12+1024*1024], b"bvx-")
        self.assertEqual(raw_lzfse(io.BytesIO(framed)), pixels)

    def test_paths_caps_fill_rules_and_brush_remain_editable(self):
        outer_and_hole = "M0 0H8V8H0z m2 2h4v4h-4z"
        explicit = {"kind": "path", "subpaths": [{"anchors": [
            {"p": [1, 1], "handleOut": [4, 1]},
            {"p": [7, 7], "handleIn": [4, 7]},
        ]}], "style": {"stroke": "#4d87ac", "strokeWidth": 1, "lineCap": "square", "lineJoin": "bevel"}}
        brush = {"kind": "stroke", "points": [[1, 4, 1], [4, 2, 2], [7, 4, 3]],
                 "nib": {"angle": 0.4, "flatness": 0.6}, "style": {"fill": "#884422", "stroke": "#ad4a71"}}
        scene = small_scene(
            vector({"kind": "path", "d": outer_and_hole, "style": {"fill": "#00bbcd", "evenOdd": True}}, name="Holes"),
            vector({"kind": "path", "d": outer_and_hole, "style": {"fill": "#00bbcd"}}, name="Non-zero"),
            vector(explicit, name="Anchors"), vector(brush, name="Chisel"),
            vector(rectangle("#ff8833", width=4.5, height=4.5), name="AA"),
            backgroundHidden=True,
        )
        crowdraw.build(scene, self.output, self.preview)
        payloads = self.inspect(self.output, scene)
        centre_alpha = (4*8+4)*4+3
        self.assertEqual(payloads["Holes"][0][centre_alpha], 0)
        self.assertEqual(payloads["Non-zero"][0][centre_alpha], 255)
        self.assertTrue(any(0 < a < 255 for a in payloads["AA"][0][3::4]))
        path = payloads["Anchors"][1]["objects"][0]["geometry"]["path"]
        self.assertEqual(path["subpaths"][0]["anchors"][0]["handleOut"], [4, 1])
        stroke = payloads["Chisel"][1]["objects"][0]["geometry"]["stroke"]
        self.assertEqual(list(struct.iter_unpack("<fff", stroke["p"])), [(1, 4, 1), (4, 2, 2), (7, 4, 3)])
        self.assertTrue(any(payloads["Chisel"][0][3::4]))

    def test_svg_shorthand_curves_arc_and_post_close(self):
        parts = crowdraw.svg_path("M1 2 q3 3 6 0 t6 0 s1 1 3 0 a2 2 0 011 3 z l1 2", "d")
        nodes = parts[0]["anchors"]
        self.assertTrue(parts[0]["closed"])
        self.assertEqual(nodes[0]["handleOut"], [3, 4])
        self.assertEqual(nodes[1]["handleIn"], [5, 4])
        self.assertEqual(nodes[1]["handleOut"], [9, 0])
        self.assertEqual(nodes[-1]["p"], [17, 5])
        self.assertEqual([n["p"] for n in parts[1]["anchors"]], [[1, 2], [2, 4]])

    def test_raster_png_placement_and_gradient(self):
        data = fixture_png(2, 1, 6, bytes([0, 255, 0, 0, 128, 0, 180, 0, 255]))
        (self.folder/"image.png").write_bytes(data)
        gradient = {"kind": "raster", "name": "Fade", "gradient": {"type": "linear", "from": [0.5, 0], "to": [7.5, 0],
                    "stops": [[0, "#ff000000"], [1, "#0000ff"]],
                    "shape": {"kind": "rectangle", "center": [4, 1], "size": [8, 2]}}}
        scene = small_scene(gradient,
                            {"kind": "raster", "name": "Embedded", "pngBase64": base64.b64encode(data).decode(), "x": 2, "y": 3, "scale": 2},
                            {"kind": "raster", "name": "Adjacent", "png": "image.png", "x": -1, "y": 7},
                            backgroundHidden=True)
        scene_file = self.folder/"scene.json"
        scene_file.write_text(json.dumps(scene), encoding="utf-8")
        crowdraw.build(scene_file, self.output, self.preview)
        payloads = self.inspect(self.output, scene)
        pixels, _ = payloads["Fade"]
        self.assertEqual(pixels[:4], bytes(4))
        self.assertEqual(pixels[4:8], bytes([0, 0, 36, 36]))
        self.assertEqual(pixels[28:32], bytes([0, 0, 255, 255]))
        self.assertEqual(pixels[64:], bytes(len(pixels)-64))
        pixels, _ = payloads["Adjacent"]
        self.assertEqual(pixels[-32:-28], bytes([0, 180, 0, 255]))
        pixels, _ = payloads["Embedded"]
        pos = (3*8+2)*4
        self.assertEqual(pixels[pos:pos+12], bytes([128, 0, 0, 128, 96, 45, 0, 160, 32, 135, 0, 223]))

    def test_thumbnail_and_preview_sizes(self):
        scene = small_scene(width=800, height=6, background="#01020388")
        crowdraw.build(scene, self.output, self.preview)
        self.inspect(self.output, scene)
        w, h, pixels = crowdraw.decode_png(self.preview.read_bytes())
        self.assertEqual((w, h), (800, 6))
        self.assertEqual(pixels[:4], bytes([1, 2, 3, 255]))

    def test_validation_points_to_fields_and_preserves_existing_outputs(self):
        invalid = [
            (small_scene(width=16385), r"canvas.width.*16384"),
            (small_scene(height=True), "canvas.height"),
            (small_scene(background="#fff"), "canvas.background.*RRGGBB"),
            (small_scene(vector(rectangle("#225577"), opacity=-.1)), r"layers\[0\].opacity"),
            (small_scene(vector(rectangle("#225577"), blendMode="Blur")), "blendMode.*unknown mode"),
            (small_scene(vector({"kind": "path", "d": "M3 5 H", "style": {"fill": "#112233"}})), r"objects\[0\].d"),
            (small_scene(vector({"kind": "path", "d": "M3 5 A5 5 0 2 1 9 9", "style": {"fill": "#112233"}})), "arc flag"),
            (small_scene(vector({"kind": "stroke", "points": [[1, 4, -5]], "style": {"fill": "#112233"}})), "points"),
            (small_scene({"kind": "text"}), "kind.*group, vector, raster"),
            (small_scene({"kind": "raster", "png": "../outside.png"}), "png.*relative"),
            (small_scene({"kind": "raster", "pngBase64": "bad*"}), "pngBase64.*base64"),
            (small_scene({"kind": "raster", "png": "missing.png"}), "png.*could not read"),
            (small_scene({"kind": "raster", "gradient": {"type": "radial", "center": [1, 1], "radius": 1,
                 "stops": [[1, "#ff8800"], [0, "#225566"]]}}), "stops.*ascending"),
        ]
        self.output.write_bytes(b"earlier artwork")
        self.preview.write_bytes(b"earlier preview")
        for scene, message in invalid:
            with self.subTest(message=message):
                with self.assertRaisesRegex(crowdraw.SceneError, message):
                    crowdraw.build(scene, self.output, self.preview, base_dir=self.folder)
                self.assertEqual(self.output.read_bytes(), b"earlier artwork")
                self.assertEqual(self.preview.read_bytes(), b"earlier preview")
        self.assertEqual(set(self.folder.iterdir()), {self.output, self.preview})

    def test_cli_handles_invalid_json(self):
        scene_file = self.folder/"scene.json"
        scene_file.write_text("{oops", encoding="utf-8")
        result = subprocess.run([sys.executable, "-S", str(ROOT/"crowdraw.py"), str(scene_file),
                                 "-o", str(self.output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not read scene JSON", result.stderr)
        self.assertFalse(self.output.exists())
        # Running without site packages disables optional NumPy.
        scene_file.write_text(json.dumps(small_scene(vector(rectangle("#113322")))), encoding="utf-8")
        result = subprocess.run([sys.executable, "-S", str(ROOT/"crowdraw.py"), str(scene_file),
                                 "-o", str(self.output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.output.is_file())


class BlendTests(unittest.TestCase):
    def test_opaque_spec_modes(self):
        # Spec formulas evaluated at b=(.2,.4,.8), s=(.8,.6,.2). For
        # example, Soft Light uses d=((16b-12)b+4)b on red and sqrt(b)
        # on green. The non-separable rows use the specified 0.3/0.59/0.11 luma.
        expected = [
            (204, 153, 51), (41, 61, 41), (51, 102, 51), (0, 0, 0),
            (0, 0, 0), (51, 102, 204), (204, 153, 204), (214, 194, 214),
            (255, 255, 255), (255, 255, 255), (204, 153, 51), (82, 122, 173),
            (89, 114, 180), (173, 133, 82), (128, 128, 128), (204, 153, 51),
            (153, 102, 102), (255, 255, 255), (153, 51, 153), (173, 133, 173),
            (0, 0, 153), (64, 170, 255), (141, 94, 0), (51, 102, 204),
            (141, 94, 0), (114, 161, 255),
        ]
        for mode, rgb in enumerate(expected):
            with self.subTest(mode=crowdraw.BLEND_MODES[mode]):
                pixel = crowdraw.blend_pixel(bytes([51, 102, 204, 255]), bytes([204, 153, 51, 255]), 1, mode)
                self.assertEqual(tuple(pixel), (*rgb, 255))

    def test_partial_alpha_and_special_blend_boundaries(self):
        back = bytes((51, 0, 0, 102))
        source = bytes((0, 102, 0, 204))
        # As=.4, Ab=.4, straight rgb=(.5,0,0) and (0,.5,0).
        self.assertEqual(crowdraw.blend_pixel(back, source, .5, 1), bytes((31, 31, 0, 163)))
        self.assertEqual(crowdraw.blend_pixel(back, source, .5, 7), bytes((51, 51, 0, 163)))
        self.assertEqual(crowdraw.blend_pixel(back, source, .5, 0), bytes((31, 51, 0, 163)))
        self.assertEqual(crowdraw.blend_pixel(bytes(4), source, .5, 1), bytes((0, 51, 0, 102)))
        self.assertEqual(crowdraw.blend_pixel(back, source, .5, 1, 0), back)
        self.assertEqual(crowdraw.burn(1, 0), 1)
        self.assertEqual(crowdraw.dodge(0, 1), 0)

    def test_isolated_group_and_clip_before_base_opacity(self):
        red = rectangle("#ff0000", width=4)
        white = rectangle("#ffffff")
        layers = [
            vector(white, clip=True, opacity=.5),  # no preceding base
            {"kind": "group", "name": "Isolated", "opacity": .5, "children": [
                vector(red, opacity=0),  # fully opaque saved pixels with zero layer opacity
                vector(rectangle("#0000ff"), clip=True),
            ]},
            vector(red, visible=False),
            vector(rectangle("#00ff00"), clip=True),  # a hidden base clips the entire layer
            {"kind": "group", "children": []},
            vector(rectangle("#ff00ff"), clip=True),  # an empty base does the same
        ]
        scene = small_scene(*layers, backgroundHidden=True)
        with tempfile.TemporaryDirectory() as folder:
            art, png = Path(folder)/"a.crowdraw", Path(folder)/"a.png"
            crowdraw.build(scene, art, png)
            _, _, pixels = crowdraw.decode_png(png.read_bytes())
        self.assertEqual(pixels[:4], bytes([255, 255, 255, 128]))
        # Premultiplied (64,64,192,192), unpremultiplied at the PNG boundary.
        self.assertEqual(pixels[4*4:4*5], bytes([85, 85, 255, 192]))

    @unittest.skipIf(crowdraw._np is None, "NumPy is optional")
    def test_optional_numpy_matches_scalar(self):
        source = crowdraw.Surface(256, 256)
        a = crowdraw.Surface(256, 256)
        b = crowdraw.Surface(256, 256)
        source.bounds = (0, 0, 256, 256)
        for x in range(256):
            for y in range(256):
                i = (y*256+x)*4
                source.pixels[i:i+4] = bytes((x, x//2, 0, x))
                a.pixels[i:i+4] = bytes((y//2, y, 0, y))
        b.pixels[:] = a.pixels
        crowdraw.composite(a, source, 1, 0)
        with patch.object(crowdraw, "_np", None):
            crowdraw.composite(b, source, 1, 0)
        self.assertEqual(a.pixels, b.pixels)


class PngTests(unittest.TestCase):
    def test_rgb_transparency_and_greyscale_alpha(self):
        image = fixture_png(2, 1, 2, b"\x00\x01\x02\x03\x04\x05\x06",
                            transparency=struct.pack(">HHH", 1, 2, 3))
        self.assertEqual(crowdraw.decode_png(image), (2, 1, bytes([1, 2, 3, 0, 4, 5, 6, 255])))
        image = fixture_png(2, 1, 4, b"\x00\x5e\x80\x1d\xaa")
        self.assertEqual(crowdraw.decode_png(image), (2, 1, bytes([94, 94, 94, 128, 29, 29, 29, 170])))

    def test_all_scanline_filters_and_adam7(self):
        # Greyscale rows, with the five filters encoding their original values.
        image = fixture_png(3, 5, 0, bytes([
            0, 10, 20, 40, 1, 20, 20, 40, 2, 20, 20, 20, 3, 30, 40, 30, 4, 10, 20, 20,
        ]))
        self.assertEqual(list(crowdraw.decode_png(image)[2][::4]),
                         [10, 20, 40, 20, 40, 80, 40, 60, 100, 50, 95, 127, 60, 115, 147])
        # 2x2 has one pixel in pass 1, one in pass 6, and two in pass 7.
        image = fixture_png(2, 2, 0, bytes([0, 11, 0, 22, 0, 33, 44]), interlace=1)
        self.assertEqual(list(crowdraw.decode_png(image)[2][::4]), [11, 22, 33, 44])

    def test_png_guardrails(self):
        raw = fixture_png(1, 1, 0, b"\0\x11")
        damaged = bytearray(raw)
        damaged[24] ^= 1
        with self.assertRaisesRegex(crowdraw.SceneError, "checksum"):
            crowdraw.decode_png(damaged)
        with self.assertRaisesRegex(crowdraw.SceneError, "exceeds"):
            crowdraw.decode_png(fixture_png(1, 1, 0, b"\0\x11\x11"))
