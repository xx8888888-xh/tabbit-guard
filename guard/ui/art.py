"""把界面画成图片：背景合成、卡片、按钮、装饰。所有绘制都在这里，便于离屏出图。"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from . import theme as T

BASE_W, BASE_H = 1920, 1080


def scale_k(w: int, h: int) -> float:
    return max(0.62, min(w / BASE_W, h / BASE_H))


# --------------------------------------------------------------------------- #
# 背景
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=4)
def _mesh_cached(size: tuple[int, int]) -> Image.Image:
    w, h = size
    sw, sh = max(60, w // 8), max(36, h // 8)
    small = Image.new("RGB", (sw, sh), (255, 247, 238))
    d = ImageDraw.Draw(small, "RGBA")
    blobs = [
        (0.04, 0.08, 0.62, (255, 223, 196), 225),
        (0.90, 0.14, 0.56, (255, 201, 202), 205),
        (1.02, 0.64, 0.62, (233, 208, 250), 200),
        (0.56, 1.04, 0.66, (255, 219, 188), 195),
        (0.02, 0.86, 0.52, (204, 232, 225), 150),
        (0.44, 0.36, 0.40, (255, 252, 245), 210),
    ]
    for cx, cy, r, col, a in blobs:
        d.ellipse(
            [int((cx - r / 2) * sw), int((cy - r / 2) * sh), int((cx + r / 2) * sw), int((cy + r / 2) * sh)],
            fill=(col[0], col[1], col[2], a),
        )
    small = small.filter(ImageFilter.GaussianBlur(radius=sw * 0.12))
    return small.resize((w, h), Image.Resampling.BICUBIC)


def _bokeh(size: tuple[int, int]) -> Image.Image:
    w, h = size
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer, "RGBA")
    rnd = random.Random(20261106)
    for _ in range(13):
        r = int(rnd.uniform(w * 0.010, w * 0.038))
        x = int(rnd.uniform(0, w))
        y = int(rnd.uniform(0, h))
        col = rnd.choice([(255, 255, 255), (255, 240, 226), (255, 216, 210), (240, 228, 255)])
        d.ellipse([x - r, y - r, x + r, y + r], fill=col + (rnd.randint(14, 34),))
    return layer.filter(ImageFilter.GaussianBlur(radius=w * 0.006))


def apply_vignette(base: Image.Image, strength: float = 0.30, color=(78, 50, 44)) -> Image.Image:
    w, h = base.size
    mask = Image.radial_gradient("L").resize((w, h), Image.Resampling.BICUBIC)
    mask = mask.point(lambda v: int((v / 255.0) ** 2.0 * 255 * strength))
    layer = Image.new("RGB", (w, h), color)
    return Image.composite(layer, base, mask)


def build_backdrop(size: tuple[int, int], custom_path: str = "") -> Image.Image:
    w, h = size
    if custom_path and Path(custom_path).exists():
        try:
            src = Image.open(custom_path)
            base = T.cover_fit(src, size)
            base = base.filter(ImageFilter.GaussianBlur(radius=max(1, w / 1100)))
            base = Image.blend(base, Image.new("RGB", size, (255, 236, 224)), 0.10)
            return apply_vignette(base, 0.44, (40, 30, 28))
        except Exception:
            pass  # 图片损坏 -> 回落默认插画

    base = _mesh_cached((w, h)).convert("RGBA")
    glow = Image.radial_gradient("L").resize((int(w * 0.85), int(h * 0.85)), Image.Resampling.BICUBIC)
    glow = glow.point(lambda v: int((1 - v / 255.0) ** 3.0 * 120))
    light = Image.new("RGB", glow.size, (255, 252, 244))
    base.paste(light, (int(-w * 0.10), int(-h * 0.12)), glow)
    base = Image.alpha_composite(base, _bokeh(size))
    noise = Image.effect_noise((w, h), 9).convert("L")
    base = Image.blend(base.convert("RGB"), Image.merge("RGB", (noise, noise, noise)), 0.03)
    return apply_vignette(base, 0.24, (118, 76, 68))


# --------------------------------------------------------------------------- #
# 装饰
# --------------------------------------------------------------------------- #
def heart(size: int, color, angle: float = 0.0) -> Image.Image:
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    r = s * 0.28
    d.ellipse([s * 0.06, s * 0.14, s * 0.06 + 2 * r, s * 0.14 + 2 * r], fill=color)
    d.ellipse([s * 0.94 - 2 * r, s * 0.14, s * 0.94, s * 0.14 + 2 * r], fill=color)
    d.polygon([(s * 0.04, s * 0.42), (s * 0.96, s * 0.42), (s * 0.5, s * 0.94)], fill=color)
    img = img.resize((size, size), Image.Resampling.LANCZOS)
    return img.rotate(angle, resample=Image.Resampling.BICUBIC, expand=False)


def sparkle(size: int, color, thin: float = 0.18) -> Image.Image:
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = s / 2
    pts = [
        (c, 0), (c + c * thin, c - c * thin), (s, c), (c + c * thin, c + c * thin),
        (c, s), (c - c * thin, c + c * thin), (0, c), (c - c * thin, c - c * thin),
    ]
    d.polygon(pts, fill=color)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def clock_badge(size: int, face=(255, 255, 255), ring=T.CORAL, hand=T.CORAL_DEEP) -> Image.Image:
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([0, 0, s - 1, s - 1], fill=ring)
    pad = s * 0.13
    d.ellipse([pad, pad, s - pad, s - pad], fill=face)
    c = s / 2
    wdt = max(2, int(s * 0.05))
    d.line([c, c, c, c - s * 0.25], fill=hand, width=wdt)
    d.line([c, c, c + s * 0.20, c + s * 0.11], fill=hand, width=wdt)
    d.ellipse([c - wdt, c - wdt, c + wdt, c + wdt], fill=hand)
    return img.resize((size, size), Image.Resampling.LANCZOS)


# --------------------------------------------------------------------------- #
# 按钮
# --------------------------------------------------------------------------- #
@dataclass
class UIButton:
    key: str
    label: str
    rect: tuple[int, int, int, int]
    style: str
    normal: Image.Image
    hover: Image.Image
    enabled: bool = True
    disabled: Image.Image | None = None

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.rect
        return ((x1 + x2) // 2, (y1 + y2) // 2)

    def sprite(self, hovered: bool = False) -> Image.Image:
        if not self.enabled and self.disabled is not None:
            return self.disabled
        return self.hover if hovered else self.normal

    def hit(self, x: int, y: int) -> bool:
        x1, y1, x2, y2 = self.rect
        return x1 <= x <= x2 and y1 <= y <= y2


SHADOW_PAD = 12  # 按钮精灵四周的投影留白


def _pill(text: str, style: str, k: float, width: float | None = None,
          height: float | None = None, enabled: bool = True):
    size_px = max(15, int(round(30 * k)))
    h = int(height or (62 * k))
    tw = T.text_width(text, size_px)
    w = int(width or (tw + 68 * k))

    if style == "link":
        pad = max(6, int(SHADOW_PAD * k * 0.5))
        img = Image.new("RGBA", (int(tw) + pad * 2, size_px + pad * 2), (0, 0, 0, 0))
        T.draw_text(img, (pad, pad), text, size_px, fill=T.MUTED, anchor="la")
        return img, img, None, (img.width, img.height)

    radius = h // 2
    pad = int(SHADOW_PAD * k)
    canvas_size = (w + pad * 2, h + pad * 2)

    def paint(fill, txt, border=None, with_shadow=False, lift=0) -> Image.Image:
        dst = Image.new("RGBA", canvas_size, (0, 0, 0, 0))
        if with_shadow:
            dst.alpha_composite(T.shadow_for((w, h), radius, int(14 * k), color=(176, 104, 92, 80),
                                             offset=(0, int(9 * k)), pad=pad))
        dst.alpha_composite(
            T.rounded((w, h), radius, fill, border, int(2 * k) if border else 0, anti_alias=True),
            (pad, pad - lift),
        )
        T.draw_text(dst, (pad + w // 2, pad + h // 2 - lift), text, size_px, fill=txt, anchor="mm")
        return dst

    if style == "primary":
        normal = paint(T.CORAL, T.WHITE, with_shadow=True)
        hover = paint(T.CORAL_DEEP, T.WHITE, with_shadow=True, lift=int(2 * k))
        disabled = paint((228, 214, 209), T.WHITE)
    elif style == "ghost":
        normal = paint((255, 255, 255, 130), T.INK, border=(206, 182, 172, 165))
        hover = paint((255, 255, 255, 225), T.INK, border=(255, 126, 107, 140))
        disabled = paint((250, 245, 242, 150), T.FAINT, border=(226, 216, 210, 140))
    elif style == "chip_on":
        normal = paint(T.CORAL, T.WHITE, border=(255, 126, 107, 255))
        hover = paint(T.CORAL_DEEP, T.WHITE, border=(255, 126, 107, 255))
        disabled = normal
    else:  # chip
        normal = paint((255, 255, 255, 235), T.INK_SOFT, border=(236, 220, 210, 225))
        hover = paint((255, 227, 219, 245), T.CORAL_DEEP, border=(255, 150, 132, 225))
        disabled = paint((248, 243, 240, 205), T.FAINT, border=(232, 224, 218, 200))
    return normal, hover, (None if enabled else disabled), canvas_size


def make_button(key: str, label: str, center: tuple[int, int], style: str, k: float,
                width: float | None = None, height: float | None = None, enabled: bool = True) -> UIButton:
    normal, hover, disabled, (w, h) = _pill(label, style, k, width, height, enabled)
    x = int(center[0] - w / 2)
    y = int(center[1] - h / 2)
    return UIButton(key, label, (x, y, x + w, y + h), style, normal, hover, enabled, disabled)


# --------------------------------------------------------------------------- #
# 场景
# --------------------------------------------------------------------------- #
@dataclass
class Scene:
    image: Image.Image
    buttons: list[UIButton] = field(default_factory=list)
    width: int = BASE_W
    height: int = BASE_H

    def button(self, key: str) -> UIButton:
        for b in self.buttons:
            if b.key == key:
                return b
        raise KeyError(key)

    def flattened(self) -> Image.Image:
        """把按钮合成到背景上（离屏出图/截图用）。"""
        img = self.image.convert("RGBA")
        for b in self.buttons:
            T.paste_center(img, b.sprite(False), b.center)
        return img.convert("RGB")


def paste_card(img: Image.Image, center: tuple[int, int], w: int, h: int, k: float) -> None:
    """带柔和投影的白色圆角卡片（投影画在独立留白层上，避免被裁切）。"""
    pad = int(64 * k)
    layer = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
    layer.alpha_composite(T.shadow_for((w, h), int(46 * k), int(48 * k), color=(150, 96, 80, 88),
                                       offset=(0, int(24 * k)), pad=pad))
    layer.alpha_composite(
        T.rounded((w, h), int(46 * k), (255, 253, 250, 247), border=(255, 255, 255, 235),
                  border_width=max(1, int(1.5 * k)), anti_alias=True),
        (pad, pad),
    )
    T.paste_center(img, layer, center)


def _decorate(img: Image.Image, k: float, w: int, h: int) -> None:
    T.paste_center(img, sparkle(int(40 * k), (255, 255, 255, 200)), (int(w * 0.075), int(h * 0.22)))
    T.paste_center(img, sparkle(int(24 * k), (255, 176, 148, 210)), (int(w * 0.92), int(h * 0.14)))
    T.paste_center(img, heart(int(38 * k), (255, 148, 136, 185), 12), (int(w * 0.925), int(h * 0.78)))
    T.paste_center(img, heart(int(24 * k), (255, 255, 255, 175), -14), (int(w * 0.055), int(h * 0.80)))
    T.paste_center(img, sparkle(int(18 * k), (180, 156, 232, 220)), (int(w * 0.855), int(h * 0.90)))
    T.paste_center(img, sparkle(int(14 * k), (255, 255, 255, 190)), (int(w * 0.16), int(h * 0.93)))


def build_interrupt_scene(
    size: tuple[int, int],
    *,
    session_text: str,
    today_text: str,
    today_interrupts: int,
    today_extends: int,
    grace_min: float,
    extend_options: list[int],
    background: str = "",
    first_name: str = "Tabbit",
    headline: str | None = None,
    body_lines: list[str] | None = None,
    foot_line: str | None = None,
    dev_exit: bool = True,
    mode: str = "interrupt",
) -> Scene:
    w, h = size
    k = scale_k(w, h)
    img = build_backdrop(size, background).convert("RGBA")
    _decorate(img, k, w, h)

    cw, ch = int(1120 * k), int(800 * k)
    cx, cy = w // 2, h // 2
    paste_card(img, (cx, cy), cw, ch, k)

    left = cx - cw // 2 + int(72 * k)
    top = cy - ch // 2

    badge = clock_badge(int(64 * k))
    img.alpha_composite(badge, (left, top + int(56 * k)))
    T.draw_text(img, (left + int(86 * k), top + int(78 * k)),
                "TABBIT GUARD  ·  该休息啦", int(21 * k), fill=T.CORAL_DEEP, anchor="la", tracking=2.4 * k)

    T.draw_text(img, (left, top + int(150 * k)), headline or "先停一下下吧～", int(78 * k), fill=T.INK, anchor="la")

    if body_lines:
        body_y = top + int(262 * k)
        for line in body_lines:
            T.draw_text(img, (left, body_y), line, int(33 * k), fill=T.INK_SOFT, anchor="la")
            body_y += int(50 * k)
    else:
        body = f"你在 {first_name} 里已经待了 {session_text}。"
        T.draw_text(img, (left, top + int(262 * k)), body, int(33 * k), fill=T.INK_SOFT, anchor="la")
        T.draw_text(img, (left, top + int(312 * k)), "去学习、工作一小会儿，眼睛和脑子都会谢谢你。", int(33 * k), fill=T.INK_SOFT, anchor="la")

    T.draw_text(img, (left, top + int(388 * k)),
                f"今天已累计 {today_text} · 第 {today_interrupts} 次打断 · 已延长 {today_extends} 次",
                int(25 * k), fill=T.MUTED, anchor="la")

    line_y = top + int(438 * k)
    ImageDraw.Draw(img).line([left, line_y, cx + cw // 2 - int(72 * k), line_y], fill=(233, 215, 206, 230),
                             width=max(1, int(1.4 * k)))

    if mode == "lock":
        T.draw_text(img, (left, line_y + int(30 * k)),
                    "强制休息：这里的倒计时不能加速，结束后自动恢复。", int(25 * k),
                    fill=T.INK_SOFT, anchor="la")
    else:
        T.draw_text(img, (left, line_y + int(30 * k)), "想再看一会儿？点下分钟数就好：", int(25 * k),
                    fill=T.INK_SOFT, anchor="la")

    buttons: list[UIButton] = []
    chips_cy = line_y + int(98 * k)
    chip_w = int(86 * k)
    gap = int(18 * k)
    if extend_options:
        total = chip_w * len(extend_options) + gap * (len(extend_options) - 1)
        x = int(cx - total / 2)
        for m in extend_options:
            buttons.append(make_button(f"extend:{m}", f"{m} 分钟", (x + chip_w // 2, chips_cy), "chip", k, width=chip_w))
            x += chip_w + gap
    else:
        if mode != "lock":
            T.draw_text(img, (cx, chips_cy), "本周期可续额度已经用完了，等倒计时结束就好。",
                        int(24 * k), fill=T.FAINT, anchor="mm")

    btn_cy = line_y + int(194 * k)
    if mode == "lock":
        if extend_options:
            buttons.append(make_button("extend_grace", f"再续 {int(min(grace_min, max(extend_options)))} 分钟",
                                       (cx, btn_cy), "primary", k, width=int(312 * k)))
    else:
        buttons.append(make_button("extend_grace", f"再看 {int(grace_min)} 分钟", (cx - int(148 * k), btn_cy),
                                   "primary", k, width=int(312 * k)))
        buttons.append(make_button("study", "我去学习啦", (cx + int(172 * k), btn_cy), "ghost", k, width=int(282 * k)))

    foot_y = top + int(748 * k)
    T.draw_text(img, (cx, top + int(712 * k)),
                foot_line or "关掉浏览器，计时会自动停止 · Esc 或右上角 × 可以关掉这层",
                int(19 * k), fill=T.FAINT, anchor="mm")
    buttons.append(make_button("quit", "退出程序（需先回答 3 个问题）", (cx, foot_y), "link", k))

    # 右上角 ×：任何弹出层都要能关掉（关掉 ≠ 解锁，宿主会按当前状态继续锁/计时）
    buttons.append(make_button("dismiss", "×", (cx + cw // 2 - int(46 * k), top + int(44 * k)), "link", k,
                               width=int(60 * k)))
    # 右下角开发者退出（配置 dev_exit=False 时不渲染，热区也不存在）
    if dev_exit:
        buttons.append(make_button("dev_exit", "开发者退出", (w - int(120 * k), h - int(46 * k)), "link", k))
    return Scene(img.convert("RGB"), buttons, w, h)


def build_quit_scene(
    size: tuple[int, int],
    *,
    questions: list[tuple[str, str]],
    answers: dict[str, str],
    enabled_keys: set[str],
    background: str = "",
) -> Scene:
    w, h = size
    k = scale_k(w, h)
    img = build_backdrop(size, background).convert("RGBA")
    _decorate(img, k, w, h)

    cw, ch = int(1180 * k), int(740 * k)
    cx, cy = w // 2, h // 2
    paste_card(img, (cx, cy), cw, ch, k)
    left = cx - cw // 2 + int(76 * k)
    top = cy - ch // 2
    right = cx + cw // 2 - int(76 * k)

    T.paste_center(img, heart(int(44 * k), T.CORAL_SOFT, 10), (left + int(28 * k), top + int(72 * k)))
    T.draw_text(img, (left + int(74 * k), top + int(54 * k)), "离开之前  ·  3 个小问题", int(21 * k),
                fill=T.CORAL_DEEP, anchor="la", tracking=2.4 * k)
    T.draw_text(img, (left, top + int(104 * k)), "先诚实地回答我三件事吧～", int(58 * k), fill=T.INK, anchor="la")

    buttons: list[UIButton] = []
    row_y = top + int(212 * k)
    row_gap = int(116 * k)
    chip_w = int(132 * k)
    chip_gap = int(14 * k)
    for i, (qid, text) in enumerate(questions):
        T.draw_text(img, (left, row_y), text, int(31 * k), fill=T.INK_SOFT, anchor="la")
        cur = answers.get(qid)
        cy_row = row_y + int(16 * k)
        for val, label, dx in (("yes", "是", -1), ("no", "还没有", 1)):
            key = f"answer:{qid}:{val}"
            if val == "yes":
                center_x = right - chip_w * 2 - chip_gap + chip_w // 2
            else:
                center_x = right - chip_w // 2
            style = "chip_on" if cur == val else "chip"
            buttons.append(make_button(key, label, (center_x, cy_row), style, k, width=chip_w,
                                       enabled=key in enabled_keys))
        row_y += row_gap

    ok = all(qid in answers for qid, _ in questions)
    T.draw_text(img, (cx, top + int(540 * k)),
                "答案会写进今天的记录，只存在你自己的电脑里 · 未答完无法退出", int(20 * k), fill=T.FAINT, anchor="mm")

    buttons.append(make_button("confirm_quit", "记录并退出", (cx - int(158 * k), top + int(624 * k)), "primary", k,
                               width=int(300 * k), enabled=ok))
    buttons.append(make_button("cancel_quit", "先不退出", (cx + int(168 * k), top + int(624 * k)), "ghost", k,
                               width=int(220 * k)))
    # 右上角 ×：等同“先不退出”，关掉后焦点回到原页面、不改变计时
    buttons.append(make_button("cancel_quit", "×", (cx + cw // 2 - int(46 * k), top + int(44 * k)), "link", k,
                               width=int(60 * k)))
    return Scene(img.convert("RGB"), buttons, w, h)
