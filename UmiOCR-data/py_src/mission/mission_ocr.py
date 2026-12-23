# ===============================================
# =============== OCR - 任务管理器 ===============
# ===============================================

"""
一种任务管理器为全局单例，不同标签页要执行同一种任务，要访问对应的任务管理器。
任务管理器中有一个引擎API实例，所有任务均使用该API。
标签页可以向任务管理器提交一组任务队列，其中包含了每一项任务的信息，及总体的参数和回调。
"""

import os
import queue
import threading
import time

from umi_log import logger
from .mission import Mission
from .ocr_pool import compute_auto_workers, OcrWorkerPool
from ..ocr.tbpu import getParser, IgnoreArea
from ..ocr.api import getApiOcr, getLocalOptions
from ..utils.utils import argdIntConvert

# 合法文件后缀
ImageSuf = [
    ".jpg",
    ".jpe",
    ".jpeg",
    ".jfif",
    ".png",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
]


class __MissionOcrClass(Mission):
    def __init__(self):
        super().__init__()
        self._apiKey = ""  # 当前api类型
        self._api = None  # 当前引擎api对象
        self._apiGlobalInfo = {}  # 当前引擎全局配置（用于多进程派生独立实例）

    # ========================= 【重载】 =========================

    # msnInfo: { 回调函数"onXX", 参数"argd":{"tbpu.xx", "ocr.xx"} }
    # msnList: [ { "path", "bytes", "base64" } ]
    def addMissionList(self, msnInfo, msnList):  # 添加任务列表
        # 实例化 tbpu 文本后处理模块
        msnInfo["tbpu"] = []
        argd = msnInfo["argd"]
        # 忽略区域
        if "tbpu.ignoreArea" in argd:
            iArea = argd["tbpu.ignoreArea"]
            if isinstance(iArea, list) and len(iArea) > 0:
                msnInfo["tbpu"].append(IgnoreArea(iArea))
        # 获取排版解析器对象
        if "tbpu.parser" in argd:
            msnInfo["tbpu"].append(getParser(argd["tbpu.parser"]))
        # 检查任务合法性
        for i in range(len(msnList) - 1, -1, -1):
            if "path" in msnList[i]:
                p = msnList[i]["path"]
                if os.path.splitext(p)[-1].lower() not in ImageSuf:
                    logger.warning(f"添加OCR任务时，第{i}项的路径path不是图片：{p}")
                    del msnList[i]
            elif "bytes" not in msnList[i] and "base64" not in msnList[i]:
                logger.warning(f"添加OCR任务时，第{i}项不含 path、bytes、base64")
                del msnList[i]
        return super().addMissionList(msnInfo, msnList)

    def msnPreTask(self, msnInfo):  # 用于更新api和参数
        # 检查API对象
        if not self._api:
            return "[Error] MissionOCR: API object is None."
        # 检查参数更新
        startInfo = self._dictShortKey(msnInfo["argd"])
        # 恢复int类型
        argdIntConvert(startInfo)
        msg = self._api.start(startInfo)
        if msg.startswith("[Error]"):
            logger.error(f"OCR引擎启动失败： {msg}")
            return msg  # 更新失败，结束该队列
        else:
            return ""  # 更新成功 TODO: continue

    def _build_tbpu_list(self, argd):
        tbpu_list = []
        if "tbpu.ignoreArea" in argd:
            iArea = argd["tbpu.ignoreArea"]
            if isinstance(iArea, list) and len(iArea) > 0:
                tbpu_list.append(IgnoreArea(iArea))
        if "tbpu.parser" in argd:
            tbpu_list.append(getParser(argd["tbpu.parser"]))
        return tbpu_list

    def _run_with_api(self, api, tbpu_list, msn):
        if "path" in msn:
            res = api.runPath(msn["path"])
            res["path"] = msn["path"]  # 结果字典中补充参数
        elif "bytes" in msn:
            res = api.runBytes(msn["bytes"])
        elif "base64" in msn:
            res = api.runBase64(msn["base64"])
        else:
            res = {
                "code": 901,
                "data": f"[Error] Unknown task type.\n【异常】未知的任务类型。\n{str(msn)[:100]}",
            }
        # 任务成功时的后处理
        if res["code"] == 100:
            # 计算平均置信度
            score, num = 0, 0
            for r in res["data"]:
                score += r["score"]
                num += 1
            if num > 0:
                score /= num
            res["score"] = score
            # 执行 tbpu
            if tbpu_list:
                for tbpu in tbpu_list:
                    res["data"] = tbpu.run(res["data"])
                    # 如果忽略区域等处理将所有文本删除，则结束tbpu
                    if not res["data"]:
                        res["code"] = 101
                        res["data"] = ""
                        break
        return res

    def msnTask(self, msnInfo, msn):  # 执行msn
        return self._run_with_api(self._api, msnInfo["tbpu"], msn)

    def msnRunBatch(self, dictKey, msnInfo, msnList):
        argd = msnInfo.get("argd", {})
        if not bool(argd.get("mission.autoMultiProcess", True)):
            return False
        self._msnMutex.lock()
        pending_items = list(msnList)
        self._msnMutex.unlock()
        total = len(pending_items)
        if total <= 1:
            return False

        plan = compute_auto_workers(total, min_tasks=4)
        if plan["workers"] <= 1:
            return False

        pool = OcrWorkerPool(
            plan["workers"],
            self.createWorkerApi,
            argd,
            plan["threads_per_worker"],
        )
        worker_count = pool.start()
        if worker_count < 2:
            logger.warning("批量图片自动多进程未能启动足够工作进程，自动回退至单进程模式。")
            return False

        logger.info(
            f"批量图片已启用自动多进程：物理核心={plan['phy_cores']}，"
            f"可用内存={plan['avail_mb']}MB，进程数={worker_count}，"
            f"单进程线程={plan['threads_per_worker']}，任务数={total}"
        )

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

        def _worker_loop(worker_api):
            try:
                tbpu_list = self._build_tbpu_list(argd)
                while not stop_event.is_set():
                    try:
                        item = task_queue.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if item is None:
                        break
                    idx, msn = item
                    if stop_event.is_set():
                        break
                    t1 = time.time()
                    try:
                        res = self._run_with_api(worker_api, tbpu_list, msn)
                    except Exception as e:
                        logger.error(f"多进程图片OCR异常（idx={idx}）：{e}", exc_info=True)
                        res = {"code": 902, "data": f"[Error] Worker failed: {e}"}
                        if "path" in msn:
                            res["path"] = msn["path"]
                    t2 = time.time()
                    if isinstance(res, dict):
                        res["time"] = t2 - t1
                        res["timestamp"] = t2
                    result_queue.put((idx, msn, res))
            finally:
                with active_lock:
                    active_workers[0] -= 1

        threads = []
        completed = {}
        next_submit = 0
        next_flush = 0
        max_inflight = worker_count * 2
        try:
            for w_api in pool.workers:
                t = threading.Thread(target=_worker_loop, args=(w_api,), daemon=True)
                t.start()
                threads.append(t)

            while next_flush < total:
                if _is_interrupted():
                    stop_event.set()
                    break

                while (
                    next_submit < total
                    and (next_submit - next_flush) < max_inflight
                    and not stop_event.is_set()
                ):
                    if _is_interrupted():
                        stop_event.set()
                        break
                    msn = pending_items[next_submit]
                    msnInfo["onReady"](msnInfo, msn)
                    task_queue.put((next_submit, msn))
                    next_submit += 1

                if stop_event.is_set():
                    break

                try:
                    idx, msn, res = result_queue.get(timeout=0.1)
                    completed[idx] = (msn, res)
                except queue.Empty:
                    with active_lock:
                        alive = active_workers[0]
                    if alive == 0 and result_queue.empty():
                        break
                    continue

                # 将已就绪结果一并收齐，避免队列积压
                while True:
                    try:
                        idx, msn, res = result_queue.get_nowait()
                        completed[idx] = (msn, res)
                    except queue.Empty:
                        break

                # 严格按原始顺序上报并弹出已完成的任务
                while next_flush in completed:
                    done_msn, done_res = completed.pop(next_flush)
                    self._msnMutex.lock()
                    if msnInfo["state"] == "stop" or dictKey not in self._msnInfoDict:
                        self._msnMutex.unlock()
                        stop_event.set()
                        break
                    if len(msnList) > 0:
                        msnList.pop(0)
                    self._msnMutex.unlock()
                    msnInfo["onGet"](msnInfo, done_msn, done_res)
                    next_flush += 1
        finally:
            stop_event.set()
            for _ in range(len(threads)):
                task_queue.put(None)
            for t in threads:
                t.join(timeout=10.0)
            pool.close()

        return True

    def createWorkerApi(self, ocrArgd, threads_per_worker=None):
        """派生一个独立的 OCR 引擎实例（供自动多进程池使用）。"""
        if not self._apiKey:
            return "[Error] MissionOCR: apiKey is empty."
        globalInfo = dict(self._apiGlobalInfo)
        if threads_per_worker is not None:
            tpw = max(1, int(threads_per_worker))
            if "numThread" in globalInfo:
                globalInfo["numThread"] = tpw
            if "cpu_threads" in globalInfo:
                globalInfo["cpu_threads"] = tpw
        api = getApiOcr(self._apiKey, globalInfo)
        if isinstance(api, str):
            return api
        startInfo = self._dictShortKey(ocrArgd)
        argdIntConvert(startInfo)
        msg = api.start(startInfo)
        if msg.startswith("[Error]"):
            try:
                api.stop()
            except Exception:
                pass
            return msg
        return api

    # ========================= 【qml接口】 =========================

    def getStatus(self):  # 返回当前状态
        return {
            "apiKey": self._apiKey,
            "missionListsLength": self.getMissionListsLength(),
        }

    def setApi(self, apiKey, info):  # 设置api
        # 成功返回 [Success] ，失败返回 [Error] 开头的字符串
        self._apiKey = apiKey
        info = self._dictShortKey(info)
        # 如果api对象已启动，则先停止
        if self._api:
            self._api.stop()
        # 获取新api对象
        res = getApiOcr(apiKey, info)
        # 失败
        if isinstance(res, str):
            self._apiKey = ""
            self._api = None
            return res
        # 成功
        else:
            self._api = res
            self._apiGlobalInfo = dict(info)
            return "[Success]"

    # 将字典中配置项的长key转为短key
    # 如： ocr.win32_PaddleOCR-json.path → path
    def _dictShortKey(self, d):
        newD = {}
        key1 = "ocr."
        key2 = key1 + self._apiKey + "."
        for k in d:
            if k.startswith(key2):
                newD[k[len(key2) :]] = d[k]
            elif k.startswith(key1):
                newD[k[len(key1) :]] = d[k]
        return newD

    # ========================= 【qml接口】 =========================

    def getLocalOptions(self):
        if self._apiKey:
            return getLocalOptions(self._apiKey)
        else:
            return {}


# 全局 OCR任务管理器
MissionOCR = __MissionOcrClass()
