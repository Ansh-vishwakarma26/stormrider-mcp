"""Stormrider pixel-art emblem: a winged lightning bolt, drawn on a 40x40 grid, gold -> bronze.

    python docs/brand/make_logo.py      -> docs/brand/logo.png (640x640) and logo-64.png
"""

from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
N = 44  # 40x40 drawing + 2 px margin
PAD = 2
GOLD, AMBER, BRONZE, DARK = (255, 215, 0), (255, 191, 0), (205, 127, 50), (184, 134, 11)
OUTLINE, WHITE, SPARK = (20, 12, 2), (255, 248, 214), (127, 227, 255)

BOLT = [(24, 1), (13, 21), (19, 21), (14, 39), (29, 15), (22, 15), (29, 1)]
WING_L = [
    [(15, 13), (1, 6), (2, 9), (14, 16)],
    [(14, 16), (2, 12), (4, 15), (14, 19)],
    [(14, 19), (4, 18), (7, 21), (14, 21)],
]
WING_R = [[(41 - x, y) for x, y in w] for w in WING_L]
WING_R = [[(x + 1, y) for x, y in w] for w in WING_R]  # the bolt leans right: attach a bit further out


def mask(polys):
    m = Image.new("1", (N, N), 0)
    d = ImageDraw.Draw(m)
    for p in polys:
        d.polygon([(x + PAD, y + PAD) for x, y in p], fill=1)
    return m


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def main():
    bolt, wings = mask([BOLT]), mask(WING_L + WING_R)
    img = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    px = img.load()
    for y in range(N):
        t = y / (N - 1)
        bolt_c = lerp(GOLD, AMBER, t * 1.4) if t < 0.7 else lerp(AMBER, BRONZE, (t - 0.7) / 0.3)
        for x in range(N):
            if wings.getpixel((x, y)):
                # feathers: bronze at the tips, amber at the root
                root = 1 - min(abs(x - 22.5) / 19, 1)
                px[x, y] = (*lerp(DARK, AMBER, root), 255)
            if bolt.getpixel((x, y)):
                px[x, y] = (*bolt_c, 255)
    # highlight: the left edge of the bolt
    for y in range(N):
        row = [x for x in range(N) if bolt.getpixel((x, y))]
        if row and y < 30:
            px[row[0], y] = (*WHITE, 255)
    # 1-px dark outline around everything
    out = img.copy()
    op = out.load()
    for y in range(N):
        for x in range(N):
            if px[x, y][3]:
                continue
            if any(0 <= x + dx < N and 0 <= y + dy < N and px[x + dx, y + dy][3]
                   for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))):
                op[x, y] = (*OUTLINE, 255)
    # a few electric sparks
    for x, y in ((10, 29), (11, 30), (9, 30), (35, 27), (36, 26), (34, 35), (7, 36), (37, 6)):
        if not op[x, y][3]:
            op[x, y] = (*SPARK, 255)
    out.resize((704, 704), Image.NEAREST).save(HERE / "logo.png")
    out.resize((64, 64), Image.NEAREST).save(HERE / "logo-64.png")
    print("ok")


if __name__ == "__main__":
    main()
