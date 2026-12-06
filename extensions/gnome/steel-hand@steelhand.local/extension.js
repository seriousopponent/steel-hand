// Steel Hand bridge for GNOME Shell (ES modules: GNOME 45+).
//
// Exports ONE object on gnome-shell's own session-bus connection (bus name org.gnome.Shell,
// path /local/steelhand/Bridge, interface local.steelhand.Bridge1) with exactly four methods:
//   Version()      -> u   API version (1)
//   ListWindows()  -> s   JSON: [{id, title, app_id, focused, minimized, maximized, fullscreen}]
//   Activate(s id) -> b   focus (and un-minimise) the window whose Mutter id is `id` (digits only)
//   Pointer()      -> s   JSON: {x, y, exact, at, monitors: [[name, x, y, w, h], ...]} (stage = logical px)
// No eval, no input injection, no screenshots, no properties, no signals.  Window titles are
// returned as data.  Nothing is exported while the extension is disabled (lock screen included:
// the session-modes in metadata.json default to "user" only).
import Gio from 'gi://Gio';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const API = 1;
const PATH = '/local/steelhand/Bridge';
const IFACE = `<node>
  <interface name="local.steelhand.Bridge1">
    <method name="Version"><arg type="u" direction="out" name="api"/></method>
    <method name="ListWindows"><arg type="s" direction="out" name="json"/></method>
    <method name="Activate"><arg type="s" direction="in" name="id"/><arg type="b" direction="out" name="ok"/></method>
    <method name="Pointer"><arg type="s" direction="out" name="json"/></method>
  </interface>
</node>`;

const LISTED = new Set([Meta.WindowType.NORMAL, Meta.WindowType.DIALOG, Meta.WindowType.MODAL_DIALOG]);

function windows() {
    return global.get_window_actors()
        .map(a => a.meta_window)
        .filter(w => w && !w.is_override_redirect() && LISTED.has(w.get_window_type()) && !w.is_skip_taskbar());
}

function maximized(w) {
    if (typeof w.is_maximized === 'function')       // Mutter 49+
        return w.is_maximized();
    if (typeof w.get_maximized === 'function')      // Mutter <= 48
        return w.get_maximized() === Meta.MaximizeFlags.BOTH;
    return null;
}

function appId(w) {
    const app = Shell.WindowTracker.get_default().get_window_app(w);
    const id = app ? app.get_id() : null;
    if (id && !id.startsWith('window:'))
        return id.replace(/\.desktop$/, '');
    return w.get_sandboxed_app_id() || w.get_gtk_application_id() || w.get_wm_class() || '';
}

// Sub-pixel pointer position from Mutter's cursor tracker (global.get_pointer() truncates the same
// value to whole pixels; if the tracker cannot be asked, the centre of that pixel is reported, so the
// error stays below half a pixel per axis).
function pointerXY() {
    try {
        const tracker = global.backend && typeof global.backend.get_cursor_tracker === 'function'
            ? global.backend.get_cursor_tracker() : Meta.CursorTracker.get_for_display(global.display);
        const r = tracker.get_pointer();
        const coords = Array.isArray(r) ? r[0] : r;
        if (coords && Number.isFinite(coords.x) && Number.isFinite(coords.y))
            return [coords.x, coords.y, true];
    } catch (e) {
        if (!pointerXY.logged) {
            pointerXY.logged = true;
            console.warn(`steel-hand: sub-pixel pointer query unavailable: ${e}`);
        }
    }
    const [x, y] = global.get_pointer();
    return [x + 0.5, y + 0.5, false];
}

class Bridge {
    Version() {
        return API;
    }

    ListWindows() {
        const focus = global.display.focus_window;
        return JSON.stringify(windows().map(w => ({
            id: String(w.get_id()),
            title: w.get_title() || '',
            app_id: appId(w),
            focused: w === focus,
            minimized: !!w.minimized,
            maximized: maximized(w),
            fullscreen: w.is_fullscreen(),
        })));
    }

    Activate(id) {
        if (typeof id !== 'string' || !/^[0-9]{1,20}$/.test(id))
            return false;
        const w = windows().find(x => String(x.get_id()) === id);
        if (!w)
            return false;
        const overview = Main.overview.visible;
        Main.activateWindow(w);     // un-minimises and switches workspace when needed
        // The overview shown at login hides at once inside activateWindow() and then focuses the
        // topmost window, undoing the activation (seen on GNOME 47): activate once more.
        if (overview && global.display.focus_window !== w)
            Main.activateWindow(w);
        return true;
    }

    Pointer() {
        const [x, y, exact] = pointerXY();
        const d = global.display;
        const mons = [];
        for (let i = 0; i < d.get_n_monitors(); i++) {
            const g = d.get_monitor_geometry(i);
            mons.push(['', g.x, g.y, g.width, g.height]);
        }
        return JSON.stringify({x, y, exact, at: d.get_current_monitor(), monitors: mons});
    }
}

export default class SteelHandBridge extends Extension {
    enable() {
        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE, new Bridge());
        this._dbus.export(Gio.DBus.session, PATH);
    }

    disable() {
        this._dbus?.unexport();
        this._dbus = null;
    }
}
