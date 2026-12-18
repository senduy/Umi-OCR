# ==============================================================
# =============== 可选 VLM 视觉模型增强客户端（零外部依赖） ===============
# ==============================================================
#
# 纯 Python 3.8 标准库实现（urllib + json + base64 + concurrent.futures），
# 仅在用户主动勾选启用 VLM 时调用；默认纯离线 CPU 模式不会发起任何网络请求。
#
# 支持：
# 1. 自动识别 URL 是 Base URL 还是完整 Endpoint URL（兼容 OpenAI/Ollama/vLLM/
#    LM Studio/火山方舟/阿里云百炼/硅基流动/DeepSeek/智谱/Anthropic/Azure 等）。
# 2. API Key 完全可选（本地 Ollama / vLLM / LM Studio / llama.cpp 可留空）。
# 3. 锚定坐标的三种增强策略：
#    - lowScore      : 仅对低置信度疑难行裁剪高清局部图重识（默认，快速省流）
#    - pageProofread : 整页图片 + 编号文本行一次请求上下文校对
#    - allLines      : 对全部检测行裁剪高清局部图重识（极模糊/手写/古籍最高精度）

import base64
import json
import math
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO

from PIL import Image

from umi_log import logger

# 判断本地主机名/内网IP（未填协议头时默认补 http://，外网域名默认补 https://）
_LOCAL_HOST_RE = re.compile(
    r"^(localhost|127(?:\.\d{1,3}){3}|0\.0\.0\.0|\[::1\]|::1|"
    r"10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?::\d+)?$",
    re.IGNORECASE,
)

# 已是完整推理接口的路径结尾模式
_FULL_PATH_PATTERNS = (
    (re.compile(r"/chat/completions$", re.IGNORECASE), "openai_chat"),
    (re.compile(r"/completions$", re.IGNORECASE), "openai_chat"),
    (re.compile(r"/responses$", re.IGNORECASE), "openai_responses"),
    (re.compile(r"/api/chat$", re.IGNORECASE), "ollama_chat"),
    (re.compile(r"/api/generate$", re.IGNORECASE), "ollama_generate"),
    (re.compile(r"/messages$", re.IGNORECASE), "anthropic_messages"),
    (re.compile(r":generateContent$", re.IGNORECASE), "gemini_generate"),
)

# 带有版本前缀或兼容段、只需直接拼接 /chat/completions 的 Base URL 结尾
_VERSIONED_BASE_RE = re.compile(
    r"(/v\d+(?:alpha\d*|beta\d*)?|/openai|/compatible-mode/v\d+|"
    r"/api/v\d+|/api/paas/v\d+|/deployments/[^/]+)$",
    re.IGNORECASE,
)

# 常见 VLM 拒答/废话前缀，防止模型不按要求输出时污染透明文字层
_REFUSAL_PREFIXES = (
    "i'm sorry",
    "i am sorry",
    "sorry,",
    "i cannot",
    "i can't",
    "as an ai",
    "unable to",
    "无法识别",
    "抱歉",
    "对不起",
    "图片模糊",
    "看不清",
)


