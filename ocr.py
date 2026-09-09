#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OCR 识别模块：截图 → 文字及其坐标。

依赖 rapidocr-onnxruntime（首次调用自动加载模型，约1-2秒，可用 warm() 后台预热）。
若依赖未安装，识别函数返回 None，调用方降级到其他方式。

两条路径：
- ocr_array(img, scale)  快车道：numpy 图像直入（跳过 PNG 编解码），支持半分辨率加速，
                         返回坐标已换算回原分辨率 —— 高频探测用这个
- ocr_texts(png_bytes)   兼容旧接口：PNG 字节 → [(文字, 中心x, 中心y), ...]
"""

_engine = None
_load_failed = False


def _get_engine():
    global _engine, _load_failed
    if _engine is not None:
        return _engine
    if _load_failed:
        return None
    try:
        import os
        threads = max(1, int(os.environ.get("OCR_THREADS", "2")))
        # 资源限制：rapidocr 的 OrtInferSession 未设线程数，onnxruntime 默认吃满全部核心。
        # 在引擎创建前替换其模块内的 SessionOptions → 每次 OCR 推理最多用 threads 个线程。
        import rapidocr_onnxruntime.utils as _ru

        class _CappedSessionOptions(_ru.SessionOptions):
            def __init__(self):
                super().__init__()
                self.intra_op_num_threads = threads
                self.inter_op_num_threads = 1

        _ru.SessionOptions = _CappedSessionOptions
        try:
            import cv2
            cv2.setNumThreads(threads)
        except Exception:
            pass
        from rapidocr_onnxruntime import RapidOCR
        _engine = RapidOCR()
        return _engine
    except Exception:
        _load_failed = True
        return None


def warm():
    """预加载模型（首次 1-2s）。在后台线程调用可消除首次探测延迟。"""
    _get_engine()


def _result_to_texts(result, scale=1.0):
    out = []
    if result:
        for item in result:
            box, text = item[0], item[1]
            try:
                score = float(item[2])
            except (TypeError, ValueError):
                score = 1.0
            if score < 0.55 or not text:
                continue
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            out.append((str(text).strip(), int(sum(xs) / 4 / scale), int(sum(ys) / 4 / scale)))
    return out


def ocr_array(arr, scale=1.0):
    """numpy 图像(BGR) → [(文字, 中心x, 中心y), ...]，坐标已换算回原分辨率；OCR 不可用返回 None。"""
    engine = _get_engine()
    if engine is None:
        return None
    result, _ = engine(arr)
    return _result_to_texts(result, scale)


def ocr_texts(png_bytes):
    """png 字节 → [(文字, 中心x, 中心y), ...]；OCR 不可用时返回 None。"""
    engine = _get_engine()
    if engine is None:
        return None
    import numpy as np
    import cv2
    img = cv2.imdecode(np.frombuffer(png_bytes, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return []
    return ocr_array(img)
