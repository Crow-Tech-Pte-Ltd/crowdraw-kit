# Scene JSON

Coordinates are canvas pixels, with x right and y down. List layers, group children, and vector objects **bottom to top**. Use [the JSON Schema](scene.schema.json) for field validation.

```json
{
  "canvas": {"name": "Orange Moon", "width": 800, "height": 600, "background": "#142638"},
  "layers": [
    {
      "kind": "vector",
      "name": "Moon",
      "objects": [
        {"kind": "ellipse", "center": [400, 300], "size": [260, 260], "style": {"fill": "#ffc073"}}
      ]
    }
  ]
}
```

## Canvas and layers

- **Canvas** defaults to `2048 × 2048`, `264` dpi, opaque white, and `Untitled Artwork`. Use `backgroundHidden: true` for transparency. The maximum side is 16,384 px. The writer warns about memory for large canvases or layer stacks, and CrowDraw applies device-specific limits.
- **All layers** take `name`, `opacity` (0–1, default 1), `blendMode` (default Normal), `visible` (default true), and `clip` (default false).
- **Groups** use `"kind": "group"` and `children`. Children composite in isolation. `clip: true` borrows alpha from the preceding non-clipped sibling before that sibling's opacity. A hidden or empty base hides its clipped siblings. With no preceding base, the layer renders normally.
- **Colours** use `"#RRGGBB"`, `"#RRGGBBAA"`, or `{"r": 1, "g": 0.5, "b": 0, "a": 1}` in straight sRGB. Object colour components range from 0–1 and `a` defaults to 1.

## Vector objects

A vector layer has `"kind": "vector"` and an `objects` array. Each object has `kind` and `style`.

| Kind | Geometry |
| --- | --- |
| `rectangle`, `ellipse`, `polygon`, `star` | `center: [x,y]`, `size: [width,height]`. Optional `rotation` in clockwise radians. `cornerRadius` rounds rectangles, polygons and stars. `sides` defaults to 5 for polygons and stars. `innerRatio` defaults to 0.5 for stars (0.05–1). |
| `path` | SVG path `d` with absolute or relative M/L/H/V/C/S/Q/T/A/Z. Alternatively, `subpaths: [{"closed": true, "anchors": [{"p": [x,y]}, …]}]`. Anchors can have absolute `handleIn` and `handleOut` points. |
| `stroke` | `points: [[x,y,fullWidth], …]`. Optional `closed` and `nib: {"angle": 0.4, "flatness": 0.65}`. Angles are clockwise radians, flatness is 0–0.95. The brush uses the style's fill for its swept shape. |

Use `style.fill` and/or `style.stroke`, with `strokeWidth` in pixels (default 1 when a stroke colour is provided). `lineCap` takes `butt`, `round` or `square`. `lineJoin` takes `miter`, `round` or `bevel`. Both default to `round`. `evenOdd: true` makes nested path contours into holes. Vector edges use 4×4 coverage sampling. Brush outlines, curve flattening and antialiasing can vary slightly after CrowDraw rerenders an edited object.

## Raster layers

Use `"kind": "raster"` and one of these sources.

| Source | Fields |
| --- | --- |
| File | `"png": "texture.png"` relative to the scene folder. Optional `x`, `y`, `scale` default to 0, 0, 1. |
| Embedded | `"pngBase64": "..."` works with the same placement fields. A `data:image/png;base64,` prefix is accepted. |
| Linear gradient | `"gradient": {"type":"linear", "from":[0,0], "to":[0,800], "stops":[[0,"#24365c"],[1,"#f7c984"]]}` |
| Radial gradient | Same `stops` with `"type":"radial"`, `center: [x,y]`, and `radius` in pixels. |

Use sRGB 8-bit grey, grey+alpha, RGB or RGBA PNGs. Gradient stop offsets must ascend within 0–1. Equal offsets make a hard transition. A gradient fills the canvas or takes `shape` with a shape kind and geometry. Raster layers stay editable as pixels.

Blend names are case-insensitive and accept **Color** for **Colour**. Modes are Normal, Multiply, Darken, Colour Burn, Linear Burn, Darker Colour, Lighten, Screen, Colour Dodge, Add, Lighter Colour, Overlay, Soft Light, Hard Light, Vivid Light, Linear Light, Pin Light, Hard Mix, Difference, Exclusion, Subtract, Divide, Hue, Saturation, Colour, and Luminosity.

This scene format omits editable text and layer masks. Clipping and transparent vector or raster content cover many masking use cases.
