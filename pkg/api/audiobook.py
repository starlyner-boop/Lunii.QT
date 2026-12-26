"""
Audiobook -> STUdio pack builder.

Turns a list of MP3 chapters + a cover image into a STUdio archive (story.json + assets/)
that Lunii.QT can import on a Lunii or a Flam (firmware v2.x).

Pack structure (what the child sees on the device):

    [Cover]  title announced          --OK-->  ["Choose a chapter" announced, then automatically:]
    [Chapter menu]  wheel = pick a chapter, each one announced  --OK-->  [Chapter N playing]
    [Chapter N playing]  end of audio  -->  Chapter N+1 (autoplay)   (last one -> back to menu)
                         HOME          -->  Chapter menu, positioned on chapter N

Like official Lunii packs, the chapter menu is always entered through a stage without picture that plays
a short sound and goes on by itself (CTRL_INTRO): the Flam ignores the wheel when a multi-choice list is
entered straight from the cover or from HOME.

Seeking inside a chapter (seek_step > 0):
    The Lunii format has no "seek" command, so each chapter is cut into slices of `seek_step`
    seconds. All slices of a chapter belong to the same action node and have the wheel enabled:
    turning the wheel while listening jumps to the previous / next slice (rewind / fast forward),
    and each slice shows a picture with the position in the chapter. At the end of a slice the next
    one starts automatically, so listening is continuous.
"""
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Callable, List, Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from PySide6.QtCore import QCoreApplication, QLocale

from pkg.api.book_texts import default_language, texts as book_texts
from pkg.api.constants import which_ffmpeg

