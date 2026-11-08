"""Draws assets/app.ico (a vintage lens seen from the front). Run once; needs Pillow."""

import math
from pathlib import Path
from PIL import Image, ImageDraw

SIZE = 512
img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

def ring(radius, fill, outline=None, width=0):
    c = SIZE / 2
    d.ellipse((c - radius, c - radius, c + radius, c + radius), fill=fill, outline=outline, width=width)

ring(250, (196, 160, 92))           # brass outer barrel
ring(232, (40, 36, 34))             # black focus ring
for i in range(48):                 # knurling on the focus ring
    a = 2 * math.pi * i / 48
    c = SIZE / 2
    x1, y1 = c + 214 * math.cos(a), c + 214 * math.sin(a)
    x2, y2 = c + 232 * math.cos(a), c + 232 * math.sin(a)
    d.line((x1, y1, x2, y2), fill=(90, 82, 76), width=6)
ring(200, (150, 120, 70))           # brass name ring
ring(184, (22, 22, 26))             # inner barrel
ring(150, (28, 46, 74))             # front element (blue coating)
ring(110, (42, 72, 112))
ring(64, (12, 16, 24))              # aperture opening
d.ellipse((170, 150, 250, 210), fill=(255, 255, 255, 120))  # reflection
d.ellipse((290, 300, 315, 320), fill=(220, 170, 90, 140))   # amber coating glint

out = Path(__file__).with_name("app.ico")
img.save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])

print("wrote", out)
