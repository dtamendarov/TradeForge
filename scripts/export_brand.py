"""Export TradeForge artwork from the original SVG with the existing Playwright tooling."""

import base64
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

frontend = Path(__file__).resolve().parents[1] / "apps/frontend"
brand = frontend / "brand"
source = (brand / "tf.svg").read_text()
palette = (frontend / "studio/palette.css").read_text()


def colored(mark, mint):
    return re.sub(r"var\(--mint, [^)]+\)", mint, re.sub(r"var\(--mark, [^)]+\)", mark, source))


def export():
    for name in ("porcelain", "cobalt"):
        block = palette.split(f'[data-palette="{name}"]')[1].split("}")[0]
        colors = dict(re.findall(r"--([\w-]+):\s*(#\w+)", block))
        (brand / f"tf-{name}.svg").write_text(colored(colors["mark"], colors["mint"]))
    artwork = colored("#FFFFFF", "#43D9BF").split(">", 1)[1].split("</svg>")[0]
    square = f"""<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 384 384">
  <rect width="384" height="384" rx="84" fill="#2454CE"/>
  <g transform="translate(38.5 76)">{artwork}  </g>
</svg>
"""
    (brand / "favicon.svg").write_text(square)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        for size in (16, 32, 48):
            png = page.evaluate(
                """async ([svg,size])=>{
              const image=new Image()
              image.src="data:image/svg+xml,"+encodeURIComponent(svg)
              await image.decode()
              const canvas=document.createElement("canvas")
              canvas.width=canvas.height=size
              canvas.getContext("2d").drawImage(image,0,0,size,size)
              return canvas.toDataURL().split(",")[1]
            }""",
                [square, size],
            )
            (brand / f"favicon-{size}.png").write_bytes(base64.b64decode(png))
        browser.close()


if __name__ == "__main__":
    export()
