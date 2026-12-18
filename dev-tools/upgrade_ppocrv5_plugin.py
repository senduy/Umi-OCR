#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
将 Umi-OCR 的 win7_x64_RapidOCR-json 插件原位升级为离线 PP-OCRv5 默认引擎。

特点：
1. 仅使用 Python 3.8+ 标准库，零外部依赖。
2. 从 ModelScope 官方 RapidAI/RapidOCR 仓库下载（或通过 --local-cache 复用本地缓存）：
   - onnx/PP-OCRv5/det/ch_PP-OCRv5_det_mobile.onnx
   - onnx/PP-OCRv5/rec/ch_PP-OCRv5_rec_mobile.onnx
   - paddle/PP-OCRv5/rec/ch_PP-OCRv5_rec_mobile/ppocrv5_dict.txt
3. 自动将 ONNX protobuf 头部 ir_version (field 1) 从 10 降为 8，
   使 Umi-OCR 自带的 RapidOCR-json.exe（ONNX Runtime IR 8）可原生零依赖高速运行 PP-OCRv5。
4. 更新 models/configs.txt，将「简体中文/多语(PP-OCRv5)」置为默认首项并保留原 v4/多语配置。
5. 将插件默认 maxSideLen 提升至 2048，并对旧配置中的「简体中文」做优雅回退。
"""

import argparse
import os
import re
import shutil
import sys
import urllib.request

MODELSCOPE_BASE = "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/master"
TARGETS = (
    ("onnx/PP-OCRv5/det/ch_PP-OCRv5_det_mobile.onnx", "ch_PP-OCRv5_det_mobile.onnx", True),
    ("onnx/PP-OCRv5/rec/ch_PP-OCRv5_rec_mobile.onnx", "ch_PP-OCRv5_rec_mobile.onnx", True),
    ("paddle/PP-OCRv5/rec/ch_PP-OCRv5_rec_mobile/ppocrv5_dict.txt", "ppocrv5_dict.txt", False),
)


def patch_onnx_ir_version(path, max_ir=8):
    """将 ONNX protobuf 头部 field 1 (ir_version) 限制到 max_ir（兼容 RapidOCR-json.exe）。"""
    with open(path, "rb") as f:
        data = bytearray(f.read())
    if len(data) >= 2 and data[0] == 0x08 and data[1] > max_ir and data[1] < 0x80:
        old_ir = data[1]
        data[1] = max_ir
        with open(path, "wb") as f:
            f.write(data)
        print(f"[PATCH] {os.path.basename(path)}: ir_version {old_ir} -> {max_ir}")
    else:
        print(f"[OK] {os.path.basename(path)}: ir_version={data[1] if len(data) >= 2 else '?'} (no patch needed)")


def download_file(url, dest):
    print(f"[DL] {url} -> {dest}")
    req = urllib.request.Request(url, headers={"User-Agent": "Umi-OCR-PPOCRv5-Upgrader/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)


def update_configs_txt(models_dir):
    configs_path = os.path.join(models_dir, "configs.txt")
    v5_entry = "\n".join([
        "简体中文/多语(PP-OCRv5)",
        "ch_PP-OCRv5_det_mobile.onnx",
        "ch_ppocr_mobile_v2.0_cls_infer.onnx",
        "ch_PP-OCRv5_rec_mobile.onnx",
        "ppocrv5_dict.txt",
    ])
    existing_blocks = []
    if os.path.exists(configs_path):
        with open(configs_path, "r", encoding="utf-8") as f:
            raw = f.read().replace("\r\n", "\n").strip()
        for block in raw.split("\n\n"):
            lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
            if len(lines) != 5:
                continue
            title = lines[0]
            # 跳过旧的 v5 条目（支持幂等重跑）
            if "PP-OCRv5" in title:
                continue
            if title == "简体中文":
                lines[0] = "简体中文(PP-OCRv4)"
            existing_blocks.append("\n".join(lines))

    new_content = "\n\n".join([v5_entry] + existing_blocks) + "\n"
    with open(configs_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(new_content)
    print(f"[OK] Updated {configs_path} ({1 + len(existing_blocks)} language presets, default=PP-OCRv5)")


def update_rapidocr_config(plugin_dir):
    cfg_path = os.path.join(plugin_dir, "rapidocr_config.py")
    if not os.path.exists(cfg_path):
        print(f"[WARN] Missing {cfg_path}, skip")
        return
    with open(cfg_path, "r", encoding="utf-8") as f:
        src = f.read()

    new_block = (
        '"optionsList": [\n'
        '            [2048, "2048 " + tr("（默认）")],\n'
        '            [1024, "1024"],\n'
        '            [4096, "4096"],\n'
        '            [999999, tr("无限制")],\n'
        '        ],'
    )
    pattern = re.compile(
        r'"optionsList":\s*\[\s*\[1024,[^\]]+\],\s*\[2048,[^\]]+\],\s*\[4096,[^\]]+\],\s*\[999999,[^\]]+\],\s*\],',
        re.MULTILINE,
    )
    if pattern.search(src):
        src = pattern.sub(new_block, src, count=1)
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(src)
        print(f"[OK] Updated default maxSideLen -> 2048 in {cfg_path}")
    elif '[2048, "2048 " + tr("（默认）")]' in src:
        print(f"[OK] {cfg_path} already defaults to maxSideLen=2048")
    else:
        print(f"[WARN] Could not locate maxSideLen optionsList pattern in {cfg_path}")


def update_api_rapidocr(plugin_dir):
    api_path = os.path.join(plugin_dir, "api_rapidocr.py")
    if not os.path.exists(api_path):
        print(f"[WARN] Missing {api_path}, skip")
        return
    with open(api_path, "r", encoding="utf-8") as f:
        src = f.read()

    target = 'lang = LangDict[argd["language"]]'
    replacement = (
        'lang_key = argd.get("language", "")\n'
        '            if lang_key in LangDict:\n'
        '                lang = LangDict[lang_key]\n'
        '            elif lang_key == "简体中文" and LangDict:\n'
        '                # 兼容旧配置：自动平滑回退到默认首项 PP-OCRv5\n'
        '                lang = next(iter(LangDict.values()))\n'
        '            else:\n'
        '                raise KeyError(lang_key)'
    )
    if target in src:
        src = src.replace(target, replacement, 1)
        with open(api_path, "w", encoding="utf-8") as f:
            f.write(src)
        print(f"[OK] Added legacy '简体中文' -> PP-OCRv5 fallback in {api_path}")
    elif "兼容旧配置：自动平滑回退到默认首项 PP-OCRv5" in src:
        print(f"[OK] {api_path} already has legacy fallback")
    else:
        print(f"[WARN] Could not locate LangDict lookup line in {api_path}")


def main():
    parser = argparse.ArgumentParser(description="Upgrade Umi-OCR RapidOCR-json plugin to offline PP-OCRv5")
    parser.add_argument(
        "--plugin-dir",
        required=True,
        help="Path to UmiOCR-data/plugins/win7_x64_RapidOCR-json",
    )
    parser.add_argument(
        "--local-cache",
        default="",
        help="Optional directory containing pre-downloaded PP-OCRv5 ONNX/dict files",
    )
    parser.add_argument(
        "--ir-version",
        type=int,
        default=8,
        help="Target ONNX IR version cap (default: 8 for RapidOCR-json.exe v1.1.0)",
    )
    args = parser.parse_args()

    plugin_dir = os.path.abspath(args.plugin_dir)
    models_dir = os.path.join(plugin_dir, "models")
    if not os.path.isdir(models_dir):
        print(f"[ERROR] models directory not found: {models_dir}", file=sys.stderr)
        return 1

    cls_path = os.path.join(models_dir, "ch_ppocr_mobile_v2.0_cls_infer.onnx")
    if not os.path.exists(cls_path):
        print(f"[ERROR] Missing direction cls model: {cls_path}", file=sys.stderr)
        return 1

    for rel_url, filename, is_onnx in TARGETS:
        dest = os.path.join(models_dir, filename)
        cached = os.path.join(args.local_cache, filename) if args.local_cache else ""
        if cached and os.path.isfile(cached):
            shutil.copy2(cached, dest)
            print(f"[COPY] {cached} -> {dest}")
        else:
            download_file(f"{MODELSCOPE_BASE}/{rel_url}", dest)
        if is_onnx:
            patch_onnx_ir_version(dest, max_ir=args.ir_version)

    update_configs_txt(models_dir)
    update_rapidocr_config(plugin_dir)
    update_api_rapidocr(plugin_dir)
    print("[DONE] PP-OCRv5 offline plugin upgrade complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
