# ==============================================================
# =============== 扫描图像档案分组与无损 PDF/多页 TIFF 构建模块 ===============
# ==============================================================
#
# 零新增外部依赖（仅复用内置 PyMuPDF + Pillow + Python 标准库）：
# 1. 支持自然排序（1, 2, ..., 10）与多页 TIFF 自动拆帧计数
# 2. JPG 原始字节流无损直嵌单层 PDF（不二次压缩，保持与 Acrobat 一致的小体积）
# 3. 批量多页 JPG/TIF 合并导出多页 TIFF（LZW / Deflate / JPEG）
# 4. 原子写入（.tmp -> os.replace），防止中断留下损坏成品

import math
import os
import re
from io import BytesIO
from typing import Dict, List, Tuple

import fitz  # PyMuPDF
from PIL import Image, ImageOps

from umi_log import logger

_NATURAL_NUM_RE = re.compile(r"(\d+)")
_JPEG_SUFS = {".jpg", ".jpeg", ".jpe", ".jfif"}
_TIFF_SUFS = {".tif", ".tiff"}
_EXIF_ORIENTATION_TAG = 274


def natural_sort_key(text: str):
    """自然排序键：确保 1.jpg, 2.jpg, 10.jpg 按数值顺序排列。"""
    parts = _NATURAL_NUM_RE.split(os.path.basename(text))
    return [int(p) if p.isdigit() else p.lower() for p in parts]


def _normalize_dpi(raw_dpi, default: float = 300.0) -> Tuple[float, float]:
    """规范化图像 DPI，排除 0 / NaN / 异常极端值。"""
    try:
        if isinstance(raw_dpi, (tuple, list)) and len(raw_dpi) >= 2:
            dx, dy = float(raw_dpi[0]), float(raw_dpi[1])
        elif isinstance(raw_dpi, (int, float)):
            dx = dy = float(raw_dpi)
        else:
            return default, default
        if not (math.isfinite(dx) and math.isfinite(dy)):
            return default, default
        if dx < 30.0 or dx > 2400.0 or dy < 30.0 or dy > 2400.0:
            return default, default
        return dx, dy
    except Exception:
        return default, default


def _get_exif_orientation(im: Image.Image) -> int:
    try:
        exif = im.getexif()
        if exif:
            return int(exif.get(_EXIF_ORIENTATION_TAG, 1) or 1)
    except Exception:
        pass
    return 1


def _norm_slash(path: str) -> str:
    return path.replace("\\", "/")


def count_image_pages(image_path: str) -> int:
    """统计单张图片页数（多页 TIFF 返回真实帧数，普通图片返回 1）。"""
    ext = os.path.splitext(image_path)[1].lower()
    if ext not in _TIFF_SUFS:
        return 1
    try:
        with Image.open(image_path) as im:
            return max(1, int(getattr(im, "n_frames", 1) or 1))
    except Exception:
        logger.warning(f"读取 TIFF 页数失败：{image_path}", exc_info=True)
        return 1


def _compute_group_page_count(image_paths: List[str]) -> int:
    total = 0
    for p in image_paths:
        total += count_image_pages(p)
    return max(1, total)


def _is_temp_archive_file(filename: str) -> bool:
    """跳过遗留的临时中间 PDF（如 umi_arc_*.pdf / .umi_arc_*.pdf），防止被当作正常文档重复导入。"""
    low = os.path.basename(filename).lower()
    return low.startswith(("umi_arc_", ".umi_arc_")) and low.endswith(".pdf")