SCREEN_SIZE = (320, 240)
AUDIO_EXT = (".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".opus", ".wav", ".flac", ".wma")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".bmp", ".webp", ".gif")
COVER_NAMES = ("cover", "folder", "front", "couverture", "albumart")

CTRL_COVER = {"wheel": True, "ok": True, "home": False, "pause": False, "autoplay": False}
# "Pass-through" stage (no picture, plays a short sound then goes on by itself). Official Lunii packs never
# enter a multi-choice list straight from the cover or from HOME: they always go through such a stage.
# The Flam needs it, otherwise the wheel does not move inside the chapter menu.
CTRL_INTRO = {"wheel": False, "ok": True, "home": True, "pause": False, "autoplay": True}
CTRL_MENU = {"wheel": True, "ok": True, "home": True, "pause": False, "autoplay": False}
CTRL_PLAY = {"wheel": False, "ok": False, "home": True, "pause": True, "autoplay": True}
CTRL_SEEK = {"wheel": True, "ok": False, "home": True, "pause": True, "autoplay": True}

SEEK_STEPS = (0, 30, 60, 120, 180, 300)   # seconds, 0 = no seeking (one file per chapter)
DEFAULT_SEEK_STEP = 60
MIN_LAST_SLICE = 15                       # a shorter remainder is merged into the previous slice


class BuildAborted(Exception):
    pass


@dataclass
class Chapter:
    path: str
    name: str


# ---------------------------------------------------------------------------
# helpers used by the UI
# ---------------------------------------------------------------------------
def natural_key(text: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def _strip_track_number(text: str) -> str:
    # "02 - Chapitre 1" -> "Chapitre 1", but keeps "1984" or "3 petits cochons"
    return re.sub(r"^\s*\d{2,}[\s._\-–)]+(?=\S)|^\s*\d+\s*[._\-–)]+\s*(?=\S)", "", text).replace("_", " ").strip()


def guess_chapter_name(path: str, index: int) -> str:
    """ID3/MP4 title tag if any, else a cleaned-up file name."""
    try:
        from mutagen import File as MutagenFile
        tags = MutagenFile(path, easy=True)
        if tags and tags.get("title"):
            title = _strip_track_number(str(tags.get("title")[0]))
            if title:
                return title
    except Exception:
        pass

    cleaned = _strip_track_number(Path(path).stem)
    return cleaned if cleaned else default_chapter_name(index)


def default_chapter_name(index: int) -> str:
    return QCoreApplication.translate("Audiobook", "Chapter {}").format(index)


def guess_book_title(paths: List[str]) -> str:
    if not paths:
        return ""
    try:
        from mutagen import File as MutagenFile
        tags = MutagenFile(paths[0], easy=True)
        if tags and tags.get("album"):
            return str(tags.get("album")[0]).strip()
    except Exception:
        pass
    return Path(paths[0]).parent.name


def find_cover(paths: List[str]) -> Optional[bytes]:
    """Looks for cover.jpg/folder.jpg next to the files, then for embedded artwork."""
    if not paths:
        return None
    folder = Path(paths[0]).parent
    candidates = sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_EXT)
    for p in candidates:
        if p.stem.lower() in COVER_NAMES:
            return p.read_bytes()
    if len(candidates) == 1:
        return candidates[0].read_bytes()

    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(paths[0])
        if audio is not None and audio.tags is not None:
            for key in audio.tags.keys():
                if key.startswith("APIC"):
                    return audio.tags[key].data
            if "covr" in audio.tags:
                return bytes(audio.tags["covr"][0])
        if hasattr(audio, "pictures") and audio.pictures:
            return audio.pictures[0].data
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# images
# ---------------------------------------------------------------------------
def _font(size: int, bold=True):
    names = ["segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"] if bold else ["segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"]
    for name in names:
        for folder in ["C:/Windows/Fonts", "/usr/share/fonts/truetype/dejavu", "/Library/Fonts", ""]:
            try:
                return ImageFont.truetype(os.path.join(folder, name) if folder else name, size)
            except OSError:
                continue
    return ImageFont.load_default(size)


def _wrap(draw, text, font, max_width, max_lines):
    words, lines, line = text.split(), [], ""
    for word in words:
        test = f"{line} {word}".strip()
        if draw.textlength(test, font=font) <= max_width:
            line = test
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and draw.textlength(lines[-1] + "…", font=font) > max_width:
            lines[-1] = lines[-1][:-1]
        lines[-1] += "…"
    return lines


def _open_cover(cover: Optional[bytes]) -> Image.Image:
    if cover:
        try:
            return Image.open(BytesIO(cover)).convert("RGB")
        except Exception:
            pass
    return Image.new("RGB", SCREEN_SIZE, (40, 60, 110))


def _fit(img: Image.Image) -> Image.Image:
    """Cover fit on a blurred version of itself (no stretching)."""
    bg = img.copy()
    bg_ratio = max(SCREEN_SIZE[0] / bg.width, SCREEN_SIZE[1] / bg.height)
    bg = bg.resize((int(bg.width * bg_ratio) + 1, int(bg.height * bg_ratio) + 1))
    left, top = (bg.width - SCREEN_SIZE[0]) // 2, (bg.height - SCREEN_SIZE[1]) // 2
    bg = bg.crop((left, top, left + SCREEN_SIZE[0], top + SCREEN_SIZE[1])).filter(ImageFilter.GaussianBlur(12))

    fg = img.copy()
    fg.thumbnail(SCREEN_SIZE)
    bg.paste(fg, ((SCREEN_SIZE[0] - fg.width) // 2, (SCREEN_SIZE[1] - fg.height) // 2))
    return bg


def make_cover_image(cover: Optional[bytes], title: str) -> bytes:
    img = _fit(_open_cover(cover))
    if not cover:
        draw = ImageDraw.Draw(img)
        font = _font(30)
        lines = _wrap(draw, title, font, 290, 4)
        y = (SCREEN_SIZE[1] - len(lines) * 36) // 2
        for line in lines:
            draw.text((SCREEN_SIZE[0] // 2, y), line, font=font, fill="white", anchor="ma")
            y += 36
    out = BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def make_chapter_image(cover: Optional[bytes], number: int, total: int, name: str) -> bytes:
    base = _fit(_open_cover(cover)).filter(ImageFilter.GaussianBlur(6))
    shade = Image.new("RGB", SCREEN_SIZE, (0, 0, 0))
    img = Image.blend(base, shade, 0.55)
    draw = ImageDraw.Draw(img)

    # chapter name, as big as it fits
    for size, max_lines in ((44, 2), (34, 3), (26, 4)):
        font = _font(size)
        lines = _wrap(draw, name, font, 300, max_lines)
        if not lines[-1].endswith("…"):
            break
    line_h = int(size * 1.2)
    y = (200 - len(lines) * line_h) // 2 + 4
    for line in lines:
        draw.text((SCREEN_SIZE[0] // 2, y), line, font=font, fill="white", anchor="ma")
        y += line_h

    # position in the book
    draw.text((SCREEN_SIZE[0] // 2, 206), f"{number} / {total}", font=_font(20, bold=False), fill=(220, 220, 220), anchor="ma")
    out = BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def format_time(seconds: float) -> str:
    seconds = int(round(seconds))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def make_slice_background(cover: Optional[bytes]) -> Image.Image:
    """Blurred and darkened cover, computed once per book and shared by all slice pictures."""
    base = _fit(_open_cover(cover)).filter(ImageFilter.GaussianBlur(6))
    return Image.blend(base, Image.new("RGB", SCREEN_SIZE, (0, 0, 0)), 0.6)


def make_slice_image(background: Image.Image, number: int, total: int, name: str,
                     start: float, end: float, duration: float, chapter_label: str = "Chapitre {} / {}") -> bytes:
    """Picture shown while a slice is playing: chapter, position and a progress bar."""
    img = background.copy()
    draw = ImageDraw.Draw(img)
    w = SCREEN_SIZE[0]

    # chapter number and name
    draw.text((w // 2, 14), chapter_label.format(number, total),
              font=_font(18, bold=False), fill=(220, 220, 220), anchor="ma")
    font = _font(28)
    lines = _wrap(draw, name, font, 296, 2)
    y = 46
    for line in lines:
        draw.text((w // 2, y), line, font=font, fill="white", anchor="ma")
        y += 34

    # position in the chapter
    draw.text((w // 2, 128), format_time(start), font=_font(40), fill="white", anchor="ma")

    # progress bar: played part + current slice
    left, right, top, bottom = 20, w - 20, 184, 198
    span = right - left
    ratio_start = 0 if duration <= 0 else min(1.0, start / duration)
    ratio_end = 1 if duration <= 0 else min(1.0, end / duration)
    draw.rounded_rectangle((left, top, right, bottom), radius=7, fill=(90, 90, 90))
    x_start = left + int(span * ratio_start)
    x_end = max(x_start + 4, left + int(span * ratio_end))
    if x_start > left:
        draw.rounded_rectangle((left, top, x_start, bottom), radius=7, fill=(170, 170, 170))
    draw.rounded_rectangle((x_start, top, x_end, bottom), radius=7, fill="white")

    small = _font(16, bold=False)
    draw.text((left, 206), format_time(start), font=small, fill=(200, 200, 200), anchor="la")
    draw.text((right, 206), format_time(duration), font=small, fill=(200, 200, 200), anchor="ra")
    # wheel hint: rewind / fast forward arrows
    cx, cy, grey = w // 2, 215, (200, 200, 200)
    draw.polygon([(cx - 8, cy - 7), (cx - 8, cy + 7), (cx - 20, cy)], fill=grey)
    draw.polygon([(cx + 8, cy - 7), (cx + 8, cy + 7), (cx + 20, cy)], fill=grey)

    out = BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def make_thumbnail(cover: Optional[bytes], title: str) -> bytes:
    if not cover:
        return make_cover_image(None, title)
    img = _open_cover(cover)
    img.thumbnail((512, 512))
    out = BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


# ---------------------------------------------------------------------------
# audio
# ---------------------------------------------------------------------------
def _run(cmd):
    flags = subprocess.CREATE_NO_WINDOW if platform.system() == "Windows" else 0
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace")[-800:])


def to_lunii_mp3(ffmpeg: str, src: str, dst: str):
    """Same settings as Lunii.QT transcoding: mono, 44.1kHz, VBR, no tags."""
    _run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", src,
          "-map", "0:a:0", "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-q:a", "5",
          "-map_metadata", "-1", "-write_xing", "0", "-id3v2_version", "0", dst])


def to_lunii_slices(ffmpeg: str, src: str, outdir: str, step: int) -> List[tuple]:
    """Transcodes `src` like to_lunii_mp3, cut every `step` seconds.
    Returns [(path, start, end)] in seconds. The slices have no tag nor Xing header, so they are
    plain MP3 frames: a too short remainder can simply be appended to the previous slice."""
    os.makedirs(outdir, exist_ok=True)
    csv_path = os.path.join(outdir, "slices.csv")
    _run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", src,
          "-map", "0:a:0", "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-q:a", "5",
          "-map_metadata", "-1",
          "-f", "segment", "-segment_time", str(step), "-reset_timestamps", "1",
          "-segment_format", "mp3", "-segment_format_options", "id3v2_version=0:write_xing=0",
          "-segment_list", csv_path, "-segment_list_type", "csv",
          os.path.join(outdir, "slice_%05d.mp3")])

    slices = []
    with open(csv_path, encoding="utf-8") as fp:
        for line in fp:
            parts = line.strip().rsplit(",", 2)
            if len(parts) != 3:
                continue
            slices.append([os.path.join(outdir, parts[0]), float(parts[1]), float(parts[2])])
    if not slices:
        raise RuntimeError("ffmpeg produced no audio")

    if len(slices) > 1 and slices[-1][2] - slices[-1][1] < MIN_LAST_SLICE:
        last = slices.pop()
        with open(slices[-1][0], "ab") as dst, open(last[0], "rb") as tail:
            dst.write(tail.read())
        os.remove(last[0])
        slices[-1][2] = last[2]
    return [tuple(s) for s in slices]


def tts_available() -> bool:
    return platform.system() == "Windows"


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def synthesize(items: List[tuple], workdir: str, lang: str = ""):
    """Windows speech synthesis with a voice of language `lang` (ex: 'fr'). items = [(text, wav_path)]
    Uses the modern Windows voices first (Windows.Media.SpeechSynthesis: the ones installed with a language pack,
    ex: Julie, Hortense, Caroline...), then the old System.Speech voices."""
    job = os.path.join(workdir, "tts.json")
    with open(job, "w", encoding="utf-8") as fp:
        json.dump([{"text": t, "path": p} for t, p in items], fp, ensure_ascii=False)
    # prefer the main country of the language (fr-FR), then any variant (fr-CA...)
    preferred = f"{lang}-{lang.upper()}" if lang else ""
    onecore = (
        "$ErrorActionPreference = 'Stop';"
        "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
        "$null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer,Windows.Media.SpeechSynthesis,ContentType=WindowsRuntime];"
        "$null = [Windows.Storage.Streams.DataReader,Windows.Storage.Streams,ContentType=WindowsRuntime];"
        "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and "
        "$_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0];"
        "function Await($op, [Type]$type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $null = $t.Wait(-1); $t.Result };"
        "$s = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer;"
        "$all = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices;"
        f"$v = @($all | Where-Object {{ $_.Language -eq {_ps_quote(preferred)} }}) + @($all | Where-Object {{ $_.Language -like {_ps_quote(lang + '*')} }});"
        "if ($v.Count -eq 0) { exit 3 };"
        "$s.Voice = $v[0];"
        "try { $s.Options.SpeakingRate = 0.92 } catch {};"
        f"$jobs = Get-Content -Raw -Encoding UTF8 {_ps_quote(job)} | ConvertFrom-Json;"
        "foreach ($j in $jobs) {"
        "  $st = Await ($s.SynthesizeTextToStreamAsync($j.text)) ([Windows.Media.SpeechSynthesis.SpeechSynthesisStream]);"
        "  $size = [uint32]$st.Size;"
        "  $r = New-Object Windows.Storage.Streams.DataReader($st.GetInputStreamAt(0));"
        "  $null = Await ($r.LoadAsync($size)) ([uint32]);"
        "  $b = New-Object byte[] $size; $r.ReadBytes($b);"
        "  [IO.File]::WriteAllBytes($j.path, $b) }"
    )
    try:
        _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", onecore])
        if all(os.path.isfile(p) and os.path.getsize(p) > 0 for _, p in items):
            return
    except RuntimeError:
        pass

    legacy = (
        "Add-Type -AssemblyName System.Speech;"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        f"$v = $s.GetInstalledVoices() | Where-Object {{ $_.Enabled -and $_.VoiceInfo.Culture.Name -like {_ps_quote(lang + '*')} }} | Select-Object -First 1;"
        "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) };"
        "$s.Rate = -1;"
        f"$jobs = Get-Content -Raw -Encoding UTF8 {_ps_quote(job)} | ConvertFrom-Json;"
        "foreach ($j in $jobs) { $s.SetOutputToWaveFile($j.path); $s.Speak($j.text) };"
        "$s.Dispose()"
    )
    _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", legacy])


def make_silence(ffmpeg: str, dst: str, seconds=0.5):
    _run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
          "-t", str(seconds), "-c:a", "libmp3lame", "-q:a", "5", "-write_xing", "0", "-id3v2_version", "0", dst])


# ---------------------------------------------------------------------------
# pack builder
# ---------------------------------------------------------------------------
def _asset_name(used: set, ext: str) -> str:
    # Lunii.QT keys assets on the last 8 chars of their name: keep them unique
    while True:
        name = uuid.uuid4().hex
        if name[-8:].upper() not in used:
            used.add(name[-8:].upper())
            return name + ext


def safe_filename(text: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip(" .") or "livre_audio"


def build_audiobook_pack(title: str,
                         chapters: List[Chapter],
                         out_zip: str,
                         cover: Optional[bytes] = None,
                         description: str = "",
                         announce: bool = True,
                         night_mode: bool = False,
                         seek_step: int = DEFAULT_SEEK_STEP,
                         language: str = "",
                         progress: Optional[Callable[[int, int, str], None]] = None,
                         abort: Optional[Callable[[], bool]] = None) -> str:
    """Builds the STUdio zip, returns its path. progress(step, total, message)."""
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
    total = len(chapters) + 3 + (1 if seek_step > 0 else 0)
    with tempfile.TemporaryDirectory(prefix="lunii_audiobook_") as tmp:
        used_img, used_snd = set(), set()
        assets = {}  # asset name -> local file

        def add_bytes(name, data):
            path = os.path.join(tmp, name)
            with open(path, "wb") as fp:
                fp.write(data)
            assets[name] = path
            return name

        # --- images
        report(0, total, QCoreApplication.translate("Audiobook", "Creating pictures..."))
        img_cover = add_bytes(_asset_name(used_img, ".png"), make_cover_image(cover, title))
        img_chapters = [add_bytes(_asset_name(used_img, ".png"), make_chapter_image(cover, i + 1, len(chapters), ch.name))
                        for i, ch in enumerate(chapters)]

        # --- announcements (title + each chapter name)
        report(1, total, QCoreApplication.translate("Audiobook", "Creating voice announcements..."))
        snd_title = _asset_name(used_snd, ".mp3")
        snd_menus = [_asset_name(used_snd, ".mp3") for _ in chapters]
        snd_choose = _asset_name(used_snd, ".mp3")
        texts = [title] + [ch.name for ch in chapters] + [words["choose_chapter"]]
        targets = [snd_title] + snd_menus + [snd_choose]
        spoken = False
        if announce and tts_available():
            try:
                wavs = [(t, os.path.join(tmp, f"tts_{i}.wav")) for i, t in enumerate(texts)]
                synthesize(wavs, tmp, language)
                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(lambda a: to_lunii_mp3(ffmpeg, a[0][1], os.path.join(tmp, a[1])), zip(wavs, targets)))
                spoken = True
            except Exception:
                spoken = False
        if not spoken:
            silence = os.path.join(tmp, targets[0])
            make_silence(ffmpeg, silence)
            for name in targets[1:]:
                shutil.copyfile(silence, os.path.join(tmp, name))
        snd_silence = _asset_name(used_snd, ".mp3")
        make_silence(ffmpeg, os.path.join(tmp, snd_silence))
        for name in targets + [snd_silence]:
            assets[name] = os.path.join(tmp, name)

        # --- chapters audio
        # slices[i] = [(asset name, start, end)] : one entry per chapter when seeking is disabled
        def convert(index, ch):
            if seek_step <= 0:
                name = _asset_name(used_snd, ".mp3")
                to_lunii_mp3(ffmpeg, ch.path, os.path.join(tmp, name))
                return [(name, 0.0, 0.0)]
            result = []
            for path, start, end in to_lunii_slices(ffmpeg, ch.path, os.path.join(tmp, f"ch{index:04d}"), seek_step):
                name = _asset_name(used_snd, ".mp3")
                os.replace(path, os.path.join(tmp, name))
                result.append((name, start, end))
            return result

        slices = []
        done = 0
        report(2, total, QCoreApplication.translate("Audiobook", "Converting audio {}/{}...").format(0, len(chapters)))
        with ThreadPoolExecutor(max_workers=max(1, min(4, os.cpu_count() or 1))) as pool:
            futures = [pool.submit(convert, i, ch) for i, ch in enumerate(chapters)]
            for fut, ch in zip(futures, chapters):
                try:
                    slices.append(fut.result())
                except Exception as e:
                    for f in futures:
                        f.cancel()
                    raise RuntimeError(QCoreApplication.translate("Audiobook", "Unable to convert '{}':").format(Path(ch.path).name) + f"\n{e}")
                done += 1
                report(2 + done, total, QCoreApplication.translate("Audiobook", "Converting audio {}/{}...").format(done, len(chapters)))
        for chapter_slices in slices:
            for name, _, _ in chapter_slices:
                assets[name] = os.path.join(tmp, name)

        # --- position pictures (only when seeking is enabled)
        img_slices = [[None] * len(s) for s in slices]
        if seek_step > 0:
            report(2 + len(chapters), total, QCoreApplication.translate("Audiobook", "Creating pictures..."))
            background = make_slice_background(cover)
            for i, chapter_slices in enumerate(slices):
                duration = chapter_slices[-1][2]
                for k, (_, start, end) in enumerate(chapter_slices):
                    img_slices[i][k] = add_bytes(_asset_name(used_img, ".png"),
                                                 make_slice_image(background, i + 1, len(chapters), chapters[i].name,
                                                                  start, end, duration, words["slice_chapter"]))

        # --- story.json
        n = len(chapters)
        id_cover = str(uuid.uuid4())   # first stage node uuid == pack uuid
        id_menus = [str(uuid.uuid4()) for _ in chapters]
        id_slices = [[str(uuid.uuid4()) for _ in s] for s in slices]
        act_menu = str(uuid.uuid4())
        id_intro, act_intro = str(uuid.uuid4()), str(uuid.uuid4())
        id_returns = [str(uuid.uuid4()) for _ in chapters]     # HOME while listening -> menu, on this chapter
        act_returns = [str(uuid.uuid4()) for _ in chapters]
        act_chapters = [str(uuid.uuid4()) for _ in chapters]   # one list per chapter: the wheel moves inside it

        stages = [{
            "uuid": id_cover, "type": "cover", "name": title, "squareOne": True,
            "image": img_cover, "audio": snd_title,
            "okTransition": {"actionNode": act_intro, "optionIndex": 0},
            "homeTransition": None, "controlSettings": CTRL_COVER,
        }, {
            "uuid": id_intro, "type": "stage", "name": "Choose a chapter",
            "image": None, "audio": snd_choose,
            "okTransition": {"actionNode": act_menu, "optionIndex": 0},
            "homeTransition": None, "controlSettings": CTRL_INTRO,
        }]
        for i in range(n):
            stages.append({
                "uuid": id_returns[i], "type": "stage", "name": f"Back to menu - {chapters[i].name}",
                "image": None, "audio": snd_silence,
                "okTransition": {"actionNode": act_menu, "optionIndex": i},
                "homeTransition": None, "controlSettings": CTRL_INTRO,
            })
        for i in range(n):
            stages.append({
                "uuid": id_menus[i], "type": "stage", "name": f"Menu - {chapters[i].name}",
                "image": img_chapters[i], "audio": snd_menus[i],
                "okTransition": {"actionNode": act_chapters[i], "optionIndex": 0},
                "homeTransition": None, "controlSettings": CTRL_MENU,
            })
        ctrl_play = CTRL_SEEK if seek_step > 0 else CTRL_PLAY
        for i in range(n):
            count = len(slices[i])
            for k, (snd, start, _) in enumerate(slices[i]):
                if k + 1 < count:
                    nxt = {"actionNode": act_chapters[i], "optionIndex": k + 1}
                elif i + 1 < n:
                    nxt = {"actionNode": act_chapters[i + 1], "optionIndex": 0}
                else:
                    nxt = {"actionNode": act_returns[0], "optionIndex": 0}
                stages.append({
                    "uuid": id_slices[i][k], "type": "stage",
                    "name": chapters[i].name if count == 1 else f"{chapters[i].name} - {format_time(start)}",
                    "image": img_slices[i][k], "audio": snd,
                    "okTransition": nxt,
                    "homeTransition": {"actionNode": act_returns[i], "optionIndex": 0},
                    "controlSettings": ctrl_play,
                })

        story = {
            "format": "v1",
            "version": 1,
            "title": title,
            "description": description or (QCoreApplication.translate("Audiobook", "Audiobook - {} chapters").format(n) if n > 1
                                           else QCoreApplication.translate("Audiobook", "Audiobook - 1 chapter")),
            "nightModeAvailable": night_mode,
            "stageNodes": stages,
            "actionNodes": [
                {"id": act_intro, "name": "Intro", "options": [id_intro]},
                {"id": act_menu, "name": "Chapter menu", "options": id_menus},
            ] + [{"id": act_returns[i], "name": f"Back to menu - {chapters[i].name}", "options": [id_returns[i]]}
                 for i in range(n)] + [{"id": act_chapters[i], "name": f"Playback - {chapters[i].name}", "options": id_slices[i]}
                 for i in range(n)],
        }

        # --- zip
        report(total - 1, total, QCoreApplication.translate("Audiobook", "Writing archive..."))
        Path(out_zip).parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("story.json", json.dumps(story, ensure_ascii=False, indent=1))
            zf.writestr("thumbnail.png", make_thumbnail(cover, title))
            for name, path in assets.items():
                zf.write(path, f"assets/{name}")
        report(total, total, QCoreApplication.translate("Audiobook", "Pack created"))

    return out_zip
