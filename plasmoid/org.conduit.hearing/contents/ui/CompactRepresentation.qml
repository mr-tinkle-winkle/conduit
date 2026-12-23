/* The panel / system tray icon: headphones with a live level pill beside them. */
import QtQuick
import QtQuick.Layouts
import org.kde.kirigami as Kirigami

MouseArea {
    id: compact
    hoverEnabled: true
    onClicked: root.expanded = !root.expanded

    readonly property bool vertical: height > width * 1.5
    Layout.minimumWidth: vertical ? -1 : row.implicitWidth
    Layout.preferredWidth: vertical ? -1 : row.implicitWidth

    Row {
        id: row
        anchors.centerIn: parent
        height: parent.height
        spacing: Math.max(2, Math.round(height * 0.08))

        Kirigami.Icon {
            source: "audio-headphones"
            width: Math.round(row.height * 0.8)
            height: width
            anchors.verticalCenter: parent.verticalCenter
            active: compact.containsMouse
        }

        LevelPill {
            anchors.verticalCenter: parent.verticalCenter
            height: Math.round(row.height * 0.72)
            width: Math.max(4, Math.round(height * 0.26))
            value: root.frac(root.level)
            glide: root.liveFresh ? 50 : 110
            fill: root.levelColor
        }
    }
}
