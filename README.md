# Automated Multi-Zone Video Compositing & Transcription Pipeline

An automated systems and media-engineering pipeline for ingesting live or pre-recorded 16:9 video streams, performing spatial region detection, compositing multi-zone 9:16 (1080×1920, 60fps) layouts via complex FFmpeg filtergraphs, and burning word-level timed ASS subtitles using Deepgram Nova or local `faster-whisper` inference.

---

## Architecture

```mermaid
flowchart TD
    subgraph Ingestion
        IRC[Asyncio IRC Velocity Monitor + HLS Ring Buffer] --> S1Live[Stage 1: Multi-Zone FFmpeg Composite]
        REST[Scheduled REST API Poller] --> S1Harv[Stage 1: Multi-Zone FFmpeg Composite]
        Offline[Offline CLI / Interactive Trimmer] --> S1Off[Stage 1: Multi-Zone FFmpeg Composite]
    end

    subgraph Candidate Ranking Live Path
        S1Live --> TopKCheck{Beats Top-K Pool Min?}
        TopKCheck -- No --> Discard[Evict & Unlink Temp File]
        TopKCheck -- Yes / Merge Window --> TopKPool[Top-K Candidate Pool]
    end

    subgraph Deferred ASR & Stage 2 Burn-In
        S1Harv --> Stage2[Stage 2: ASR + ASS Subtitle Burn-In]
        S1Off --> Stage2
        TopKPool -- Session End / Rolling Cadence --> Stage2
        Stage2 --> StorageCheck{Disk Quota Enforcement}
        StorageCheck --> Out[Output: clips/ directory]
    end
```

---

## Technical Highlights

1. **Two-Stage Deferred Rendering (`render.py`)**:
   - **Stage 1 (Local CPU FFmpeg Filtergraph)**: Immediately composites 16:9 input into a 9:16 (1080×1920, 60fps) vertical frame with `setpts` pacing, `eq` color/contrast adjustment, split-plane inset + main-canvas cropping, `boxblur` backdrop synthesis, and a Pillow-rendered RGBA title overlay (`banner.py`). No ASR cost is incurred during candidate screening.
   - **Stage 2 (Deferred ASR & ASS Burn-In)**: Runs transcription only on promoted finalists, generating Advanced SubStation Alpha (`.ass`) subtitles (`subtitles.py`) with word-level active-highlight timing (`\c`, `\fscx112`, `\fscy112`) and burning them in a second FFmpeg pass.

2. **Dual-Backend Word-Level Transcription (`transcribe_deepgram.py`)**:
   - **Cloud API**: Deepgram Pre-recorded API (`nova-2` / `nova-3`) with retry backoff and word-level timestamps.
   - **Offline Fallback**: Local `faster-whisper` (`small.en`, CPU `int8` quantization, Silero VAD filtering) when no API key is configured or when offline operation is desired.

3. **Spatial Region Calibration (`facecam_calibrate.py`)**:
   - Samples frames across the input video and runs OpenCV Haar cascades (`haarcascade_frontalface_default.xml`, `haarcascade_profileface.xml` with horizontal flip symmetry) to cluster detections and compute normalized `(w_frac, h_frac, x_frac, y_frac)` bounding boxes.
   - Supports manual presets (`top_left`, `mid_left`, `bottom_left`, `top_right`, `mid_right`, `bottom_right`) or custom percentage coordinates, with headless fallback to full-frame centered compositing.

4. **Sliding-Window Top-K Pool & Disk Quota Management (`top_k.py`, `storage.py`)**:
   - Scores live activity triggers by velocity ratio and keyword density, merging triggers within a configurable `EVENT_MERGE_WINDOW_SEC` (default `240s`) so sustained events upgrade in place rather than evicting distinct moments.
   - Enforces `MAX_STORAGE_MB` with optional oldest-first eviction.

5. **3-Zone Effects Compositor & Offline Trimmer (`offline_editor.py`, `tpl_instant_regret.py`)**:
   - Supports timestamp keep/cut range algebra, pre-roll hook splicing, 3-zone vertical stacking (`560px` inset + `240px` title bar + `1120px` main canvas), and FFmpeg time-domain/audio-domain effects.