def resolve_vlm_url(raw_url):
    """
    自动识别用户填入的是 Base URL 还是完整 Endpoint URL。

    返回字典:
    {
        "endpoint": str,       # 实际请求完整 URL
        "models_url": str,     # 用于连通性/模型列表检测的 /models 地址（可能为空）
        "kind": str,           # "full" | "base_versioned" | "base_root" | "forced_exact"
        "kind_label": str,     # 便于 UI 提示的中文说明
        "protocol": str,       # "openai_chat" | "openai_responses" | "ollama_chat" | ...
    }
    """
    if not raw_url or not isinstance(raw_url, str):
        raise ValueError("VLM 接口地址不能为空。")

    url = raw_url.strip()
    if not url:
        raise ValueError("VLM 接口地址不能为空。")

    # 兼容 Cherry Studio / OneAPI 习惯：末尾带 '#' 表示强制使用原样完整地址，不做拼接
    forced_exact = False
    if url.endswith("#"):
        forced_exact = True
        url = url[:-1].strip()

    # 若未写 http:// 或 https://，根据主机类型自动补全
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        host_part = url.split("/", 1)[0]
        scheme = "http" if _LOCAL_HOST_RE.match(host_part) else "https"
        url = f"{scheme}://{url}"

    parsed = urllib.parse.urlsplit(url)
    if not parsed.netloc:
        raise ValueError(f"无效的 URL 地址：{raw_url}")

    path = parsed.path or ""
    clean_path = path.rstrip("/")

    # 辅助构造同源 URL
    def _build(new_path):
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, new_path, parsed.query, "")
        )

    # 1. 强制原样地址
    if forced_exact:
        protocol = "openai_chat"
        for pat, proto in _FULL_PATH_PATTERNS:
            if pat.search(clean_path):
                protocol = proto
                break
        return {
            "endpoint": _build(clean_path or "/"),
            "models_url": "",
            "kind": "forced_exact",
            "kind_label": "完整地址（原样保留）",
            "protocol": protocol,
        }

    # 2. 检查是否已经是完整 Endpoint URL
    for pat, proto in _FULL_PATH_PATTERNS:
        if pat.search(clean_path):
            models_url = ""
            if proto == "openai_chat":
                base_p = re.sub(r"/(chat/)?completions$", "", clean_path, flags=re.IGNORECASE)
                models_url = _build(base_p + "/models")
            elif proto == "openai_responses":
                base_p = re.sub(r"/responses$", "", clean_path, flags=re.IGNORECASE)
                models_url = _build(base_p + "/models")
            elif proto in ("ollama_chat", "ollama_generate"):
                models_url = _build("/api/tags")
            return {
                "endpoint": _build(clean_path),
                "models_url": models_url,
                "kind": "full",
                "kind_label": "完整接口地址（直接使用）",
                "protocol": proto,
            }

    # 3. 路径末尾为 /chat（少打了 /completions）
    if re.search(r"/chat$", clean_path, re.IGNORECASE):
        base_p = re.sub(r"/chat$", "", clean_path, flags=re.IGNORECASE)
        return {
            "endpoint": _build(clean_path + "/completions"),
            "models_url": _build(base_p + "/models"),
            "kind": "base_versioned",
            "kind_label": "Base URL（自动补全 /completions）",
            "protocol": "openai_chat",
        }

    # 4. 路径末尾带版本号或兼容段（如 /v1, /api/v3, /compatible-mode/v1, /v1beta/openai）
    if _VERSIONED_BASE_RE.search(clean_path):
        return {
            "endpoint": _build(clean_path + "/chat/completions"),
            "models_url": _build(clean_path + "/models"),
            "kind": "base_versioned",
            "kind_label": "Base URL（自动补全 /chat/completions）",
            "protocol": "openai_chat",
        }

    # 5. 裸域名 / 根路径 / 无版本号前缀（如 http://127.0.0.1:11434 或 https://api.openai.com）
    base_prefix = clean_path
    return {
        "endpoint": _build(base_prefix + "/v1/chat/completions"),
        "models_url": _build(base_prefix + "/v1/models"),
        "kind": "base_root",
        "kind_label": "根 Base URL（自动补全 /v1/chat/completions）",
        "protocol": "openai_chat",
    }


def _build_headers(api_key, protocol):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Umi-OCR-DualLayerPDF/2.2",
    }
    key = (api_key or "").strip()
    if key:
        if protocol == "anthropic_messages":
            headers["x-api-key"] = key
            headers["anthropic-version"] = "2023-06-01"
        elif protocol == "gemini_generate":
            headers["x-goog-api-key"] = key
        else:
            if not key.lower().startswith("bearer "):
                headers["Authorization"] = f"Bearer {key}"
            else:
                headers["Authorization"] = key
    return headers


def _http_json_request(url, payload=None, headers=None, timeout=60, method=None):
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_method = method or ("POST" if data is not None else "GET")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=req_method)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code} {e.reason}: {err_body}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"网络请求失败：{e.reason}")


