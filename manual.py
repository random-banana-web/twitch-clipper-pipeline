import functools
import os
import re
import subprocess
import time
from pathlib import Path

# ==========================================
# CONFIGURATION
# ==========================================
BANNER_BG_COLOR = (114, 198, 48, 245)     # Lime-green pill background
BANNER_TEXT_COLOR = (255, 255, 255, 255)  # White title text
BANNER_FONT_SIZE = 44

BASE_TEXT_COLOR = "&H00FFFFFF"
ACTIVE_WORD_COLOR = "&H0000FFFF"
WORDS_PER_CAPTION = 3

# Subtle anti-duplicate & visual polish defaults
SPEED_FACTOR = 1.02       # 1.02x pacing + audio/frame timing shift
SATURATION_BOOST = 1.08   # +8% color saturation
CONTRAST_BOOST = 1.02     # +2% contrast lift

OUTPUT_DIR = Path("clips")
TEMP_DIR = Path("stream_buffers")

# Spatial inset presets: (width_frac, height_frac, x_frac, y_frac)
CAM_PRESETS: dict[str, tuple[float, float, float, float]] = {
    "tl":     (0.30,   0.33,   0.00, 0.00),    # Top-Left
    "ml":     (0.30,   0.33,   0.00, 0.335),   # Middle-Left
    "bl":     (0.30,   0.33,   0.00, 0.67),    # Bottom-Left
    "tr":     (0.30,   0.33,   0.70, 0.00),    # Top-Right
    "mr":     (0.30,   0.33,   0.70, 0.335),   # Middle-Right
    "br":     (0.30,   0.33,   0.70, 0.67),    # Bottom-Right
}


def _parse_cam_choice(choice: str) -> tuple[float, float, float, float] | None:
    key = choice.strip().lower()
    if key in CAM_PRESETS:
        return CAM_PRESETS[key]
    parts = [p.strip() for p in key.split(",")]
    if len(parts) == 4:
        try:
            x, y, w, h = (float(p) / 100.0 for p in parts)
            if (
                0.0 <= x < 1.0
                and 0.0 <= y < 1.0
                and 0.05 <= w <= 1.0
                and 0.05 <= h <= 1.0
            ):
                return (min(w, 1.0 - x), min(h, 1.0 - y), x, y)
        except ValueError:
            pass
    return None


def _parse_game_focus(focus: str) -> tuple[str, float]:
    """Returns ('fit'|'stretch'|'crop', pan_x_0_to_1)."""
    key = focus.strip().lower().rstrip("%")
    if key in ("fit", "wide"):
        return ("fit", 0.5)
    if key in ("stretch", "s"):
        return ("stretch", 0.5)
    if key in ("", "fill", "zoom", "center", "c", "mid", "middle"):
        return ("crop", 0.5)
    if key in ("right", "r"):
        return ("crop", 1.0)
    if key in ("left", "l"):
        return ("crop", 0.0)
    try:
        pct = float(key)
        return ("crop", max(0.0, min(1.0, pct / 100.0)))
    except ValueError:
        return ("crop", 0.5)


# ==========================================
# TIMESTAMP PARSING & TRIMMING (FFMPEG)
# ==========================================
def _parse_timestamp_sec(raw: str) -> float:
    s = raw.strip()
    if ":" in s:
        parts = s.split(":")
        if len(parts) == 2:
            return float(parts[0]) * 60.0 + float(parts[1])
        if len(parts) == 3:
            return (
                float(parts[0]) * 3600.0
                + float(parts[1]) * 60.0
                + float(parts[2])
            )
    return float(s)


