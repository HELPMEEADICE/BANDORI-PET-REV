"use strict";

const APP_ID = "io.github.bandoripet.BandoriPet";
const nativeMarker = /\[bandoripet-native:p(\d+):([0-9a-f]{32})\]/;
const qtMarker = /\[bandoripet:p(\d+):([0-9a-f]{32}):([0-9a-f]+):([a-z_]+)\]/;
const peers = new Map();
const timer = new QTimer();
timer.interval = 32;

function rect(g) {
    return [g.x, g.y, g.width, g.height];
}

function track(window) {
    if (peers.has(window) || String(window.resourceClass).toLowerCase() !== APP_ID.toLowerCase())
        return;
    const native = nativeMarker.exec(window.caption);
    const match = native || qtMarker.exec(window.caption);
    if (!match || Number(window.pid) !== Number(match[1]))
        return;
    const name = native ? "NativePet" : "PetWayland";
    const peer = {
        service: `io.github.bandoripet.${name}.p${match[1]}`,
        path: `/io/github/bandoripet/${name}1`,
        iface: `io.github.bandoripet.${name}1`,
        token: match[2], surface: match[3], native: Boolean(native), busy: false,
    };
    peers.set(window, peer);
    window.keepAbove = true;
    window.desktops = [];
    if (!timer.active)
        timer.start();
}

function sync() {
    for (const [window, peer] of peers) {
        if (peer.busy)
            continue;
        const p = workspace.cursorPos;
        const g = window.frameGeometry;
        const sample = [p.x, p.y, g.x, g.y];
        let data;
        let layout;
        if (peer.native) {
            const outputs = workspace.screens.map(s => ({
                name: s.name, geometry: rect(s.geometry),
                work: rect(workspace.clientArea(KWin.MaximizeArea, s, workspace.currentDesktop)),
            }));
            layout = JSON.stringify(outputs);
            data = JSON.stringify({sample, outputs: layout === peer.layout ? null : outputs});
        } else {
            data = JSON.stringify(sample);
        }
        peer.busy = true;
        const done = result => {
            peer.busy = false;
            if (!result || peers.get(window) !== peer)
                return;
            const state = JSON.parse(result);
            peer.layout = layout;
            if (state.position) {
                const frame = window.frameGeometry;
                window.frameGeometry = {x: state.position[0], y: state.position[1],
                    width: frame.width, height: frame.height};
            }
        };
        if (peer.native)
            callDBus(peer.service, peer.path, peer.iface, "Exchange", peer.token, data, done);
        else
            callDBus(peer.service, peer.path, peer.iface, "Exchange", peer.token, peer.surface, data, done);
    }
}

timer.timeout.connect(sync);
for (const window of workspace.stackingOrder)
    track(window);
workspace.windowAdded.connect(track);
workspace.windowRemoved.connect(window => {
    peers.delete(window);
    if (!peers.size)
        timer.stop();
});
