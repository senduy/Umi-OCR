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
import difflib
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

# 判断本机回环地址（用于防泄密严格校验与绕过系统代理）
_LOOPBACK_HOST_RE = re.compile(
    r"^(localhost|127(?:\.\d{1,3}){3}|::1|\[::1\])$",
    re.IGNORECASE,
)

# 判断本地主机名/内网IP（未填协议头时默认补 http://，外网域名默认补 https://）
_LOCAL_HOST_RE = re.compile(
    r"^(localhost|127(?:\.\d{1,3}){3}|0\.0\.0\.0|\[::1\]|::1|"
    r"10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?::\d+)?$",
    re.IGNORECASE,
)

# 专职小型 OCR 模型关键词（使用极简指令效果最佳、抗幻觉更强）
_DEDICATED_OCR_MODELS = (
    "glm-ocr",
    "deepseek-ocr",
    "lightonocr",
    "paddleocr-vl",
    "got-ocr",
    "dots.ocr",
    "olmocr",
)

# VLM 输出中偶发的提示词回显前缀（清洗时剥离，防止污染透明文字层）
_ECHO_PREFIX_RE = re.compile(
    r"^(?:text\s*recognition|transcribed\s*text|ocr\s*result|"
    r"识别结果|转录结果|提取文本|文字内容|原文|文本)\s*[:：]\s*",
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


def is_loopback_host(hostname):
    """严格判断主机名是否为本机回环地址（localhost / 127.x.x.x / ::1）。"""
    if not hostname:
        return False
    h = hostname.strip().lower().rstrip(".")
    return bool(_LOOPBACK_HOST_RE.match(h))


def _is_dedicated_ocr_model(model_name):
    """判断是否为专职轻量 OCR 视觉模型（如 glm-ocr、deepseek-ocr 等）。"""
    m = (model_name or "").strip().lower()
    return any(tok in m for tok in _DEDICATED_OCR_MODELS)


def build_line_prompt(model, scene="gov", custom_prompt=""):
    """根据模型类型与业务场景生成最优单行 OCR 提示词。"""
    if scene == "custom" and (custom_prompt or "").strip():
        return custom_prompt.strip()

    # 专职 OCR 小模型优先使用其训练对齐的极简提示词，显著减少幻觉与多余解释
    if _is_dedicated_ocr_model(model):
        if "glm-ocr" in (model or "").strip().lower():
            return "Text Recognition:"
        return "Transcribe the exact text in this image verbatim. Output only the text."

    if scene == "gov":
        return (
            "你是精确的中文政务公文OCR转录引擎。请逐字忠实转录图片中的文本。\n"
            "要求：\n"
            "1. 严格忠实原件，严禁润色、扩写、猜测或擅自改写任何词语。\n"
            "2. 重点核对：六角括号〔〕、发文字号、条文序号、日期、金额符号¥、小数点、百分比、统一社会信用代码、机构/人名/地名。\n"
            "3. 如文字被红色印章覆盖，忽略红章并仅转录下方黑色文字。\n"
            "4. 保留原件的全角/半角标点与括号样式，严禁无故重复字词或将孤立标点/印章残字扩写为句子。\n"
            "5. 仅输出转录后的纯文本本身，不要添加引号、解释、前缀或Markdown。"
        )

    return (
        "You are a precise OCR transcription engine. "
        "Transcribe the exact text in this cropped image line verbatim. "
        "Preserve the original language, punctuation, symbols, and spaces. "
        "Output ONLY the transcribed text itself with no explanation, no quotes, and no markdown."
    )


def build_proofread_prompt(indexed_lines, scene="gov", custom_prompt=""):
    """根据业务场景生成整页上下文校对提示词（严格 1 对 1 行号映射，只输出改动项 JSON）。"""
    joined = "\n".join(indexed_lines)
    if scene == "gov":
        return (
            "你是严谨的中文政务公文OCR校对助手。请对照所附页面原图，核对下列编号文本行。\n"
            "重点检查：错别字与形近字、六角括号〔〕与发文字号、条文序号、日期与数字、"
            "金额符号¥与小数点/百分比、统一社会信用代码、机构名称及被红章遮挡的黑字。\n"
            "严格规则：\n"
            "1. 严格忠实原件图像，严禁润色、增删语义或臆造缺失内容。\n"
            "2. 严禁合并、拆分或串行替换，必须保持行号 1 对 1 对应；不要将印章残字或孤立标点扩写为正文句子。\n"
            "3. 仅返回有明确错误需要修正的行的 JSON 对象，格式如 {\"2\": \"修正后文本\"}。\n"
            "4. 若全部无误，仅返回 {}。不要输出任何解释或Markdown。\n\n"
            "待校对行：\n" + joined
        )

    extra = ""
    if scene == "custom" and (custom_prompt or "").strip():
        extra = "\nAdditional instructions: " + custom_prompt.strip() + "\n"

    return (
        "You are proofreading OCR results against the attached page image for a searchable PDF.\n"
        "Below are numbered OCR text lines detected on this page.\n"
        "Compare each line carefully with the page image. Fix OCR typos, misread characters, "
        "wrong punctuation, or missing/extra characters ONLY when clearly wrong in the image."
        + extra
        + "\nCRITICAL RULES:\n"
        "1. Do NOT merge or split lines; keep exact 1-to-1 line correspondence.\n"
        "2. Return ONLY a valid JSON object mapping changed line numbers (as strings) to corrected text, "
        "e.g. {\"2\": \"corrected line\", \"7\": \"another fix\"}.\n"
        "3. If all lines are already accurate, return {}.\n\n"
        "OCR lines:\n" + joined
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
        "host": str,           # 解析出的主机名
        "is_local": bool,      # 是否严格为本机回环地址（localhost / 127.x.x.x / ::1）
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
    hostname = parsed.hostname or ""
    is_local = is_loopback_host(hostname)

    # 辅助构造同源 URL
    def _build(new_path):
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, new_path, parsed.query, "")
        )

    def _pack(endpoint, models_url, kind, kind_label, protocol):
        return {
            "endpoint": endpoint,
            "models_url": models_url,
            "kind": kind,
            "kind_label": kind_label,
            "protocol": protocol,
            "host": hostname,
            "is_local": is_local,
        }

    # 1. 强制原样地址
    if forced_exact:
        protocol = "openai_chat"
        for pat, proto in _FULL_PATH_PATTERNS:
            if pat.search(clean_path):
                protocol = proto
                break
        return _pack(_build(clean_path or "/"), "", "forced_exact", "完整地址（原样保留）", protocol)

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
            return _pack(_build(clean_path), models_url, "full", "完整接口地址（直接使用）", proto)

    # 3. 路径末尾为 /chat（少打了 /completions）
    if re.search(r"/chat$", clean_path, re.IGNORECASE):
        base_p = re.sub(r"/chat$", "", clean_path, flags=re.IGNORECASE)
        return _pack(
            _build(clean_path + "/completions"),
            _build(base_p + "/models"),
            "base_versioned",
            "Base URL（自动补全 /completions）",
            "openai_chat",
        )

    # 4. 路径末尾带版本号或兼容段（如 /v1, /api/v3, /compatible-mode/v1, /v1beta/openai）
    if _VERSIONED_BASE_RE.search(clean_path):
        return _pack(
            _build(clean_path + "/chat/completions"),
            _build(clean_path + "/models"),
            "base_versioned",
            "Base URL（自动补全 /chat/completions）",
            "openai_chat",
        )

    # 5. 裸域名 / 根路径 / 无版本号前缀（如 http://127.0.0.1:11434 或 https://api.openai.com）
    base_prefix = clean_path
    return _pack(
        _build(base_prefix + "/v1/chat/completions"),
        _build(base_prefix + "/v1/models"),
        "base_root",
        "根 Base URL（自动补全 /v1/chat/completions）",
        "openai_chat",
    )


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