def _extract_response_text(resp_json, protocol):
    if not isinstance(resp_json, dict):
        return ""
    if protocol == "ollama_chat":
        msg = resp_json.get("message") or {}
        return (msg.get("content") or "").strip()
    if protocol == "ollama_generate":
        return (resp_json.get("response") or "").strip()
    if protocol == "anthropic_messages":
        blocks = resp_json.get("content") or []
        parts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        return "".join(parts).strip()
    if protocol == "gemini_generate":
        cands = resp_json.get("candidates") or []
        if cands:
            parts = ((cands[0].get("content") or {}).get("parts")) or []
            return "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        return ""
    if protocol == "openai_responses":
        if isinstance(resp_json.get("output_text"), str):
            return resp_json["output_text"].strip()
        outputs = resp_json.get("output") or []
        chunks = []
        for item in outputs:
            if isinstance(item, dict):
                for c in item.get("content") or []:
                    if isinstance(c, dict) and isinstance(c.get("text"), str):
                        chunks.append(c["text"])
        return "".join(chunks).strip()

    # 默认 openai_chat
    choices = resp_json.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        content = msg.get("content", "")
        if isinstance(content, list):
            parts = [
                c.get("text", "")
                for c in content
                if isinstance(c, dict) and isinstance(c.get("text"), str)
            ]
            return "".join(parts).strip()
        if isinstance(content, str):
            return content.strip()
        if isinstance(choices[0].get("text"), str):
            return choices[0]["text"].strip()
    return ""


def _build_vision_payload(model, prompt, img_b64, protocol, max_tokens=512, mime="image/png"):
    data_uri = f"data:{mime};base64,{img_b64}"
    if protocol == "ollama_chat":
        return {
            "model": model,
            "stream": False,
            "options": {"temperature": 0},
            "messages": [
                {
                    "role": "user",
                    "content": prompt,
                    "images": [img_b64],
                }
            ],
        }
    if protocol == "ollama_generate":
        return {
            "model": model,
            "stream": False,
            "options": {"temperature": 0},
            "prompt": prompt,
            "images": [img_b64],
        }
    if protocol == "anthropic_messages":
        return {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": 0,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": mime,
                                "data": img_b64,
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        }
    if protocol == "gemini_generate":
        return {
            "contents": [
                {
                    "parts": [
                        {"inline_data": {"mime_type": mime, "data": img_b64}},
                        {"text": prompt},
                    ]
                }
            ],
            "generationConfig": {"temperature": 0, "maxOutputTokens": max_tokens},
        }
    if protocol == "openai_responses":
        return {
            "model": model,
            "temperature": 0,
            "max_output_tokens": max_tokens,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_image", "image_url": data_uri},
                        {"type": "input_text", "text": prompt},
                    ],
                }
            ],
        }

    # 默认 OpenAI Chat Completions 兼容格式
    return {
        "model": model,
        "temperature": 0,
        "max_tokens": max_tokens,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": data_uri},
                    },
                    {"type": "text", "text": prompt},
                ],
            }
        ],
    }


def _pil_to_b64(img, fmt="PNG", max_side=None):
    work = img
    if max_side and max(work.width, work.height) > max_side:
        scale = max_side / float(max(work.width, work.height))
        new_w = max(1, int(round(work.width * scale)))
        new_h = max(1, int(round(work.height * scale)))
        work = work.resize((new_w, new_h), Image.BICUBIC)
    buf = BytesIO()
    if fmt.upper() == "JPEG":
        if work.mode != "RGB":
            work = work.convert("RGB")
        work.save(buf, format="JPEG", quality=90)
        mime = "image/jpeg"
    else:
        work.save(buf, format="PNG")
        mime = "image/png"
    return base64.b64encode(buf.getvalue()).decode("ascii"), mime


