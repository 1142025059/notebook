"""生成桌面图标 notebook.ico（矢量风格笔记本书本 + AI 星芒）。"""
import math
import os
import sys

from PIL import Image, ImageDraw, ImageFilter

S = 1024  # 超采样画布
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "notebook.ico"
)


def lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def gradient(size, c1, c2):
    img = Image.new("RGB", (size, size))
    px = img.load()
    for y in range(size):
        for x in range(size):
            t = (x * 0.35 + y * 0.65) / (size - 1)
            t = max(0.0, min(1.0, t))
            px[x, y] = lerp(c1, c2, t)
    return img


def rounded_mask(size, radius):
    m = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(m)
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
    return m


def star_points(cx, cy, r_out, r_in, n=4, rot=0.0):
    pts = []
    for i in range(n * 2):
        r = r_out if i % 2 == 0 else r_in
        a = rot + i * math.pi / n
        pts.append((cx + r * math.sin(a), cy - r * math.cos(a)))
    return pts


def make_icon():
    canvas = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # --- 背景：蓝紫渐变圆角方块 ---
    bg = gradient(S, (47, 107, 255), (99, 74, 255)).convert("RGBA")
    mask = rounded_mask(S, 232)
    # 左上柔光
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([-420, -560, 760, 520], fill=(255, 255, 255, 56))
    glow = glow.filter(ImageFilter.GaussianBlur(140))
    bg.alpha_composite(glow)
    # 右下深色收边
    shade = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shade)
    sd.ellipse([420, 500, 1300, 1350], fill=(20, 12, 90, 80))
    shade = shade.filter(ImageFilter.GaussianBlur(160))
    bg.alpha_composite(shade)
    canvas.paste(bg, (0, 0), mask)

    draw = ImageDraw.Draw(canvas)

    # --- 笔记本投影 ---
    sh = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle(
        [268, 248, 792, 836], radius=64, fill=(12, 8, 70, 110)
    )
    sh = sh.filter(ImageFilter.GaussianBlur(34))
    canvas.alpha_composite(sh, (0, 26))

    # --- 书本底部蓝灰层（厚度感） ---
    # 左侧装订脊
    draw.rounded_rectangle([248, 216, 332, 800], radius=42, fill=(214, 226, 255, 255))
    # 封面 / 书页主体
    draw.rounded_rectangle([304, 208, 776, 792], radius=48, fill=(255, 255, 255, 255))
    # 书页切口（右侧浅色内页线）
    draw.rounded_rectangle([754, 246, 778, 788], radius=12, fill=(205, 218, 250, 255))

    # 书脊高光条
    draw.rounded_rectangle([262, 300, 276, 716], radius=7, fill=(180, 198, 245, 255))

    # --- 文字行（蓝色系，模拟笔记） ---
    ink1 = (47, 107, 255, 255)
    ink2 = (150, 176, 240, 255)
    line_x0, line_x1 = 368, 616
    rows = [312, 402, 492, 582, 672]
    for i, y in enumerate(rows):
        if i == 0:
            # 标题行：粗一点的亮蓝条
            draw.rounded_rectangle([line_x0, y, 588, y + 46], radius=23, fill=ink1)
        elif i == 4:
            draw.rounded_rectangle([line_x0, y, 556, y + 32], radius=16, fill=ink2)
        else:
            draw.rounded_rectangle([line_x0, y + 4, line_x1 if i != 2 else 584, y + 36], radius=16, fill=ink2)

    # --- 书签丝带（橙黄渐变，右上垂下） ---
    rx0, rx1 = 644, 718
    ribbon_h = 186
    rib_pts = [
        (rx0, 208), (rx1, 208), (rx1, 208 + ribbon_h + 46),
        ((rx0 + rx1) // 2, 208 + ribbon_h), (rx0, 208 + ribbon_h + 46),
    ]
    rib = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    rib_px = rib.load()
    c_top, c_bot = (255, 190, 80), (255, 138, 62)
    for y in range(208, 208 + ribbon_h + 47):
        t = (y - 208) / (ribbon_h + 46)
        col = lerp(c_top, c_bot, t) + (255,)
        for x in range(rx0, rx1 + 1):
            rib_px[x, y] = col
    rib_mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(rib_mask).polygon(rib_pts, fill=255)
    rib.putalpha(rib_mask)
    ImageDraw.Draw(rib).line([(rx0 + 10, 214), (rx0 + 10, 208 + ribbon_h - 16)], fill=(255, 226, 160, 190), width=7)
    # 用书页主体圆角遮罩限制丝带只出现在书页内部
    page_mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(page_mask).rounded_rectangle([304, 208, 776, 792], radius=48, fill=255)
    rib_masked = Image.composite(rib, Image.new("RGBA", (S, S), (0, 0, 0, 0)), page_mask)
    canvas.alpha_composite(rib_masked)

    # --- AI 星芒（右上角）---
    glow2 = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(glow2).ellipse([640, 92, 900, 352], fill=(255, 236, 140, 130))
    glow2 = glow2.filter(ImageFilter.GaussianBlur(50))
    canvas.alpha_composite(glow2)

    sx, sy = 772, 222
    draw.polygon(star_points(sx, sy, 112, 32, 4, 0.0), fill=(255, 236, 150, 255))
    draw.polygon(star_points(sx, sy, 76, 22, 4, 0.0), fill=(255, 250, 225, 255))
    # 小星点
    draw.polygon(star_points(902, 388, 42, 12, 4, 0.0), fill=(255, 236, 150, 235))
    draw.ellipse([648, 108, 680, 140], fill=(255, 244, 190, 220))

    # 最终缩到 256 输出预览
    return canvas


def main():
    canvas = make_icon()
    canvas.save(os.path.join(os.path.dirname(os.path.abspath(__file__)), "notebook_icon_preview.png"))
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
    canvas.resize((256, 256), Image.LANCZOS).save(
        OUT, format="ICO", sizes=sizes
    )
    print("saved", OUT)


if __name__ == "__main__":
    main()
