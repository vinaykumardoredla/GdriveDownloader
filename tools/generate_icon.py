"""Generate crisp minimalist Black & White multi-resolution app icons (.ico, .png, .icns)."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT / "assets"


def build_icon_image(size: int = 1024) -> Image.Image:
    """Draw a sleek monochrome black-and-white folder download icon."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = int(size * 0.04)
    radius = int(size * 0.22)

    # Deep obsidian black rounded square with subtle crisp white rim
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=radius,
        fill=(14, 14, 14, 255),
        outline=(255, 255, 255, 42),
        width=max(2, size // 128),
    )

    # Minimalist white folder shape
    fx1 = int(size * 0.18)
    fy1 = int(size * 0.28)
    fx2 = int(size * 0.82)
    fy2 = int(size * 0.77)
    tab_w = int(size * 0.27)
    tab_h = int(size * 0.085)
    frad = int(size * 0.065)

    # Back folder tab (soft light gray)
    draw.rounded_rectangle(
        [fx1, fy1, fx1 + tab_w, fy1 + tab_h + frad],
        radius=int(size * 0.038),
        fill=(212, 212, 212, 255),
    )
    draw.polygon(
        [
            (fx1 + tab_w - int(size * 0.02), fy1),
            (fx1 + tab_w + int(size * 0.06), fy1 + tab_h),
            (fx1 + tab_w - int(size * 0.02), fy1 + tab_h),
        ],
        fill=(212, 212, 212, 255),
    )

    # Crisp pure-white front folder card
    draw.rounded_rectangle(
        [fx1, fy1 + tab_h - int(size * 0.01), fx2, fy2],
        radius=frad,
        fill=(255, 255, 255, 255),
    )

    # Bold pure-black downward download arrow
    cx = size // 2
    shaft_w = int(size * 0.088)
    shaft_top = int(size * 0.43)
    shaft_bot = int(size * 0.59)
    head_w = int(size * 0.145)
    head_bot = int(size * 0.695)

    draw.rounded_rectangle(
        [cx - shaft_w // 2, shaft_top, cx + shaft_w // 2, shaft_bot + int(size * 0.02)],
        radius=int(size * 0.02),
        fill=(14, 14, 14, 255),
    )
    draw.polygon(
        [
            (cx - head_w, shaft_bot - int(size * 0.015)),
            (cx + head_w, shaft_bot - int(size * 0.015)),
            (cx, head_bot),
        ],
        fill=(14, 14, 14, 255),
    )

    # Clean horizontal base bar
    tray_y = int(size * 0.71)
    tray_h = int(size * 0.028)
    tray_w = int(size * 0.25)
    draw.rounded_rectangle(
        [cx - tray_w // 2, tray_y, cx + tray_w // 2, tray_y + tray_h],
        radius=int(tray_h * 0.5),
        fill=(14, 14, 14, 255),
    )

    return img


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    master = build_icon_image(1024)
    png_path = ASSETS_DIR / "app_icon.png"
    ico_path = ASSETS_DIR / "app_icon.ico"

    master.resize((256, 256), Image.Resampling.LANCZOS).save(png_path, format="PNG")
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    master.save(ico_path, format="ICO", sizes=sizes)
    icns_path = ASSETS_DIR / "app_icon.icns"
    try:
        master.save(icns_path, format="ICNS")
        print(f"Generated {ico_path}, {png_path}, and {icns_path}")
    except Exception:
        print(f"Generated {ico_path} and {png_path}")


if __name__ == "__main__":
    main()
