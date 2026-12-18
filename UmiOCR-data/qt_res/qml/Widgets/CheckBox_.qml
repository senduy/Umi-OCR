// ========================================================
// =============== 复选框/开关样式，不提供点击事件 ===============
// ========================================================

import QtQuick 2.15
import QtQuick.Controls 2.15

Rectangle {
    id: boxRoot
    property bool checked: false // 选中/非选中
    property bool enabledAnime: false // true 启用动画
    // 宽 >= 1.4*高 时渲染为现代胶囊拨动开关，否则（如 CheckButton）渲染为精致圆角复选框
    property bool isPill: width >= height * 1.4

    height: size_.line * 1.15
    width: size_.line * 2.15
    clip: true
    radius: isPill ? (height * 0.5) : (size_.btnRadius * 0.65)
    color: isPill
        ? (checked ? theme.specialTextColor : theme.coverColor3)
        : (checked ? theme.specialTextColor : theme.bgColor)
    border.width: isPill ? 0 : (checked ? 0 : 1.5)
    border.color: theme.coverColor4

    Behavior on color {
        enabled: qmlapp.enabledEffect && enabledAnime
        ColorAnimation {
            duration: 160
        }
    }

    // 胶囊开关滑块
    Rectangle {
        id: pillKnob
        visible: boxRoot.isPill
        width: Math.max(4, boxRoot.height - 4)
        height: width
        radius: width * 0.5
        anchors.verticalCenter: parent.verticalCenter
        x: boxRoot.checked ? (boxRoot.width - width - 2) : 2
        color: theme.bgColor

        Behavior on x {
            enabled: qmlapp.enabledEffect && boxRoot.enabledAnime
            NumberAnimation {
                duration: 160
                easing.type: Easing.OutCubic
            }
        }
    }

    // 方形复选框对勾
    Icon_ {
        visible: !boxRoot.isPill && boxRoot.checked
        anchors.fill: parent
        anchors.margins: 2
        icon: "yes"
        color: theme.bgColor
    }
}
