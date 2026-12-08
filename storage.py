"""
Storage Management & Cleanup Utilities
Tracks disk usage, enforces storage caps, and cleans intermediate files.
"""
from __future__ import annotations

import os
from pathlib import Path
import config

def get_dir_size_mb(directory: Path) -> float:
    """Calculates total size in megabytes of all files in a directory."""
    if not directory.exists():
        return 0.0
    total_bytes = 0
    for root, _, files in os.walk(directory):
        for f in files:
            fp = Path(root) / f
            try:
                total_bytes += fp.stat().st_size
            except OSError:
                pass
    return total_bytes / (1024 * 1024)

def check_and_manage_storage(
    directory: Path = config.OUTPUT_DIR,
    max_mb: float = config.MAX_STORAGE_MB,
    auto_delete: bool = config.AUTO_DELETE_OLDEST,
) -> bool:
    """
    Checks if directory exceeds storage cap.
    If auto_delete is True, deletes oldest files to stay within cap.
    Returns True if space is available or freed, False if capped and auto_delete is False.
    """
    directory.mkdir(parents=True, exist_ok=True)
    files = sorted(
        [p for p in directory.glob("*.mp4") if p.is_file()],
        key=lambda p: p.stat().st_mtime,
    )
    total_bytes = sum(p.stat().st_size for p in files)
    total_mb = total_bytes / (1024 * 1024)

    if total_mb < max_mb:
        return True

    if auto_delete:
        while files and total_mb >= max_mb:
            oldest = files.pop(0)
            size_mb = oldest.stat().st_size / (1024 * 1024)
            try:
                oldest.unlink(missing_ok=True)
                total_mb -= size_mb
                print(f"🧹 [Storage] Deleted oldest clip {oldest.name} ({size_mb:.1f} MB) to stay under {max_mb:.0f} MB.")
            except Exception as e:
                print(f"[Storage Warning] Could not delete {oldest.name}: {e}")
        return True

    print(f"🛑 [Storage Limit] {directory.name}/ reached {total_mb:.0f}/{max_mb:.0f} MB. Skipping capture.")
    return False

def cleanup_files(*paths: Path | None):
    """Safely removes temporary files."""
    for p in paths:
        if p and p.exists():
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
