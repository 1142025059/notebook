"""图库：图片按「场景 / 角色 / 物品」三大类归档。

图片原图和缩略图落盘，SQLite 只存元数据与相对路径；缩略图用 Pillow 生成。
"""
import io
import shutil
import sqlite3
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from .db import ROOT, now

FILES_DIR = ROOT / "data" / "files" / "gallery"
GALLERY_GROUPS = (
    ("scene", "场景"),
    ("character", "角色"),
    ("item", "物品"),
)
GROUP_LABELS = dict(GALLERY_GROUPS)

IMAGE_EXTS = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
# Pillow 识别出的真实格式 -> (落盘扩展名, MIME)
FORMAT_META = {
    "JPEG": ("jpg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "WEBP": ("webp", "image/webp"),
    "GIF": ("gif", "image/gif"),
}
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_FILES = 20
MAX_PIXELS = 50_000_000
THUMB_MAX = 480
MAX_CATEGORY_NAME = 40

# 超过这个像素数直接拒绝，避免解压炸弹把内存打满。
Image.MAX_IMAGE_PIXELS = MAX_PIXELS


class GalleryError(ValueError):
    """图库校验/状态错误，消息可直接展示给用户。"""


def group_label(group_key: str) -> str | None:
    return GROUP_LABELS.get(group_key)


def image_dir(image_id: int) -> Path:
    return FILES_DIR / str(image_id)


def resolve_file(rel_path: str) -> Path | None:
    """把库里存的相对路径解析成文件路径，并确保仍在图库目录下。"""
    if not rel_path:
        return None
    path = (ROOT / rel_path).resolve()
    try:
        path.relative_to(FILES_DIR.resolve())
    except ValueError:
        return None
    return path if path.is_file() else None


def _normalize_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name:
        raise GalleryError("分类名称不能为空")
    if len(name) > MAX_CATEGORY_NAME:
        raise GalleryError(f"分类名称不能超过 {MAX_CATEGORY_NAME} 个字符")
    return name


def load_groups(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT c.group_key, COUNT(DISTINCT c.id) AS categories, COUNT(i.id) AS images
        FROM gallery_categories c
        LEFT JOIN gallery_images i ON i.category_id = c.id
        GROUP BY c.group_key
        """
    ).fetchall()
    stats = {row["group_key"]: row for row in rows}
    result = []
    for key, label in GALLERY_GROUPS:
        row = stats.get(key)
        result.append({
            "key": key,
            "label": label,
            "categories": row["categories"] if row else 0,
            "images": row["images"] if row else 0,
        })
    return result


def list_categories(conn, group_key: str) -> list:
    return conn.execute(
        """
        SELECT c.*, COUNT(i.id) AS total,
               (SELECT i2.id FROM gallery_images i2
                WHERE i2.category_id = c.id ORDER BY i2.id DESC LIMIT 1) AS cover_id
        FROM gallery_categories c
        LEFT JOIN gallery_images i ON i.category_id = c.id
        WHERE c.group_key = ?
        GROUP BY c.id
        ORDER BY c.created_at, c.id
        """,
        (group_key,),
    ).fetchall()


def get_category(conn, category_id: int):
    return conn.execute(
        """
        SELECT c.*, (SELECT COUNT(*) FROM gallery_images i WHERE i.category_id = c.id) AS total
        FROM gallery_categories c WHERE c.id = ?
        """,
        (category_id,),
    ).fetchone()


def create_category(conn, group_key: str, name: str) -> int:
    if group_key not in GROUP_LABELS:
        raise GalleryError("图库分组不存在")
    name = _normalize_name(name)
    ts = now()
    try:
        cur = conn.execute(
            "INSERT INTO gallery_categories (group_key, name, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (group_key, name, ts, ts),
        )
    except sqlite3.IntegrityError as exc:
        raise GalleryError(f"分类「{name}」已存在") from exc
    return cur.lastrowid


def delete_category(conn, category_id: int) -> None:
    row = get_category(conn, category_id)
    if row is None:
        raise GalleryError("分类不存在")
    if row["total"] > 0:
        raise GalleryError("分类下还有图片，请先删除图片")
    conn.execute("DELETE FROM gallery_categories WHERE id = ?", (category_id,))


def list_images(conn, category_id: int) -> list:
    return conn.execute(
        "SELECT * FROM gallery_images WHERE category_id = ? ORDER BY id DESC",
        (category_id,),
    ).fetchall()


def get_image(conn, image_id: int):
    return conn.execute(
        """
        SELECT i.*, c.name AS category_name, c.group_key
        FROM gallery_images i JOIN gallery_categories c ON c.id = i.category_id
        WHERE i.id = ?
        """,
        (image_id,),
    ).fetchone()


def save_image(conn, category_id: int, raw: bytes, original_name: str, ext: str) -> int:
    """校验并保存一张图片，返回 image_id。

    原图按上传内容原样落盘；缩略图转成 WebP，按 EXIF 方向摆正。
    """
    if get_category(conn, category_id) is None:
        raise GalleryError("分类不存在")
    if not raw:
        raise GalleryError("图片是空文件")
    if len(raw) > MAX_IMAGE_BYTES:
        raise GalleryError(f"单张图片不能超过 {MAX_IMAGE_BYTES // 1024 // 1024}MB")
    ext = (ext or "").lower()
    if ext not in IMAGE_EXTS:
        raise GalleryError("仅支持 JPG / PNG / WebP / GIF")

    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.width * im.height > MAX_PIXELS:
                raise GalleryError("图片像素过大")
            im.load()
            fmt = (im.format or "").upper()
            if fmt not in FORMAT_META:
                raise GalleryError("不支持的图片格式")
            stored_ext, mime = FORMAT_META[fmt]
            im = ImageOps.exif_transpose(im)
            width, height = im.size
            thumb = im.copy()
    except GalleryError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise GalleryError("不是有效的图片文件") from exc

    original_name = (Path(original_name or "").name or f"image.{stored_ext}")[:255]
    ts = now()
    cur = conn.execute(
        "INSERT INTO gallery_images "
        "(category_id, file_path, thumb_path, original_name, mime, size, width, height, created_at) "
        "VALUES (?, '', '', ?, ?, ?, ?, ?, ?)",
        (category_id, original_name, mime, len(raw), width, height, ts),
    )
    image_id = cur.lastrowid
    dest = image_dir(image_id)
    try:
        dest.mkdir(parents=True, exist_ok=True)
        original_path = dest / f"original.{stored_ext}"
        original_path.write_bytes(raw)

        thumb_path = dest / "thumb.webp"
        thumb.thumbnail((THUMB_MAX, THUMB_MAX), Image.Resampling.LANCZOS)
        if thumb.mode not in ("RGB", "RGBA"):
            thumb = thumb.convert("RGBA" if "A" in thumb.getbands() else "RGB")
        thumb.save(thumb_path, "WEBP", quality=82, method=4)

        conn.execute(
            "UPDATE gallery_images SET file_path = ?, thumb_path = ? WHERE id = ?",
            (original_path.relative_to(ROOT).as_posix(),
             thumb_path.relative_to(ROOT).as_posix(), image_id),
        )
    except Exception as exc:
        conn.execute("DELETE FROM gallery_images WHERE id = ?", (image_id,))
        shutil.rmtree(dest, ignore_errors=True)
        if isinstance(exc, GalleryError):
            raise
        raise GalleryError("保存图片失败") from exc
    return image_id


def delete_image(conn, image_id: int) -> None:
    row = conn.execute("SELECT id FROM gallery_images WHERE id = ?", (image_id,)).fetchone()
    if row is None:
        raise GalleryError("图片不存在")
    conn.execute("DELETE FROM gallery_images WHERE id = ?", (image_id,))
    shutil.rmtree(image_dir(image_id), ignore_errors=True)