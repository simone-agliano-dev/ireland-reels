"""Clean up voiceover recordings sent to your Telegram "Saved Messages".

How to use it from the phone:
  1. In Telegram open "Saved Messages" and record a voice message
     (hold the microphone button), or send an audio file there.
  2. Within the next run (hourly, or press "Run workflow" on
     .github/workflows/clean-voice.yml) a cleaned copy comes back in
     Saved Messages as an .m4a file, ready to import into CapCut.

The cleanup keeps your real voice. It only:
  - cuts rumble below 80 Hz (wind, handling noise, traffic hum),
  - removes background noise with RNNoise (a small free speech denoiser,
    built into ffmpeg), mixed at 85% so the voice does not sound robotic,
  - softens muddiness and adds a little clarity (gentle EQ),
  - tames harsh "s" sounds (de-esser),
  - evens out loud and quiet words (gentle compressor),
  - trims silence at the start and end, and shortens pauses longer
    than 1 second to 0.6 seconds,
  - sets the loudness to -16 LUFS, the usual level for Instagram Reels.

Nothing is stored: the recording is downloaded to a temporary folder,
cleaned, sent back and deleted. Only the id of the last handled message
is saved in state/voice_last_id.json.

Local test (no Telegram):  python scripts/clean_voice.py in.ogg out.m4a

Environment variables (same GitHub secrets as the watcher):
  TG_API_ID, TG_API_HASH, TG_SESSION
Optional:
  VOICE_LOOKBACK_HOURS  on the very first run, clean recordings from the
                        last N hours (default 24)
  VOICE_KEEP_PAUSES     "1" to keep pauses as recorded
  VOICE_DENOISE_MIX     0..1, how much of the denoised signal to use
                        (default 0.85; lower = more natural, more noise)
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / "state" / "voice_last_id.json"
MODEL = ROOT / "assets" / "rnnoise" / "sh.rnnn"  # RNNoise model for speech + recording noise

LOOKBACK_HOURS = float(os.environ.get("VOICE_LOOKBACK_HOURS", "24"))
KEEP_PAUSES = os.environ.get("VOICE_KEEP_PAUSES", "") == "1"
DENOISE_MIX = float(os.environ.get("VOICE_DENOISE_MIX", "0.85"))
MAX_PER_RUN = 20

TARGET_LUFS = -16.0
TARGET_TP = -1.5

# Our own replies start with this, so we never clean them again.
MARKER = "🎙️ Voce pulita"


# ---------------------------------------------------------------- audio

def cleanup_filters() -> str:
    """Everything except the final level, which needs a measuring pass first."""
    # Paths inside a filter graph need ':' and '\' escaped.
    model = str(MODEL).replace("\\", "/").replace(":", "\\:")
    chain = [
        "aresample=48000",                              # RNNoise works at 48 kHz
        "highpass=f=80:poles=2",                        # rumble, hum, handling noise
        f"arnndn=m='{model}':mix={DENOISE_MIX}",        # background noise
        "equalizer=f=250:t=q:w=1:g=-2",                 # less boxy / muddy
        "equalizer=f=3500:t=q:w=1.2:g=2",               # a bit more clarity
        "deesser=i=0.4",                                # softer "s" sounds
        # Gentle 3:1 compression evens out loud and quiet words (makeup=2 is +6 dB).
        "acompressor=threshold=-21dB:ratio=3:attack=10:release=150:makeup=2",
    ]
    return ",".join(chain)


def pause_filter() -> str:
    """Runs after loudness normalization, so speech sits near -16 LUFS and a
    fixed threshold 20 dB below it works for loud and quiet recordings alike.
    Trims the start (keeps 0.15 s of air) and turns every silence longer than
    1 s, the end included, into 0.6 s."""
    if KEEP_PAUSES:
        return ""
    return (",silenceremove=start_periods=1:start_threshold=-36dB:start_silence=0.15:window=0.1"
            ":stop_periods=-1:stop_duration=1.0:stop_threshold=-36dB:stop_silence=0.6")


def measure_loudness(src: Path, filters: str) -> dict:
    """Measure the loudness (LUFS) of the cleaned audio."""
    res = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(src), "-vn", "-ac", "1",
         "-af", f"{filters},loudnorm=print_format=json",
         "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    found = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", res.stderr)
    if not found:
        raise RuntimeError("loudnorm did not report measurements:\n" + res.stderr[-2000:])
    return json.loads(found[-1])


def clean_audio(src: Path, dst: Path) -> dict:
    """Clean src (any audio or video file) into dst (.m4a, AAC 48 kHz mono)."""
    filters = cleanup_filters()
    m = measure_loudness(src, filters)
    if m["input_i"] in ("-inf", "inf"):
        raise RuntimeError("The recording seems silent.")
    # One fixed gain for the whole recording (sounds natural, no "pumping"),
    # then a limiter catches the few peaks that would clip.
    gain = TARGET_LUFS - float(m["input_i"])
    level = f"volume={gain:.2f}dB,alimiter=limit={10 ** (TARGET_TP / 20):.3f}:attack=5:release=50:level=false"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn", "-ac", "1",
         "-af", f"{filters},{level}{pause_filter()}",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)],
        check=True,
    )
    return {"duration_in": duration(src), "duration_out": duration(dst)}


def duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return round(float(out or 0), 1)


# ------------------------------------------------------------- telegram

def is_recording(msg) -> bool:
    """A voice message or an audio file you sent, and not one of our replies."""
    if (msg.message or "").startswith(MARKER):
        return False
    if msg.voice:
        return True
    doc = msg.document
    return bool(msg.audio or (doc and (doc.mime_type or "").startswith("audio/")))


def load_last_id():
    if STATE_FILE.exists():
        return int(json.loads(STATE_FILE.read_text())["last_message_id"])
    return None


def save_last_id(msg_id: int) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps({"last_message_id": msg_id}, indent=2) + "\n")


async def run_telegram() -> int:
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.tl.types import DocumentAttributeAudio

    last_id = load_last_id()
    since = datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)
    done = 0

    async with TelegramClient(StringSession(os.environ["TG_SESSION"]),
                              int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"]) as client:
        # Collect first, then reply: our replies are new messages in the same chat.
        todo = []
        newest = last_id or 0
        if last_id is None:
            print(f"First run: looking at Saved Messages from the last {LOOKBACK_HOURS:g} h.")
            async for msg in client.iter_messages("me", limit=200):
                newest = max(newest, msg.id)
                if msg.date < since:
                    break
                todo.append(msg)
            todo.reverse()
        else:
            async for msg in client.iter_messages("me", min_id=last_id, reverse=True):
                newest = max(newest, msg.id)
                todo.append(msg)

        todo = [m for m in todo if is_recording(m)]
        print(f"{len(todo)} new recording(s).")

        for msg in todo[:MAX_PER_RUN]:
            with tempfile.TemporaryDirectory() as tmp:
                src = Path(await msg.download_media(file=tmp))
                stamp = msg.date.astimezone(timezone.utc).strftime("%Y%m%d-%H%M")
                dst = Path(tmp) / f"voce-pulita-{stamp}-{msg.id}.m4a"
                try:
                    info = clean_audio(src, dst)
                except Exception as e:  # tell Simone instead of failing silently
                    print(f"Message {msg.id}: {e}")
                    await client.send_message("me", f"{MARKER}: non sono riuscito a pulire questa registrazione ({e}).",
                                              reply_to=msg.id)
                    continue
                caption = (f"{MARKER} ({info['duration_in']:g} s → {info['duration_out']:g} s). "
                           "Salvalo e importalo in CapCut.")
                await client.send_file(
                    "me", dst, caption=caption, reply_to=msg.id, force_document=True,
                    attributes=[DocumentAttributeAudio(duration=int(info["duration_out"]),
                                                       title=dst.stem, performer="Simone")],
                )
                print(f"Message {msg.id}: cleaned, {info['duration_in']} s -> {info['duration_out']} s")
                done += 1

        # Skip past everything seen (including our own replies, sent after `newest`).
        if len(todo) <= MAX_PER_RUN:
            async for msg in client.iter_messages("me", limit=1):
                newest = max(newest, msg.id)
            save_last_id(newest)
        else:
            save_last_id(todo[MAX_PER_RUN - 1].id)
            print("More recordings left for the next run.")

    print(f"Done. {done} cleaned.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3:
        print(clean_audio(Path(sys.argv[1]), Path(sys.argv[2])))
        sys.exit(0)
    sys.exit(asyncio.run(run_telegram()))