def parse_ranges(spec: str) -> list[tuple[float, float]]:
    if not spec or not spec.strip():
        return []
    ranges: list[tuple[float, float]] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        m = re.match(r"^([0-9:.]+)\s*[-–]\s*([0-9:.]+)$", chunk)
        if not m:
            raise ValueError(
                f"Invalid range '{chunk}'. Use start-end like 14-16."
            )
        start_s = _parse_timestamp_sec(m.group(1))
        end_s = _parse_timestamp_sec(m.group(2))
        if end_s <= start_s:
            raise ValueError(
                f"End time must be greater than start time in '{chunk}'."
            )
        ranges.append((max(0.0, start_s), end_s))
    return ranges


def _get_media_duration(video_path: Path) -> float | None:
    try:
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
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return float(out)
    except Exception:
        return None


def _has_audio_stream(video_path: Path) -> bool:
    try:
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
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return bool(out)
    except Exception:
        return False


def compute_keep_segments(
    video_path: Path,
    keep_spec: str = "",
    cut_spec: str = "",
) -> list[tuple[float, float]] | None:
    keep_ranges = parse_ranges(keep_spec)
    cut_ranges = parse_ranges(cut_spec)

    if not keep_ranges and not cut_ranges:
        return None

    duration = _get_media_duration(video_path)
    if keep_ranges:
        # Preserve exact segment order specified by user
        segments = list(keep_ranges)
    else:
        end_bound = duration if duration is not None else 999999.0
        segments = [(0.0, end_bound)]

    for cut_start, cut_end in cut_ranges:
        updated: list[tuple[float, float]] = []
        for seg_start, seg_end in segments:
            if cut_end <= seg_start or cut_start >= seg_end:
                updated.append((seg_start, seg_end))
            else:
                if cut_start > seg_start:
                    updated.append((seg_start, cut_start))
                if cut_end < seg_end:
                    updated.append((cut_end, seg_end))
        segments = updated

    valid = [
        (round(s, 3), round(e, 3))
        for s, e in segments
        if (e - s) > 0.05
    ]
    if not valid:
        raise ValueError(
            "Resulting video duration would be 0s; check your timestamps."
        )
    return valid


def trim_video_segments(
    input_video: Path,
    segments: list[tuple[float, float]],
    out_video: Path,
) -> bool:
    if len(segments) == 1:
        s, e = segments[0]
        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-ss",
            f"{s:.3f}",
            "-to",
            f"{e:.3f}",
            "-i",
            str(input_video),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            str(out_video),
        ]
        subprocess.run(cmd, check=True)
        return out_video.exists()

    parts: list[str] = []
    concat_inputs: list[str] = []
    for idx, (s, e) in enumerate(segments):
        parts.append(
            f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[v{idx}];"
            f"[0:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS[a{idx}]"
        )
        concat_inputs.append(f"[v{idx}][a{idx}]")

    fc = (
        ";".join(parts)
        + f";{''.join(concat_inputs)}concat=n={len(segments)}:v=1:a=1[outv][outa]"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-i",
        str(input_video),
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
        "18",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        str(out_video),
    ]
    subprocess.run(cmd, check=True)
    return out_video.exists()


# ==========================================
# AUTOMATIC FACECAM DETECTOR (FRONTAL + PROFILE)
# ==========================================
def _find_cascade_xml(cv2_mod, filename: str) -> str | None:
    if hasattr(cv2_mod, "data") and hasattr(cv2_mod.data, "haarcascades"):
        candidate = Path(cv2_mod.data.haarcascades) / filename
        if candidate.exists():
            return str(candidate)

    cv2_dir = Path(cv2_mod.__file__).resolve().parent
    for fallback in (
        cv2_dir / "data" / filename,
        cv2_dir.parent
        / "share"
        / "opencv4"
        / "haarcascades"
        / filename,
    ):
        if fallback.exists():
            return str(fallback)
    return None


def _load_cascade(cv2_mod, xml_path: str | None):
    if not xml_path:
        return None
    if hasattr(cv2_mod, "CascadeClassifier"):
        clf = cv2_mod.CascadeClassifier(xml_path)
    elif hasattr(cv2_mod, "xobjdetect") and hasattr(
        cv2_mod.xobjdetect, "CascadeClassifier"
    ):
        clf = cv2_mod.xobjdetect.CascadeClassifier(xml_path)
    else:
        return None
    return clf if not clf.empty() else None


