# 双层可搜索 searchable pdf
# https://github.com/pymupdf/PyMuPDF/discussions/2299

import math
import os
import fitz  # PyMuPDF

from umi_log import logger
from .output import Output


def _is_cjk_char(ch):
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3040 <= code <= 0x30FF
        or 0x3130 <= code <= 0x318F
        or 0xAC00 <= code <= 0xD7AF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
    )


class OutputPdfLayered(Output):
    def __init__(self, argd):
        self.dir = argd["outputDir"]  # 输出路径（文件夹）
        self.originPath = argd["originPath"]  # 原始文件路径
        self.fileName = argd["outputFileName"]  # 文件名
        self.password = argd["password"]  # 密码
        self.cleanPdfName = bool(argd.get("cleanPdfName", False))
        ext = ".pdf" if self.cleanPdfName else ".layered.pdf"
        candidate_path = f"{self.dir}/{self.fileName}{ext}"
        # 安全保护：禁止覆盖原始输入 PDF，若路径冲突则自动回退为 .layered.pdf
        if (
            self.cleanPdfName
            and self.originPath
            and os.path.normcase(os.path.abspath(candidate_path))
            == os.path.normcase(os.path.abspath(self.originPath))
        ):
            logger.warning(
                f"输出路径与源 PDF 冲突，自动回退为 .layered.pdf 防止覆盖原件：{candidate_path}"
            )
            candidate_path = f"{self.dir}/{self.fileName}.layered.pdf"
        self.outputPath = candidate_path  # 输出路径
        self.pdf = None
        self.existentPages = []  # 已处理的页数
        self.isInsertFont = False  # 是否有字体嵌入
        self.opacity = 0  # 0 表示双层隐形文字模式（使用 PDF 标准 render_mode=3）
        # 重识前清理原 PDF 中已有的隐形旧 OCR 文字层（不影响可见文字与图片）
        self.stripOldOcrText = bool(argd.get("stripOldOcrText", True))
        try:
            self.font = fitz.Font("cjk")  # 字体
        except Exception as e:
            raise Exception(f"Failed to load cjk font. {e}\n无法加载cjk字体。")
        # 预计算字体上升/下降度量，用于精准校准文字基线与字号
        self._asc = float(getattr(self.font, "ascender", 0.9))
        self._desc = float(getattr(self.font, "descender", -0.2))
        self._span = max(self._asc - self._desc, 0.8)
        self._base_ratio = self._asc / self._span
        try:
            self.pdf = self._getPDF(self.originPath)  # 加载pymupdf对象
        except Exception as e:
            raise Exception(
                f"Failed to load doc file. {e}\n无法加载文档。\n{self.originPath}"
            )

    # 获取pdf文档对象，或将其它类型的文档转为PDF对象
    def _getPDF(self, path):
        # https://github.com/pymupdf/PyMuPDF-Utilities/blob/master/examples/convert-document/convert.py
        doc = fitz.open(path)
        try:
            # 如果已加密，则尝试解密
            if doc.is_encrypted and not doc.authenticate(self.password):
                raise Exception(
                    f'The document is encrypted, and the password "{self.password}" is incorrect.\n文档已加密，输入密码不正确。'
                )
            if doc.is_pdf:
                res_doc = doc
                doc = None
                return res_doc
            b = doc.convert_to_pdf()  # 转换为PDF格式的二进制数据
            pdf = fitz.open("pdf", b)  # 创建PDF文档对象
            try:
                pdf.set_toc(doc.get_toc())  # 复制原始文档的目录
            except Exception:
                logger.warning("pdf.set_toc error", exc_info=True, stack_info=True)
            # 复制原始文档的元数据（如作者、标题等）
            meta = doc.metadata
            if not meta["producer"]:
                meta["producer"] = "Umi-OCR & PyMuPDF v" + fitz.VersionBind
            if not meta["creator"]:
                meta["creator"] = "Umi-OCR & PyMuPDF PDF converter"
            pdf.set_metadata(meta)
            # 复制原始文档的链接
            for pinput in doc:
                links = pinput.get_links()
                pout = pdf[pinput.number]
                for link in links:
                    if link["kind"] == fitz.LINK_NAMED:  # 不处理 named links
                        continue
                    pout.insert_link(link)  # 写入新文档
            return pdf
        finally:
            if doc is not None:
                doc.close()  # 释放原文档

    # 兼容保留：按解析式直接计算适配宽度的字号
    def _calculateFontSize(self, text, w, h):
        if h > w:
            w, h = h, w
        if w <= 0 or not text:
            return 5.0
        unit_len = self.font.text_length(text, fontsize=1.0)
        if unit_len <= 1e-6:
            return max(5.0, float(h))
        return max(1.5, float(w) / unit_len)

    # 仅剥离页面上已有的旧隐形 OCR 文字层（render_mode=3 或 opacity=0），不损伤任何可见文字、图片或矢量图形
    def _stripOldInvisibleText(self, page):
        try:
            traces = page.get_texttrace()
            if not traces:
                return
            vis_rects = []
            invis_rects = []
            for t in traces:
                # get_texttrace() 与 add_redact_annot() 均位于同一未旋转页面坐标系
                r = fitz.Rect(t["bbox"])
                is_invis = t.get("type") == 3 or t.get("opacity", 1.0) == 0
                if is_invis:
                    invis_rects.append(r)
                else:
                    vis_rects.append(r)
            if not invis_rects:
                return
            added = 0
            for r in invis_rects:
                if r.is_empty or r.width <= 0.1 or r.height <= 0.1:
                    continue
                # 安全保护：绝不擦除与可见文字重叠的区域
                if any(r.intersects(vr) for vr in vis_rects):
                    continue
                page.add_redact_annot(r)
                added += 1
            if added > 0:
                page.apply_redactions(
                    images=fitz.PDF_REDACT_IMAGE_NONE,
                    graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                )
        except Exception:
            logger.warning("清理旧隐形文字层失败，跳过清理继续写入。", exc_info=True)

    # 写入单段精确贴合四点四边形的文字（支持任意倾斜角、水平缩放 Tz、基线校准与页面旋转）
    def _insertAlignedSpan(self, page, text, trailing_space, p0, p1, p2, p3, protation):
        if not text:
            return
        dx = p1[0] - p0[0]
        dy = p1[1] - p0[1]
        top_w = math.hypot(dx, dy)
        bot_w = math.hypot(p2[0] - p3[0], p2[1] - p3[1])
        left_h = math.hypot(p3[0] - p0[0], p3[1] - p0[1])
        right_h = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        box_w = 0.5 * (top_w + bot_w)
        box_h = 0.5 * (left_h + right_h)
        if box_w <= 0.5 or box_h <= 0.5 or top_w <= 1e-4:
            return

        # 视觉坐标系（Y 向下）中文本行基线方向角
        theta_deg = math.degrees(math.atan2(dy, dx))
        # 对极小检测抖动（< 0.8°）归零保持水平整洁
        if abs(theta_deg) < 0.8:
            theta_deg = 0.0

        # 由真实行高推导字号，彻底避免宽字距标题字号爆炸遮挡上下行
        fontsize = max(1.5, box_h / self._span)
        nat_w = self.font.text_length(text, fontsize=fontsize)
        if nat_w <= 1e-6:
            return

        # 通过仿射水平缩放 sx 使行宽精准贴合 box_w，严禁反向放大 fontsize 导致遮挡上下行
        sx = box_w / nat_w
        if sx < 0.25:
            sx = 0.25
            fontsize = max(1.5, box_w / (self.font.text_length(text, fontsize=1.0) * sx))
        elif sx > 20.0:
            sx = 20.0

        # 若排版解析指示英文换行需空格，附带尾随空格保证复制文本不粘词
        insert_text = text + (" " if trailing_space else "")

        # 按字体 ascender/descender 比例精确定位基线起点（视觉坐标系）
        bx = p0[0] + (p3[0] - p0[0]) * self._base_ratio
        by = p0[1] + (p3[1] - p0[1]) * self._base_ratio

        # 映射到未旋转 PDF 页面坐标系，并在 morph 中同时叠加水平缩放与总旋转角
        pt = fitz.Point(bx, by) * page.derotation_matrix
        eff_rad = math.radians(theta_deg - protation)
        ux = math.cos(eff_rad)
        uy = math.sin(eff_rad)
        # PyMuPDF morph 矩阵在 PDF Y-up 空间中运行，旋转正弦分量取负号
        mat = fitz.Matrix(sx * ux, -sx * uy, uy, ux, 0, 0)

        if self.opacity == 0:
            # ISO 32000 标准不可见 OCR 文本渲染模式（3 Tr）
            page.insert_text(
                pt,
                insert_text,
                fontsize=fontsize,
                fontname="cjk",
                render_mode=3,
                morph=(pt, mat),
                overlay=True,
            )
        else:
            # 单层纯文本模式（OutputPdfOneLayer）可见渲染
            page.insert_text(
                pt,
                insert_text,
                fontsize=fontsize,
                fontname="cjk",
                render_mode=0,
                stroke_opacity=self.opacity,
                fill_opacity=self.opacity,
                morph=(pt, mat),
                overlay=True,
            )

    # 竖排文本精准写入：中文/日文竖排逐字竖列摆放，西文旋转竖排沿长边旋转贴合
    def _insertVerticalBlock(self, page, text, trailing_space, p0, p1, p2, p3, protation):
        chars = [ch for ch in text if ch not in ("\r", "\n")]
        if not chars:
            return
        non_space = [ch for ch in chars if not ch.isspace()]
        cjk_cnt = sum(1 for ch in non_space if _is_cjk_char(ch))
        cjk_ratio = cjk_cnt / float(max(len(non_space), 1))

        # 西文/数字竖排（如图表纵轴标签）：沿长边方向旋转写入
        if cjk_ratio < 0.35:
            # 若 p0->p3 向下，按从下到上或从上到下写入；以 p3->p0（-90° 向上）为主流图表方向，
            # 将四边形顶点轮转使长边成为文本行方向
            self._insertAlignedSpan(page, text, trailing_space, p3, p0, p1, p2, protation)
            return

        # 中日韩竖排：保证从上到下沿竖列逐字直立放置，划选与阅读完全顺滑
        top_l, top_r = p0, p1
        bot_l, bot_r = p3, p2
        if (top_l[1] + top_r[1]) > (bot_l[1] + bot_r[1]):
            top_l, top_r, bot_l, bot_r = bot_l, bot_r, top_l, top_r

        n = len(chars)
        for i, ch in enumerate(chars):
            t0 = i / float(n)
            t1 = (i + 1) / float(n)
            c0 = (top_l[0] + (bot_l[0] - top_l[0]) * t0, top_l[1] + (bot_l[1] - top_l[1]) * t0)
            c1 = (top_r[0] + (bot_r[0] - top_r[0]) * t0, top_r[1] + (bot_r[1] - top_r[1]) * t0)
            c3 = (top_l[0] + (bot_l[0] - top_l[0]) * t1, top_l[1] + (bot_l[1] - top_l[1]) * t1)
            c2 = (top_r[0] + (bot_r[0] - top_r[0]) * t1, top_r[1] + (bot_r[1] - top_r[1]) * t1)
            self._insertAlignedSpan(
                page, ch, (trailing_space and i == n - 1), c0, c1, c2, c3, protation
            )

    def print(self, res):  # 输出图片结果
        if not self.pdf:
            logger.error("self.pdf 未初始化。")
            return
        pno = res["page"] - 1  # 当前页数
        self.existentPages.append(pno)  # 记录已处理的页面
        if not res["code"] == 100:
            return  # 忽略空白

        page = self.pdf[pno]  # 当前页对象
        protation = page.rotation  # 获取页面旋转角度
        data = res.get("data") or []

        # 判断本页是否有需要写入的新 OCR 文本
        has_ocr_write = any(
            not (self.opacity == 0 and tb.get("from") == "text") and tb.get("text")
            for tb in data
        )
        if not has_ocr_write:
            return

        # 双层模式下，写入新 OCR 文本前先安全清除旧隐形 OCR 文字层，防止双层叠字乱码
        if self.opacity == 0 and self.stripOldOcrText:
            self._stripOldInvisibleText(page)

        # 用 q ... Q 安全包裹原页面内容流，防止原 PDF 残留未闭合变换矩阵影响新写入的文本坐标
        try:
            page.wrap_contents()
        except Exception:
            page.clean_contents()

        isInsertFont = False  # 当前是否进行过字体注入
        for tb in data:
            if self.opacity == 0 and tb.get("from") == "text":
                continue  # 双层（隐形文字）模式下，跳过原 PDF 自带文本，只写入 OCR 文本
            text = tb.get("text", "")
            box = tb.get("box")
            if not text or not box or len(box) < 4:
                continue
            if not isInsertFont:  # 页面插入字体
                self.isInsertFont = isInsertFont = True
                page.insert_font(fontname="cjk", fontbuffer=self.font.buffer)

            trailing_space = tb.get("end") == " "
            # 支持未来或插件提供的词级子框（word_boxes）实现词级精准贴合
            word_boxes = tb.get("word_boxes")
            if isinstance(word_boxes, list) and word_boxes:
                for wi, wb in enumerate(word_boxes):
                    wtext = wb.get("text", "")
                    wbox = wb.get("box")
                    if not wtext or not wbox or len(wbox) < 4:
                        continue
                    is_last = wi == len(word_boxes) - 1
                    self._insertAlignedSpan(
                        page,
                        wtext,
                        trailing_space if is_last else False,
                        wbox[0],
                        wbox[1],
                        wbox[2],
                        wbox[3],
                        protation,
                    )
                continue

            p0, p1, p2, p3 = box[0], box[1], box[2], box[3]
            top_w = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
            left_h = math.hypot(p3[0] - p0[0], p3[1] - p0[1])
            # 识别竖排文本块（高宽比 > 1.35 且字符数 >= 2）
            if left_h > top_w * 1.35 and len(text.strip()) >= 2:
                self._insertVerticalBlock(
                    page, text, trailing_space, p0, p1, p2, p3, protation
                )
            else:
                self._insertAlignedSpan(
                    page, text, trailing_space, p0, p1, p2, p3, protation
                )

    def close(self):  # 释放底层 PyMuPDF 文档句柄（不保存，幂等）
        pdf = self.pdf
        self.pdf = None
        if pdf is not None:
            try:
                pdf.close()
            except Exception:
                logger.warning("关闭 PDF 句柄失败。", exc_info=True)

    def onEnd(self):  # 结束时保存。
        if not self.pdf:
            return
        try:
            # 删除未处理的页数
            for i in range(len(self.pdf) - 1, -1, -1):
                if i not in self.existentPages:
                    self.pdf.delete_page(i)
            logger.info(f"保存{len(self.pdf)}页PDF：{self.outputPath}")
            if self.isInsertFont:  # 有任意页面嵌入字体，则构建字体子集
                try:  # 对于部分PDF，如用txt直接打印的，构建字体子集会失败。
                    self.pdf.subset_fonts()  # 构建字体子集，减小文件大小。需要 fontTools 库
                except Exception:  # TODO: 失败原因？可能文件中实际并没有字体？
                    logger.error("构建字体子集失败。", exc_info=True, stack_info=True)
                # 保存：压缩并进行3级垃圾回收。等同 ez_save
                self.save(self.pdf, self.outputPath, deflate=True, garbage=3)
            else:
                # 无嵌入字体，则直接保存，不压缩
                self.save(self.pdf, self.outputPath)
        finally:
            self.close()

    def save(self, pdf, path, **options):  # 保存并关闭 pdf 对象
        try:
            # 尝试保存到指定路径
            pdf.save(path, **options)
        except Exception:
            # 保存失败，尝试保存到 ".temp" 路径
            tempPath = self.outputPath + ".temp"
            logger.warning(f"保存PDF失败。 path: {path}", exc_info=True)
            try:
                pdf.save(tempPath, **options)
            except Exception as e1:
                logger.error(
                    f"保存PDF到临时路径失败。 tempPath: {tempPath}", exc_info=True
                )
                try:
                    pdf.close()
                except Exception:
                    logger.warning("关闭 PDF 句柄失败。", exc_info=True)
                if self.pdf is pdf:
                    self.pdf = None
                raise Exception(f"[Error] Unable to save PDF to [{tempPath}]: {e1}")
            try:
                pdf.close()
            except Exception:
                logger.warning("关闭 PDF 句柄失败。", exc_info=True)
            if self.pdf is pdf:
                self.pdf = None
            # 已保存到 .temp 并 close 原对象，尝试替换文件
            try:
                if os.path.exists(path):
                    os.remove(path)
                os.rename(tempPath, path)
            except Exception as e2:
                logger.warning(
                    f"保存PDF文件替换失败。保存到临时文件: {tempPath}", exc_info=True
                )

                raise Exception(
                    f"[Warning] Unable to save PDF: [{path}]. Exception: {e2}. Saved to temporary path: [{tempPath}]."
                )
        else:  # 正常结束
            try:
                pdf.close()
            except Exception:
                logger.warning("关闭 PDF 句柄失败。", exc_info=True)
            if self.pdf is pdf:
                self.pdf = None