def _crop_box_upright(page_img, box, scale_x, scale_y, pad_ratio=0.18):
    """从整页高清图中裁剪文本框对应区域，若行倾斜则拉正，并加白边提升 VLM 识字精度。"""
    pts = [(p[0] * scale_x, p[1] * scale_y) for p in box]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    bw = max(1.0, x1 - x0)
    bh = max(1.0, y1 - y0)
    pad = max(6.0, min(bw, bh) * pad_ratio)

    cx0 = max(0, int(math.floor(x0 - pad)))
    cy0 = max(0, int(math.floor(y0 - pad)))
    cx1 = min(page_img.width, int(math.ceil(x1 + pad)))
    cy1 = min(page_img.height, int(math.ceil(y1 + pad)))
    if cx1 - cx0 < 4 or cy1 - cy0 < 4:
        return None

    crop = page_img.crop((cx0, cy0, cx1, cy1))

    # 轻微倾斜拉正（仅针对水平行且倾斜角在 2°~35° 之间）
    dx = pts[1][0] - pts[0][0]
    dy = pts[1][1] - pts[0][1]
    top_len = math.hypot(dx, dy)
    left_len = math.hypot(pts[3][0] - pts[0][0], pts[3][1] - pts[0][1])
    if top_len >= left_len * 1.2 and top_len > 8:
        angle_deg = math.degrees(math.atan2(dy, dx))
        if 2.0 <= abs(angle_deg) <= 35.0:
            crop = crop.rotate(angle_deg, resample=Image.BICUBIC, expand=True, fillcolor=(255, 255, 255))

    # 对极小裁剪图适度放大，便于 VLM 看清笔画和标点
    short_side = min(crop.width, crop.height)
    if short_side < 48:
        up = min(3.0, 48.0 / max(short_side, 1))
        crop = crop.resize(
            (max(1, int(round(crop.width * up))), max(1, int(round(crop.height * up)))),
            Image.BICUBIC,
        )
    return crop


def _sanitize_line_output(vlm_text, orig_text):
    """清洗并校验单行 VLM 输出，防止拒答/废话/长篇幻觉污染文字层。"""
    if not vlm_text:
        return None
    cleaned = vlm_text.strip()
    # 去除 markdown 代码块或首尾包裹引号
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    # 合并多行输出为单行（单行裁剪图应为单行）
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not lines:
        return None
    cleaned = " ".join(lines) if len(lines) > 1 else lines[0]

    low = cleaned.lower()
    for pref in _REFUSAL_PREFIXES:
        if low.startswith(pref):
            return None

    # 防止异常幻觉：长度超过原识别文本 4 倍且超过 60 字符时拒绝
    base_len = max(len(orig_text or ""), 4)
    if len(cleaned) > max(60, base_len * 4):
        return None
    return cleaned


def test_vlm_connection(raw_url, api_key="", model="", timeout=15):
    """
    用于 UI 一键检测 URL 自动识别结果及接口连通性。
    返回: {"ok": bool, "endpoint": str, "kind_label": str, "protocol": str, "models": list, "message": str}
    """
    try:
        info = resolve_vlm_url(raw_url)
    except Exception as e:
        return {
            "ok": False,
            "endpoint": "",
            "kind_label": "无效地址",
            "protocol": "",
            "models": [],
            "message": str(e),
        }

    headers = _build_headers(api_key, info["protocol"])
    models = []

    # 优先探测 /models 或 Ollama /api/tags（零 token 消耗、不计费）
    if info["models_url"]:
        try:
            _, data = _http_json_request(
                info["models_url"], payload=None, headers=headers, timeout=timeout, method="GET"
            )
            if isinstance(data, dict):
                if isinstance(data.get("data"), list):
                    models = [m.get("id", "") for m in data["data"] if isinstance(m, dict) and m.get("id")]
                elif isinstance(data.get("models"), list):
                    models = [m.get("name", "") for m in data["models"] if isinstance(m, dict) and m.get("name")]
            msg = (
                f"地址类型：{info['kind_label']}\n"
                f"实际请求地址：{info['endpoint']}\n"
                f"连通成功（发现 {len(models)} 个可用模型）"
            )
            if models:
                preview = ", ".join(models[:8])
                if len(models) > 8:
                    preview += " ..."
                msg += f"\n模型示例：{preview}"
            if model and models and model not in models:
                msg += f"\n提示：当前填写的模型 [{model}] 不在返回列表中，请确认模型名是否正确。"
            return {
                "ok": True,
                "endpoint": info["endpoint"],
                "kind_label": info["kind_label"],
                "protocol": info["protocol"],
                "models": models,
                "message": msg,
            }
        except Exception as e:
            # 部分网关未开放 /models（404/405），仅提示 URL 解析与探测详情
            return {
                "ok": False,
                "endpoint": info["endpoint"],
                "kind_label": info["kind_label"],
                "protocol": info["protocol"],
                "models": [],
                "message": (
                    f"地址类型：{info['kind_label']}\n"
                    f"实际请求地址：{info['endpoint']}\n"
                    f"探测 {info['models_url']} 未通过：{e}\n"
                    f"（若服务商禁用了 /models 接口，只要实际请求地址正确，任务中仍可直接调用）"
                ),
            }

    return {
        "ok": True,
        "endpoint": info["endpoint"],
        "kind_label": info["kind_label"],
        "protocol": info["protocol"],
        "models": [],
        "message": (
            f"地址类型：{info['kind_label']}\n"
            f"实际请求地址：{info['endpoint']}\n"
            f"协议：{info['protocol']}"
        ),
    }


