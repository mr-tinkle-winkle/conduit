/*
 * Headphone Level -- Conduit's take on iOS's Control Center hearing tile, for Plasma 6.
 *
 * The numbers come from conduit-hearing (a systemd user service): it measures what reaches
 * your headphones and serves the live state on http://127.0.0.1:47823/status, which this polls
 * ten times a second while open (four in the panel) -- no process started per read -- and the
 * meter alone from /level 60 times a second while you can see it moving.  If that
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
    // the meter: /level's per-chunk reading while it's flowing, else the status's own
    property var liveLevel: null
    property bool liveFresh: false
    readonly property var level: liveFresh ? liveLevel : st.level
    readonly property bool playing: running && level !== null && level !== undefined
    readonly property real limit: st.limit || 80
    readonly property bool loud: playing && level > limit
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
    toolTipSubText: playing ? i18n("%1 dB · %2", Math.round(level), statusText) : statusText

    compactRepresentation: CompactRepresentation {}
    fullRepresentation: FullRepresentation {}

    // -- reading conduit-hearing's state
    readonly property string statusCmd:
        'cat "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/conduit-hearing.json" 2>/dev/null || echo \'{"running":false}\''

    readonly property string statusUrl: "http://127.0.0.1:47823/status"
    property bool liveFeed: true          // false: the service isn't serving, read the file
    property bool inFlight: false

    // -- what you just changed stays on screen until the service reports it back (or 4 s pass):
    // a status that left before your change arrived can't snap a control back any more
    property var pending: ({})
    readonly property string widgetVersion: Plasmoid.metaData ? Plasmoid.metaData.version : ""

    function pathFor(args) {
        switch (args[0]) {
        case "limiter": return ["limiter.enabled", args[1] === "on"]
        case "limiter-db": return ["limiter.db", Number(args[1])]
        case "limiter-style": return ["limiter.style", args[1]]
        case "limiter-ratio": return ["limiter.ratio", Number(args[1])]
        case "kind": return ["dev:" + args[1] + ":kind", args[2]]
        case "calibration": return ["dev:" + args[1] + ":calibration", Number(args[2])]
        }
        return null
    }
    function readPath(v, path) {
        if (path.startsWith("dev:")) {
            const parts = path.split(":"), name = parts.slice(1, -1).join(":"), field = parts[parts.length - 1]
            const d = (v.devices || []).find(x => x.name === name)
            return d ? d[field] : undefined
        }
        const [a, b] = path.split(".")
        return v[a] ? v[a][b] : undefined
    }
    function writePath(v, path, value) {
        if (path.startsWith("dev:")) {
            const parts = path.split(":"), name = parts.slice(1, -1).join(":"), field = parts[parts.length - 1]
            v.devices = (v.devices || []).map(d => {
                if (d.name !== name) return d
                const n = Object.assign({}, d)
                n[field] = value
                if (field === "kind")
                    n.counted = (value === "auto" ? d.auto : value) === "headphones"
                return n
            })
            return
        }
        const [a, b] = path.split(".")
        v[a] = Object.assign({}, v[a] || {})
        v[a][b] = value
    }
    function overlay(v) {
        const now = Date.now(), keep = {}
        for (const path in root.pending) {
            const p = root.pending[path]
            if (now > p.until) continue                         // gave up waiting: trust the service
            const cur = readPath(v, path)
            if (cur === p.value || (typeof cur === "number" && Math.abs(cur - p.value) < 1e-6))
                continue                                        // confirmed
            writePath(v, path, p.value)
            keep[path] = p
        }
        root.pending = keep
        return v
    }

    function accept(text) {
        try {
            const v = root.overlay(JSON.parse(text))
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

    // -- the meter at 60 fps: only while you can see it move (popup open, or sound playing for
    // the panel pill).  Asking is what keeps the service measuring per chunk.
    property bool levelInFlight: false
    property bool levelFeed: true         // false: an older service without /level
    function pollLevel() {
        if (root.levelInFlight)
            return
        root.levelInFlight = true
        const xhr = new XMLHttpRequest()
        xhr.timeout = 200
        xhr.onreadystatechange = function () {
            if (xhr.readyState !== XMLHttpRequest.DONE)
                return
            root.levelInFlight = false
            if (xhr.status === 200) {
                try {
                    const v = JSON.parse(xhr.responseText)
                    if (v.live) {
                        root.liveLevel = (v.level === undefined) ? null : v.level
                        root.liveFresh = true
                        liveStale.restart()
                    }
                } catch (e) {}
            } else if (xhr.status === 404) {
                root.levelFeed = false
            }
        }
        xhr.open("GET", root.statusUrl.replace("/status", "/level"))
        xhr.send()
    }
    Timer { id: liveStale; interval: 500; onTriggered: root.liveFresh = false }
    Timer {
        interval: 16
        running: root.liveFeed && root.levelFeed && root.running && (root.expanded || root.playing)
        repeat: true
        onTriggered: root.pollLevel()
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
    function set(args) {
        args = args.map(String)
        const pv = pathFor(args)
        if (pv) {                                     // show it now, keep it shown until confirmed
            const p = Object.assign({}, root.pending)
            p[pv[0]] = { value: pv[1], until: Date.now() + 4000 }
            root.pending = p
            // shown now -- but only the service's own reports can confirm it (accept())
            const v = JSON.parse(JSON.stringify(root.st))
            root.writePath(v, pv[0], pv[1])
            root.st = v
            if (pv[0].startsWith("dev:")) {
                root.devices = (v.devices || []).map(d => Object.assign({}, d, { level: null }))
                root.devicesKey = JSON.stringify(root.devices)
            }
        }
        // straight to the service (applied and republished within a tick); the command if it's
        // not reachable
        const xhr = new XMLHttpRequest()
        xhr.timeout = 1500
        xhr.onreadystatechange = function () {
            if (xhr.readyState !== XMLHttpRequest.DONE)
                return
            if (xhr.status === 200) {
                root.poll()
            } else if (xhr.status === 400) {          // it said no: don't pretend it worked
                if (pv) {
                    const p = Object.assign({}, root.pending)
                    delete p[pv[0]]
                    root.pending = p
                }
                root.poll()
            } else {
                setter.connectSource("conduit-hearing set " + args.map(quote).join(" "))
            }
        }
        xhr.open("POST", root.statusUrl.replace("/status", "/set"))
        xhr.setRequestHeader("Content-Type", "application/json")
        xhr.send(JSON.stringify({ args: args }))
    }
}
