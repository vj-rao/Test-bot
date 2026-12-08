"""TURAN roulette wheel renderer: black, turquoise and gold with Kazakh ornaments."""
from io import BytesIO
import math

from PIL import Image, ImageDraw, ImageFont


SIZE = 640
CENTER = SIZE // 2
RADIUS = 248
BG = "#050607"
GOLD = "#D9AD52"
LIGHT_GOLD = "#F3D58A"
TURQUOISE = "#087F80"
DARK_TURQUOISE = "#07545B"
NAVY = "#10242B"
PALE = "#F4E8C8"


def _font(size, bold=False):
    candidates = (
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
         "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _centered_text(draw, xy, text, font, fill):
    box = draw.textbbox((0, 0), text, font=font)
    draw.text((xy[0] - (box[2] - box[0]) / 2,
               xy[1] - (box[3] - box[1]) / 2 - box[1]),
              text, font=font, fill=fill)


def _draw_horn(draw, x, y, angle, scale=1.0, color=GOLD, width=3):
    """Compact mirrored ram-horn motif used around the outer rim."""
    ca, sa = math.cos(angle), math.sin(angle)

    def point(px, py):
        return (x + (px * ca - py * sa) * scale,
                y + (px * sa + py * ca) * scale)

    # Two curled horns and a small central diamond.
    left = [(-2, 0), (-9, -5), (-17, -5), (-22, -1), (-21, 5),
            (-16, 7), (-13, 3), (-15, 1)]
    right = [(-px, py) for px, py in left]
    draw.line([point(px, py) for px, py in left], fill=color, width=width, joint="curve")
    draw.line([point(px, py) for px, py in right], fill=color, width=width, joint="curve")
    diamond = [point(0, -5), point(5, 0), point(0, 5),
               point(-5, 0), point(0, -5)]
    draw.line(diamond, fill=LIGHT_GOLD, width=max(1, width - 1), joint="curve")


def _draw_fixed_frame(draw):
    # Black field and layered circular metalwork.
    draw.ellipse((CENTER - 302, CENTER - 302, CENTER + 302, CENTER + 302),
                 outline=GOLD, width=3)
    draw.ellipse((CENTER - 292, CENTER - 292, CENTER + 292, CENTER + 292),
                 outline="#765525", width=2)
    draw.ellipse((CENTER - 278, CENTER - 278, CENTER + 278, CENTER + 278),
                 outline=LIGHT_GOLD, width=2)

    # Repeating Kazakh-inspired ram-horn ornament around the perimeter.
    for i in range(32):
        a = -math.pi / 2 + 2 * math.pi * i / 32
        x = CENTER + math.cos(a) * 287
        y = CENTER + math.sin(a) * 287
        _draw_horn(draw, x, y, a + math.pi / 2, scale=0.78, width=2)

    # Small turquoise/gold studs between ornamental repeats.
    for i in range(64):
        a = 2 * math.pi * i / 64
        x = CENTER + math.cos(a) * 268
        y = CENTER + math.sin(a) * 268
        r = 3 if i % 2 == 0 else 2
        draw.ellipse((x-r, y-r, x+r, y+r),
                     fill=TURQUOISE if i % 2 == 0 else GOLD)


def _draw_pointer(draw):
    # Fixed top pointer, with a dark inset and gold edge.
    draw.polygon([(CENTER, 35), (CENTER - 25, 79), (CENTER + 25, 79)],
                 fill=GOLD, outline=LIGHT_GOLD)
    draw.polygon([(CENTER, 46), (CENTER - 14, 72), (CENTER + 14, 72)],
                 fill=TURQUOISE)


def make_wheel_gif(players, selected_user_id):
    """Render a TURAN-styled wheel; the selected player stops beneath the pointer."""
    players = list(players or [])
    names = [str(p["full_name"])[:22] for p in players] or ["Участник"]
    count = len(names)
    selected_index = next(
        (i for i, p in enumerate(players)
         if p["user_id"] == selected_user_id),
        0,
    )

    title_font = _font(25, bold=True)
    name_font = _font(14, bold=True)
    small_font = _font(10, bold=True)

    final_rotation = 2 * math.pi * selected_index / count
    frame_count = 48
    frames = []

    for frame_no in range(frame_count):
        progress = frame_no / (frame_count - 1)
        eased = 1 - (1 - progress) ** 3
        rotation = -eased * (2 * math.pi * 6) - final_rotation * eased

        image = Image.new("RGB", (SIZE, SIZE), BG)
        draw = ImageDraw.Draw(image)
        _draw_fixed_frame(draw)

        # Wheel sectors and their gold dividers.
        bbox = (CENTER - RADIUS, CENTER - RADIUS,
                CENTER + RADIUS, CENTER + RADIUS)
        for i, name in enumerate(names):
            start = -90 + (360 * i / count) + math.degrees(rotation)
            end = -90 + (360 * (i + 1) / count) + math.degrees(rotation)
            sector_color = TURQUOISE if i % 2 == 0 else NAVY
            draw.pieslice(bbox, start=start, end=end,
                          fill=sector_color, outline=GOLD, width=2)

            mid = math.radians((start + end) / 2)
            label_radius = 174
            x = CENTER + math.cos(mid) * label_radius
            y = CENTER + math.sin(mid) * label_radius
            label = name
            max_width = 118
            while len(label) > 5 and draw.textbbox((0, 0), label, font=name_font)[2] > max_width:
                label = label[:-2] + "…"
            text_box = draw.textbbox((0, 0), label, font=name_font)
            tw, th = text_box[2] - text_box[0], text_box[3] - text_box[1]
            pad_x, pad_y = 8, 6
            draw.rounded_rectangle(
                (x - tw / 2 - pad_x, y - th / 2 - pad_y,
                 x + tw / 2 + pad_x, y + th / 2 + pad_y),
                radius=9, fill="#061719", outline=LIGHT_GOLD, width=1,
            )
            _centered_text(draw, (x, y), label, name_font, PALE)

        # Inner ornamental rings and repeating small diamonds.
        draw.ellipse((CENTER - 111, CENTER - 111, CENTER + 111, CENTER + 111),
                     outline=GOLD, width=4)
        draw.ellipse((CENTER - 101, CENTER - 101, CENTER + 101, CENTER + 101),
                     outline=TURQUOISE, width=3)
        for i in range(16):
            a = 2 * math.pi * i / 16
            x = CENTER + math.cos(a) * 116
            y = CENTER + math.sin(a) * 116
            draw.polygon([(x, y - 5), (x + 5, y),
                          (x, y + 5), (x - 5, y)], fill=GOLD)

        # Central medallion.
        draw.ellipse((CENTER - 82, CENTER - 82, CENTER + 82, CENTER + 82),
                     fill="#05090A", outline=LIGHT_GOLD, width=5)
        draw.ellipse((CENTER - 72, CENTER - 72, CENTER + 72, CENTER + 72),
                     outline=TURQUOISE, width=3)
        _centered_text(draw, (CENTER, CENTER - 12), "TURAN",
                       title_font, LIGHT_GOLD)
        _centered_text(draw, (CENTER, CENTER + 22), "РУЛЕТКА",
                       small_font, PALE)

        _draw_pointer(draw)
        frames.append(image)

    output = BytesIO()
    frames[0].save(
        output, format="GIF", save_all=True, append_images=frames[1:],
        duration=80, loop=1, optimize=True,
    )
    output.seek(0)
    return output.getvalue()