class VlmRefiner:
    """锚定精确坐标的 VLM 视觉模型增强器。"""

    def __init__(
        self,
        url,
        api_key="",
        model="",
        mode="lowScore",
        min_score=0.90,
        timeout=60,
        concurrency=4,
    ):
        self.url_info = resolve_vlm_url(url)
        self.endpoint = self.url_info["endpoint"]
        self.protocol = self.url_info["protocol"]
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.mode = mode or "lowScore"
        self.min_score = float(min_score)
        self.timeout = max(5, int(timeout))
        self.concurrency = max(1, min(16, int(concurrency)))
        self.headers = _build_headers(self.api_key, self.protocol)

    def _call_vision(self, prompt, img, max_tokens=512, fmt="PNG", max_side=None):
        img_b64, mime = _pil_to_b64(img, fmt=fmt, max_side=max_side)
        payload = _build_vision_payload(
            self.model, prompt, img_b64, self.protocol, max_tokens=max_tokens, mime=mime
        )
        _, resp = _http_json_request(
            self.endpoint, payload=payload, headers=self.headers, timeout=self.timeout, method="POST"
        )
        return _extract_response_text(resp, self.protocol)

    def refine_page(self, page_img, page_rect, tbs):
        """
        使用 VLM 增强单页 OCR 文本块（严格保留每个文本块的精确 4 点 box 坐标）。
        仅处理来源为 "ocr" 的文本块，不修改原生 PDF 提取文本 ("from": "text")。
        出错时自动降级保留离线 OCR 结果，绝不中断批量任务。
        """
        if not tbs or page_img is None:
            return tbs
        if not self.model and self.protocol != "gemini_generate":
            logger.warning("已启用 VLM 增强但未填写模型名称，跳过本页 VLM 复核。")
            return tbs

        ocr_indices = [i for i, tb in enumerate(tbs) if tb.get("from") == "ocr" and tb.get("box")]
        if not ocr_indices:
            return tbs

        scale_x = page_img.width / max(float(page_rect.width), 1.0)
        scale_y = page_img.height / max(float(page_rect.height), 1.0)

        if self.mode == "pageProofread":
            return self._refine_page_proofread(page_img, tbs, ocr_indices)

        # lowScore 或 allLines 模式
        target_indices = []
        for idx in ocr_indices:
            tb = tbs[idx]
            if self.mode == "allLines":
                target_indices.append(idx)
            else:
                score = float(tb.get("score", 1.0))
                text = tb.get("text", "")
                if score < self.min_score or _looks_suspicious(text):
                    target_indices.append(idx)

        if not target_indices:
            return tbs

        prompt = (
            "You are a precise OCR transcription engine. "
            "Transcribe the exact text in this cropped image line verbatim. "
            "Preserve the original language, punctuation, symbols, and spaces. "
            "Output ONLY the transcribed text itself with no explanation, no quotes, and no markdown."
        )

        def _worker(idx):
            tb = tbs[idx]
            crop = _crop_box_upright(page_img, tb["box"], scale_x, scale_y)
            if crop is None:
                return idx, None
            raw_out = self._call_vision(prompt, crop, max_tokens=256, fmt="PNG", max_side=1280)
            cleaned = _sanitize_line_output(raw_out, tb.get("text", ""))
            return idx, cleaned

        updated = 0
        workers = min(self.concurrency, len(target_indices))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_worker, idx) for idx in target_indices]
            for fut in as_completed(futs):
                try:
                    idx, new_text = fut.result()
                    if new_text and new_text != tbs[idx].get("text"):
                        tbs[idx]["text"] = new_text
                        tbs[idx]["score"] = max(float(tbs[idx].get("score", 0.0)), 0.99)
                        tbs[idx]["vlm_refined"] = True
                        updated += 1
                except Exception as e:
                    logger.warning(f"VLM 单行重识失败，保留离线结果：{e}")

        if updated:
            logger.debug(f"VLM ({self.mode}) 已优化 {updated}/{len(target_indices)} 行。")
        return tbs

    def _refine_page_proofread(self, page_img, tbs, ocr_indices):
        """整页一次请求：将页面原图 + 编号的离线 OCR 文本行交给 VLM 仅修正有误的行。"""
        # 按 0..N-1 编号，避免过多行超长（分块每批最多 120 行）
        chunk_size = 120
        updated = 0
        for start in range(0, len(ocr_indices), chunk_size):
            batch_indices = ocr_indices[start : start + chunk_size]
            indexed_lines = [
                f"{local_i}: {tbs[idx].get('text', '')}"
                for local_i, idx in enumerate(batch_indices)
            ]
            prompt = (
                "You are proofreading OCR results against the attached page image for a searchable PDF.\n"
                "Below are numbered OCR text lines detected on this page.\n"
                "Compare each line carefully with the page image. Fix OCR typos, misread characters, "
                "wrong punctuation, or missing/extra characters ONLY when clearly wrong in the image.\n"
                "CRITICAL RULES:\n"
                "1. Do NOT merge or split lines; keep exact 1-to-1 line correspondence.\n"
                "2. Return ONLY a valid JSON object mapping changed line numbers (as strings) to corrected text, "
                "e.g. {\"2\": \"corrected line\", \"7\": \"another fix\"}.\n"
                "3. If all lines are already accurate, return {}.\n\n"
                "OCR lines:\n" + "\n".join(indexed_lines)
            )
            try:
                raw_out = self._call_vision(
                    prompt, page_img, max_tokens=2048, fmt="JPEG", max_side=1600
                )
                fixes = _parse_json_object(raw_out)
                if not isinstance(fixes, dict):
                    continue
                for k, v in fixes.items():
                    try:
                        local_i = int(str(k).strip())
                    except ValueError:
                        continue
                    if 0 <= local_i < len(batch_indices) and isinstance(v, str):
                        idx = batch_indices[local_i]
                        cleaned = _sanitize_line_output(v, tbs[idx].get("text", ""))
                        if cleaned and cleaned != tbs[idx].get("text"):
                            tbs[idx]["text"] = cleaned
                            tbs[idx]["score"] = max(float(tbs[idx].get("score", 0.0)), 0.99)
                            tbs[idx]["vlm_refined"] = True
                            updated += 1
            except Exception as e:
                logger.warning(f"VLM 整页校对失败，保留离线结果：{e}")
        if updated:
            logger.debug(f"VLM (pageProofread) 已校对修正 {updated} 行。")
        return tbs


def _looks_suspicious(text):
    """启发式判断离线 OCR 结果是否包含明显乱码特征。"""
    if not text:
        return False
    # 含 Unicode 替换符或连续异常符号
    if "\ufffd" in text:
        return True
    if len(text) >= 4:
        # 非字母数字非中日韩非空格标点的生僻杂符比例过高
        weird = sum(1 for ch in text if ord(ch) < 32 or ch in "□■◆▲●§¤")
        if weird / float(len(text)) >= 0.25:
            return True
    return False


def _parse_json_object(raw_text):
    if not raw_text:
        return None
    s = raw_text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    # 兜底提取最外层 {...}
    m = re.search(r"\{[\s\S]*\}", s)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None
