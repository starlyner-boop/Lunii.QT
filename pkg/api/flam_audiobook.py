"""
Audiobook -> native Flam story (Lua), imported by Lunii.QT as a "Flam plain" pack (.plain.pk).

Unlike the Lunii format (see audiobook.py), a native Flam story is a Lua program run by the Flam firmware,
which gives access to its real audio player: free seeking in a chapter with the wheel, a position saved
per chapter (resume where you stopped), a colour screen and the progress shown in the library.

Archive layout (what Lunii.QT's import_flam_plain() expects):
    uuid.bin                 16 bytes, story UUID
    main.lua                 player script (ciphered as main.lsf with the device key at import)
    info.plain               title lines (ciphered as info at import)
    version                  plain text
    img/*.lif                pictures (LIFF = Flam image format)
    sounds/*.mp3             MP3 44.1 kHz stereo, ID3v2.4 tag + Xing/LAME frame, as in the Flam stories
    sounds/*.mp3map          seek index of each MP3 (one entry per second)
"""
import os
import struct
import tempfile
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, List, Optional

from PIL import Image, ImageFilter
from PySide6.QtCore import QCoreApplication

from pkg.api import stories
from pkg.api.audiobook import (BuildAborted, Chapter, _open_cover, _run, make_cover_image, make_thumbnail,
                               synthesize, tts_available)
from pkg.api.book_texts import default_language, texts as book_texts
from pkg.api.constants import which_ffmpeg
from pkg.api.flam_audiobook_lua import make_main_lua

FLAM_VBR_QUALITY = "6"         # LAME VBR, stereo: ~100 kb/s (~45 MB per hour), like the Flam stories
SAMPLE_RATE = 44100
SAMPLES_PER_FRAME = 1152
VISUAL_SIZE = (320, 212)       # screen minus the firmware status bar
COVER_SIZE = (96, 96)
THUMB_SIZE = (104, 136)        # library thumbnail, same size as the Flam stories

_BITRATES = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]



# ---------------------------------------------------------------------------
# LIFF pictures (QOI derivative, see github.com/o-daneel/lif)
# Only the RGB565 / RGBA5658 / RUN chunks are written: simple, and already used by Lunii.QT thumbnails.
# ---------------------------------------------------------------------------
def liff_encode(img: Image.Image) -> bytes:
    img = img.convert("RGBA")
    width, height = img.size
    out = bytearray(b"liff" + width.to_bytes(4, "big") + height.to_bytes(4, "big") + b"\xA2")
    prev = (0, 255)  # (rgb565, alpha): the decoder starts with opaque black
    run = 0
    for r, g, b, a in img.getdata():
        value = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
        px = (value, a)
        if px == prev:
            run += 1
            if run == 62:
                out.append(0xC0 | (run - 1))
                run = 0
            continue
        if run:
            out.append(0xC0 | (run - 1))
            run = 0
        if a == prev[1]:
            out += bytes((0xFE, value & 0xFF, value >> 8))
        else:
            out += bytes((0xFF, value & 0xFF, value >> 8, a))
        prev = px
    if run:
        out.append(0xC0 | (run - 1))
    out += b"\x00" * 7 + b"\x01"
    return bytes(out)


def _cover_fill(cover: Optional[bytes], size) -> Image.Image:
    """Crop to fill `size`, no stretching."""
    img = _open_cover(cover)
    ratio = max(size[0] / img.width, size[1] / img.height)
    img = img.resize((max(1, round(img.width * ratio)), max(1, round(img.height * ratio))), Image.Resampling.LANCZOS)
    left, top = (img.width - size[0]) // 2, (img.height - size[1]) // 2
    return img.crop((left, top, left + size[0], top + size[1]))


