"""
Unified Configuration for the Multi-Zone Video Compositing & Transcription Pipeline.
Handles environment variables, source profiles, thresholds, storage caps, and spatial presets.
"""
from __future__ import annotations

import os
from pathlib import Path

# ==========================================
# 0. ENVIRONMENT LOADER (.env support)
# ==========================================
BASE_DIR = Path(__file__).resolve().parent


def _load_env_file(env_path: Path):
    if not env_path.exists():
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip("'\"")
            if k and k not in os.environ:
                os.environ[k] = v


_load_env_file(BASE_DIR / ".env")

# ==========================================
# 1. API & INGESTION CREDENTIALS
# ==========================================
DEEPGRAM_API_KEY = os.environ.get("DEEPGRAM_API_KEY", "")
DEEPGRAM_MODEL = os.environ.get("DEEPGRAM_MODEL", "nova-2")  # nova-2 or nova-3

STREAM_API_CLIENT_ID = os.environ.get("STREAM_API_CLIENT_ID", "")
STREAM_API_CLIENT_SECRET = os.environ.get("STREAM_API_CLIENT_SECRET", "")
STREAM_API_TOKEN_URL = os.environ.get("STREAM_API_TOKEN_URL", "")
STREAM_API_BASE_URL = os.environ.get("STREAM_API_BASE_URL", "")

IRC_HOST = os.environ.get("IRC_HOST", "")
IRC_PORT = int(os.environ.get("IRC_PORT", "6667") or "6667")
STREAM_URL_TEMPLATE = os.environ.get("STREAM_URL_TEMPLATE", "")

# ==========================================
# 2. DIRECTORIES
# ==========================================
OUTPUT_DIR = BASE_DIR / "clips"                    # Final Stage 2 (captioned) outputs
STAGE1_DIR = BASE_DIR / "stage1_candidates"        # Top-K candidate renders before finalization
BUFFER_DIR = BASE_DIR / "stream_buffers"           # Rolling HLS segments
TEMP_DIR = BASE_DIR / "temp"                       # Temporary files (ass, banner png, raw concats)
HARVESTER_STATE_FILE = BASE_DIR / "harvester_state.json"