def detect_facecam_box(
    video_path: Path,
) -> tuple[float, float, float, float] | None:
    try:
        import cv2
    except ImportError:
        print("[Auto-Cam] OpenCV not installed.")
        return None

    frontal_clf = _load_cascade(
        cv2, _find_cascade_xml(cv2, "haarcascade_frontalface_default.xml")
    )
    profile_clf = _load_cascade(
        cv2, _find_cascade_xml(cv2, "haarcascade_profileface.xml")
    )

    if frontal_clf is None and profile_clf is None:
        print("[Auto-Cam] No Haar cascade XMLs found.")
        return None

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return None

    orig_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    orig_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

    if orig_w <= 0 or orig_h <= 0:
        cap.release()
        return None

    num_samples = 24
    sample_indices = (
        [
            int(total_frames * (0.05 + 0.90 * i / (num_samples - 1)))
            for i in range(num_samples)
        ]
        if total_frames > num_samples
        else list(range(max(1, total_frames)))
    )

    detections: list[tuple[float, float, float, float]] = []
    target_w = 960
    scale = target_w / orig_w
    target_h = max(1, int(orig_h * scale))

    for idx in sample_indices:
        if total_frames > num_samples:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        ok, frame = cap.read()
        if not ok or frame is None:
            continue

        small = cv2.resize(frame, (target_w, target_h))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.equalizeHist(gray)

        frame_boxes: list[tuple[int, int, int, int]] = []

        if frontal_clf is not None:
            faces = frontal_clf.detectMultiScale(
                gray,
                scaleFactor=1.12,
                minNeighbors=3,
                minSize=(20, 20),
            )
            frame_boxes.extend(tuple(map(int, f)) for f in faces)

        if not frame_boxes and profile_clf is not None:
            prof_l = profile_clf.detectMultiScale(
                gray,
                scaleFactor=1.12,
                minNeighbors=3,
                minSize=(20, 20),
            )
            frame_boxes.extend(tuple(map(int, f)) for f in prof_l)

            if not frame_boxes:
                flipped = cv2.flip(gray, 1)
                prof_r = profile_clf.detectMultiScale(
                    flipped,
                    scaleFactor=1.12,
                    minNeighbors=3,
                    minSize=(20, 20),
                )
                for fx, fy, fw, fh in prof_r:
                    orig_fx = target_w - (int(fx) + int(fw))
                    frame_boxes.append((orig_fx, int(fy), int(fw), int(fh)))

        for fx, fy, fw, fh in frame_boxes:
            detections.append(
                (fx / target_w, fy / target_h, fw / target_w, fh / target_h)
            )

    cap.release()

    if not detections:
        return None

    # Prefer outer-third webcam zones over center gameplay character faces
    edge_detections = [
        d for d in detections
        if (d[0] + d[2] / 2) <= 0.33 or (d[0] + d[2] / 2) >= 0.67
    ]
    pool = edge_detections if edge_detections else detections

    clusters: list[list[tuple[float, float, float, float]]] = []
    for det in pool:
        cx, cy = det[0] + det[2] / 2, det[1] + det[3] / 2
        placed = False
        for cluster in clusters:
            ref = cluster[0]
            rcx, rcy = ref[0] + ref[2] / 2, ref[1] + ref[3] / 2
            if abs(cx - rcx) < 0.10 and abs(cy - rcy) < 0.12:
                cluster.append(det)
                placed = True
                break
        if not placed:
            clusters.append([det])

    best_cluster = max(clusters, key=len)

    mid = len(best_cluster) // 2
    fx = sorted(d[0] for d in best_cluster)[mid]
    fy = sorted(d[1] for d in best_cluster)[mid]
    fw = sorted(d[2] for d in best_cluster)[mid]
    fh = sorted(d[3] for d in best_cluster)[mid]

    target_aspect = 1080.0 / 672.0
    video_aspect = orig_w / orig_h
    box_w = min(0.45, max(fw * 2.45, fh * (target_aspect / video_aspect) * 2.6))
    box_h = min(0.55, box_w * (video_aspect / target_aspect))

    cx = fx + fw * 0.50
    cy = fy + fh * 0.58
    xf = cx - box_w / 2
    yf = cy - box_h / 2

    if xf < 0.04:
        xf = 0.0
    elif xf + box_w > 0.96:
        xf = 1.0 - box_w

    if yf < 0.04:
        yf = 0.0
    elif yf + box_h > 0.96:
        yf = 1.0 - box_h

    xf = max(0.0, min(1.0 - box_w, xf))
    yf = max(0.0, min(1.0 - box_h, yf))

    print(
        f"[Auto-Cam] Locked ({len(best_cluster)} hits: "
        f"x={xf:.0%}, y={yf:.0%}, w={box_w:.0%}, h={box_h:.0%})"
    )
    return (box_w, box_h, xf, yf)


