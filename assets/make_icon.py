# -*- coding: utf-8 -*-
"""生成 SysPulse 应用图标（assets/app.ico）。

设计：深蓝到青色的对角渐变圆角方块 + 顶部玻璃高光 + 白色心电脉冲线，
与界面液态玻璃风格和页面 favicon 保持一致。依赖 Pillow，仅在重新生成图标时需要。

用法：python assets/make_icon.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

SIZE = 256          # 最终图标边长
SS = 4              # 超采样倍数，保证缩小后边缘平滑
N = SIZE * SS       # 画布边长


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def diagonal_gradient(size: int, stops: list[tuple[float, tuple[int, int, int]]]) -> Image.Image:
    """沿左上到右下方向的线性渐变。stops: [(位置 0~1, (r,g,b)), ...]"""
    img = Image.new("RGB", (size, size))
    px = img.load()
    for y in range(size):
        for x in range(size):
            t = (x + y) / (2 * (size - 1))
            c = stops[-1][1]
            for i in range(len(stops) - 1):
                p0, c0 = stops[i]
                p1, c1 = stops[i + 1]
                if t <= p1:
                    c = lerp(c0, c1, max(0.0, (t - p0) / (p1 - p0)))
                    break
            px[x, y] = c
    return img


def rounded_mask(size: int, radius: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)
    return mask


def draw_pulse(layer: Image.Image, points, width: int, color):
    d = ImageDraw.Draw(layer)
    d.line(points, fill=color, width=width, joint="curve")
    r = width / 2
    for x, y in (points[0], points[-1]):
        d.ellipse((x - r, y - r, x + r, y + r), fill=color)


def build() -> Image.Image:
    radius = round(N * 0.225)
    bg = diagonal_gradient(
        N,
        [
            (0.00, (30, 64, 175)),    # 深蓝
            (0.42, (2, 132, 199)),    # 天蓝
            (0.78, (6, 182, 212)),    # 青
            (1.00, (34, 211, 238)),   # 亮青
        ],
    ).convert("RGBA")

    # 左上角玻璃高光
    sheen = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sheen)
    sd.ellipse((-N * 0.35, -N * 0.55, N * 0.85, N * 0.55), fill=(255, 255, 255, 58))
    sd.ellipse((-N * 0.15, -N * 0.22, N * 0.55, N * 0.32), fill=(255, 255, 255, 34))
    sheen = sheen.filter(ImageFilter.GaussianBlur(N * 0.06))
    bg = Image.alpha_composite(bg, sheen)

    # 斜向玻璃反光条
    gloss = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    gd = ImageDraw.Draw(gloss)
    gd.polygon(
        [(N * 0.06, N * 0.60), (N * 0.52, -N * 0.05), (N * 0.72, -N * 0.05), (N * 0.06, N * 0.86)],
        fill=(255, 255, 255, 20),
    )
    bg = Image.alpha_composite(bg, gloss)

    # 心电脉冲线（带柔和投影）
    pts = [
        (N * 0.125, N * 0.565),
        (N * 0.315, N * 0.565),
        (N * 0.415, N * 0.285),
        (N * 0.545, N * 0.765),
        (N * 0.645, N * 0.565),
        (N * 0.875, N * 0.565),
    ]
    lw = round(N * 0.070)
    shadow = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    draw_pulse(shadow, [(x, y + N * 0.022) for x, y in pts], lw, (4, 20, 48, 95))
    shadow = shadow.filter(ImageFilter.GaussianBlur(N * 0.018))
    bg = Image.alpha_composite(bg, shadow)

    line = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    draw_pulse(line, pts, lw, (255, 255, 255, 255))
    bg = Image.alpha_composite(bg, line)

    # 内侧高光描边
    rim = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rim)
    inset = round(N * 0.018)
    rd.rounded_rectangle(
        (inset, inset, N - 1 - inset, N - 1 - inset),
        radius=radius - inset,
        outline=(255, 255, 255, 70),
        width=round(N * 0.010),
    )
    bg = Image.alpha_composite(bg, rim)

    # 圆角裁切
    mask = rounded_mask(N, radius)
    out = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    out.paste(bg, (0, 0), mask)
    return out


def main() -> None:
    master = build().resize((SIZE, SIZE), Image.LANCZOS)
    out_dir = Path(__file__).resolve().parent
    ico_path = out_dir / "app.ico"
    png_path = out_dir / "app.png"
    master.save(png_path)
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
    master.save(ico_path, format="ICO", sizes=sizes)
    print(f"icon saved: {ico_path} ({ico_path.stat().st_size} bytes), preview: {png_path}")


if __name__ == "__main__":
    main()
