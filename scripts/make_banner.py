"""Generate assets/banner.png for bitpirate-mcp (1600x500, dark theme, crisp text).

v2 (2026-12-09): device art switched to a tilted ESP32-S3 DevKit-style board
(black PCB, gold header pins, silver RF shield can labeled ESP32-S3, zigzag
PCB antenna, USB-C + two tactile buttons, SMD field) with glowing protocol
callout tags, after the user-supplied reference. Tool coverage updated to the
full 90-tool surface: UART/SPI/I2C/1-Wire/DIO/PWM/Wi-Fi-BLE plus the
Cardputer peripherals (IR, LoRa, GNSS, IMU).
"""
import math
import random
from PIL import Image, ImageDraw, ImageFont, ImageFilter

W, H = 1600, 500
BG = (8, 12, 22)
TEAL = (45, 212, 191)
TEAL_DIM = (38, 170, 155)
WHITE = (240, 246, 252)
GREY = (148, 163, 178)
GREY_DIM = (110, 125, 145)
AMBER = (240, 180, 72)
BLUE = (110, 168, 254)
PCB_BLACK = (20, 21, 26)
PCB_EDGE = (66, 70, 80)
TRACE_GOLD = (118, 96, 42)
SILVER = (150, 158, 170)
SILVER_HI = (208, 207, 216)
SILVER_LO = (104, 110, 122)
CHIP = (30, 32, 38)
CHIP_EDGE = (66, 72, 84)
GOLD = (212, 180, 90)
GOLD_DIM = (148, 122, 58)
TAN = (186, 156, 108)
ORANGE = (212, 124, 54)
SOCKET = (40, 42, 50)

B = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
R = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
M = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"

f_title = ImageFont.truetype(B, 84)
f_sub = ImageFont.truetype(R, 27)
f_badge = ImageFont.truetype(B, 22)
f_silk = ImageFont.truetype(M, 13)
f_shield = ImageFont.truetype(B, 21)
f_tag = ImageFont.truetype(B, 20)
f_conn = ImageFont.truetype(R, 18)

img = Image.new("RGB", (W, H), BG)
d = ImageDraw.Draw(img)

# ---- background circuit traces (deterministic) ----
random.seed(42)
for i in range(26):
    x, y = random.randint(0, W), random.randint(0, H)
    col = (30, 46, 68)
    pts = [(x, y)]
    for _ in range(3):
        if random.random() < 0.5:
            x += random.choice([-1, 1]) * random.randint(80, 300)
        else:
            y += random.choice([-1, 1]) * random.randint(50, 240)
        pts.append((x, y))
    d.line(pts, fill=col, width=2)
    d.ellipse([x - 4, y - 4, x + 4, y + 4], outline=col, width=2)
for i in range(10):
    x, y = random.randint(40, W - 40), random.randint(40, H - 40)
    d.ellipse([x - 2, y - 2, x + 2, y + 2], fill=(56, 80, 110))

# ---- glow behind board ----
glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
gd = ImageDraw.Draw(glow)
gd.ellipse([1020, 20, 1580, 480], fill=(20, 120, 105, 90))
glow = glow.filter(ImageFilter.GaussianBlur(70))
img = Image.alpha_composite(img.convert("RGBA"), glow)
img = img.convert("RGB")
d = ImageDraw.Draw(img)

# ---- board layer: upright ESP32-S3 DevKit-style board, then tilt ----
BW, BH = 250, 470                      # layer size (incl. header pins)
BX0, BY0, BX1, BY1 = 15, 15, 235, 455  # PCB rect inside the layer
board = Image.new("RGBA", (BW, BH), (0, 0, 0, 0))
bd = ImageDraw.Draw(board)

# pin headers: gold pins protruding from both long edges (14 per side)
for i in range(14):
    y = 48 + i * 28
    bd.rectangle([14, y - 7, 26, y + 7], fill=SOCKET)          # left socket
    bd.rectangle([4, y - 4, 18, y + 4], fill=GOLD)             # left pin
    bd.rectangle([4, y - 4, 8, y + 4], fill=GOLD_DIM)
    bd.rectangle([BX1 - 11, y - 7, BX1 + 1, y + 7], fill=SOCKET)   # right socket
    bd.rectangle([BX1 - 2, y - 4, BX1 + 12, y + 4], fill=GOLD)     # right pin
    bd.rectangle([BX1 + 8, y - 4, BX1 + 12, y + 4], fill=GOLD_DIM)

# PCB
bd.rounded_rectangle([BX0, BY0, BX1, BY1], radius=14,
                     fill=PCB_BLACK + (255,), outline=PCB_EDGE, width=2)

