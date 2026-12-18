// =========================================
// =============== 水平进度条 ===============
// =========================================

import QtQuick 2.15
import QtGraphicalEffects 1.15

Rectangle {
    id: progressBarRoot
    property real percent: 0 // 百分比，0~1
    property color highlightColor: theme.specialTextColor // 高亮颜色
    color: theme.coverColor1 // 背景颜色
    radius: height * 0.5 // 整体胶囊圆角
    Rectangle {
        width: Math.max(0, Math.min(1, percent)) * parent.width // 宽度动态计算
        anchors.top: parent.top
        anchors.bottom: parent.bottom
        anchors.left: parent.left
        radius: parent.radius
        color: parent.highlightColor
        Behavior on width {
            enabled: qmlapp.enabledEffect
            NumberAnimation {
                duration: 180
                easing.type: Easing.OutCubic
            }
        }
    }

    // 内圆角裁切
    layer.enabled: true
    layer.effect: OpacityMask {
        maskSource: Rectangle {
            width: progressBarRoot.width
            height: progressBarRoot.height
            radius: progressBarRoot.radius
        }
    }
}