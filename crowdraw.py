#!/usr/bin/env python3
"""Build a layered CrowDraw artwork and optional PNG preview from a scene."""

import argparse
import base64
import binascii
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import plistlib
import re
import struct
import tempfile
import uuid
import warnings
import zipfile
import zlib

try:
    import numpy as _np
except ImportError:
    _np = None


MAX_SIDE = 16384
MAX_COORD = 1_000_000
MAX_DEPTH = 16
SAMPLES = 4
BLEND_MODES = (
    "Normal", "Multiply", "Darken", "Colour Burn", "Linear Burn", "Darker Colour",
    "Lighten", "Screen", "Colour Dodge", "Add", "Lighter Colour", "Overlay",
    "Soft Light", "Hard Light", "Vivid Light", "Linear Light", "Pin Light",
    "Hard Mix", "Difference", "Exclusion", "Subtract", "Divide", "Hue",
    "Saturation", "Colour", "Luminosity",
)
SHAPES = ("rectangle", "ellipse", "polygon", "star")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TRANSPARENT = b"\0" * 4


class SceneError(ValueError):
    """A scene field or asset could not be used."""


def fail(path, message):
    raise SceneError(f"{path}: {message}")


def fields(value, path, allowed, required=()):
    if not isinstance(value, dict):
        fail(path, "expected an object")
    for key in value:
        if key not in allowed:
            fail(f"{path}.{key}", "unknown field")
    for key in required:
        if key not in value:
            fail(f"{path}.{key}", "required")
    return value


def number(value, path, low=-MAX_COORD, high=MAX_COORD, *, integer=False):
    if (type(value) not in (float, int) or not low <= value <= high
            or (integer and value != int(value))):
        fail(path, f"expected {'an integer' if integer else 'a number'} between {low} and {high}")
    return int(value) if integer else value


def string(value, path):
    if not isinstance(value, str) or not value.strip():
        fail(path, "expected a non-empty string")
    try:
        value.encode("utf-8")
    except UnicodeError:
        fail(path, "contains an invalid Unicode character")
    return value


def flag(value, path):
    if type(value) is not bool:
        fail(path, "expected true or false")
    return value


def choice(value, path, options):
    if value not in options:
        fail(path, f"expected one of {', '.join(options)}")
    return value


def array(value, path, minimum=0, maximum=10000):
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        fail(path, f"expected an array with {minimum}–{maximum} entries")
    return value


def point(value, path, low=-MAX_COORD, high=MAX_COORD):
    return [number(v, f"{path}[{i}]", low, high) for i, v in enumerate(array(value, path, 2, 2))]


def colour(value, path):
    if isinstance(value, str):
        if not re.fullmatch(r"#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?", value):
            fail(path, "expected #RRGGBB or #RRGGBBAA")
        rgba = bytes.fromhex(value[1:].ljust(8, "f"))
        return {c: v / 255 for c, v in zip("rgba", rgba)}
    value = fields(value, path, "rgba", "rgb")
    return {c: number(value.get(c, 1), f"{path}.{c}", 0, 1) for c in "rgba"}


def shape(value, path, kind):
    out = {
        "kind": kind,
        "center": point(value.get("center"), f"{path}.center"),
        "size": point(value.get("size"), f"{path}.size", 0.00001),
        "rotation": number(value.get("rotation", 0), f"{path}.rotation"),
        "cornerRadius": number(value.get("cornerRadius", 0), f"{path}.cornerRadius", 0),
    }
    if kind in ("polygon", "star"):
        out["sides"] = number(value.get("sides", 5), f"{path}.sides", 3, 128, integer=True)
    if kind == "star":
        out["innerRatio"] = number(value.get("innerRatio", 0.5), f"{path}.innerRatio", 0.05, 1)
    return out


def shape_fields(kind):
    shared = ("center", "size", "rotation", "cornerRadius")
    if kind == "star":
        return shared + ("sides", "innerRatio")
    if kind == "polygon":
        return shared + ("sides",)
    return shared


def float32(value):
    return struct.unpack("<f", struct.pack("<f", value))[0]


def styles(value, path):
    fields(value, path, ("fill", "stroke", "strokeWidth", "lineCap", "lineJoin", "evenOdd"))
    out = {
        "strokeWidth": number(value.get("strokeWidth", 1 if "stroke" in value else 0),
                              f"{path}.strokeWidth", 0),
        "lineCap": choice(value.get("lineCap", "round"), f"{path}.lineCap", ("butt", "round", "square")),
        "lineJoin": choice(value.get("lineJoin", "round"), f"{path}.lineJoin", ("miter", "round", "bevel")),
        "evenOdd": flag(value.get("evenOdd", False), f"{path}.evenOdd"),
    }
    for key in ("fill", "stroke"):
        if key in value:
            # Swift's binary plist decoder requires Float fields to be exactly
            # representable as Float32, even if the plist stores them as doubles.
            out[key] = {c: float32(v) for c, v in colour(value[key], f"{path}.{key}").items()}
    if "fill" not in out and not ("stroke" in out and out["strokeWidth"]):
        fail(path, "provide a fill or a stroke with positive strokeWidth")
    return out


def uid():
    return str(uuid.uuid4()).upper()


def vector_object(value, path):
    if not isinstance(value, dict):
        fail(path, "expected a vector object")
    kind = choice(value.get("kind"), f"{path}.kind", SHAPES + ("path", "stroke"))
    style = styles(value.get("style", {}), f"{path}.style")
    if kind in SHAPES:
        fields(value, path, ("kind", "style") + shape_fields(kind))
        geometry = {"shape": shape(value, path, kind)}
    elif kind == "path":
        fields(value, path, ("kind", "style", "d", "subpaths"))
        if ("d" in value) == ("subpaths" in value):
            fail(path, "provide exactly one of d or subpaths")
        subpaths = svg_path(value["d"], f"{path}.d") if "d" in value else anchors(value["subpaths"], f"{path}.subpaths")
        geometry = {"path": {"subpaths": subpaths}}
    else:
        fields(value, path, ("kind", "style", "points", "closed", "nib"), ("points",))
        nib = fields(value.get("nib", {}), f"{path}.nib", ("angle", "flatness"))
        points = bytearray()
        for i, entry in enumerate(array(value["points"], f"{path}.points", 1, 4096)):
            at = f"{path}.points[{i}]"
            x, y, width = array(entry, at, 3, 3)
            points.extend(struct.pack("<fff", number(x, at+"[0]"), number(y, at+"[1]"),
                                      number(width, at+"[2]", 0.1)))
        geometry = {"stroke": {
            "p": bytes(points),
            "closed": flag(value.get("closed", False), f"{path}.closed"),
            "nib": {"angle": number(nib.get("angle", 0), f"{path}.nib.angle"),
                    "flatness": number(nib.get("flatness", 0), f"{path}.nib.flatness", 0, 0.95)},
        }}
    return {"id": uid(), "geometry": geometry, "style": style}


