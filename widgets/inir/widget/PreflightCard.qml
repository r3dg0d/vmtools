import QtQuick
import QtQuick.Controls
import Quickshell
import Quickshell.Io

Button {
    id: card

    property string iiSlot: ""
    property string irisSlot: ""
    property var targetScreen

    readonly property string templatePath: Quickshell.env("VMTOOLS_PREFLIGHT_TEMPLATE") || ""
    readonly property bool configured: templatePath.startsWith("/") && !/[\x00-\x1f\x7f]/.test(templatePath)
    property bool checking: false
    property string summary: configured ? qsTr("Check local template")
                                        : templatePath ? qsTr("Invalid template path") : qsTr("No template selected")
    property string detail: configured ? qsTr("Read-only. No VM will be started.")
                                       : qsTr("Set VMTOOLS_PREFLIGHT_TEMPLATE to an absolute local path.")
    property bool attention: false

    function resetResult(message, explanation) {
        checking = false;
        summary = message;
        detail = explanation;
        attention = true;
    }

    function finish(code, status) {
        if (!checking)
            return;
        deadline.stop();
        try {
            if (code !== 0 || status !== 0 || reply.text.length > 49152)
                throw new Error("failed");
            const result = JSON.parse(reply.text);
            const t = result.template;
            if (result.schema !== 1 || result.dry_run !== true || !t
                    || !["linux", "windows"].includes(t.guest)
                    || ![[t.cpus, 256], [t.ram_gib, 1024], [t.disk_gib, 16384]].every(
                        pair => Number.isSafeInteger(pair[0]) && pair[0] > 0 && pair[0] <= pair[1])
                    || !Array.isArray(result.warnings) || result.warnings.length > 16)
                throw new Error("invalid report");
            checking = false;
            attention = result.warnings.length > 0;
            summary = attention ? qsTr("Preflight has warnings") : qsTr("Preflight passed");
            detail = qsTr("%1 · %2 vCPU · %3 GiB RAM · %4 GiB disk")
                .arg(t.guest.toUpperCase()).arg(t.cpus).arg(t.ram_gib).arg(t.disk_gib);
            if (attention)
                detail += qsTr(" · %1 warning(s)").arg(result.warnings.length);
        } catch (error) {
            resetResult(qsTr("Preflight unavailable"), qsTr("Check the template or run vmtools plan for details."));
        }
    }

    objectName: "vmtoolsPreflightCheck"
    implicitWidth: 270
    implicitHeight: 54
    leftPadding: 12
    rightPadding: 12
    focusPolicy: Qt.StrongFocus
    hoverEnabled: true
    text: qsTr("Check template")
    Accessible.name: text
    Accessible.description: summary + ". " + detail
    ToolTip.visible: hovered || visualFocus
    ToolTip.delay: 650
    ToolTip.text: detail

    onClicked: {
        if (!configured || checking || runner.running)
            return;
        attention = false;
        checking = true;
        summary = qsTr("Checking template…");
        detail = qsTr("Read-only. No VM will be started.");
        deadline.restart();
        runner.running = true;
    }

    Process {
        id: runner
        command: ["vmtools", "plan", "--", card.templatePath]
        stdout: StdioCollector { id: reply }
        onExited: (code, status) => card.finish(code, status)
    }

    Timer {
        id: deadline
        interval: 8000
        onTriggered: {
            card.resetResult(qsTr("Check timed out or could not start"), qsTr("Confirm vmtools is on the shell PATH, then retry."));
            if (runner.running)
                runner.signal(9);
        }
    }

    background: Rectangle {
        radius: 13
        color: Qt.alpha(card.palette.button, card.down ? 1 : 0.83)
        border.width: card.visualFocus ? 2 : 1
        border.color: Qt.alpha(card.palette.highlight, card.visualFocus ? 1 : card.hovered ? 0.65 : 0.29)
    }

    contentItem: Column {
        spacing: 3
        Text {
            width: parent.width
            text: qsTr("VMTOOLS  /  ") + card.summary
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: card.attention ? card.palette.highlight : card.palette.buttonText
            font.bold: true
        }
        Text {
            width: parent.width
            text: card.detail
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: card.palette.buttonText
            opacity: 0.84
        }
    }
}
