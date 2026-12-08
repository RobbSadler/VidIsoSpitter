"""
Module 5 — DVD Publishing Pipeline

Steps:
  1. Extract 3-second menu segments from each clip (FFmpeg)
  2. Concatenate segments into menu_bg.mp4 (FFmpeg)
  3. Generate menu overlay PNG (Pillow)
  4. Compose final menu video as MPEG-2 (FFmpeg)
  5. Re-encode clips to DVD-compliant MPEG-2 (FFmpeg, skipped if already MPEG-2)
  6. Generate dvdauthor XML
  7. Run dvdauthor (two passes)
  8. Create ISO with mkisofs
  9. Return iso_path
"""

import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from PIL import Image, ImageDraw, ImageFont


RunFn = Callable[[list[str], dict | None], tuple[bool, str]]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Font paths tried in order for drawtext / Pillow rendering
_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]


def _find_font() -> str | None:
    for p in _FONT_CANDIDATES:
        if Path(p).exists():
            return p
    return None


def _clip_duration(path: Path) -> float:
    """Return clip duration in seconds via ffprobe."""
    result = subprocess.run(
        ["ffprobe", "-v", "error",
         "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1",
         str(path)],
        capture_output=True, text=True,
    )
    try:
        return float(result.stdout.strip())
    except ValueError:
        return 0.0


def _esc_drawtext(text: str) -> str:
    """Escape a string for use inside an FFmpeg drawtext filter value."""
    return text.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")


def _dvd_video_args() -> list[str]:
    """Return FFmpeg output args that produce dvdauthor-compliant MPEG-2.

    Key additions over a plain mpeg2video encode:
      -f dvd          — DVD program-stream muxer; sets correct SCR/PTS values
      -maxrate/-bufsize — DVD spec VBV buffer (prevents SCR drift)
      -bf 2           — two B-frames (standard for DVD MPEG-2)
    """
    return [
        "-c:v", "mpeg2video",
        "-b:v", "5000k", "-maxrate", "8000k", "-minrate", "0", "-bufsize", "1835008",
        "-bf", "2",
        "-c:a", "ac3", "-ar", "48000", "-ac", "2",
        "-f", "dvd",
    ]


def _run(cmd: list[str], env: dict | None = None) -> tuple[bool, str]:
    """Run a subprocess. Returns (success, stderr_or_stdout)."""
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    )
    command = " ".join(shlex.quote(part) for part in cmd)
    if result.returncode != 0:
        output = result.stderr or result.stdout
        return False, f"$ {command}\n{output}".strip()
    output = result.stderr or result.stdout
    return True, f"$ {command}\n{output}".strip()


def _iso_volume_label(project_name: str) -> str:
    """Produce a valid ISO 9660 volume label: uppercase, underscores, max 32 chars."""
    label = project_name.upper().replace(" ", "_").replace("-", "_")
    # Strip characters outside [A-Z0-9_]
    label = "".join(c for c in label if c.isalnum() or c == "_")
    return label[:32]


def _is_mpeg2(clip_path: Path) -> bool:
    """Return True if the clip's video stream is already MPEG-2."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=codec_name",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(clip_path),
        ],
        capture_output=True, text=True,
    )
    return result.stdout.strip().lower() == "mpeg2video"


def _replace_file(src: Path, dst: Path) -> None:
    """Copy a staged file into place, replacing any existing destination."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    shutil.copyfile(src, dst)
    src.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Pipeline steps
# ---------------------------------------------------------------------------

def _step1_menu_segments(
    clips: list[dict],
    clips_dir: Path,
    menu_dir: Path,
    progress=None,
    run_cmd: RunFn = _run,
) -> tuple[bool, list[Path], str]:
    """Extract the first 3 s of each clip as a DVD-resolution segment."""
    segments: list[Path] = []
    for i, clip in enumerate(clips):
        if progress:
            progress(f"Extracting menu preview {i + 1}/{len(clips)}", clip.get("title") or clip["filename"])
        src = clips_dir / clip["filename"]
        seg = menu_dir / f"seg_{i + 1:03d}.mp4"
        ok, err = run_cmd([
            "ffmpeg", "-y",
            "-i", str(src),
            "-t", "3",
            "-vf", "scale=720:480",
            "-r", "29.97",
            *_dvd_video_args(),
            str(seg),
        ])
        if not ok:
            return False, [], err
        segments.append(seg)
    return True, segments, ""