# ==========================================
# EMOJI-CAPABLE GREEN PILL TITLE BANNER
# ==========================================
def _is_emoji_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        cp >= 0x1F000
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or cp in (0xFE0F, 0x200D, 0x20E3)
    )


def _split_emoji_runs(text: str) -> list[tuple[str, bool]]:
    if not text:
        return []
    runs: list[tuple[str, bool]] = []
    cur_chars = [text[0]]
    cur_is_emoji = _is_emoji_char(text[0])
    for ch in text[1:]:
        is_em = _is_emoji_char(ch)
        if is_em == cur_is_emoji:
            cur_chars.append(ch)
        else:
            runs.append(("".join(cur_chars), cur_is_emoji))
            cur_chars = [ch]
            cur_is_emoji = is_em
    runs.append(("".join(cur_chars), cur_is_emoji))
    return runs


def generate_title_banner(text: str, out_path: Path) -> bool:
    if not text or not text.strip():
        return False
    from PIL import Image, ImageDraw, ImageFont

    text_font = None
    for fpath in (
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ):
        if os.path.exists(fpath):
            text_font = ImageFont.truetype(fpath, BANNER_FONT_SIZE)
            break
    if text_font is None:
        text_font = ImageFont.load_default()

    emoji_font = None
    if os.path.exists("C:/Windows/Fonts/seguiemj.ttf"):
        emoji_font = ImageFont.truetype(
            "C:/Windows/Fonts/seguiemj.ttf", BANNER_FONT_SIZE
        )

    def measure_run(seg: str, is_em: bool) -> tuple[int, int, int]:
        fnt = emoji_font if (is_em and emoji_font is not None) else text_font
        bbox = fnt.getbbox(seg)
        w = max(1, bbox[2] - bbox[0])
        return w, bbox[1], bbox[3]

    max_line_w = 880
    words = text.strip().split(" ")
    lines: list[str] = []
    cur_line = ""
    for word in words:
        candidate = f"{cur_line} {word}".strip()
        cand_w = sum(
            measure_run(s, e)[0] for s, e in _split_emoji_runs(candidate)
        )
        if cand_w <= max_line_w or not cur_line:
            cur_line = candidate
        else:
            lines.append(cur_line)
            cur_line = word
    if cur_line:
        lines.append(cur_line)

    pad_x = 28
    pad_y = 14
    line_height = int(BANNER_FONT_SIZE * 1.32)
    line_runs = [_split_emoji_runs(line) for line in lines]
    line_widths = [
        sum(measure_run(s, e)[0] for s, e in runs) for runs in line_runs
    ]

    pill_w = min(980, max(line_widths) + pad_x * 2)
    pill_h = len(lines) * line_height + pad_y * 2

    img = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [0, 0, pill_w - 1, pill_h - 1], radius=14, fill=BANNER_BG_COLOR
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
                draw.text(
                    (cur_x, draw_y), seg, font=emoji_font, embedded_color=True
                )
            else:
                draw.text(
                    (cur_x + 1, draw_y + 2),
                    seg,
                    font=text_font,
                    fill=(0, 0, 0, 140),
                )
                draw.text(
                    (cur_x, draw_y),
                    seg,
                    font=text_font,
                    fill=BANNER_TEXT_COLOR,
                )
            cur_x += w

    img.save(out_path, "PNG")
    return True


