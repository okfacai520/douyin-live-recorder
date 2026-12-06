# -*- coding: utf-8 -*-
"""生成知乎文章封面（1200x800，3:2）——无水印，右侧嵌入真实软件界面截图。"""
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import os

W, H = 1200, 800
OUT = "知乎封面.png"
MB = r"C:\Windows\Fonts\msyhbd.ttc"
MH = r"C:\Windows\Fonts\msyh.ttc"
AR = r"C:\Windows\Fonts\arialbd.ttf"


def f(path, size):
    return ImageFont.truetype(path, size)


# 1) 深蓝渐变底
bg = Image.new("RGBA", (W, H), (0, 0, 0, 0))
d = ImageDraw.Draw(bg)
for y in range(H):
    t = y / H
    r = int(10 + 13 * t)
    g = int(18 + 26 * t)
    b = int(34 + 40 * t)
    d.line([(0, y), (W, y)], fill=(r, g, b, 255))

# 2) 光晕 + 点阵装饰
glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
gd = ImageDraw.Draw(glow)
gd.ellipse([760, -220, 1440, 420], fill=(34, 211, 238, 78))
gd.ellipse([-180, 560, 420, 1020], fill=(59, 130, 246, 60))
glow = glow.filter(ImageFilter.GaussianBlur(95))
bg = Image.alpha_composite(bg, glow)
d = ImageDraw.Draw(bg, "RGBA")
for x in range(0, W, 36):
    for y in range(0, H, 36):
        d.ellipse([x, y, x + 1, y + 1], fill=(255, 255, 255, 13))

# 3) 左侧文案
WHITE = (255, 255, 255, 255)
CYAN = (34, 211, 238, 255)
YELLOW = (251, 191, 36, 255)
GREY = (190, 205, 222, 255)

d.rounded_rectangle([70, 56, 350, 100], radius=22,
                    fill=(34, 211, 238, 34), outline=(34, 211, 238, 170), width=2)
d.text((96, 65), "完全免费 · 无广告", font=f(MH, 21), fill=WHITE)

F54 = f(MB, 56)
d.text((70, 148), "抖音直播", font=F54, fill=WHITE)
w = d.textlength("抖音直播", font=F54)
d.text((70 + w, 148), "如何录屏？", font=F54, fill=YELLOW)

d.text((72, 232), "一款抖音直播录屏软件的四个大坑", font=f(MH, 25), fill=GREY)
d.line([(72, 284), (562, 284)], fill=(34, 211, 238, 110), width=2)

x = 72
for label in ("自动录屏", "多房间并行", "断线续录"):
    wid = int(d.textlength(label, font=f(MH, 19))) + 34
    d.rounded_rectangle([x, 312, x + wid, 356], radius=22,
                        fill=(255, 255, 255, 16),
                        outline=(148, 178, 205, 110), width=1)
    d.text((x + 17, 321), label, font=f(MH, 19), fill=GREY)
    x += wid + 12

lines = [
    "开播即录 · 下播即停 · 时间线从 0 开始",
    "扫码登录 · Cookie 与房间本地保存",
    "无需 Python · 整个文件夹复制即用",
]
for i, line in enumerate(lines):
    d.text((72, 392 + i * 46), line, font=f(MH, 21),
           fill=(222, 232, 243, 235))

d.text((72, 700), "知乎热文 · BY 吾爱出品 · 完全免费无广告",
       font=f(MH, 17), fill=(150, 170, 193, 230))

# 4) REC 标记
d.ellipse([1042, 56, 1062, 76], fill=(239, 68, 68, 255))
d.text((1072, 54), "REC", font=f(AR, 21), fill=WHITE)

# 5) 右侧软件截图卡片
shot = Image.open("docs_assets/main_window.png").convert("RGB")
sw = 492
sh = int(shot.height * sw / shot.width)
shot = shot.resize((sw, sh), Image.Resampling.LANCZOS)
card = [648, 138, 1160, 190 + sh + 60]

shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
sd = ImageDraw.Draw(shadow)
sd.rounded_rectangle([card[0] + 8, card[1] + 14, card[2] + 10, card[3] + 16],
                     radius=18, fill=(0, 0, 0, 130))
shadow = shadow.filter(ImageFilter.GaussianBlur(22))
bg = Image.alpha_composite(bg, shadow)
d = ImageDraw.Draw(bg, "RGBA")

d.rounded_rectangle(card, radius=16, fill=(255, 255, 255, 255))
for i, c in enumerate(((239, 106, 100, 255), (251, 191, 36, 255),
                       (39, 201, 100, 255))):
    d.ellipse([668 + i * 22, 158, 680 + i * 22, 170], fill=c)
d.text((748, 155), "抖音直播录屏大师", font=f(MH, 15), fill=(70, 85, 105, 255))
d.line([(card[0], 186), (card[2], 186)], fill=(226, 232, 240, 255), width=1)
bg.alpha_composite(shot.convert("RGBA"), (card[0] + 8, 192))
d = ImageDraw.Draw(bg, "RGBA")
cap = "真实软件界面 · 开播自动录制"
cw = d.textlength(cap, font=f(MH, 17))
d.text(((card[0] + card[2] - cw) / 2, 192 + sh + 16), cap,
       font=f(MH, 17), fill=(120, 140, 165, 255))

bg.convert("RGB").save(OUT, "PNG", optimize=True)
print("saved:", OUT, Image.open(OUT).size, os.path.getsize(OUT) // 1024, "KB")
