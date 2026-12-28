"""HEIC и WebP → JPEG: модели и наши обработчики ждут JPEG или PNG."""

import io


def needs_jpeg(ext: str) -> bool:
    return ext.lower() in (".heic", ".heif", ".webp")


def to_jpeg(content: bytes) -> bytes:
    from PIL import Image, ImageOps
    from pillow_heif import register_heif_opener

    register_heif_opener()
    with Image.open(io.BytesIO(content)) as image:
        out = io.BytesIO()
        ImageOps.exif_transpose(image).convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue()