# ==========================================
# OPTIONAL WHISPER SUBTITLES
# ==========================================
def _format_ass_time(seconds: float) -> str:
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    centis = int(round((seconds - int(seconds)) * 100))
    if centis >= 100:
        secs += 1
        centis = 0
    return f"{hrs}:{mins:02d}:{secs:02d}.{centis:02d}"


def _compat_av_open(orig_open, *args, **kwargs):
    try:
        return orig_open(*args, **kwargs)
    except TypeError as e:
        if "metadata_errors" in str(e):
            kwargs.pop("metadata_errors", None)
            return orig_open(*args, **kwargs)
        raise


def generate_colored_ass(
    video_path: Path, ass_path: Path, speed_factor: float = 1.0
) -> bool:
    import av

    av.open = functools.partial(_compat_av_open, av.open)

    from faster_whisper import WhisperModel

    print("[Captions] Transcribing audio on CPU...")
    model = WhisperModel("small.en", device="cpu", compute_type="int8")
    segments, _ = model.transcribe(
        str(video_path),
        word_timestamps=True,
        vad_filter=True,
        initial_prompt=(
            "Live stream commentary and dialogue."
        ),
    )

    inv_speed = 1.0 / speed_factor if speed_factor > 0 else 1.0
    words: list[tuple[str, float, float]] = []
    for seg in segments:
        if seg.words:
            for w in seg.words:
                clean = w.word.strip()
                if clean:
                    words.append(
                        (clean.upper(), w.start * inv_speed, w.end * inv_speed)
                    )

    if not words:
        return False

    style_format = (
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding"
    )
    style_def = (
        f"Style: Default,Arial Black,74,{BASE_TEXT_COLOR},"
        "&H000000FF,&H00000000,&H90000000,-1,0,0,0,"
        "100,100,1,0,1,5,3,2,60,60,560,1"
    )
    event_format = (
        "Format: Layer, Start, End, Style, Name, "
        "MarginL, MarginR, MarginV, Effect, Text"
    )

    header_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "WrapStyle: 2",
        "",
        "[V4+ Styles]",
        style_format,
        style_def,
        "",
        "[Events]",
        event_format,
    ]

    events = []
    for i in range(0, len(words), WORDS_PER_CAPTION):
        chunk = words[i : i + WORDS_PER_CAPTION]
        for active_idx, (_, w_start, w_end) in enumerate(chunk):
            if active_idx + 1 < len(chunk):
                next_start = chunk[active_idx + 1][1]
                end_t = next_start if (next_start - w_end) < 0.40 else w_end
            elif i + WORDS_PER_CAPTION < len(words):
                next_start = words[i + WORDS_PER_CAPTION][1]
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
                        f"{{\\c{ACTIVE_WORD_COLOR}&\\fscx112\\fscy112}}"
                        f"{safe_wt}{{\\r}}"
                    )
                else:
                    styled_parts.append(safe_wt)

            line_text = " ".join(styled_parts)
            events.append(
                f"Dialogue: 0,{_format_ass_time(w_start)},"
                f"{_format_ass_time(end_t)},Default,,0,0,0,,{line_text}"
            )

    ass_path.write_text("\n".join(header_lines + events) + "\n", encoding="utf-8")
    return True