for d in (OUTPUT_DIR, STAGE1_DIR, BUFFER_DIR, TEMP_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ==========================================
# 3. SPATIAL COMPOSITING PRESETS & COORDINATE HELPERS
# ==========================================
# Normalized 16:9 inset region presets: (width_frac, height_frac, x_frac, y_frac)
CAM_PRESETS: dict[str, tuple[float, float, float, float]] = {
    "top_left":     (0.2083, 0.2917, 0.0000, 0.0000),
    "mid_left":     (0.2050, 0.2050, 0.0000, 0.3950),
    "bottom_left":  (0.2100, 0.2800, 0.0000, 0.6800),
    "top_right":    (0.2083, 0.2917, 0.7917, 0.0000),
    "mid_right":    (0.2083, 0.2917, 0.7917, 0.3500),
    "bottom_right": (0.2083, 0.2917, 0.7917, 0.7083),
}


def normalize_cam_box(
    box: tuple[float, float, float, float] | list[float] | None,
) -> tuple[float, float, float, float] | None:
    """
    Normalizes coordinates to (w_frac, h_frac, x_frac, y_frac) where each is 0.0-1.0.
    Supports either fractional input (w, h, x, y) or pixel input (cw, ch, cx, cy) based on 1920x1080.
    """
    if box is None:
        return None
    w, h, x, y = box
    # If values are larger than 1.0, treat as 1920x1080 pixel coordinates
    if w > 1.0 or h > 1.0 or x > 1.0 or y > 1.0:
        return (w / 1920.0, h / 1080.0, x / 1920.0, y / 1080.0)
    return (float(w), float(h), float(x), float(y))


# ==========================================
# 4. SOURCE PROFILES & PER-CHANNEL SETTINGS
# ==========================================
# Per-source configuration:
# - cam_box: normalized (w_frac, h_frac, x_frac, y_frac) or None for full-screen 16:9 layout
# - min_mps: minimum messages per second to qualify as an activity spike
# - spike_mult: velocity multiplier over baseline (e.g. 2.8x)
# - min_hype: minimum ratio of messages matching hype regex (0.0 to 1.0)
# - min_unique_chatters: distinct participants required in SHORT_WINDOW_SEC to prevent spam false triggers
# - banner_text: fallback banner title if none supplied
# - broadcaster_id: optional external source ID for REST polling
RAW_CHANNELS: dict[str, dict] = {
    "source_alpha": {
        "cam_box": CAM_PRESETS["top_left"],
        "min_mps": 18.0,
        "spike_mult": 2.8,
        "min_hype": 0.40,
        "min_unique_chatters": 25,
        "banner_text": None,
        "broadcaster_id": None,
    },
    "source_beta": {
        "cam_box": CAM_PRESETS["mid_left"],
        "min_mps": 24.0,
        "spike_mult": 2.6,
        "min_hype": 0.45,
        "min_unique_chatters": 35,
        "banner_text": None,
        "broadcaster_id": None,
    },
    "source_gamma": {
        "cam_box": CAM_PRESETS["top_right"],
        "min_mps": 10.0,
        "spike_mult": 2.8,
        "min_hype": 0.35,
        "min_unique_chatters": 16,
        "banner_text": None,
        "broadcaster_id": None,
    },
    "source_delta": {
        "cam_box": None,  # Full-screen 16:9 centered over blurred vertical backdrop
        "min_mps": 6.0,
        "spike_mult": 2.6,
        "min_hype": 0.30,
        "min_unique_chatters": 12,
        "banner_text": None,
        "broadcaster_id": None,
    },
}

CHANNELS = {k.strip().lower(): v for k, v in RAW_CHANNELS.items()}

# Default thresholds
DEFAULT_MIN_MPS = 5.0
DEFAULT_SPIKE_MULT = 2.8
DEFAULT_MIN_HYPE = 0.35
DEFAULT_MIN_UNIQUE_CHATTERS = 10

# ==========================================
# 5. STORAGE & RATE LIMITS
# ==========================================
MAX_STORAGE_MB = 2048           # Max storage for clips/ folder (2048 MB = 2 GB)
AUTO_DELETE_OLDEST = True       # True = delete oldest final outputs when cap is reached
MAX_CLIPS_PER_HOUR = 5          # Stage 1 render compute throttle per source
COOLDOWN_SEC = 180              # Minimum 3 minutes between trigger evaluations on same source

# ==========================================
# 6. TOP-K RANKING CONFIGURATION (Live Path)
# ==========================================
TOP_K_SIZE = 3                  # Keep the best K candidates per session (default K=3)
EVENT_MERGE_WINDOW_SEC = 240    # 4 minutes: triggers within this window update the same event
ROLLING_FINALIZE_HOURS = 3.0    # For long sessions, promote top-K finalists every N hours

# ==========================================
# 7. BUFFER & CAPTURE WINDOWS
# ==========================================
SHORT_WINDOW_SEC = 15           # Spike velocity window (15s absorbs TCP burst batching)
BASELINE_WINDOW_SEC = 300       # 5-minute baseline comparison window
PRE_SPIKE_SEC = 22              # Footage before spike detection (captures setup)
POST_SPIKE_SEC = 12             # Footage after spike detection (captures resolution)
ONLINE_CHECK_SEC = 60           # Stream status polling interval
TELEMETRY_SEC = 5               # Console telemetry reporting interval

# ==========================================
# 8. BANNER & SUBTITLE STYLING
# ==========================================
BANNER_BG_COLOR = (114, 198, 48, 245)     # Bright lime-green pill
BANNER_TEXT_COLOR = (255, 255, 255, 255)  # Crisp white text
BANNER_FONT_SIZE = 44

BASE_TEXT_COLOR = "&H00FFFFFF"            # White
ACTIVE_WORD_COLOR = "&H0000FFFF"          # Bright Yellow (ASS BGR format)
WORDS_PER_CAPTION = 3

# Regex pattern for high-arousal chat activity detection
HYPE_PATTERN = (
    r"(\b(kekw?|omegalul|icant|xdd|pog\w*|cinema|goat|peak|omg|lol+|lmao+|"
    r"haha+|wtf|no\s*way|clip(\s*it)?|insane|crazy|bro+|nah+|rip|gg|o7|"
    r"fr|ngl|istg|ong|yoo+|sheesh|bruh+|bruv|damn|dead|wait|"
    r"wow+|oof+|ratio|diff|carry)\b"
    r"|[?!]{2,}|[A-Z]{5,}|💀|😭|🔥|😂|🤣|💯|😱|🙏|😮|🫡|🫠|😤|🥹|🤯|💔|😅)"
)

# Regex pattern to filter out ad-break noise spikes
AD_PATTERN = (
    r"\b(ads?|ad\s*break|adge|preroll|pre-roll|midroll|mid-roll|commercial|"
    r"turbo|prime\s*sub|3\s*min\w*\s*ads?|5\s*ads?|6\s*ads?|"
    r"7\s*ads?|8\s*ads?|9\s*ads?|10\s*ads?|modcheck\s*ads?)\b"
)
MAX_AD_RATIO = 0.15  # Skip spike if >= 15% of recent burst messages mention ads

# Ignore bot commands (!drops, !merch), single-character poll votes, and short acknowledgements
NON_CLIP_SPAM_PATTERN = r"^(!\w+|[1-9]|yes|no|y|n)$"
