"""
Video Rendering Pipeline (Stage 1 & Stage 2)
Stage 1: Free, immediate 9:16 vertical render with facecam crop (or full-screen 16:9 for VTubers) and PNG banner.
Stage 2: Deferred Deepgram word-by-word caption burn-in for finalists.
"""
from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from typing import Sequence

import banner
import config
import storage
import subtitles
import transcribe_deepgram

# Subtle pacing & color polish (applied once in Stage 1)
PLAYBACK_SPEED = 1.02
SATURATION_BOOST = 1.08
CONTRAST_BOOST = 1.02


def concat_segments(segments: Sequence[Path], out_mp4: Path) -> bool:
    """Concatenates HLS TS segments smoothly with regenerated timestamps."""
    if not segments:
        return False
    concat_txt = config.TEMP_DIR / f"concat_{int(time.time()*1000)}.txt"
    try:
        concat_txt.write_text(
            "\n".join(f"file '{seg.resolve().as_posix()}'" for seg in segments),
            encoding="utf-8",
        )
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-fflags", "+genpts+discardcorrupt",
            "-f", "concat", "-safe", "0",
            "-i", str(concat_txt),
            "-af", "aresample=async=1:first_pts=0",
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "160k",
            str(out_mp4),
        ]
        subprocess.run(cmd, check=True)
        return out_mp4.exists()
    except subprocess.CalledProcessError as e:
        print(f"[Concat Error]: {e}")
        return False
    finally:
        storage.cleanup_files(concat_txt)


def build_stage1_vertical(
    input_video: Path,
    out_mp4: Path,
    cam_box: tuple[float, float, float, float] | None = None,
    title_text: str | None = None,
) -> bool:
    """
    Stage 1 — Free, immediate rendering.
    Converts raw stream video to 9:16 (1080x1920) vertical layout:
    - Applies subtle 1.02x pacing speed and color saturation boost.
    - If cam_box is provided: top facecam crop + bottom gameplay crop.
    - If cam_box is None (e.g., full-frame 16:9 sources without an inset camera): full uncropped 16:9 screen centered
      over a blurred vertical background.
    Overlays emoji-capable green-pill banner.
    Does NOT burn in any subtitles (captions are deferred to Stage 2).
    """
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    ts_id = int(time.time() * 1000)
    banner_png = config.TEMP_DIR / f"banner_{ts_id}.png"

    has_banner = False
    if title_text and title_text.strip():
        has_banner = banner.generate_title_banner(title_text.strip(), banner_png)

    src_filter = (
        f"[0:v]fps=60,setpts=PTS/{PLAYBACK_SPEED},"
        f"eq=saturation={SATURATION_BOOST}:contrast={CONTRAST_BOOST}[vsrc];"
    )

    # Determine layout filter
    normalized_box = config.normalize_cam_box(cam_box)
    if normalized_box is not None:
        wf, hf, xf, yf = normalized_box
        cam_crop_x = "in_w-out_w" if xf >= 0.5 else "0"
        if xf + wf <= 0.55:
            gx = min(0.25, xf + wf)
            gw = min(0.82, 1.0 - gx)
        else:
            gw = min(0.82, xf)
            gx = max(0.0, xf - gw)
        vf = (
            f"{src_filter}[vsrc]split[vcam_in][vgame_in];"
            f"[vcam_in]crop=iw*{wf:.4f}:ih*{hf:.4f}:iw*{xf:.4f}:ih*{yf:.4f},"
            "scale=1080:672:force_original_aspect_ratio=increase,"
            f"crop=1080:672:{cam_crop_x}:(in_h-out_h)/2[cam];"
            f"[vgame_in]crop=iw*{gw:.4f}:ih:iw*{gx:.4f}:0,split[gsrc_bg][gsrc_fg];"
            "[gsrc_bg]scale=1080:1248:force_original_aspect_ratio=increase,"
            "crop=1080:1248,boxblur=25:5[gbg];"
            "[gsrc_fg]scale=1080:-2[gfg];"
            "[gbg][gfg]overlay=(W-w)/2:(H-h)/2[game];"
            "[cam][game]vstack=inputs=2[base]"
        )
        banner_y = 695
    else:
        # Full-screen 16:9 centered inside 9:16 blurred backdrop (no facecam split)
        vf = (
            f"{src_filter}[vsrc]split[vbg_in][vfg_in];"
            "[vbg_in]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,boxblur=25:5[bg];"
            "[vfg_in]scale=1080:-2[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2[base]"
        )
        banner_y = 490

    ffmpeg_inputs = ["-i", str(input_video)]
    if has_banner and banner_png.exists():
        ffmpeg_inputs.extend(["-i", str(banner_png)])
        vf += f";[base][1:v]overlay=(W-w)/2:{banner_y}[outv]"
    else:
        vf += ";[base]copy[outv]"

    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        *ffmpeg_inputs,
        "-filter_complex", vf,
        "-map", "[outv]",
        "-map", "0:a?",
        "-af", f"atempo={PLAYBACK_SPEED}",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "160k",
        str(out_mp4),
    ]

    try:
        print(
            f"[Stage 1 Render] Building smooth 1080x1920 60fps video "
            f"({PLAYBACK_SPEED}x speed) -> {out_mp4.name}..."
        )
        subprocess.run(cmd, check=True)
        return out_mp4.exists()
    except subprocess.CalledProcessError as e:
        print(f"[Stage 1 Render Error]: {e}")
        return False
    finally:
        storage.cleanup_files(banner_png)


def build_stage2_captioned(
    stage1_mp4: Path,
    out_final_mp4: Path,
    words: list[tuple[str, float, float]] | None = None,
) -> bool:
    """
    Stage 2 — Deferred Deepgram captions (Paid).
    Runs only on confirmed finalists.
    Transcribes audio (via Deepgram, or supplied words) and burns ASS subtitles
    into the Stage 1 vertical clip in a fast second ffmpeg pass.
    """
    if not stage1_mp4.exists():
        print(f"[Stage 2 Error] Stage 1 file not found: {stage1_mp4}")
        return False

    out_final_mp4.parent.mkdir(parents=True, exist_ok=True)
    ts_id = int(time.time() * 1000)
    ass_file = config.TEMP_DIR / f"subtitles_{ts_id}.ass"

    try:
        if words is None:
            words = transcribe_deepgram.transcribe_media(stage1_mp4)

        has_subs = False
        if words:
            has_subs = subtitles.generate_ass_subtitles(words, ass_file)

        if has_subs and ass_file.exists():
            escaped_ass = str(ass_file.resolve()).replace("\\", "/").replace(":", "\\:")
            vf = f"ass='{escaped_ass}'"
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(stage1_mp4),
                "-vf", vf,
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "20",
                "-pix_fmt", "yuv420p",
                "-c:a", "copy",
                str(out_final_mp4),
            ]
            print(f"[Stage 2 Render] Burning subtitles into {out_final_mp4.name}...")
            subprocess.run(cmd, check=True)
        else:
            print(f"[Stage 2 Render] No subtitles generated; copying {stage1_mp4.name} -> {out_final_mp4.name}")
            shutil.copy2(str(stage1_mp4), str(out_final_mp4))

        if out_final_mp4.exists():
            size_mb = out_final_mp4.stat().st_size / (1024 * 1024)
            print(f"🔥 FINAL CLIP READY ({size_mb:.1f} MB) -> {out_final_mp4}")
            return True
        return False
    except subprocess.CalledProcessError as e:
        print(f"[Stage 2 Render Error]: {e}")
        return False
    finally:
        storage.cleanup_files(ass_file)