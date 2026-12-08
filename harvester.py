"""
Scheduled Media Harvester (REST API Adapter)
Polls a configured media REST API for recent segments, ranks candidates,
downloads via yt-dlp, renders Stage 1 composited output, and burns Stage 2 captions.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import config
import storage
import render

class StreamAPIClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        token_url: str = config.STREAM_API_TOKEN_URL,
        api_base: str = config.STREAM_API_BASE_URL,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.token_url = token_url.rstrip("/")
        self.api_base = api_base.rstrip("/")
        self.access_token: str | None = None
        self.token_expiry: float = 0.0

    def get_app_token(self) -> str | None:
        """Fetches or refreshes OAuth2 client_credentials token."""
        now = time.time()
        if self.access_token and now < (self.token_expiry - 60):
            return self.access_token

        if not self.client_id or not self.client_secret or not self.token_url:
            print("[Harvester Error] STREAM_API_CLIENT_ID, STREAM_API_CLIENT_SECRET, or STREAM_API_TOKEN_URL is missing.")
            return None

        url = self.token_url
        data = urllib.parse.urlencode({
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "client_credentials",
        }).encode("utf-8")

        req = urllib.request.Request(url, data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                body = json.loads(res.read().decode("utf-8"))
                self.access_token = body.get("access_token")
                expires_in = body.get("expires_in", 3600)
                self.token_expiry = now + expires_in
                return self.access_token
        except Exception as e:
            print(f"[Helix Auth Error]: {e}")
            return None

    def get_broadcaster_id(self, channel_login: str) -> str | None:
        """Resolves source login name to numeric broadcaster user ID."""
        token = self.get_app_token()
        if not token or not self.api_base:
            return None

        url = f"{self.api_base}/users?login={urllib.parse.quote(channel_login.lower())}"
        req = urllib.request.Request(
            url,
            headers={
                "Client-Id": self.client_id,
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                body = json.loads(res.read().decode("utf-8"))
                data = body.get("data", [])
                if data:
                    return data[0].get("id")
        except Exception as e:
            print(f"[Helix User Lookup Error for {channel_login}]: {e}")
        return None

    def get_recent_clips(
        self,
        broadcaster_id: str,
        start_time_iso: str,
        end_time_iso: str,
        first: int = 100,
    ) -> list[dict[str, Any]]:
        """Queries REST API for recent segments within a time window."""
        token = self.get_app_token()
        if not token or not self.api_base:
            return []

        params = {
            "broadcaster_id": broadcaster_id,
            "started_at": start_time_iso,
            "ended_at": end_time_iso,
            "first": str(first),
        }
        url = f"{self.api_base}/clips?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={
                "Client-Id": self.client_id,
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                body = json.loads(res.read().decode("utf-8"))
                return body.get("data", [])
        except Exception as e:
            print(f"[Helix Get Clips Error for {broadcaster_id}]: {e}")
            return []


class HarvesterState:
    """Tracks processed clip IDs in a JSON file to prevent duplicate processing."""
    def __init__(self, state_file: Path = config.HARVESTER_STATE_FILE):
        self.state_file = state_file
        self.processed: dict[str, list[str]] = {}
        self.load()

    def load(self):
        if self.state_file.exists():
            try:
                self.processed = json.loads(self.state_file.read_text(encoding="utf-8"))
            except Exception:
                self.processed = {}

    def save(self):
        try:
            self.state_file.write_text(json.dumps(self.processed, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"[Harvester State Save Error]: {e}")

    def is_processed(self, channel: str, clip_id: str) -> bool:
        return clip_id in self.processed.get(channel, [])

    def mark_processed(self, channel: str, clip_id: str):
        if channel not in self.processed:
            self.processed[channel] = []
        if clip_id not in self.processed[channel]:
            self.processed[channel].append(clip_id)
            # Cap history to last 500 clips per channel
            if len(self.processed[channel]) > 500:
                self.processed[channel] = self.processed[channel][-500:]
            self.save()


def download_clip(clip_url: str, out_path: Path) -> bool:
    """Downloads a media segment via yt-dlp."""
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "-f", "best",
        "-o", str(out_path),
        clip_url,
    ]
    try:
        print(f"[yt-dlp] Downloading {clip_url}...")
        subprocess.run(cmd, check=True)
        return out_path.exists()
    except subprocess.CalledProcessError as e:
        print(f"[Download Error]: {e}")
        return False


def run_harvest_cycle(
    channels: list[str] | None = None,
    client: StreamAPIClient | None = None,
    state: HarvesterState | None = None,
):
    """
    Executes one harvest pass:
    - Queries 1-3 hour old segments
    - Sorts by view_count
    - Downloads top candidate
    - Bypasses Top-K (direct finalist)
    - Runs Stage 1 (composited vertical render with title banner)
    - Runs Stage 2 (Deepgram/Whisper captions)
    """
    if client is None:
        client = StreamAPIClient(config.STREAM_API_CLIENT_ID, config.STREAM_API_CLIENT_SECRET)
    if state is None:
        state = HarvesterState()

    target_channels = channels or list(config.CHANNELS.keys())

    # 1 to 3 hours old window in UTC
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    start_time = (now_utc - datetime.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_time = (now_utc - datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    print(f"\n🌾 [Harvester Cycle] Scanning window: {start_time} -> {end_time} UTC")

    for ch in target_channels:
        ch_clean = ch.lower()
        ch_cfg = config.CHANNELS.get(ch_clean, {})

        broadcaster_id = ch_cfg.get("broadcaster_id")
        if not broadcaster_id:
            broadcaster_id = client.get_broadcaster_id(ch_clean)
            if broadcaster_id:
                ch_cfg["broadcaster_id"] = broadcaster_id

        if not broadcaster_id:
            print(f"[{ch_clean}] Could not resolve broadcaster ID; skipping.")
            continue

        clips = client.get_recent_clips(broadcaster_id, start_time, end_time)
        if not clips:
            print(f"[{ch_clean}] No clips found in 1-3h window.")
            continue

        # Filter out already processed clips
        fresh_clips = [c for c in clips if not state.is_processed(ch_clean, c.get("id", ""))]
        if not fresh_clips:
            print(f"[{ch_clean}] All {len(clips)} clips in window already processed.")
            continue

        # Sort descending by view_count
        fresh_clips.sort(key=lambda c: int(c.get("view_count", 0)), reverse=True)
        winner = fresh_clips[0]

        clip_id = winner.get("id")
        clip_url = winner.get("url")
        clip_title = winner.get("title", "")
        view_count = winner.get("view_count", 0)

        print(
            f"\n🏆 [{ch_clean}] Harvester Pick: \"{clip_title}\"\n"
            f"   Views: {view_count} | URL: {clip_url}"
        )

        ts_id = time.strftime("%Y%m%d_%H%M%S")
        temp_dl = config.TEMP_DIR / f"harvest_{ch_clean}_{ts_id}_raw.mp4"
        stage1_mp4 = config.TEMP_DIR / f"harvest_{ch_clean}_{ts_id}_stage1.mp4"
        final_mp4 = config.OUTPUT_DIR / f"{ch_clean}_{ts_id}_harvest_{view_count}views.mp4"

        try:
            # Download clip
            if not download_clip(clip_url, temp_dl):
                continue

            # Stage 1: Free vertical render with clip's own human title
            cam_box = ch_cfg.get("cam_box")
            s1_ok = render.build_stage1_vertical(
                temp_dl,
                stage1_mp4,
                cam_box=cam_box,
                title_text=clip_title,
            )
            if not s1_ok:
                continue

            # Check storage cap before Stage 2
            if not storage.check_and_manage_storage():
                print(f"[Storage Cap] Skipping Stage 2 for harvester clip.")
                continue

            # Stage 2: Direct finalist -> Deepgram caption burn-in
            s2_ok = render.build_stage2_captioned(
                stage1_mp4,
                final_mp4,
            )

            if s2_ok:
                state.mark_processed(ch_clean, clip_id)
                print(f"✅ [{ch_clean}] Harvester clip fully rendered & saved -> {final_mp4.name}")

        except Exception as e:
            print(f"[{ch_clean}] Error processing harvested clip: {e}")
        finally:
            storage.cleanup_files(temp_dl, stage1_mp4)


def main():
    parser = argparse.ArgumentParser(description="Scheduled Media Harvester (REST API Adapter)")
    parser.add_argument("--once", action="store_true", help="Run one harvest pass and exit")
    parser.add_argument("--interval", type=int, default=3600, help="Poll interval in seconds (default: 3600s / 1hr)")
    parser.add_argument("--channel", type=str, default="", help="Specific source(s) to harvest (comma separated)")
    args = parser.parse_args()

    channels = [c.strip().lower() for c in args.channel.split(",") if c.strip()] if args.channel else None

    client = StreamAPIClient(config.STREAM_API_CLIENT_ID, config.STREAM_API_CLIENT_SECRET)
    state = HarvesterState()

    if args.once:
        run_harvest_cycle(channels, client, state)
        return

    print(f"Starting Media Harvester daemon (interval: {args.interval}s)...")
    while True:
        try:
            run_harvest_cycle(channels, client, state)
        except Exception as e:
            print(f"[Harvester Daemon Error]: {e}")
        time.sleep(args.interval)

if __name__ == "__main__":
    main()