---

## Project Structure

```text
.
├── config.py                 # Unified configuration, env loader, spatial presets, thresholds
├── storage.py                # Disk usage tracking and quota-based cleanup
├── banner.py                 # Pillow RGBA rounded title banner with Unicode emoji run splitting
├── subtitles.py              # ASS subtitle generator with word-level active highlight timing
├── render.py                 # Stage 1 (FFmpeg filtergraph compositing) & Stage 2 (ASS burn-in)
├── top_k.py                  # Top-K candidate pool, event merge window, and eviction
├── transcribe_deepgram.py    # Deepgram Nova REST client + local faster-whisper CPU fallback
├── facecam_calibrate.py      # OpenCV Haar cascade spatial region calibration tool
├── live_detector.py          # Asyncio IRC monitor + FFmpeg HLS ring buffer + Stage 1 + Top-K
├── harvester.py              # Configurable REST API polling adapter
├── offline_editor.py         # Offline single-file trimmer and compositor CLI
├── tpl_instant_regret.py     # 3-zone vertical compositor with complex FFmpeg effect chains
├── test_pipeline.py          # Unit & integration test suite
├── main.py                   # Unified CLI entrypoint
├── requirements.txt          # Python dependencies
└── .env.example              # Environment variables template
```

---

## Quick Start

### 1. Prerequisites

- Python 3.10+
- `ffmpeg` and `ffprobe` available on system `PATH`
- Install Python dependencies:
  ```bash
  pip install -r requirements.txt
  ```

### 2. Environment Configuration

Copy `.env.example` to `.env` and populate any optional credentials:

```ini
# Deepgram API Credentials (optional — falls back to local faster-whisper if unset)
DEEPGRAM_API_KEY=
DEEPGRAM_MODEL=nova-2

# Optional Stream Ingestion & API Adapter Configuration
STREAM_API_CLIENT_ID=
STREAM_API_CLIENT_SECRET=
STREAM_API_TOKEN_URL=
STREAM_API_BASE_URL=
IRC_HOST=
IRC_PORT=6667
STREAM_URL_TEMPLATE=
```

### 3. Verify Installation

Run the unit tests and inspect pipeline status:

```bash
python test_pipeline.py
python main.py status
```

---

## CLI Usage

### Offline Video Compositing & Trimming

```bash
# Interactive mode
python main.py edit

# Direct CLI execution
python main.py edit input.mp4 --keep 0-15 --title "Sample Overlay" --cam top_left
```

### Spatial Region Calibration

```bash
python main.py calibrate sample_video.mp4 --channel source_alpha
```

Outputs a normalized `(w_frac, h_frac, x_frac, y_frac)` tuple for `config.py`.

### Live Ingestion & Ring Buffer

```bash
python main.py live
```

### Scheduled REST API Polling

```bash
python main.py harvest --once
python main.py harvest --interval 3600
```

### Transcription Smoke Test

```bash
python main.py test-deepgram sample_video.mp4
```

---

## Configuration Reference (`config.py`)

| Parameter | Default | Purpose |
| :--- | :--- | :--- |
| `MAX_STORAGE_MB` | `2048` | Storage cap for `clips/` output directory |
| `AUTO_DELETE_OLDEST` | `True` | Evict oldest final outputs when quota is reached |
| `MAX_CLIPS_PER_HOUR` | `5` | Stage 1 render rate limit per source |
| `COOLDOWN_SEC` | `180` | Minimum seconds between triggers on the same source |
| `TOP_K_SIZE` | `3` | Maximum candidates retained per session |
| `EVENT_MERGE_WINDOW_SEC` | `240` | Window to merge consecutive triggers into the same event |
| `ROLLING_FINALIZE_HOURS` | `3.0` | Promote matured candidates every N hours |
| `BANNER_BG_COLOR` | `(114, 198, 48, 245)` | RGBA pill banner background |
| `WORDS_PER_CAPTION` | `3` | Words displayed per ASS subtitle chunk |