def make_flam_pictures(cover: Optional[bytes], title: str) -> dict:
    """name -> LIFF bytes. Without cover, the generated title picture is used."""
    source = cover or make_cover_image(None, title)
    pictures = {}

    # small cover shown in the list and the player (whole picture, transparent margins)
    small = _open_cover(source)
    small.thumbnail(COVER_SIZE, Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", COVER_SIZE, (0, 0, 0, 0))
    canvas.paste(small, ((COVER_SIZE[0] - small.width) // 2, (COVER_SIZE[1] - small.height) // 2))
    pictures["cover.lif"] = liff_encode(canvas)

    # blurred and darkened background
    bg = _cover_fill(source, VISUAL_SIZE).filter(ImageFilter.GaussianBlur(10))
    pictures["bg.lif"] = liff_encode(Image.blend(bg, Image.new("RGB", VISUAL_SIZE, (0, 0, 0)), 0.62))

    # library thumbnail
    pictures["thumbnail.lif"] = liff_encode(_cover_fill(source, THUMB_SIZE))
    return pictures


# ---------------------------------------------------------------------------
# MP3 + seek index
# ---------------------------------------------------------------------------
def to_flam_mp3(ffmpeg: str, src: str, dst: str):
    """MP3 like the Flam stories: 44.1 kHz stereo, ID3v2.4 tag (encoder only) then a Xing/LAME info frame.
    The Flam player does not play files without them (the Lunii format needs the opposite: no tag, no Xing)."""
    _run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", src,
          "-map", "0:a:0", "-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "libmp3lame", "-q:a", FLAM_VBR_QUALITY, "-joint_stereo", "0",
          "-map_metadata", "-1", "-id3v2_version", "4", "-write_xing", "1", dst])


def mp3_frame_offsets(data: bytes) -> List[int]:
    """Offsets of the MPEG-1 Layer III 44.1 kHz frames of `data`."""
    pos = 0
    if data[:3] == b"ID3":
        size = (data[6] & 0x7F) << 21 | (data[7] & 0x7F) << 14 | (data[8] & 0x7F) << 7 | (data[9] & 0x7F)
        pos = 10 + size + (10 if data[5] & 0x10 else 0)
    offsets = []
    while pos + 4 <= len(data):
        h1, h2 = data[pos + 1], data[pos + 2]
        if data[pos] != 0xFF or (h1 & 0xFE) != 0xFA:       # sync + MPEG-1 + Layer III
            pos += 1
            continue
        bitrate, rate, padding = h2 >> 4, (h2 >> 2) & 3, (h2 >> 1) & 1
        if bitrate in (0, 15) or rate != 0:                  # rate index 0 = 44.1 kHz
            pos += 1
            continue
        offsets.append(pos)
        pos += 144000 * _BITRATES[bitrate] // SAMPLE_RATE + padding
    return offsets


def make_mp3map(data: bytes) -> bytes:
    """Seek index of the Flam stories:
    u32 total, then (u32 byte offset, u32 time) for the first frame starting at or after each second.
    Time unit = samples x 2 (checked against the .mp3map files of the Flam stories)."""
    offsets = mp3_frame_offsets(data)
    if not offsets:
        raise RuntimeError("no MP3 frame found")
    entries = bytearray()
    second = 0
    for index, offset in enumerate(offsets):
        samples = index * SAMPLES_PER_FRAME
        if samples >= second * SAMPLE_RATE:
            entries += struct.pack("<II", offset, samples * 2)
            second += 1
    return struct.pack("<I", len(offsets) * SAMPLES_PER_FRAME * 2) + bytes(entries)


def mp3_duration(data: bytes) -> float:
    # the first frame is the Xing/LAME info frame: it holds no audio
    return max(0, len(mp3_frame_offsets(data)) - 1) * SAMPLES_PER_FRAME / SAMPLE_RATE


# ---------------------------------------------------------------------------
# pack builder
# ---------------------------------------------------------------------------
def build_flam_audiobook_pack(title: str,
                              chapters: List[Chapter],
                              out_path: str,
                              cover: Optional[bytes] = None,
                              description: str = "",
                              announce: bool = True,
                              progress: Optional[Callable[[int, int, str], None]] = None,
                              abort: Optional[Callable[[], bool]] = None,
                              language: str = "",
                              **_ignored) -> str:
    """Builds the .plain.pk archive, returns its path. progress(step, total, message)."""
    if not chapters:
        raise ValueError(QCoreApplication.translate("Audiobook", "No chapter to convert"))
    ffmpeg = which_ffmpeg()
    if not ffmpeg:
        raise RuntimeError(QCoreApplication.translate("Audiobook", "FFMPEG not found: it is required to convert the audio files."))

    def report(step, total, msg):
        if progress:
            progress(step, total, msg)
        if abort and abort():
            raise BuildAborted()

    language = language or default_language()
    words = book_texts(language)
    story_uuid = uuid.uuid4()
    total = len(chapters) + 3
    with tempfile.TemporaryDirectory(prefix="flam_audiobook_") as tmp:
        sounds = {}   # name in sounds/ -> local path

        # --- pictures
        report(0, total, QCoreApplication.translate("Audiobook", "Creating pictures..."))
        pictures = make_flam_pictures(cover, title)

        # --- voice announcements
        report(1, total, QCoreApplication.translate("Audiobook", "Creating voice announcements..."))
        menu_audio, chapter_audio = {}, [None] * len(chapters)
        if announce and tts_available():
            menu_texts = {"title": title, "resume": words["resume"], "from_start": words["from_start"],
                          "start": words["start"], "chapters": words["chapters"]}
            texts = list(menu_texts.values()) + [c.name for c in chapters]
            names = [f"{k}.mp3" for k in menu_texts] + [f"name_{i + 1:03d}.mp3" for i in range(len(chapters))]
            try:
                wavs = [(t, os.path.join(tmp, f"tts_{i}.wav")) for i, t in enumerate(texts)]
                synthesize(wavs, tmp, language)
                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(lambda a: to_flam_mp3(ffmpeg, a[0][1], os.path.join(tmp, a[1])), zip(wavs, names)))
                for name in names:
                    sounds[name] = os.path.join(tmp, name)
                menu_audio = {k: f"{k}.mp3" for k in menu_texts}
                chapter_audio = names[len(menu_texts):]
            except Exception:
                pass

        # --- chapters
        names = [f"chapter_{i + 1:03d}.mp3" for i in range(len(chapters))]
        report(2, total, QCoreApplication.translate("Audiobook", "Converting audio {}/{}...").format(0, len(chapters)))
        with ThreadPoolExecutor(max_workers=max(1, min(4, os.cpu_count() or 1))) as pool:
            futures = [pool.submit(to_flam_mp3, ffmpeg, ch.path, os.path.join(tmp, name)) for ch, name in zip(chapters, names)]
            for done, (fut, ch) in enumerate(zip(futures, chapters), start=1):
                try:
                    fut.result()
                except Exception as e:
                    for f in futures:
                        f.cancel()
                    raise RuntimeError(QCoreApplication.translate("Audiobook", "Unable to convert '{}':").format(Path(ch.path).name) + f"\n{e}")
                report(2 + done, total, QCoreApplication.translate("Audiobook", "Converting audio {}/{}...").format(done, len(chapters)))
        durations = []
        for name in names:
            path = os.path.join(tmp, name)
            sounds[name] = path
            with open(path, "rb") as fp:
                durations.append(round(mp3_duration(fp.read()), 1))

        # --- script
        book = {
            "title": title,
            "cover": "cover.lif",
            "background": "bg.lif",
            "audio": menu_audio,
            "texts": {k: words[k] for k in ("chapter_of", "chapter_at", "resume", "from_start", "start",
                                              "chapters", "listened", "paused")},
            "chapters": [{"name": ch.name, "audio": name, "duration": dur, "announce": ann}
                         for ch, name, dur, ann in zip(chapters, names, durations, chapter_audio)],
        }
        main_lua = make_main_lua(book)

        # --- archive
        report(total - 1, total, QCoreApplication.translate("Audiobook", "Writing archive..."))
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr(stories.FILE_UUID, story_uuid.bytes)
            zf.writestr("main.lua", main_lua.encode("utf-8"))
            zf.writestr("info.plain", f"{title}\n{title}\n0\n{title}".encode("utf-8"))
            zf.writestr("version", b"1")
            for name, data in pictures.items():
                zf.writestr(f"img/{name}", data)
            for name, path in sounds.items():
                with open(path, "rb") as fp:
                    data = fp.read()
                zf.writestr(f"sounds/{name}", data)
                zf.writestr(f"sounds/{name}map", make_mp3map(data))

        # name and picture in Lunii.QT's story list
        try:
            stories.thirdparty_db_add_story(story_uuid, title, description or title)
            stories.thirdparty_db_add_thumb(story_uuid, make_thumbnail(cover, title))
        except Exception:
            pass
        report(total, total, QCoreApplication.translate("Audiobook", "Pack created"))

    return out_path
