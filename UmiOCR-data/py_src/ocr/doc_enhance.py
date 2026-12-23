# =====================================================================
# =============== 纯离线 CPU 文档图像增强与自适应分块模块 ===============
# =====================================================================
#
# 零额外依赖（仅使用内置 Pillow + Python 3.8 标准库），纯 CPU 高速运行：
# 1. 低对比度扫描件自适应增强（不破坏干净原图）
# 2. 红色印章/红字水印通道去除（黑字保留，红章淡化消失）
# 3. 空白行/栏间缝隙自适应分块（XY-Cut 防双栏粘连 + 解除 maxSideLen 糊图）
# 4. 跨块重叠去重（边界优先 NMS，防止切片边界断字或重复框）
# 5. 纯离线二阶段复核（对低置信度疑难行裁剪高清白边拉正重识）

import math
import re
from io import BytesIO
from PIL import Image, ImageChops, ImageFilter, ImageOps

from umi_log import logger

# 公文发文字号年份六角括号保守修复规则（零臆造，仅修正明显错配括号）
_GOV_YEAR_BRACKET_RIGHT_RE = re.compile(r"〔\s*(\d{4})\s*[】\]）\)〕]")
_GOV_YEAR_BRACKET_LEFT_RE = re.compile(r"[【\[（\(]\s*(\d{4})\s*〕")


def remove_red_seal_rgb(img):
    """
    纯 Pillow C 速红章去除（兼顾红头公文标题保留与压章黑字恢复）：
    - 红章像素（R 显著高于 G/B）转为 R 通道灰度并温和提亮（alpha/印泥变浅至接近纸白，
      黑字与深色叠加笔画保持深黑）。
    - 若使用红通道，纯黑字 (15,15,15) 不受影响、红色实心印泥 (220,30,30) 被彻底漂白，
      且实心红章外框与纯红头标题也可用“保留上部红头大字”或温和压章处理：
      当红章像素位于页面上部 18%（红头公文标题区）时转为深灰保留标题可读性；
      页面下部 82%（正文/落款印章区）按 R 通道漂白以彻底清除红章遮挡。
    """
    rgb = img.convert("RGB")
    r, g, b = rgb.split()
    max_gb = ImageChops.lighter(g, b)
    redness = ImageChops.subtract(r, max_gb)
    mask = redness.point(lambda v: 255 if v > 32 else 0)
    bbox = mask.getbbox()
    if not bbox:
        return rgb

    h = rgb.height
    header_y = int(h * 0.22)
    r_clean = r.point(lambda v: min(255, int(v * 1.12 + 16)))
    clean_rgb = Image.merge("RGB", (r_clean, r_clean, r_clean))
    body_result = Image.composite(clean_rgb, rgb, mask)

    # 上部红头区（仅针对顶部大面积红字标题区域）将红度像素转为高对比灰度保留标题文字
    if bbox[1] < header_y and h >= 200:
        header_box = (0, 0, rgb.width, header_y)
        h_rgb = rgb.crop(header_box)
        h_r, h_g, h_b = h_rgb.split()
        h_max_gb = ImageChops.lighter(h_g, h_b)
        h_redness = ImageChops.subtract(h_r, h_max_gb)
        h_mask = h_redness.point(lambda v: 255 if v > 32 else 0)
        # 仅在红头区像素占比适中（像标题文字而非大印章）时保留为深灰
        h_min_gb = ImageChops.darker(h_g, h_b)
        h_dark_red = h_min_gb.point(lambda v: 255 if v < 95 else 0)
        keep_mask = ImageChops.darker(h_mask, h_dark_red)
        if keep_mask.getbbox():
            gray_keep = h_g.point(lambda v: min(255, int(v * 0.85)))
            keep_rgb = Image.merge("RGB", (gray_keep, gray_keep, gray_keep))
            body_header = body_result.crop(header_box)
            blended_header = Image.composite(keep_rgb, body_header, keep_mask)
            body_result.paste(blended_header, header_box)

    return body_result


