"""
ASS Subtitle Generator
Generates Advanced SubStation Alpha (.ass) subtitles with word-level active-highlight timing.
"""
from __future__ import annotations

from pathlib import Path
import config

def format_ass_time(seconds: float) -> str:
    """Converts seconds into ASS subtitle timestamp format: H:MM:SS.CC"""
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    centis = int(round((seconds - int(seconds)) * 100))
    if centis >= 100:
        secs += 1
        centis = 0
    return f"{hrs}:{mins:02d}:{secs:02d}.{centis:02d}"

def generate_ass_subtitles(
    words: list[tuple[str, float, float]],
    out_ass_path: Path,
    words_per_caption: int = config.WORDS_PER_CAPTION,
    base_color: str = config.BASE_TEXT_COLOR,
    active_color: str = config.ACTIVE_WORD_COLOR,
) -> bool:
    """
    Generates an Advanced SubStation Alpha (.ass) file with word-by-word
    color highlighting and pop animation.
    """
    if not words:
        return False

    header_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "WrapStyle: 2",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,Arial Black,74,{base_color},&H000000FF,&H00000000,&H90000000,-1,0,0,0,100,100,1,0,1,5,3,2,60,60,560,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    events: list[str] = []
    total_words = len(words)

    for i in range(0, total_words, words_per_caption):
        chunk = words[i : i + words_per_caption]
        for active_idx, (_, w_start, w_end) in enumerate(chunk):
            if active_idx + 1 < len(chunk):
                next_start = chunk[active_idx + 1][1]
                end_t = next_start if (next_start - w_end) < 0.40 else w_end
            elif i + words_per_caption < total_words:
                next_start = words[i + words_per_caption][1]
                end_t = next_start if (next_start - w_end) < 0.35 else w_end
            else:
                end_t = w_end + 0.15

            if end_t <= w_start:
                end_t = w_start + 0.10

            styled_parts = []
            for j, (wt, _, _) in enumerate(chunk):
                safe_wt = wt.replace("{", "").replace("}", "")
                if j == active_idx:
                    styled_parts.append(
                        f"{{\\c{active_color}&\\fscx112\\fscy112}}{safe_wt}{{\\r}}"
                    )
                else:
                    styled_parts.append(safe_wt)

            line_text = " ".join(styled_parts)
            events.append(
                f"Dialogue: 0,{format_ass_time(w_start)},{format_ass_time(end_t)},Default,,0,0,0,,{line_text}"
            )

    out_ass_path.parent.mkdir(parents=True, exist_ok=True)
    out_ass_path.write_text("\n".join(header_lines + events) + "\n", encoding="utf-8")
    return True
