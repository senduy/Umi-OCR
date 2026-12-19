// ==================================================
// =============== 功能页：批量文档处理 ===============
// ==================================================

import QtQuick 2.15
import QtQuick.Controls 2.15

import ".."
import "../../Widgets"
import "../../Widgets/ResultLayout"
import "../../Widgets/IgnoreArea"

/* 文档参数：
    path 路径
    pages 页数显示
    state 状态显示
    page_count 总页数
    range_start 范围开始
    range_end 范围结束
    is_encrypted 需要密码
    is_authenticate 密码正确
    password 密码
*/

TabPage {
    id: tabPage

    // ========================= 【逻辑】 =========================

    property string msnID: "" // 当前任务ID
    property var archiveMetaMap: ({}) // 保存图像档案分组元数据，避免 Qt ListModel 对数组字段的兼容风险

    // 异步加载一批文档、图片或扫描文件夹
    function addDocs(paths) {
        if(paths.length <= 0) return
        const isRecurrence = configsComp.getValue("mission.recurrence")
        qmlapp.asynFilesLoader.run(paths,"doc_or_archive",isRecurrence,onAddDocs)
    }
    // 完毕后，将合法文档/图像分组加入表格
    function onAddDocs(docs) {
        if(docs.length <= 0) return
        let encryptedCount = 0
        let archiveMap = archiveMetaMap
        for(let i in docs) {
            const info = docs[i]
            const isArchive = Boolean(info.is_archive_group)
            if(isArchive) {
                archiveMap[info.path] = {
                    is_archive_group: true,
                    doc_name: info.doc_name || "",
                    rel_dir: info.rel_dir || "",
                    image_paths: info.image_paths || [],
                }
            } else {
                delete archiveMap[info.path]
            }
            filesTableView.add({
                // 显示：路径，状态，页范围
                path: info.path,
                pages: `${info.page_count}`, // 如果范围为整本，只显示总页数。否则显示 起始-结束
                state: info.is_encrypted ? qsTr("加密") : (isArchive ? qsTr("待合成") : ""),
                // 数据
                page_count: info.page_count,
                range_start: 1,
                range_end: info.page_count,
                is_encrypted: info.is_encrypted, // 有密码
                is_authenticate: !info.is_encrypted, // 已解密（密码正确）
                password: "",
            })
            if(info.is_encrypted) encryptedCount++
        }
        archiveMetaMap = archiveMap
        if(encryptedCount > 0) {
            qmlapp.popup.simple(qsTr("%1个加密文档").arg(encryptedCount),
                qsTr("请点击文件名填写密码"))
        }
    }

    // 运行文档任务
    function docStart() {
        const fileCount = filesTableView.rowCount
        if(fileCount <= 0) {
            ctrlPanel.stopFinished()
            return
        }
        // 获取信息
        const docs = filesTableView.getColumnsValues([
            "path","range_start", "range_end", "page_count", "is_encrypted", "is_authenticate", "password"])
        // 第1次遍历：检查密码填写
        for(let i = 0; i < fileCount; i++) {
            const d = docs[i]
            if(d.is_encrypted && !d.is_authenticate) {
                qmlapp.popup.message(qsTr("文档已加密"), qsTr("【%1】\n请点击文档名，设置密码").arg(d.path), "warning")
                ctrlPanel.stopFinished()
                return
            }
        }
        // 第2次遍历：刷新信息并挂载图像档案分组元数据
        let allPages = 0 // 页总数
        for(let i = 0; i < fileCount; i++) {
            const d = docs[i]
            allPages += d.range_end - d.range_start + 1
            filesTableView.setProperty(d.path, "state", qsTr("排队"))
            const meta = archiveMetaMap[d.path]
            if(meta && meta.is_archive_group) {
                d.is_archive_group = true
                d.doc_name = meta.doc_name
                d.rel_dir = meta.rel_dir
                d.image_paths = meta.image_paths
            } else {
                d.is_archive_group = false
            }
        }
        // 若tabPanel面板的下标没有变化过，则切换到记录页
        if(tabPanel.indexChangeNum < 2)
            tabPanel.currentIndex = 1
        // 任务进度 开始计时
        ctrlPanel.runFinished(allPages)
        // 提交任务
        const argd = configsComp.getValueDict()
        tabPage.callPy("msnDocs", docs, argd)
    }

    // 停止文档任务
    function docStop() {
        tabPage.callPy("msnStop")
        // 刷新表格，清空未执行的任务的状态
        let msnLength = filesTableView.rowCount
        for(let i = 0; i < msnLength; i++) {
            const row = filesTableView.get(i)
            const s = row.state
            if(s.length > 0 && s[0] !== "√" && s[0] !== "×") {
                filesTableView.setProperty(i, "state", "")
            }
        }
        ctrlPanel.stopFinished()
    }

    // 仅在当前插件存在稳健纯中文模型时切换，避免影响其他插件
    function preferSteadyChineseModel() {
        const langMeta = configsComp.originDict && configsComp.originDict["ocr.language"]
        if(!langMeta || !langMeta.optionsList) return
        for(let i = 0; i < langMeta.optionsList.length; i++) {
            if(langMeta.optionsList[i][0] === "简体中文(PP-OCRv4)") {
                configsComp.setValue("ocr.language", "简体中文(PP-OCRv4)", true, true)
                return
            }
        }
    }

    // 一键套用政务公文防泄密预设（步骤最少，默认纯离线本机闭环）
    function applyGovPreset() {
        preferSteadyChineseModel()
        configsComp.setValue("doc.extractionMode", "fullPage", true, true)
        configsComp.setValue("doc.dpi", 300, true, true)
        configsComp.setValue("doc.highAccOffline", true, true, true)
        configsComp.setValue("doc.removeRedSeal", true, true, true)
        configsComp.setValue("doc.stripOldOcrText", true, true, true)
        configsComp.setValue("doc.govPostFix", true, true, true)
        configsComp.setValue("doc.vlm.localOnly", true, true, true)
        configsComp.setValue("doc.vlm.promptScene", "gov", true, true)
        configsComp.setValue("mission.filesType.pdfLayered", true, true, true)
        qmlapp.popup.simple(
            qsTr("已套用政务公文防泄密模式"),
            qsTr("PP-OCRv4 + 300 DPI + 去红章 + 公文纠偏 + 双层PDF + 本机防外泄，拖入PDF即可开始")
        )
    }

    // 一键套用扫描档案直出预设（拖入 JPG/TIF 文件夹根目录 → 纯图PDF + 双层PDF，干净原名.pdf）
    function applyArchivePreset() {
        preferSteadyChineseModel()
        configsComp.setValue("doc.extractionMode", "fullPage", true, true)
        configsComp.setValue("doc.dpi", 300, true, true)
        configsComp.setValue("doc.highAccOffline", true, true, true)
        configsComp.setValue("doc.removeRedSeal", true, true, true)
        configsComp.setValue("doc.stripOldOcrText", true, true, true)
        configsComp.setValue("doc.govPostFix", true, true, true)
        configsComp.setValue("mission.recurrence", true, true, true)
        configsComp.setValue("mission.fileNameFormat", "%name", true, true)
        configsComp.setValue("mission.filesType.pdfLayered", true, true, true)
        configsComp.setValue("mission.archive.outputSinglePdf", true, true, true)
        configsComp.setValue("mission.archive.cleanPdfName", true, true, true)
        qmlapp.popup.simple(
            qsTr("已套用档案扫描直出模式"),
            qsTr("PP-OCRv4 稳健模式：拖入扫描根目录即可按子文件夹自动合成 纯图PDF/ 与 双层PDF/（原名.pdf）")
        )
    }

    // 测试 VLM 地址自动识别与连通性
    function testVlm() {
        const url = configsComp.getValue("doc.vlm.url")
        const apiKey = configsComp.getValue("doc.vlm.apiKey")
        const model = configsComp.getValue("doc.vlm.model")
        const timeout = configsComp.getValue("doc.vlm.timeout")
        const localOnly = configsComp.getValue("doc.vlm.localOnly")
        qmlapp.popup.simple(qsTr("正在检测 VLM 接口..."), url ? url : qsTr("未填写地址"))
        tabPage.callPy("testVlmConnection", url, apiKey, model, timeout, localOnly)
    }

    // 接收 VLM 连通性测试结果
    function onVlmTestResult(res) {
        const title = res.ok ? qsTr("VLM 接口检测通过") : qsTr("VLM 接口检测提示")
        const type = res.ok ? "" : "warning"
        qmlapp.popup.message(title, res.message, type)
    }

    // 文件表格中单击文档
    function onClickDoc(index) {
        if(ctrlPanel.state_ !== "stop") return
        const info = filesTableView.get(index)
        if(Object.keys(info).length <= 0) return
        const meta = archiveMetaMap[info.path]
        if(meta && meta.is_archive_group) {
            qmlapp.popup.simple(
                qsTr("图像档案分组"),
                qsTr("%1（共 %2 张图像，点击开始将自动合成处理）").arg(meta.doc_name || path2name(info.path)).arg(meta.image_paths ? meta.image_paths.length : info.page_count)
            )
            return
        }
        previewDoc.show(info)
    }

    // 关闭页面
    function closePage() {
        if(ctrlPanel.state_ !== "stop") {
            const argd = { yesText: qsTr("依然关闭") }
            const callback = (flag)=>{
                if(flag) {
                    docStop()
                    delPage()
                }
            }
            qmlapp.popup.dialog("", qsTr("任务正在进行中。\n要结束任务并关闭页面吗？"), callback, "warning", argd)
        }
        else {
            delPage()
        }
    }

    // ========================= 【python调用qml】 =========================

    // 准备开始处理一个文档
    function onDocStart(path) {
        // 刷新表格显示
        const d = filesTableView.get(path)
        let state = `0/${d.range_end - d.range_start + 1}`
        filesTableView.setProperty(path, "state", state)
    }

    // 获取一个文档的一页的结果
    function onDocGet(path, page, res) {
        // 刷新单个文档的信息
        const d = filesTableView.get(path)
        const state = `${page - d.range_start + 1}/${d.range_end - d.range_start + 1}`
        filesTableView.setProperty(path, "state", state)
        // 提取文字，添加到结果表格
        const title = path2name(path)
        res.title = `${title} - ${page}`
        resultsTableView.addOcrResult(res)
        ctrlPanel.msnStep(1)
    }

    // 一个文档处理完毕。 isAll==true 时所有文档处理完毕。
    function onDocEnd(path, msg, isAll) {
        const errTitle = qsTr("文档识别异常")
        // 成功结束
        if(msg.startsWith("[Success]")) {
            filesTableView.setProperty(path, "state", "√")
            msg = ""
        }
        // 单个文档任务失败，总体未结束
        else if(!isAll) {
            filesTableView.setProperty(path, "state", "× "+ qsTr("失败"))
            qmlapp.popup.simple(errTitle, msg)
        }
        // 所有文档处理完毕
        if(isAll) {
            const simpleType = configsComp.getValue("other.simpleNotificationType")
            qmlapp.popup.simple(qsTr("批量识别完成"), "", simpleType)
            if(msg) // 如果有异常，则弹窗
                qmlapp.popup.message(errTitle, msg, "error")
            ctrlPanel.stopFinished()
            // 任务完成后续操作
            qmlapp.globalConfigs.utilsDicts.postTaskHardwareCtrl(
                configsComp.getValue("postTaskActions.system")
            )
        }
    }

    // 路径转文件名
    function path2name(path) {
        const parts = path.split("/")
        return parts[parts.length - 1]
    }

    // ========================= 【布局】 =========================

    // 配置
    configsComp: BatchDOCConfigs {
        onClickTestVlm: tabPage.testVlm()
        onClickApplyGovPreset: tabPage.applyGovPreset()
        onClickApplyArchivePreset: tabPage.applyArchivePreset()
    }

    // 主区域：可切换双栏面板
    DoubleSwitchableLayout {
        id: doubleLayout
        saveKey: "BatchDOC_1"
        anchors.fill: parent

        // 面板A：控制板+文件表格
        itemA: Panel {
            anchors.fill: parent

            // 上方控制板
            MissionCtrlPanel {
                id: ctrlPanel
                anchors.top: parent.top
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.margins: size_.spacing
                height: size_.line * 2

                onRunClicked: tabPage.docStart()
                onPauseClicked: {
                    tabPage.callPy("msnPause")
                    pauseFinished()
                }
                onResumeClicked: {
                    tabPage.callPy("msnResume")
                    resumeFinished()
                }
                onStopClicked: tabPage.docStop()
            }

            // 下方文件表格
            FilesTableView {
                id: filesTableView
                anchors.top: ctrlPanel.bottom
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                anchors.margins: size_.spacing
                anchors.topMargin: size_.smallSpacing
                headers: [
                    {key: "path", title: qsTr("文档"), left: true, display: path2name,
                        btn: true, onClicked:onClickDoc},
                    {key: "state", title: qsTr("状态"), btn: true, onClicked:onClickDoc},
                    {key: "pages", title: qsTr("页数"), btn: true, onClicked:onClickDoc},
                ]
                openBtnText: qsTr("打开文档")
                clearBtnText: qsTr("清空")
                defaultTips: qsTr("拖入文档、图片或扫描文件夹")
                fileDialogTitle: qsTr("请选择文档或扫描图片")
                fileDialogNameFilters: [qsTr("文档或图片")+" (*.pdf *.xps *.epub *.mobi *.fb2 *.cbz *.jpg *.jpeg *.jpe *.jfif *.tif *.tiff *.png *.bmp *.webp)"]
                isLock: ctrlPanel.state_ !== "stop"
                onAddPaths: {
                    tabPage.addDocs(paths)
                }
            }
        }
        // 面板B：文字输出 & 设置
        itemB: Panel {
            anchors.fill: parent

            // 配置项控制板
            TabPanel {
                id: tabPanel
                anchors.fill: parent
                anchors.margins: size_.spacing
                isMenuTop: doubleLayout.isRow // 左右布局时，菜单在顶部；上下布局时菜单在底部
                menuHeight: size_.line * 2

                // 结果面板
                ResultsTableView {
                    id: resultsTableView
                    anchors.fill: parent
                    visible: false
                }

                tabsModel: [
                    {
                        "key": "configs",
                        "title": qsTr("设置"),
                        "component": configsComp.panelComponent,
                    },
                    {
                        "key": "ocrResult",
                        "title": qsTr("记录"),
                        "component": resultsTableView,
                    },
                ]
            }
        }
    }

    // 鼠标拖入文档
    DropArea_ {
        id: "addDocsDropArea"
        anchors.fill: parent
        callback: tabPage.addDocs
    }

    // 预览面板
    PreviewDoc {
        id: previewDoc
        anchors.fill: parent
        configsComp: tabPage.configsComp
        updateInfo: (path, info) => {
            let infoA = filesTableView.get(path)
            Object.assign(infoA, info)
            filesTableView.set(path, infoA)
        }
    }
}