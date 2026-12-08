"""
Top-K Ranking & Candidate Eviction Manager (Live Path)
Maintains a running pool of the best K clips per stream session.
Handles same-event merge windows, evicts lower-scoring clips, and coordinates finalization.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import config
import storage

@dataclass
class Candidate:
    channel: str
    score: float
    timestamp: float
    stage1_path: Path
    title_text: Optional[str] = None
    trigger_reason: str = "spike"
    source: str = "live"

    def delete_stage1_file(self):
        """Safely removes this candidate's Stage 1 video file."""
        if self.stage1_path and self.stage1_path.exists():
            try:
                self.stage1_path.unlink(missing_ok=True)
                print(f"🗑️ [Top-K Eviction] Discarded candidate file: {self.stage1_path.name}")
            except OSError as e:
                print(f"[Warning] Could not delete evicted file {self.stage1_path}: {e}")


class TopKManager:
    def __init__(
        self,
        k: int = config.TOP_K_SIZE,
        merge_window_sec: float = config.EVENT_MERGE_WINDOW_SEC,
        rolling_finalize_hours: float = config.ROLLING_FINALIZE_HOURS,
    ):
        self.k = k
        self.merge_window_sec = merge_window_sec
        self.rolling_finalize_hours = rolling_finalize_hours
        self.pools: dict[str, list[Candidate]] = {}

    def get_pool(self, channel: str) -> list[Candidate]:
        if channel not in self.pools:
            self.pools[channel] = []
        return self.pools[channel]

    def get_k(self, channel: str) -> int:
        """Returns K limit for channel (supports per-channel override in config.py)."""
        ch_cfg = config.CHANNELS.get(channel, {})
        return ch_cfg.get("top_k", self.k)

    def add_candidate(self, candidate: Candidate) -> tuple[bool, str, Optional[Candidate]]:
        """
        Evaluates a new Stage 1 candidate against the channel's running pool.
        Returns:
            (accepted, description, evicted_or_discarded_candidate)
        """
        pool = self.get_pool(candidate.channel)
        k_limit = self.get_k(candidate.channel)

        # 1. Check for Same-Event Merge Window
        # If a spike occurs within merge_window_sec of an existing clip in top-K,
        # treat it as an update to that exact moment instead of evicting other moments.
        for idx, existing in enumerate(pool):
            if abs(candidate.timestamp - existing.timestamp) <= self.merge_window_sec:
                if candidate.score > existing.score:
                    pool[idx] = candidate
                    existing.delete_stage1_file()
                    desc = (
                        f"Updated existing moment in Top-K (score: {existing.score:.2f} -> {candidate.score:.2f})"
                    )
                    return True, desc, existing
                else:
                    candidate.delete_stage1_file()
                    desc = (
                        f"Ignored: same moment already held with higher/equal score "
                        f"({existing.score:.2f} >= {candidate.score:.2f})"
                    )
                    return False, desc, candidate

        # 2. If pool has open slots (< K), accept candidate
        if len(pool) < k_limit:
            pool.append(candidate)
            desc = f"Accepted into Top-{k_limit} pool ({len(pool)}/{k_limit}, score: {candidate.score:.2f})"
            return True, desc, None

        # 3. Pool is full (size == K): compete against weakest
        weakest = min(pool, key=lambda c: c.score)
        if candidate.score > weakest.score:
            pool.remove(weakest)
            weakest.delete_stage1_file()
            pool.append(candidate)
            desc = (
                f"Beats weakest in Top-{k_limit}! Evicted clip score {weakest.score:.2f} "
                f"for new clip score {candidate.score:.2f}"
            )
            return True, desc, weakest
        else:
            candidate.delete_stage1_file()
            desc = (
                f"Discarded: score {candidate.score:.2f} below weakest held ({weakest.score:.2f})"
            )
            return False, desc, candidate

    def check_rolling_finalization(self, channel: str) -> list[Candidate]:
        """
        For very long stream sessions, finalizes candidates that have matured past rolling_finalize_hours.
        Returns candidates ready to be promoted to Stage 2.
        """
        if self.rolling_finalize_hours <= 0:
            return []

        pool = self.get_pool(channel)
        now = time.time()
        max_age_sec = self.rolling_finalize_hours * 3600.0

        ready: list[Candidate] = []
        remaining: list[Candidate] = []

        for c in pool:
            if (now - c.timestamp) >= max_age_sec:
                ready.append(c)
            else:
                remaining.append(c)

        if ready:
            self.pools[channel] = remaining
            print(f"⏰ [Rolling Finalize] {len(ready)} candidates matured for {channel} (>{self.rolling_finalize_hours:.1f}h).")

        return ready

    def finalize_channel(self, channel: str) -> list[Candidate]:
        """
        Stream ended or manual finalization: returns all remaining candidates in Top-K
        and clears the channel's pool.
        """
        pool = self.get_pool(channel)
        if not pool:
            return []
        finalists = list(pool)
        self.pools[channel] = []
        print(f"🏁 [Finalize] Promoted {len(finalists)} clips to Stage 2 finalists for {channel}.")
        return finalists

    def summary(self, channel: str) -> str:
        """Returns string representation of current pool for channel."""
        pool = self.get_pool(channel)
        if not pool:
            return "empty"
        scores = [f"{c.score:.1f}" for c in sorted(pool, key=lambda c: c.score, reverse=True)]
        return f"{len(pool)}/{self.k} clips (scores: {', '.join(scores)})"
