# MODIFIED from sniereffo/synergy-battery-analyser (src/webview_host.py), Elastic License 2.0.
# Profile directory passed as an argument; window fills the virtual display. See NOTICE.md and LICENSE.

"""The Synergy login window: a WebKitGTK web view, in a helper process.

Synergy's login runs an invisible reCAPTCHA score check. A browser driven by
automation tooling announces itself (navigator.webdriver) and fails it; the
system web view is an ordinary browser engine and passes. It draws on the
add-on's virtual display, which the user sees and drives through noVNC.

A web view must own its process's main thread, and the add-on's main thread
runs the web server, so this runs as a separate process started by
`browser_client.SynergyBrowserClient`. They talk over stdin/stdout, one JSON
object per line:

  app -> host   {"op": "post", "id": 7, "message": "<aura message json>"}
                {"op": "close"}
  host -> app   {"event": "ready"}       window is up
                {"event": "logged_in"}   the portal app is running (session ready)
                {"event": "captcha", "score": 0.9, "passed": true}
                {"id": 7, "status": 200, "text": "..."}   reply to a post

Data calls run inside the logged-in page (same-origin fetch), so the session
cookie and Aura token never leave the web view.
"""

import json
import os
import sys
import threading

PORTAL_URL = "https://my.synergy.net.au/s/"
TITLE = "Log in to Synergy"

# Watches the page's own Aura requests for the logged-in portal app's token and
# context (kept in page memory only), and reports the login bot-check result.
# Never reads form fields.
HOOK_JS = r"""
(() => {
  if (window.__synergyHook) return; window.__synergyHook = true;
  const report = o => { try { window.pywebview.api.event(JSON.stringify(o)); } catch (e) {} };
  const open = XMLHttpRequest.prototype.open, send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u) { this.__u = String(u || ''); return open.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function (body) {
    try {
      if (typeof body === 'string' && this.__u.includes('/sfsites/aura')) {
        const p = new URLSearchParams(body);
        const ctx = p.get('aura.context') || '', tok = p.get('aura.token');
        if (ctx.includes('siteforce:communityApp') && tok) {
          const first = !window.__synergyAuth;
          window.__synergyAuth = {ctx, tok, page: p.get('aura.pageURI') || '/s/', url: this.__u.split('?')[0]};
          if (first) report({event: 'logged_in'});
        }
        if ((p.get('message') || '').includes('MyAccount_Captcha')) {
          this.addEventListener('load', () => {
            const t = this.responseText || '';
            const m = t.match(/score\\?"\s*:\s*([0-9.]+)/);
            report({event: 'captcha', score: m ? Number(m[1]) : null,
                    passed: !/\\?"error\\?"\s*:\s*true/.test(t)});
          });
        }
      }
    } catch (e) {}
    return send.apply(this, arguments);
  };
})();
"""

# One Aura POST from inside the page. %s is a JSON object {id, message}.
# `void`: return at once (the reply comes back through the bridge), so several
# requests can be in flight together.
POST_JS = r"""
void (async (req) => {
  const reply = (status, text) => window.pywebview.api.reply(req.id, status, text);
  const a = window.__synergyAuth;
  if (!a) { reply(0, 'not_logged_in'); return; }
  try {
    const body = new URLSearchParams({message: req.message, 'aura.context': a.ctx,
                                      'aura.token': a.tok, 'aura.pageURI': a.page});
    const r = await fetch(a.url + '?r=' + req.id + '&aura.ApexAction.execute=1',
                          {method: 'POST', body, credentials: 'include'});
    reply(r.status, await r.text());
  } catch (e) {
    reply(-1, String(e));
  }
})(%s);
"""


class _Bridge:
    """Called from page JavaScript (pywebview js_api)."""

    def __init__(self, emit):
        self._emit = emit

    def event(self, payload):
        self._emit(json.loads(payload))

    def reply(self, request_id, status, text):
        self._emit({"id": request_id, "status": status, "text": text})


def main() -> None:
    import webview

    # Keep the protocol on the real stdout; anything else that prints
    # (pywebview, native libraries) goes to stderr instead.
    proto = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    lock = threading.Lock()

    def emit(obj):
        with lock:
            proto.write(json.dumps(obj) + "\n")
            proto.flush()

    storage = sys.argv[1]  # cookies persist between syncs
    os.makedirs(storage, exist_ok=True)

    window = webview.create_window(TITLE, PORTAL_URL, js_api=_Bridge(emit),
                                   x=0, y=0, width=1280, height=800)
    window.events.loaded += lambda: window.evaluate_js(HOOK_JS)

    def serve():
        emit({"event": "ready"})
        for line in sys.stdin:
            try:
                cmd = json.loads(line)
            except ValueError:
                continue
            op = cmd.get("op")
            if op == "post":
                window.evaluate_js(POST_JS % json.dumps({"id": cmd["id"], "message": cmd["message"]}))
            elif op == "close":
                break
        # Asked to close, or the add-on went away (stdin closed).
        window.destroy()

    webview.start(serve, gui="gtk", private_mode=False, storage_path=storage)


if __name__ == "__main__":
    main()
