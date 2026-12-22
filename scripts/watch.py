"""Pull new videos from a Telegram channel and keep only small metadata.

For every new video in the channel this script (photos get one small JPEG and
meta.json with "kind": "photo"):
  1. downloads it to a temporary folder,
  2. reads duration / resolution with ffprobe,
  3. saves a few small preview frames,
  4. writes clips/<message_id>/meta.json with a link back to Telegram,
  5. deletes the video.

The originals stay in Telegram. Nothing large is stored in the repo.

Environment variables (GitHub Actions secrets):
  TG_API_ID, TG_API_HASH  from https://my.telegram.org
  TG_SESSION              string printed by scripts/login.py
  TG_CHANNEL              channel username (e.g. my_ireland_clips) or numeric id
Optional:
  MAX_PER_RUN             max videos to process per run (default 15)
  FRAMES_PER_CLIP         preview frames per clip (default 4)
  WHISPER_MODEL           speech-to-text model (default "large-v3-turbo")
  WHISPER_LANGUAGE        spoken language code (default "it"; empty = detect)

Words listed in transcribe_prompt.txt (places, names) help the speech
recognizer spell them right. Edit that file to add your own.

To fix a transcript by hand, set "transcript_fixed" in the clip's meta.json.
The watcher never changes it, and the weekly task uses it instead.

Clips saved before transcripts existed (transcript is null) are re-downloaded
from Telegram once and transcribed.
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from datetime import timezone
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession

ROOT = Path(__file__).resolve().parent.parent
CLIPS_DIR = ROOT / "clips"
STATE_FILE = ROOT / "state" / "last_message_id.json"

MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "15"))
PHOTO_LOOKBACK = 60       # recent messages checked for photos not saved yet
FRAMES_PER_CLIP = int(os.environ.get("FRAMES_PER_CLIP", "4"))
FRAME_WIDTH = 480
WHISPER_MODEL = os.environ.get("WHISPER_MODEL") or "large-v3-turbo"
WHISPER_LANGUAGE = os.environ.get("WHISPER_LANGUAGE", "it").strip() or None
PROMPT_FILE = ROOT / "transcribe_prompt.txt"
# Clips transcribed with different settings are re-transcribed once.
TRANSCRIBER = f"{WHISPER_MODEL}/{WHISPER_LANGUAGE or 'auto'}/v2"

_whisper = None


def load_last_id() -> int:
    if STATE_FILE.exists():
        return int(json.loads(STATE_FILE.read_text())["last_message_id"])
    return 0


def save_last_id(msg_id: int) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps({"last_message_id": msg_id}, indent=2) + "\n")


def is_video(msg) -> bool:
    if msg.video:
        return True
    doc = msg.document
    return bool(doc and (doc.mime_type or "").startswith("video/"))


def is_photo(msg) -> bool:
    if msg.photo:
        return True
    doc = msg.document
    return bool(doc and (doc.mime_type or "").startswith("image/"))


def save_photo(path: Path, out_dir: Path) -> dict:
    """Keep one small JPEG of a photo (like a video frame) and its size."""
    out_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(path), "-frames:v", "1",
         "-vf", f"scale={FRAME_WIDTH}:-2", "-q:v", "5", str(out_dir / "frame_1.jpg")],
        check=True,
    )
    data = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(path)],
        capture_output=True, text=True, check=True).stdout)
    s = next((x for x in data.get("streams", []) if x.get("codec_type") == "video"), {})
    w, h = s.get("width"), s.get("height")
    orientation = None
    if w and h:
        orientation = "vertical" if h > w else "horizontal" if w > h else "square"
    return {"kind": "photo", "width": w, "height": h, "orientation": orientation,
            "size_mb": round(path.stat().st_size / 1_000_000, 1)}


async def add_photo(client, channel, msg) -> None:
    clip_dir = CLIPS_DIR / str(msg.id)
    with tempfile.TemporaryDirectory() as tmp:
        print(f"Downloading photo {msg.id} ...")
        photo_path = Path(await msg.download_media(file=tmp))
        info = save_photo(photo_path, clip_dir / "frames")
    write_meta(clip_dir, {
        "message_id": msg.id,
        "telegram_link": message_link(channel, msg.id),
        "posted_at": msg.date.astimezone(timezone.utc).isoformat(),
        "caption": msg.message or "",
        **info,
        "frames": ["frames/frame_1.jpg"],
        "tags": None,
        "used_in_reel": None,
    })
    print(f"  saved clips/{msg.id}: photo {info['orientation']}")


async def backfill_photos(client, channel, budget: int) -> int:
    """Photos skipped before photo support (the last PHOTO_LOOKBACK messages)."""
    done = 0
    async for msg in client.iter_messages(channel, limit=PHOTO_LOOKBACK):
        if done >= budget:
            break
        if is_photo(msg) and not (CLIPS_DIR / str(msg.id) / "meta.json").exists():
            await add_photo(client, channel, msg)
            done += 1
    return done


def message_link(channel, msg_id: int) -> str:
    username = getattr(channel, "username", None)
    if username:
        return f"https://t.me/{username}/{msg_id}"
    return f"https://t.me/c/{channel.id}/{msg_id}"


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    data = json.loads(out)
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    has_audio = any(s.get("codec_type") == "audio" for s in data.get("streams", []))
    width, height = video.get("width"), video.get("height")
    # Phones often store portrait video as landscape + a rotation tag.
    rotation = 0
    for side in video.get("side_data_list", []) or []:
        if "rotation" in side:
            rotation = abs(int(side["rotation"]))
    if rotation in (90, 270) and width and height:
        width, height = height, width
    duration = float(data.get("format", {}).get("duration") or 0)
    orientation = None
    if width and height:
        orientation = "vertical" if height > width else "horizontal" if width > height else "square"
    return {
        "duration_s": round(duration, 2),
        "width": width,
        "height": height,
        "orientation": orientation,
        "has_audio": has_audio,
        "size_mb": round(path.stat().st_size / 1_000_000, 1),
    }


def extract_frames(path: Path, duration: float, out_dir: Path) -> list[str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    names = []
    for i in range(FRAMES_PER_CLIP):
        # Evenly spaced, skipping the very start and end.
        t = duration * (i + 1) / (FRAMES_PER_CLIP + 1) if duration else 0
        name = f"frame_{i + 1}.jpg"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(path),
             "-frames:v", "1", "-vf", f"scale={FRAME_WIDTH}:-2", "-q:v", "5",
             str(out_dir / name)],
            check=True,
        )
        names.append(name)
    return names


def load_audio(path: Path):
    """Decode the audio track to 16 kHz mono float32 with ffmpeg.

    We decode ourselves instead of letting faster-whisper use PyAV, because
    newer PyAV releases broke faster-whisper's audio loading.
    """
    import numpy as np
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000",
         "-f", "s16le", "-"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def _words(text: str) -> list[str]:
    import re
    return re.findall(r"\w+", text.lower())


# Phrases Whisper is known to invent on music or silence (learned from TV subtitles).
KNOWN_INVENTED = (
    "sous-titrage", "sottotitoli", "amara.org", "thank you for watching",
    "thanks for watching", "grazie per la visione", "grazie per l'ascolto",
    "iscriviti al canale", "untertitel",
)


def looks_invented(seg, text: str, prompt_words: set) -> bool:
    """Whisper sometimes "hears" words on silence or music. Drop those segments."""
    if any(p in text.lower() for p in KNOWN_INVENTED):
        return True
    if seg.no_speech_prob > 0.6 and seg.avg_logprob < -0.5:
        return True
    if seg.avg_logprob < -1.0 or seg.compression_ratio > 2.4:
        return True
    words = _words(text)
    # Only words from the vocabulary prompt: the prompt leaking, not real speech.
    if words and all(w in prompt_words for w in words):
        return True
    return False


def transcribe(path: Path, has_audio: bool) -> dict:
    """Speech-to-text with faster-whisper. Returns text, language and timed segments."""
    global _whisper
    empty = {"text": "", "language": None, "segments": [], "model": TRANSCRIBER}
    if not has_audio:
        return empty
    if _whisper is None:
        from faster_whisper import WhisperModel  # heavy import, only when needed
        _whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    audio = load_audio(path)
    if audio.size == 0:
        return empty
    prompt = PROMPT_FILE.read_text().strip() if PROMPT_FILE.exists() else None
    segments, info = _whisper.transcribe(
        audio,
        language=WHISPER_LANGUAGE,
        initial_prompt=prompt or None,
        beam_size=5,
        vad_filter=True,
        condition_on_previous_text=False,  # fewer repeated or invented lines
    )
    prompt_words = set(_words(prompt or ""))
    segs = []
    for seg in segments:
        text = seg.text.strip()
        if not text or looks_invented(seg, text, prompt_words):
            continue
        segs.append({"start": round(seg.start, 1), "end": round(seg.end, 1), "text": text})
    return {
        "text": " ".join(s["text"] for s in segs),
        "language": info.language if segs else None,
        "segments": segs,
        "model": TRANSCRIBER,
    }


def write_meta(clip_dir: Path, meta: dict) -> None:
    clip_dir.mkdir(parents=True, exist_ok=True)
    (clip_dir / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n")


async def backfill_transcripts(client, channel, budget: int) -> int:
    """Transcribe clips with no transcript, or one made with older settings."""
    pending = []
    # Newest first: those matter most for the next Reel ideas.
    for meta_file in sorted(CLIPS_DIR.glob("*/meta.json"), key=lambda f: -int(f.parent.name)):
        meta = json.loads(meta_file.read_text())
        if meta.get("kind") == "photo":
            continue
        t = meta.get("transcript")
        if t is None or (t.get("model") != TRANSCRIBER and not t.get("note")):
            pending.append((meta_file.parent, meta))
    done = 0
    for clip_dir, meta in pending[:budget]:
        msg = await client.get_messages(channel, ids=meta["message_id"])
        if msg is None or not is_video(msg):
            meta["transcript"] = {"text": "", "language": None, "segments": [], "note": "message missing"}
        else:
            with tempfile.TemporaryDirectory() as tmp:
                print(f"Re-transcribing message {msg.id} with {TRANSCRIBER} ...")
                video_path = Path(await msg.download_media(file=tmp))
                meta["transcript"] = transcribe(video_path, meta.get("has_audio", True))
        write_meta(clip_dir, meta)
        done += 1
    return done


async def main() -> int:
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    session = os.environ["TG_SESSION"]
    channel_ref = os.environ["TG_CHANNEL"].strip()
    if channel_ref.lstrip("-").isdigit():
        channel_ref = int(channel_ref)

    last_id = load_last_id()
    processed = 0

    async with TelegramClient(StringSession(session), api_id, api_hash) as client:
        channel = await client.get_entity(channel_ref)
        print(f"Channel: {getattr(channel, 'title', channel_ref)} | resuming after message {last_id}")

        async for msg in client.iter_messages(channel, min_id=last_id, reverse=True):
            if processed >= MAX_PER_RUN:
                print(f"Reached MAX_PER_RUN={MAX_PER_RUN}; the rest will be picked up next run.")
                break

            if is_video(msg):
                clip_dir = CLIPS_DIR / str(msg.id)
                with tempfile.TemporaryDirectory() as tmp:
                    print(f"Downloading message {msg.id} ...")
                    video_path = Path(await msg.download_media(file=tmp))
                    info = probe(video_path)
                    frames = extract_frames(video_path, info["duration_s"], clip_dir / "frames")
                    transcript = transcribe(video_path, info["has_audio"])
                # Temp folder (and the video) is deleted here.

                meta = {
                    "message_id": msg.id,
                    "telegram_link": message_link(channel, msg.id),
                    "posted_at": msg.date.astimezone(timezone.utc).isoformat(),
                    "caption": msg.message or "",
                    **info,
                    "frames": [f"frames/{f}" for f in frames],
                    "transcript": transcript,
                    # Filled in by the weekly Claude task (see REEL_TASK.md).
                    "tags": None,
                    "used_in_reel": None,
                }
                write_meta(clip_dir, meta)
                processed += 1
                print(f"  saved clips/{msg.id}: {info['duration_s']}s {info['orientation']}")

            elif is_photo(msg):
                await add_photo(client, channel, msg)
                processed += 1

            # Advance past every message (videos or not) so we never re-scan it.
            last_id = msg.id
            save_last_id(last_id)

        if processed < MAX_PER_RUN:
            processed += await backfill_photos(client, channel, MAX_PER_RUN - processed)
        if processed < MAX_PER_RUN:
            backfilled = await backfill_transcripts(client, channel, MAX_PER_RUN - processed)
            if backfilled:
                print(f"Backfilled {backfilled} transcript(s).")

    print(f"Done. {processed} new video(s) or photo(s).")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