def _step2_concat_segments(
    segments: list[Path], menu_dir: Path, run_cmd: RunFn = _run
) -> tuple[bool, Path, str]:
    """Concatenate menu segments into a single background video."""
    concat_txt = menu_dir / "concat.txt"
    lines = [f"file '{seg.name}'\n" for seg in segments]
    concat_txt.write_text("".join(lines))

    bg = menu_dir / "menu_bg.mp4"
    ok, err = run_cmd([
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", str(concat_txt),
        "-c", "copy",
        str(bg),
    ])
    return ok, bg, err


def _step3_overlay_image(
    project_name: str, clips: list[dict], menu_dir: Path
) -> Path:
    """Draw a semi-transparent menu overlay PNG with Pillow."""
    img = Image.new("RGBA", (720, 480), (0, 0, 0, 180))
    draw = ImageDraw.Draw(img)

    # Try to load a system font; fall back to Pillow's default bitmap font
    font_title = font_body = None
    font_path = _find_font()
    if font_path:
        try:
            font_title = ImageFont.truetype(font_path, 36)
            font_body  = ImageFont.truetype(font_path, 24)
        except OSError:
            pass

    draw.text((40, 30), project_name, fill="white", font=font_title)
    for i, clip in enumerate(clips):
        label = clip.get("title") or f"Clip {i + 1}"
        draw.text((60, 110 + i * 42), f"{i + 1}. {label}", fill="white", font=font_body)

    out = menu_dir / "menu_overlay.png"
    img.save(str(out))
    return out


def _step4_compose_menu(
    bg: Path, overlay: Path, menu_dir: Path, run_cmd: RunFn = _run
) -> tuple[bool, Path, str]:
    """Burn the overlay into the background and encode as DVD MPEG-2.

    A silent AC-3 audio track is always added from lavfi so that the menu
    VOB is guaranteed to have an audio stream (dvdauthor requires it).
    """
    final = menu_dir / "menu_final.mpg"
    ok, err = run_cmd([
        "ffmpeg", "-y",
        "-i", str(bg),
        "-i", str(overlay),
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-filter_complex", "[0:v][1:v]overlay=0:0[v]",
        "-map", "[v]",
        "-map", "2:a",
        # anullsrc is unbounded, so we must stop at the background video's end.
        "-shortest",
        *_dvd_video_args(),
        str(final),
    ])
    return ok, final, err


def _step5_encode_clips(
    clips: list[dict],
    clips_dir: Path,
    dvd_clips_dir: Path,
    fade_duration: float = 0.0,
    progress=None,
    run_cmd: RunFn = _run,
) -> tuple[bool, list[Path], str]:
    """Re-encode clips to DVD-compliant MPEG-2.

    If fade_duration > 0 each clip gets a fade-in at the start and a
    fade-out at the end (audio and video).  Fades force a full re-encode
    even for clips that are already MPEG-2.
    """
    dvd_clips_dir.mkdir(parents=True, exist_ok=True)
    encoded: list[Path] = []
    for i, clip in enumerate(clips):
        if progress:
            label = clip.get("title") or clip["filename"]
            progress(f"Encoding clip {i + 1}/{len(clips)}", label)
        src = clips_dir / clip["filename"]
        dst = dvd_clips_dir / f"{clip['id']}.mpg"

        if fade_duration > 0:
            dur = _clip_duration(src)
            fade_out_start = max(0.0, dur - fade_duration)
            vf = (
                f"scale=720:480,"
                f"fade=t=in:st=0:d={fade_duration},"
                f"fade=t=out:st={fade_out_start}:d={fade_duration}"
            )
            af = (
                f"afade=t=in:st=0:d={fade_duration},"
                f"afade=t=out:st={fade_out_start}:d={fade_duration}"
            )
            ok, err = run_cmd([
                "ffmpeg", "-y", "-i", str(src),
                "-vf", vf, "-af", af,
                "-r", "29.97",
                *_dvd_video_args(),
                str(dst),
            ])
        else:
            ok, err = run_cmd([
                "ffmpeg", "-y", "-i", str(src),
                "-vf", "scale=720:480", "-af", "aresample=async=1:first_pts=0", "-r", "29.97",
                *_dvd_video_args(),
                str(dst),
            ])
        if not ok:
            return False, [], err
        encoded.append(dst)
    return True, encoded, ""