def auto_enhance_scan_rgb(img):
    """
    自适应扫描件对比度/锐度增强：
    仅在页面明显发灰、泛黄、偏暗或对比度不足时启用，
    对原本黑白分明的清晰电子 PDF 保持原样，避免过度锐化产生噪点。
    """
    rgb = img.convert("RGB")
    gray = rgb.convert("L")
    hist = gray.histogram()
    total = sum(hist)
    if total <= 0:
        return rgb

    # 计算 0.5%、50% 和 98% 分位亮度
    # 注：清晰白底黑字的稀疏公文（墨迹占比常不足 2%）若使用 2% 分位，p2 会被白底拉高到 60~100，
    # 误触发 autocontrast + 强锐化，破坏细宋体笔画导致 PP-OCRv5 等模型吞字或漏数字。
    def _percentile(frac):
        target = total * frac
        acc = 0
        for idx, cnt in enumerate(hist):
            acc += cnt
            if acc >= target:
                return idx
        return 255

    p05 = _percentile(0.005)
    p50 = _percentile(0.50)
    p98 = _percentile(0.98)
    dyn = p98 - p05

    # 空白页或纯色页直接跳过
    if dyn < 12:
        return rgb

    is_dark_or_gray_bg = p98 < 220 or p50 < 215
    is_faded_ink = p05 > 95 or dyn < 145
    if is_dark_or_gray_bg or is_faded_ink:
        rgb = ImageOps.autocontrast(rgb, cutoff=(0.5, 1))
        if is_dark_or_gray_bg:
            rgb = rgb.filter(
                ImageFilter.UnsharpMask(radius=0.8, percent=70, threshold=6)
            )
    return rgb


def preprocess_page_image(img, auto_contrast=True, remove_red_seal=False):
    """执行纯 CPU 离线预处理，返回处理后的 RGB PIL.Image。"""
    work = img.convert("RGB")
    if remove_red_seal:
        work = remove_red_seal_rgb(work)
    if auto_contrast:
        work = auto_enhance_scan_rgb(work)
    return work


def _compute_ink_projections(img, max_dim=480):
    """
    将整页下采样至 <= max_dim，返回 (ds_x, ds_y, gw, gh, ink_grid_bytes, ink_threshold)
    用于毫秒级寻找空白行与双栏纵向缝隙。
    """
    w, h = img.width, img.height
    scale = min(1.0, float(max_dim) / max(w, h, 1))
    gw = max(1, int(round(w * scale)))
    gh = max(1, int(round(h * scale)))
    small = img.convert("L").resize((gw, gh), Image.BILINEAR)
    # 计算 90% 分位作为纸张底色，比底色暗 28 以上的像素视为前景墨迹
    hist = small.histogram()
    total = gw * gh
    acc = 0
    bg_val = 245
    for idx, cnt in enumerate(hist):
        acc += cnt
        if acc >= total * 0.85:
            bg_val = idx
            break
    thresh = max(80, min(225, bg_val - 26))
    data = small.tobytes()
    return w / float(gw), h / float(gh), gw, gh, data, thresh


