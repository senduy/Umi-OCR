# ===============================================
# =============== 文档 - 任务管理器 ===============
# ===============================================

# API所有页数page 均为1开始

import fitz  # PyMuPDF
import queue
import threading
import time
import math
from PIL import Image
from io import BytesIO

from umi_log import logger
from .mission import Mission
from .mission_ocr import MissionOCR
from .ocr_pool import compute_auto_workers, get_doc_worker_profile, OcrWorkerPool
from ..ocr.tbpu import getParser
from ..ocr.tbpu import IgnoreArea
from ..ocr.tbpu.parser_tools.paragraph_parse import word_separator  # 上下句间隔符
from ..ocr.doc_enhance import (
    preprocess_page_image,
    build_adaptive_tiles,
    compute_tile_edge_distance,
    deduplicate_tile_boxes,
    prepare_offline_pass2_crops,
    apply_offline_pass2_results,
    apply_gov_doc_post_fix,
    pil_to_png_bytes,
)

MinSize = 1080  # 最小渲染分辨率（兼容旧默认值）
DefaultDpi = 300  # 默认高精渲染 DPI
MaxRenderSide = 5600  # 单页渲染长边上限，防止超大幅面图纸内存暴涨
MaxRenderSideHighDpi = 7600  # 高DPI(>=500)渲染长边上限，保证600 DPI A4不被压糊

# 合法文件后缀
DocSuf = [
    ".pdf",
    ".xps",
    ".epub",
    ".mobi",
    ".fb2",
    ".cbz",
]


class FitzOpen:
    def __init__(self, path):
        self._path = path
        self._doc = None

    def __enter__(self):
        self._doc = fitz.open(self._path)
        return self._doc

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._doc.close()


# https://pymupdf.readthedocs.io/en/latest/matrix.html#matrix
# 从变换矩阵中提取角度值，返回0~359整数
def transform_to_rotation(matrix):
    # [1, 0, 0, 1, 0, 0] -> [cos(deg), sin(deg), -sin(deg), cos(deg), 0, 0].
    a, b, c, d, _, _ = matrix
    # 处理缩放和反射
    scale = math.sqrt(a**2 + b**2)
    if scale < 1e-6:
        return 0
    # 归一化以消除缩放影响
    cos_theta = a / scale
    sin_theta = b / scale
    # 检查反射
    determinant = a * d - b * c
    if determinant < 0:
        # 反射情况，调整角度计算
        cos_theta = -cos_theta
    theta_rad = math.atan2(sin_theta, cos_theta)
    theta_deg = math.degrees(theta_rad)
    rounded_deg = round(theta_deg) % 360
    return rounded_deg