# mounting holes (gold rings) at the corners
for hx, hy in [(BX0 + 17, BY0 + 17), (BX1 - 17, BY0 + 17),
               (BX0 + 17, BY1 - 17), (BX1 - 17, BY1 - 17)]:
    bd.ellipse([hx - 7, hy - 7, hx + 7, hy + 7], outline=GOLD, width=3)
    bd.ellipse([hx - 3, hy - 3, hx + 3, hy + 3], fill=(10, 10, 14))

# PCB antenna: zigzag meander trace above the shield
zig = [(58, 92), (58, 78), (88, 78), (88, 64), (58, 64), (58, 50),
       (88, 50), (88, 38), (118, 38), (118, 50), (148, 50), (148, 64),
       (118, 64), (118, 78), (148, 78), (148, 92), (170, 92)]
bd.line(zig, fill=GOLD_DIM, width=4, joint="curve")
bd.line([(170, 92), (170, 104)], fill=GOLD_DIM, width=4)   # feed to shield

# RF shield can (top third), brushed silver, black ESP32-S3 label
bd.rounded_rectangle([32, 104, 218, 222], radius=8,
                     fill=SILVER, outline=SILVER_LO, width=2)
for yy in range(110, 218, 7):
    bd.line([38, yy, 212, yy], fill=(168, 174, 186), width=1)
bd.line([36, 107, 214, 107], fill=SILVER_HI, width=2)
_sh = "ESP32-S3"
_tw = bd.textlength(_sh, font=f_shield)
bd.text((125 - _tw / 2, 152), _sh, font=f_shield, fill=(24, 26, 30))

# SMD field (middle): main QFN + helper chips + passives + crystal + LED
qx0, qy0, qx1, qy1 = 85, 242, 165, 322
bd.rounded_rectangle([qx0, qy0, qx1, qy1], radius=6,
                     fill=CHIP, outline=CHIP_EDGE, width=2)
for i in range(7):
    t = qx0 + 8 + i * 11
    bd.rectangle([t, qy0 - 6, t + 6, qy0], fill=SILVER)
    bd.rectangle([t, qy1, t + 6, qy1 + 6], fill=SILVER)
for i in range(7):
    t = qy0 + 8 + i * 11
    bd.rectangle([qx0 - 6, t, qx0, t + 6], fill=SILVER)
    bd.rectangle([qx1, t, qx1 + 6, t + 6], fill=SILVER)
bd.ellipse([qx0 + 8, qy0 + 8, qx0 + 16, qy0 + 16],
           outline=(96, 104, 118), width=2)                    # pin-1 mark
bd.rounded_rectangle([38, 252, 72, 276], radius=3,             # regulator
                     fill=CHIP, outline=CHIP_EDGE, width=1)
for i in range(3):
    t = 42 + i * 10
    bd.rectangle([t, 246, t + 6, 252], fill=SILVER)
    bd.rectangle([t, 276, t + 6, 282], fill=SILVER)
bd.rounded_rectangle([178, 248, 208, 270], radius=3,           # UART chip
                     fill=CHIP, outline=CHIP_EDGE, width=1)
for (px, py, col) in [(46, 300, TAN), (60, 318, (36, 38, 44)),
                      (178, 296, TAN), (196, 314, (36, 38, 44)),
                      (44, 336, (36, 38, 44)), (196, 334, TAN)]:
    bd.rectangle([px, py, px + 16, py + 9], fill=col)
    bd.rectangle([px, py, px + 4, py + 9], fill=SILVER_LO)
    bd.rectangle([px + 12, py, px + 16, py + 9], fill=SILVER_LO)
bd.rectangle([140, 338, 164, 352], fill=ORANGE)                # orange part
bd.rectangle([140, 338, 146, 352], fill=SILVER_LO)
bd.rectangle([158, 338, 164, 352], fill=SILVER_LO)
bd.rounded_rectangle([96, 338, 130, 354], radius=6,            # crystal
                     fill=SILVER_HI, outline=SILVER_LO, width=1)
bd.ellipse([40, 228, 50, 238], fill=TEAL)                      # LEDs
bd.ellipse([56, 228, 66, 238], fill=(80, 95, 110))

# bottom: USB-C + two tactile buttons flanking it
bd.rounded_rectangle([92, 396, 158, 430], radius=11,
                     fill=SILVER_HI, outline=SILVER_LO, width=2)
bd.rounded_rectangle([100, 404, 150, 422], radius=7, fill=(46, 48, 56))
for bx in (56, 170):
    bd.rounded_rectangle([bx, 400, bx + 24, 424], radius=4,
                         fill=SILVER, outline=SILVER_LO, width=1)
    bd.ellipse([bx + 8, 408, bx + 16, 416], fill=(70, 74, 84))