def _find_vertical_gutter(data, gw, gh, thresh, gy0, gy1):
    """
    在 [gy0, gy1) 行区间内寻找贯穿整段高度的纵向栏间空白缝隙（用于防双栏粘连）。
    若找到有效缝隙，返回缝隙中心 x（缩略图坐标系）；否则返回 None。
    """
    band_h = gy1 - gy0
    if band_h < max(24, int(gh * 0.22)) or gw < 80:
        return None

    # 统计区间内每一列的前景墨迹行数
    col_ink = [0] * gw
    for y in range(gy0, gy1):
        row_off = y * gw
        for x in range(gw):
            if data[row_off + x] < thresh:
                col_ink[x] += 1

    # 允许极少量噪点（<= 1% 高度且 <= 2 像素）
    max_noise = min(2, int(band_h * 0.01))
    # 仅在中部 [26%, 74%] 搜索栏缝，避免误切页边距
    x_start = int(gw * 0.26)
    x_end = int(gw * 0.74)
    min_gutter_w = max(3, int(gw * 0.015))

    best_gutter = None
    best_width = 0
    run_start = None
    for x in range(x_start, x_end + 1):
        is_blank = x < x_end and col_ink[x] <= max_noise
        if is_blank:
            if run_start is None:
                run_start = x
        else:
            if run_start is not None:
                run_w = x - run_start
                if run_w >= min_gutter_w and run_w > best_width:
                    # 校验缝隙左右两侧均存在实质文字墨迹（防止切在半空页上）
                    left_ink = sum(col_ink[max(0, int(gw * 0.05)) : run_start])
                    right_ink = sum(col_ink[x : min(gw, int(gw * 0.95))])
                    min_side_ink = max(band_h * 2, 60)
                    if left_ink >= min_side_ink and right_ink >= min_side_ink:
                        best_width = run_w
                        best_gutter = (run_start + x) // 2
                run_start = None
    return best_gutter


