// ==============================================
// =============== 批量PDF的配置项 ===============
// ==============================================

import QtQuick 2.15
import "../../Configs"

Configs {
    category_: "BatchPDF"
    signal clickIgnoreArea() // 打开忽略区域
    signal clickTestVlm() // 检测 VLM 地址识别与连通性
    signal clickApplyGovPreset() // 一键套用政务公文防泄密预设
    signal clickApplyArchivePreset() // 一键套用扫描档案加工预设

    configDict: {
        // OCR参数
        "ocr": qmlapp.globalConfigs.ocrManager.deploy(this, "ocr"), 

        // 后处理
        "tbpu": {
            "title": qsTr("OCR文本后处理"),
            "type": "group",

            "parser": qmlapp.globalConfigs.utilsDicts.getTbpuParser(),
            "btns": {
                "title": "👈"+qsTr("点击表格，可设置更多内容"),
                "btnsList": [],
            },
            "ignoreArea": {
                "type": "var",
                "save": false,
            },
            "ignoreRangeStart": { // 忽略区域范围
                "default": 1,
                "save": false,
            },
            "ignoreRangeEnd": {
                "default": -1,
                "save": false,
            },
        },

        // 文档参数
        "doc": {
            "title": qsTr("文档处理"),
            "type": "group",

            "govPresetBtn": {
                "title": qsTr("快捷预设"),
                "toolTip": qsTr("一步开启：300 DPI + 离线高精度 + 去红章 + 清理旧隐藏层 + 公文六角括号纠偏 + 双层PDF + VLM本机防泄密锁定。"),
                "btnsList": [
                    {
                        "text": qsTr("一键套用：政务公文防泄密"),
                        "onClicked": clickApplyGovPreset,
                        "textColorKey": "specialTextColor",
                        "bgColorKey": "specialBgColor",
                    },
                    {
                        "text": qsTr("一键套用：档案扫描直出"),
                        "onClicked": clickApplyArchivePreset,
                        "textColorKey": "specialTextColor",
                        "bgColorKey": "specialBgColor",
                    },
                ],
            },
            "extractionMode": {
                "title": qsTr("内容提取模式"),
                "toolTip": qsTr("若一页文档既存在图片又存在文本，如何进行处理"),
                "optionsList": [
                    ["mixed", qsTr("混合OCR/原文本")],
                    ["fullPage", qsTr("整页强制OCR")],
                    ["imageOnly", qsTr("仅OCR图片")],
                    ["textOnly", qsTr("仅拷贝原有文本")],
                ],
            },
            "dpi": {
                "title": qsTr("渲染精度 (DPI)"),
                "toolTip": qsTr("整页强制OCR及高精度复核时的页面渲染分辨率。300 DPI 为推荐平衡值；400/600 DPI 适合极小字号或 600 DPI 扫描档案（内存与耗时显著增加，程序会自动降低并发进程数）。"),
                "default": 300,
                "optionsList": [
                    [150, "150 DPI (" + qsTr("快速") + ")"],
                    [200, "200 DPI"],
                    [250, "250 DPI"],
                    [300, "300 DPI (" + qsTr("推荐") + ")"],
                    [400, "400 DPI (" + qsTr("极清小字") + ")"],
                    [600, "600 DPI (" + qsTr("超清微字/高耗内存") + ")"],
                ],
            },
            "highAccOffline": {
                "title": qsTr("离线 CPU 精度增强"),
                "default": true,
                "toolTip": qsTr("纯离线 CPU 运行：启用自适应空白分块防双栏粘连、低对比度扫描件增强及低置信度行高清白边二次复核。"),
            },
            "autoMultiProcess": {
                "title": qsTr("自动多进程加速"),
                "default": true,
                "advanced": true,
                "toolTip": qsTr("默认已自动开启并隐藏于高级选项：程序会根据所选 DPI、CPU 物理核心数、可用内存与文档页数自动决定是否启用多进程及并发数（如 300 DPI 高并发、600 DPI 降并发防内存溢出，极短文档自动走单进程）。\n仅在低配机或希望强制单进程省资源时手动关闭。"),
            },
            "removeRedSeal": {
                "title": qsTr("去除红色印章干扰"),
                "default": false,
                "toolTip": qsTr("纯离线 CPU 通道分离去除红色公章/水印，提升盖章压字合同与票据的识别率。"),
            },
            "stripOldOcrText": {
                "title": qsTr("清理旧隐藏文字层"),
                "default": true,
                "toolTip": qsTr("生成双层 PDF 前自动清除原文档中已有的劣质隐形 OCR 层（保留可见文字和图片），避免双层叠字乱码。"),
            },
            "govPostFix": {
                "title": qsTr("公文格式自动纠偏"),
                "default": true,
                "toolTip": qsTr("纯离线保守正则修正：自动修复发文字号年份错配六角括号（如 〔2026】→〔2026〕），不篡改正文内容。"),
            },
            "vlmEnable": {
                "title": qsTr("启用 VLM 视觉模型增强"),
                "default": false,
                "toolTip": qsTr("默认仅使用纯离线 CPU 引擎；勾选后展开 VLM 配置，调用本地或在线视觉模型对疑难行或整页做高精度复核。"),
            },
            "vlm": {
                "title": qsTr("VLM 视觉模型配置"),
                "type": "group",
                "visibleWhen": "doc.vlmEnable",

                "url": {
                    "title": qsTr("接口地址 (URL)"),
                    "default": "",
                    "placeholder": qsTr("Base URL 或完整地址（自动识别）"),
                    "toolTip": qsTr("自动识别 Base URL 或完整 Endpoint：\n• 仅填 Base URL（如 http://127.0.0.1:11434 或 https://api.xxx/v1）将自动补全 /chat/completions\n• 填完整地址（如 .../v1/chat/completions、.../api/chat、.../responses）将直接使用\n• 末尾加 # 可强制按原样地址请求"),
                },
                "apiKey": {
                    "title": qsTr("API Key（可选）"),
                    "default": "",
                    "isPassword": true,
                    "placeholder": qsTr("可留空（本地服务无需填写）"),
                    "toolTip": qsTr("可选参数。本地 Ollama / vLLM / LM Studio 等无需鉴权时直接留空即可。"),
                },
                "localOnly": {
                    "title": qsTr("仅允许本机地址（防泄密）"),
                    "default": true,
                    "toolTip": qsTr("严格锁定仅允许 127.0.0.1 / localhost / ::1，并强制绕过系统代理，防止涉密文件外发。如需调用外部API请手动取消勾选。"),
                },
                "model": {
                    "title": qsTr("模型名称"),
                    "default": "",
                    "placeholder": qsTr("如 glm-ocr / qwen3-vl:2b"),
                    "toolTip": qsTr("填写目标服务可用的视觉多模态模型 ID（本机推荐极轻量 glm-ocr 或 qwen3-vl:2b）。"),
                },
                "promptScene": {
                    "title": qsTr("提示词场景"),
                    "default": "gov",
                    "toolTip": qsTr("针对专职小模型（如 glm-ocr）会自动适配最简指令，针对通用视觉模型则启用对应场景高精度提示词。"),
                    "optionsList": [
                        ["gov", qsTr("政务公文（忠实原件/发文字号/去红章）")],
                        ["general", qsTr("通用文档")],
                        ["custom", qsTr("自定义提示词")],
                    ],
                },
                "customPrompt": {
                    "title": qsTr("自定义提示词"),
                    "default": "",
                    "placeholder": qsTr("输入自定义 OCR 提示词"),
                    "visibleWhen": {"key": "doc.vlm.promptScene", "value": "custom"},
                    "toolTip": qsTr("仅在“自定义提示词”场景下生效。"),
                },
                "mode": {
                    "title": qsTr("增强策略"),
                    "default": "lowScore",
                    "toolTip": qsTr("严格保留离线检测的精准坐标，仅提升识别文字准确率：\n• 疑难行高清重识：仅对低置信度行裁剪 300 DPI 局部图重识（最省流、本地小模型效果极佳）\n• 整页上下文校对：每页仅 1 次请求，结合整页视觉与语义修正形近字\n• 全行高清重识：全部行均由 VLM 重识（手写/模糊/古籍最高精度）"),
                    "optionsList": [
                        ["lowScore", qsTr("疑难行高清重识（推荐）")],
                        ["pageProofread", qsTr("整页上下文校对（每页1次）")],
                        ["allLines", qsTr("全行高清重识（最高精度）")],
                    ],
                },
                "minScore": {
                    "title": qsTr("触发重识置信度"),
                    "default": 0.9,
                    "isInt": false,
                    "min": 0.5,
                    "max": 1.0,
                    "visibleWhen": {"key": "doc.vlm.mode", "value": "lowScore"},
                    "toolTip": qsTr("离线识别置信度低于该阈值的文本行将送交 VLM 高清重识（建议 0.85~0.92）。"),
                },
                "timeout": {
                    "title": qsTr("请求超时"),
                    "default": 60,
                    "isInt": true,
                    "min": 5,
                    "max": 600,
                    "unit": qsTr("秒"),
                    "advanced": true,
                },
                "concurrency": {
                    "title": qsTr("并发请求数"),
                    "default": 4,
                    "isInt": true,
                    "min": 1,
                    "max": 16,
                    "advanced": true,
                },
                "disableThinking": {
                    "title": qsTr("关闭思考模式（Qwen4 等）"),
                    "default": false,
                    "toolTip": qsTr("适配 Qwen3/4、vLLM、SGLang 等默认开启思考的视觉模型：OpenAI 兼容请求传入 reasoning_effort=\"off\"，Ollama 传入 think=false，大幅提速并避免整页校对因思考耗尽 token 失败。普通非思考接口若报 400 请保持关闭。"),
                },
                "testBtns": {
                    "title": qsTr("地址与连通性"),
                    "btnsList": [
                        {
                            "text": qsTr("自动识别 URL 并测试"),
                            "onClicked": clickTestVlm,
                            "textColorKey": "specialTextColor",
                        },
                    ],
                },
            },
        },

        // 任务参数
        "mission": {
            "title": qsTr("批量任务"),
            "type": "group",

            "recurrence": {
                "title": qsTr("递归读取子文件夹"),
                "toolTip": qsTr("导入文件夹时，导入子文件夹中全部文档"),
                "default": false,
            },
            "dirType": {
                "title": qsTr("保存到"),
                "optionsList": [
                    ["source", qsTr("文档原目录")],
                    ["specify", qsTr("指定目录")],
                ],
            },
            "dir": {
                "title": qsTr("指定目录"),
                "toolTip": qsTr("必须先指定“保存到指定目录”才生效"),
                "type": "file",
                "selectExisting": true, // 选择现有
                "selectFolder": true, // 选择文件夹
                "dialogTitle": qsTr("OCR结果保存目录"),
            },
            "fileNameFormat": {
                "title": qsTr("文件名格式"),
                "toolTip": qsTr("无需填写拓展名。支持插入以下占位符：\n%date 日期时间\n%name 原文档名\n%range 识别页数范围。只有识别页数小于总页数时才会显示。\n举例：[OCR]_%name%range_%date\n生成：[OCR]_文档A(p2-10)_20230901_1213.txt\n添加占位符可以避免旧文件被新文件覆盖。"),
                "default": "[OCR]_%name%range_%date",
                "advanced": true,
            },
            "datetimeFormat": {
                "title": qsTr("日期时间格式"),
                "toolTip": qsTr("文件名中 %date 的日期格式。支持插入以下占位符：\n%Y 年、 %m 月、 %d 日、 %H 小时、 \n%M 分钟、 %S 秒 、 %unix 时间戳 \n举例：%Y年%m月%d日_%H-%M\n生成：2023年09月01日_12-13.txt"),
                "default": "%Y%m%d_%H%M",
                "advanced": true,
            },

            "filesType": {
                "title": qsTr("保存文件类型"),
                "type": "group",
                "enabledFold": true,
                "fold": false,

                "pdfLayered": {
                    "title": qsTr("layered.pdf 双层可搜索文档"),
                    "toolTip": qsTr("保留原有图片，叠加一层透明文字，可以搜索和复制"),
                    "default": true,
                },
                "pdfOneLayer": {
                    "title": qsTr("text.pdf 单层纯文本文档"),
                    "toolTip": qsTr("创建空白PDF文档，只写入识别文字，不含图片"),
                    "default": false,
                },
                "txt": {
                    "title": qsTr("txt 标准格式"),
                    "toolTip": qsTr("含识别文字和页数信息"),
                    "default": false,
                },
                "txtPlain": {
                    "title": qsTr("p.txt 纯文字格式"),
                    "toolTip": qsTr("输出所有识别文字"),
                    "default": false,
                },
                "csv": {
                    "title": qsTr("csv 表格文件(Excel)"),
                    "toolTip": qsTr("将页数信息和识别内容写入csv表格文件。可用Excel打开，另存为xlsx格式。"),
                    "default": false,
                },
                "jsonl": {
                    "title": qsTr("jsonl 原始信息"),
                    "toolTip": qsTr("每行为一条json数据，便于第三方程序读取操作"),
                    "default": false,
                },
            },

            "ignoreBlank": {
                "title": qsTr("忽略空白页"),
                "toolTip": qsTr("若某一页没有文字或识别失败，也不会输出错误提示信息"),
                "default": true,
            },
            "archive": {
                "title": qsTr("扫描图像档案 / 格式转换"),
                "type": "group",
                "enabledFold": true,
                "fold": false,

                "outputSinglePdf": {
                    "title": qsTr("同时保留纯图 PDF（2.PDF）"),
                    "default": false,
                    "toolTip": qsTr("拖入 JPG/TIF 扫描文件夹时，保留无损直嵌合并的单层纯图 PDF。若同时勾选双层 PDF 且开启干净 .pdf 后缀，将自动分入 纯图PDF/ 与 双层PDF/ 子目录防覆盖。"),
                },
                "outputMultiTiff": {
                    "title": qsTr("同时导出多页 TIFF"),
                    "default": false,
                    "toolTip": qsTr("将每个扫描文件夹内的 JPG/TIF 按自然页码顺序合并导出为多页 TIFF（若取消勾选所有 OCR 输出格式，则仅执行纯格式转换）。"),
                },
                "tiffCompression": {
                    "title": qsTr("多页 TIFF 压缩方式"),
                    "default": "tiff_lzw",
                    "visibleWhen": "mission.archive.outputMultiTiff",
                    "optionsList": [
                        ["tiff_lzw", qsTr("无损 LZW（推荐通用）")],
                        ["tiff_adobe_deflate", qsTr("无损 Deflate（体积更小）")],
                        ["jpeg", qsTr("JPEG-in-TIFF（最紧凑/有损）")],
                    ],
                },
                "cleanPdfName": {
                    "title": qsTr("双层 PDF 直接用 .pdf 后缀"),
                    "default": false,
                    "toolTip": qsTr("勾选后输出 原名.pdf 而非 原名.layered.pdf。若输出路径与源 PDF 冲突，将自动回退为 .layered.pdf 防止覆盖原件。"),
                },
                "keepSubDir": {
                    "title": qsTr("输出到指定目录时保留子目录"),
                    "default": false,
                    "toolTip": qsTr("批量递归拖入多层扫描根目录且保存到指定目录时，保留相对目录结构。"),
                },
            },
        },

        // 任务完成后续操作
        "postTaskActions": qmlapp.globalConfigs.utilsDicts.getPostTaskActions(),

        "other": {
            "title": qsTr("其它"),
            "type": "group",
            "simpleNotificationType": qmlapp.globalConfigs.utilsDicts.getSimpleNotificationType()
        },
    }
}