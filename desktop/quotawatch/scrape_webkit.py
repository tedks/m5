"""WebKitGTK fetcher for the Linux scraper. UNEXERCISED against the real sites.

Nothing in this module has been run against claude.ai or chatgpt.com, and no
window has ever been opened by it: it was written on a host with no display and
under a rule of no live provider calls. Its tests check only that the gi names
it uses exist in the installed typelibs. Every decision it makes (URLs, the
capture pattern, the hook script, login detection, timeouts) is a pure function
in scrape.py with its own tests; this file only wires those to WebKit signals.

Behaviour:
  login(service)  opens a visible window on the service's usage page with a
                  persistent profile under $XDG_DATA_HOME/quotawatch/webkit/<service>
                  (0700). The owner signs in, then closes the window.
  fetch(service)  loads the same page with the same profile in an off-screen
                  view, with scrape.hook_script installed at document start for
                  the service's origin only, and returns the page's own usage
                  response (decoded JSON) and the time it arrived. It never makes
                  a request of its own and never reads a cookie.

gi is imported on first use, not at import time: WebKit2 4.1 (GTK 3) is tried
first, then WebKit 6.0 (GTK 4). Under GTK 4 there is no off-screen window, so
fetch uses an unpresented window; whether WebKit renders the page there (and so
whether the page requests its usage at all) is unknown. A display is needed
either way (DISPLAY or WAYLAND_DISPLAY); there is no headless mode.
"""
import os
import time

from . import scrape
from .scrape import FETCH_FAILED, ScrapeError

_gi = None  # (api, Gtk, GLib, WebKit) once loaded


def _load():
    global _gi
    if _gi is not None:
        return _gi
    try:
        import gi
    except ImportError:
        raise ScrapeError(FETCH_FAILED, "PyGObject (gi) is not installed")
    repo = gi.Repository.get_default()
    for api, ns, ver, gtk in (("4.1", "WebKit2", "4.1", "3.0"), ("6.0", "WebKit", "6.0", "4.0")):
        # Check before requiring: a require cannot be undone, and Gtk 3 locked
        # in for a missing WebKit2 would block the GTK 4 fallback.
        if ver not in repo.enumerate_versions(ns) or gtk not in repo.enumerate_versions("Gtk"):
            continue
        try:
            gi.require_version("Gtk", gtk)
            gi.require_version(ns, ver)
        except ValueError:
            continue
        from gi.repository import GLib, Gtk
        WebKit = getattr(__import__("gi.repository", fromlist=[ns]), ns)
        _gi = (api, Gtk, GLib, WebKit)
        return _gi
    raise ScrapeError(FETCH_FAILED, "neither WebKit2 4.1 nor WebKit 6.0 is installed for gi")


class WebKitFetcher(scrape.Fetcher):
    WIDTH, HEIGHT = 1280, 900
    TICK_MS = 250

    def __init__(self, env=None):
        self.env = os.environ if env is None else env

    # ------------------------------------------------------------ setup

    def _view(self, service, capture):
        if not scrape.has_display(self.env):
            raise ScrapeError(FETCH_FAILED, "no display (DISPLAY / WAYLAND_DISPLAY unset)")
        api, Gtk, GLib, WebKit = _load()
        if api == "6.0":
            Gtk.init()
        data = scrape.ensure_private_dir(scrape.profile_dir(service, self.env))
        cache = os.path.join(data, "cache")
        os.makedirs(cache, mode=0o700, exist_ok=True)
        cookies = os.path.join(data, "cookies.sqlite")
        ucm = WebKit.UserContentManager()
        if capture is not None:
            origin = scrape.SITES[service]["origin"]
            ucm.add_script(WebKit.UserScript.new(
                scrape.hook_script(service), WebKit.UserContentInjectedFrames.TOP_FRAME,
                WebKit.UserScriptInjectionTime.START, [origin + "/*"], None))
            if api == "4.1":
                ucm.register_script_message_handler(scrape.HANDLER)
                ucm.connect(f"script-message-received::{scrape.HANDLER}",
                            lambda _m, res: capture(res.get_js_value().to_string()))
            else:
                ucm.register_script_message_handler(scrape.HANDLER, None)
                ucm.connect(f"script-message-received::{scrape.HANDLER}",
                            lambda _m, value: capture(value.to_string()))
        if api == "4.1":
            mgr = WebKit.WebsiteDataManager(base_data_directory=data, base_cache_directory=cache)
            mgr.get_cookie_manager().set_persistent_storage(
                cookies, WebKit.CookiePersistentStorage.SQLITE)
            ctx = WebKit.WebContext.new_with_website_data_manager(mgr)
            view = WebKit.WebView(web_context=ctx, user_content_manager=ucm)
        else:
            session = WebKit.NetworkSession.new(data, cache)
            session.get_cookie_manager().set_persistent_storage(
                cookies, WebKit.CookiePersistentStorage.SQLITE)
            view = WebKit.WebView(network_session=session, user_content_manager=ucm)
        return api, Gtk, GLib, view

    def _window(self, Gtk, api, view, offscreen, title):
        if api == "4.1":
            win = Gtk.OffscreenWindow() if offscreen else Gtk.Window(title=title)
            win.set_default_size(self.WIDTH, self.HEIGHT)
            win.add(view)
            win.show_all()
        else:
            win = Gtk.Window(title=title)
            win.set_default_size(self.WIDTH, self.HEIGHT)
            win.set_child(view)
            if not offscreen:
                win.present()
        return win

    # ------------------------------------------------------------ interface

    def login(self, service):
        api, Gtk, GLib, view = self._view(service, capture=None)
        loop = GLib.MainLoop()
        win = self._window(Gtk, api, view, offscreen=False,
                           title=f"QuotaWatch: sign in to {service}, then close this window")
        win.connect("destroy" if api == "4.1" else "close-request",
                    lambda *_: (loop.quit(), False)[1])
        view.load_uri(scrape.SITES[service]["usage_url"])
        loop.run()

    def fetch(self, service):
        clock = time.monotonic
        monitor = scrape.FetchMonitor(service, clock())
        api, Gtk, GLib, view = self._view(
            service, capture=lambda text: monitor.on_message(text, clock()))
        loop = GLib.MainLoop()
        outcome = {}

        def on_load_changed(v, _event):
            monitor.on_uri(v.get_uri(), clock())

        def on_load_failed(_v, _event, _uri, error):
            monitor.on_load_failed(getattr(error, "message", error))
            return False

        def tick():
            monitor.on_uri(view.get_uri(), clock())
            try:
                got = monitor.poll(clock())
            except ScrapeError as e:
                outcome["error"] = e
                loop.quit()
                return False
            if got is None:
                return True
            outcome["got"] = got
            loop.quit()
            return False

        view.connect("load-changed", on_load_changed)
        view.connect("load-failed", on_load_failed)
        win = self._window(Gtk, api, view, offscreen=True, title="QuotaWatch fetch")
        GLib.timeout_add(self.TICK_MS, tick)
        view.load_uri(scrape.SITES[service]["usage_url"])
        try:
            loop.run()
        finally:
            view.stop_loading()
            win.destroy()
        if "error" in outcome:
            raise outcome["error"]
        text, observed = outcome["got"]
        return scrape.decode_body(text), observed
