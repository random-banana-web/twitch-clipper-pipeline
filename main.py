"""
Multi-Zone Video Compositing & Transcription Pipeline — Unified CLI
Command-line interface to launch live stream ingestion, run scheduled REST polling,
calibrate inset camera regions, edit offline media, or inspect pipeline status.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import config
import storage

def show_status():
    print("=" * 60)
    print("VIDEO COMPOSITING & TRANSCRIPTION PIPELINE — STATUS")
    print("=" * 60)
    print(f"Base Directory:     {config.BASE_DIR}")
    print(f"Output Directory:   {config.OUTPUT_DIR}")
    print(f"Stage 1 Directory:  {config.STAGE1_DIR}")
    print(f"Buffer Directory:   {config.BUFFER_DIR}")
    print(f"Storage Used:       {storage.get_dir_size_mb(config.OUTPUT_DIR):.1f} / {config.MAX_STORAGE_MB:.0f} MB")
    print(f"Deepgram API Key:   {'Set' if config.DEEPGRAM_API_KEY else 'Not set (using local faster-whisper)'}")
    print(f"Stream API ID:      {'Set' if config.STREAM_API_CLIENT_ID else 'Not set (REST harvester disabled)'}")
    print(f"Stream API Secret:  {'Set' if config.STREAM_API_CLIENT_SECRET else 'Not set'}")
    print(f"Deepgram Model:     {config.DEEPGRAM_MODEL}")
    print(f"Top-K Size (K):     {config.TOP_K_SIZE}")
    print(f"Merge Window:       {config.EVENT_MERGE_WINDOW_SEC}s")
    print(f"Configured Sources ({len(config.CHANNELS)}):")
    for name, cfg in config.CHANNELS.items():
        cam_str = f"box: {cfg.get('cam_box')}" if cfg.get("cam_box") else "blurred full-screen"
        print(f"  - {name:<14} | min_mps: {cfg.get('min_mps', config.DEFAULT_MIN_MPS):<4} | mult: {cfg.get('spike_mult', config.DEFAULT_SPIKE_MULT)}x | cam: {cam_str}")
    print("=" * 60)

def main():
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="Automated Multi-Zone Video Compositing & Transcription Pipeline",
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="Available subcommands")

    # 1. status
    subparsers.add_parser("status", help="Show pipeline configuration, credentials, and storage status")

    # 2. live
    subparsers.add_parser("live", help="Start the live IRC activity monitor and HLS ring buffers")

    # 3. harvest
    p_harvest = subparsers.add_parser("harvest", help="Run the REST API media harvester")
    p_harvest.add_argument("--once", action="store_true", help="Run a single harvest pass and exit")
    p_harvest.add_argument("--interval", type=int, default=3600, help="Poll interval in seconds (default: 3600)")
    p_harvest.add_argument("--channel", type=str, default="", help="Specific channel(s) to harvest, comma-separated")

    # 4. calibrate
    p_cal = subparsers.add_parser("calibrate", help="Calibrate facecam coordinates using sample clip")
    p_cal.add_argument("video", type=str, help="Path to sample video or clip")
    p_cal.add_argument("--channel", type=str, default="", help="Channel name to calibrate")

    # 5. edit
    p_edit = subparsers.add_parser("edit", help="Edit a single offline video clip")
    p_edit.add_argument("video", nargs="?", type=str, help="Path to video file")
    p_edit.add_argument("--keep", type=str, default="", help="Keep timestamps (e.g. 0-14,20-30)")
    p_edit.add_argument("--cut", type=str, default="", help="Cut timestamps (e.g. 14-20)")
    p_edit.add_argument("--hook", type=str, default="", help="Hook/flash-forward timestamps at start (e.g. 18-20)")
    p_edit.add_argument("--title", type=str, default="", help="Title banner text")
    p_edit.add_argument("--no-subs", action="store_true", help="Skip subtitle generation")
    p_edit.add_argument("--cam", type=str, default="auto", help="Facecam preset or 'auto' or 'full'")

    # 6. test-deepgram
    p_dg = subparsers.add_parser("test-deepgram", help="Test Deepgram transcription on a media file")
    p_dg.add_argument("media", type=str, help="Path to video or audio file")

    args = parser.parse_args()

    if args.subcommand == "status" or not args.subcommand:
        show_status()
        if not args.subcommand:
            print("\nRun 'python main.py --help' to see all subcommands.")

    elif args.subcommand == "live":
        import live_detector
        asyncio.run(live_detector.run_live_pipeline())

    elif args.subcommand == "harvest":
        import harvester
        channels = [c.strip().lower() for c in args.channel.split(",") if c.strip()] if args.channel else None
        client = harvester.StreamAPIClient(config.STREAM_API_CLIENT_ID, config.STREAM_API_CLIENT_SECRET)
        state = harvester.HarvesterState()
        if args.once:
            harvester.run_harvest_cycle(channels, client, state)
        else:
            print(f"Starting harvester loop (interval: {args.interval}s)...")
            import time
            while True:
                harvester.run_harvest_cycle(channels, client, state)
                time.sleep(args.interval)

    elif args.subcommand == "calibrate":
        import facecam_calibrate
        vpath = Path(args.video.strip("'\""))
        if not vpath.exists():
            print(f"Video file not found: {vpath}")
            sys.exit(1)
        box = facecam_calibrate.detect_facecam_box(vpath, interactive_fallback=True)
        if box:
            print(f"\n✅ Calibration successful for {args.channel or 'channel'}:")
            print(f'    "cam_box": {box},')
        else:
            print("\n⚠️ No facecam locked. Use blurred full-screen mode:")
            print('    "cam_box": None,')

    elif args.subcommand == "edit":
        import offline_editor
        if not args.video:
            offline_editor.interactive_mode()
        else:
            vpath = Path(args.video.strip("'\""))
            if not vpath.exists():
                print(f"Video file not found: {vpath}")
                sys.exit(1)
            offline_editor.edit_clip(
                vpath,
                title_text=args.title,
                add_subs=not args.no_subs,
                keep_spec=args.keep,
                cut_spec=args.cut,
                hook_spec=args.hook,
                cam_preset=args.cam,
            )

    elif args.subcommand == "test-deepgram":
        import transcribe_deepgram
        mpath = Path(args.media.strip("'\""))
        if not mpath.exists():
            print(f"File not found: {mpath}")
            sys.exit(1)
        words = transcribe_deepgram.transcribe_deepgram(mpath)
        print(f"\nResult: Transcribed {len(words)} words.")
        if words:
            print("First 15 words:")
            for w in words[:15]:
                print(f"  {w[0]:<15} {w[1]:.2f}s -> {w[2]:.2f}s")

if __name__ == "__main__":
    main()