# silkscreen + gold traces
bd.text((36, 366), "BIT PIRATE", font=f_silk, fill=(178, 196, 186))
bd.text((36, 384), "ESP32-S3 DEVKIT", font=f_silk, fill=(140, 152, 160))
for pts in ([(26, 130), (52, 130), (52, 160)],
            [(224, 300), (200, 300), (200, 330)],
            [(26, 350), (60, 350), (60, 380)],
            [(224, 240), (196, 240), (196, 210)]):
    bd.line(pts, fill=TRACE_GOLD, width=2)

# tilt: clockwise ~30 deg so the antenna end runs to the upper right
ANG = -30.0
SCALE = 0.88
lw, lh = int(BW * SCALE), int(BH * SCALE)
board = board.resize((lw, lh), Image.Resampling.LANCZOS)
rot = board.rotate(ANG, expand=True, resample=Image.Resampling.BICUBIC)
BCX, BCY = 1300, 250                     # board center on the canvas
px, py = BCX - rot.width // 2, BCY - rot.height // 2
img.paste(rot, (px, py), rot)
d = ImageDraw.Draw(img)


def anchor(x, y):
    """Map a point in upright-layer coords to canvas coords after tilt."""
    xp, yp = x * SCALE, y * SCALE
    u, v = xp - lw / 2, yp - lh / 2
    a = math.radians(ANG)
    ca, sa = math.cos(a), math.sin(a)
    up = u * ca + v * sa
    vp = -u * sa + v * ca
    return (px + up + rot.width / 2, py + vp + rot.height / 2)


def callout(text, color, tag_c, from_side, dot_xy):
    """Rounded-outline tag + leader line + glowing dot on the board."""
    tx, ty = tag_c
    tw = d.textlength(text, font=f_tag)
    x0, y0 = tx - tw / 2 - 15, ty - 17
    x1, y1 = tx + tw / 2 + 15, ty + 17
    if from_side == "right":
        sx = x1
    elif from_side == "left":
        sx = x0
    else:
        sx = tx
    d.line([(sx, ty), dot_xy], fill=color, width=2)
    d.rounded_rectangle([x0, y0, x1, y1], radius=13,
                        fill=(11, 17, 27), outline=color, width=2)
    d.text((tx - tw / 2, ty - 13), text, font=f_tag, fill=color)
    gx, gy = dot_xy
    d.ellipse([gx - 9, gy - 9, gx + 9, gy + 9], outline=color, width=1)
    d.ellipse([gx - 4, gy - 4, gx + 4, gy + 4], fill=color)


# protocol callouts: left header pins + the USB-C connector
callout("UART", TEAL, (985, 84), "right", anchor(11, 96))
callout("SPI", TEAL, (938, 196), "right", anchor(11, 196))
callout("I²C", AMBER, (975, 285), "right", anchor(11, 296))
callout("1-Wire", BLUE, (958, 416), "right", anchor(11, 388))
callout("USB-C", TEAL, (1490, 452), "left", anchor(125, 428))

# ---- title block ----
t1 = "Bit Pirate "
t2 = "MCP"
x = 70
d.text((x, 60), t1, font=f_title, fill=WHITE)
x += d.textlength(t1, font=f_title)
d.text((x, 60), t2, font=f_title, fill=TEAL)

d.text((70, 176), "Agent-driven multibus bench for the ESP32-Bit-Pirate",
       font=f_sub, fill=GREY)
d.text((70, 214), "UART · SPI · I²C · 1-Wire · DIO · PWM · Wi-Fi/BLE · IR",
       font=f_sub, fill=GREY)
d.text((70, 250), "LoRa · GNSS · IMU · on-device flash RE",
       font=f_sub, fill=GREY)
d.line([(70, 292), (250, 292)], fill=TEAL_DIM, width=3)

# ---- badges ---- (row must end <= ~1050: the board zone starts near x=1080)
BATTERY_STEPS = 130   # 113 rig steps + 17 cardputer steps (run2 2026-12-09)
badges = ["90 MCP tools", f"{BATTERY_STEPS}-step battery",
          "On-device flash analysis", "MIT"]
bx = 70
for b in badges:
    tw = d.textlength(b, font=f_badge)
    w = int(tw) + 36
    d.rounded_rectangle([bx, 312, bx + w, 354], radius=21, fill=(14, 40, 42),
                        outline=TEAL_DIM, width=2)
    d.text((bx + 18, 320), b, font=f_badge, fill=(170, 235, 220))
    bx += w + 18

d.text((70, 448), "github.com/Indigaz/bitpirate-mcp", font=f_conn,
       fill=(95, 112, 135))

img.convert("RGB").save("/home/christian/opt/bitpirate-mcp/assets/banner.png")
print("saved", img.size)