def discover_archive_and_docs(
    paths: List[str],
    doc_sufs: List[str],
    image_sufs: List[str],
    is_recurrence: bool,
    get_doc_info_fn=None,
    update_cb=None,
) -> List[Dict]:
    """
    从拖入的文件/目录列表中统一发现：
    - 原生文档（.pdf/.xps/.epub/.mobi/.fb2/.cbz）
    - 图像档案分组（每个含图片的目录作为 1 份文档，文档名=文件夹名，组内自然排序；
      直接拖入的单张散图则每张作为 1 份文档，文档名=文件名主干）
    """
    doc_suf_set = {s.lower() for s in doc_sufs}
    img_suf_set = {s.lower() for s in image_sufs}

    entries: List[Dict] = []
    seen_paths = set()

    def _emit_update(fp: str):
        if callable(update_cb):
            update_cb(len(entries), fp)

    def _add_doc(fp: str):
        norm = _norm_slash(os.path.abspath(fp))
        key = norm.lower()
        if key in seen_paths:
            return
        seen_paths.add(key)
        if callable(get_doc_info_fn):
            info = get_doc_info_fn(norm)
            if "error" in info:
                logger.warning(f"读入文档失败：{norm}, {info['error']}")
                return
            info.setdefault("is_archive_group", False)
            info.setdefault("rel_dir", "")
            entries.append(info)
        else:
            entries.append(
                {
                    "path": norm,
                    "page_count": 1,
                    "is_encrypted": False,
                    "is_archive_group": False,
                    "rel_dir": "",
                }
            )
        _emit_update(norm)

    def _add_image_group(group_path: str, doc_name: str, images: List[str], rel_dir: str = ""):
        norm = _norm_slash(os.path.abspath(group_path))
        key = f"archive::{norm.lower()}"
        if key in seen_paths:
            return
        seen_paths.add(key)
        sorted_imgs = sorted([_norm_slash(os.path.abspath(x)) for x in images], key=natural_sort_key)
        page_count = _compute_group_page_count(sorted_imgs)
        entries.append(
            {
                "path": norm,
                "doc_name": doc_name,
                "rel_dir": _norm_slash(rel_dir) if rel_dir else "",
                "page_count": page_count,
                "is_encrypted": False,
                "is_archive_group": True,
                "image_paths": sorted_imgs,
            }
        )
        _emit_update(norm)

    for raw_p in paths:
        if not raw_p:
            continue
        p = os.path.abspath(raw_p)
        if os.path.isfile(p):
            ext = os.path.splitext(p)[1].lower()
            if ext in doc_suf_set:
                _add_doc(p)
            elif ext in img_suf_set:
                stem = os.path.splitext(os.path.basename(p))[0]
                _add_image_group(p, stem, [p], rel_dir="")
        elif os.path.isdir(p):
            base_parent = os.path.dirname(p)
            if is_recurrence:
                for root, dirs, files in os.walk(p):
                    dirs.sort(key=natural_sort_key)
                    img_files = []
                    doc_files = []
                    for fn in files:
                        if _is_temp_archive_file(fn):
                            continue
                        full = os.path.join(root, fn)
                        if not os.path.isfile(full):
                            continue
                        ext = os.path.splitext(fn)[1].lower()
                        if ext in doc_suf_set:
                            doc_files.append(full)
                        elif ext in img_suf_set:
                            img_files.append(full)
                    for df in sorted(doc_files, key=natural_sort_key):
                        _add_doc(df)
                    if img_files:
                        folder_name = os.path.basename(root.rstrip("\\/")) or "archive"
                        rel_parent = os.path.relpath(os.path.dirname(root), base_parent)
                        if rel_parent == ".":
                            rel_parent = ""
                        _add_image_group(root, folder_name, img_files, rel_dir=rel_parent)
            else:
                img_files = []
                doc_files = []
                for fn in os.listdir(p):
                    if _is_temp_archive_file(fn):
                        continue
                    full = os.path.join(p, fn)
                    if not os.path.isfile(full):
                        continue
                    ext = os.path.splitext(fn)[1].lower()
                    if ext in doc_suf_set:
                        doc_files.append(full)
                    elif ext in img_suf_set:
                        img_files.append(full)
                for df in sorted(doc_files, key=natural_sort_key):
                    _add_doc(df)
                if img_files:
                    folder_name = os.path.basename(p.rstrip("\\/")) or "archive"
                    _add_image_group(p, folder_name, img_files, rel_dir="")

    return entries


def _atomic_save_pdf(pdf: fitz.Document, out_path: str, **options):
    parent = os.path.dirname(os.path.abspath(out_path))
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    tmp_path = out_path + ".tmp"
    try:
        pdf.save(tmp_path, **options)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise
    os.replace(tmp_path, out_path)


def _insert_pil_page_to_pdf(pdf: fitz.Document, frame: Image.Image, default_dpi: float = 300.0):
    """将单帧 PIL 图像按原始物理 DPI 写入 PDF 新页（保持无损 PNG/JPEG）。"""
    work = ImageOps.exif_transpose(frame)
    dpi_x, dpi_y = _normalize_dpi(frame.info.get("dpi"), default=default_dpi)
    w_pt = max(1.0, work.width * 72.0 / dpi_x)
    h_pt = max(1.0, work.height * 72.0 / dpi_y)
    page = pdf.new_page(width=w_pt, height=h_pt)

    # 黑白 1-bit、灰度 L、RGB 直接无损转 PNG 字节流；其余模式安全转 RGB
    if work.mode in ("RGBA", "LA") or (work.mode == "P" and "transparency" in work.info):
        rgba = work.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        work = bg
    elif work.mode not in ("1", "L", "RGB"):
        work = work.convert("RGB")

    buf = BytesIO()
    work.save(buf, format="PNG")
    page.insert_image(page.rect, stream=buf.getvalue())


