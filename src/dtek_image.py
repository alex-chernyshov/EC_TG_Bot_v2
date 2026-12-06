import io
from functools import cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from src.bot.lang_pack.base import BaseLangPack
from src.dtek import OFF_HALVES, ParsedSchedule

FONTS_DIR = Path(__file__).parent / "assets" / "fonts"
WATERMARK_PATH = Path(__file__).parent / "assets" / "images" / "watermark.png"
# Layout is in logical pixels, sized for portrait phone screens (720 px wide); SCALE keeps text sharp after
# Telegram's compression.
SCALE = 1.5
WIDTH, PAD, HEAD_H, ROW_H, BLOCK_GAP = 720, 32, 40, 64, 20
LEGEND_W, LEGEND_H, LEGEND_GAP = 40, 44, 14
# Fits right of the longest title (ru) and above the table.
WATERMARK_SIZE, WATERMARK_TOP, WATERMARK_OPACITY = 126, 16, 0.4

BG, WHITE = "#F6F8FB", "#FFFFFF"
TEXT, MUTED = "#1B1F24", "#6B7480"
BORDER, LINE, HEADER_BG = "#D3D9E0", "#E2E6EB", "#EEF2F6"
OFF_BG, ICON_OFF, ICON_ON = "#D8DCE1", "#16191D", "#F5B301"
BADGE, BADGE_BORDER = "#FFD666", "#E9B52E"


def render_schedule(schedule: ParsedSchedule, langpack: BaseLangPack) -> bytes:
    """PNG of one group's day in the style of the DTEK site table, split into two 12-hour rows to fit phones.
    Drawn only from `schedule`, like the text."""
    width, pad = _px(WIDTH), _px(PAD)
    head_h, row_h, block_gap = _px(HEAD_H), _px(ROW_H), _px(BLOCK_GAP)
    legend_w, legend_h, legend_gap = _px(LEGEND_W), _px(LEGEND_H), _px(LEGEND_GAP)
    table_w = width - 2 * pad
    cell_w = table_w / 12
    table_top = _px(176)
    legend_top = table_top + 2 * (head_h + row_h + block_gap) + _px(14)
    img = Image.new("RGB", (width, legend_top + 2 * legend_h + legend_gap + pad), BG)
    d = ImageDraw.Draw(img)

    # Header: title, group and day pills, source update time.
    d.text((pad, _px(44)), langpack.IMG_SCHEDULE_TITLE, font=_font(26, "Bold"), fill=TEXT, anchor="lm")
    day = langpack.IMG_DAY_FORMAT.format(
        day=schedule.day.day, month=langpack.IMG_MONTHS.split()[schedule.day.month - 1]
    )
    pills = ((f"{langpack.WORD_GROUP.capitalize()}: {schedule.group_code}", BADGE, BADGE_BORDER), (day, WHITE, BORDER))
    x = pad
    for text, fill, outline in pills:
        pill_w = d.textlength(text, font=_font(22, "SemiBold")) + _px(36)
        d.rounded_rectangle(
            (x, _px(76), x + pill_w, _px(120)), radius=_px(22), fill=fill, outline=outline, width=_px(1.5)
        )
        d.text((x + pill_w / 2, _px(98)), text, font=_font(22, "SemiBold"), fill=TEXT, anchor="mm")
        x += pill_w + _px(12)
    d.text(
        (pad, _px(146)),
        f"{langpack.IMG_SCHEDULE_UPDATED} {schedule.site_updated}",
        font=_font(15),
        fill=MUTED,
        anchor="lm",
    )
    watermark = _watermark()
    img.paste(watermark, (width - pad - watermark.width, _px(WATERMARK_TOP)), watermark)

    # Two tables (00-12 over 12-24), each on its own layer clipped to rounded corners.
    for block in range(2):
        table = Image.new("RGB", (table_w, head_h + row_h), WHITE)
        td = ImageDraw.Draw(table)
        td.rectangle((0, 0, table_w, head_h), fill=HEADER_BG)
        for i in range(12):
            h = block * 12 + i
            x0, x1 = round(i * cell_w), round((i + 1) * cell_w)
            td.text(
                ((x0 + x1) / 2, head_h / 2), f"{h:02d}-{h + 1:02d}", font=_font(14, "SemiBold"), fill=TEXT, anchor="mm"
            )
            _draw_cell(table, x0, head_h, x1 - x0, row_h, *OFF_HALVES[schedule.hours[str(h + 1)]])
        for i in range(1, 12):
            td.line((round(i * cell_w), 0, round(i * cell_w), head_h + row_h), fill=LINE, width=_px(1))
        td.line((0, head_h, table_w, head_h), fill=LINE, width=_px(1))
        top = table_top + block * (head_h + row_h + block_gap)
        mask = Image.new("L", table.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, table.width - 1, table.height - 1), radius=_px(12), fill=255)
        img.paste(table, (pad, top), mask)
        d.rounded_rectangle(
            (pad, top, pad + table.width - 1, top + table.height - 1), radius=_px(12), outline=BORDER, width=_px(1)
        )

    # Legend in a 2 x 2 grid, drawn with the same cells as the table.
    legend = (
        ((False, False), langpack.IMG_LEGEND_ON),
        ((True, True), langpack.IMG_LEGEND_OFF),
        ((True, False), langpack.IMG_LEGEND_FIRST_HALF),
        ((False, True), langpack.IMG_LEGEND_SECOND_HALF),
    )
    for i, (halves, label) in enumerate(legend):
        x, y = pad + (i % 2) * table_w // 2, legend_top + (i // 2) * (legend_h + legend_gap)
        _draw_cell(img, x, y, legend_w, legend_h, *halves)
        d.rectangle((x, y, x + legend_w, y + legend_h), outline=BORDER, width=_px(1))
        d.text((x + legend_w + _px(12), y + legend_h / 2), label, font=_font(17), fill=TEXT, anchor="lm")

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _px(value: float) -> int:
    return round(value * SCALE)


