import base64
import io
import logging
import os
import subprocess
import tempfile

# Mutagen imports for metadata
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TCON, TIT2, TLAN, TPE1, PictureType
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from PIL import Image

from .job_failures import without_ffmpeg_banner
from .media_input_policy import (
    LOCAL_MEDIA_INPUT_OPTIONS,
    media_work_timeout_seconds,
)


def _in_eight_bits(img: Image.Image) -> Image.Image:
    """A 16-bit picture with its greys scaled; any other comes back as it is.

    Pillow cuts 16-bit greys off at 255 instead of scaling them.
    """
    if not img.mode.startswith("I"):
        return img
    transparent = img.info.get("transparency")
    exact = img.convert("I")
    scaled = exact.point(lambda grey: grey / 256).convert("L")
    if isinstance(transparent, int):
        visible = [0 if grey == transparent else 255 for grey in range(65536)]
        scaled.putalpha(exact.point(visible, "L"))
    return scaled


def _optimize_image(
    image_path: str, target_format: str = "JPEG", max_size: tuple = (500, 500)
) -> bytes:
    """Optimizes an image for embedding."""
    with Image.open(image_path) as img:
        img = _in_eight_bits(img)
        if img.mode != "RGB":
            if img.mode in {"RGBA", "LA"} or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.getchannel("A"))
                img = background
            else:
                img = img.convert("RGB")
        img.thumbnail(max_size)
        bio = io.BytesIO()
        img.save(bio, format=target_format)
        return bio.getvalue()


def _save_metadata_and_cover(
    output_path: str,
    output_format: str,
    metadata: dict,
    cover_image_path: str | None,
    *,
    raise_on_error: bool = False,
) -> bool:
    """Internal function to handle metadata tagging."""
    if output_format == "wav":
        return True

    try:
        if output_format == "mp3":
            audio = MP3(output_path, ID3=ID3)
            audio.tags = ID3()
            if metadata.get("title"):
                audio.tags.add(TIT2(encoding=3, text=metadata["title"]))
            if metadata.get("album"):
                audio.tags.add(TALB(encoding=3, text=metadata["album"]))
            if metadata.get("artist"):
                audio.tags.add(TPE1(encoding=3, text=metadata["artist"]))
            if metadata.get("genre"):
                audio.tags.add(TCON(encoding=3, text=metadata["genre"]))
            if metadata.get("language"):
                audio.tags.add(TLAN(encoding=3, text=metadata["language"]))

            if cover_image_path and os.path.exists(cover_image_path):
                cover_data = _optimize_image(cover_image_path)
                audio.tags.add(
                    APIC(
                        encoding=3,
                        mime="image/jpeg",
                        type=PictureType.COVER_FRONT,
                        desc="Cover",
                        data=cover_data,
                    )
                )
            audio.save()

        elif output_format == "m4b":
            audio = MP4(output_path)
            if metadata.get("title"):
                audio["\xa9nam"] = [metadata["title"]]
            if metadata.get("album"):
                audio["\xa9alb"] = [metadata["album"]]
            if metadata.get("artist"):
                audio["\xa9ART"] = [metadata["artist"]]
            if metadata.get("genre"):
                audio["\xa9gen"] = [metadata["genre"]]
            if metadata.get("language"):
                audio["\xa9lng"] = [metadata["language"]]

            if cover_image_path and os.path.exists(cover_image_path):
                with open(cover_image_path, "rb") as f:
                    cover_data = f.read()
                with Image.open(io.BytesIO(cover_data)) as image:
                    decoded_format = image.format
                    image.load()
                    if decoded_format == "JPEG" and image.mode in {"RGB", "L"}:
                        fmt = MP4Cover.FORMAT_JPEG
                    elif decoded_format == "PNG" and image.mode in {"RGB", "RGBA", "L"}:
                        fmt = MP4Cover.FORMAT_PNG
                    else:
                        # Palette, CMYK, WebP and GIF covers are converted the
                        # same way as uploaded covers, to a playable PNG.
                        picture = _in_eight_bits(image)
                        has_alpha = picture.mode in {"RGBA", "LA", "PA"} or (
                            picture is image and "transparency" in image.info
                        )
                        converted = picture.convert("RGBA" if has_alpha else "RGB")
                        png_buffer = io.BytesIO()
                        converted.save(png_buffer, format="PNG")
                        cover_data = png_buffer.getvalue()
                        fmt = MP4Cover.FORMAT_PNG
                audio["covr"] = [MP4Cover(cover_data, imageformat=fmt)]
            audio.save()

        elif output_format == "opus":
            audio = OggOpus(output_path)
            for key, value in metadata.items():
                if value:
                    audio[key] = value

            if cover_image_path and os.path.exists(cover_image_path):
                cover_data = _optimize_image(cover_image_path)
                picture = Picture()
                picture.data = cover_data
                picture.type = PictureType.COVER_FRONT
                picture.mime = "image/jpeg"
                with Image.open(io.BytesIO(cover_data)) as image:
                    picture.width, picture.height = image.size
                picture.depth = 24
                encoded_data = base64.b64encode(picture.write()).decode("ascii")
                audio["metadata_block_picture"] = [encoded_data]
            audio.save()

        elif output_format == "flac":
            audio = FLAC(output_path)
            for key in ("title", "album", "artist", "genre", "language"):
                if metadata.get(key):
                    audio[key] = str(metadata[key])
            if cover_image_path and os.path.exists(cover_image_path):
                cover_data = _optimize_image(cover_image_path)
                picture = Picture()
                picture.data = cover_data
                picture.type = PictureType.COVER_FRONT
                picture.mime = "image/jpeg"
                with Image.open(io.BytesIO(cover_data)) as image:
                    picture.width, picture.height = image.size
                picture.depth = 24
                audio.clear_pictures()
                audio.add_picture(picture)
            audio.save()

        return True

    except Exception as e:
        logging.error(f"Failed to save metadata/cover for {output_path}: {e}")
        if raise_on_error:
            raise RuntimeError(f"Failed to save metadata or cover art: {e}") from e
        return False


