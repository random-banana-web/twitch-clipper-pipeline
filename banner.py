"""
Emoji-Capable Green Pill Title Banner Generator
Creates crisp rounded PNG title banners with multi-line wrapping and color emoji support.
"""
from __future__ import annotations

import os
from pathlib import Path
import config

def is_emoji_char(ch: str) -> bool:
    """Checks if a character is within common emoji Unicode ranges."""
    cp = ord(ch)
    return (
        cp >= 0x1F000
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or cp in (0xFE0F, 0x200D, 0x20E3)
    )

def split_emoji_runs(text: str) -> list[tuple[str, bool]]:
    """Splits string into consecutive runs of text vs emoji characters."""
    if not text:
        return []
    runs: list[tuple[str, bool]] = []
    cur_chars = [text[0]]
    cur_is_emoji = is_emoji_char(text[0])
    for ch in text[1:]:
        is_em = is_emoji_char(ch)
        if is_em == cur_is_emoji:
            cur_chars.append(ch)
        else:
            runs.append(("".join(cur_chars), cur_is_emoji))
            cur_chars = [ch]
            cur_is_emoji = is_em
    runs.append(("".join(cur_chars), cur_is_emoji))
    return runs

def generate_title_banner(text: str, out_path: Path) -> bool:
    """
    Renders an emoji-capable rounded green-pill banner to a PNG file.
    Returns True if successfully generated, False otherwise.
    """
    if not text or not text.strip():
        return False

    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        print("[Banner] Pillow is not installed. To enable title banners, run 'pip install pillow'.")
        return False

    text_font = None
    for fpath in (
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if os.path.exists(fpath):
            try:
                text_font = ImageFont.truetype(fpath, config.BANNER_FONT_SIZE)
                break
            except Exception:
                pass
    if text_font is None:
        text_font = ImageFont.load_default()

    emoji_font = None
    for fpath in (
        "C:/Windows/Fonts/seguiemj.ttf",
        "/System/Library/Fonts/Apple Color Emoji.ttc",
        "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    ):
        if os.path.exists(fpath):
            try:
                emoji_font = ImageFont.truetype(fpath, config.BANNER_FONT_SIZE)
                break
            except Exception:
                pass

    def measure_run(seg: str, is_em: bool) -> tuple[int, int, int]:
        fnt = emoji_font if (is_em and emoji_font is not None) else text_font
        try:
            bbox = fnt.getbbox(seg)
            w = max(1, bbox[2] - bbox[0])
            return w, bbox[1], bbox[3]
        except Exception:
            return max(1, len(seg) * 20), 0, config.BANNER_FONT_SIZE

    # Wrap words onto multiple lines only if wider than 880px
    max_line_w = 880
    words = text.strip().split(" ")
    lines: list[str] = []
    cur_line = ""
    for word in words:
        candidate = f"{cur_line} {word}".strip()
        cand_w = sum(measure_run(s, e)[0] for s, e in split_emoji_runs(candidate))
        if cand_w <= max_line_w or not cur_line:
            cur_line = candidate
        else:
            lines.append(cur_line)
            cur_line = word
    if cur_line:
        lines.append(cur_line)

    pad_x = 28
    pad_y = 14
    line_height = int(config.BANNER_FONT_SIZE * 1.32)
    line_runs = [split_emoji_runs(line) for line in lines]
    line_widths = [
        sum(measure_run(s, e)[0] for s, e in runs) for runs in line_runs
    ]

    pill_w = min(980, max(line_widths) + pad_x * 2)
    pill_h = len(lines) * line_height + pad_y * 2

    img = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [0, 0, pill_w - 1, pill_h - 1],
        radius=14,
        fill=config.BANNER_BG_COLOR,
    )

    for line_idx, runs in enumerate(line_runs):
        lw = line_widths[line_idx]
        cur_x = (pill_w - lw) // 2
        row_top = pad_y + line_idx * line_height
        for seg, is_em in runs:
            w, top, bottom = measure_run(seg, is_em)
            glyph_h = max(1, bottom - top)
            draw_y = row_top + (line_height - glyph_h) // 2 - top
            if is_em and emoji_font is not None:
                try:
                    draw.text((cur_x, draw_y), seg, font=emoji_font, embedded_color=True)
                except Exception:
                    draw.text((cur_x, draw_y), seg, font=text_font, fill=config.BANNER_TEXT_COLOR)
            else:
                draw.text((cur_x + 1, draw_y + 2), seg, font=text_font, fill=(0, 0, 0, 140))
                draw.text((cur_x, draw_y), seg, font=text_font, fill=config.BANNER_TEXT_COLOR)
            cur_x += w

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG")
    return True