# ==========================================
# VERTICAL RENDERER FOR LOCAL CLIPS
# ==========================================
def render_local_clip(
    input_video: Path,
    title_text: str,
    add_subs: bool = False,
    keep_spec: str = "",
    cut_spec: str = "",
    cam_preset: str = "auto",
    game_focus: str = "center",
):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)

    ts_label = time.strftime("%Y%m%d_%H%M%S")
    trimmed_mp4 = TEMP_DIR / f"edit_{ts_label}_trimmed.mp4"
    banner_png = TEMP_DIR / f"edit_{ts_label}_banner.png"
    ass_file = TEMP_DIR / f"edit_{ts_label}.ass"
    final_mp4 = OUTPUT_DIR / f"{input_video.stem}_vertical_{ts_label}.mp4"

    source_video = input_video
    try:
        keep_segs = compute_keep_segments(
            input_video, keep_spec=keep_spec, cut_spec=cut_spec
        )
        if keep_segs:
            print(f"[Trim] Keeping segments: {keep_segs}")
            if trim_video_segments(input_video, keep_segs, trimmed_mp4):
                source_video = trimmed_mp4

        preset_key = cam_preset.strip().lower()
        manual_box = _parse_cam_choice(preset_key)
        if manual_box is not None:
            cam_box = manual_box
            print(f"[Cam] Using preset '{preset_key}'.")
        elif preset_key == "full":
            cam_box = None
        else:
            cam_box = detect_facecam_box(source_video)
            if cam_box is None:
                fallback_in = input(
                    "[Auto-Cam] Couldn't lock facecam. Enter "
                    "[tl/ml/bl/tr/mr/br], x,y,w,h%, "
                    "or Enter for full-screen: "
                ).strip().lower()
                cam_box = _parse_cam_choice(fallback_in)
                if cam_box is not None:
                    print(f"[Cam] Using preset '{fallback_in}'.")
                else:
                    print("[Cam] Using full-screen layout.")

        has_banner = (
            generate_title_banner(title_text, banner_png)
            if title_text.strip()
            else False
        )
        has_subs = (
            generate_colored_ass(
                source_video, ass_file, speed_factor=SPEED_FACTOR
            )
            if add_subs
            else False
        )

        focus_mode, pan_x = _parse_game_focus(game_focus)

        if cam_box:
            wf, hf, xf, yf = cam_box
            cam_filter = (
                f"[0:v]crop=iw*{wf:.4f}:ih*{hf:.4f}:iw*{xf:.4f}:ih*{yf:.4f},"
                "scale=1080:672:force_original_aspect_ratio=increase,"
                "crop=1080:672:0:trunc((ih-672)*0.25),setsar=1[cam];"
            )
            if xf + wf <= 0.55:
                gx = min(0.45, xf + wf + 0.004)
                gw = 1.0 - gx
            else:
                gx = 0.0
                gw = max(0.55, xf - 0.004)

            if focus_mode == "fit":
                game_filter = (
                    f"[0:v]crop=iw*{gw:.4f}:ih:iw*{gx:.4f}:0,split[gsrc_bg][gsrc_fg];"
                    "[gsrc_bg]scale=1080:1248:force_original_aspect_ratio=increase,"
                    "crop=1080:1248,boxblur=25:5[gbg];"
                    "[gsrc_fg]scale=1080:-2[gfg];"
                    "[gbg][gfg]overlay=(W-w)/2:(H-h)/2,setsar=1[game];"
                )
            elif focus_mode == "stretch":
                game_filter = (
                    f"[0:v]crop=iw*{gw:.4f}:ih:iw*{gx:.4f}:0,"
                    "scale=1080:1248,setsar=1[game];"
                )
            else:
                game_filter = (
                    f"[0:v]crop=ih*1080/1248:ih:(iw-ow)*{pan_x:.4f}:0,"
                    "scale=1080:1248,setsar=1[game];"
                )
            vf = f"{cam_filter}{game_filter}[cam][game]vstack=inputs=2[base]"
            banner_y = 695
        else:
            if focus_mode == "fit":
                vf = (
                    "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
                    "crop=1080:1920,boxblur=25:5[bg];"
                    "[0:v]scale=1080:-2[fg];"
                    "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[base]"
                )
                banner_y = 540
            elif focus_mode == "stretch":
                vf = "[0:v]scale=1080:1920,setsar=1[base]"
                banner_y = 220
            else:
                # Full-screen 1080x1920 zoom-crop with no blur and no distortion
                vf = (
                    f"[0:v]crop=ih*1080/1920:ih:(iw-ow)*{pan_x:.4f}:0,"
                    "scale=1080:1920,setsar=1[base]"
                )
                banner_y = 220

        ffmpeg_inputs = ["-i", str(source_video)]
        if has_banner:
            ffmpeg_inputs.extend(["-i", str(banner_png)])
            vf += f";[base][1:v]overlay=(W-w)/2:{banner_y}[titled]"
            last_label = "[titled]"
        else:
            last_label = "[base]"

        # Apply subtle color boost + 1.02x pacing before burning synced captions
        vf += (
            f";{last_label}eq=saturation={SATURATION_BOOST:.3f}"
            f":contrast={CONTRAST_BOOST:.3f},"
            f"setpts=PTS/{SPEED_FACTOR:.4f}[paced]"
        )

        if has_subs:
            rel_ass = os.path.relpath(ass_file).replace("\\", "/")
            vf += f";[paced]ass='{rel_ass}'[outv]"
        else:
            vf += ";[paced]copy[outv]"

        has_audio = _has_audio_stream(source_video)
        map_args = ["-map", "[outv]"]
        if has_audio:
            if SPEED_FACTOR != 1.0:
                vf += f";[0:a]atempo={SPEED_FACTOR:.4f}[outa]"
                map_args.extend(["-map", "[outa]"])
            else:
                map_args.extend(["-map", "0:a"])

        print(
            f"[Render] Building 1080x1920 vertical video "
            f"({SPEED_FACTOR:.2f}x speed, {SATURATION_BOOST:.2f}x sat)..."
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                *ffmpeg_inputs,
                "-filter_complex",
                vf,
                *map_args,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                str(final_mp4),
            ],
            check=True,
        )
        print(f"🔥 DONE -> {final_mp4}")

    finally:
        for tmp in (trimmed_mp4, banner_png, ass_file):
            tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    raw_path = input("1. Drag & drop your video file here: ").strip()
    clean_path = Path(raw_path.lstrip("& ").strip("'\""))
    if not clean_path.exists():
        print(f"File not found: {clean_path}")
        raise SystemExit(1)

    keep_in = input(
        "2. Keep only timestamps (e.g. 0-14 or 0-12,16-20; Enter = full): "
    ).strip()
    cut_in = input(
        "3. Cut out timestamps (e.g. 14-16; Enter = none): "
    ).strip()
    title = input(
        "4. Enter title banner with emojis (or press Enter for none): "
    ).strip()
    subs_ans = input(
        "5. Generate Whisper subtitles? [y/n] (default: n): "
    ).strip().lower()
    cam_in = (
        input(
            "6. Facecam position [auto/tl/ml/bl/tr/mr/br/full]: "
        )
        .strip()
        .lower()
        or "auto"
    )
    focus_in = (
        input(
            "7. Main content horizontal position [center/right/left/fit/stretch or 0-100%] (default: center): "
        )
        .strip()
        .lower()
        or "center"
    )

    render_local_clip(
        clean_path,
        title,
        add_subs=(subs_ans == "y"),
        keep_spec=keep_in,
        cut_spec=cut_in,
        cam_preset=cam_in,
        game_focus=focus_in,
    )