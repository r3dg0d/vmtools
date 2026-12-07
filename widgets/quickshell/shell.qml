import QtQuick
import Quickshell
import Quickshell.Io

ShellRoot {
    id: root

    property string summary: "Checking VMs…"
    property string details: ""
    property bool unavailable: false
    property bool timedOut: false

    function refresh() {
        if (!inventory.running) {
            root.timedOut = false;
            deadline.restart();
            inventory.running = true;
        }
    }

    Process {
        id: inventory
        command: ["vmtools", "inventory", "--json"]
        running: false
        stdout: StdioCollector { id: output }

        onExited: (code, status) => {
            deadline.stop();
            try {
                if (root.timedOut || code !== 0 || status !== 0)
                    throw new Error("inventory failed");
                const data = JSON.parse(output.text);
                if (data.schema !== 1 || !Array.isArray(data.domains))
                    throw new Error("invalid inventory schema");
                const active = data.domains.filter(vm => vm.state === "running").length;
                root.summary = active + " running / " + data.domains.length + " defined";
                root.details = data.domains.map(vm => vm.name + ": " + vm.state).join("\n");
                root.unavailable = false;
            } catch (err) {
                root.showUnavailable();
            }
        }
    }

    function showUnavailable() {
        root.summary = "VM status unavailable";
        root.details = "Check vmtools inventory --json";
        root.unavailable = true;
    }

    Timer {
        id: deadline
        interval: 8000
        onTriggered: {
            root.timedOut = true;
            if (inventory.running)
                inventory.signal(9);
            root.showUnavailable();
        }
    }

    Timer {
        interval: 15000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.refresh()
    }

    PanelWindow {
        anchors { top: true; right: true }
        margins { top: 12; right: 12 }
        implicitWidth: 270
        implicitHeight: card.implicitHeight + 2
        exclusiveZone: 0
        color: "transparent"

        Rectangle {
            anchors.fill: parent
            radius: 13
            color: "#151928"
            border.color: "#393f58"

            Column {
                id: card
                width: parent.width
                padding: 12
                spacing: 4

                Text {
                    text: "VMTOOLS   /   LIBVIRT"
                    color: "#afbadc"
                    font.pixelSize: 11
                    font.letterSpacing: 1
                }

                Text {
                    text: root.summary
                    color: root.unavailable ? "#ffc29d" : "#a9ebd1"
                    font.pixelSize: 16
                    font.bold: true
                }

                Text {
                    width: card.width - 2 * card.padding
                    visible: text.length > 0
                    text: root.details
                    textFormat: Text.PlainText
                    color: "#e6ebfa"
                    wrapMode: Text.WrapAnywhere
                    maximumLineCount: 6
                    elide: Text.ElideRight
                    font.pixelSize: 12
                }
            }
        }
    }
}
