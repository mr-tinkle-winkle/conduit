/*
 * Headphone Level -- Conduit's take on iOS's Control Center hearing tile, for Plasma 6.
 *
 * The numbers come from conduit-hearing (a systemd user service): it measures what reaches
 * your headphones and writes $XDG_RUNTIME_DIR/conduit-hearing.json, which this reads every
 * half second while open (every second in the panel).  Settings go back through
 * `conduit-hearing set ...`.
 */
import QtQuick
import QtQuick.Layouts
import org.kde.plasma.plasmoid
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.plasma5support as P5Support
import org.kde.kirigami as Kirigami

PlasmoidItem {
    id: root

    property var st: ({ running: false })
    // the device rows and day bars are rebuilt only when they really change -- not on every
    // half-second refresh (that closed open dropdowns and lost a half-typed calibration)
    property var devices: []
    property var days: []
    property string devicesKey: ""
    property string daysKey: ""
    readonly property bool running: st.running === true
    readonly property bool playing: running && st.level !== null && st.level !== undefined
    readonly property real limit: st.limit || 80
    readonly property bool loud: playing && st.level > limit
    readonly property color okColor: "#34C759"
    readonly property color loudColor: "#FFD60A"
    readonly property color levelColor: !playing ? Kirigami.Theme.disabledTextColor : (loud ? loudColor : okColor)
    readonly property string statusText: !running ? i18n("Not running")
                                         : !playing ? (st.headphones ? i18n("Not playing") : i18n("No headphones"))
                                         : loud ? i18n("Loud") : i18n("OK")
    // level -> 0..1 for the meters (40 dB at the bottom, 110 at the top, like iOS's scale)
    function frac(db) { return db === null || db === undefined ? 0 : Math.max(0, Math.min(1, (db - 40) / 70)) }

    Plasmoid.icon: "audio-headphones"
    Plasmoid.status: (running && (st.headphones || playing)) ? PlasmaCore.Types.ActiveStatus : PlasmaCore.Types.PassiveStatus
    toolTipMainText: i18n("Headphone Level")
    toolTipSubText: playing ? i18n("%1 dB · %2", Math.round(st.level), statusText) : statusText

    compactRepresentation: CompactRepresentation {}
    fullRepresentation: FullRepresentation {}

    // -- reading conduit-hearing's state
    readonly property string statusCmd:
        'cat "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/conduit-hearing.json" 2>/dev/null || echo \'{"running":false}\''

    P5Support.DataSource {
        id: reader
        engine: "executable"
        connectedSources: []
        onNewData: (source, data) => {
            disconnectSource(source)
            if (source !== root.statusCmd)
                return
            try {
                const v = JSON.parse(data["stdout"])
                // a status older than 15 s: the service stopped without cleaning up
                if (v.running && v.t && Date.now() / 1000 - v.t > 15)
                    v.running = false
                root.st = v
                const devs = (v.devices || []).map(d => Object.assign({}, d, { level: null }))
                const dk = JSON.stringify(devs)
                if (dk !== root.devicesKey) { root.devicesKey = dk; root.devices = devs }
                const yk = JSON.stringify(v.days || [])
                if (yk !== root.daysKey) { root.daysKey = yk; root.days = v.days || [] }
            } catch (e) {
                root.st = { running: false }
            }
        }
    }
    Timer {
        interval: root.expanded ? 500 : 1000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: reader.connectSource(root.statusCmd)
    }

    // -- changing settings
    P5Support.DataSource {
        id: setter
        engine: "executable"
        connectedSources: []
        onNewData: (source, data) => {
            disconnectSource(source)
            reader.connectSource(root.statusCmd)
        }
    }
    function quote(s) { return "'" + String(s).replace(/'/g, "'\\''") + "'" }
    function set(args) { setter.connectSource("conduit-hearing set " + args.map(quote).join(" ")) }
}
