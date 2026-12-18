// =========================================
// =============== 样式的基类 ===============
// =========================================

import QtQuick 2.15

Item {
    // 主题名称
    property string themeTitle: "Unknow theme"

    // ========================= 【颜色】 =========================

    property color tabBarColor // 标签栏
    property color bgColor // 背景
    property color textColor // 主要文字
    property color subTextColor // 次要文字
    property color yesColor // 允许、成功
    property color noColor // 禁止、失败
    property color specialBgColor // 特殊背景，弹窗确认按钮
    property color specialTextColor // 特殊前景，文字、图标
    // 叠加层颜色，半透明，从浅到深
    property color coverColor1 // 大部分需要突出的背景
    property color coverColor2 // 按钮悬停
    property color coverColor3 // 阴影
    property color coverColor4 // 按钮按下

    // 必要的键
    property var keys: [
        "themeTitle",
        "tabBarColor",
        "bgColor",
        "textColor",
        "subTextColor",
        "yesColor",
        "noColor",
        "specialBgColor",
        "specialTextColor",
        "coverColor1",
        "coverColor2",
        "coverColor3",
        "coverColor4",
    ]
    // 默认主题 / 当前读入的主题配置
    property var all: {
        // 默认浅色主题（现代极简浅灰蓝）
        "Default Light": {
            "themeTitle": qsTr("晴空浅白"),
            "tabBarColor": "#EEF2F7",
            "bgColor": "#FFFFFF",
            "textColor": "#1E293B",
            "subTextColor": "#64748B",
            "yesColor": "#16A34A",
            "noColor": "#DC2626",
            "specialBgColor": "#DBEAFE",
            "specialTextColor": "#2563EB",
            "coverColor1": "#0C0F172A",
            "coverColor2": "#160F172A",
            "coverColor3": "#240F172A",
            "coverColor4": "#380F172A",
        },
        // 默认深色主题（现代深岩灰蓝）
        "Default Dark": {
            "themeTitle": qsTr("深邃岩黑"),
            "tabBarColor": "#151921",
            "bgColor": "#1E2430",
            "textColor": "#F1F5F9",
            "subTextColor": "#94A3B8",
            "yesColor": "#22C55E",
            "noColor": "#F87171",
            "specialBgColor": "#1D3B68",
            "specialTextColor": "#60A5FA",
            "coverColor1": "#12FFFFFF",
            "coverColor2": "#1EFFFFFF",
            "coverColor3": "#2EFFFFFF",
            "coverColor4": "#42FFFFFF",
        },
        // 护眼暖纸（适合长时间阅读/文档校对）
        "Warm Paper": {
            "themeTitle": qsTr("护眼暖纸"),
            "tabBarColor": "#EFECE4",
            "bgColor": "#FAF8F2",
            "textColor": "#2B2620",
            "subTextColor": "#756B5E",
            "yesColor": "#15803D",
            "noColor": "#C2410C",
            "specialBgColor": "#FEF3C7",
            "specialTextColor": "#B45309",
            "coverColor1": "#0C2B2620",
            "coverColor2": "#162B2620",
            "coverColor3": "#242B2620",
            "coverColor4": "#382B2620",
        },
        // 静谧深海（高对比极客深蓝）
        "Midnight Ocean": {
            "themeTitle": qsTr("静谧深海"),
            "tabBarColor": "#0B1220",
            "bgColor": "#111C2F",
            "textColor": "#E2E8F0",
            "subTextColor": "#8BA0BD",
            "yesColor": "#34D399",
            "noColor": "#FB7185",
            "specialBgColor": "#164E63",
            "specialTextColor": "#38BDF8",
            "coverColor1": "#14FFFFFF",
            "coverColor2": "#20FFFFFF",
            "coverColor3": "#30FFFFFF",
            "coverColor4": "#44FFFFFF",
        },
        // 抄： https://github.com/altercation/solarized
        "Solarized Light": {
            "themeTitle": "Solarized Light",
            "tabBarColor": "#E7DFCA",
            "bgColor": "#FDF6E3",
            "textColor": "#475B62",
            "subTextColor": "#839496",
            "yesColor": "#2AA198",
            "noColor": "#DC322F",
            "specialBgColor": "#EEE8D5",
            "specialTextColor": "#268BD2",
            "coverColor1": "#0E073642",
            "coverColor2": "#18073642",
            "coverColor3": "#26073642",
            "coverColor4": "#3A073642"
        },
        "Solarized Dark": {
            "themeTitle": "Solarized Dark",
            "tabBarColor": "#00232C",
            "bgColor": "#002B36",
            "textColor": "#CBD5D6",
            "subTextColor": "#839496",
            "yesColor": "#2AA198",
            "noColor": "#F14C4C",
            "specialBgColor": "#073642",
            "specialTextColor": "#38BDF8",
            "coverColor1": "#14FFFFFF",
            "coverColor2": "#22FFFFFF",
            "coverColor3": "#34FFFFFF",
            "coverColor4": "#48FFFFFF"
        },
        // 抄： https://github.com/Fndroid/clash_for_windows_pkg
        "Cyberpunk": {
            "themeTitle": qsTr("赛博朋克"),
            "tabBarColor": "#0B1026",
            "bgColor": "#141B38",
            "textColor": "#F8FAFC",
            "subTextColor": "#94A3C8",
            "yesColor": "#4ADE80",
            "noColor": "#FB7185",
            "specialBgColor": "#3B1D5E",
            "specialTextColor": "#F472B6",
            "coverColor1": "#18FFFFFF",
            "coverColor2": "#26FFFFFF",
            "coverColor3": "#38FFFFFF",
            "coverColor4": "#4CFFFFFF"
        }
    }
    // 主题控制器
    property ThemeManager manager: ThemeManager{}

    // ========================= 【字体】 =========================

    // 主要UI文字字体，内容可控，可以用裁切的ttf
    property string fontFamily: "Microsoft YaHei"
    // 数据显示文字字体，内容不可控，用兼容性好的系统字体
    property string dataFontFamily: "Microsoft YaHei"
}