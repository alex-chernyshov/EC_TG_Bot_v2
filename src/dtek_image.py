import io
from functools import cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from src.bot.lang_pack.base import BaseLangPack
from src.dtek import OFF_HALVES, ParsedSchedule

FONTS_DIR = Path(__file__).parent / "assets" / "fonts"
# Layout is in reference-image pixels (1325 px wide); SCALE keeps text sharp after Telegram's compression.
SCALE = 1.5
PAD, LEFT_W, CELL_W, HEAD_H, ROW_H = 36, 170, 45, 82, 56
LEGEND_W, LEGEND_H = 44, 56

BG, WHITE = "#F6F8FB", "#FFFFFF"
TEXT, MUTED = "#1B1F24", "#6B7480"
BORDER, LINE, HEADER_BG = "#D3D9E0", "#E2E6EB", "#EEF2F6"
OFF_BG, ICON_OFF, ICON_ON = "#D8DCE1", "#16191D", "#F5B301"
BADGE, BADGE_BORDER = "#FFD666", "#E9B52E"


def render_schedule(schedule: ParsedSchedule, langpack: BaseLangPack) -> bytes:
    """PNG of one group's day in the style of the DTEK site table. Drawn only from `schedule`, like the text."""
    pad, left_w, cell_w, head_h, row_h = _px(PAD), _px(LEFT_W), _px(CELL_W), _px(HEAD_H), _px(ROW_H)
    legend_w, legend_h = _px(LEGEND_W), _px(LEGEND_H)
    table_w, table_h = left_w + cell_w * 24, head_h + row_h
    width = pad * 2 + table_w
    table_top = _px(146)
    legend_top = table_top + table_h + _px(38)
    img = Image.new("RGB", (width, legend_top + legend_h + pad), BG)
    d = ImageDraw.Draw(img)

    # Header: title, group pill, source update time.
    d.text((pad, _px(62)), langpack.IMG_SCHEDULE_TITLE, font=_font(28, "Bold"), fill=TEXT, anchor="lm")
    badge = f"{langpack.WORD_GROUP.capitalize()}: {schedule.group_code}"
    badge_w = d.textlength(badge, font=_font(28)) + _px(48)
    d.rounded_rectangle(
        (width - pad - badge_w, _px(36), width - pad, _px(88)),
        radius=_px(26),
        fill=BADGE,
        outline=BADGE_BORDER,
        width=_px(1.5),
    )
    d.text((width - pad - badge_w / 2, _px(62)), badge, font=_font(28), fill=TEXT, anchor="mm")
    d.text(
        (pad, _px(120)),
        f"{langpack.IMG_SCHEDULE_UPDATED} {schedule.site_updated}",
        font=_font(14),
        fill=MUTED,
        anchor="lm",
    )

    # Table on its own layer, clipped to rounded corners.
    table = Image.new("RGB", (table_w, table_h), WHITE)
    td = ImageDraw.Draw(table)
    td.rectangle((0, 0, table_w, head_h), fill=HEADER_BG)
    td.multiline_text(
        (_px(16), head_h / 2),
        langpack.IMG_TIME_SLOTS,
        font=_font(16, "SemiBold"),
        fill=TEXT,
        anchor="lm",
        spacing=_px(2),
    )
    day = langpack.IMG_DAY_FORMAT.format(
        day=schedule.day.day, month=langpack.IMG_MONTHS.split()[schedule.day.month - 1]
    )
    td.text((_px(16), head_h + row_h / 2), day, font=_font(17, "SemiBold"), fill=TEXT, anchor="lm")
    for h in range(24):
        x = left_w + h * cell_w
        label = _vertical_text(f"{h:02d}-{h + 1:02d}", _font(16, "SemiBold"))
        table.paste(TEXT, (x + (cell_w - label.width) // 2, _px(14)), label)
        _draw_cell(table, x, head_h, cell_w, row_h, *OFF_HALVES[schedule.hours[str(h + 1)]])
    for h in range(24):
        x = left_w + h * cell_w
        td.line((x, 0, x, table_h), fill=LINE, width=_px(1))
    td.line((0, head_h, table_w, head_h), fill=LINE, width=_px(1))
    mask = Image.new("L", table.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, table_w - 1, table_h - 1), radius=_px(12), fill=255)
    img.paste(table, (pad, table_top), mask)
    d.rounded_rectangle(
        (pad, table_top, pad + table_w - 1, table_top + table_h - 1), radius=_px(12), outline=BORDER, width=_px(1)
    )

    # Legend, drawn with the same cells as the table.
    legend = (
        ((False, False), langpack.IMG_LEGEND_ON),
        ((True, True), langpack.IMG_LEGEND_OFF),
        ((True, False), langpack.IMG_LEGEND_FIRST_HALF),
        ((False, True), langpack.IMG_LEGEND_SECOND_HALF),
    )
    x = pad
    for halves, label in legend:
        _draw_cell(img, x, legend_top, legend_w, legend_h, *halves)
        d.rectangle((x, legend_top, x + legend_w, legend_top + legend_h), outline=BORDER, width=_px(1))
        d.text((x + legend_w + _px(12), legend_top + legend_h / 2), label, font=_font(15), fill=TEXT, anchor="lm")
        x += legend_w + _px(52) + int(d.textlength(label, font=_font(15)))

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _px(value: float) -> int:
    return round(value * SCALE)


@cache
def _font(size: int, weight: str = "Regular") -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONTS_DIR / f"NotoSans-{weight}.ttf", _px(size))


def _vertical_text(text: str, font: ImageFont.FreeTypeFont) -> Image.Image:
    """Mask of `text` reading top-to-bottom, like the DTEK table's hour headers."""
    height = _px(22)
    mask = Image.new("L", (int(font.getlength(text)) + 2, height), 0)
    ImageDraw.Draw(mask).text((0, height / 2), text, font=font, fill=255, anchor="lm")
    return mask.rotate(-90, expand=True)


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