def _split_range_whitespace(ink_counts, length, ds, max_tile_side, overlap_px=160):
    """
    沿一维方向（行或列）在目标分块尺寸附近寻找空白缝隙切分；
    若局部存在纯粹空白缝隙则无损切分（仅留少量安全边距），
    若无空白缝隙则采用 overlap_px 重叠切分确保不截断任何一行文字。
    返回 [(start_px, end_px, cut_start_flag, cut_end_flag), ...]
    """
    if length <= max_tile_side:
        return [(0, length, False, False)]

    step = int(max_tile_side * 0.85)
    min_piece = int(max_tile_side * 0.45)
    search_half = int(max_tile_side * 0.14)
    ranges = []
    cur = 0

    while cur < length:
        if length - cur <= max_tile_side:
            ranges.append((cur, length, cur > 0, False))
            break

        target = cur + step
        lo = max(cur + min_piece, target - search_half)
        hi = min(length - 64, target + search_half)
        g_lo = max(0, int(lo / ds))
        g_hi = min(len(ink_counts) - 1, int(hi / ds))

        # 搜索窗口内墨迹最少的坐标
        best_g = g_lo
        best_val = ink_counts[g_lo]
        for g in range(g_lo, g_hi + 1):
            v = ink_counts[g]
            if v < best_val:
                best_val = v
                best_g = g

        # 若最空白处几乎无墨迹，找到该空白段的中心位置做干净切分
        if best_val <= 1:
            g_l = best_g
            g_r = best_g
            while g_l > g_lo and ink_counts[g_l - 1] <= 1:
                g_l -= 1
            while g_r < g_hi and ink_counts[g_r + 1] <= 1:
                g_r += 1
            cut_px = int(round(((g_l + g_r) * 0.5) * ds))
            cut_px = max(cur + min_piece, min(length - 32, cut_px))
            # 干净空白切分仍留适量微重叠，防止贴边笔画被裁剪
            clean_pad = max(16, int(round(overlap_px * 0.1)))
            end_px = min(length, cut_px + clean_pad)
            ranges.append((cur, end_px, cur > 0, True))
            cur = max(cur + 64, cut_px - clean_pad)
        else:
            # 无纯白缝隙，使用大重叠切分，由后续跨块去重合并
            end_px = min(length, target + overlap_px // 2)
            ranges.append((cur, end_px, cur > 0, True))
            cur = max(cur + 64, target - overlap_px // 2)

    return ranges


def build_adaptive_tiles(
    img, max_tile_side=1800, max_tile_width=2600, enable_column_split=True, overlap_px=160
):
    """
    对高分辨率页面进行空白感知自适应分块（必要时先按大横向空白分段并检测双栏纵缝）。
    注意：普通 300 DPI A4 页面宽约 2480px，默认仅按横向空白行分条（max_tile_side=1800），
    绝不横向截断整行文本（仅在超过 max_tile_width=2600 的超宽图纸或存在纯粹双栏纵缝时才纵向切分）。
    返回 tile 列表，每项为字典：
    {
        "image": PIL.Image,
        "x": int, "y": int, "w": int, "h": int,
        "cut_left": bool, "cut_top": bool, "cut_right": bool, "cut_bottom": bool,
    }
    """
    w, h = img.width, img.height
    # 尺寸未超限且无需分栏保护时直接整图返回
    if h <= max_tile_side and w <= max_tile_width and (not enable_column_split or w < 1000):
        return [
            {
                "image": img,
                "x": 0,
                "y": 0,
                "w": w,
                "h": h,
                "cut_left": False,
                "cut_top": False,
                "cut_right": False,
                "cut_bottom": False,
            }
        ]

    ds_x, ds_y, gw, gh, data, thresh = _compute_ink_projections(img)

    # 计算全局每行墨迹数
    row_ink = [0] * gh
    for y in range(gh):
        row_off = y * gw
        cnt = 0
        for x in range(gw):
            if data[row_off + x] < thresh:
                cnt += 1
        row_ink[y] = cnt

    # 步骤1：寻找横向宽空白带，将“通栏标题/摘要”与“多栏正文”分开考虑
    coarse_bands = [(0, gh)]
    if enable_column_split and w >= 1000 and gh >= 60:
        min_h_gap = max(3, int(gh * 0.012))
        splits = []
        run_s = None
        for y in range(gh):
            if row_ink[y] <= 1:
                if run_s is None:
                    run_s = y
            else:
                if run_s is not None:
                    if y - run_s >= min_h_gap and run_s > 4 and y < gh - 4:
                        splits.append((run_s + y) // 2)
                    run_s = None
        if splits:
            # 合并过小的相邻分段，仅在检测到多栏切换时保留大段
            pts = [0] + splits + [gh]
            merged = []
            cur_s = pts[0]
            for nxt in pts[1:]:
                if nxt - cur_s >= max(16, int(gh * 0.06)) or nxt == gh:
                    merged.append((cur_s, nxt))
                    cur_s = nxt
            if merged:
                coarse_bands = merged

    # 步骤2：对每个横向分段检查是否存在贯穿的双栏纵缝
    regions = []  # (x0, y0, x1, y1, cut_l, cut_t, cut_r, cut_b)
    has_any_column_split = False
    for gy0, gy1 in coarse_bands:
        py0 = max(0, int(round(gy0 * ds_y)))
        py1 = min(h, int(round(gy1 * ds_y)))
        if py1 - py0 < 8:
            continue
        gutter_g = (
            _find_vertical_gutter(data, gw, gh, thresh, gy0, gy1)
            if enable_column_split and w >= 1000
            else None
        )
        if gutter_g is not None:
            has_any_column_split = True
            gx_px = int(round(gutter_g * ds_x))
            pad = 6
            regions.append((0, py0, min(w, gx_px + pad), py1, False, gy0 > 0, True, gy1 < gh))
            regions.append((max(0, gx_px - pad), py0, w, py1, True, gy0 > 0, False, gy1 < gh))
        else:
            regions.append((0, py0, w, py1, False, gy0 > 0, False, gy1 < gh))

    # 如果既没分出多栏、原图宽高又均未超限，直接返回整图（避免无意义碎切）
    if not has_any_column_split and h <= max_tile_side and w <= max_tile_width:
        return [
            {
                "image": img,
                "x": 0,
                "y": 0,
                "w": w,
                "h": h,
                "cut_left": False,
                "cut_top": False,
                "cut_right": False,
                "cut_bottom": False,
            }
        ]

    # 若未触发多栏切分，退回对整页做统一空白行切片（避免粗分导致太多碎块）
    if not has_any_column_split:
        regions = [(0, 0, w, h, False, False, False, False)]

    # 步骤3：对每个 region 若宽/高仍超过 max_tile_side，再做空白感知切片
    tiles = []
    for rx0, ry0, rx1, ry1, rcl, rct, rcr, rcb in regions:
        rw = rx1 - rx0
        rh = ry1 - ry0
        if rw < 8 or rh < 8:
            continue

        # 提取该 region 的局部行/列墨迹投影
        gx0 = max(0, int(rx0 / ds_x))
        gx1 = min(gw, max(gx0 + 1, int(math.ceil(rx1 / ds_x))))
        gy0 = max(0, int(ry0 / ds_y))
        gy1 = min(gh, max(gy0 + 1, int(math.ceil(ry1 / ds_y))))

        if rh > max_tile_side:
            local_row_ink = []
            for gy in range(gy0, gy1):
                off = gy * gw
                c = 0
                for gx in range(gx0, gx1):
                    if data[off + gx] < thresh:
                        c += 1
                local_row_ink.append(c)
            y_slices = _split_range_whitespace(
                local_row_ink, rh, ds_y, max_tile_side, overlap_px=overlap_px
            )
        else:
            y_slices = [(0, rh, False, False)]

        if rw > max_tile_width:
            local_col_ink = []
            for gx in range(gx0, gx1):
                c = 0
                for gy in range(gy0, gy1):
                    if data[gy * gw + gx] < thresh:
                        c += 1
                local_col_ink.append(c)
            x_slices = _split_range_whitespace(
                local_col_ink, rw, ds_x, max_tile_width, overlap_px=overlap_px
            )
        else:
            x_slices = [(0, rw, False, False)]

        for sy0, sy1, y_cut_t, y_cut_b in y_slices:
            for sx0, sx1, x_cut_l, x_cut_r in x_slices:
                tx0 = rx0 + sx0
                ty0 = ry0 + sy0
                tx1 = rx0 + sx1
                ty1 = ry0 + sy1
                if tx1 - tx0 < 8 or ty1 - ty0 < 8:
                    continue
                crop = img.crop((tx0, ty0, tx1, ty1))
                tiles.append(
                    {
                        "image": crop,
                        "x": tx0,
                        "y": ty0,
                        "w": tx1 - tx0,
                        "h": ty1 - ty0,
                        "cut_left": rcl or x_cut_l,
                        "cut_top": rct or y_cut_t,
                        "cut_right": rcr or x_cut_r,
                        "cut_bottom": rcb or y_cut_b,
                    }
                )

    return tiles if tiles else [
        {
            "image": img,
            "x": 0,
            "y": 0,
            "w": w,
            "h": h,
            "cut_left": False,
            "cut_top": False,
            "cut_right": False,
            "cut_bottom": False,
        }
    ]


def _box_aabb(box):
    xs = [p[0] for p in box]
    ys = [p[1] for p in box]
    return min(xs), min(ys), max(xs), max(ys)


def _rect_inter_area(a, b):
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    return (ix1 - ix0) * (iy1 - iy0)


def compute_tile_edge_distance(local_box, tile_info):
    """计算文本框到切片“内部切割边”的最小像素距离（越小越可能被切片截断）。"""
    x0, y0, x1, y1 = _box_aabb(local_box)
    dists = []
    if tile_info["cut_left"]:
        dists.append(x0)
    if tile_info["cut_top"]:
        dists.append(y0)
    if tile_info["cut_right"]:
        dists.append(tile_info["w"] - x1)
    if tile_info["cut_bottom"]:
        dists.append(tile_info["h"] - y1)
    if not dists:
        return 9999.0
    return max(0.0, min(dists))


def deduplicate_tile_boxes(tbs):
    """
    对来自多个重叠切片的 OCR 文本框进行精准去重：
    当两个来自不同切片的文本框严重重叠（IoU >= 0.42 或 小框被覆盖 >= 0.55）时，
    优先保留未贴近切割边界、文本更完整、置信度更高的框。
    """
    if len(tbs) <= 1:
        for tb in tbs:
            tb.pop("_tile_id", None)
            tb.pop("_edge_dist", None)
        return tbs

    # 仅处理含 _tile_id 的 OCR 框，其它框原样保留
    indexed = []
    for tb in tbs:
        aabb = _box_aabb(tb["box"])
        area = max(1e-3, (aabb[2] - aabb[0]) * (aabb[3] - aabb[1]))
        edge_d = float(tb.get("_edge_dist", 9999.0))
        score = float(tb.get("score", 0.0))
        text_len = len(tb.get("text", "").strip())
        # 综合质量分：远离切割边优先 > 文本完整度与置信度
        interior_bonus = 1.0 if edge_d >= 8.0 else 0.0
        quality = (interior_bonus, score * (0.6 + 0.4 * min(text_len, 40) / 40.0), text_len, area)
        indexed.append((tb, aabb, area, quality))

    # 按质量降序保留
    indexed.sort(key=lambda item: item[3], reverse=True)
    kept = []
    for tb, aabb, area, quality in indexed:
        tid = tb.get("_tile_id")
        is_dup = False
        if tid is not None:
            for k_tb, k_aabb, k_area, _ in kept:
                k_tid = k_tb.get("_tile_id")
                if k_tid is None or k_tid == tid:
                    continue
                inter = _rect_inter_area(aabb, k_aabb)
                if inter <= 0.0:
                    continue
                union = area + k_area - inter
                iou = inter / max(union, 1e-3)
                cover = inter / min(area, k_area)
                if iou >= 0.42 or cover >= 0.55:
                    is_dup = True
                    break
        if not is_dup:
            kept.append((tb, aabb, area, quality))

    res = []
    for tb, _, _, _ in kept:
        tb.pop("_tile_id", None)
        tb.pop("_edge_dist", None)
        res.append(tb)
    return res


def prepare_offline_pass2_crops(page_img, page_rect, tbs, min_score=0.85, max_boxes=25):
    """
    纯离线 CPU 二阶段复核准备：
    从 300 DPI 高清原图中裁剪低置信度行，自动拉正倾斜角、补足白边、适度放大并增强对比度，
    返回 [(tb_index, {"bytes": png_bytes}), ...]。
    """
    if page_img is None or not tbs:
        return []

    scale_x = page_img.width / max(float(page_rect.width), 1.0)
    scale_y = page_img.height / max(float(page_rect.height), 1.0)

    candidates = []
    for idx, tb in enumerate(tbs):
        if tb.get("from") != "ocr" or not tb.get("box"):
            continue
        score = float(tb.get("score", 1.0))
        if score < min_score:
            candidates.append((score, idx))

    if not candidates:
        return []

    # 按置信度从低到高排序，限制单页最多重识 max_boxes 行以保证 CPU 耗时可控
    candidates.sort(key=lambda x: x[0])
    candidates = candidates[:max_boxes]

    crops = []
    for _, idx in candidates:
        box = tbs[idx]["box"]
        pts = [(p[0] * scale_x, p[1] * scale_y) for p in box]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        bw = max(1.0, x1 - x0)
        bh = max(1.0, y1 - y0)
        pad = max(6.0, min(bw, bh) * 0.18)

        cx0 = max(0, int(math.floor(x0 - pad)))
        cy0 = max(0, int(math.floor(y0 - pad)))
        cx1 = min(page_img.width, int(math.ceil(x1 + pad)))
        cy1 = min(page_img.height, int(math.ceil(y1 + pad)))
        if cx1 - cx0 < 6 or cy1 - cy0 < 6:
            continue

        crop = page_img.crop((cx0, cy0, cx1, cy1)).convert("RGB")

        # 轻微倾斜拉正（2°~35°）
        dx = pts[1][0] - pts[0][0]
        dy = pts[1][1] - pts[0][1]
        top_len = math.hypot(dx, dy)
        left_len = math.hypot(pts[3][0] - pts[0][0], pts[3][1] - pts[0][1])
        if top_len >= left_len * 1.2 and top_len > 8:
            angle_deg = math.degrees(math.atan2(dy, dx))
            if 2.0 <= abs(angle_deg) <= 35.0:
                crop = crop.rotate(
                    angle_deg, resample=Image.BICUBIC, expand=True, fillcolor=(255, 255, 255)
                )

        # 适度放大极小字行至行高 ~56px，改善 RapidOCR/PaddleOCR 识别头精度
        short_side = min(crop.width, crop.height)
        if short_side < 56:
            up = min(3.0, 56.0 / max(short_side, 1))
            crop = crop.resize(
                (max(1, int(round(crop.width * up))), max(1, int(round(crop.height * up)))),
                Image.BICUBIC,
            )

        # 局部对比度增强 + 24px 纯白边界（极大降低 DBNet 贴边漏字/错字率）
        crop = ImageOps.autocontrast(crop, cutoff=(1, 1))
        crop = crop.filter(ImageFilter.UnsharpMask(radius=1.0, percent=110, threshold=3))
        crop = ImageOps.expand(crop, border=24, fill=(255, 255, 255))

        buf = BytesIO()
        crop.save(buf, format="PNG")
        crops.append((idx, {"bytes": buf.getvalue()}))

    return crops


def apply_offline_pass2_results(tbs, crop_indices, ocr_results):
    """合并离线二阶段重识结果：仅当新结果置信度显著提高时才采纳。"""
    improved = 0
    for idx, o in zip(crop_indices, ocr_results):
        res = o.get("result") or {}
        if res.get("code") != 100 or not res.get("data"):
            continue
        # 按左到右拼接裁剪块内的碎片行
        pieces = sorted(res["data"], key=lambda r: min(p[0] for p in r["box"]))
        texts = [p.get("text", "").strip() for p in pieces if p.get("text", "").strip()]
        if not texts:
            continue
        new_text = " ".join(texts) if len(texts) > 1 and all(ord(t[0]) < 128 for t in texts) else "".join(texts)
        total_chars = sum(max(1, len(p.get("text", ""))) for p in pieces)
        new_score = sum(float(p.get("score", 0.0)) * max(1, len(p.get("text", ""))) for p in pieces) / max(1, total_chars)
        old_score = float(tbs[idx].get("score", 0.0))
        old_text = tbs[idx].get("text", "")

        # 置信度提升 >= 0.03，或原置信度极低（<0.65）且有改善时替换
        if new_text and new_text != old_text and (
            new_score >= old_score + 0.03 or (old_score < 0.65 and new_score > old_score)
        ):
            tbs[idx]["text"] = new_text
            tbs[idx]["score"] = new_score
            improved += 1
    if improved:
        logger.debug(f"离线 CPU 二阶段高清复核改善 {improved}/{len(crop_indices)} 行。")
    return tbs


def fix_gov_doc_text(text):
    """
    政务公文保守格式纠偏（零幻觉，仅修正确定的六角括号错配）：
    例如：某政办发〔2026】88号 -> 某政办发〔2026〕88号
          国办发【2026〕12号 -> 国办发〔2026〕12号
    """
    if not text or not isinstance(text, str):
        return text
    fixed = _GOV_YEAR_BRACKET_RIGHT_RE.sub(r"〔\1〕", text)
    fixed = _GOV_YEAR_BRACKET_LEFT_RE.sub(r"〔\1〕", fixed)
    return fixed


def apply_gov_doc_post_fix(tbs):
    """对 OCR 识别文本块执行保守公文格式纠偏（不改动原 PDF 内嵌文本）。"""
    if not tbs:
        return tbs
    changed = 0
    for tb in tbs:
        if tb.get("from") != "ocr":
            continue
        orig = tb.get("text", "")
        if not orig:
            continue
        fixed = fix_gov_doc_text(orig)
        if fixed != orig:
            tb["text"] = fixed
            changed += 1
    if changed:
        logger.debug(f"公文格式保守纠偏已修正 {changed} 行。")
    return tbs


def pil_to_png_bytes(img):
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
