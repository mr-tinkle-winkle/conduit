/* The popup: live level, the last 7 days, Reduce Loud Audio (Conduit's limiter), devices. */
import QtQuick
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.plasma.components as PC3

Item {
    id: full
    readonly property var st: root.st
    readonly property real gu: Kirigami.Units.gridUnit
    Layout.minimumWidth: gu * 20
    Layout.preferredWidth: gu * 22
    Layout.minimumHeight: col.implicitHeight + gu
    Layout.preferredHeight: col.implicitHeight + gu

    function hm(s) {
        if (!s) return i18n("0 m")
        const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60)
        return h > 0 ? i18n("%1 h %2 m", h, m) : i18n("%1 m", Math.max(m, s > 0 ? 1 : 0))
    }
    function currentDevice() {
        const ds = st.devices || []
        for (let i = 0; i < ds.length; i++)
            if (ds[i].description === st.device) return ds[i]
        return null
    }

    ColumnLayout {
        id: col
        anchors { left: parent.left; right: parent.right; top: parent.top; margins: gu * 0.5 }
        spacing: gu * 0.6

        // -- header
        RowLayout {
            Layout.fillWidth: true
            Kirigami.Heading { text: i18n("Headphone Level"); level: 2; Layout.fillWidth: true }
            PC3.Label {
                text: st.device || ""
                visible: text !== ""
                opacity: 0.7
                elide: Text.ElideRight
                Layout.maximumWidth: gu * 9
            }
        }

        // -- not running
        ColumnLayout {
            visible: !root.running
            Layout.fillWidth: true
            spacing: gu * 0.3
            Kirigami.Icon { source: "audio-headphones"; Layout.preferredWidth: gu * 3; Layout.preferredHeight: gu * 3; Layout.alignment: Qt.AlignHCenter; opacity: 0.5 }
            PC3.Label {
                text: i18n("conduit-hearing isn't running")
                font.bold: true
                Layout.alignment: Qt.AlignHCenter
            }
            PC3.Label {
                text: i18n("It's the service that measures your headphones. Turn on services.conduit.hearing.enable and rebuild, or run: systemctl --user start conduit-hearing")
                wrapMode: Text.WordWrap
                horizontalAlignment: Text.AlignHCenter
                opacity: 0.7
                Layout.fillWidth: true
            }
        }

        // -- the live level
        RowLayout {
            visible: root.running
            Layout.fillWidth: true
            spacing: gu
            LevelPill {
                Layout.preferredWidth: gu * 3.4
                Layout.preferredHeight: gu * 10
                value: root.frac(st.level)
                fill: root.levelColor
                mark: root.frac(root.limit)
            }
            ColumnLayout {
                Layout.fillWidth: true
                Layout.alignment: Qt.AlignVCenter
                spacing: gu * 0.2
                RowLayout {
                    spacing: gu * 0.2
                    PC3.Label {
                        text: root.playing ? Math.round(st.level) : "--"
                        font.pixelSize: gu * 3.4
                        font.weight: Font.DemiBold
                        font.features: { "tnum": 1 }
                    }
                    PC3.Label {
                        text: i18n("dB")
                        font.pixelSize: gu * 1.4
                        opacity: 0.7
                        Layout.alignment: Qt.AlignBaseline
                    }
                }
                RowLayout {
                    spacing: gu * 0.35
                    Rectangle {
                        width: gu * 0.7; height: width; radius: width / 2
                        color: root.levelColor
                        Behavior on color { ColorAnimation { duration: 250 } }
                    }
                    PC3.Label { text: root.statusText; font.bold: true; font.pixelSize: gu * 1.15 }
                }
                PC3.Label {
                    text: root.loud ? i18n("Above %1 dB. Listening this loud for a long time can damage your hearing.", Math.round(root.limit))
                                    : i18n("Estimated from the volume and this device's calibration (%1 dB).",
                                           full.currentDevice() ? full.currentDevice().calibration : 100)
                    wrapMode: Text.WordWrap
                    opacity: 0.7
                    font.pixelSize: gu * 0.8
                    Layout.fillWidth: true
                }
            }
        }

        Rectangle { visible: root.running; Layout.fillWidth: true; height: 1; color: Kirigami.Theme.textColor; opacity: 0.15 }

        // -- the last 7 days
        ColumnLayout {
            visible: root.running && st.week !== undefined
            Layout.fillWidth: true
            spacing: gu * 0.35
            RowLayout {
                Layout.fillWidth: true
                Kirigami.Heading { text: i18n("Last 7 Days"); level: 4; Layout.fillWidth: true }
                PC3.Label {
                    text: st.week && st.week.avg != null ? i18n("%1 dB average", Math.round(st.week.avg)) : i18n("No listening yet")
                    opacity: 0.8
                }
            }
            // the share of the weekly allowance (80 dB for 40 h)
            Rectangle {
                Layout.fillWidth: true
                height: gu * 0.55
                radius: height / 2
                color: Qt.rgba(Kirigami.Theme.textColor.r, Kirigami.Theme.textColor.g, Kirigami.Theme.textColor.b, 0.16)
                Rectangle {
                    width: parent.width * Math.min(1, (st.week ? st.week.dose : 0) / 100)
                    height: parent.height
                    radius: parent.radius
                    color: st.week && st.week.dose >= 100 ? root.loudColor : root.okColor
                }
            }
            RowLayout {
                Layout.fillWidth: true
                PC3.Label {
                    text: st.week ? i18n("%1% of the weekly limit", Math.round(st.week.dose)) : ""
                    font.pixelSize: gu * 0.8
                    opacity: 0.7
                    Layout.fillWidth: true
                }
                PC3.Label {
                    text: st.week ? i18n("%1 listening", full.hm(st.week.seconds)) : ""
                    font.pixelSize: gu * 0.8
                    opacity: 0.7
                }
            }
            // a bar a day: height = that day's average, yellow above the Loud threshold
            Row {
                Layout.fillWidth: true
                Layout.preferredHeight: gu * 4.6
                spacing: gu * 0.4
                Repeater {
                    model: root.days
                    delegate: Column {
                        required property var modelData
                        required property int index
                        width: (parent.width - parent.spacing * 6) / 7
                        spacing: gu * 0.15
                        Item {
                            width: parent.width
                            height: gu * 3.4
                            Rectangle {
                                anchors.bottom: parent.bottom
                                anchors.horizontalCenter: parent.horizontalCenter
                                width: Math.min(parent.width, gu * 1.2)
                                height: modelData.avg == null ? width * 0.4 : Math.max(width * 0.4, parent.height * Math.max(0, Math.min(1, (modelData.avg - 55) / 45)))
                                radius: width / 3
                                color: modelData.avg == null ? Qt.rgba(Kirigami.Theme.textColor.r, Kirigami.Theme.textColor.g, Kirigami.Theme.textColor.b, 0.16)
                                     : modelData.avg > root.limit ? root.loudColor : root.okColor
                            }
                        }
                        PC3.Label {
                            text: modelData.label
                            width: parent.width
                            horizontalAlignment: Text.AlignHCenter
                            font.pixelSize: gu * 0.75
                            font.bold: index === 6
                            opacity: index === 6 ? 1 : 0.6
                        }
                    }
                }
            }
        }

        Rectangle { visible: root.running; Layout.fillWidth: true; height: 1; color: Kirigami.Theme.textColor; opacity: 0.15 }

        // -- Reduce Loud Audio: Conduit's limiter on the Virtual Speaker
        ColumnLayout {
            id: limBox
            visible: root.running
            Layout.fillWidth: true
            spacing: gu * 0.2
            readonly property var lim: st.limiter || { enabled: false, db: 85 }
            RowLayout {
                Layout.fillWidth: true
                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 0
                    PC3.Label { text: i18n("Reduce Loud Audio"); font.bold: true }
                    PC3.Label {
                        text: i18n("Loud sounds are held down so nothing plays above this level")
                        font.pixelSize: gu * 0.75
                        opacity: 0.7
                        wrapMode: Text.WordWrap
                        Layout.fillWidth: true
                    }
                }
                PC3.Switch {
                    id: limSwitch
                    onToggled: { root.set(["limiter", checked ? "on" : "off"]); swHold.restart() }
                }
                Binding {
                    target: limSwitch; property: "checked"; value: limBox.lim.enabled
                    when: !swHold.running
                    restoreMode: Binding.RestoreNone
                }
                Timer { id: swHold; interval: 1500 }
            }
            RowLayout {
                visible: limSwitch.checked
                Layout.fillWidth: true
                PC3.Slider {
                    id: limSlider
                    objectName: "limSlider"
                    Layout.fillWidth: true
                    from: 60; to: 110; stepSize: 1
                    onMoved: limCommit.restart()
                    onPressedChanged: if (!pressed) { limCommit.stop(); root.set(["limiter-db", Math.round(value)]); limHold.restart() }
                }
                // follow the saved level, but never while you're dragging (the status refreshes
                // every half second and would yank the handle back) or just after you let go
                Binding {
                    target: limSlider; property: "value"; value: limBox.lim.db
                    when: !limSlider.pressed && !limCommit.running && !limHold.running
                    restoreMode: Binding.RestoreNone
                }
                Timer { id: limHold; interval: 1500 }
                PC3.Label {
                    text: i18n("%1 dB", Math.round(limSlider.value))
                    font.features: { "tnum": 1 }
                    Layout.preferredWidth: gu * 3
                    horizontalAlignment: Text.AlignRight
                }
                Timer { id: limCommit; interval: 150; onTriggered: { root.set(["limiter-db", Math.round(limSlider.value)]); limHold.restart() } }
            }
            // elastic: squeezed above the level instead of cut off (louder stays louder, much less so)
            RowLayout {
                visible: limSwitch.checked
                Layout.fillWidth: true
                PC3.CheckBox {
                    id: elasticBox
                    text: i18n("Elastic")
                    onToggled: { root.set(["limiter-style", checked ? "elastic" : "hard"]); elHold.restart() }
                }
                Binding {
                    target: elasticBox; property: "checked"; value: limBox.lim.style === "elastic"
                    when: !elHold.running
                    restoreMode: Binding.RestoreNone
                }
                Timer { id: elHold; interval: 1500 }
                PC3.ComboBox {
                    id: ratioBox
                    visible: elasticBox.checked
                    readonly property var ratios: [1.5, 2, 3, 4]
                    model: [i18n("Gentle (1.5:1)"), i18n("Medium (2:1)"), i18n("Firm (3:1)"), i18n("Strong (4:1)")]
                    currentIndex: {
                        const r = limBox.lim.ratio || 2
                        let best = 0
                        for (let k = 1; k < ratios.length; k++)
                            if (Math.abs(ratios[k] - r) < Math.abs(ratios[best] - r)) best = k
                        return best
                    }
                    onActivated: (i) => root.set(["limiter-ratio", ratios[i]])
                }
                PC3.Label {
                    visible: elasticBox.checked
                    Layout.fillWidth: true
                    elide: Text.ElideRight
                    opacity: 0.7
                    font.pixelSize: gu * 0.75
                    text: {
                        const L = Math.round(limSlider.value), r = ratioBox.ratios[ratioBox.currentIndex]
                        const f = (x) => Math.round((L + (x - L) / r) * 10) / 10
                        return (L + 10) + "→" + f(L + 10) + " · " + (L + 20) + "→" + f(L + 20) + " dB"
                    }
                }
            }
        }

        Rectangle { visible: root.running; Layout.fillWidth: true; height: 1; color: Kirigami.Theme.textColor; opacity: 0.15 }

        // -- devices: what counts as headphones, and each one's calibration
        PC3.ToolButton {
            id: devToggle
            objectName: "devToggle"
            visible: root.running
            checkable: true
            text: i18n("Devices and Calibration")
            icon.name: checked ? "arrow-down" : "arrow-right"
            Layout.fillWidth: true
        }
        ColumnLayout {
            visible: root.running && devToggle.checked
            Layout.fillWidth: true
            spacing: gu * 0.3
            PC3.Label {
                text: i18n("Calibration: how loud the device plays a full-scale tone at 100% volume. Most headphones are 95–110 dB; check its \"max SPL\" or sensitivity spec.")
                wrapMode: Text.WordWrap
                font.pixelSize: gu * 0.75
                opacity: 0.7
                Layout.fillWidth: true
            }
            Repeater {
                model: root.devices
                delegate: RowLayout {
                    required property var modelData
                    Layout.fillWidth: true
                    PC3.Label {
                        text: modelData.description
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                        font.bold: modelData.counted
                        opacity: modelData.counted ? 1 : 0.7
                    }
                    PC3.ComboBox {
                        model: [i18n("Auto (%1)", modelData.auto === "headphones" ? i18n("headphones") : i18n("speakers")),
                                i18n("Headphones"), i18n("Speakers")]
                        currentIndex: modelData.kind === "headphones" ? 1 : modelData.kind === "speakers" ? 2 : 0
                        onActivated: (i) => root.set(["kind", modelData.name, ["auto", "headphones", "speakers"][i]])
                        Layout.preferredWidth: gu * 7.5
                    }
                    PC3.SpinBox {
                        id: calSpin
                        from: 60; to: 140
                        value: modelData.calibration
                        enabled: modelData.counted
                        editable: true
                        onValueModified: calCommit.restart()
                        Timer { id: calCommit; interval: 400; onTriggered: root.set(["calibration", modelData.name, calSpin.value]) }
                        Layout.preferredWidth: gu * 5
                    }
                }
            }
        }
    }
}