def _http_json_request(url, payload=None, headers=None, timeout=60, method=None, bypass_proxy=False):
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_method = method or ("POST" if data is not None else "GET")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=req_method)
    ctx = ssl.create_default_context()
    try:
        # 本机回环请求强制绕过系统/VPN/Clash代理，防止涉密文档被代理拦截转发
        if bypass_proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=ctx),
            )
            resp_ctx = opener.open(req, timeout=timeout)
        else:
            resp_ctx = urllib.request.urlopen(req, timeout=timeout, context=ctx)
        with resp_ctx as resp:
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


def _build_vision_payload(
    model, prompt, img_b64, protocol, max_tokens=512, mime="image/png", disable_thinking=False
):
    data_uri = f"data:{mime};base64,{img_b64}"
    if protocol == "ollama_chat":
        body = {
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
        if disable_thinking:
            body["think"] = False
        return body
    if protocol == "ollama_generate":
        body = {
            "model": model,
            "stream": False,
            "options": {"temperature": 0},
            "prompt": prompt,
            "images": [img_b64],
        }
        if disable_thinking:
            body["think"] = False
        return body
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
    body = {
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
    if disable_thinking:
        # 适配 Qwen3/4、vLLM、SGLang 等默认开启思考的 OpenAI 兼容网关
        body["reasoning_effort"] = "off"
    return body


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


def _is_trivial_noise_text(text):
    """判断是否为极短纯标点/空白/噪点文本（不含任何中英文或数字字符）。"""
    s = (text or "").strip()
    if not s:
        return True
    if len(s) <= 2 and not any(ch.isalnum() for ch in s):
        return True
    return False


def _is_plausible_refinement(orig_text, new_text, is_proofread=False):
    """防幻觉护栏：拒绝把孤立标点/印章残字扩写成整句，或整页校对时串行覆盖长行。"""
    orig_s = (orig_text or "").strip()
    new_s = (new_text or "").strip()
    if not new_s:
        return False
    # 孤立标点/空白短框禁止扩写成句子（如 "." -> "特此通知。"）
    if _is_trivial_noise_text(orig_s) and len(new_s) > 2:
        return False
    if is_proofread:
        # 整页校对：防止把单字/双字印章残片扩写成正文句子（如 "面" -> "乙方费用。"）
        if 0 < len(orig_s) <= 2 and len(new_s) > 4:
            return False
        # 整页校对：长行相似度过低时视为疑似串行错位，保留离线 OCR 原文
        if len(orig_s) >= 8:
            sim = difflib.SequenceMatcher(None, orig_s, new_s).ratio()
            if sim < 0.40:
                return False
    return True


def _sanitize_line_output(vlm_text, orig_text, is_proofread=False):
    """清洗并校验单行 VLM 输出，防止拒答/废话/长篇幻觉/串行污染文字层。"""
    if not vlm_text:
        return None
    cleaned = vlm_text.strip()
    # 去除 markdown 代码块
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    # 剥离模型偶发的提示词回显前缀（如 "Text Recognition:" / "识别结果："）
    cleaned = _ECHO_PREFIX_RE.sub("", cleaned).strip()
    # 仅当原识别文本不含外层成对引号时，剥离模型多余包裹的引号
    orig_s = (orig_text or "").strip()
    for lq, rq in (('"', '"'), ("'", "'"), ("“", "”")):
        if (
            len(cleaned) >= 2
            and cleaned.startswith(lq)
            and cleaned.endswith(rq)
            and not (orig_s.startswith(lq) and orig_s.endswith(rq))
        ):
            cleaned = cleaned[1:-1].strip()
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
    if not _is_plausible_refinement(orig_text, cleaned, is_proofread=is_proofread):
        return None
    return cleaned


def test_vlm_connection(raw_url, api_key="", model="", timeout=15, local_only=True):
    """
    用于 UI 一键检测 URL 自动识别结果及接口连通性。
    默认 local_only=True 强制仅允许本机回环地址，防止涉密文件外泄。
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

    if local_only and not info["is_local"]:
        return {
            "ok": False,
            "endpoint": info["endpoint"],
            "kind_label": "安全拦截",
            "protocol": info["protocol"],
            "models": [],
            "message": (
                f"【防泄密安全拦截】已开启“仅允许本机地址”，禁止将文档发送到外部主机 [{info['host']}]。\n"
                f"请改用本机地址（如 http://127.0.0.1:11434），"
                f"或确认内容不涉密后手动取消勾选“仅允许本机地址（防泄密）”。"
            ),
        }

    headers = _build_headers(api_key, info["protocol"])
    models = []

    # 优先探测 /models 或 Ollama /api/tags（零 token 消耗、不计费）
    if info["models_url"]:
        try:
            _, data = _http_json_request(
                info["models_url"],
                payload=None,
                headers=headers,
                timeout=timeout,
                method="GET",
                bypass_proxy=info["is_local"],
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
        local_only=True,
        prompt_scene="gov",
        custom_prompt="",
        disable_thinking=False,
    ):
        self.url_info = resolve_vlm_url(url)
        self.local_only = bool(local_only)
        if self.local_only and not self.url_info["is_local"]:
            raise PermissionError(
                f"【防泄密安全拦截】已开启“仅允许本机地址”，禁止将文档发送到外部主机 [{self.url_info['host']}]。"
            )
        self.endpoint = self.url_info["endpoint"]
        self.protocol = self.url_info["protocol"]
        self.is_local = self.url_info["is_local"]
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.mode = mode or "lowScore"
        self.min_score = float(min_score)
        self.timeout = max(5, int(timeout))
        self.concurrency = max(1, min(16, int(concurrency)))
        self.prompt_scene = (prompt_scene or "gov").strip()
        self.custom_prompt = (custom_prompt or "").strip()
        self.disable_thinking = bool(disable_thinking)
        self.headers = _build_headers(self.api_key, self.protocol)

    def _call_vision(self, prompt, img, max_tokens=512, fmt="PNG", max_side=None):
        img_b64, mime = _pil_to_b64(img, fmt=fmt, max_side=max_side)
        payload = _build_vision_payload(
            self.model,
            prompt,
            img_b64,
            self.protocol,
            max_tokens=max_tokens,
            mime=mime,
            disable_thinking=self.disable_thinking,
        )
        _, resp = _http_json_request(
            self.endpoint,
            payload=payload,
            headers=self.headers,
            timeout=self.timeout,
            method="POST",
            bypass_proxy=self.is_local,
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
            text = tb.get("text", "")
            # 跳过纯标点/空白噪点极短框，防止 VLM 对单个点号/线条残影产生幻觉扩写
            if _is_trivial_noise_text(text):
                continue
            if self.mode == "allLines":
                target_indices.append(idx)
            else:
                score = float(tb.get("score", 1.0))
                if score < self.min_score or _looks_suspicious(text):
                    target_indices.append(idx)

        if not target_indices:
            return tbs

        prompt = build_line_prompt(self.model, scene=self.prompt_scene, custom_prompt=self.custom_prompt)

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
            prompt = build_proofread_prompt(
                indexed_lines, scene=self.prompt_scene, custom_prompt=self.custom_prompt
            )
            try:
                raw_out = self._call_vision(
                    prompt, page_img, max_tokens=4096, fmt="JPEG", max_side=1600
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
                        cleaned = _sanitize_line_output(
                            v, tbs[idx].get("text", ""), is_proofread=True
                        )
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
