"""Generate crisp cross-platform MediaPull icons (PNG, ICO, ICNS) using Pillow."""

from pathlib import Path
import shutil
import subprocess
import sys

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT / "packaging" / "assets"


def draw_icon(size: int = 1024) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded square gradient background (dark obsidian -> deep indigo -> cyan accent glow)
    pad = int(size * 0.06)
    radius = int(size * 0.22)
    mask = Image.new("L", (size, size), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle([pad, pad, size - pad, size - pad], radius=radius, fill=255)

    bg = Image.new("RGBA", (size, size), (11, 13, 18, 255))
    bg_px = bg.load()
    for y in range(size):
        t = y / max(1, size - 1)
        r = int(10 + 14 * (1 - t) + 6 * t)
        g = int(18 + 42 * (1 - t) + 12 * t)
        b = int(34 + 68 * (1 - t) + 28 * t)
        for x in range(size):
            tx = x / max(1, size - 1)
            rr = min(255, int(r + 10 * tx))
            gg = min(255, int(g + 85 * (1 - abs(tx - 0.5) * 1.4) * (1 - t * 0.6)))
            bb = min(255, int(b + 125 * (1 - abs(tx - 0.5) * 1.1) * (1 - t * 0.45)))
            bg_px[x, y] = (rr, gg, bb, 255)
    img.paste(bg, (0, 0), mask)

    # Subtle inner border ring
    border_w = max(2, int(size * 0.018))
    draw.rounded_rectangle(
        [pad + border_w // 2, pad + border_w // 2, size - pad - border_w // 2, size - pad - border_w // 2],
        radius=radius - border_w // 2,
        outline=(56, 224, 255, 110),
        width=border_w,
    )

    # Download arrow + tray glyph
    cx = size // 2
    stroke = int(size * 0.092)
    cyan = (240, 252, 255, 255)
    accent = (0, 212, 255, 255)

    # Glow circle behind arrow
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse([size * 0.24, size * 0.20, size * 0.76, size * 0.72], fill=(0, 212, 255, 42))
    img = Image.alpha_composite(img, glow)
    draw = ImageDraw.Draw(img)

    # Shaft
    y_top = int(size * 0.24)
    y_mid = int(size * 0.59)
    draw.line([(cx, y_top), (cx, y_mid)], fill=cyan, width=stroke)
    draw.ellipse([cx - stroke // 2, y_top - stroke // 2, cx + stroke // 2, y_top + stroke // 2], fill=cyan)

    # Arrow head
    head_half = int(size * 0.19)
    head_y = int(size * 0.45)
    draw.polygon(
        [
            (cx, y_mid + int(stroke * 0.55)),
            (cx - head_half - int(stroke * 0.35), head_y),
            (cx - head_half + int(stroke * 0.45), head_y - int(stroke * 0.25)),
            (cx, y_mid - int(stroke * 0.3)),
            (cx + head_half - int(stroke * 0.45), head_y - int(stroke * 0.25)),
            (cx + head_half + int(stroke * 0.35), head_y),
        ],
        fill=cyan,
    )

    # Tray bar
    tray_l = int(size * 0.24)
    tray_r = int(size * 0.76)
    tray_y = int(size * 0.74)
    tray_up = int(size * 0.65)
    draw.line([(tray_l, tray_up), (tray_l, tray_y), (tray_r, tray_y), (tray_r, tray_up)], fill=accent, width=int(stroke * 0.85), joint="curve")
    cap_r = int(stroke * 0.425)
    for px, py in ((tray_l, tray_up), (tray_r, tray_up), (tray_l, tray_y), (tray_r, tray_y)):
        draw.ellipse([px - cap_r, py - cap_r, px + cap_r, py + cap_r], fill=accent)

    return img


def _save_icns(master: Image.Image, icns_path: Path) -> None:
    if sys.platform == "darwin" and shutil.which("iconutil"):
        iconset = ASSETS_DIR / "MediaPull.iconset"
        shutil.rmtree(iconset, ignore_errors=True)
        iconset.mkdir(parents=True, exist_ok=True)
        try:
            for sz in (16, 32, 128, 256, 512):
                master.resize((sz, sz), Image.LANCZOS).save(iconset / f"icon_{sz}x{sz}.png")
                master.resize((sz * 2, sz * 2), Image.LANCZOS).save(iconset / f"icon_{sz}x{sz}@2x.png")
            subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(icns_path)], check=True)
            return
        finally:
            shutil.rmtree(iconset, ignore_errors=True)
    master.save(icns_path, format="ICNS")


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    master = draw_icon(1024)
    master.save(ASSETS_DIR / "icon.png", format="PNG")
    master.save(
        ASSETS_DIR / "icon.ico",
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    _save_icns(master, ASSETS_DIR / "icon.icns")
    print(f"Generated icons in {ASSETS_DIR}")


if __name__ == "__main__":
    main()