@cache
def _font(size: int, weight: str = "Regular") -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONTS_DIR / f"NotoSans-{weight}.ttf", _px(size))


@cache
def _watermark() -> Image.Image:
    """Watermark cropped to its visible pixels, scaled to fit a WATERMARK_SIZE square and faded to WATERMARK_OPACITY."""
    img = Image.open(WATERMARK_PATH)
    img = img.crop(img.getbbox())
    img.thumbnail((_px(WATERMARK_SIZE), _px(WATERMARK_SIZE)), Image.LANCZOS)
    img.putalpha(img.getchannel("A").point(lambda a: round(a * WATERMARK_OPACITY)))
    return img


@cache
def _bolt_mask(w: int, h: int) -> Image.Image:
    """Crossed-out lightning bolt centred in a w x h mask (drawn on a 24-unit icon grid)."""
    size = _px(28)
    k = size / 24
    ox, oy = (w - size) / 2, (h - size) / 2

    def pt(x: float, y: float) -> tuple[float, float]:
        return ox + x * k, oy + y * k

    mask = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(mask)
    d.polygon([pt(10, 1), pt(3.5, 14), pt(10, 14), pt(8, 23.5), pt(20.5, 9), pt(13.5, 9), pt(17.5, 1)], fill=255)
    d.line([pt(2.5, 2.5), pt(21.5, 21.5)], fill=0, width=max(1, round(4.2 * k)))  # gap around the slash
    d.line([pt(2.5, 2.5), pt(21.5, 21.5)], fill=255, width=max(1, round(2 * k)))
    return mask


def _draw_cell(img: Image.Image, x: int, y: int, w: int, h: int, first_off: bool, second_off: bool) -> None:
    halves = ((first_off, 0, w // 2), (second_off, w // 2, w))
    d = ImageDraw.Draw(img)
    for off, x0, x1 in halves:
        d.rectangle((x + x0, y, x + x1, y + h), fill=OFF_BG if off else WHITE)
    if not (first_off or second_off):
        return
    # The bolt is black over an "off" half and yellow over an "on" half, like the DTEK table.
    for off, x0, x1 in halves:
        mask = _bolt_mask(w, h).copy()
        md = ImageDraw.Draw(mask)
        if x0:
            md.rectangle((0, 0, x0 - 1, h), fill=0)
        md.rectangle((x1, 0, w, h), fill=0)
        img.paste(ICON_OFF if off else ICON_ON, (x, y, x + w, y + h), mask)
