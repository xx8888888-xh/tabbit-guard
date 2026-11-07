"""视觉主题：调色板、字体、以及保证「清晰不糊」的绘制工具。"""
from __future__ import annotations

from functools import lru_cache

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from ..paths import font_path

# 可爱马卡龙色板（暖奶油底 + 珊瑚主色 + 薰衣草/薄荷点缀）
INK = (63, 55, 51)
INK_SOFT = (92, 80, 74)
MUTED = (141, 124, 116)
FAINT = (176, 160, 152)
CREAM = (255, 248, 241)
WHITE = (255, 255, 255)
CORAL = (255, 126, 107)
CORAL_DEEP = (238, 96, 79)
CORAL_SOFT = (255, 205, 195)
APRICOT = (255, 196, 155)
LAVENDER = (201, 184, 242)
MINT = (191, 230, 216)
SAND = (246, 232, 220)

SS = 3  # 圆角/图形的超采样倍数，保证边缘不锯齿


@lru_cache(maxsize=64)
def font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(font_path()), max(8, int(size)))


def text_width(text: str, size: int, tracking: float = 0.0) -> float:
    f = font(size)
    if tracking:
        return sum(f.getlength(ch) for ch in text) + tracking * max(0, len(text) - 1)
    return f.getlength(text)


def draw_text(
    img: Image.Image,
    xy: tuple[float, float],
    text: str,
    size: int,
    fill=INK,
    anchor: str = "la",
    tracking: float = 0.0,
    stroke_width: int = 0,
    stroke_fill=None,
) -> None:
    """在 RGBA/RGB 图上写字；支持字间距（做小标签用）。"""
    d = ImageDraw.Draw(img)
    if not tracking:
        d.text(xy, text, font=font(size), fill=fill, anchor=anchor, stroke_width=stroke_width, stroke_fill=stroke_fill)
        return
    x, y = xy
    f = font(size)
    for ch in text:
        d.text((x, y), ch, font=f, fill=fill, anchor="l" + anchor[1], stroke_width=stroke_width, stroke_fill=stroke_fill)
        x += f.getlength(ch) + tracking


def rounded(
    size: tuple[int, int],
    radius: int,
    fill,
    border=None,
    border_width: int = 0,
    anti_alias: bool = True,
) -> Image.Image:
    """超采样绘制圆角矩形，返回目标尺寸的抗锯齿 RGBA 图。"""
    w, h = size
    big = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    d.rounded_rectangle(
        (0, 0, w * SS - 1, h * SS - 1),
        radius=radius * SS,
        fill=fill,
        outline=border,
        width=border_width * SS if border_width else 0,
    )
    return big.resize((w, h), Image.Resampling.LANCZOS)


def shadow_for(
    size: tuple[int, int],
    radius: int,
    blur: int,
    color=(120, 80, 70, 60),
    offset: tuple[int, int] = (0, 14),
    pad: int | None = None,
) -> Image.Image:
    """生成柔和投影；返回图比 size 大 pad 边距，避免模糊被裁切。"""
    w, h = size
    pad = pad if pad is not None else blur * 2
    canvas = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
    shape = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(shape).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=color)
    canvas.alpha_composite(shape, (pad + offset[0], pad + offset[1]))
    return canvas.filter(ImageFilter.GaussianBlur(blur))


def paste_center(base: Image.Image, sprite: Image.Image, center: tuple[int, int]) -> None:
    x = int(center[0] - sprite.width / 2)
    y = int(center[1] - sprite.height / 2)
    if base.mode == "RGBA":
        base.alpha_composite(sprite, (x, y))
    else:
        base.paste(sprite, (x, y), sprite)


def cover_fit(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    """等比裁切填满（不拉伸变形），LANCZOS 缩放。"""
    w, h = size
    src = img.convert("RGB")
    sw, sh = src.size
    scale = max(w / sw, h / sh)
    nw, nh = int(sw * scale + 1), int(sh * scale + 1)
    src = src.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - w) // 2
    top = (nh - h) // 2
    return src.crop((left, top, left + w, top + h))


def vertical_gradient(size: tuple[int, int], stops: list[tuple[float, tuple[int, int, int]]]) -> Image.Image:
    w, h = size
    col = Image.new("RGB", (1, max(2, h)))
    px = col.load()
    for y in range(h):
        t = y / max(1, h - 1)
        c = _interp_stops(stops, t)
        px[0, y] = c
    return col.resize((w, h), Image.Resampling.BILINEAR)


def _interp_stops(stops: list[tuple[float, tuple[int, int, int]]], t: float):
    if t <= stops[0][0]:
        return stops[0][1]
    for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
        if t <= p1:
            k = (t - p0) / max(1e-6, p1 - p0)
            return tuple(int(c0[i] + (c1[i] - c0[i]) * k) for i in range(3))
    return stops[-1][1]
