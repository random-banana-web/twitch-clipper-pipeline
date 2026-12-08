"""
Unit & Integration Test Suite for the Video Compositing & Transcription Pipeline
Verifies config normalization, Top-K eviction, same-event merge, ASS generation,
storage management, and banner string parsing.
"""
from __future__ import annotations

import tempfile
import time
from pathlib import Path

import config
import storage
import subtitles
import banner
import facecam_calibrate
from top_k import Candidate, TopKManager

def test_config():
    print("[Test] Verifying config & normalization...")
    assert len(config.CHANNELS) >= 4, "Expected at least 4 default source profiles"
    assert "source_alpha" in config.CHANNELS
    assert "source_beta" in config.CHANNELS

    # Test coordinate normalization
    # Pixel coords (400, 300, 1480, 40)
    box = config.normalize_cam_box((400, 300, 1480, 40))
    assert box is not None
    w, h, x, y = box
    assert round(w, 3) == round(400 / 1920, 3)
    assert round(h, 3) == round(300 / 1080, 3)
    assert round(x, 3) == round(1480 / 1920, 3)
    assert round(y, 3) == round(40 / 1080, 3)

    # Fractional coords
    frac_box = config.normalize_cam_box((0.25, 0.30, 0.70, 0.05))
    assert frac_box == (0.25, 0.30, 0.70, 0.05)
    print("  -> Config & normalization passed.")

def test_banner_emoji_parser():
    print("[Test] Verifying banner emoji run parser...")
    runs = banner.split_emoji_runs("Bro is crazy 😂💀 W stream 🔥")
    assert len(runs) >= 4
    # Check that emoji char is recognized
    assert banner.is_emoji_char("😂") is True
    assert banner.is_emoji_char("A") is False
    print("  -> Banner emoji parser passed.")

def test_ass_generation():
    print("[Test] Verifying ASS subtitle generation...")
    words = [
        ("BRO", 1.0, 1.4),
        ("NO", 1.4, 1.8),
        ("WAY", 1.8, 2.3),
        ("THAT", 2.5, 2.8),
        ("HAPPENED", 2.8, 3.4),
    ]
    with tempfile.TemporaryDirectory() as td:
        ass_path = Path(td) / "test.ass"
        ok = subtitles.generate_ass_subtitles(words, ass_path)
        assert ok is True
        assert ass_path.exists()
        content = ass_path.read_text(encoding="utf-8")
        assert "[Script Info]" in content
        assert "PlayResX: 1080" in content
        assert "PlayResY: 1920" in content
        assert "Dialogue: 0,0:00:01.00" in content
        assert "\\fscx112\\fscy112" in content
        assert "BRO" in content
    print("  -> ASS subtitle generation passed.")

def test_top_k_pool():
    print("[Test] Verifying Top-K ranking, same-event merge, and eviction...")
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        f1 = tdp / "clip1.mp4"
        f2 = tdp / "clip2.mp4"
        f3 = tdp / "clip3.mp4"
        f4 = tdp / "clip4.mp4"
        f_merge = tdp / "clip_merge.mp4"

        for f in (f1, f2, f3, f4, f_merge):
            f.write_text("dummy", encoding="utf-8")

        mgr = TopKManager(k=3, merge_window_sec=120)

        # 1. Add 3 clips (scores: 1.5, 3.0, 2.0)
        c1 = Candidate("source_alpha", 1.5, 1000.0, f1)
        c2 = Candidate("source_alpha", 3.0, 1500.0, f2)
        c3 = Candidate("source_alpha", 2.0, 2000.0, f3)

        assert mgr.add_candidate(c1)[0] is True
        assert mgr.add_candidate(c2)[0] is True
        assert mgr.add_candidate(c3)[0] is True
        assert len(mgr.get_pool("source_alpha")) == 3

        # 2. Test Same-Event Merge Window:
        # A new spike happens at t=1550 (within 120s of c2 at t=1500)
        # Higher score: 3.8 > 3.0
        c_merge = Candidate("source_alpha", 3.8, 1550.0, f_merge)
        accepted, desc, evicted = mgr.add_candidate(c_merge)
        assert accepted is True
        assert "Updated existing" in desc
        assert not f2.exists(), "Old moment file f2 should have been deleted upon merge upgrade!"
        assert len(mgr.get_pool("source_alpha")) == 3

        # 3. Add 4th clip: score 4.5 > weakest (c1, score 1.5)
        # Should evict c1 and delete f1!
        c4 = Candidate("source_alpha", 4.5, 3000.0, f4)
        accepted, desc, evicted = mgr.add_candidate(c4)
        assert accepted is True
        assert "Beats weakest" in desc
        assert evicted.score == 1.5
        assert not f1.exists(), "Evicted clip file f1 should have been deleted!"
        assert len(mgr.get_pool("source_alpha")) == 3

        # Current scores should be: 3.8 (c_merge), 2.0 (c3), 4.5 (c4)
        scores = sorted([c.score for c in mgr.get_pool("source_alpha")])
        assert scores == [2.0, 3.8, 4.5]

        # 4. Finalize channel
        finalists = mgr.finalize_channel("source_alpha")
        assert len(finalists) == 3
        assert len(mgr.get_pool("source_alpha")) == 0
    print("  -> Top-K ranking, merge, and eviction passed.")

def test_preset_lookup():
    print("[Test] Verifying camera presets and custom parsing...")
    preset_box = facecam_calibrate.parse_preset_or_custom("mid_left")
    assert preset_box == config.CAM_PRESETS["mid_left"]
    full_box = facecam_calibrate.parse_preset_or_custom("full")
    assert full_box is None

    custom = facecam_calibrate.parse_preset_or_custom("70, 0, 30, 33")
    assert custom is not None
    assert round(custom[0], 2) == 0.30  # w
    assert round(custom[1], 2) == 0.33  # h
    assert round(custom[2], 2) == 0.70  # x
    assert round(custom[3], 2) == 0.00  # y
    print("  -> Presets and custom parsing passed.")

def test_storage():
    print("[Test] Verifying storage manager...")
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        f = tdp / "dummy.mp4"
        f.write_bytes(b"0" * 1024 * 1024) # 1MB
        size = storage.get_dir_size_mb(tdp)
        assert round(size, 1) == 1.0

        # Cap at 0.5 MB -> should delete oldest
        assert storage.check_and_manage_storage(tdp, max_mb=0.5, auto_delete=True) is True
        assert not f.exists()
    print("  -> Storage manager passed.")

def run_all():
    print("==========================================")
    print("RUNNING PIPELINE TEST SUITE")
    print("==========================================")
    test_config()
    test_banner_emoji_parser()
    test_ass_generation()
    test_top_k_pool()
    test_preset_lookup()
    test_storage()
    print("==========================================")
    print("ALL TESTS PASSED SUCCESSFULLY! ✅")
    print("==========================================")

if __name__ == "__main__":
    run_all()
