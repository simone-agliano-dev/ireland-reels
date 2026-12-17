"""Render a rough-cut Reel from a spec in reels/*.json and send it to Telegram.

Usage:
  python scripts/render_reel.py reels/2026-11-29-trad-session.json
  python scripts/render_reel.py SPEC --clips-dir DIR --no-send   (local test)

The spec lists the cuts in order (clip = Telegram message id, start/end in
seconds of that clip, optional on-screen text) and the audio pieces, played
one after the other (optional "volume", 1.0 = as recorded). If "audio" is missing, each cut keeps its own sound.
A cut can also be a photo (a photo message id): it is shown for end - start
seconds with a slow zoom, and is silent unless other sound covers it.
An optional "voice" ({"file": "reels/audio/x.m4a", "at": 0.3}) lays a recorded
voiceover on top, starting "at" seconds in; the other sound is turned down
("duck", default 0.2) while the voice plays.

The needed clips are downloaded from Telegram to a temporary folder, cut,
scaled to 1080x1920, joined, and the finished MP4 is sent to your Telegram
"Saved Messages" with the caption. Nothing is kept afterwards.

Needs ffmpeg, and for Telegram: TG_API_ID, TG_API_HASH, TG_SESSION, TG_CHANNEL.
"""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

W, H, FPS = 1080, 1920, 30
FONT_SIZE = 66
LINE_CHARS = 22          # wrap on-screen text at about this many characters
TEXT_Y = 0.24            # top of the text block, as a share of the height (clear of Instagram's UI)
TEXT_FADE = 0.25         # seconds for the text to fade in
AUDIO_EDGE = 0.04        # tiny fade at each audio join, so joins don't click
END_FADE = 1.2           # audio fade-out at the end
VOICE_DUCK = 0.2         # level of the clip sound under the voiceover
DUCK_RAMP = 0.3          # seconds to fade the clip sound down and back up
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
ZOOM = 0.06              # photos zoom in by this much over their time on screen


def is_image(path: Path) -> bool:
    return path.suffix.lower() in IMAGE_SUFFIXES


def run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True)


def find_font() -> str:
    for f in FONT_CANDIDATES:
        if Path(f).exists():
            return f
    out = subprocess.run(["fc-match", "-f", "%{file}", "sans:bold"], capture_output=True, text=True)
    if out.returncode == 0 and out.stdout:
        return out.stdout
    sys.exit("No font found for on-screen text (install fonts-dejavu-core).")