class _MissionDocClass(Mission):
    def __init__(self):
        super().__init__()
        self._schedulingMode = "1234"  # 调度方式：顺序
        self._minInterval = 0.1  # msnTask最短调用间隔
        self._lastCallTime = 0  # 上一次调用时间

    # 添加一个文档任务
    # msnInfo: { 回调函数"onXX", 参数"argd":{"tbpu.xx", "ocr.xx"} }
    # msnPath: 单个文档路径
    # pageRange: 页数范围。可选： None 全部页 , [1,3] 页面范围（含开头结束）。
    # pageList: 指定多个页数。可选： [] 使用pageRange设置 , [1,2,3] 指定页数
    # password: 密码（非必填）
    def addMission(self, msnInfo, msnPath, pageRange=None, pageList=[], password=""):
        # =============== 加载文档，获取文档操作对象 ===============
        try:
            doc = fitz.open(msnPath)
        except Exception as e:
            return f"[Error] fitz.open error: {msnPath} {e}"
        submitted = False
        try:
            if doc.is_encrypted and not doc.authenticate(password):
                if password:
                    msg = f"[Error] Incorrect password. 文档已加密，密码错误。 [{password}]"
                else:
                    msg = "[Error] Doc encrypted. 文档已加密，请提供密码。"
                return msg
            msnInfo["doc"] = doc
            msnInfo["path"] = msnPath
            msnInfo["password"] = password
            # =============== 拦截 onEnd ===============
            msnInfo["sourceOnEnd"] = msnInfo["onEnd"] if "onEnd" in msnInfo else None
            msnInfo["onEnd"] = self._preOnEnd
            # =============== pageRange 页面范围 ===============
            page_count = doc.page_count
            if len(pageList) == 0:
                if isinstance(pageRange, (tuple, list)) and len(pageRange) == 2:
                    a, b = pageRange[0], pageRange[1]
                    if a < 0:
                        a += page_count + 1
                    if b < 0:
                        b += page_count + 1
                    if a < 1:
                        return f"[Error] pageRange {pageRange} 范围起始不能小于1"
                    if b > page_count:
                        return f"[Error] pageRange {pageRange} 范围结束不能大于页数 {doc.page_count}"
                    if a > b:
                        return f"[Error] pageRange {pageRange} 范围错误"
                    pageList = list(range(a - 1, b))
                else:
                    pageList = list(range(0, page_count))
            # 检查页数列表合法性
            if len(pageList) == 0:
                return "[Error] 页数列表为空"
            for p in pageList:
                if not isinstance(p, int):
                    return "[Error] 页数列表内容非整数"
                if not 0 <= p < page_count:
                    return f"[Error] 页数列表超出 1~{page_count} 范围"
            msnInfo["pageList"] = pageList
            # =============== tbpu文本块后处理 msnInfo["tbpu"] ===============
            argd = msnInfo["argd"]  # 参数
            msnInfo["tbpu"] = []
            msnInfo["ignoreArea"] = {}
            # 忽略区域
            if "tbpu.ignoreArea" in argd:
                iArea = argd["tbpu.ignoreArea"]
                if isinstance(iArea, list) and len(iArea) > 0:
                    msnInfo["ignoreArea"]["obj"] = IgnoreArea(iArea)
                    # 范围，负数转为倒数第x页
                    igStart = argd.get("tbpu.ignoreRangeStart", 1)
                    igEnd = argd.get("tbpu.ignoreRangeEnd", page_count)
                    if igStart < 0:
                        igStart += page_count + 1
                    if igEnd < 0:
                        igEnd += page_count + 1
                    msnInfo["ignoreArea"]["start"] = igStart - 1  # -1是将起始1页转为起始0页
                    msnInfo["ignoreArea"]["end"] = igEnd - 1
                    logger.debug(f"忽略区域范围： {igStart} ~ {igEnd} 。")
            # 获取排版解析器对象
            if "tbpu.parser" in argd:
                msnInfo["tbpu"].append(getParser(argd["tbpu.parser"]))
            # 可选 VLM 视觉模型增强（默认关闭，纯离线 CPU 运行不加载不联网）
            msnInfo["vlm"] = None
            if argd.get("doc.vlmEnable", False):
                vlm_url = str(argd.get("doc.vlm.url", "") or "").strip()
                if vlm_url:
                    try:
                        from ..ocr.vlm_client import VlmRefiner

                        msnInfo["vlm"] = VlmRefiner(
                            url=vlm_url,
                            api_key=str(argd.get("doc.vlm.apiKey", "") or ""),
                            model=str(argd.get("doc.vlm.model", "") or ""),
                            mode=str(argd.get("doc.vlm.mode", "lowScore") or "lowScore"),
                            min_score=float(argd.get("doc.vlm.minScore", 0.90) or 0.90),
                            timeout=int(argd.get("doc.vlm.timeout", 60) or 60),
                            concurrency=int(argd.get("doc.vlm.concurrency", 4) or 4),
                            local_only=bool(argd.get("doc.vlm.localOnly", True)),
                            prompt_scene=str(argd.get("doc.vlm.promptScene", "gov") or "gov"),
                            custom_prompt=str(argd.get("doc.vlm.customPrompt", "") or ""),
                            disable_thinking=bool(argd.get("doc.vlm.disableThinking", False)),
                        )
                        logger.info(
                            f"已启用 VLM 视觉增强：{msnInfo['vlm'].url_info['kind_label']} -> {msnInfo['vlm'].endpoint}"
                        )
                    except Exception as e:
                        logger.error(f"初始化 VLM 增强器失败，将回退至纯离线 CPU 模式：{e}")
                else:
                    logger.warning("已勾选启用 VLM 视觉增强，但未填写接口地址 URL，将使用纯离线 CPU 模式。")
            msnID = self.addMissionList(msnInfo, pageList)
            submitted = not (isinstance(msnID, str) and msnID.startswith("[Error]"))
            return msnID
        finally:
            if not submitted:
                try:
                    doc.close()
                except Exception:
                    pass
                msnInfo.pop("doc", None)

    def _get_max_render_side(self, target_dpi):
        return MaxRenderSideHighDpi if int(target_dpi or DefaultDpi) >= 500 else MaxRenderSide

    def _compute_tile_params(self, target_dpi):
        dpi = int(target_dpi or DefaultDpi)
        if dpi >= 500:
            return 2000, 2600, 300
        if dpi >= 380:
            return 1800, 2600, 220
        return 1800, 2600, 160

    def _compute_render_zoom(self, rect, target_dpi, high_acc_offline):
        w = max(abs(rect[2] - rect[0]), 1.0)
        h = max(abs(rect[3] - rect[1]), 1.0)
        if high_acc_offline:
            zoom = max(1.0, float(target_dpi) / 72.0)
            m = min(w, h)
            if m * zoom < MinSize:
                zoom = MinSize / m
            max_side = max(w, h)
            max_render_side = self._get_max_render_side(target_dpi)
            if max_side * zoom > max_render_side:
                zoom = max(1.0, max_render_side / max_side)
            return zoom
        m = min(w, h)
        if m < MinSize:
            return MinSize / m
        return 1.0

    def _render_page_rgb(self, page, zoom, clip=None):
        matrix = fitz.Matrix(zoom, zoom) if abs(zoom - 1.0) > 1e-4 else fitz.Identity
        pix = page.get_pixmap(matrix=matrix, clip=clip, alpha=False)
        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        return img

    def _append_image_tasks(
        self,
        imgs,
        pil_img,
        origin_xy,
        scale_w,
        scale_h,
        high_acc_offline,
        remove_red_seal,
        tile_id_counter,
        target_dpi=DefaultDpi,
    ):
        proc_img = preprocess_page_image(
            pil_img, auto_contrast=high_acc_offline, remove_red_seal=remove_red_seal
        )
        if high_acc_offline:
            max_tile_side, max_tile_width, overlap_px = self._compute_tile_params(
                target_dpi
            )
            tiles = build_adaptive_tiles(
                proc_img,
                max_tile_side=max_tile_side,
                max_tile_width=max_tile_width,
                enable_column_split=True,
                overlap_px=overlap_px,
            )
        else:
            tiles = [
                {
                    "image": proc_img,
                    "x": 0,
                    "y": 0,
                    "w": proc_img.width,
                    "h": proc_img.height,
                    "cut_left": False,
                    "cut_top": False,
                    "cut_right": False,
                    "cut_bottom": False,
                }
            ]
        ox, oy = origin_xy
        multi_tile = len(tiles) > 1
        for tile in tiles:
            tid = tile_id_counter[0] if multi_tile else None
            tile_id_counter[0] += 1
            imgs.append(
                {
                    "bytes": pil_to_png_bytes(tile["image"]),
                    "xy": (ox + tile["x"] * scale_w, oy + tile["y"] * scale_h),
                    "scale_w": scale_w,
                    "scale_h": scale_h,
                    "_tile_id": tid,
                    "_tile_info": tile if multi_tile else None,
                }
            )
        return proc_img

    def _prepare_ocr_argd(self, argd, high_acc_offline):
        ocrArgd = {}
        for k in argd:
            if k.startswith("ocr."):
                ocrArgd[k] = argd[k]
        # 开启离线高精度模式时，防止默认 960/1024 的低边长上限把 300 DPI 分块再次糊化
        if high_acc_offline:
            for k, v in list(ocrArgd.items()):
                if not isinstance(v, (int, float)):
                    continue
                if k.endswith(".maxSideLen") or k == "ocr.maxSideLen":
                    if 0 < v < 2560:
                        ocrArgd[k] = 2560
                elif k.endswith(".limit_side_len") or k == "ocr.limit_side_len":
                    if 0 < v < 2880:
                        ocrArgd[k] = 2880
        return ocrArgd

    def _process_page(
        self,
        doc,
        msnInfo,
        pno,
        ocr_runner=None,
        tbpu_list=None,
        cancel_event=None,
        apply_throttle=True,
    ):  # 执行单页识别逻辑，支持单进程与多进程工作线程复用
        page = doc[pno]  # 页面对象
        argd = msnInfo["argd"]  # 参数
        extractionMode = argd.get("doc.extractionMode", "mixed")  # OCR内容模式
        """ mixed - 混合OCR/拷贝文本
            fullPage - 整页强制OCR
            imageOnly - 仅OCR图片
            textOnly - 仅拷贝原有文本 """
        target_dpi = int(argd.get("doc.dpi", DefaultDpi) or DefaultDpi)
        high_acc_offline = bool(argd.get("doc.highAccOffline", True))
        remove_red_seal = bool(argd.get("doc.removeRedSeal", False))
        gov_post_fix = bool(argd.get("doc.govPostFix", True))
        errMsg = ""  # 本次任务流程的异常信息

        if cancel_event is not None and cancel_event.is_set():
            return {"code": 101, "data": ""}

        # =============== 提取图片和原文本 ===============
        imgs = []  # 待OCR的图片列表
        tbs = []  # text box 文本块列表
        page_rotation = page.rotation  # 获取页面的旋转角度
        page_img_cache = None  # 缓存高清整页图，供离线二阶段复核与可选 VLM 复用
        tile_id_counter = [0]
        has_tiled_ocr = False

        if extractionMode == "fullPage":  # 模式：整页强制OCR
            rect = page.rect
            zoom = self._compute_render_zoom(rect, target_dpi, high_acc_offline)
            raw_page_img = self._render_page_rgb(page, zoom)
            scale = 1.0 / zoom
            before_cnt = len(imgs)
            page_img_cache = self._append_image_tasks(
                imgs,
                raw_page_img,
                (0.0, 0.0),
                scale,
                scale,
                high_acc_offline,
                remove_red_seal,
                tile_id_counter,
                target_dpi=target_dpi,
            )
            if len(imgs) - before_cnt > 1:
                has_tiled_ocr = True
        else:
            # 获取元素 https://pymupdf.readthedocs.io/en/latest/_images/img-textpage.png
            # https://pymupdf.readthedocs.io/en/latest/textpage.html#structure-of-dictionary-outputs
            # 确保越界图像能被采集 https://github.com/pymupdf/PyMuPDF/issues/3171
            p = page.get_text("dict", clip=fitz.INFINITE_RECT())
            for t in p["blocks"]:  # 遍历区块（段落）
                # ========== 获取图片 ==========
                if t["type"] == 1 and (
                    extractionMode == "imageOnly" or extractionMode == "mixed"
                ):
                    # 提取图片相对旋转角，加上页面旋转角，得到图片绝对旋转角
                    transform = t["transform"]
                    img_rotation = transform_to_rotation(transform)
                    abs_rotation = round(page_rotation + img_rotation) % 360
                    img_bytes = t["image"]  # 图片字节
                    # get_text("dict") 返回的是未旋转坐标系下的 bbox，需映射到视觉坐标系 page.rect
                    img_rect = fitz.Rect(t["bbox"])
                    if page_rotation != 0:
                        img_rect = img_rect * page.rotation_matrix
                    w1, h1 = img_rect.width, img_rect.height
                    w2, h2 = t["width"], t["height"]
                    if w1 <= 0.5 or h1 <= 0.5 or w2 <= 0 or h2 <= 0:
                        continue
                    if page_rotation != 0 or img_rotation != 0:
                        logger.debug(
                            f"P{pno}-{len(imgs)} 旋转：页面{page_rotation}°，图片{img_rotation}°，绝对{abs_rotation}°"
                        )
                    pimg = None
                    # 非 90° 整倍倾斜图片：直接按视觉裁剪区高精渲染，彻底规避外接盒失真
                    if abs_rotation % 90 != 0:
                        clip_rect = img_rect & page.rect
                        if clip_rect.width > 1 and clip_rect.height > 1:
                            zoom = self._compute_render_zoom(clip_rect, target_dpi, high_acc_offline)
                            pimg = self._render_page_rgb(page, zoom, clip=clip_rect)
                            img_rect = clip_rect
                            w1, h1 = img_rect.width, img_rect.height
                    if pimg is None:
                        try:
                            with Image.open(BytesIO(img_bytes)) as raw_im:
                                pimg = raw_im.convert("RGB")
                                if abs_rotation != 0:
                                    # PDF 旋转为顺时针，PIL.rotate 为逆时针
                                    pimg = pimg.rotate(-abs_rotation, expand=True)
                        except Exception:
                            logger.error(
                                "读取或旋转文档图片异常。", exc_info=True, stack_info=True
                            )
                            pimg = None
                    if pimg is None or pimg.width <= 0 or pimg.height <= 0:
                        continue
                    # 在旋转完成后再计算最终宽高缩放比例（修复 90°/270° 旋转宽高互换错位 Bug）
                    scale_w = w1 / float(pimg.width)
                    scale_h = h1 / float(pimg.height)
                    before_cnt = len(imgs)
                    self._append_image_tasks(
                        imgs,
                        pimg,
                        (img_rect.x0, img_rect.y0),
                        scale_w,
                        scale_h,
                        high_acc_offline,
                        remove_red_seal,
                        tile_id_counter,
                        target_dpi=target_dpi,
                    )
                    if len(imgs) - before_cnt > 1:
                        has_tiled_ocr = True
                # ========== 获取文本块 ==========
                elif t["type"] == 0 and (
                    extractionMode == "textOnly" or extractionMode == "mixed"
                ):
                    l = len(t["lines"]) - 1
                    for index, line in enumerate(t["lines"]):  # 遍历每一行
                        # 拼接该行所有子文本块的内容
                        text = ""
                        for span in line["spans"]:
                            text += span["text"]
                        # 提取其他信息，组装为OCR文本块格式
                        if text:
                            # 获取该行的的包围盒
                            b = line["bbox"]
                            if page_rotation == 0:  # 页面没有旋转，直接提取
                                box = [
                                    [b[0], b[1]],
                                    [b[2], b[1]],
                                    [b[2], b[3]],
                                    [b[0], b[3]],
                                ]
                            else:  # 页面有旋转，默认文本行无相对旋转，则反向消除文本的绝对旋转
                                # https://pymupdf.readthedocs.io/en/latest/page.html#Page.derotation_matrix
                                rotation_matrix = page.rotation_matrix
                                b01 = fitz.Point(b[0], b[1]) * rotation_matrix
                                b23 = fitz.Point(b[2], b[3]) * rotation_matrix
                                x0 = min(b01.x, b23.x)
                                x1 = max(b01.x, b23.x)
                                y0 = min(b01.y, b23.y)
                                y1 = max(b01.y, b23.y)
                                box = [
                                    [x0, y0],
                                    [x1, y0],
                                    [x1, y1],
                                    [x0, y1],
                                ]
                            # 组装文本块
                            tb = {
                                "box": box,
                                "text": text,
                                "score": 1,
                                "end": "\n" if index == l else "",  # 结尾符
                                "from": "text",  # 来源：直接提取文本
                            }
                            tbs.append(tb)
        # 补充结尾符
        for i1 in range(len(tbs) - 1):
            if tbs[i1]["end"]:  # 跳过已有结尾符的
                continue
            i2 = i1 + 1
            sep = word_separator(tbs[i1]["text"][-1], tbs[i2]["text"][0])
            tbs[i1]["end"] = sep

        if cancel_event is not None and cancel_event.is_set():
            return {"code": 101, "data": ""}

        # =============== 调用OCR，将 imgs 的内容提取出来放入 tbs ===============
        ocrArgd = {}
        ocr_tbs = []
        if imgs:
            ocrArgd = self._prepare_ocr_argd(argd, high_acc_offline)
            # 调用OCR，单进程走全局 MissionOCR 队列，多进程走当前线程专属 worker 实例
            if ocr_runner is None:
                ocrList = MissionOCR.addMissionWait(ocrArgd, imgs)
            else:
                ocrList = ocr_runner(imgs)
            # 整理OCR结果
            for o in ocrList:
                res = o["result"]
                if res["code"] == 100:
                    x, y = o["xy"]
                    scale_w = o["scale_w"]
                    scale_h = o["scale_h"]
                    tid = o.get("_tile_id")
                    tinfo = o.get("_tile_info")
                    for r in res["data"]:
                        if tinfo is not None:
                            r["_tile_id"] = tid
                            r["_edge_dist"] = compute_tile_edge_distance(r["box"], tinfo)
                        # 将所有文本块的坐标，从图片相对坐标系，转为页面绝对坐标系
                        for bi in range(4):
                            r["box"][bi][0] = r["box"][bi][0] * scale_w + x
                            r["box"][bi][1] = r["box"][bi][1] * scale_h + y
                        r["from"] = "ocr"  # 来源：OCR
                        ocr_tbs.append(r)
                elif res["code"] != 101:
                    errMsg += f'[Error] OCR code:{res["code"]} msg:{res["data"]}\n'

            # 跨切片重叠去重
            if has_tiled_ocr and ocr_tbs:
                ocr_tbs = deduplicate_tile_boxes(ocr_tbs)
            else:
                for r in ocr_tbs:
                    r.pop("_tile_id", None)
                    r.pop("_edge_dist", None)

            tbs.extend(ocr_tbs)

        if cancel_event is not None and cancel_event.is_set():
            return {"code": 101, "data": ""}

        # =============== 离线 CPU 二阶段高清复核（默认纯离线） ===============
        has_ocr_tbs = any(tb.get("from") == "ocr" for tb in tbs)
        if high_acc_offline and has_ocr_tbs:
            has_low_score = any(
                tb.get("from") == "ocr" and float(tb.get("score", 1.0)) < 0.85
                for tb in tbs
            )
            if has_low_score:
                if page_img_cache is None:
                    zoom = self._compute_render_zoom(page.rect, target_dpi, True)
                    raw_img = self._render_page_rgb(page, zoom)
                    page_img_cache = preprocess_page_image(
                        raw_img, auto_contrast=True, remove_red_seal=remove_red_seal
                    )
                crops = prepare_offline_pass2_crops(page_img_cache, page.rect, tbs, min_score=0.85)
                if crops:
                    crop_indices = [c[0] for c in crops]
                    crop_msns = [c[1] for c in crops]
                    if ocr_runner is None:
                        pass2_res = MissionOCR.addMissionWait(ocrArgd, crop_msns)
                    else:
                        pass2_res = ocr_runner(crop_msns)
                    tbs = apply_offline_pass2_results(tbs, crop_indices, pass2_res)

        if cancel_event is not None and cancel_event.is_set():
            return {"code": 101, "data": ""}

        # =============== 政务公文保守格式纠偏（纯离线正则，零幻觉） ===============
        if gov_post_fix and has_ocr_tbs:
            tbs = apply_gov_doc_post_fix(tbs)

        # =============== 可选 VLM 视觉模型增强（仅勾选启用时执行） ===============
        vlm_refiner = msnInfo.get("vlm")
        if vlm_refiner is not None and has_ocr_tbs:
            if page_img_cache is None:
                zoom = self._compute_render_zoom(page.rect, target_dpi, True)
                raw_img = self._render_page_rgb(page, zoom)
                page_img_cache = preprocess_page_image(
                    raw_img, auto_contrast=high_acc_offline, remove_red_seal=remove_red_seal
                )
            tbs = vlm_refiner.refine_page(page_img_cache, page.rect, tbs)

        # =============== tbpu文本块后处理 ===============
        # 忽略区域（IgnoreArea 为无状态过滤，可安全跨线程共享）
        if msnInfo["ignoreArea"] and tbs:
            # 检查范围
            igStart = msnInfo["ignoreArea"]["start"]
            igEnd = msnInfo["ignoreArea"]["end"]
            if pno >= igStart and pno <= igEnd:
                tbs = msnInfo["ignoreArea"]["obj"].run(tbs)
        # 其他tbpu（多进程模式下每个工作线程使用独立实例）
        active_tbpu = msnInfo["tbpu"] if tbpu_list is None else tbpu_list
        if active_tbpu and tbs:
            for tbpu in active_tbpu:
                tbs = tbpu.run(tbs)

        # =============== 组装结果字典 resDict ===============
        if errMsg:
            logger.error(f"文档识别异常。P{pno}, errMsg: {errMsg}")
            errMsg = f"[Error] Doc P{pno}\n" + errMsg

        if tbs:  # 有文本
            resDict = {"code": 100, "data": tbs}
        elif errMsg:  # 无文本，有异常
            resDict = {"code": 102, "data": errMsg}
        else:  # 无文本，无异常
            resDict = {"code": 101, "data": ""}

        # ===== 仅提取文本时任务速度过快，频繁回调会导致UI卡死，因此故意引入延迟 =====
        if apply_throttle:
            currentTime = time.time()
            elapsedTime = currentTime - self._lastCallTime
            # 如果与上一次调用的时间差小于最短间隔，则睡至满足最短间隔
            if elapsedTime < self._minInterval:
                t = self._minInterval - elapsedTime
                time.sleep(t)
            self._lastCallTime = currentTime
        return resDict

    def msnTask(self, msnInfo, pno):  # 执行msn。pno为当前页数
        return self._process_page(
            msnInfo["doc"],
            msnInfo,
            pno,
            ocr_runner=None,
            tbpu_list=None,
            cancel_event=None,
            apply_throttle=True,
        )

    def msnRunBatch(self, dictKey, msnInfo, msnList):
        argd = msnInfo.get("argd", {})
        if not bool(argd.get("doc.autoMultiProcess", True)):
            return False
        if argd.get("doc.extractionMode", "mixed") == "textOnly":
            return False

        self._msnMutex.lock()
        pending_pages = list(msnList)
        self._msnMutex.unlock()
        total = len(pending_pages)
        if total <= 1:
            return False

        target_dpi = int(argd.get("doc.dpi", DefaultDpi) or DefaultDpi)
        high_acc_offline = bool(argd.get("doc.highAccOffline", True))
        vlm_obj = msnInfo.get("vlm")
        local_vlm = bool(vlm_obj is not None and getattr(vlm_obj, "is_local", False))
        profile = get_doc_worker_profile(
            target_dpi=target_dpi,
            high_acc_offline=high_acc_offline,
            local_vlm=local_vlm,
        )
        plan = compute_auto_workers(
            total,
            max_workers_cap=profile["max_workers_cap"],
            min_mem_mb_per_worker=profile["min_mem_mb_per_worker"],
            reserve_mem_mb=profile["reserve_mem_mb"],
            min_tasks=profile["min_pages"],
        )
        if plan["workers"] <= 1:
            return False

        ocrArgd = self._prepare_ocr_argd(argd, high_acc_offline)
        pool = OcrWorkerPool(
            plan["workers"],
            MissionOCR.createWorkerApi,
            ocrArgd,
            plan["threads_per_worker"],
        )
        worker_count = pool.start()
        if worker_count < 2:
            logger.warning("文档自动多进程未能启动足够工作进程，自动回退至单进程模式。")
            return False

        logger.info(
            f"文档处理已启用自动多进程：物理核心={plan['phy_cores']}，"
            f"可用内存={plan['avail_mb']}MB，DPI={target_dpi}，"
            f"并发上限={profile['max_workers_cap']}，"
            f"单进程预估内存={profile['min_mem_mb_per_worker']}MB，"
            f"进程数={worker_count}，单进程线程={plan['threads_per_worker']}，"
            f"待处理页数={total}"
        )

        doc_path = msnInfo["path"]
        doc_password = msnInfo.get("password", "")
        task_queue = queue.Queue()
        result_queue = queue.Queue()
        stop_event = threading.Event()
        active_lock = threading.Lock()
        active_workers = [worker_count]

        def _is_interrupted():
            self._msnMutex.lock()
            interrupted = (
                msnInfo["state"] == "stop" or dictKey not in self._msnInfoDict
            )
            self._msnMutex.unlock()
            return interrupted

        def _make_ocr_runner(worker_api):
            def _run_tasks(img_tasks):
                out_list = []
                for task in img_tasks:
                    item = dict(task)
                    if stop_event.is_set():
                        item["result"] = {"code": 803, "data": "任务提前结束。"}
                        out_list.append(item)
                        continue
                    try:
                        if "bytes" in item:
                            r = worker_api.runBytes(item["bytes"])
                        elif "path" in item:
                            r = worker_api.runPath(item["path"])
                        elif "base64" in item:
                            r = worker_api.runBase64(item["base64"])
                        else:
                            r = {"code": 901, "data": "[Error] Unknown OCR task type."}
                    except Exception as e:
                        r = {"code": 902, "data": f"[Error] Worker OCR failed: {e}"}
                    item["result"] = r
                    out_list.append(item)
                return out_list

            return _run_tasks

        def _worker_loop(worker_api):
            local_doc = None
            try:
                local_doc = fitz.open(doc_path)
                if local_doc.is_encrypted and not local_doc.authenticate(doc_password):
                    raise RuntimeError("工作线程打开加密文档失败。")
                local_tbpu = []
                if "tbpu.parser" in argd:
                    local_tbpu.append(getParser(argd["tbpu.parser"]))
                ocr_runner = _make_ocr_runner(worker_api)

                while not stop_event.is_set():
                    try:
                        item = task_queue.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if item is None:
                        break
                    idx, pno = item
                    if stop_event.is_set():
                        break
                    t1 = time.time()
                    try:
                        res = self._process_page(
                            local_doc,
                            msnInfo,
                            pno,
                            ocr_runner=ocr_runner,
                            tbpu_list=local_tbpu,
                            cancel_event=stop_event,
                            apply_throttle=False,
                        )
                    except Exception as e:
                        logger.error(f"多进程文档识别异常。P{pno}: {e}", exc_info=True)
                        res = {"code": 102, "data": f"[Error] Doc P{pno}\n{e}"}
                    t2 = time.time()
                    if isinstance(res, dict):
                        res["time"] = t2 - t1
                        res["timestamp"] = t2
                    result_queue.put((idx, pno, res))
            except Exception as e:
                logger.error(f"多进程文档工作线程初始化失败：{e}", exc_info=True)
            finally:
                if local_doc is not None:
                    try:
                        local_doc.close()
                    except Exception:
                        pass
                with active_lock:
                    active_workers[0] -= 1

        threads = []
        completed = {}
        next_submit = 0
        next_flush = 0
        max_inflight = worker_count * 2
        interrupted_flag = False
        try:
            for w_api in pool.workers:
                t = threading.Thread(target=_worker_loop, args=(w_api,), daemon=True)
                t.start()
                threads.append(t)

            while next_flush < total:
                if _is_interrupted():
                    interrupted_flag = True
                    stop_event.set()
                    break

                while (
                    next_submit < total
                    and (next_submit - next_flush) < max_inflight
                    and not stop_event.is_set()
                ):
                    if _is_interrupted():
                        interrupted_flag = True
                        stop_event.set()
                        break
                    pno = pending_pages[next_submit]
                    msnInfo["onReady"](msnInfo, pno)
                    task_queue.put((next_submit, pno))
                    next_submit += 1

                if stop_event.is_set():
                    interrupted_flag = True
                    break

                try:
                    idx, pno, res = result_queue.get(timeout=0.1)
                    completed[idx] = (pno, res)
                except queue.Empty:
                    with active_lock:
                        alive = active_workers[0]
                    if alive == 0 and result_queue.empty():
                        break
                    continue

                # 将已就绪结果一并收齐
                while True:
                    try:
                        idx, pno, res = result_queue.get_nowait()
                        completed[idx] = (pno, res)
                    except queue.Empty:
                        break

                # 严格按页码顺序回调上报并弹出已完成的页
                while next_flush in completed:
                    done_pno, done_res = completed.pop(next_flush)
                    self._msnMutex.lock()
                    if msnInfo["state"] == "stop" or dictKey not in self._msnInfoDict:
                        self._msnMutex.unlock()
                        interrupted_flag = True
                        stop_event.set()
                        break
                    if len(msnList) > 0:
                        msnList.pop(0)
                    self._msnMutex.unlock()
                    msnInfo["onGet"](msnInfo, done_pno, done_res)
                    next_flush += 1
        finally:
            stop_event.set()
            for _ in range(len(threads)):
                task_queue.put(None)
            # 若为用户暂停/停止，主动结束工作子进程以立刻解除管道阻塞
            if interrupted_flag:
                pool.close()
            for t in threads:
                t.join(timeout=10.0)
            pool.close()

        return True

    # 获取一个文档的信息，如页数
    def getDocInfo(self, path):
        try:
            with FitzOpen(path) as doc:
                info = {
                    "path": path,
                    "page_count": doc.page_count,
                    "is_encrypted": doc.is_encrypted,
                }
                return info
        except Exception as e:
            return {"path": path, "error": e}

    # 结束前的处理
    def _preOnEnd(self, msnInfo, msg):
        # 先关闭文档对象，再触发原本的 onEnd ，防止新文档保存到原路径或清理临时 PDF 时的冲突
        doc = msnInfo.get("doc")
        msnInfo["doc"] = None
        if doc is not None:
            try:
                doc.close()
            except Exception:
                logger.warning("关闭源文档句柄失败。", exc_info=True)
        if msnInfo["sourceOnEnd"]:
            msnInfo["sourceOnEnd"](msnInfo, msg)


# 全局 DOC 任务管理器
MissionDOC = _MissionDocClass()
