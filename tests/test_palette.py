import re
from pathlib import Path
from xml.etree import ElementTree

ASSETS = Path("apps/frontend")


def luminance(value):
    rgb = [int(value[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
    return sum(k * v for k, v in zip((0.2126, 0.7152, 0.0722), linear, strict=True))


def test_palette_contrast():
    source = (ASSETS / "studio/palette.css").read_text()
    for theme in ("porcelain", "cobalt"):
        block = source.split(f'[data-palette="{theme}"]')[1].split("}")[0]
        colors = {
            key: luminance(value)
            for key, value in re.findall(r"--([\w-]+):\s*#([a-fA-F0-9]{6});", block)
        }

        def ratio(a, b, colors=colors):
            low, high = sorted([colors[a], colors[b]])
            return (high + 0.05) / (low + 0.05)

        for surface in ("bg", "panel", "surface", "selected", "hover"):
            for text in ("text", "muted", "link", "success", "warning", "error"):
                assert ratio(text, surface) >= 4.5, (theme, text, surface)
            border = "strong-border" if surface == "selected" else "border"
            assert ratio(border, surface) >= 3, (theme, border, surface)
        assert ratio("primary", "on-primary") >= 4.5


def test_brand_geometry():
    folder = ASSETS / "brand"

    def paths(filename):
        return [
            node.attrib["d"] for node in ElementTree.parse(folder / filename).iterfind(".//{*}path")
        ]

    original = paths("tf.svg")
    assert len(original) == 2
    for name in ("tf-porcelain.svg", "tf-cobalt.svg", "favicon.svg"):
        assert paths(name) == original
    for size in (16, 32, 48):
        png = (folder / f"favicon-{size}.png").read_bytes()
        assert png[16:24] == size.to_bytes(4, "big") * 2
