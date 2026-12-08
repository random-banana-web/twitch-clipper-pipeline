"""
Live Activity Spike Detector & Stream Ring Buffer
Connects to a configured IRC endpoint, monitors message velocity + hype ratio + unique participants,
scores energy peaks, manages rolling HLS stream buffers, triggers Stage 1 vertical compositing,
and maintains the live Top-K finalist pool.
"""
from __future__ import annotations

import asyncio
import glob
import json
import random
import re
import shutil
import subprocess
import sys
import time
import traceback
from collections import deque
from pathlib import Path

import config
import render
import storage
from top_k import Candidate, TopKManager

MAX_CLIP_SEC = 60
AD_REGEX = re.compile(config.AD_PATTERN, re.IGNORECASE)
HYPE_REGEX = re.compile(config.HYPE_PATTERN, re.IGNORECASE)
NON_CLIP_SPAM_REGEX = re.compile(config.NON_CLIP_SPAM_PATTERN, re.IGNORECASE)


def _measure_audio_punch(src_mp4: Path) -> float:
    """
    Measures vocal/audio dynamic punch (max_volume - mean_volume in dB) using FFmpeg volumedetect.
    High crest factor (e.g. 16-28 dB) indicates sudden laughter, screaming, or reaction spikes.
    Returns a score multiplier between 0.75 (flat/quiet) and 1.45 (explosive vocal reaction).
    """
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-i",
        str(src_mp4),
        "-af",
        "volumedetect",
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    stderr = res.stderr or ""
    mean_match = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", stderr)
    max_match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", stderr)
    if not mean_match or not max_match:
        return 1.0

    mean_db = float(mean_match.group(1))
    max_db = float(max_match.group(1))

    # Near-silent / muted stream guard
    if max_db < -35.0 or mean_db < -50.0:
        return 0.70

    crest_db = max(0.0, max_db - mean_db)
    # Typical flat talking has ~10-12 dB crest; screams/laughs hit 18-26+ dB
    if crest_db >= 20.0:
        return 1.40
    if crest_db >= 15.0:
        return 1.20
    if crest_db >= 11.0:
        return 1.00
    return 0.80


def _sanitize_and_cap_clip(
    src_mp4: Path,
    dst_mp4: Path,
    max_sec: int = MAX_CLIP_SEC,
) -> bool:
    """Rebuilds continuous timestamps, caps at 60s, and verifies A/V sync."""
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-fflags",
        "+genpts+discardcorrupt",
        "-i",
        str(src_mp4),
        "-t",
        str(max_sec),
        "-avoid_negative_ts",
        "make_zero",
        "-fps_mode",
        "cfr",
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
        str(dst_mp4),
    ]
    res = subprocess.run(cmd, stdin=subprocess.DEVNULL, check=False)
    if res.returncode != 0 or not dst_mp4.exists():
        return False

    try:
        raw = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,duration",
                "-of",
                "json",
                str(dst_mp4),
            ],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        info = json.loads(raw)
        fmt_dur = float(info.get("format", {}).get("duration") or 0.0)
        durations: dict[str, float] = {}
        for stream in info.get("streams", []):
            ctype = stream.get("codec_type")
            if ctype in ("video", "audio"):
                durations[ctype] = float(stream.get("duration") or fmt_dur)

        v_dur = durations.get("video", 0.0)
        a_dur = durations.get("audio", 0.0)
        if not (3.0 <= v_dur <= max_sec + 0.5):
            return False
        if abs(v_dur - a_dur) > 1.5:
            return False
        return True
    except Exception:
        return False


