#!/usr/bin/env python3
"""Generate crisp macOS .iconset PNGs for CodexManager using Pillow (2x supersampled)."""

from __future__ import annotations

import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter


def _rounded_rect_mask(size: int, radius: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)
    return mask


def render_master_icon(size: int = 1024) -> Image.Image:
    ss = size * 2  # 2x supersampling for clean anti-aliased edges
    img = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))

    # macOS Big Sur / Sequoia icon inset (~100px on 1024px canvas)
    pad = int(ss * 0.095)
    box_w = ss - pad * 2
    radius = int(box_w * 0.225)

    # Background vertical-diagonal dark slate gradient
    bg = Image.new("RGBA", (box_w, box_w), (0, 0, 0, 255))
    bg_px = bg.load()
    assert bg_px is not None
    for y in range(box_w):
        ty = y / max(1, box_w - 1)
        for x in range(box_w):
            tx = x / max(1, box_w - 1)
            # Subtle radial glow near top-center emerald/teal
            dx = (tx - 0.5) * 1.35
            dy = (ty - 0.22) * 1.35
            dist = math.hypot(dx, dy)
            glow = max(0.0, 1.0 - dist * 1.15) ** 2.2
            r = int(16 + (10 - 16) * ty + glow * 8)
            g = int(20 + (13 - 20) * ty + glow * 54)
            b = int(28 + (19 - 28) * ty + glow * 44)
            bg_px[x, y] = (min(255, r), min(255, g), min(255, b), 255)

    mask = _rounded_rect_mask(box_w, radius)
    card = Image.new("RGBA", (box_w, box_w), (0, 0, 0, 0))
    card.paste(bg, (0, 0), mask)

    # Subtle inner border highlight
    border_layer = Image.new("RGBA", (box_w, box_w), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(border_layer)
    bdraw.rounded_rectangle(
        (4, 4, box_w - 5, box_w - 5),
        radius=radius - 3,
        outline=(255, 255, 255, 34),
        width=6,
    )
    card = Image.alpha_composite(card, border_layer)

    # Subtle dot grid in lower half (technical precision cue)
    grid_layer = Image.new("RGBA", (box_w, box_w), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grid_layer)
    step = int(box_w * 0.085)
    for gx in range(step, box_w - step + 1, step):
        for gy in range(step, box_w - step + 1, step):
            alpha = 18 if gy > box_w * 0.5 else 10
            gdraw.ellipse((gx - 3, gy - 3, gx + 3, gy + 3), fill=(180, 210, 220, alpha))
    grid_masked = Image.new("RGBA", (box_w, box_w), (0, 0, 0, 0))
    grid_masked.paste(grid_layer, (0, 0), mask)
    card = Image.alpha_composite(card, grid_masked)

    # Outer soft drop shadow for macOS dock depth
    shadow = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sdraw.rounded_rectangle(
        (pad, pad + int(ss * 0.018), ss - pad, ss - pad + int(ss * 0.018)),
        radius=radius,
        fill=(0, 0, 0, 120),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=int(ss * 0.024)))
    img = Image.alpha_composite(img, shadow)
    img.paste(card, (pad, pad), mask)

    # Central emblem: hexagonal shield + crisp emerald lightning switch bolt
    cx, cy = ss // 2, ss // 2
    glow_layer = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    gl_draw = ImageDraw.Draw(glow_layer)
    ring_r = int(box_w * 0.305)
    gl_draw.ellipse(
        (cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r),
        fill=(16, 185, 129, 46),
    )
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=int(ss * 0.045)))
    img = Image.alpha_composite(img, glow_layer)

    emblem = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    edraw = ImageDraw.Draw(emblem)

    # Outer precision ring + 3 routing nodes (1:1:1 isolation motif)
    outer_r = int(box_w * 0.31)
    edraw.ellipse(
        (cx - outer_r, cy - outer_r, cx + outer_r, cy + outer_r),
        outline=(52, 211, 153, 95),
        width=int(ss * 0.008),
    )

    inner_r = int(box_w * 0.255)
    edraw.ellipse(
        (cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r),
        fill=(17, 24, 34, 235),
        outline=(52, 211, 153, 190),
        width=int(ss * 0.007),
    )

    # Three orbital nodes representing 1:1:1 (Account : Proxy : Profile)
    node_r = int(ss * 0.018)
    for angle_deg in (-90, 30, 150):
        rad = math.radians(angle_deg)
        nx = int(cx + math.cos(rad) * outer_r)
        ny = int(cy + math.sin(rad) * outer_r)
        edraw.ellipse(
            (nx - node_r, ny - node_r, nx + node_r, ny + node_r),
            fill=(52, 211, 153, 255),
            outline=(11, 15, 22, 255),
            width=int(ss * 0.006),
        )

    # Crisp geometric lightning bolt (instant 10ms switch)
    s = box_w * 0.0046
    bolt = [
        (cx + 12 * s, cy - 42 * s),
        (cx - 26 * s, cy + 4 * s),
        (cx - 2 * s, cy + 4 * s),
        (cx - 12 * s, cy + 42 * s),
        (cx + 26 * s, cy - 4 * s),
        (cx + 2 * s, cy - 4 * s),
    ]
    edraw.polygon(bolt, fill=(52, 211, 153, 255))
    # Subtle bright core highlight on top facet of bolt
    bolt_top = [
        (cx + 10 * s, cy - 38 * s),
        (cx - 21 * s, cy + 1 * s),
        (cx + 1 * s, cy + 1 * s),
        (cx + 10 * s, cy - 38 * s),
    ]
    edraw.polygon(bolt_top, fill=(167, 243, 208, 175))

    img = Image.alpha_composite(img, emblem)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: generate_icon.py <output.iconset>", file=sys.stderr)
        sys.exit(1)

    iconset_dir = Path(sys.argv[1])
    iconset_dir.mkdir(parents=True, exist_ok=True)
    master = render_master_icon(1024)

    specs = [
        ("icon_16x16.png", 16),
        ("icon_16x16@2x.png", 32),
        ("icon_32x32.png", 32),
        ("icon_32x32@2x.png", 64),
        ("icon_128x128.png", 128),
        ("icon_128x128@2x.png", 256),
        ("icon_256x256.png", 256),
        ("icon_256x256@2x.png", 512),
        ("icon_512x512.png", 512),
        ("icon_512x512@2x.png", 1024),
    ]
    for filename, dim in specs:
        resized = master if dim == 1024 else master.resize((dim, dim), Image.Resampling.LANCZOS)
        resized.save(iconset_dir / filename, format="PNG")
    print(f"Generated iconset in {iconset_dir}")


if __name__ == "__main__":
    main()
