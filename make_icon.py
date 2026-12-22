"""Generate assets/craftdeck.ico + craftdeck.png — dark tile with an emerald isometric cube."""

import math
import os

from PIL import Image, ImageDraw

S = 1024
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
os.makedirs(OUT, exist_ok=True)

img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

# vertical gradient body
grad = Image.new("RGBA", (S, S))
top, bot = (0x18, 0x25, 0x34), (0x0a, 0x10, 0x17)
gd = ImageDraw.Draw(grad)
for y in range(S):
    t = y / (S - 1)
    gd.line([(0, y), (S, y)], fill=(
        round(top[0] + (bot[0] - top[0]) * t),
        round(top[1] + (bot[1] - top[1]) * t),
        round(top[2] + (bot[2] - top[2]) * t), 255))
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle([24, 24, S - 24, S - 24], radius=215, fill=255)
img.paste(grad, (0, 0), mask)
d = ImageDraw.Draw(img)
d.rounded_rectangle([24, 24, S - 24, S - 24], radius=215, outline=(0x2c, 0x3e, 0x53, 255), width=10)

# isometric cube
cx, cy, r = S // 2, S // 2 + 8, 300
w = r * math.cos(math.radians(30))
h = r * 0.5
top_v = (cx, cy - r)
ur = (cx + w, cy - h)
lr = (cx + w, cy + h)
bot_v = (cx, cy + r)
ll = (cx - w, cy + h)
ul = (cx - w, cy - h)
c = (cx, cy)

d.polygon([top_v, ur, c, ul], fill=(0x45, 0xd4, 0x83, 255))   # top face
d.polygon([ul, c, bot_v, ll], fill=(0x1f, 0xa8, 0x5c, 255))   # left face
d.polygon([ur, lr, bot_v, c], fill=(0x12, 0x79, 0x48, 255))   # right face

edge = (0x0d, 0x14, 0x1d, 255)
for a, b in ((ul, c), (c, ur), (c, lr), (c, ll)):
    d.line([a, b], fill=edge, width=12)

# soft highlight on the top face
d.line([(cx - 6, cy - r + 40), (cx - 6, cy - 60)], fill=(0x8f, 0xee, 0xb4, 255), width=14)

png_path = os.path.join(OUT, "craftdeck.png")
ico_path = os.path.join(OUT, "craftdeck.ico")
img.resize((256, 256), Image.LANCZOS).save(png_path)
img.save(ico_path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("wrote", png_path)
print("wrote", ico_path)