def _make_title_png(title: str, out_png: Path) -> None:
    """Render a 720×480 title card PNG using Pillow (fallback when no font for drawtext)."""
    img = Image.new("RGB", (720, 480), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    font_path = _find_font()
    try:
        font = ImageFont.truetype(font_path, 52) if font_path else ImageFont.load_default()
    except OSError:
        font = ImageFont.load_default()
    # Centre the text
    bbox = draw.textbbox((0, 0), title, font=font)
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(((720 - w) / 2, (480 - h) / 2), title, fill="white", font=font)
    img.save(str(out_png))


def _step5b_generate_title_cards(
    clips: list[dict],
    dvd_clips_dir: Path,
    title_duration: float = 3.0,
    fade_duration: float = 0.5,
    progress=None,
    run_cmd: RunFn = _run,
) -> tuple[bool, dict[str, Path], str]:
    """Generate a black title-card MPG for each clip.

    Tries FFmpeg drawtext first; falls back to a Pillow-rendered PNG if no
    suitable font is found or drawtext fails.

    Returns (success, {clip_id: Path}, stderr_on_failure).
    The chapter marker is placed on the title card VOB so DVD navigation
    lands on the title before the clip content plays.
    """
    dvd_clips_dir.mkdir(parents=True, exist_ok=True)
    font = _find_font()
    fade_out_start = max(0.0, title_duration - fade_duration)
    paths: dict[str, Path] = {}

    for i, clip in enumerate(clips):
        if progress:
            progress(f"Rendering title card {i + 1}/{len(clips)}", clip.get("title") or clip["id"])
        title = clip.get("title") or f"Clip {clip['id']}"
        out = dvd_clips_dir / f"title_{clip['id']}.mpg"

        # ── Try drawtext approach ────────────────────────────
        dt = (
            f"drawtext=text='{_esc_drawtext(title)}'"
            f":fontcolor=white:fontsize=42"
            f":x=(w-text_w)/2:y=(h-text_h)/2"
        )
        if font:
            dt += f":fontfile='{font}'"

        vf = (
            f"{dt},"
            f"fade=t=in:st=0:d={fade_duration},"
            f"fade=t=out:st={fade_out_start}:d={fade_duration}"
        )

        ok, err = run_cmd([
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=720x480:r=29.97",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-map", "0:v", "-map", "1:a",
            "-vf", vf,
            "-t", str(title_duration),
            *_dvd_video_args(),
            "-shortest", str(out),
        ])

        if not ok:
            # ── Fallback: Pillow PNG → ffmpeg ────────────────
            png = dvd_clips_dir / f"title_{clip['id']}.png"
            _make_title_png(title, png)
            fade_vf = (
                f"fade=t=in:st=0:d={fade_duration},"
                f"fade=t=out:st={fade_out_start}:d={fade_duration}"
            )
            ok, err = run_cmd([
                "ffmpeg", "-y",
                "-loop", "1", "-framerate", "29.97", "-i", str(png),
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                "-map", "0:v", "-map", "1:a",
                "-vf", f"scale=720:480,{fade_vf}",
                "-t", str(title_duration),
                *_dvd_video_args(),
                "-shortest", str(out),
            ])
            png.unlink(missing_ok=True)
            if not ok:
                return False, {}, err

        paths[clip["id"]] = out

    return True, paths, ""


def _step6_dvdauthor_xml(
    project_name: str,
    clips: list[dict],
    output_dir: Path,
    dvd_clips_dir: Path,
    menu_final: Path,
    title_card_paths: dict[str, Path] | None = None,
) -> Path:
    """Write the dvdauthor XML file and return its path.

    Each clip becomes one DVD chapter.  When title cards are present the
    chapter marker sits on the title card VOB so that navigation lands on
    the title first; the clip content VOB immediately follows with no
    separate chapter marker.

    We author the shared menu video in both the VMGM and the titleset menu
    domains. Without a titleset menu, dvdauthor omits ``VTS_nn_0.VOB`` and
    genisoimage/mkisofs rejects the authored tree as an invalid DVD-Video
    layout when creating the ISO.
    """
    dvd_dir = output_dir / "dvd"
    vob_lines = []
    for c in clips:
        clip_file = dvd_clips_dir / (c["id"] + ".mpg")
        if title_card_paths and c["id"] in title_card_paths:
            vob_lines.append(
                f'        <vob file="{title_card_paths[c["id"]]}" chapters="0"/>'
            )
            vob_lines.append(f'        <vob file="{clip_file}"/>')
        else:
            vob_lines.append(f'        <vob file="{clip_file}" chapters="0"/>')
    vobs = "\n".join(vob_lines)
    xml = f"""<dvdauthor dest="{dvd_dir}">
  <vmgm>
    <menus>
      <pgc entry="title">
        <vob file="{menu_final}"/>
        <post>jump title 1;</post>
      </pgc>
    </menus>
  </vmgm>
  <titleset>
    <menus>
      <pgc entry="root">
        <vob file="{menu_final}"/>
        <post>jump title 1;</post>
      </pgc>
    </menus>
    <titles>
      <pgc>
{vobs}
        <post>call vmgm menu;</post>
      </pgc>
    </titles>
  </titleset>
</dvdauthor>"""
    xml_path = output_dir / "dvd.xml"
    xml_path.write_text(xml)
    return xml_path


def _step7_dvdauthor(xml_path: Path, dvd_dir: Path, run_cmd: RunFn = _run) -> tuple[bool, str]:
    """Run dvdauthor (structure pass + table-of-contents pass).

    dvdauthor often exits 0 while printing ERR: lines to stderr, so we
    check for those explicitly.  We also verify that VIDEO_TS.IFO exists
    and is non-empty after the first pass before proceeding to -T.
    """
    dvd_dir.mkdir(parents=True, exist_ok=True)
    env = {"VIDEO_FORMAT": "NTSC"}

    ok, err = run_cmd(["dvdauthor", "-o", str(dvd_dir), "-x", str(xml_path)], env=env)
    if not ok:
        return False, err
    if "ERR:" in err:
        return False, f"dvdauthor reported errors:\n{err}"

    ifo = dvd_dir / "VIDEO_TS" / "VIDEO_TS.IFO"
    if not ifo.exists() or ifo.stat().st_size == 0:
        return False, f"dvdauthor first pass produced no VIDEO_TS.IFO\n{err}"

    ok, err2 = run_cmd(["dvdauthor", "-T", "-o", str(dvd_dir)], env=env)
    combined = "\n".join(filter(None, [err, err2]))
    if not ok:
        return False, combined
    if "ERR:" in err2:
        return False, f"dvdauthor -T reported errors:\n{combined}"

    return True, combined


def _step8_mkisofs(
    project_name: str, dvd_dir: Path, output_dir: Path, run_cmd: RunFn = _run
) -> tuple[bool, Path, str]:
    """Create the final ISO image.

    Prefer a strict DVD-Video image first. Some environments only ship
    cdrkit's ``genisoimage`` compatibility binary, which may reject an
    otherwise authored VIDEO_TS tree. In that case, retry as a plain UDF
    ISO that preserves the authored DVD directory layout.
    """
    label = _iso_volume_label(project_name)
    iso_path = output_dir / f"{label}.iso"
    ok, err = run_cmd([
        "mkisofs",
        "-dvd-video",
        "-V", label,
        "-o", str(iso_path),
        str(dvd_dir),
    ])
    if ok:
        return True, iso_path, err

    fallback_ok, fallback_err = run_cmd([
        "genisoimage",
        "-udf",
        "-iso-level", "1",
        "-V", label,
        "-o", str(iso_path),
        str(dvd_dir),
    ])
    if fallback_ok:
        combined = "\n".join(filter(None, [
            err,
            "mkisofs -dvd-video failed; fell back to a UDF ISO image.",
            fallback_err,
        ]))
        return True, iso_path, combined

    combined = "\n".join(filter(None, [err, fallback_err]))
    return False, iso_path, combined


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def publish_project(
    project_data: dict,
    project_dir: Path,
    progress=None,
    run_cmd: RunFn = _run,
) -> tuple[bool, dict]:
    """Run the full DVD publishing pipeline.

    Reads project_data["output_settings"] for transition configuration:
      transition     : "none" | "fade" | "title"  (default "none")
      fade_duration  : seconds for fade in/out     (default 0.5)
      title_duration : seconds for title card      (default 3.0)

    Returns (True, {"iso_path": "..."}) on success.
    Returns (False, {"error": "...", "step": "...", "stderr": "..."}) on failure.
    """
    project_name = project_data["project_name"]
    clips = [c for c in project_data.get("clips", []) if not c.get("deleted")]
    clips.sort(key=lambda c: c.get("order", 0))

    if not clips:
        return False, {"error": "No clips to publish", "step": "validation", "stderr": ""}

    out_cfg       = project_data.get("output_settings", {})
    transition    = out_cfg.get("transition", "none")
    fade_duration = float(out_cfg.get("fade_duration", 0.5))
    title_duration = float(out_cfg.get("title_duration", 3.0))

    clips_dir     = project_dir / "clips"
    menu_dir      = project_dir / "menu"
    output_dir    = project_dir / "output"
    dvd_clips_dir = output_dir / "dvd_clips"
    authored_dvd_dir = output_dir / "dvd"
    total_steps   = 8 + (1 if transition == "title" else 0)

    def emit(step_index: int, message: str, detail: str = "") -> None:
        if progress:
            progress(step_index, total_steps, message, detail)

    # Wipe any artifacts from a previous (possibly failed) publish run so
    # dvdauthor doesn't merge into a stale partial VIDEO_TS structure.
    for stale in (authored_dvd_dir, dvd_clips_dir):
        if stale.exists():
            shutil.rmtree(stale)

    menu_dir.mkdir(exist_ok=True)
    output_dir.mkdir(exist_ok=True)

    # Step 1
    emit(1, "Preparing menu preview clips", f"{len(clips)} source clip(s)")
    ok, segments, err = _step1_menu_segments(
        clips,
        clips_dir,
        menu_dir,
        progress=lambda message, detail="": emit(1, message, detail),
        run_cmd=run_cmd,
    )
    if not ok:
        return False, {"error": "Failed to extract menu segments", "step": "menu_segments", "stderr": err}

    # Step 2
    emit(2, "Concatenating menu preview clips")
    ok, bg, err = _step2_concat_segments(segments, menu_dir, run_cmd=run_cmd)
    if not ok:
        return False, {"error": "Failed to concatenate menu segments", "step": "concat_segments", "stderr": err}

    # Step 3 (Pillow — cannot fail fatally)
    emit(3, "Rendering menu overlay")
    overlay = _step3_overlay_image(project_name, clips, menu_dir)

    # Step 4
    emit(4, "Composing final menu video")
    ok, menu_final, err = _step4_compose_menu(bg, overlay, menu_dir, run_cmd=run_cmd)
    if not ok:
        return False, {"error": "Failed to compose menu video", "step": "compose_menu", "stderr": err}

    # Step 5 — encode clips (with fades if requested)
    apply_fade = transition in ("fade", "title")
    emit(5, "Encoding DVD clips", f"transition: {transition}")
    ok, _, err = _step5_encode_clips(
        clips, clips_dir, dvd_clips_dir,
        fade_duration=fade_duration if apply_fade else 0.0,
        progress=lambda message, detail="": emit(5, message, detail),
        run_cmd=run_cmd,
    )
    if not ok:
        return False, {"error": "Failed to encode clips to DVD format", "step": "encode_clips", "stderr": err}

    # Step 5b — generate title cards if requested
    title_card_paths = None
    if transition == "title":
        emit(6, "Generating title cards")
        ok, title_card_paths, err = _step5b_generate_title_cards(
            clips, dvd_clips_dir, title_duration, fade_duration,
            progress=lambda message, detail="": emit(6, message, detail),
            run_cmd=run_cmd,
        )
        if not ok:
            return False, {"error": "Failed to generate title cards", "step": "title_cards", "stderr": err}

    with tempfile.TemporaryDirectory(prefix="vidisospitter_publish_") as temp_root_str:
        temp_root = Path(temp_root_str)
        dvd_dir = temp_root / "dvd"

        # Step 6
        xml_step = 7 if transition == "title" else 6
        emit(xml_step, "Writing dvdauthor project file")
        xml_path = _step6_dvdauthor_xml(
            project_name, clips, temp_root, dvd_clips_dir, menu_final,
            title_card_paths=title_card_paths,
        )

        # Step 7
        author_step = 8 if transition == "title" else 7
        emit(author_step, "Running dvdauthor")
        ok, err = _step7_dvdauthor(xml_path, dvd_dir, run_cmd=run_cmd)
        if not ok:
            return False, {"error": "dvdauthor failed", "step": "dvdauthor", "stderr": err}

        # Mirror the authored DVD tree back into the project output for inspection.
        shutil.copytree(dvd_dir, authored_dvd_dir, dirs_exist_ok=True)

        # Step 8
        iso_step = 9 if transition == "title" else 8
        emit(iso_step, "Creating ISO image")
        ok, staged_iso_path, err = _step8_mkisofs(project_name, dvd_dir, temp_root, run_cmd=run_cmd)
        if not ok:
            return False, {"error": "mkisofs failed", "step": "mkisofs", "stderr": err}

        final_iso_path = output_dir / staged_iso_path.name
        _replace_file(staged_iso_path, final_iso_path)

    return True, {"iso_path": str(final_iso_path.resolve())}
