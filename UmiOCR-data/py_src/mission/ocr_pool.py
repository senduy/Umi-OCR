# ==================================================
# =============== OCR 自动多进程工作池 ===============
# ==================================================

import atexit
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import psutil
from umi_log import logger


def _detect_cpu_mem():
    """检测物理核心数、逻辑核心数与可用内存（MB）。"""
    phy_cores = None
    lgi_cores = None
    avail_mb = None
    try:
        phy_cores = psutil.cpu_count(logical=False)
    except Exception:
        phy_cores = None
    try:
        lgi_cores = psutil.cpu_count(logical=True)
    except Exception:
        lgi_cores = None
    if not isinstance(lgi_cores, int) or lgi_cores < 1:
        lgi_cores = os.cpu_count() or 4
    if not isinstance(phy_cores, int) or phy_cores < 1:
        phy_cores = lgi_cores
    if lgi_cores < phy_cores:
        lgi_cores = phy_cores
    try:
        avail_mb = int(psutil.virtual_memory().available // (1024 * 1024))
    except Exception:
        avail_mb = None
    return phy_cores, lgi_cores, avail_mb


def get_doc_worker_profile(
    target_dpi=300,
    high_acc_offline=True,
    local_vlm=False,
    phy_cores=None,
    avail_mb=None,
):
    """
    根据目标渲染 DPI、离线高精度模式、是否启用本地 VLM 以及硬件资源，
    返回文档多进程调度的动态资源画像：
    {min_pages, max_workers_cap, min_mem_mb_per_worker, reserve_mem_mb}
    """
    if phy_cores is None or avail_mb is None:
        det_phy, _, det_avail = _detect_cpu_mem()
        if phy_cores is None:
            phy_cores = det_phy
        if avail_mb is None:
            avail_mb = det_avail

    if not high_acc_offline:
        min_pages = 4
        max_workers_cap = 6
        min_mem_mb_per_worker = 600
        reserve_mem_mb = 1200
    else:
        dpi = int(target_dpi or 300)
        if dpi <= 250:
            min_pages = 4
            max_workers_cap = 6
            min_mem_mb_per_worker = 600
            reserve_mem_mb = 1200
        elif dpi <= 350:
            min_pages = 4
            max_workers_cap = 5
            min_mem_mb_per_worker = 750
            reserve_mem_mb = 1400
        elif dpi <= 450:
            min_pages = 3
            max_workers_cap = 4
            min_mem_mb_per_worker = 1000
            reserve_mem_mb = 1600
        else:
            min_pages = 2
            max_workers_cap = (
                3
                if (avail_mb is not None and avail_mb >= 16384 and phy_cores >= 12)
                else 2
            )
            min_mem_mb_per_worker = 1500
            reserve_mem_mb = 2000

    if local_vlm:
        max_workers_cap = min(max_workers_cap, 2)
        reserve_mem_mb = max(reserve_mem_mb, 2400)

    return {
        "min_pages": min_pages,
        "max_workers_cap": max_workers_cap,
        "min_mem_mb_per_worker": min_mem_mb_per_worker,
        "reserve_mem_mb": reserve_mem_mb,
    }


def compute_auto_workers(
    task_count,
    max_workers_cap=6,
    min_mem_mb_per_worker=650,
    reserve_mem_mb=1200,
    min_tasks=2,
    cpu_leave_cores=1,
):
    """
    根据物理核心数、可用内存与任务数量，自动计算最优多进程数及每进程线程数。
    返回字典：{workers, threads_per_worker, phy_cores, lgi_cores, avail_mb}
    """
    phy_cores, lgi_cores, avail_mb = _detect_cpu_mem()
    try:
        task_count = int(task_count)
    except Exception:
        task_count = 1
    if task_count < max(2, int(min_tasks)):
        return {
            "workers": 1,
            "threads_per_worker": max(1, lgi_cores),
            "phy_cores": phy_cores,
            "lgi_cores": lgi_cores,
            "avail_mb": avail_mb,
        }

    if phy_cores < 4:
        cpu_workers = 1
        usable_cores = phy_cores
    elif phy_cores == 4:
        cpu_workers = 2
        usable_cores = 4
    else:
        usable_cores = max(2, phy_cores - max(0, int(cpu_leave_cores)))
        cpu_workers = max(2, usable_cores // 2)

    if avail_mb is not None:
        avail_for_workers = avail_mb - int(reserve_mem_mb)
        mem_workers = (
            max(1, avail_for_workers // max(1, int(min_mem_mb_per_worker)))
            if avail_for_workers > 0
            else 1
        )
    else:
        mem_workers = cpu_workers

    workers = max(1, min(task_count, int(max_workers_cap), cpu_workers, mem_workers))
    if workers > 1:
        threads_per_worker = max(2, usable_cores // workers)
    else:
        threads_per_worker = max(1, lgi_cores)

    return {
        "workers": workers,
        "threads_per_worker": threads_per_worker,
        "phy_cores": phy_cores,
        "lgi_cores": lgi_cores,
        "avail_mb": avail_mb,
    }


class OcrWorkerPool:
    """线程安全的 OCR 引擎子进程池，负责并发拉起与统一安全回收。"""

    def __init__(self, worker_count, api_factory, ocr_argd, threads_per_worker):
        self.worker_count = max(1, int(worker_count))
        self._api_factory = api_factory
        self._ocr_argd = dict(ocr_argd) if ocr_argd else {}
        self._threads_per_worker = max(1, int(threads_per_worker))
        self.workers = []
        self._lock = threading.Lock()
        self._closed = False
        self._atexit_registered = False

    def start(self):
        """并发拉起多个 OCR 工作实例；若成功实例数 < 2 则自动回收并返回 0。"""
        with self._lock:
            if self._closed:
                return 0
        created = []
        with ThreadPoolExecutor(max_workers=self.worker_count) as pool:
            futs = [
                pool.submit(self._api_factory, self._ocr_argd, self._threads_per_worker)
                for _ in range(self.worker_count)
            ]
            for fut in as_completed(futs):
                try:
                    api = fut.result()
                except Exception as e:
                    logger.warning(f"拉起 OCR 多进程实例异常：{e}")
                    continue
                if isinstance(api, str) or not api:
                    logger.warning(f"拉起 OCR 多进程实例失败：{api}")
                    continue
                created.append(api)

        with self._lock:
            if self._closed:
                for api in created:
                    try:
                        api.stop()
                    except Exception:
                        pass
                return 0
            self.workers = created
            if len(self.workers) < 2:
                need_close = True
            else:
                need_close = False
                if not self._atexit_registered:
                    atexit.register(self.close)
                    self._atexit_registered = True

        if need_close:
            self.close()
            return 0
        return len(self.workers)

    def close(self):
        """停止并回收池内全部 OCR 引擎子进程（幂等）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            to_stop = list(self.workers)
            self.workers = []
            if self._atexit_registered:
                try:
                    atexit.unregister(self.close)
                except Exception:
                    pass
                self._atexit_registered = False

        for api in to_stop:
            try:
                api.stop()
            except Exception as e:
                logger.warning(f"关闭 OCR 工作进程异常：{e}")

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False
