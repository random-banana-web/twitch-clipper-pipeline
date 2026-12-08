"""
Offline Single-Clip Interactive Editor
Ported from clip_editor.py with keep/cut timestamp trimming,
facecam detection/preset selection, title banner generation, and Stage 2 captions.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import config
import storage
import render
import facecam_calibrate

def parse_timestamp_sec(raw: str) -> float:
    s = raw.strip()
    if ":" in s:
        parts = s.split(":")
        if len(parts) == 2:
            return float(parts[0]) * 60.0 + float(parts[1])
        if len(parts) == 3:
            return float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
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
            raise ValueError(f"Invalid range '{chunk}'. Use format start-end like 14-16 or 0:10-0:25.")
        start_s = parse_timestamp_sec(m.group(1))
        end_s = parse_timestamp_sec(m.group(2))
        if end_s <= start_s:
            raise ValueError(f"End time must be greater than start time in '{chunk}'.")
        ranges.append((max(0.0, start_s), end_s))
    return ranges

def get_media_duration(video_path: Path) -> float | None:
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return float(out)
    except Exception:
        return None

def compute_keep_segments(
    video_path: Path,
    keep_spec: str = "",
    cut_spec: str = "",
) -> list[tuple[float, float]] | None:
    keep_ranges = parse_ranges(keep_spec)
    cut_ranges = parse_ranges(cut_spec)

    if not keep_ranges and not cut_ranges:
        return None

    duration = get_media_duration(video_path)
    if keep_ranges:
        segments = sorted(keep_ranges, key=lambda r: r[0])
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
        raise ValueError("Resulting video duration would be 0s; check your timestamps.")
    return valid

def trim_video_segments(
    input_video: Path,
    segments: list[tuple[float, float]],
    out_video: Path,
) -> bool:
    if len(segments) == 1:
        s, e = segments[0]
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-ss", f"{s:.3f}", "-to", f"{e:.3f}",
            "-i", str(input_video),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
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

    fc = ";".join(parts) + f";{''.join(concat_inputs)}concat=n={len(segments)}:v=1:a=1[outv][outa]"
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(input_video),
        "-filter_complex", fc,
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        str(out_video),
    ]
    subprocess.run(cmd, check=True)
    return out_video.exists()

def edit_clip(
    input_video: Path,
    title_text: str = "",
    add_subs: bool = True,
    keep_spec: str = "",
    cut_spec: str = "",
    hook_spec: str = "",
    cam_preset: str = "auto",
):
    ts_label = time.strftime("%Y%m%d_%H%M%S")
    trimmed_mp4 = config.TEMP_DIR / f"edit_{ts_label}_trimmed.mp4"
    stage1_mp4 = config.TEMP_DIR / f"edit_{ts_label}_stage1.mp4"
    final_mp4 = config.OUTPUT_DIR / f"{input_video.stem}_vertical_{ts_label}.mp4"

    source_video = input_video
    try:
        # Step 1: Hook + Timestamp trimming
        hook_segs = parse_ranges(hook_spec)
        keep_segs = compute_keep_segments(input_video, keep_spec=keep_spec, cut_spec=cut_spec)
        if hook_segs:
            if keep_segs is None:
                dur = get_media_duration(input_video)
                keep_segs = [(0.0, dur if dur is not None else 999999.0)]
            all_segs = hook_segs + keep_segs
            print(f"[Hook + Trim] Prepending hook {hook_segs} -> main {keep_segs}")
            if trim_video_segments(input_video, all_segs, trimmed_mp4):
                source_video = trimmed_mp4
        elif keep_segs:
            print(f"[Trim] Keeping segments: {keep_segs}")
            if trim_video_segments(input_video, keep_segs, trimmed_mp4):
                source_video = trimmed_mp4

        # Step 2: Facecam resolution
        preset_key = cam_preset.strip().lower()
        if preset_key in config.CAM_PRESETS:
            cam_box = config.CAM_PRESETS[preset_key]
            print(f"[Cam] Using preset '{preset_key}'.")
        elif preset_key == "full":
            cam_box = None
            print("[Cam] Using blurred full-screen layout.")
        elif "," in preset_key:
            cam_box = facecam_calibrate.parse_preset_or_custom(preset_key)
        else:
            # Auto-detection
            cam_box = facecam_calibrate.detect_facecam_box(source_video, interactive_fallback=True)

        # Step 3: Stage 1 Vertical Render (Free)
        s1_ok = render.build_stage1_vertical(
            source_video,
            stage1_mp4,
            cam_box=cam_box,
            title_text=title_text,
        )
        if not s1_ok:
            print("[Edit Error] Stage 1 render failed.")
            return

        # Step 4: Stage 2 Subtitle Burn-In
        if add_subs:
            render.build_stage2_captioned(stage1_mp4, final_mp4)
        else:
            import shutil
            shutil.copy2(str(stage1_mp4), str(final_mp4))
            print(f"🔥 DONE -> {final_mp4}")

    finally:
        storage.cleanup_files(trimmed_mp4, stage1_mp4)

def interactive_mode():
    raw_path = input("1. Drag & drop your video file here: ").strip()
    clean_path = Path(raw_path.lstrip("& ").strip("'\""))
    if not clean_path.exists():
        print(f"File not found: {clean_path}")
        return

    keep_in = input("2. Keep only timestamps (e.g. 0-14 or 0-12,16-20; Enter = full): ").strip()
    cut_in = input("3. Cut out timestamps (e.g. 14-16; Enter = none): ").strip()
    hook_in = input("4. Hook/flash-forward timestamps at start (e.g. 18-20; Enter = none): ").strip()
    title = input("5. Enter title banner with emojis (or Enter for none): ").strip()
    subs_ans = input("6. Generate captions? [y/n] (default: y): ").strip().lower() or "y"
    cam_in = input("7. Facecam position [top_left/mid_left/top_right/auto/full]: ").strip().lower() or "auto"

    edit_clip(
        clean_path,
        title_text=title,
        add_subs=(subs_ans == "y"),
        keep_spec=keep_in,
        cut_spec=cut_in,
        hook_spec=hook_in,
        cam_preset=cam_in,
    )

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Offline Single-Clip Video Editor")
    parser.add_argument("video", nargs="?", type=str, help="Path to video file")
    parser.add_argument("--keep", type=str, default="", help="Keep timestamps (e.g. 0-14,20-30)")
    parser.add_argument("--cut", type=str, default="", help="Cut timestamps (e.g. 14-20)")
    parser.add_argument("--hook", type=str, default="", help="Hook/flash-forward timestamps at start (e.g. 18-20)")
    parser.add_argument("--title", type=str, default="", help="Title banner text")
    parser.add_argument("--no-subs", action="store_true", help="Skip subtitle generation")
    parser.add_argument("--cam", type=str, default="auto", help="Facecam preset or 'auto' or 'full'")
    args = parser.parse_args()

    if not args.video:
        interactive_mode()
    else:
        vpath = Path(args.video.strip("'\""))
        if not vpath.exists():
            print(f"File not found: {vpath}")
            sys.exit(1)
        edit_clip(
            vpath,
            title_text=args.title,
            add_subs=not args.no_subs,
            keep_spec=args.keep,
            cut_spec=args.cut,
            hook_spec=args.hook,
            cam_preset=args.cam,
        )
