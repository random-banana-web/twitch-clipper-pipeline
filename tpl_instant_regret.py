"""
3-Zone Vertical Video Compositor & Effects Filtergraph (tpl_instant_regret.py)
Exact 3-Zone Stack (1080x1920):
  1. Top (560px): Streamer facecam
  2. Middle (240px): Title bar (below the inset camera)
  3. Bottom (1120px): Gameplay with the webcam area cropped out (no duplicate facecam, no black bars)
Effects:
  - Echo / Foreshadow Repeat (x-y): plays normal first, then replays slowed + pitched down + hall echo + white flash
  - Facecam Focus Zoom (x-y): expands facecam across the full 1680px video area with progressive zoom-in
  - Black & White (x-y): high-contrast B&W filter
  - Smooth Slow-Mo (x-y): plays x-y at normal speed first, then replays x-y at 0.45x motion-interpolated slow-mo
  - Reaction / Cutaway Clip Insert at timestamp t
  - Background Music (none, all, or specific range auto-mapped to output clock)
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

import config

# ==========================================
# FIXED 3-ZONE LAYOUT CONSTANTS (560 + 240 + 1120 = 1920)
# ==========================================
CANVAS_W = 1080
CANVAS_H = 1920
CAM_PANEL_H = 560         # Top: Facecam
TITLE_BAR_H = 240         # Middle: White title banner (below facecam)
GAME_PANEL_H = 1120       # Bottom: Gameplay (facecam cropped out)
VIDEO_AREA_H = CAM_PANEL_H + GAME_PANEL_H  # 1680px combined video height

BASE_SPEED = 1.02         # Subtle base pacing boost
ECHO_SPEED = 0.85         # Echo repeat speed + pitch drop factor
SLOW_SPEED = 0.45         # Dramatic slow-mo speed (with frame interpolation)
SATURATION_BOOST = 1.08
CONTRAST_BOOST = 1.02

BGM_VOL_ALL = 0.14
BGM_VOL_RANGE = 0.25

FULLSCREEN_PRESETS = {"full"}


# ==========================================
# 1. TIMESTAMP, TRIM & AUDIO HELPERS
# ==========================================
def _parse_sec(raw: str) -> float:
    s = raw.strip()
    if ":" in s:
        parts = s.split(":")
        if len(parts) == 2:
            return float(parts[0]) * 60.0 + float(parts[1])
        if len(parts) == 3:
            return float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
    return float(s)


def parse_single_range(spec: str) -> tuple[float, float] | None:
    if not spec or not spec.strip():
        return None
    m = re.match(r"^([0-9:.]+)\s*[-–]\s*([0-9:.]+)$", spec.strip())
    if not m:
        raise ValueError(f"Invalid timestamp range '{spec}'. Use start-end like 10-14.")
    s, e = _parse_sec(m.group(1)), _parse_sec(m.group(2))
    if e <= s:
        raise ValueError(f"End time must be greater than start time in '{spec}'.")
    return (max(0.0, s), e)


def parse_multi_ranges(spec: str) -> list[tuple[float, float]]:
    if not spec or not spec.strip():
        return []
    out: list[tuple[float, float]] = []
    for chunk in spec.split(","):
        r = parse_single_range(chunk)
        if r is not None:
            out.append(r)
    return out


def build_atempo_chain(speed: float) -> str:
    """
    FFmpeg's atempo filter only accepts values in [0.5, 100.0].
    Chains multiple atempo stages safely whenever speed < 0.5 (e.g., 0.45 -> atempo=0.5,atempo=0.9000).
    """
    rem = max(0.05, float(speed))
    stages: list[str] = []
    while rem < 0.5:
        stages.append("atempo=0.5")
        rem /= 0.5
    while rem > 100.0:
        stages.append("atempo=100.0")
        rem /= 100.0
    stages.append(f"atempo={rem:.4f}")
    return ",".join(stages)


def get_duration(video_path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        text=True,
    ).strip()
    return float(out)


def has_audio_stream(video_path: Path) -> bool:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index",
            "-of",
            "csv=p=0",
            str(video_path),
        ],
        text=True,
    ).strip()
    return bool(out)


def pre_trim_clip(
    input_video: Path,
    keep_spec: str,
    cut_spec: str,
    out_mp4: Path,
) -> Path:
    keep_ranges = parse_multi_ranges(keep_spec)
    cut_ranges = parse_multi_ranges(cut_spec)
    if not keep_ranges and not cut_ranges:
        return input_video

    dur = get_duration(input_video)
    segments = sorted(keep_ranges, key=lambda r: r[0]) if keep_ranges else [(0.0, dur)]

    for cs, ce in cut_ranges:
        updated: list[tuple[float, float]] = []
        for ss, se in segments:
            if ce <= ss or cs >= se:
                updated.append((ss, se))
            else:
                if cs > ss:
                    updated.append((ss, cs))
                if ce < se:
                    updated.append((ce, se))
        segments = updated

    valid = [(round(s, 3), round(e, 3)) for s, e in segments if (e - s) > 0.05]
    if not valid:
        raise ValueError("Trimming left 0 seconds of video.")

    parts: list[str] = []
    labels: list[str] = []
    for i, (s, e) in enumerate(valid):
        parts.append(
            f"[0:v]trim={s:.3f}:{e:.3f},setpts=PTS-STARTPTS[v{i}];"
            f"[0:a]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS[a{i}]"
        )
        labels.append(f"[v{i}][a{i}]")

    fc = ";".join(parts) + f";{''.join(labels)}concat=n={len(valid)}:v=1:a=1[outv][outa]"
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", str(input_video),
            "-filter_complex", fc,
            "-map", "[outv]", "-map", "[outa]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
            str(out_mp4),
        ],
        check=True,
    )
    return out_mp4 if out_mp4.exists() else input_video


# ==========================================
# 2. WHITE MIDDLE TITLE BAR GENERATOR
# ==========================================
def build_white_meme_header(caption: str, out_png: Path) -> bool:
    """Renders the 1080x240 white title bar placed cleanly BELOW the facecam."""
    img = Image.new("RGB", (CANVAS_W, TITLE_BAR_H), (255, 255, 255))
    draw = ImageDraw.Draw(img)

    if caption and caption.strip():
        font_size = 54
        text_font = None
        for path in (
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ):
            if os.path.exists(path):
                text_font = ImageFont.truetype(path, font_size)
                break
        if text_font is None:
            text_font = ImageFont.load_default()

        emoji_font = None
        if os.path.exists("C:/Windows/Fonts/seguiemj.ttf"):
            emoji_font = ImageFont.truetype("C:/Windows/Fonts/seguiemj.ttf", font_size)

        def is_emoji(ch: str) -> bool:
            cp = ord(ch)
            return cp >= 0x1F000 or 0x2600 <= cp <= 0x27BF or cp in (0xFE0F, 0x200D)

        def split_runs(s: str) -> list[tuple[str, bool]]:
            if not s:
                return []
            runs: list[tuple[str, bool]] = []
            buf = [s[0]]
            cur = is_emoji(s[0])
            for ch in s[1:]:
                em = is_emoji(ch)
                if em == cur:
                    buf.append(ch)
                else:
                    runs.append(("".join(buf), cur))
                    buf = [ch]
                    cur = em
            runs.append(("".join(buf), cur))
            return runs

        def run_width(seg: str, em: bool) -> int:
            fnt = emoji_font if (em and emoji_font) else text_font
            bb = fnt.getbbox(seg)
            return max(1, bb[2] - bb[0])

        words = caption.strip().split()
        lines: list[str] = []
        cur_line = ""
        for w in words:
            cand = f"{cur_line} {w}".strip()
            cand_w = sum(run_width(seg, em) for seg, em in split_runs(cand))
            if cand_w <= 980 or not cur_line:
                cur_line = cand
            else:
                lines.append(cur_line)
                cur_line = w
        if cur_line:
            lines.append(cur_line)

        line_h = int(font_size * 1.24)
        total_h = len(lines) * line_h
        start_y = max(14, (TITLE_BAR_H - total_h) // 2)

        for idx, line in enumerate(lines):
            runs = split_runs(line)
            lw = sum(run_width(seg, em) for seg, em in runs)
            cx = (CANVAS_W - lw) // 2
            cy = start_y + idx * line_h
            for seg, em in runs:
                if em and emoji_font:
                    draw.text((cx, cy), seg, font=emoji_font, embedded_color=True)
                else:
                    draw.text((cx, cy), seg, font=text_font, fill=(15, 15, 15))
                cx += run_width(seg, em)

    img.save(out_png, "PNG")
    return out_png.exists()


def _gameplay_crop_filter(wf: float, hf: float, xf: float, yf: float) -> str:
    """
    Crops the webcam region completely out of the gameplay panel so the streamer's
    facecam does not appear twice on screen, then scales to fill 1080x1120 cleanly.
    """
    cam_center_x = xf + wf / 2.0
    if cam_center_x <= 0.5:
        # Inset camera is on the left side: keep everything to the right of it
        gx = min(0.45, max(0.0, xf + wf))
        gw = max(0.50, 1.0 - gx)
    else:
        # Webcam is on the right side: keep everything to the left of it
        gx = 0.0
        gw = max(0.50, min(0.95, xf))

    return (
        f"crop=iw*{gw:.4f}:ih:iw*{gx:.4f}:0,"
        f"scale={CANVAS_W}:{GAME_PANEL_H}:force_original_aspect_ratio=increase,"
        f"crop={CANVAS_W}:{GAME_PANEL_H},setsar=1"
    )


# ==========================================
# 3. GENERAL ATOMIC TIMELINE RENDERER
# ==========================================
def _clamp_span(
    span: tuple[float, float] | None, duration: float
) -> tuple[float, float] | None:
    if span is None:
        return None
    s = max(0.0, min(duration, span[0]))
    e = max(0.0, min(duration, span[1]))
    return (s, e) if (e - s) >= 0.10 else None


def _clamp_spans(
    spans: list[tuple[float, float]], duration: float
) -> list[tuple[float, float]]:
    cleaned: list[tuple[float, float]] = []
    for sp in spans:
        c = _clamp_span(sp, duration)
        if c is not None:
            cleaned.append(c)
    return cleaned


def _spans_overlap(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return max(a[0], b[0]) < min(a[1], b[1]) - 0.05


def _point_in_any(t: float, spans: list[tuple[float, float]]) -> bool:
    return any(s <= t <= e for s, e in spans)


def _merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda x: x[0])
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e + 0.05:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def render_instant_regret(
    input_video: Path,
    top_caption: str,
    cam_box: tuple[float, float, float, float] | None,
    out_mp4: Path,
    echo_span: tuple[float, float] | None = None,
    zoom_spans: list[tuple[float, float]] | None = None,
    bw_spans: list[tuple[float, float]] | None = None,
    slow_spans: list[tuple[float, float]] | None = None,
    reaction_inserts: list[tuple[float, Path]] | None = None,
    bgm_path: Path | None = None,
    bgm_mode: str = "none",  # "none", "all", or "range"
    bgm_spans: list[tuple[float, float]] | None = None,
):
    config.TEMP_DIR.mkdir(parents=True, exist_ok=True)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    ts = int(time.time() * 1000)
    header_png = config.TEMP_DIR / f"regret_hdr_{ts}.png"
    build_white_meme_header(top_caption, header_png)

    duration = get_duration(input_video)
    echo_span = _clamp_span(echo_span, duration)
    zoom_spans = _clamp_spans(zoom_spans or [], duration)
    bw_spans = _clamp_spans(bw_spans or [], duration)
    slow_spans = _clamp_spans(slow_spans or [], duration)
    bgm_spans = _clamp_spans(bgm_spans or [], duration)

    valid_inserts: list[tuple[float, Path, float, bool]] = []
    for ins_t, ins_path in sorted(reaction_inserts or [], key=lambda x: x[0]):
        if ins_path.exists():
            clamped_t = round(max(0.0, min(duration, ins_t)), 3)
            ins_dur = get_duration(ins_path)
            if ins_dur >= 0.10:
                valid_inserts.append((clamped_t, ins_path, ins_dur, has_audio_stream(ins_path)))

    # Zoom overlapping echo_span applies ONLY on the repeated echo replay
    echo_has_zoom = False
    standalone_zoom_spans: list[tuple[float, float]] = []
    for zsp in zoom_spans:
        if echo_span is not None and _spans_overlap(echo_span, zsp):
            echo_has_zoom = True
        else:
            standalone_zoom_spans.append(zsp)

    # Collect all timeline cut points across all active ranges and reaction inserts
    cut_points = {0.0, round(duration, 3)}
    all_ranges: list[tuple[float, float]] = [
        *standalone_zoom_spans,
        *bw_spans,
        *slow_spans,
        *bgm_spans,
    ]
    if echo_span is not None:
        all_ranges.append(echo_span)

    for s, e in all_ranges:
        cut_points.add(round(s, 3))
        cut_points.add(round(e, 3))

    for ins_t, _, _, _ in valid_inserts:
        cut_points.add(ins_t)

    sorted_pts = sorted(cut_points)

    # Build ordered list of atomic slices:
    # ("main", s, e, None) -> normal speed pass
    # ("slow_replay", s, e, None) -> plays right after a slow_span finishes at 0.45x smooth slow-mo
    # ("echo", s, e, None) -> plays right after echo_span finishes with pitch drop + echo + zoom
    # ("insert", 0.0, ins_dur, (ins_path, ins_has_audio))
    slices: list[tuple[str, float, float, tuple[Path, bool] | None]] = []

    for ins_t, ins_path, ins_dur, ins_aud in valid_inserts:
        if ins_t <= 0.02:
            slices.append(("insert", 0.0, ins_dur, (ins_path, ins_aud)))

    for i in range(len(sorted_pts) - 1):
        s, e = sorted_pts[i], sorted_pts[i + 1]
        if (e - s) < 0.04:
            continue
        slices.append(("main", s, e, None))

        # Immediately insert the smooth 0.45x slow-mo replay right after each slow_span ends
        for sl_s, sl_e in slow_spans:
            if abs(e - sl_e) < 0.02:
                slices.append(("slow_replay", sl_s, sl_e, None))

        # Immediately insert the slowed/pitched echo repeat right after echo_span ends
        if echo_span is not None and abs(e - echo_span[1]) < 0.02:
            slices.append(("echo", echo_span[0], echo_span[1], None))

        # Immediately insert any reaction cutaway clip placed at timestamp e
        for ins_t, ins_path, ins_dur, ins_aud in valid_inserts:
            if ins_t > 0.02 and abs(e - ins_t) < 0.02:
                slices.append(("insert", 0.0, ins_dur, (ins_path, ins_aud)))

    norm_cam = config.normalize_cam_box(cam_box)
    has_cam = norm_cam is not None

    main_slices = [sl for sl in slices if sl[0] in ("main", "slow_replay", "echo")]
    n_main = len(main_slices)
    n_total = len(slices)

    filter_parts: list[str] = []
    concat_labels: list[str] = []

    if has_cam:
        wf, hf, xf, yf = norm_cam
        game_crop = _gameplay_crop_filter(wf, hf, xf, yf)
        # Build 3-tier vertical layout:
        #   [cam_top_base] (1080x560) -> [1:v] White Title (1080x240) -> [game_bot_base] Gameplay w/o cam (1080x1120)
        # AND full-screen 1080x1920 Facecam stream [bigcam_i] for Focus Zoom / Echo Zoom beats
        filter_parts.append(
            f"[0:v]fps=60,split=3[src_cam_top][src_game_bot][src_cam_big];"
            f"[src_cam_top]crop=iw*{wf:.4f}:ih*{hf:.4f}:iw*{xf:.4f}:ih*{yf:.4f},"
            f"scale={CANVAS_W}:{CAM_PANEL_H}:force_original_aspect_ratio=increase,"
            f"crop={CANVAS_W}:{CAM_PANEL_H},setsar=1[cam_top_base];"
            f"[src_game_bot]{game_crop}[game_bot_base];"
            f"[cam_top_base][1:v][game_bot_base]vstack=inputs=3,split={n_main}"
            + "".join(f"[split_{i}]" for i in range(n_main))
        )
        filter_parts.append(
            f"[src_cam_big]crop=iw*{wf:.4f}:ih*{hf:.4f}:iw*{xf:.4f}:ih*{yf:.4f},"
            f"scale={CANVAS_W}:{CANVAS_H}:force_original_aspect_ratio=increase,"
            f"crop={CANVAS_W}:{CANVAS_H},setsar=1,split={n_main}"
            + "".join(f"[bigcam_{i}]" for i in range(n_main))
        )
    else:
        # Fullscreen streamer preset (no separate webcam box)
        filter_parts.append(
            f"[0:v]fps=60,scale={CANVAS_W}:{VIDEO_AREA_H}:force_original_aspect_ratio=increase,"
            f"crop={CANVAS_W}:{VIDEO_AREA_H},setsar=1[full_vid];"
            f"[1:v][full_vid]vstack=inputs=2,split={n_main}"
            + "".join(f"[split_{i}]" for i in range(n_main))
        )

    filter_parts.append(
        f"[0:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,asplit={n_main}"
        + "".join(f"[aud_{i}]" for i in range(n_main))
    )

    ffmpeg_inputs = ["-i", str(input_video), "-i", str(header_png)]
    insert_input_map: dict[Path, int] = {}
    next_in_idx = 2
    for _, ins_path, _, _ in valid_inserts:
        if ins_path not in insert_input_map:
            ffmpeg_inputs.extend(["-i", str(ins_path)])
            insert_input_map[ins_path] = next_in_idx
            next_in_idx += 1

    effect_out_windows: list[tuple[float, float]] = []
    mapped_bgm_out_windows: list[tuple[float, float]] = []
    out_cursor = 0.0
    main_idx = 0

    for out_idx, (kind, s, e, extra) in enumerate(slices):
        if kind == "insert":
            assert extra is not None
            ins_path, ins_has_audio = extra
            in_idx = insert_input_map[ins_path]
            seg_out_dur = e - s

            filter_parts.append(
                f"[{in_idx}:v]fps=60,scale={CANVAS_W}:{CANVAS_H}:force_original_aspect_ratio=increase,"
                f"crop={CANVAS_W}:{CANVAS_H},setsar=1,trim=0:{seg_out_dur:.3f},setpts=PTS-STARTPTS,"
                f"format=yuv420p[v_seg_{out_idx}]"
            )
            if ins_has_audio:
                filter_parts.append(
                    f"[{in_idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
                    f"atrim=0:{seg_out_dur:.3f},asetpts=PTS-STARTPTS[a_seg_{out_idx}]"
                )
            else:
                filter_parts.append(
                    f"anullsrc=r=44100:cl=stereo:d={seg_out_dur:.3f},"
                    f"aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a_seg_{out_idx}]"
                )

            concat_labels.append(f"[v_seg_{out_idx}][a_seg_{out_idx}]")
            out_cursor += seg_out_dur
            continue

        is_echo = kind == "echo"
        is_slow_replay = kind == "slow_replay"
        mid = (s + e) / 2.0
        in_standalone_zoom = (kind == "main") and _point_in_any(mid, standalone_zoom_spans)
        in_bw = _point_in_any(mid, bw_spans)
        in_bgm_src = _point_in_any(mid, bgm_spans)

        speed = ECHO_SPEED if is_echo else (SLOW_SPEED if is_slow_replay else BASE_SPEED)
        seg_out_dur = (e - s) / speed
        seg_out_span = (out_cursor, out_cursor + seg_out_dur)

        # Map user's BGM source timestamps onto the shifted output clock
        if in_bgm_src:
            if echo_span is not None and _spans_overlap(echo_span, (s, e)):
                if is_echo:
                    mapped_bgm_out_windows.append(seg_out_span)
            elif slow_spans and _point_in_any(mid, slow_spans):
                if is_slow_replay:
                    mapped_bgm_out_windows.append(seg_out_span)
            else:
                mapped_bgm_out_windows.append(seg_out_span)

        # --- VIDEO CHAIN FOR THIS SLICE ---
        if is_echo:
            use_big_cam = has_cam and (echo_has_zoom or not standalone_zoom_spans)
            src_lbl = f"[bigcam_{main_idx}]" if use_big_cam else f"[split_{main_idx}]"
            unused_lbl = f"[split_{main_idx}]" if use_big_cam else (f"[bigcam_{main_idx}]" if has_cam else None)
            effect_out_windows.append(seg_out_span)

            color_fx = (
                "hue=s=0,eq=contrast=1.28:brightness=-0.03"
                if in_bw
                else "eq=brightness=-0.04:contrast=1.14:saturation=1.08"
            )
            zoom_expr = (
                f"scale='trunc(iw*(1.0+0.32*min(1,t/{max(0.05, seg_out_dur):.3f}))/2)*2':"
                f"'trunc(ih*(1.0+0.32*min(1,t/{max(0.05, seg_out_dur):.3f}))/2)*2':eval=frame,"
                f"crop={CANVAS_W}:{CANVAS_H},"
                if (echo_has_zoom or not standalone_zoom_spans)
                else ""
            )
            v_chain = (
                f"{src_lbl}trim={s:.3f}:{e:.3f},setpts=(PTS-STARTPTS)/{ECHO_SPEED},"
                f"{color_fx},{zoom_expr}"
                f"fade=t=out:st={max(0.0, seg_out_dur - 0.16):.3f}:d=0.16:color=white,"
                f"format=yuv420p[v_seg_{out_idx}]"
            )
        elif in_standalone_zoom:
            # Standalone Facecam Focus Zoom: expands webcam to full 1080x1920 with progressive zoom
            src_lbl = f"[bigcam_{main_idx}]" if has_cam else f"[split_{main_idx}]"
            unused_lbl = f"[split_{main_idx}]" if has_cam else None
            effect_out_windows.append(seg_out_span)

            color_fx = (
                "hue=s=0,eq=contrast=1.28:brightness=-0.03"
                if in_bw
                else f"eq=saturation={SATURATION_BOOST}:contrast={CONTRAST_BOOST}"
            )
            v_chain = (
                f"{src_lbl}trim={s:.3f}:{e:.3f},setpts=(PTS-STARTPTS)/{speed},"
                f"{color_fx},"
                f"scale='trunc(iw*(1.0+0.28*min(1,t/{max(0.05, seg_out_dur):.3f}))/2)*2':"
                f"'trunc(ih*(1.0+0.28*min(1,t/{max(0.05, seg_out_dur):.3f}))/2)*2':eval=frame,"
                f"crop={CANVAS_W}:{CANVAS_H},"
                f"format=yuv420p[v_seg_{out_idx}]"
            )
        elif is_slow_replay:
            # Smooth 0.45x Slow-Mo Replay (runs AFTER the normal-speed pass)
            src_lbl = f"[split_{main_idx}]"
            unused_lbl = f"[bigcam_{main_idx}]" if has_cam else None
            effect_out_windows.append(seg_out_span)

            color_fx = (
                "hue=s=0,eq=contrast=1.28:brightness=-0.03"
                if in_bw
                else f"eq=saturation={SATURATION_BOOST}:contrast={CONTRAST_BOOST}"
            )
            v_chain = (
                f"{src_lbl}trim={s:.3f}:{e:.3f},setpts=(PTS-STARTPTS)/{SLOW_SPEED},"
                f"minterpolate=fps=60:mi_mode=blend,"
                f"{color_fx},format=yuv420p[v_seg_{out_idx}]"
            )
        else:
            # Normal-speed 3-zone stack (Facecam -> White Title -> Gameplay without cam)
            src_lbl = f"[split_{main_idx}]"
            unused_lbl = f"[bigcam_{main_idx}]" if has_cam else None
            apply_first_pass_bw = in_bw and not (
                (echo_span is not None and _spans_overlap(echo_span, (s, e)))
                or _point_in_any(mid, slow_spans)
            )
            color_fx = (
                "hue=s=0,eq=contrast=1.28:brightness=-0.03"
                if apply_first_pass_bw
                else f"eq=saturation={SATURATION_BOOST}:contrast={CONTRAST_BOOST}"
            )
            v_chain = (
                f"{src_lbl}trim={s:.3f}:{e:.3f},setpts=(PTS-STARTPTS)/{speed},"
                f"{color_fx},format=yuv420p[v_seg_{out_idx}]"
            )

        filter_parts.append(v_chain)
        if unused_lbl is not None:
            filter_parts.append(f"{unused_lbl}nullsink")

        # --- AUDIO CHAIN FOR THIS SLICE ---
        if is_echo:
            a_chain = (
                f"[aud_{main_idx}]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS,"
                f"asetrate=44100*{ECHO_SPEED},aresample=44100,"
                f"aecho=0.8:0.85:180|360:0.45|0.25,"
                f"aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a_seg_{out_idx}]"
            )
        else:
            tempo_chain = build_atempo_chain(speed)
            a_chain = (
                f"[aud_{main_idx}]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS,"
                f"{tempo_chain},"
                f"aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a_seg_{out_idx}]"
            )

        filter_parts.append(a_chain)
        concat_labels.append(f"[v_seg_{out_idx}][a_seg_{out_idx}]")
        out_cursor += seg_out_dur
        main_idx += 1

    total_out_dur = out_cursor

    # Concatenate all 1080x1920 video + audio segments
    filter_parts.append(
        f"{''.join(concat_labels)}concat=n={n_total}:v=1:a=1[outv][orig_aud]"
    )

    # --- BACKGROUND MUSIC MIXING ---
    use_bgm = bgm_path is not None and bgm_path.exists() and bgm_mode in ("all", "range")

    if use_bgm:
        bgm_in_idx = next_in_idx
        ffmpeg_inputs.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
        bgm_base = (
            f"[{bgm_in_idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
            f"atrim=0:{total_out_dur:.3f},asetpts=PTS-STARTPTS"
        )

        if bgm_mode == "all":
            bgm_chain = f"{bgm_base},volume={BGM_VOL_ALL}[bgm_ready]"
        else:
            active_windows = _merge_intervals(
                mapped_bgm_out_windows
                if mapped_bgm_out_windows
                else (effect_out_windows if effect_out_windows else [(0.0, total_out_dur)])
            )
            between_expr = "+".join(
                f"between(t,{max(0.0, ws):.3f},{min(total_out_dur, we):.3f})"
                for ws, we in active_windows
            )
            bgm_chain = (
                f"{bgm_base},"
                f"volume=enable='{between_expr}':volume={BGM_VOL_RANGE},"
                f"volume=enable='not({between_expr})':volume=0[bgm_ready]"
            )

        filter_parts.append(bgm_chain)
        filter_parts.append(
            "[orig_aud][bgm_ready]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[outa]"
        )
    else:
        filter_parts.append("[orig_aud]acopy[outa]")

    fc = ";".join(filter_parts)

    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        *ffmpeg_inputs,
        "-filter_complex",
        fc,
        "-map",
        "[outv]",
        "-map",
        "[outa]",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        str(out_mp4),
    ]

    try:
        print(f"[Instant Regret Template] Rendering -> {out_mp4.name}...")
        subprocess.run(cmd, check=True)
        print(f"🔥 DONE -> {out_mp4}")
    finally:
        header_png.unlink(missing_ok=True)


# ==========================================
# CLI ENTRYPOINT
# ==========================================
if __name__ == "__main__":
    raw_vid = input("1. Drag & drop raw video file: ").strip()
    clip_path = Path(raw_vid.lstrip("& ").strip("'\""))
    if not clip_path.exists():
        print(f"File not found: {clip_path}")
        raise SystemExit(1)

    preset = (
        input(
            f"2. Layout preset {list(config.CAM_PRESETS.keys())} or 'full' (default: top_left): "
        )
        .strip()
        .lower()
        or "top_left"
    )
    cam_box = (
        None
        if preset in FULLSCREEN_PRESETS
        else config.CAM_PRESETS.get(preset, config.CAM_PRESETS["top_left"])
    )

    caption = input("3. Middle title banner text (with emojis): ").strip()

    keep_in = input("4. Pre-trim KEEP timestamps (e.g. 0-22; Enter = full clip): ").strip()
    cut_in = input("5. Pre-trim CUT timestamps (e.g. 8-11; Enter = none): ").strip()

    ts_label = time.strftime("%Y%m%d_%H%M%S")
    trimmed_tmp = config.TEMP_DIR / f"regret_trim_{ts_label}.mp4"

    try:
        working_vid = pre_trim_clip(clip_path, keep_in, cut_in, trimmed_tmp)
        if working_vid != clip_path:
            print(f"[Pre-Trim] New clip duration: {get_duration(working_vid):.2f}s (use these timestamps below)")

        echo_in = input("6. Echo repeat timestamps x-y [plays normal first, then slowed/pitched replay] (Enter = skip): ").strip()
        zoom_in = input("7. Facecam focus zoom timestamps x-y [expands facecam, keeps voice] (Enter = skip): ").strip()
        bw_in = input("8. Black & White timestamps x-y (Enter = skip): ").strip()
        slow_in = input("9. Slow-mo timestamps x-y [plays normal first, then 0.45x smooth slow-mo replay] (Enter = skip): ").strip()

        inserts: list[tuple[float, Path]] = []
        while True:
            raw_ins = input("10. Cutaway clip to insert (drag & drop .mp4, Enter = skip/done): ").strip()
            if not raw_ins:
                break
            ins_path = Path(raw_ins.lstrip("& ").strip("'\""))
            if not ins_path.exists():
                print(f"    [Warning] Clip not found: {ins_path}")
                continue
            ins_time_in = input("    -> Insert at what timestamp in main clip (sec, e.g. 15): ").strip()
            if ins_time_in:
                inserts.append((_parse_sec(ins_time_in), ins_path))

        bgm_choice = (
            input("11. Background music mode [1=none, 2=all video, 3=specific range] (default: 1): ")
            .strip()
            .lower()
            or "1"
        )
        bgm_mode_map = {"1": "none", "none": "none", "2": "all", "all": "all", "3": "range", "range": "range"}
        bgm_mode = bgm_mode_map.get(bgm_choice, "none")

        bgm_file: Path | None = None
        bgm_range_in = ""
        if bgm_mode in ("all", "range"):
            raw_bgm = input("    -> Drag & drop BGM audio file (.mp3/.wav): ").strip()
            candidate_bgm = Path(raw_bgm.lstrip("& ").strip("'\""))
            if candidate_bgm.exists():
                bgm_file = candidate_bgm
            else:
                print(f"    [Warning] Audio file not found ({candidate_bgm}); continuing without BGM.")
                bgm_mode = "none"

            if bgm_mode == "range":
                bgm_range_in = input(
                    "    -> BGM active timestamps x-y (Enter = auto-snap to Echo/Slow/Zoom effect): "
                ).strip()

        out_path = config.OUTPUT_DIR / f"{clip_path.stem}_regret_{ts_label}.mp4"
        render_instant_regret(
            input_video=working_vid,
            top_caption=caption,
            cam_box=cam_box,
            out_mp4=out_path,
            echo_span=parse_single_range(echo_in),
            zoom_spans=parse_multi_ranges(zoom_in),
            bw_spans=parse_multi_ranges(bw_in),
            slow_spans=parse_multi_ranges(slow_in),
            reaction_inserts=inserts,
            bgm_path=bgm_file,
            bgm_mode=bgm_mode,
            bgm_spans=parse_multi_ranges(bgm_range_in),
        )
    finally:
        trimmed_tmp.unlink(missing_ok=True)