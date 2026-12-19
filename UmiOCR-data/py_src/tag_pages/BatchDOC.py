# ========================================
# =============== 批量文档页 ===============
# ========================================

import os
import time
import threading
import tempfile

from umi_log import logger
from .page import Page  # 页基类
from ..mission.mission_doc import MissionDOC  # 任务管理器
from ..utils import utils
from ..utils import archive_builder
from ..ocr.output import Output


class BatchDOC(Page):
    def __init__(self, *args):
        super().__init__(*args)
        self._msnID = ""  # 当前正在进行的任务ID（已提交至任务处理器）
        self._pauseMsnID = ""  # 当前正在暂停的任务ID
        self._queuedDocs = []  # 当前正在排队的文档信息（未提交）
        self._argd = None
        self._docArgd = None
        self._tempFiles = {}  # {ui_path: temp_pdf_path}，任务结束后仅清理自己创建的临时 PDF
        self._runEpoch = 0  # 任务代次号，防止停止后后台建档线程误提交新任务

    # 进行任务。
    # docs为列表，每一项为： {path:文档路径, range_start:范围起始, range_end: 范围结束, page_count:总页数, password:密码}
    # 返回一个列表，每项为： {path:文档路径, msnID:任务ID。若[Error]开头则为失败。}
    def msnDocs(self, docs, argd):
        if self._msnID or self._queuedDocs:
            return "[Error] 有任务进行中，不允许提交新任务。"

        # 从 argd 中提取一些条目，组装 docArgd
        prefixes = ["ocr.", "doc.", "tbpu."]  # 要提取的条目前缀
        docArgd = {}
        for k, v in argd.items():
            for prefix in prefixes:
                if k.startswith(prefix):
                    docArgd[k] = v
                    break

        # 记录任务参数
        self._queuedDocs = docs
        self._argd = argd
        self._docArgd = docArgd
        # 提交第一个任务
        self._runNewDoc()

    def msnStop(self):  # 停止当前所有任务
        self._runEpoch += 1
        MissionDOC.stopMissionList(self._msnID)
        self._msnID = ""
        self._queuedDocs = []
        self._argd = None
        self._docArgd = None
        self._cleanupAllTempFiles()

    def _cleanupTempFile(self, ui_path):
        tp = self._tempFiles.pop(ui_path, None)
        if tp and os.path.exists(tp):
            try:
                os.remove(tp)
            except OSError:
                logger.warning(f"清理临时 PDF 失败：{tp}", exc_info=True)

    def _cleanupAllTempFiles(self):
        for ui_path in list(self._tempFiles.keys()):
            self._cleanupTempFile(ui_path)

    def msnPause(self):  # 任务暂停
        self._pauseMsnID = self._msnID
        MissionDOC.pauseMissionList(self._msnID)

    def msnResume(self):  # 任务恢复
        self._pauseMsnID = ""
        MissionDOC.resumeMissionList(self._msnID)

    # 异步测试 VLM 地址自动识别与连通性（避免阻塞 UI 线程）
    def testVlmConnection(self, url, apiKey="", model="", timeout=15, localOnly=True):
        def _run():
            try:
                from ..ocr.vlm_client import test_vlm_connection

                t = min(max(int(timeout or 15), 5), 30)
                res = test_vlm_connection(
                    url, apiKey, model, timeout=t, local_only=bool(localOnly)
                )
            except Exception as e:
                res = {
                    "ok": False,
                    "endpoint": "",
                    "kind_label": "检测异常",
                    "protocol": "",
                    "models": [],
                    "message": str(e),
                }
            self.callQmlInMain("onVlmTestResult", res)

        threading.Thread(target=_run, daemon=True).start()

    # 计算输出目录、输出文件名与子目录策略（兼容原生文档与图像档案分组）
    def _resolveOutputMeta(self, argd, ui_path, doc_name, rel_dir, pageRange, pageCount):
        if argd["mission.dirType"] == "source":
            outputDir = os.path.dirname(ui_path)
        else:
            d = os.path.abspath(argd["mission.dir"])
            if bool(argd.get("mission.archive.keepSubDir", False)) and rel_dir:
                d = os.path.join(d, rel_dir)
            if not os.path.exists(d):
                try:
                    os.makedirs(d)
                except OSError:
                    return None, f"[Error] 无法创建路径 {d}"
            outputDir = d

        startTimestamp = time.time()
        startDatetime = time.strftime(
            r"%Y-%m-%d %H:%M:%S", time.localtime(startTimestamp)
        )
        startDatetimeUser = argd["mission.datetimeFormat"].replace(
            r"%unix", str(startTimestamp)
        )
        startDatetimeUser = time.strftime(
            startDatetimeUser, time.localtime(startTimestamp)
        )
        nameTemplate = argd["mission.fileNameFormat"]
        nameTemplate = nameTemplate.replace(r"%date", startDatetimeUser)
        rangeStr = ""
        if pageRange[1] - pageRange[0] + 1 < pageCount:
            if pageRange[1] == pageRange[0]:
                rangeStr = f"(p{pageRange[0]})"
            else:
                rangeStr = f"(p{pageRange[0]}-{pageRange[1]})"
        nameTemplate = nameTemplate.replace(r"%range", rangeStr)
        fileNameStr = doc_name if doc_name else os.path.splitext(os.path.basename(ui_path))[0]
        outputFileName = nameTemplate.replace(r"%name", fileNameStr)
        if not utils.allowedFileName(outputFileName):
            return (
                None,
                f'[Error] 文件名【{outputFileName}】含有不允许的字符。\n不允许含有下列字符： \\  /  :  *  ?  "  <  >  |',
            )
        return (
            {
                "outputDir": outputDir,
                "outputFileName": outputFileName,
                "startDatetime": startDatetime,
            },
            "",
        )

    # 初始化输出器列表。成功返回输出器列表 output 。失败返回 "失败信息"
    def _initOutputList(
        self, argd, path, pageRange, pageCount, password="", meta=None, layered_dir=None
    ):
        if meta is None:
            meta, err = self._resolveOutputMeta(argd, path, "", "", pageRange, pageCount)
            if err:
                return err

        outputDir = layered_dir if layered_dir else meta["outputDir"]
        if layered_dir and not os.path.exists(layered_dir):
            try:
                os.makedirs(layered_dir)
            except OSError:
                return f"[Error] 无法创建路径 {layered_dir}"

        outputArgd = {
            "outputDir": outputDir,  # 输出路径
            "outputDirType": argd["mission.dirType"],  # 输出目录类型，"source" 为原文件目录
            "outputFileName": meta["outputFileName"],  # 输出文件名（前缀）
            "startDatetime": meta["startDatetime"],  # 开始日期
            "ignoreBlank": argd["mission.ignoreBlank"],  # 忽略空白文件
            "originPath": path,  # 原始文件名（若为图像档案则为合并后的纯图 PDF）
            "password": password,  # 文档密码
            "stripOldOcrText": bool(argd.get("doc.stripOldOcrText", True)),  # 清理旧隐形文字层
            "cleanPdfName": bool(argd.get("mission.archive.cleanPdfName", False)),  # 直接使用 .pdf 后缀
        }

        # =============== 实例化输出器对象 ===============
        output = []
        try:
            for key in argd.keys():
                if key.startswith("mission.filesType.") and argd[key]:
                    output.append(Output[key[18:]](outputArgd))
        except Exception as e:
            return f"[Error] 初始化输出器失败。{e}"
        return output

    def _hasAnyOcrOutputType(self, argd):
        return any(
            key.startswith("mission.filesType.") and bool(argd[key])
            for key in argd.keys()
        )

    def _runNewDoc(self):  # 取 self._queuedList 首位任务，提交执行
        if not self._queuedDocs:
            logger.warning("文档任务： queuedDocs 已空")
            return
        d = self._queuedDocs.pop(0)  # 取首位任务
        ui_path = d["path"]  # UI 表格行唯一键（原生文档路径或图像文件夹路径）
        password = d.get("password", "")
        pageRange = [int(d["range_start"]), int(d["range_end"])]  # 识别范围
        pageCount = int(d["page_count"])  # 总页数
        is_archive = bool(d.get("is_archive_group", False))
        doc_name = d.get("doc_name", "") if is_archive else ""
        rel_dir = d.get("rel_dir", "") or ""
        image_paths = d.get("image_paths") or []
        if hasattr(image_paths, "toVariant"):
            image_paths = image_paths.toVariant()

        meta, err = self._resolveOutputMeta(
            self._argd, ui_path, doc_name, rel_dir, pageRange, pageCount
        )
        if err:
            self._onEnd({"ui_path": ui_path, "path": ui_path}, err)
            return

        need_ocr = self._hasAnyOcrOutputType(self._argd)
        want_single_pdf = bool(self._argd.get("mission.archive.outputSinglePdf", False))
        want_multi_tiff = bool(self._argd.get("mission.archive.outputMultiTiff", False))
        want_layered = bool(self._argd.get("mission.filesType.pdfLayered", False))
        clean_pdf_name = bool(self._argd.get("mission.archive.cleanPdfName", False))
        tiff_comp = str(self._argd.get("mission.archive.tiffCompression", "tiff_lzw") or "tiff_lzw")

        # 计算各交付物路径，当同时输出纯图 PDF 与双层 PDF 时自动分目录防同名覆盖
        base_out = meta["outputDir"]
        out_name = meta["outputFileName"]
        if is_archive and want_single_pdf and need_ocr and want_layered and clean_pdf_name:
            single_pdf_dir = os.path.join(base_out, "纯图PDF")
            layered_pdf_dir = os.path.join(base_out, "双层PDF")
            tiff_dir = os.path.join(base_out, "多页TIFF")
        else:
            single_pdf_dir = base_out
            layered_pdf_dir = base_out
            tiff_dir = base_out

        # 处理扫描图像档案分组（在后台线程合并无损 PDF / 多页 TIFF，避免阻塞 UI 线程）
        if is_archive:
            if not image_paths:
                self._onEnd({"ui_path": ui_path, "path": ui_path}, "[Error] 图像列表为空。")
                return
            self.callQmlInMain("onDocStart", ui_path)
            epoch = self._runEpoch
            argd_snapshot = dict(self._argd)

            def _archive_worker():
                local_work_path = ui_path
                local_page_count = pageCount
                local_page_range = list(pageRange)
                if want_multi_tiff:
                    if epoch != self._runEpoch:
                        return
                    try:
                        os.makedirs(tiff_dir, exist_ok=True)
                        tif_out = os.path.join(tiff_dir, f"{out_name}.tif")
                        archive_builder.build_multipage_tiff(
                            image_paths, tif_out, compression=tiff_comp
                        )
                        logger.info(f"已导出多页 TIFF：{tif_out}")
                    except Exception as e:
                        if epoch != self._runEpoch:
                            return
                        logger.error(f"导出多页 TIFF 失败：{ui_path}", exc_info=True)
                        self._onEnd(
                            {"ui_path": ui_path, "path": ui_path},
                            f"[Error] 导出多页 TIFF 失败：{e}",
                        )
                        return

                if want_single_pdf or need_ocr:
                    if epoch != self._runEpoch:
                        return
                    try:
                        if want_single_pdf:
                            os.makedirs(single_pdf_dir, exist_ok=True)
                            if (
                                need_ocr
                                and want_layered
                                and clean_pdf_name
                                and os.path.normcase(single_pdf_dir) == os.path.normcase(layered_pdf_dir)
                            ):
                                local_work_path = os.path.join(single_pdf_dir, f"{out_name}.image.pdf")
                            else:
                                local_work_path = os.path.join(single_pdf_dir, f"{out_name}.pdf")
                        else:
                            fd, tmp_pdf = tempfile.mkstemp(prefix="umi_arc_", suffix=".pdf")
                            os.close(fd)
                            local_work_path = tmp_pdf
                            self._tempFiles[ui_path] = tmp_pdf

                        actual_pages = archive_builder.build_lossless_pdf(
                            image_paths, local_work_path
                        )
                        local_page_count = actual_pages
                        local_page_range = [1, actual_pages]
                        logger.info(f"已合并无损 PDF（{actual_pages}页）：{local_work_path}")
                    except Exception as e:
                        self._cleanupTempFile(ui_path)
                        if epoch != self._runEpoch:
                            return
                        logger.error(f"合并无损 PDF 失败：{ui_path}", exc_info=True)
                        self._onEnd(
                            {"ui_path": ui_path, "path": ui_path},
                            f"[Error] 合并 PDF 失败：{e}",
                        )
                        return

                if epoch != self._runEpoch:
                    self._cleanupTempFile(ui_path)
                    return

                # 纯格式转换模式（未勾选任何 OCR 输出格式）：直接结束当前项
                if not need_ocr:
                    self._onEnd({"ui_path": ui_path, "path": local_work_path}, "[Success]")
                    return

                self._submitDocMission(
                    argd_snapshot,
                    ui_path,
                    local_work_path,
                    local_page_range,
                    local_page_count,
                    password,
                    meta,
                    layered_pdf_dir,
                    epoch=epoch,
                )

            threading.Thread(target=_archive_worker, daemon=True).start()
            return

        if not need_ocr:
            self._onEnd(
                {"ui_path": ui_path, "path": ui_path},
                "[Warning] 未勾选任何保存文件类型，已跳过。",
            )
            return

        self._submitDocMission(
            self._argd,
            ui_path,
            ui_path,
            pageRange,
            pageCount,
            password,
            meta,
            layered_pdf_dir,
            epoch=self._runEpoch,
        )

    def _submitDocMission(
        self, argd, ui_path, work_path, pageRange, pageCount, password, meta, layered_pdf_dir, epoch
    ):
        if epoch != self._runEpoch:
            self._cleanupTempFile(ui_path)
            return
        output = self._initOutputList(
            argd,
            work_path,
            pageRange,
            pageCount,
            password,
            meta=meta,
            layered_dir=layered_pdf_dir,
        )
        if isinstance(output, str):  # 创建输出器失败
            self._cleanupTempFile(ui_path)
            self._onEnd({"ui_path": ui_path, "path": work_path}, output)
            return
        # 任务信息
        msnInfo = {
            "onStart": self._onStart,
            "onReady": self._onReady,
            "onGet": self._onGet,
            "onEnd": self._onEnd,
            "argd": self._docArgd,
            "ui_path": ui_path,
            # 交给 self._onGet 的参数
            "get_output": output,
        }
        msnID = MissionDOC.addMission(msnInfo, work_path, pageRange, password=password)
        if msnID.startswith("["):  # 添加任务失败
            self._msnID = ""
            self._cleanupTempFile(ui_path)
            self._onEnd({"ui_path": ui_path, "path": work_path}, msnID)
        else:
            self._msnID = msnID

    # ========================= 【任务控制器的异步回调】 =========================

    def _onStart(self, msnInfo):  # 一个文档 开始
        msnID = msnInfo["msnID"]
        if not msnID == self._msnID:
            logger.warning(f"_onStart 任务ID未在记录。{msnID}")
            return
        self.callQmlInMain("onDocStart", msnInfo.get("ui_path", msnInfo["path"]))

    def _onReady(self, msnInfo, page):  # 一个文档的一页 准备开始
        page += 1

    def _onGet(self, msnInfo, page, res):  # 一个文档的一页 获取结果
        page += 1
        msnID = msnInfo["msnID"]
        if not msnID == self._msnID:
            logger.warning(f"_onGet 任务ID未在记录。{msnID}")
            return

        ui_path = msnInfo.get("ui_path", msnInfo["path"])
        # 为 res 添加信息
        res["page"] = page
        res["fileName"] = f"{page}"
        res["path"] = ui_path

        # 输出
        for o in msnInfo["get_output"]:
            try:
                o.print(res)
            except Exception:
                logger.error(f"文档结果输出失败：{o}", exc_info=True, stack_info=True)

        self.callQmlInMain("onDocGet", ui_path, page, res)

    def _onEnd(self, msnInfo, msg):  # 一个文档处理完毕
        # msg: [Success] [Warning] [Error]

        if "path" not in msnInfo:
            raise Exception('[Error] BatchDOC onEnd(): "path" not in msnInfo')

        ui_path = msnInfo.get("ui_path", msnInfo["path"])
        msnID = ""  # 该任务的ID
        if "msnID" in msnInfo:
            msnID = msnInfo["msnID"]
            if not msnID == self._msnID:
                logger.warning(f"_onEnd 任务ID未在记录。{msnID}")
                return

        # 结束输出器，保存文件。
        if "get_output" in msnInfo:
            output = msnInfo["get_output"]
            for o in output:
                try:
                    o.onEnd()
                except Exception as e:
                    msg = f"[Error] 输出器异常：{e}" + msg

        # 释放由本模块生成的临时中间 PDF
        self._cleanupTempFile(ui_path)

        # 上报
        isAll = False if self._queuedDocs else True  # 是否所有文档处理完毕
        self.callQmlInMain("onDocEnd", ui_path, msg, isAll)

        # 所有任务完毕
        if isAll:
            self._msnID = ""
            self._argd = None
            self._docArgd = None
        # 还有排队中的任务，则提交新任务
        else:
            self._runNewDoc()
            # 如果新任务 self._msnID 已提交成功，且上一个任务 msnID 处于暂停状态，
            # 也就是在保存文件的过程中，用户点了暂停，
            # 那么将新的任务设为暂停。
            if self._msnID and msnID and self._pauseMsnID == msnID:
                self.msnPause()
