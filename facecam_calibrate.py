"""
Facecam Calibration Tool (One-Time Per Channel)
Uses OpenCV Haar Cascades to find facecam position in a sample video,
calculating normalized coordinates (w_frac, h_frac, x_frac, y_frac) for config.py.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import config

def _find_cascade_xml(cv2_mod, filename: str) -> str | None:
    if hasattr(cv2_mod, "data") and hasattr(cv2_mod.data, "haarcascades"):
        candidate = Path(cv2_mod.data.haarcascades) / filename
        if candidate.exists():
            return str(candidate)

    cv2_dir = Path(cv2_mod.__file__).resolve().parent
    for fallback in (
        cv2_dir / "data" / filename,
        cv2_dir.parent / "share" / "opencv4" / "haarcascades" / filename,
    ):
        if fallback.exists():
            return str(fallback)
    return None

def _load_cascade(cv2_mod, xml_path: str | None):
    if not xml_path:
        return None
    if hasattr(cv2_mod, "CascadeClassifier"):
        clf = cv2_mod.CascadeClassifier(xml_path)
    elif hasattr(cv2_mod, "xobjdetect") and hasattr(cv2_mod.xobjdetect, "CascadeClassifier"):
        clf = cv2_mod.xobjdetect.CascadeClassifier(xml_path)
    else:
        return None
    return clf if not clf.empty() else None

def detect_facecam_box(
    video_path: Path,
    interactive_fallback: bool = False,
) -> tuple[float, float, float, float] | None:
    """
    Scans sample frames of video_path for human face positioning using Haar cascades.
    Returns normalized (box_w, box_h, xf, yf) in fractional coordinates [0.0 - 1.0].
    If detection fails and interactive_fallback is False, returns None (full-screen blurred fallback).
    """
    try:
        import cv2
    except ImportError:
        print("[Auto-Cam] OpenCV (cv2) is not installed. To use facecam detection, install 'opencv-python'.")
        return None

    frontal_clf = _load_cascade(
        cv2, _find_cascade_xml(cv2, "haarcascade_frontalface_default.xml")
    )
    profile_clf = _load_cascade(
        cv2, _find_cascade_xml(cv2, "haarcascade_profileface.xml")
    )

    if frontal_clf is None and profile_clf is None:
        print("[Auto-Cam] No Haar cascade XML files found in OpenCV data directories.")
        return None

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        print(f"[Auto-Cam Error] Could not open video: {video_path}")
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
        print("[Auto-Cam] No faces detected in sampled frames.")
        if interactive_fallback:
            choice = input(
                "[Auto-Cam] Facecam not detected. Enter preset [top_left/mid_left/top_right/bottom_left], "
                "custom x,y,w,h%, or Enter for blurred full-screen: "
            ).strip()
            return parse_preset_or_custom(choice)
        return None

    # Cluster detections
    clusters: list[list[tuple[float, float, float, float]]] = []
    for det in detections:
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

    # Tightened to prevent capturing on-screen chat next to the webcam
    # Face multiplier reduced from 2.45x to 1.75x; max width capped at 26% of screen
    box_w = min(0.26, max(fw * 1.70, fh * (target_aspect / video_aspect) * 1.75))
    box_h = min(0.28, box_w * (video_aspect / target_aspect))

    cx = fx + fw * 0.50
    cy = fy + fh * 0.52

    # Bias box away from the center of the screen (where chat/game HUD sits)
    if cx >= 0.50:
        # Camera is on the right half: chat is on the left -> push crop tightly right
        xf = cx - box_w * 0.40
    else:
        # Camera is on the left half: chat is on the right -> push crop tightly left
        xf = cx - box_w * 0.60
    yf = cy - box_h / 2

    # Snap to screen borders when close to edge
    if xf < 0.06:
        xf = 0.0
    elif xf + box_w > 0.94:
        xf = 1.0 - box_w

    if yf < 0.04:
        yf = 0.0
    elif yf + box_h > 0.96:
        yf = 1.0 - box_h

    xf = max(0.0, min(1.0 - box_w, xf))
    yf = max(0.0, min(1.0 - box_h, yf))

    box = (round(box_w, 4), round(box_h, 4), round(xf, 4), round(yf, 4))
    print(
        f"🎯 [Auto-Cam Locked] ({len(best_cluster)} face detections):\n"
        f"   w={box[0]:.1%}, h={box[1]:.1%}, x={box[2]:.1%}, y={box[3]:.1%}\n"
        f"   Normalized box: {box}"
    )
    return box

def parse_preset_or_custom(choice: str) -> tuple[float, float, float, float] | None:
    """Parses a preset name (e.g. 'top_left', 'mid_left') or comma-separated x,y,w,h percentages."""
    key = choice.strip().lower()
    if not key or key == "full":
        return None
    if key in config.CAM_PRESETS:
        return config.CAM_PRESETS[key]

    parts = [p.strip() for p in key.split(",")]
    if len(parts) == 4:
        try:
            x, y, w, h = (float(p) / 100.0 for p in parts)
            if 0.0 <= x < 1.0 and 0.0 <= y < 1.0 and 0.05 <= w <= 1.0 and 0.05 <= h <= 1.0:
                return (min(w, 1.0 - x), min(h, 1.0 - y), x, y)
        except ValueError:
            pass
    return None

def main():
    parser = argparse.ArgumentParser(description="One-time inset camera region calibration for video sources.")
    parser.add_argument("video", type=str, help="Path to sample video or clip file")
    parser.add_argument("--channel", type=str, default="", help="Channel name to associate calibration with")
    args = parser.parse_args()

    vpath = Path(args.video.strip("'\""))
    if not vpath.exists():
        print(f"Error: Video file not found: {vpath}")
        sys.exit(1)

    print(f"Calibrating facecam on sample video: {vpath.name}...")
    box = detect_facecam_box(vpath, interactive_fallback=True)

    if box:
        ch_name = args.channel or "<channel_name>"
        print("\n✅ Calibration Successful!")
        print(f"Copy this into config.py for channel '{ch_name}':")
        print(f'    "cam_box": {box},')
    else:
        print("\n⚠️ No facecam detected. Video will use blurred full-screen mode:")
        print('    "cam_box": None,')

if __name__ == "__main__":
    main()