def text_filters(text: str, dur: float, workdir: Path, idx: int, font: str) -> list[str]:
    """One drawtext per line, so every line is centred. Text sits on a soft dark box."""
    lines = textwrap.wrap(text, LINE_CHARS) or [text]
    # Balance the lines, so there's no single word left alone on the last one.
    for width in range(len(text) // len(lines), LINE_CHARS):
        if len(textwrap.wrap(text, width)) == len(lines):
            lines = textwrap.wrap(text, width)
            break
    line_h = int(FONT_SIZE * 1.45)
    filters = []
    alpha = f"if(lt(t,{TEXT_FADE}),t/{TEXT_FADE},1)"
    for n, line in enumerate(lines):
        f = workdir / f"text_{idx}_{n}.txt"
        f.write_text(line)  # textfile= avoids escaping quotes and colons
        y = int(H * TEXT_Y) + n * line_h
        filters.append(
            f"drawtext=fontfile='{font}':textfile='{f}':fontsize={FONT_SIZE}:fontcolor=white"
            f":box=1:boxcolor=black@0.45:boxborderw=18:x=(w-text_w)/2:y={y}"
            f":alpha='{alpha}':enable='lt(t,{dur:.3f})'"
        )
    return filters


def render_cut(src: Path, cut: dict, out: Path, workdir: Path, idx: int, font: str) -> float:
    start, end = float(cut["start"]), float(cut["end"])
    dur = end - start
    vf = [
        f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos",
        f"crop={W}:{H}",
        f"fps={FPS}",
        "setsar=1",
        "format=yuv420p",
    ]
    if is_image(src):
        # Fill the frame (2x size, so the zoom is smooth), then zoom in slowly.
        frames = max(int(round(dur * FPS)), 1)
        vf = [
            f"scale={2 * W}:{2 * H}:force_original_aspect_ratio=increase:flags=lanczos",
            f"crop={2 * W}:{2 * H}",
            f"zoompan=z='1+{ZOOM}*on/{frames}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2'"
            f":d={frames}:s={W}x{H}:fps={FPS}",
            "setsar=1",
            "format=yuv420p",
        ]
        inp = ["-loop", "1", "-framerate", str(FPS), "-i", str(src)]
    else:
        inp = ["-ss", f"{start:.3f}", "-i", str(src)]
    if cut.get("text"):
        vf += text_filters(cut["text"], dur, workdir, idx, font)
    run(["ffmpeg", "-v", "error", "-y", *inp, "-t", f"{dur:.3f}",
         "-vf", ",".join(vf), "-an", "-c:v", "libx264", "-preset", "medium", "-crf", "18",
         "-pix_fmt", "yuv420p", "-r", str(FPS), str(out)])
    return dur


def render_audio(pieces: list[dict], paths: dict, total: float, out: Path) -> None:
    """Join the audio pieces end to end, with a soft fade at each join and at the end."""
    inputs, chains, labels = [], [], []
    for i, p in enumerate(pieces):
        s, e = float(p["start"]), float(p["end"])
        d = e - s
        src = paths[p["clip"]]
        if is_image(src):
            # A photo has no sound: use silence of the same length.
            inputs += ["-f", "lavfi", "-t", f"{e:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        else:
            inputs += ["-i", str(src)]
        chains.append(
            f"[{i}:a]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS,"
            f"aformat=sample_rates=48000:channel_layouts=stereo,"
            f"volume={float(p.get('volume', 1.0))},"
            f"afade=t=in:d={AUDIO_EDGE},afade=t=out:st={max(d - AUDIO_EDGE, 0):.3f}:d={AUDIO_EDGE}[a{i}]"
        )
        labels.append(f"[a{i}]")
    graph = ";".join(chains) + ";" + "".join(labels) + f"concat=n={len(pieces)}:v=0:a=1,"
    # Pad or trim to exactly the video length, then fade out.
    graph += (f"apad,atrim=0:{total:.3f},afade=t=out:st={max(total - END_FADE, 0):.3f}:d={END_FADE},"
              f"loudnorm=I=-14:TP=-1.5:LRA=11[out]")
    run(["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", graph, "-map", "[out]",
         "-c:a", "aac", "-b:a", "192k", "-ar", "48000", str(out)])


def add_voice(bed: Path, voice: dict, total: float, out: Path) -> None:
    """Mix a voiceover over the bed, turning the bed down while the voice plays."""
    vfile = Path(voice["file"])
    at = float(voice.get("at", 0.0))
    vdur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                 "-of", "csv=p=0", str(vfile)],
                                capture_output=True, text=True, check=True).stdout.strip())
    duck = float(voice.get("duck", VOICE_DUCK))
    a, b, r = at, at + vdur, DUCK_RAMP
    # Bed gain: 1 outside the voice, `duck` during it, with linear ramps either side.
    g = (f"if(lt(t,{a - r:.3f}),1,if(lt(t,{a:.3f}),1-(1-{duck})*(t-{a - r:.3f})/{r},"
         f"if(lt(t,{b:.3f}),{duck},if(lt(t,{b + r:.3f}),{duck}+(1-{duck})*(t-{b:.3f})/{r},1))))")
    delay = int(round(at * 1000))
    graph = (f"[0:a]volume='{g}':eval=frame[bed];"
             f"[1:a]aformat=sample_rates=48000:channel_layouts=stereo,"
             f"volume={float(voice.get('volume', 1.0))},adelay={delay}|{delay}[v];"
             f"[bed][v]amix=inputs=2:duration=first:normalize=0,"
             f"atrim=0:{total:.3f},alimiter=limit=0.89:level=false[out]")
    run(["ffmpeg", "-v", "error", "-y", "-i", str(bed), "-i", str(vfile), "-filter_complex", graph,
         "-map", "[out]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", str(out)])
    print(f"Voiceover {vfile.name}: {at:.1f}-{b:.1f} s")


def own_audio_pieces(cuts: list[dict]) -> list[dict]:
    return [{"clip": c["clip"], "start": c["start"], "end": c["end"]} for c in cuts]