class StreamRingBuffer:
    """Manages an ffmpeg circular segment buffer for a live HLS stream."""

    def __init__(self, channel: str):
        self.channel = channel.lower()
        self.dir = config.BUFFER_DIR / self.channel
        self.process: subprocess.Popen | None = None
        self.was_live: bool = False

    def is_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self, silent_offline: bool = False):
        if self.is_running():
            return
        if not config.STREAM_URL_TEMPLATE:
            if not silent_offline:
                print(f"[{self.channel}] STREAM_URL_TEMPLATE not configured; skipping stream buffer.")
            return
        if self.dir.exists():
            shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True, exist_ok=True)

        stream_url = config.STREAM_URL_TEMPLATE.format(channel=self.channel)
        try:
            hls_url = (
                subprocess.check_output(
                    [
                        sys.executable,
                        "-m",
                        "yt_dlp",
                        "-g",
                        "-f",
                        "best",
                        stream_url,
                    ],
                    stdin=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                .strip()
                .splitlines()[0]
            )
        except (subprocess.CalledProcessError, IndexError):
            if not silent_offline:
                print(
                    f"[{self.channel}] Currently offline; "
                    "will auto-start buffer when live."
                )
            self.was_live = False
            return

        cmd = [
            "ffmpeg",
            "-loglevel",
            "error",
            "-fflags",
            "+genpts+discardcorrupt",
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "5",
            "-i",
            hls_url,
            "-c",
            "copy",
            "-f",
            "segment",
            "-segment_time",
            "2",
            "-segment_wrap",
            "60",
            "-reset_timestamps",
            "1",
            str(self.dir / "seg_%03d.ts"),
        ]
        self.process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
        self.was_live = True
        print(f"🟢 [{self.channel}] Stream is LIVE — ring buffer active!")

    def stop(self):
        if self.is_running():
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.was_live = False

    def snapshot_recent_segments(
        self, duration_sec: int, snap_dir: Path
    ) -> list[Path]:
        """Copies recent completed .ts chunks so ring wraps can't corrupt them."""
        files = [Path(p) for p in glob.glob(str(self.dir / "seg_*.ts"))]
        if len(files) < 3:
            return []

        stamped: list[tuple[int, str, Path]] = []
        for p in files:
            try:
                stamped.append((p.stat().st_mtime_ns, p.name, p))
            except OSError:
                continue

        if len(stamped) < 3:
            return []

        stamped.sort(key=lambda item: (item[0], item[1]))
        completed = [item[2] for item in stamped[:-1]]
        capped_sec = min(MAX_CLIP_SEC, max(2, duration_sec))
        needed_chunks = max(1, capped_sec // 2)
        chosen = completed[-needed_chunks:]

        snap_dir.mkdir(parents=True, exist_ok=True)
        snapped: list[Path] = []
        for idx, src in enumerate(chosen):
            dst = snap_dir / f"chunk_{idx:03d}.ts"
            try:
                shutil.copy2(src, dst)
                snapped.append(dst)
            except OSError:
                continue
        return snapped


class ChatSpikeMonitor:
    def __init__(
        self, buffers: dict[str, StreamRingBuffer], top_k: TopKManager
    ):
        self.buffers = buffers
        self.top_k = top_k
        # Stores (timestamp, username) tuples for velocity & unique-chatter checks
        self.history: dict[str, deque[tuple[float, str]]] = {
            ch: deque() for ch in config.CHANNELS
        }
        self.ad_history: dict[str, deque[float]] = {
            ch: deque() for ch in config.CHANNELS
        }
        self.hype_history: dict[str, deque[float]] = {
            ch: deque() for ch in config.CHANNELS
        }
        self.last_clip_time: dict[str, float] = {
            ch: 0.0 for ch in config.CHANNELS
        }
        self.last_ad_log_time: dict[str, float] = {
            ch: 0.0 for ch in config.CHANNELS
        }
        self.last_hype_log_time: dict[str, float] = {
            ch: 0.0 for ch in config.CHANNELS
        }
        self.hourly_clips: dict[str, deque[float]] = {
            ch: deque() for ch in config.CHANNELS
        }
        self.ema_mps: dict[str, float] = {ch: 0.0 for ch in config.CHANNELS}
        self._EMA_ALPHA = 0.25

    def get_thresholds(self, channel: str) -> tuple[float, float, float, int]:
        cfg = config.CHANNELS.get(channel, {})
        return (
            cfg.get("min_mps", config.DEFAULT_MIN_MPS),
            cfg.get("spike_mult", config.DEFAULT_SPIKE_MULT),
            cfg.get("min_hype", config.DEFAULT_MIN_HYPE),
            cfg.get("min_unique_chatters", config.DEFAULT_MIN_UNIQUE_CHATTERS),
        )

    def get_metrics(self, channel: str) -> tuple[float, float]:
        now = time.time()
        q = self.history[channel]
        cutoff_base = now - config.BASELINE_WINDOW_SEC
        while q and q[0][0] < cutoff_base:
            q.popleft()

        cutoff_short = now - config.SHORT_WINDOW_SEC
        short_count = sum(1 for t, _ in q if t >= cutoff_short)
        raw_mps = (
            short_count / config.SHORT_WINDOW_SEC if short_count > 0 else 0.0
        )

        prev_ema = self.ema_mps[channel]
        if raw_mps > 0 or prev_ema > 0:
            smoothed_mps = (
                self._EMA_ALPHA * raw_mps + (1 - self._EMA_ALPHA) * prev_ema
            )
        else:
            smoothed_mps = 0.0
        self.ema_mps[channel] = smoothed_mps

        if short_count == 0:
            return smoothed_mps, max(0.5, smoothed_mps)

        older_count = len(q) - short_count
        older_span = max(30.0, (now - q[0][0]) - config.SHORT_WINDOW_SEC)
        base_mps = max(0.5, older_count / older_span)
        return smoothed_mps, base_mps

    def get_short_window_stats(self, channel: str) -> tuple[int, int]:
        """Returns (total_msgs_in_short_window, unique_chatters_in_short_window)."""
        now = time.time()
        cutoff_short = now - config.SHORT_WINDOW_SEC
        recent_users = [
            user for t, user in self.history[channel] if t >= cutoff_short
        ]
        return len(recent_users), len(set(recent_users))

    def get_ad_ratio(self, channel: str) -> float:
        now = time.time()
        cutoff_short = now - config.SHORT_WINDOW_SEC
        aq = self.ad_history[channel]
        while aq and aq[0] < cutoff_short:
            aq.popleft()
        short_total = sum(
            1 for t, _ in self.history[channel] if t >= cutoff_short
        )
        if short_total == 0:
            return 0.0
        return len(aq) / short_total

    def get_hype_ratio(self, channel: str) -> float:
        now = time.time()
        cutoff_short = now - config.SHORT_WINDOW_SEC
        hq = self.hype_history[channel]
        while hq and hq[0] < cutoff_short:
            hq.popleft()
        short_total = sum(
            1 for t, _ in self.history[channel] if t >= cutoff_short
        )
        if short_total == 0:
            return 0.0
        return len(hq) / short_total

    async def handle_message(self, channel: str, username: str, msg: str):
        # Ignore bot commands (!drops, !merch) and single-word poll votes (1, 2, yes, no)
        if NON_CLIP_SPAM_REGEX.match(msg.strip()):
            return

        now = time.time()
        self.history[channel].append((now, username))
        if AD_REGEX.search(msg):
            self.ad_history[channel].append(now)
        if HYPE_REGEX.search(msg):
            self.hype_history[channel].append(now)

        short_mps, base_mps = self.get_metrics(channel)
        min_mps, spike_mult, min_hype, min_unique = self.get_thresholds(channel)

        if short_mps < min_mps:
            return

        hq = self.hourly_clips[channel]
        while hq and hq[0] < now - 3600:
            hq.popleft()

        if (
            short_mps >= base_mps * spike_mult
            and (now - self.last_clip_time[channel]) >= config.COOLDOWN_SEC
            and len(hq) < config.MAX_CLIPS_PER_HOUR
        ):
            ad_ratio = self.get_ad_ratio(channel)
            if ad_ratio >= config.MAX_AD_RATIO:
                if (now - self.last_ad_log_time[channel]) >= 30.0:
                    self.last_ad_log_time[channel] = now
                    print(
                        f"⏭️ [{channel}] Ignored chat spike "
                        f"({ad_ratio:.0%} ad-break chatter)"
                    )
                return

            _, unique_chatters = self.get_short_window_stats(channel)
            if unique_chatters < min_unique:
                if (now - self.last_hype_log_time[channel]) >= 30.0:
                    self.last_hype_log_time[channel] = now
                    print(
                        f"⏭️ [{channel}] Ignored spam burst "
                        f"({unique_chatters}/{min_unique} unique chatters)"
                    )
                return

            hype_ratio = self.get_hype_ratio(channel)
            if hype_ratio < min_hype:
                if (now - self.last_hype_log_time[channel]) >= 30.0:
                    self.last_hype_log_time[channel] = now
                    print(
                        f"⏭️ [{channel}] Ignored non-hype spike "
                        f"({hype_ratio:.0%} hype < {min_hype:.0%} required)"
                    )
                return

            self.last_clip_time[channel] = now
            hq.append(now)

            mult = short_mps / base_mps
            base_score = mult * (1.0 + hype_ratio)
            tag = f"{short_mps:.1f}mps_{mult:.1f}x"
            print(
                f"\n⚡ AUTO-SPIKE [{channel}] {short_mps:.1f} msg/s "
                f"({mult:.1f}x baseline, {hype_ratio:.0%} hype, "
                f"{unique_chatters} chatters) "
                f"[{len(hq)}/{config.MAX_CLIPS_PER_HOUR} this hr] "
                f"-> capturing in {config.POST_SPIKE_SEC}s..."
            )
            asyncio.create_task(
                self.trigger_candidate(channel, base_score, tag)
            )

    async def trigger_candidate(
        self,
        channel: str,
        score: float,
        tag: str,
        custom_title: str | None = None,
    ):
        """Captures segments, enforces <=60s A/V health, scores audio punch, and updates Top-K."""
        await asyncio.sleep(config.POST_SPIKE_SEC)
        buf = self.buffers.get(channel)
        if not buf or not buf.is_running():
            print(f"[{channel}] Buffer not running; skipping capture.")
            return

        ts_label = f"{time.strftime('%Y%m%d_%H%M%S')}_{random.randint(100, 999)}"
        snap_dir = config.TEMP_DIR / f"snap_{channel}_{ts_label}"
        raw_concat_mp4 = config.TEMP_DIR / f"{channel}_{ts_label}_raw.mp4"
        clean_raw_mp4 = config.TEMP_DIR / f"{channel}_{ts_label}_clean.mp4"
        stage1_candidate_mp4 = (
            config.STAGE1_DIR / f"{channel}_{ts_label}_stage1_{tag}.mp4"
        )

        try:
            target_sec = min(
                MAX_CLIP_SEC, config.PRE_SPIKE_SEC + config.POST_SPIKE_SEC
            )
            segments = await asyncio.to_thread(
                buf.snapshot_recent_segments, target_sec, snap_dir
            )
            if not segments:
                print(f"[{channel}] Not enough buffered video yet.")
                return

            concat_ok = await asyncio.to_thread(
                render.concat_segments, segments, raw_concat_mp4
            )
            if not concat_ok:
                return

            healthy = await asyncio.to_thread(
                _sanitize_and_cap_clip,
                raw_concat_mp4,
                clean_raw_mp4,
                MAX_CLIP_SEC,
            )
            if not healthy:
                print(
                    f"⚠️ [{channel}] Dropped corrupt/frozen or >60s capture."
                )
                return

            audio_mult = await asyncio.to_thread(
                _measure_audio_punch, clean_raw_mp4
            )
            final_score = round(score * audio_mult, 2)

            ch_cfg = config.CHANNELS.get(channel, {})
            title_text = custom_title or ch_cfg.get("banner_text")
            cam_box = ch_cfg.get("cam_box")

            stage1_ok = await asyncio.to_thread(
                render.build_stage1_vertical,
                clean_raw_mp4,
                stage1_candidate_mp4,
                cam_box,
                title_text,
            )
            if not stage1_ok:
                return

            candidate = Candidate(
                channel=channel,
                score=final_score,
                timestamp=time.time(),
                stage1_path=stage1_candidate_mp4,
                title_text=title_text,
                trigger_reason=tag,
                source="live",
            )
            _, reason, _ = self.top_k.add_candidate(candidate)
            print(
                f"📊 [Top-K Status] {channel}: {reason} "
                f"(audio {audio_mult:.2f}x -> final score {final_score}) | "
                f"Pool: {self.top_k.summary(channel)}"
            )

        except Exception as e:
            print(f"[{channel}] Error during candidate processing: {e}")
            traceback.print_exc()
        finally:
            storage.cleanup_files(raw_concat_mp4, clean_raw_mp4)
            shutil.rmtree(snap_dir, ignore_errors=True)

    async def run_irc(self):
        if not config.IRC_HOST:
            print("[IRC] IRC_HOST not configured; skipping live IRC monitor.")
            return

        nick = f"anon_{random.randint(10000, 99999)}"
        channels = list(config.CHANNELS.keys())

        while True:
            try:
                reader, writer = await asyncio.open_connection(
                    config.IRC_HOST, config.IRC_PORT
                )
                writer.write(
                    f"PASS oauth:anonymous\r\nNICK {nick}\r\n".encode()
                )
                await writer.drain()

                for ch in channels:
                    writer.write(f"JOIN #{ch}\r\n".encode())
                    await writer.drain()
                    await asyncio.sleep(0.3)

                print(
                    f"[IRC] Connected as {nick}. "
                    f"Monitoring: {', '.join(channels)}"
                )
                print(
                    "[Tip] Press ENTER to manually clip live stream, "
                    "or type a title + ENTER.\n"
                )

                privmsg_re = re.compile(
                    r"^(?:@[^ ]+ )?:([^!]+)![^ ]+ PRIVMSG #([^ ]+) :(.*)$"
                )

                while True:
                    raw = await reader.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="ignore").rstrip("\r\n")

                    if line.startswith("PING"):
                        ping_payload = line.split(":", 1)[1] if ":" in line else config.IRC_HOST
                        writer.write(f"PONG :{ping_payload}\r\n".encode())
                        await writer.drain()
                        continue

                    match = privmsg_re.match(line)
                    if match:
                        username = match.group(1).lower()
                        channel = match.group(2).lower()
                        message = match.group(3)
                        if channel in self.history:
                            await self.handle_message(
                                channel, username, message
                            )

            except (ConnectionError, asyncio.IncompleteReadError) as e:
                print(f"[IRC] Disconnected ({e}); reconnecting in 5s...")
                await asyncio.sleep(5)
            except Exception as e:
                print(f"[IRC Error]: {e}; reconnecting in 5s...")
                await asyncio.sleep(5)


# ==========================================
# BACKGROUND LOOPS & FINALIZATION
# ==========================================
async def process_finalists_stage2(finalists: list[Candidate]):
    """Runs Stage 2 (Deepgram captions) on promoted finalists."""
    for c in finalists:
        try:
            if not c.stage1_path.exists():
                continue
            ts_label = time.strftime("%Y%m%d_%H%M%S")
            final_mp4 = (
                config.OUTPUT_DIR
                / f"{c.channel}_{ts_label}_{c.trigger_reason}_final.mp4"
            )

            if not storage.check_and_manage_storage():
                print(f"[Storage Cap] Skipping Stage 2 for {c.stage1_path.name}")
                c.delete_stage1_file()
                continue

            print(
                f"🎬 [Stage 2 Promotion] Processing finalist {c.channel} "
                f"(score: {c.score:.2f}x)..."
            )
            ok = await asyncio.to_thread(
                render.build_stage2_captioned,
                c.stage1_path,
                final_mp4,
            )
            if ok:
                c.delete_stage1_file()
        except Exception as e:
            print(f"[Stage 2 Error] Failed promoting {c.stage1_path.name}: {e}")
            traceback.print_exc()


async def stream_lifecycle_loop(
    buffers: dict[str, StreamRingBuffer], top_k: TopKManager
):
    """Monitors live/offline status and triggers Stage 2 finalization."""
    while True:
        await asyncio.sleep(config.ONLINE_CHECK_SEC)
        for ch, buf in buffers.items():
            was_running = buf.was_live
            is_running = buf.is_running()

            if was_running and not is_running:
                print(f"🔴 [{ch}] Stream ended! Finalizing Top-K clips...")
                finalists = top_k.finalize_channel(ch)
                if finalists:
                    asyncio.create_task(process_finalists_stage2(finalists))
                buf.was_live = False

            elif not is_running:
                await asyncio.to_thread(buf.start, True)

            elif is_running:
                matured = top_k.check_rolling_finalization(ch)
                if matured:
                    asyncio.create_task(process_finalists_stage2(matured))


async def telemetry_loop(
    monitor: ChatSpikeMonitor,
    buffers: dict[str, StreamRingBuffer],
    top_k: TopKManager,
):
    """Reports live speed, multipliers, and Top-K status to the console."""
    while True:
        await asyncio.sleep(config.TELEMETRY_SEC)
        for ch, buf in buffers.items():
            if not buf.is_running():
                continue
            short_mps, base_mps = monitor.get_metrics(ch)
            min_mps, spike_mult, _, _ = monitor.get_thresholds(ch)
            hype_ratio = monitor.get_hype_ratio(ch)
            mult = short_mps / base_mps if base_mps > 0 else 0.0
            cd_left = max(
                0,
                int(
                    config.COOLDOWN_SEC
                    - (time.time() - monitor.last_clip_time[ch])
                ),
            )
            cd_note = f" | Cooldown: {cd_left}s" if cd_left > 0 else ""
            pool_summary = top_k.summary(ch)
            print(
                f"📊 [{ch}] Speed: {short_mps:.1f}/{min_mps:.0f} mps "
                f"({mult:.1f}x/{spike_mult:.1f}x, {hype_ratio:.0%} hype){cd_note} | "
                f"Top-K: {pool_summary}"
            )


async def manual_input_listener(
    monitor: ChatSpikeMonitor, buffers: dict[str, StreamRingBuffer]
):
    """Allows manual testing by pressing Enter or typing a title."""
    loop = asyncio.get_running_loop()
    while True:
        raw_line = await loop.run_in_executor(None, sys.stdin.readline)
        typed_title = raw_line.strip() or None
        live_bufs = [b for b in buffers.values() if b.is_running()]
        if not live_bufs:
            print("[Manual Test] No channels are currently live.")
            continue
        for buf in live_bufs:
            label = f" with title '{typed_title}'" if typed_title else ""
            print(
                f"[Manual Trigger] Capturing clip for {buf.channel}{label}..."
            )
            asyncio.create_task(
                monitor.trigger_candidate(
                    buf.channel, 99.0, "manual_test", typed_title
                )
            )


async def run_live_pipeline():
    """Main live pipeline coordinator."""
    buffers = {ch: StreamRingBuffer(ch) for ch in config.CHANNELS}
    for buf in buffers.values():
        await asyncio.to_thread(buf.start)

    top_k = TopKManager(
        k=config.TOP_K_SIZE,
        merge_window_sec=config.EVENT_MERGE_WINDOW_SEC,
        rolling_finalize_hours=config.ROLLING_FINALIZE_HOURS,
    )
    monitor = ChatSpikeMonitor(buffers, top_k)

    asyncio.create_task(telemetry_loop(monitor, buffers, top_k))
    asyncio.create_task(stream_lifecycle_loop(buffers, top_k))
    asyncio.create_task(manual_input_listener(monitor, buffers))

    try:
        await monitor.run_irc()
    except KeyboardInterrupt:
        print("\nStopping live detector...")
    finally:
        for buf in buffers.values():
            buf.stop()
        print("Cleaned up stream buffers.")


if __name__ == "__main__":
    asyncio.run(run_live_pipeline())