def _add_chapters_to_m4b(
    file_path: str,
    chapters: list[tuple],
    *,
    total_duration_sec: float | None = None,
    raise_on_error: bool = False,
) -> bool:
    """Internal function to add chapter markers to an M4B file."""
    chapter_file = ""
    temp_output_path = f"{file_path}.temp.m4b"
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", delete=False, suffix=".txt", encoding="utf-8"
        ) as temp_file:
            temp_file.write(";FFMETADATA1\n")
            for i, (start_time_sec, title) in enumerate(chapters):
                start_time_ms = int(start_time_sec * 1000)
                fallback_end = (
                    max(start_time_ms + 1, int(float(total_duration_sec) * 1000))
                    if total_duration_sec is not None
                    else 9223372036854775807
                )
                end_time_ms = (
                    int(chapters[i + 1][0] * 1000) if i + 1 < len(chapters) else fallback_end
                )
                safe_title = (
                    str(title or f"Chapter {i + 1}")
                    .replace("\\", "\\\\")
                    .replace("=", "\\=")
                    .replace(";", "\\;")
                    .replace("#", "\\#")
                    .replace("\r", " ")
                    .replace("\n", " ")
                )
                temp_file.write(
                    f"\n[CHAPTER]\nTIMEBASE=1/1000\nSTART={start_time_ms}\nEND={end_time_ms}\ntitle={safe_title}\n"
                )
            chapter_file = temp_file.name

        ffmpeg_command = [
            "ffmpeg",
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-i",
            file_path,
            *LOCAL_MEDIA_INPUT_OPTIONS,
            "-i",
            chapter_file,
            "-map",
            "0",
            "-map_chapters",
            "1",
            "-c",
            "copy",
            "-y",
            temp_output_path,
        ]

        subprocess.run(
            ffmpeg_command,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=media_work_timeout_seconds(total_duration_sec),
        )
        os.replace(temp_output_path, file_path)
        logging.info(f"Successfully added {len(chapters)} chapters to {file_path}")
        return True

    except subprocess.CalledProcessError as e:
        logging.error(f"FFmpeg error adding chapters: {e.stderr}")
        if raise_on_error:
            raise RuntimeError(
                f"Failed to add M4B chapters: {without_ffmpeg_banner(str(e.stderr or ''))}"
            ) from e
    except Exception as e:
        logging.error(f"Error adding chapters to M4B: {e}")
        if raise_on_error:
            raise RuntimeError(f"Failed to add M4B chapters: {e}") from e
    finally:
        if os.path.exists(temp_output_path):
            os.remove(temp_output_path)
        if chapter_file and os.path.exists(chapter_file):
            os.remove(chapter_file)
    return False
