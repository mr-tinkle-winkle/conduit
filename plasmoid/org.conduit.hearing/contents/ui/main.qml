/*
 * Headphone Level -- Conduit's take on iOS's Control Center hearing tile, for Plasma 6.
 *
 * The numbers come from conduit-hearing (a systemd user service): it measures what reaches
 * your headphones and serves the live state on http://127.0.0.1:47823/status, which this polls
 * ten times a second while open (four in the panel) -- no process started per read.  If that
 * isn't reachable (an older service) it falls back to reading the status file once a second.
 * Settings go back through `conduit-hearing set ...`.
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

    readonly property string statusUrl: "http://127.0.0.1:47823/status"
    property bool liveFeed: true          // false: the service isn't serving, read the file
    property bool inFlight: false

    function accept(text) {
        try {
            const v = JSON.parse(text)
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

    function poll() {
        if (!root.liveFeed) {
            reader.connectSource(root.statusCmd)
            return
        }
        if (root.inFlight)
            return
        root.inFlight = true
        const xhr = new XMLHttpRequest()
        xhr.timeout = 400
        xhr.onreadystatechange = function () {
            if (xhr.readyState !== XMLHttpRequest.DONE)
                return
            root.inFlight = false
            if (xhr.status === 200) {
                root.accept(xhr.responseText)
            } else {
                root.liveFeed = false             // try the live feed again in a while
                retryFeed.restart()
                reader.connectSource(root.statusCmd)
            }
        }
        xhr.open("GET", root.statusUrl)
        xhr.send()
    }
    Timer { id: retryFeed; interval: 10000; onTriggered: root.liveFeed = true }

    P5Support.DataSource {
        id: reader
        engine: "executable"
        connectedSources: []
        onNewData: (source, data) => {
            disconnectSource(source)
            if (source !== root.statusCmd)
                return
            try {
                root.accept(data["stdout"])
            } catch (e) {
                root.st = { running: false }
            }
        }
    }
    Timer {
        interval: !root.liveFeed ? 1000 : root.expanded ? 100 : 250
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.poll()
    }

    // -- changing settings
    P5Support.DataSource {
        id: setter
        engine: "executable"
        connectedSources: []
        onNewData: (source, data) => {
            disconnectSource(source)
            root.poll()
        }
    }
    function quote(s) { return "'" + String(s).replace(/'/g, "'\\''") + "'" }
    function set(args) { setter.connectSource("conduit-hearing set " + args.map(quote).join(" ")) }
}