def render(spec: dict, paths: dict, workdir: Path, out: Path) -> float:
    font = find_font()
    parts, total = [], 0.0
    for i, cut in enumerate(spec["cuts"]):
        part = workdir / f"cut_{i:02d}.mp4"
        total += render_cut(paths[cut["clip"]], cut, part, workdir, i, font)
        parts.append(part)
        print(f"Cut {i + 1}: clip {cut['clip']} {cut['start']}-{cut['end']} s")

    listing = workdir / "parts.txt"
    listing.write_text("".join(f"file '{p}'\n" for p in parts))
    video = workdir / "video.mp4"
    run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
         "-c", "copy", str(video)])

    pieces = spec.get("audio") or own_audio_pieces(spec["cuts"])
    audio_len = sum(float(p["end"]) - float(p["start"]) for p in pieces)
    if abs(audio_len - total) > 0.3:
        print(f"Note: audio pieces last {audio_len:.1f} s, video {total:.1f} s. Audio is padded or trimmed.")
    audio = workdir / "audio.m4a"
    render_audio(pieces, paths, total, audio)
    if spec.get("voice"):
        mixed = workdir / "audio_voice.m4a"
        add_voice(audio, spec["voice"], total, mixed)
        audio = mixed

    run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-i", str(audio), "-map", "0:v", "-map", "1:a",
         "-c", "copy", "-t", f"{total:.3f}", "-movflags", "+faststart", str(out)])
    print(f"Rendered {out.name}: {total:.1f} s, {out.stat().st_size / 1e6:.1f} MB")
    return total


def needed_clips(spec: dict) -> list[int]:
    ids = [c["clip"] for c in spec["cuts"]] + [p["clip"] for p in spec.get("audio") or []]
    return sorted(set(int(i) for i in ids))


def check_trims(spec: dict, paths: dict) -> None:
    for item in spec["cuts"] + (spec.get("audio") or []):
        if is_image(paths[item["clip"]]):
            continue
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "csv=p=0", str(paths[item["clip"]])],
                             capture_output=True, text=True, check=True).stdout
        length = float(out.strip())
        if not 0 <= item["start"] < item["end"] <= length + 0.05:
            sys.exit(f"Clip {item['clip']} is {length:.2f} s; trim {item['start']}-{item['end']} doesn't fit.")


def telegram_client():
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    return TelegramClient(StringSession(os.environ["TG_SESSION"]),
                          int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])


async def download(client, ids: list[int], folder: Path) -> dict:
    channel_ref = os.environ["TG_CHANNEL"]
    channel = await client.get_entity(int(channel_ref) if channel_ref.lstrip("-").isdigit() else channel_ref)
    paths = {}
    for msg in await client.get_messages(channel, ids=ids):
        if msg is None or not msg.media:
            continue
        p = await msg.download_media(file=str(folder / f"{msg.id}"))
        paths[msg.id] = Path(p)
        print(f"Downloaded clip {msg.id}")
    missing = [i for i in ids if i not in paths]
    if missing:
        sys.exit(f"Couldn't download clips {missing} from Telegram.")
    return paths


async def send(client, video: Path, spec: dict, duration: float) -> None:
    from telethon.tl.types import DocumentAttributeVideo
    caption = f"**{spec['title']}** (rough cut)\n\n{spec.get('caption', '')}".strip()
    await client.send_file(
        "me", str(video), caption=caption[:1024], parse_mode="md", supports_streaming=True,
        attributes=[DocumentAttributeVideo(duration=round(duration), w=W, h=H, supports_streaming=True)],
    )
    print("Sent to Saved Messages.")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("spec")
    ap.add_argument("--clips-dir", help="use local files <id>.mp4 instead of Telegram")
    ap.add_argument("--no-send", action="store_true")
    ap.add_argument("--out", help="also keep the MP4 at this path")
    args = ap.parse_args()

    spec_path = Path(args.spec)
    spec = json.loads(spec_path.read_text())
    ids = needed_clips(spec)

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        out = tmp / f"{spec_path.stem}.mp4"
        if args.clips_dir:
            paths = {i: next(Path(args.clips_dir).glob(f"{i}.*")) for i in ids}
            check_trims(spec, paths)
            duration = render(spec, paths, tmp, out)
            if not args.no_send:
                async with telegram_client() as client:
                    await send(client, out, spec, duration)
        else:
            async with telegram_client() as client:
                paths = await download(client, ids, tmp)
                check_trims(spec, paths)
                duration = render(spec, paths, tmp, out)
                if not args.no_send:
                    await send(client, out, spec, duration)
        if args.out:
            shutil.copy(out, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