def build_lossless_pdf(image_paths: List[str], out_pdf_path: str, default_dpi: float = 300.0) -> int:
    """
    将一组图片（支持多页 TIFF 与 JPG/PNG/BMP/WebP）无损合并为单层 PDF。
    - JPEG 无 EXIF 旋转时直接原样嵌入原始字节流，零二次压缩、体积最小。
    - 多页 TIFF 自动按帧顺序拆页写入，保留原始 DPI 与物理页面尺寸。
    返回总页数。
    """
    if not image_paths:
        raise ValueError("图像列表为空，无法生成 PDF。")

    pdf = fitz.open()
    page_count = 0
    try:
        for img_path in image_paths:
            ext = os.path.splitext(img_path)[1].lower()
            if ext in _JPEG_SUFS:
                with Image.open(img_path) as im:
                    orient = _get_exif_orientation(im)
                    dpi_x, dpi_y = _normalize_dpi(im.info.get("dpi"), default=default_dpi)
                    w_px, h_px = im.size
                    if orient in (0, 1):
                        # 无 EXIF 旋转：直接复用原始 JPEG 字节流，完全无损直嵌
                        with open(img_path, "rb") as f:
                            raw_bytes = f.read()
                        w_pt = max(1.0, w_px * 72.0 / dpi_x)
                        h_pt = max(1.0, h_px * 72.0 / dpi_y)
                        page = pdf.new_page(width=w_pt, height=h_pt)
                        page.insert_image(page.rect, stream=raw_bytes)
                    else:
                        # 存在 EXIF 旋转标记：按视觉方向转正后高质量写入
                        work = ImageOps.exif_transpose(im).convert("RGB")
                        w_pt = max(1.0, work.width * 72.0 / dpi_x)
                        h_pt = max(1.0, work.height * 72.0 / dpi_y)
                        buf = BytesIO()
                        work.save(buf, format="JPEG", quality=95, subsampling=0)
                        page = pdf.new_page(width=w_pt, height=h_pt)
                        page.insert_image(page.rect, stream=buf.getvalue())
                    page_count += 1
            elif ext in _TIFF_SUFS:
                with Image.open(img_path) as im:
                    n_frames = max(1, int(getattr(im, "n_frames", 1) or 1))
                    for fi in range(n_frames):
                        im.seek(fi)
                        _insert_pil_page_to_pdf(pdf, im, default_dpi=default_dpi)
                        page_count += 1
            else:
                with Image.open(img_path) as im:
                    _insert_pil_page_to_pdf(pdf, im, default_dpi=default_dpi)
                    page_count += 1

        meta = {
            "producer": "Umi-OCR & PyMuPDF v" + fitz.VersionBind,
            "creator": "Umi-OCR Archive Builder",
        }
        pdf.set_metadata(meta)
        _atomic_save_pdf(pdf, out_pdf_path, deflate=True)
    finally:
        pdf.close()

    return page_count


def _prepare_tiff_frame(frame: Image.Image, compression: str) -> Image.Image:
    work = ImageOps.exif_transpose(frame)
    if work.mode in ("RGBA", "LA") or (work.mode == "P" and "transparency" in work.info):
        rgba = work.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        work = bg
    elif work.mode not in ("1", "L", "RGB"):
        work = work.convert("RGB")
    # JPEG-in-TIFF 不支持 1-bit 模式，转为灰度 L
    if compression == "jpeg" and work.mode == "1":
        work = work.convert("L")
    return work.copy()


def build_multipage_tiff(
    image_paths: List[str],
    out_tif_path: str,
    compression: str = "tiff_lzw",
    default_dpi: float = 300.0,
) -> int:
    """
    将一组图片（支持 JPG/PNG/BMP/WebP/单页或多页 TIFF）合并导出为多页 TIFF。
    compression 可选：'tiff_lzw'（无损 LZW，默认）、'tiff_adobe_deflate'（无损 Deflate）、'jpeg'（紧凑有损）。
    返回总页数。
    """
    if not image_paths:
        raise ValueError("图像列表为空，无法生成多页 TIFF。")

    comp = (compression or "tiff_lzw").strip().lower()
    if comp not in ("tiff_lzw", "tiff_adobe_deflate", "jpeg"):
        comp = "tiff_lzw"

    frames: List[Image.Image] = []
    first_dpi: Tuple[float, float] = (default_dpi, default_dpi)
    try:
        for img_path in image_paths:
            with Image.open(img_path) as im:
                n_frames = max(1, int(getattr(im, "n_frames", 1) or 1))
                for fi in range(n_frames):
                    im.seek(fi)
                    if not frames:
                        first_dpi = _normalize_dpi(im.info.get("dpi"), default=default_dpi)
                    frames.append(_prepare_tiff_frame(im, comp))

        parent = os.path.dirname(os.path.abspath(out_tif_path))
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
        tmp_path = out_tif_path + ".tmp"
        save_kwargs = {
            "format": "TIFF",
            "save_all": True,
            "append_images": frames[1:],
            "compression": comp,
            "dpi": (round(first_dpi[0]), round(first_dpi[1])),
        }
        if comp == "jpeg":
            save_kwargs["quality"] = 85
        try:
            frames[0].save(tmp_path, **save_kwargs)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise
        os.replace(tmp_path, out_tif_path)
        return len(frames)
    finally:
        for fr in frames:
            try:
                fr.close()
            except Exception:
                pass
