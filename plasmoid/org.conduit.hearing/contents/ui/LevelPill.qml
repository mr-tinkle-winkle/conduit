/* A rounded vertical meter that fills from the bottom (the shape of iOS's hearing meter). */
import QtQuick
import org.kde.kirigami as Kirigami

Rectangle {
    id: pill
    property real value: 0              // 0..1
    property color fill: "#34C759"
    property real mark: -1              // 0..1: a tick (the Loud threshold), -1 for none
    property int glide: 110             // ms to glide to a new value (short when updates come at 60 fps)
    radius: width / 2
    color: Qt.rgba(Kirigami.Theme.textColor.r, Kirigami.Theme.textColor.g, Kirigami.Theme.textColor.b, 0.16)
    clip: true

    Rectangle {
        anchors { left: parent.left; right: parent.right; bottom: parent.bottom }
        height: pill.value <= 0 ? 0 : Math.max(pill.width, pill.height * pill.value)
        radius: pill.radius
        color: pill.fill
        // glides between updates instead of stepping
        Behavior on height { SmoothedAnimation { velocity: -1; duration: pill.glide } }
        Behavior on color { ColorAnimation { duration: 250 } }
    }
    Rectangle {
        visible: pill.mark >= 0
        width: pill.width * 0.5
        height: Math.max(1, Math.round(pill.width * 0.05))
        anchors.horizontalCenter: parent.horizontalCenter
        y: pill.height * (1 - pill.mark) - height / 2
        radius: height / 2
        color: Kirigami.Theme.backgroundColor
        opacity: 0.7
    }
}
