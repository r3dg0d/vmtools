import QtQuick
import QtQuick.Controls
import Quickshell
import Quickshell.Io

ShellRoot {
    id: root

    readonly property string templatePath: Quickshell.env("VMTOOLS_PREFLIGHT_TEMPLATE") || ""
    readonly property string fingerprintPath: Quickshell.env("VMTOOLS_PREFLIGHT_FINGERPRINT") || ""
    readonly property bool configured: templatePath.startsWith("/")
                                       && (fingerprintPath === "" || fingerprintPath.startsWith("/"))

    property string summary: templatePath ? (configured ? "Template selected" : "Invalid preflight path")
                                          : "No template selected"
    property string resources: ""
    property string details: "Use absolute local paths for the template and optional fingerprint."
    property string tone: "#afbadc"
    property string phase: ""
    readonly property bool busy: phase !== ""

    function refresh() {
        if (!configured || busy || plan.running || verify.running)
            return;
        root.resources = "";
        root.summary = "Validating template…";
        root.details = "No VM will be started or changed.";
        root.tone = "#afbadc";
        root.phase = "plan";
        deadline.interval = 8000;
        deadline.restart();
        plan.running = true;
    }

    function fail(message) {
        root.phase = "";
        root.summary = "Check unavailable";
        root.details = message;
        root.tone = "#ffc29d";
    }

    function finishPlan(code, exitStatus) {
        if (root.phase !== "plan")
            return;
        deadline.stop();
        try {
            if (code !== 0 || exitStatus !== 0)
                throw new Error("plan execution failed");
            const result = JSON.parse(planOutput.text);
            const template = result.template;
            if (result.schema !== 1 || result.dry_run !== true || !template
                    || !["linux", "windows"].includes(template.guest)
                    || ![template.cpus, template.ram_gib, template.disk_gib].every(
                        value => Number.isSafeInteger(value) && value > 0)
                    || !Array.isArray(result.warnings))
                throw new Error("invalid preflight report");

            root.resources = template.guest.toUpperCase() + " · " + template.cpus
                             + " vCPU · " + template.ram_gib + " GiB RAM · "
                             + template.disk_gib + " GiB disk";
            const warnings = result.warnings.length;
            root.details = warnings ? warnings + " resource warning(s); see vmtools plan."
                                    : "Local template and storage checks passed.";
            root.tone = warnings ? "#ffc29d" : "#a9ebd1";
            if (!root.fingerprintPath) {
                root.summary = warnings ? "Template has warnings" : "Template preflight passed";
                root.phase = "";
                return;
            }

            root.phase = "verify";
            root.summary = "Comparing fingerprint…";
            deadline.interval = 45000;
            deadline.restart();
            verify.running = true;
        } catch (err) {
            root.fail("Run vmtools plan in a terminal for details.");
        }
    }

    function finishVerify(code, exitStatus) {
        if (root.phase !== "verify")
            return;
        deadline.stop();
        try {
            if ((code !== 0 && code !== 10) || exitStatus !== 0)
                throw new Error("verification execution failed");
            const result = JSON.parse(verifyOutput.text);
            if (result.schema !== 1 || result.matches !== (code === 0)
                    || typeof result.media_changed !== "boolean" || !Array.isArray(result.settings_changed)
                    || result.matches !== (!result.media_changed && result.settings_changed.length === 0))
                throw new Error("invalid verification report");

            root.phase = "";
            if (result.matches) {
                root.summary = "Fingerprint matches";
                root.details += "\nLocal bytes only; unsigned record.";
            } else {
                root.summary = "Fingerprint differs";
                root.tone = "#ffc29d";
                if (result.settings_changed.length)
                    root.details += "\nTemplate settings changed.";
                if (result.media_changed)
                    root.details += "\nISO bytes changed.";
            }
        } catch (err) {
            root.fail("Run vmtools verify-template in a terminal for details.");
        }
    }

    Component.onCompleted: {
        if (configured)
            refresh();
    }

    Process {
        id: plan
        command: ["vmtools", "plan", "--", root.templatePath]
        stdout: StdioCollector { id: planOutput }
        onExited: (code, status) => root.finishPlan(code, status)
    }

    Process {
        id: verify
        command: ["vmtools", "verify-template", "--", root.templatePath, root.fingerprintPath]
        stdout: StdioCollector { id: verifyOutput }
        onExited: (code, status) => root.finishVerify(code, status)
    }

    Timer {
        id: deadline
        onTriggered: {
            const hashing = root.phase === "verify";
            root.fail(hashing ? "ISO comparison timed out; run vmtools verify-template for large images."
                              : "Preflight timed out or could not start.");
            if (plan.running)
                plan.signal(9);
            if (verify.running)
                verify.signal(9);
        }
    }

    PanelWindow {
        anchors { top: true; right: true }
        margins { top: 12; right: 12 }
        implicitWidth: 365
        implicitHeight: card.implicitHeight + 2
        exclusiveZone: 0
        color: "transparent"

        Rectangle {
            anchors.fill: parent
            color: "#151928"
            border.color: "#393f58"
            radius: 13

            Column {
                id: card
                width: parent.width
                padding: 13
                spacing: 6

                Text {
                    text: "VMTOOLS   /   LOCAL PREFLIGHT"
                    color: "#afbadc"
                    font.pixelSize: 11
                    font.letterSpacing: 1
                }

                Text {
                    text: root.summary
                    color: root.tone
                    font.pixelSize: 17
                    font.bold: true
                }

                Text {
                    width: card.width - 2 * card.padding
                    visible: text.length > 0
                    text: root.resources
                    textFormat: Text.PlainText
                    color: "#e6ebfa"
                    wrapMode: Text.Wrap
                }

                Text {
                    width: card.width - 2 * card.padding
                    text: root.details
                    textFormat: Text.PlainText
                    color: "#e6ebfa"
                    wrapMode: Text.Wrap
                }

                Button {
                    text: root.busy ? "Checking…" : "Recheck"
                    enabled: root.configured && !root.busy && !plan.running && !verify.running
                    onClicked: root.refresh()
                }
            }
        }
    }
}