def anchors(value, path):
    result = []
    for i, entry in enumerate(array(value, path, 1)):
        at = f"{path}[{i}]"
        fields(entry, at, ("closed", "anchors"), ("anchors",))
        pts = []
        for j, anchor in enumerate(array(entry["anchors"], at+".anchors", 1)):
            here = f"{at}.anchors[{j}]"
            fields(anchor, here, ("p", "handleIn", "handleOut"), ("p",))
            pts.append({k: point(v, f"{here}.{k}") for k, v in anchor.items()})
        result.append({"anchors": pts, "closed": flag(entry.get("closed", False), at+".closed")})
    return result


# SVG paths are stored as absolute cubic anchors. Lines keep their handles absent.
SVG_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
SVG_COMMANDS = "MmLlHhVvCcSsQqTtAaZz"


def svg_path(value, path):
    source = string(value, path)
    if len(source) > 1_000_000:
        fail(path, "path is too long")
    index = 0
    current = (0, 0)
    subpaths = []
    subpath = None
    command = ""
    previous = ""
    control = None

    def skip(comma=False):
        nonlocal index
        while index < len(source) and source[index] in " \t\r\n":
            index += 1
        if comma and index < len(source) and source[index] == ",":
            index += 1
            skip()

    def operand(is_flag=False, comma=True):
        nonlocal index
        skip(comma)
        if is_flag:
            if index < len(source) and source[index] in "01":
                index += 1
                return int(source[index-1])
        else:
            match = SVG_NUMBER.match(source, index)
            if match:
                index = match.end()
                return number(float(match[0]), f"{path} at character {match.start()+1}")
        fail(path, f"expected {'arc flag (0 or 1)' if is_flag else 'a number'} at character {index+1}")

    def move(p):
        nonlocal subpath
        subpath = {"anchors": [{"p": list(p)}], "closed": False}
        subpaths.append(subpath)

    def segment(end, h1=None, h2=None):
        nodes = subpath["anchors"]
        if h1 is not None:
            nodes[-1]["handleOut"] = list(h1)
        anchor = {"p": list(end)}
        if h2 is not None:
            anchor["handleIn"] = list(h2)
        nodes.append(anchor)

    while True:
        skip()
        if index == len(source):
            break
        explicit = source[index] in SVG_COMMANDS
        if explicit:
            command = source[index]
            index += 1
        elif not command:
            fail(path, f"expected a path command at character {index+1}")
        op = command.upper()
        if not subpaths and op != "M":
            fail(path, "start the path with M or m")
        if op == "Z":
            if subpath is not None:
                nodes = subpath["anchors"]
                if len(nodes) > 1 and nodes[0]["p"] == nodes[-1]["p"]:
                    end = nodes.pop()
                    if "handleIn" in end:
                        nodes[0]["handleIn"] = end["handleIn"]
                subpath["closed"] = True
                current = tuple(nodes[0]["p"])
            subpath, command, previous = None, "", op
            continue
        relative = command.islower()
        args = [operand(op == "A" and i in (3, 4), comma=(i > 0 or not explicit))
                for i in range({"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7}[op])]

        def xy(i):
            return add(current if relative else (0, 0), (args[i], args[i+1]))

        end = xy(len(args)-2) if op not in ("H", "V") else current
        if op == "M":
            move(end)
            command = "l" if relative else "L"
        else:
            if subpath is None:
                move(current)
            if op == "H":
                end = (args[0] + (current[0] if relative else 0), current[1])
            elif op == "V":
                end = (current[0], args[0] + (current[1] if relative else 0))
            if op in ("C", "S"):
                first = xy(0) if op == "C" else (
                    sub(mul(current, 2), control) if previous in ("C", "S") else current)
                control = xy(len(args)-4)
                segment(end, first, control)
            elif op in ("Q", "T"):
                control = xy(0) if op == "Q" else (
                    sub(mul(current, 2), control) if previous in ("Q", "T") else current)
                segment(end, lerp(current, control, 2/3), lerp(end, control, 2/3))
            elif op == "A" and current != end and args[0] and args[1]:
                if math.dist(current, end) < 1e-12:
                    segment(end)
                else:
                    if min(abs(args[0]), abs(args[1])) < 1e-12:
                        fail(path, "a nonzero arc radius must be at least 1e-12 pixels")
                    for first, second, destination in arc_cubics(current, end, *args[:5]):
                        segment(destination, first, second)
            elif op != "A" or current != end:
                segment(end)
        current, previous = end, op
    if not subpaths:
        fail(path, "expected a path beginning with M or m")
    return anchors(subpaths, path)


def add(a, b):
    return a[0]+b[0], a[1]+b[1]


def sub(a, b):
    return a[0]-b[0], a[1]-b[1]


def mul(p, k):
    return p[0]*k, p[1]*k


def lerp(a, b, t):
    return add(a, mul(sub(b, a), t))


def dot(a, b):
    return a[0]*b[0] + a[1]*b[1]


def cross(a, b):
    return a[0]*b[1] - a[1]*b[0]


def rotate(p, cos, sin):
    return p[0]*cos-p[1]*sin, p[0]*sin+p[1]*cos


def arc_cubics(start, end, rx, ry, degrees, large, sweep):
    # SVG endpoint arc parameters converted to an ellipse centre and angle range.
    rx, ry = abs(rx), abs(ry)
    phi = math.radians(degrees % 360)
    c, s = math.cos(phi), math.sin(phi)
    x, y = rotate(mul(sub(start, end), 0.5), c, -s)
    scale = max(1, math.hypot(x/rx, y/ry))
    rx, ry = rx*scale, ry*scale
    ux, uy = x/rx, y/ry
    length = math.hypot(ux, uy)
    factor = math.sqrt(max(0, 1-length*length)) * (-1 if large == sweep else 1)
    cx, cy = factor*(uy/length), -factor*(ux/length)
    centre = add(lerp(start, end, 0.5), rotate((cx*rx, cy*ry), c, s))
    a = math.atan2(uy-cy, ux-cx)
    b = math.atan2(-uy-cy, -ux-cx)
    span = (b-a) % math.tau if sweep else -((a-b) % math.tau)
    count = max(1, math.ceil(abs(span)/(math.pi/2)))
    step = span/count

    def transform(p):
        return add(centre, rotate((p[0]*rx, p[1]*ry), c, s))

    for i in range(count):
        a0, a1 = a + step*i, a + step*(i+1)
        p0, p1 = (math.cos(a0), math.sin(a0)), (math.cos(a1), math.sin(a1))
        k = 4/3 * math.tan(step/4)
        first = add(p0, mul((-p0[1], p0[0]), k))
        second = sub(p1, mul((-p1[1], p1[0]), k))
        yield transform(first), transform(second), end if i == count-1 else transform(p1)


def flatten_cubic(a, b, c, d, out, depth=0):
    chord = sub(d, a)
    length = math.hypot(*chord)
    walk = math.dist(a, b) + math.dist(b, c) + math.dist(c, d)
    error = max(abs(cross(chord, sub(b, a))), abs(cross(chord, sub(c, a))))
    if depth == 16 or (walk - length <= 0.10 and error <= 0.08 * length):
        out.append(tuple(d))
        return
    ab, bc, cd = lerp(a, b, 0.5), lerp(b, c, 0.5), lerp(c, d, 0.5)
    left, right = lerp(ab, bc, 0.5), lerp(bc, cd, 0.5)
    middle = lerp(left, right, 0.5)
    flatten_cubic(a, ab, left, middle, out, depth+1)
    flatten_cubic(middle, right, cd, d, out, depth+1)


def path_polylines(subpaths):
    for subpath in subpaths:
        nodes, closed = subpath["anchors"], subpath["closed"]
        pts = [tuple(nodes[0]["p"])]
        for a, b in zip(nodes, nodes[1:] + (nodes[:1] if closed else [])):
            if "handleOut" in a or "handleIn" in b:
                flatten_cubic(a["p"], a.get("handleOut", a["p"]), b.get("handleIn", b["p"]), b["p"], pts)
            else:
                pts.append(tuple(b["p"]))
        pts = [p for i, p in enumerate(pts) if i == 0 or p != pts[i-1]]
        if closed and len(pts) > 1 and pts[0] == pts[-1]:
            pts.pop()
        yield pts, closed


def arc_points(centre, rx, ry, start=0, span=math.tau):
    radius = max(rx, ry, 0.1)
    # Chord sagitta below 0.08 px, with at least 12 segments per circle.
    angle = min(math.pi/6, 2 * math.asin(math.sqrt(min(1, 0.04/radius))))
    steps = max(1, math.ceil(abs(span)/angle))
    for i in range(steps+1):
        theta = start + span*i/steps
        yield centre[0] + rx*math.cos(theta), centre[1] + ry*math.sin(theta)


def rounded_polygon(vertices, radius):
    for i, corner in enumerate(vertices):
        a, b = sub(vertices[i-1], corner), sub(vertices[(i+1) % len(vertices)], corner)
        la, lb = math.hypot(*a), math.hypot(*b)
        u, v = mul(a, 1/la), mul(b, 1/lb)
        angle = math.acos(max(-1, min(1, dot(u, v))))
        if angle < 1e-8 or angle > math.pi-1e-8:
            yield corner
            continue
        tangent = math.tan(angle/2)
        r = min(radius, min(la, lb)/2 * tangent * 0.999)
        first, last = add(corner, mul(u, r/tangent)), add(corner, mul(v, r/tangent))
        bisector = add(u, v)
        centre = add(corner, mul(bisector, r/(math.sin(angle/2)*math.hypot(*bisector))))
        start = math.atan2(first[1]-centre[1], first[0]-centre[0])
        end = math.atan2(last[1]-centre[1], last[0]-centre[0])
        yield from arc_points(centre, r, r, start, math.remainder(end-start, math.tau))


def shape_polygon(spec):
    kind = spec["kind"]
    rx, ry = mul(spec["size"], 0.5)
    radius = spec["cornerRadius"]
    if kind == "ellipse":
        pts = list(arc_points((0, 0), rx, ry))[:-1]
    elif kind == "rectangle":
        r = min(radius, rx, ry)
        if r == 0:
            pts = [(-rx, -ry), (rx, -ry), (rx, ry), (-rx, ry)]
        else:
            pts = []
            for i, (x, y) in enumerate(((rx-r, -ry+r), (rx-r, ry-r), (-rx+r, ry-r), (-rx+r, -ry+r))):
                pts.extend(arc_points((x, y), r, r, (i-1)*math.pi/2, math.pi/2))
    else:
        sides = spec["sides"] * (2 if kind == "star" else 1)
        pts = []
        for i in range(sides):
            a = i*math.tau/sides-math.pi/2
            scale = spec.get("innerRatio", 1) if i % 2 else 1
            pts.append((math.cos(a)*rx*scale, math.sin(a)*ry*scale))
        if radius:
            pts = list(rounded_polygon(pts, radius))
    c, s = math.cos(spec["rotation"]), math.sin(spec["rotation"])
    points = [add(spec["center"], rotate(p, c, s)) for p in pts]
    return [p for i, p in enumerate(points) if p != points[i-1]]


def positive(poly):
    area = sum(cross(a, b) for a, b in zip(poly, poly[1:]+poly[:1]))
    return poly if area >= 0 else poly[::-1]


def line_stroke(paths, width, cap, join):
    """Positive winding strips, outside joins and end caps form one coverage mask."""
    r = width/2
    for pts, closed in paths:
        if len(pts) == 1:
            if cap == "round" and not closed:
                yield list(arc_points(pts[0], r, r))[:-1]
            continue
        units, normals = [], []
        for a, b in zip(pts, pts[1:] + (pts[:1] if closed else [])):
            delta = sub(b, a)
            u = mul(delta, 1/math.hypot(*delta))
            units.append(u)
            normals.append((u[1]*r, -u[0]*r))
        for i, (u, n) in enumerate(zip(units, normals)):
            a, b = pts[i], pts[(i+1) % len(pts)]
            if not closed and cap == "square":
                if i == 0:
                    a = sub(a, mul(u, r))
                if i == len(units)-1:
                    b = add(b, mul(u, r))
            yield [add(a, n), add(b, n), sub(b, n), sub(a, n)]
        if not closed and cap == "round":
            for p in (pts[0], pts[-1]):
                yield list(arc_points(p, r, r))[:-1]
        for i in range(0 if closed else 1, len(units)):
            a, b = units[i-1], units[i]
            turn = cross(a, b)
            if abs(turn) < 1e-10:
                if dot(a, b) < 0 and join == "round":
                    yield list(arc_points(pts[i], r, r))[:-1]
                continue
            sign = 1 if turn > 0 else -1
            p = pts[i]
            na, nb = mul(normals[i-1], sign), mul(normals[i], sign)
            first, last = add(p, na), add(p, nb)
            if join == "round":
                start = math.atan2(na[1], na[0])
                end = math.atan2(nb[1], nb[0])
                yield positive([p] + list(arc_points(p, r, r, start, math.remainder(end-start, math.tau))))
            elif join == "miter":
                tip = add(first, mul(a, cross(sub(last, first), b)/turn))
                yield positive([p, first, tip, last] if math.dist(p, tip) <= 4*r else [p, first, last])
            else:
                yield positive([p, first, last])


def brush_samples(spec):
    points = list(struct.iter_unpack("<fff", spec["p"]))
    n = len(points)
    closed = spec["closed"]

    def at(i):
        return points[i % n if closed else min(n-1, max(0, i))][:2]

    for i in range(n if closed and n > 1 else n-1):
        a, d = at(i), at(i+1)
        b = add(a, mul(sub(d, at(i-1)), 1/6))
        c = sub(d, mul(sub(at(i+2), a), 1/6))
        steps = min(48, max(1, math.ceil(math.dist(a, d)/3)))
        r0, r1 = points[i][2]/2, points[(i+1) % n][2]/2
        for j in range(steps):
            t = j/steps
            u = 1-t
            p = add(add(mul(a, u**3), mul(b, 3*u*u*t)), add(mul(c, 3*u*t*t), mul(d, t**3)))
            yield p, max(0.05, r0+(r1-r0)*t)
    x, y, width = points[0 if closed else -1]
    yield (x, y), max(0.05, width/2)


def brush_polygons(spec):
    angle, flatness = spec["nib"]["angle"], spec["nib"]["flatness"]
    if flatness <= 0.001:
        angle, flatness = 0, 0
    scale = 1-flatness
    c, s = math.cos(angle), math.sin(angle)

    def canvas(p):
        return rotate((p[0], p[1]*scale), c, s)

    previous = None
    for point, radius in brush_samples(spec):
        x, y = rotate(point, c, -s)
        centre = (x, y/scale)
        yield [canvas(p) for p in list(arc_points(centre, radius, radius))[:-1]]
        if previous is not None:
            a, ra = previous
            delta = sub(centre, a)
            length = math.hypot(*delta)
            if length > abs(ra-radius):
                direction = mul(delta, 1/length)
                slope = (ra-radius)/length
                across = mul((direction[1], -direction[0]), math.sqrt(1-slope*slope))
                n1, n2 = add(mul(direction, slope), across), sub(mul(direction, slope), across)
                yield [canvas(p) for p in [add(a, mul(n1, ra)), add(centre, mul(n1, radius)),
                                          add(centre, mul(n2, radius)), add(a, mul(n2, ra))]]
        previous = centre, radius


# Scanline intervals on a 4x grid. Solid interiors become one run, so only edges
# cost more than drawing the same shape without antialiasing.
def scanlines(polygons, width, height, even_odd=False, margin=0):
    start, stop = -margin, height*SAMPLES+margin
    edges = defaultdict(list)
    last = start
    for poly in polygons:
        for a, b in zip(poly, poly[1:]+poly[:1]):
            if a[1] == b[1]:
                continue
            direction = 1
            if a[1] > b[1]:
                a, b, direction = b, a, -1
            first = max(start, math.ceil(a[1]*SAMPLES-0.5))
            end = min(stop, math.ceil(b[1]*SAMPLES-0.5))
            if first >= end:
                continue
            slope = (b[0]-a[0])/(b[1]-a[1])
            edges[first].append((end, slope, a, direction))
            last = max(last, end)
    if not edges:
        return
    active = []
    for y in range(min(edges), last):
        active = [edge for edge in active if edge[0] > y]
        active.extend(edges.get(y, ()))
        at = (y+0.5)/SAMPLES
        crossings = sorted((a[0]+(at-a[1])*slope, direction) for _, slope, a, direction in active)
        inside = 0
        left = 0
        runs = []
        for x, direction in crossings:
            was = inside != 0
            inside = (inside+1) % 2 if even_odd else inside+direction
            if not was and inside:
                left = max(-margin, math.ceil(x*SAMPLES-0.5))
            elif was and not inside:
                right = min(width*SAMPLES+margin, math.ceil(x*SAMPLES-0.5))
                if right > left:
                    runs.append((left, right))
        if runs:
            yield y, runs


def brush_outline(lines, width, height, radius):
    """Approximate a centred uniform outline using a circular kernel on the AA grid."""
    rows = dict(lines)
    if not rows:
        return
    radius *= SAMPLES
    reach = math.floor(radius)
    offsets = [(dy, math.floor(math.sqrt(radius*radius-dy*dy))) for dy in range(-reach, reach+1)]
    for y in range(max(0, min(rows)-reach), min(height*SAMPLES, max(rows)+reach+1)):
        events = defaultdict(int)
        for dy, dx in offsets:
            intervals = merge_runs((x0-dx, x1+dx) for x0, x1 in rows.get(y+dy, ()))
            for x0, x1 in intervals:
                events[x0] += 1
                events[x1] -= 1
            # Track the intersection of eroded intervals separately.
            for x0, x1 in merge_runs(rows.get(y+dy, ())):
                if x1-x0 > 2*dx:
                    events[x0+dx] += len(offsets)+1
                    events[x1-dx] -= len(offsets)+1
        inside = 0
        left = 0
        for x, change in sorted(events.items()):
            was = inside % (len(offsets)+1) > 0 and inside // (len(offsets)+1) < len(offsets)
            inside += change
            now = inside % (len(offsets)+1) > 0 and inside // (len(offsets)+1) < len(offsets)
            if now and not was:
                left = max(0, x)
            elif was and not now:
                right = min(width*SAMPLES, x)
                if right > left:
                    yield y, [(left, right)]


def merge_runs(runs):
    result = []
    for left, right in runs:
        if result and left <= result[-1][1]:
            result[-1] = result[-1][0], max(right, result[-1][1])
        else:
            result.append((left, right))
    return result


def coverage(lines):
    """Yield pixel runs (row, left, right, coverage in sixteenths)."""
    row = -1
    events = defaultdict(int)

    def spans():
        count = 0
        last = 0
        for x, change in sorted(events.items()):
            if count and x > last:
                yield row, last, x, count
            count += change
            last = x

    for y, intervals in lines:
        if y // SAMPLES != row:
            yield from spans()
            row = y // SAMPLES
            events.clear()
        for a, b in intervals:
            first, left = divmod(a, SAMPLES)
            end, right = divmod(b, SAMPLES)
            if first == end:
                events[first] += right-left
                events[first+1] -= right-left
            else:
                events[first] += SAMPLES-left
                events[first+1] += left
                events[end] += right-SAMPLES
                events[end+1] -= right
    yield from spans()


def clamp(x):
    return max(0, min(1, x))


def quantize(x):
    scaled = clamp(x)*255
    whole = int(scaled)
    return whole + (scaled-whole >= 0.5)


def premul(col, gain=1):
    alpha = col["a"]*gain
    return bytes(quantize(col[c]*alpha) for c in "rgb") + bytes([quantize(alpha)])


def union(a, b):
    if a is None or b is None:
        return b if a is None else a
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


class Surface:
    def __init__(self, width, height, clear=TRANSPARENT):
        self.width, self.height = width, height
        self.pixels = bytearray(width*height*4) if clear == TRANSPARENT else bytearray(clear)*(width*height)
        self.bounds = None if clear == TRANSPARENT else (0, 0, width, height)

    def paint(self, lines, colour_value):
        palette = [premul(colour_value, i/(SAMPLES*SAMPLES)) for i in range(SAMPLES*SAMPLES+1)]
        for y, left, right, count in coverage(lines):
            pixel = palette[count]
            if not pixel[3]:
                continue
            self.bounds = union(self.bounds, (left, y, right, y+1))
            start, end = (y*self.width+left)*4, (y*self.width+right)*4
            if pixel[3] == 255:
                self.pixels[start:end] = pixel*(right-left)
            else:
                # Exact integer RGBA8 source-over. A denominator of 255 cannot tie.
                inverse = 255-pixel[3]
                for i in range(start, end, 4):
                    for c, channel in enumerate(pixel):
                        self.pixels[i+c] = channel + (self.pixels[i+c]*inverse+127)//255

    def vector(self, obj):
        geometry, style = obj["geometry"], obj["style"]
        fill, stroke = style.get("fill"), style.get("stroke")
        width = style["strokeWidth"]
        has_stroke = stroke is not None and stroke["a"] and width
        if "stroke" in geometry:
            brush = geometry["stroke"]
            if fill and fill["a"]:
                self.paint(scanlines(brush_polygons(brush), self.width, self.height), fill)
            if has_stroke:
                margin = math.ceil(width*SAMPLES/2)
                lines = scanlines(brush_polygons(brush), self.width, self.height, margin=margin)
                self.paint(brush_outline(lines, self.width, self.height, width/2), stroke)
            return
        if "shape" in geometry:
            paths = [(shape_polygon(geometry["shape"]), True)]
        else:
            paths = list(path_polylines(geometry["path"]["subpaths"]))
        if fill and fill["a"]:
            self.paint(scanlines((pts for pts, _ in paths), self.width, self.height, style["evenOdd"]), fill)
        if has_stroke:
            outlines = line_stroke(paths, width, style["lineCap"], style["lineJoin"])
            self.paint(scanlines(outlines, self.width, self.height), stroke)


# The compositor quantizes back to premultiplied RGBA8 after every sibling pass.
def lum(c):
    return 0.3*c[0] + 0.59*c[1] + 0.11*c[2]


def sat(c):
    return max(c)-min(c)


def set_sat(c, s):
    low, spread = min(c), sat(c)
    return tuple((x-low)*s/spread for x in c) if spread > 0.00001 else (0, 0, 0)


def set_lum(c, light):
    delta = light-lum(c)
    shifted = tuple(v+delta for v in c)
    middle, low, high = lum(shifted), min(shifted), max(shifted)
    if low < 0:
        shifted = tuple(middle+(v-middle)*middle/max(middle-low, 0.00001) for v in shifted)
    if high > 1:
        shifted = tuple(middle+(v-middle)*(1-middle)/max(high-middle, 0.00001) for v in shifted)
    return shifted


def burn(b, s):
    if b >= 1:
        return 1
    return 0 if s <= 0 else 1-min(1, (1-b)/s)


def dodge(b, s):
    if b <= 0:
        return 0
    return 1 if s >= 1 else min(1, b/(1-s))


def hard_light(b, s):
    return b*2*s if s <= 0.5 else 1-(1-b)*(1-(2*s-1))


def soft_light(b, s):
    if s <= 0.5:
        return b-(1-2*s)*b*(1-b)
    d = ((16*b-12)*b+4)*b if b <= 0.25 else math.sqrt(b)
    return b+(2*s-1)*(d-b)


COMPONENT_BLEND = {
    1: lambda b, s: b*s,
    2: min,
    3: burn,
    4: lambda b, s: max(b+s-1, 0),
    6: max,
    7: lambda b, s: b+s-b*s,
    8: dodge,
    9: lambda b, s: min(b+s, 1),
    11: lambda b, s: hard_light(s, b),
    12: soft_light,
    13: hard_light,
    14: lambda b, s: burn(b, 2*s) if s <= 0.5 else dodge(b, 2*(s-0.5)),
    15: lambda b, s: clamp(b+2*s-1),
    16: lambda b, s: min(b, 2*s) if s <= 0.5 else max(b, 2*(s-0.5)),
    # Match the float32 sum used by CrowDraw and the viewer at the step boundary.
    17: lambda b, s: int(float32(float32(b)+float32(s)) >= 1),
    18: lambda b, s: abs(b-s),
    19: lambda b, s: b+s-2*b*s,
    20: lambda b, s: max(b-s, 0),
    21: lambda b, s: 1 if s <= 0 else min(1, b/s),
}
COLOR_BLEND = {
    5: lambda b, s: s if lum(s) < lum(b) else b,
    10: lambda b, s: s if lum(s) > lum(b) else b,
    22: lambda b, s: set_lum(set_sat(s, sat(b)), lum(b)),
    23: lambda b, s: set_lum(set_sat(b, sat(s)), lum(b)),
    24: lambda b, s: set_lum(s, lum(b)),
    25: lambda b, s: set_lum(b, lum(s)),
}


def blend_pixel(back, source, opacity, mode, clip_alpha=255):
    gain = clip_alpha/255 * opacity
    sa = source[3]/255 * gain
    if sa <= 0:
        return back
    remain = 1-sa
    ba = back[3]/255
    alpha = quantize(sa + ba*remain)
    if mode == 0 or not ba:
        rgb = [quantize(s/255*gain + b/255*remain) for b, s in zip(back[:3], source[:3])]
    else:
        straight_source = gain/(255*sa) if sa > 0.00001 else 0
        straight_back = 1/back[3]
        b = tuple(clamp(v*straight_back) for v in back[:3])
        s = tuple(clamp(v*straight_source) for v in source[:3])
        if mode in COLOR_BLEND:
            mixed = COLOR_BLEND[mode](b, s)
        else:
            component = COMPONENT_BLEND[mode]
            mixed = [component(x, y) for x, y in zip(b, s)]
        rgb = [quantize(s/255*gain*(1-ba) + sa*ba*m + b/255*remain)
               for b, s, m in zip(back[:3], source[:3], mixed)]
    return bytes((*rgb, alpha))


def composite(target, source, opacity, mode, clip=None):
    if not source.bounds or opacity <= 0:
        return
    box = source.bounds
    if clip is not None:
        if clip.bounds is None:
            return
        a, b = box, clip.bounds
        box = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    left, top, right, bottom = box
    if right <= left or bottom <= top:
        return
    target.bounds = union(target.bounds, box)
    dest, src = target.pixels, source.pixels
    if _np is not None and opacity == 1 and mode == 0 and clip is None:
        # Same exact integer expression as the scalar path, with bounded workspace.
        d = _np.frombuffer(dest, dtype=_np.uint8).reshape(target.height, target.width, 4)
        s = _np.frombuffer(src, dtype=_np.uint8).reshape(target.height, target.width, 4)
        for y in range(top, bottom, 32):
            target_rows = d[y:min(y+32, bottom), left:right]
            src_rows = s[y:min(y+32, bottom), left:right].astype(_np.uint16)
            target_rows[:] = src_rows + (target_rows*(255-src_rows[:, :, 3:]) + 127)//255
        return
    for y in range(top, bottom):
        start, end = (y*target.width+left)*4, (y*target.width+right)*4
        if opacity == 1 and mode == 0 and clip is None:
            for i in range(start, end, 4):
                alpha = src[i+3]
                if alpha == 255:
                    dest[i:i+4] = src[i:i+4]
                elif alpha:
                    for c in range(4):
                        dest[i+c] = src[i+c] + (dest[i+c]*(255-alpha)+127)//255
        else:
            for i in range(start, end, 4):
                if src[i+3]:
                    clip_alpha = clip.pixels[i+3] if clip is not None else 255
                    dest[i:i+4] = blend_pixel(dest[i:i+4], src[i:i+4], opacity, mode, clip_alpha)


def png_chunk(kind, payload):
    return (struct.pack(">I", len(payload)) + kind + payload
            + struct.pack(">I", zlib.crc32(payload, zlib.crc32(kind))))


def straight_pixel(pixel):
    a = pixel[3]
    if a == 255 or a == 0:
        return pixel
    return bytes(min(255, (c*510+a)//(2*a)) for c in pixel[:3]) + bytes([a])


def png(surface, dpi):
    width, height = surface.width, surface.height
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    parts = [PNG_SIGNATURE, png_chunk(b"IHDR", header), png_chunk(b"sRGB", b"\0")]
    ppm = round(dpi/0.0254)
    if 1 <= ppm <= 0xffffffff:
        parts.append(png_chunk(b"pHYs", struct.pack(">IIB", ppm, ppm, 1)))
    compress = zlib.compressobj(6)
    size = width*4
    for y in range(height):
        row = surface.pixels[y*size:(y+1)*size]
        alpha = row[3::4]
        if alpha.count(255) + alpha.count(0) < width:
            for i in range(0, size, 4):
                if 0 < row[i+3] < 255:
                    row[i:i+4] = straight_pixel(row[i:i+4])
        # Sub filtering reduces gradients and flat spans to small runs of deltas.
        filtered = bytearray(row)
        filtered[4:] = bytes((a-b) & 255 for a, b in zip(row[4:], row))
        data = compress.compress(b"\x01" + filtered)
        if data:
            parts.append(png_chunk(b"IDAT", data))
    parts.append(png_chunk(b"IDAT", compress.flush()))
    parts.append(png_chunk(b"IEND", b""))
    return b"".join(parts)


def paeth(a, b, c):
    p = a+b-c
    pa, pb, pc = abs(p-a), abs(p-b), abs(p-c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def decode_png(data, path="PNG"):
    """Read 8-bit grey, grey+alpha, RGB or RGBA PNG, including Adam7 and tRNS."""
    if not data.startswith(PNG_SIGNATURE):
        fail(path, "expected a PNG file")
    cursor = 8
    header = None
    chunks = []
    transparency = None
    ended = False
    while cursor+12 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, cursor)
        end = cursor+8+length
        if end+4 > len(data):
            fail(path, "truncated PNG chunk")
        payload = memoryview(data)[cursor+8:end]
        crc = struct.unpack_from(">I", data, end)[0]
        if zlib.crc32(payload, zlib.crc32(kind)) != crc:
            fail(path, f"bad PNG checksum in {kind.decode('ascii', 'replace')}")
        if header is None and kind != b"IHDR":
            fail(path, "PNG IHDR must come first")
        if kind == b"IHDR":
            if header is not None or length != 13:
                fail(path, "invalid PNG header")
            header = struct.unpack(">IIBBBBB", payload)
        elif kind == b"IDAT":
            chunks.append(payload)
        elif kind == b"tRNS":
            if chunks or transparency is not None:
                fail(path, "PNG transparency must precede image data")
            transparency = payload
        elif kind == b"IEND":
            if length or end+4 != len(data):
                fail(path, "invalid PNG end marker")
            ended = True
            break
        elif kind != b"PLTE" and not (kind[0] & 32):
            fail(path, f"unsupported critical PNG chunk {kind.decode('ascii', 'replace')}")
        cursor = end+4
    if not ended or not chunks:
        fail(path, "PNG is missing image data or IEND")
    w, h, bits, kind, compression, filters, interlace = header
    number(w, path+".width", 1, MAX_SIDE, integer=True)
    number(h, path+".height", 1, MAX_SIDE, integer=True)
    if bits != 8 or kind not in (0, 2, 4, 6) or compression or filters or interlace not in (0, 1):
        fail(path, "use an 8-bit greyscale, grey+alpha, RGB, or RGBA PNG")
    if transparency is not None:
        if kind not in (0, 2) or len(transparency) != (2 if kind == 0 else 6):
            fail(path, "invalid PNG tRNS chunk")
        transparent = struct.unpack(">H" if kind == 0 else ">HHH", transparency)
    else:
        transparent = None
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[kind]
    passes = ((0, 0, 1, 1),)
    if interlace:
        passes = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
                  (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
    sizes = [(len(range(x, w, dx)), len(range(y, h, dy))) for x, y, dx, dy in passes]
    expected = sum((pw*channels+1)*ph for pw, ph in sizes if pw)
    reader = zlib.decompressobj()
    raw = bytearray()
    try:
        for chunk in chunks:
            raw.extend(reader.decompress(chunk, expected+1-len(raw)))
            if len(raw) > expected or reader.unused_data:
                fail(path, "PNG data exceeds the size in IHDR")
    except zlib.error as exc:
        fail(path, f"invalid PNG compression ({exc})")
    if len(raw) != expected or not reader.eof:
        fail(path, "incomplete PNG image data")

    rgba = bytearray(w*h*4)
    offset = 0
    for (x, y, dx, dy), (pw, ph) in zip(passes, sizes):
        if not pw:
            continue
        stride = pw*channels
        previous = bytearray(stride)
        for j in range(ph):
            mode = raw[offset]
            row = raw[offset+1:offset+1+stride]
            offset += 1+stride
            if mode > 4:
                fail(path, f"invalid PNG scanline filter {mode}")
            if mode:
                for i in range(len(row)):
                    left = row[i-channels] if i >= channels else 0
                    above = previous[i]
                    upper_left = previous[i-channels] if i >= channels else 0
                    prediction = (left, above, (left+above)//2)[mode-1] if mode < 4 else paeth(left, above, upper_left)
                    row[i] = (row[i]+prediction) & 255
            start = ((y+j*dy)*w+x)*4
            if kind == 6 and dx == 1:
                rgba[start:start+stride] = row
            else:
                for i in range(pw):
                    pixel = row[i*channels:i*channels+channels]
                    if kind == 6:
                        rgb, alpha = pixel[:3], pixel[3]
                    elif kind == 4:
                        rgb, alpha = pixel[:1]*3, pixel[1]
                    else:
                        rgb = pixel*3 if kind == 0 else pixel
                        alpha = 0 if transparent == tuple(pixel) else 255
                    at = start+i*dx*4
                    rgba[at:at+4] = rgb+bytes([alpha])
            previous = row
    return w, h, rgba


def bilinear(pixels, w, h, x, y):
    x, y = min(w-1, max(0, x)), min(h-1, max(0, y))
    x0, y0 = int(x), int(y)
    a, b = x-x0, y-y0
    i = (y0*w+x0)*4
    j = i + (4 if x0+1 < w else 0)
    k = w*4 if y0+1 < h else 0
    if a == 0 and b == 0:
        return pixels[i:i+4]
    return bytes(math.floor((pixels[i+c]*(1-a)+pixels[j+c]*a)*(1-b)
                            + (pixels[i+k+c]*(1-a)+pixels[j+k+c]*a)*b+0.5)
                 for c in range(4))


def thumbnail(surface):
    w, h = surface.width, surface.height
    scale = min(1, 768/max(w, h))
    if scale == 1:
        return surface
    tw, th = max(1, int(w*scale+0.5)), max(1, int(h*scale+0.5))
    result = Surface(tw, th)
    for y in range(th):
        for x in range(tw):
            at = (y*tw+x)*4
            result.pixels[at:at+4] = bilinear(surface.pixels, w, h, (x+0.5)*w/tw-0.5, (y+0.5)*h/th-0.5)
    return result


def gradient_spec(value, path):
    if not isinstance(value, dict):
        fail(path, "expected a gradient object")
    kind = choice(value.get("type"), f"{path}.type", ("linear", "radial"))
    geometry = ("from", "to") if kind == "linear" else ("center", "radius")
    fields(value, path, ("type", "stops", "shape")+geometry, ("stops",)+geometry)
    stops = []
    for i, stop in enumerate(array(value["stops"], path+".stops", 2, 256)):
        at = f"{path}.stops[{i}]"
        position, paint = array(stop, at, 2, 2)
        position = number(position, at+"[0]", 0, 1)
        if stops and position < stops[-1][0]:
            fail(at+"[0]", "gradient stop positions must be in ascending order")
        col = colour(paint, at+"[1]")
        stops.append((position, tuple(col[c]*col["a"] for c in "rgb")+(col["a"],)))
    result = {"type": kind, "stops": stops}
    if kind == "linear":
        start, end = (point(value[k], path+"."+k) for k in geometry)
        if math.dist(start, end) < 0.00001:
            fail(path+".to", "linear gradient endpoints must be distinct")
        result.update(start=start, end=end)
    else:
        result.update(center=point(value["center"], path+".center"),
                      radius=number(value["radius"], path+".radius", 0.00001))
    if "shape" in value:
        at = path+".shape"
        spec = value["shape"]
        if not isinstance(spec, dict):
            fail(at, "expected a shape object")
        shape_kind = choice(spec.get("kind"), at+".kind", SHAPES)
        fields(spec, at, ("kind",)+shape_fields(shape_kind))
        result["shape"] = shape(spec, at, shape_kind)
    return result


def render_gradient(surface, spec):
    stops = spec["stops"]
    positions = [pos for pos, _ in stops]
    if spec["type"] == "linear":
        origin = spec["start"]
        axis = sub(spec["end"], origin)
        dx, dy = mul(axis, 1/dot(axis, axis))

        def at(x, y):
            return (x-origin[0])*dx+(y-origin[1])*dy
    else:
        origin = spec["center"]
        radius = spec["radius"]

        def at(x, y):
            return math.hypot(x-origin[0], y-origin[1])/radius

    w, h = surface.width, surface.height
    if "shape" in spec:
        runs = coverage(scanlines([shape_polygon(spec["shape"])], w, h))
    else:
        runs = ((y, 0, w, SAMPLES*SAMPLES) for y in range(h))
    for y, left, right, count in runs:
        gain = count/(SAMPLES*SAMPLES)
        surface.bounds = union(surface.bounds, (left, y, right, y+1))
        first = (y*w+left)*4
        if spec["type"] == "linear" and dx == 0:
            pixel = gradient_pixel(at(left+0.5, y+0.5), positions, stops, gain)
            surface.pixels[first:first+4*(right-left)] = pixel*(right-left)
            continue
        for x in range(left, right):
            i = (y*w+x)*4
            surface.pixels[i:i+4] = gradient_pixel(at(x+0.5, y+0.5), positions, stops, gain)


def gradient_pixel(t, positions, stops, gain):
    index = bisect_right(positions, t)
    if index == 0:
        channels = stops[0][1]
    elif index == len(stops):
        channels = stops[-1][1]
    else:
        a, before = stops[index-1]
        b, after = stops[index]
        u = (t-a)/(b-a)
        channels = (v+(w-v)*u for v, w in zip(before, after))
    return bytes(quantize(v*gain) for v in channels)


def render_png(surface, layer, directory, path):
    if "pngBase64" in layer:
        encoded = layer["pngBase64"].removeprefix("data:image/png;base64,")
        try:
            data = base64.b64decode("".join(encoded.split()), validate=True)
        except (ValueError, binascii.Error):
            fail(path+".pngBase64", "invalid base64 PNG")
        asset = path+".pngBase64"
    else:
        asset = path+".png"
        try:
            file = (directory/layer["png"]).resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            fail(asset, f"could not resolve {layer['png']!r} ({exc})")
        if not file.is_relative_to(directory):
            fail(asset, "use a PNG beside the scene or in a child folder")
        try:
            data = file.read_bytes()
        except OSError as exc:
            fail(asset, f"could not read {layer['png']!r} ({exc})")
    w, h, pixels = decode_png(data, asset)
    for i in range(0, len(pixels), 4):
        a = pixels[i+3]
        if a != 255:
            for c in range(3):
                pixels[i+c] = (pixels[i+c]*a+127)//255

    x, y, scale = (layer[k] for k in ("x", "y", "scale"))
    left, top = max(0, math.floor(x)), max(0, math.floor(y))
    right = min(surface.width, math.ceil(x+w*scale))
    bottom = min(surface.height, math.ceil(y+h*scale))
    if left >= right or top >= bottom:
        return
    surface.bounds = left, top, right, bottom
    for row in range(top, bottom):
        start = (row*surface.width+left)*4
        if scale == 1 and int(x) == x and int(y) == y:
            src = ((row-int(y))*w+left-int(x))*4
            length = (right-left)*4
            surface.pixels[start:start+length] = pixels[src:src+length]
            continue
        cy = (row+0.5-y)/scale-0.5
        gy = max(0, min(y+h*scale, row+1)-max(y, row))
        for col in range(left, right):
            gx = max(0, min(x+w*scale, col+1)-max(x, col))
            pixel = bilinear(pixels, w, h, (col+0.5-x)/scale-0.5, cy)
            if gx*gy < 1:
                pixel = bytes(math.floor(v*gx*gy+0.5) for v in pixel)
            dest = (row*surface.width+col)*4
            surface.pixels[dest:dest+4] = pixel


def layer_spec(value, path, depth=0):
    if not isinstance(value, dict):
        fail(path, "expected a layer object")
    if depth > MAX_DEPTH:
        fail(path, f"groups can nest at most {MAX_DEPTH} levels")
    kind = choice(value.get("kind"), f"{path}.kind", ("group", "vector", "raster"))
    base = ("kind", "name", "opacity", "blendMode", "visible", "clip")
    name = string(value.get("name", kind.title()), path+".name")
    mode_name = string(value.get("blendMode", "Normal"), path+".blendMode")
    mode_key = " ".join(mode_name.lower().split()).replace("color", "colour")
    indices = {name.lower(): i for i, name in enumerate(BLEND_MODES)}
    if mode_key not in indices:
        fail(path+".blendMode", f"unknown mode {mode_name!r}. Choose from {', '.join(BLEND_MODES)}")
    record = {"id": uid(), "kind": kind, "hasMask": False, "properties": {
        "name": name,
        "opacity": number(value.get("opacity", 1), path+".opacity", 0, 1),
        "blendMode": indices[mode_key],
        "isVisible": flag(value.get("visible", True), path+".visible"),
        "isClippingMask": flag(value.get("clip", False), path+".clip"),
        "isExpanded": True,
    }}
    if kind == "group":
        fields(value, path, base+("children",), ("children",))
        content = layer_list(value["children"], path+".children", depth+1)
        record["children"] = [child[0] for child in content]
    elif kind == "vector":
        fields(value, path, base+("objects",), ("objects",))
        content = [vector_object(obj, f"{path}.objects[{i}]")
                   for i, obj in enumerate(array(value["objects"], path+".objects"))]
    elif "gradient" in value:
        fields(value, path, base+("gradient",))
        content = {"gradient": gradient_spec(value["gradient"], path+".gradient")}
    else:
        fields(value, path, base+("png", "pngBase64", "x", "y", "scale"))
        keys = [k for k in ("png", "pngBase64") if k in value]
        if len(keys) != 1:
            fail(path, "raster layer needs exactly one of png, pngBase64, or gradient")
        key = keys[0]
        asset = string(value[key], path+"."+key)
        if key == "png" and (Path(asset).is_absolute() or "\0" in asset or ".." in Path(asset).parts):
            fail(path+".png", "use a path relative to the scene folder")
        content = {key: asset, "x": number(value.get("x", 0), path+".x"),
                   "y": number(value.get("y", 0), path+".y"),
                   "scale": number(value.get("scale", 1), path+".scale", 0.00001, MAX_SIDE)}
    return record, content, path


def layer_list(value, path, depth=0):
    return [layer_spec(layer, f"{path}[{i}]", depth) for i, layer in enumerate(array(value, path))]


def manifest_records(layers, visible=True):
    for layer in layers:
        shown = visible and layer["properties"]["isVisible"]
        yield layer, shown
        yield from manifest_records(layer.get("children", ()), shown)


def write_layer(archive, name, pixels):
    # One raw bitstream, chopped into small blocks so no full layer copy is needed.
    with archive.open(name, "w") as stream:
        view = memoryview(pixels)
        for offset in range(0, len(view), 1024*1024):
            block = view[offset:offset+1024*1024]
            stream.write(b"bvx-"+struct.pack("<I", len(block)))
            stream.write(block)
        stream.write(b"bvx$")


def render_layers(archive, layers, target, directory, composite_visible=True):
    base_exists = False
    base = None
    for record, content, path in layers:
        properties = record["properties"]
        kind = record["kind"]
        clipped = properties["isClippingMask"]
        visible = (composite_visible and properties["isVisible"]
                   and not (clipped and base_exists and base is None))
        if not clipped:
            base_exists, base = True, None
        if kind == "group" and not content:
            continue
        source = Surface(target.width, target.height)
        if kind == "group":
            render_layers(archive, content, source, directory, visible)
        else:
            if kind == "vector":
                for obj in content:
                    source.vector(obj)
                archive.writestr(f"layers/{record['id']}.vector", plistlib.dumps(
                    {"version": 1, "objects": content}, fmt=plistlib.FMT_BINARY))
            elif "gradient" in content:
                render_gradient(source, content["gradient"])
            else:
                render_png(source, content, directory, path)
            write_layer(archive, f"layers/{record['id']}.rgba", source.pixels)
        if visible:
            composite(target, source, properties["opacity"], properties["blendMode"], base if clipped else None)
            if not clipped:
                base = source
        del source


def stage_file(path):
    return tempfile.NamedTemporaryFile(dir=path.parent, prefix=".crowdraw-", delete=False)


def build(scene, output, preview=None, *, base_dir=None):
    """Write output and optional preview, returning the manifest.

    scene may be a mapping (assets relative to base_dir or cwd) or a JSON path
    (assets relative to that file by default). Output paths may be str or Path.
    """
    source_path = None
    if isinstance(scene, (str, os.PathLike)):
        source_path = Path(scene).resolve()
        try:
            scene = json.loads(source_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError) as exc:
            fail(str(source_path), f"could not read scene JSON ({exc})")
    directory = Path(base_dir).resolve() if base_dir is not None else (
        source_path.parent if source_path is not None else Path.cwd())
    fields(scene, "scene", ("canvas", "layers"), ("layers",))
    canvas = fields(scene.get("canvas", {}), "canvas",
                    ("width", "height", "dpi", "background", "backgroundHidden", "name"))
    w, h = (number(canvas.get(key, 2048), "canvas."+key, 1, MAX_SIDE, integer=True)
            for key in ("width", "height"))
    dpi = number(canvas.get("dpi", 264), "canvas.dpi", 0.01, 100000)
    name = string(canvas.get("name", "Untitled Artwork"), "canvas.name")
    hidden = flag(canvas.get("backgroundHidden", False), "canvas.backgroundHidden")
    background = colour(canvas.get("background", "#ffffff"), "canvas.background")
    layers = layer_list(scene["layers"], "layers")
    leaves = [(layer, visible) for layer, visible in manifest_records([layer[0] for layer in layers])
              if layer["kind"] != "group"]
    if len(leaves) > 999:
        fail("layers", "CrowDraw accepts at most 999 raster and vector layers, including group children")
    layer_bytes = w*h*4
    if w*h > 4096**2 or layer_bytes*len(leaves) > 256*1024**2:
        warnings.warn("Large artwork: reduce canvas dimensions or layer count if the sandbox or CrowDraw runs out of memory.",
                      RuntimeWarning, stacklevel=2)

    active = next((layer["id"] for layer, shown in reversed(leaves) if shown and layer["kind"] == "vector"), None)
    if active is None and leaves:
        active = next((layer["id"] for layer, shown in reversed(leaves) if shown), leaves[-1][0]["id"])
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = {
        "format": "crowdraw", "version": 4 if any(layer["kind"] == "vector" for layer, _ in leaves) else 1,
        "id": uid(), "name": name, "width": w, "height": h, "dpi": dpi,
        "background": background, "backgroundHidden": hidden,
        "layers": [layer[0] for layer in layers], "created": now, "modified": now,
    }
    if active:
        manifest["activeLayerID"] = active

    output = Path(output).resolve()
    preview = Path(preview).resolve() if preview is not None else None
    if output == source_path or (preview is not None and preview in (output, source_path)):
        fail("output", "scene, artwork and preview paths must be different")
    for destination in (output, preview):
        if destination is not None and destination.is_dir():
            fail("output", f"{destination} is a folder. Choose a filename")
    root = Surface(w, h, TRANSPARENT if hidden else premul(dict(background, a=1)))
    staged = []
    try:
        with stage_file(output) as file:
            staged.append((Path(file.name), output))
            with zipfile.ZipFile(file, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                archive.writestr("document.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
                render_layers(archive, layers, root, directory)
                small = thumbnail(root)
                thumb_png = png(small, dpi)
                archive.writestr("thumbnail.png", thumb_png)
        if preview is not None:
            with stage_file(preview) as file:
                staged.append((Path(file.name), preview))
                file.write(thumb_png if small is root else png(root, dpi))
        for source, destination in staged:
            source.replace(destination)
    finally:
        for source, _ in staged:
            source.unlink(missing_ok=True)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scene", help="scene JSON file")
    parser.add_argument("-o", "--output", required=True, help="output .crowdraw file")
    parser.add_argument("--preview", help="optional full-size PNG preview")
    args = parser.parse_args()
    try:
        build(args.scene, args.output, args.preview)
    except (SceneError, OSError, RecursionError, MemoryError) as exc:
        detail = str(exc) or "reduce the canvas size or number of layers"
        parser.exit(1, f"crowdraw: {detail}\n")


if __name__ == "__main__":
    main()
