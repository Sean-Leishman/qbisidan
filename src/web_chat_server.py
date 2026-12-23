"""HTTP side of the chat window (see web_chat.py). Runs beside the bot loop in its container,
behind Traefik + Authelia, so it does no auth of its own.

    python -m src.web_chat_server [--port 8080] [--root data/web_chat]

The share target (/share) only fills in the page: sending is always a POST from the page,
so following a link can never run a command.
"""
import argparse
import html
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .web_chat import WebChat

# What a shared link can be sent as: label, and the message it becomes.
SHARE_CHOICES = [("Read later", "/read {url}"), ("Read + summary", "/readsum {url}"),
                 ("Save link", "{url}"), ("Watch later", "/watch {url}")]

URL_RE = re.compile(r"https?://\S+")

MANIFEST = {
    "name": "qbisidan", "short_name": "qbisidan", "start_url": "/", "display": "standalone",
    "background_color": "#1e1e1e", "theme_color": "#1e1e1e",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
    # Phone Share menu -> /share. Android often puts the link in `text`, not `url`.
    "share_target": {"action": "/share", "method": "GET",
                     "params": {"title": "title", "text": "text", "url": "url"}},
}

ICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" '
        'fill="#7c5cff"/><path d="M14 18h36v22H30l-10 8v-8h-6z" fill="#fff"/></svg>')


def render_markdown(text: str) -> str:
    """The bot writes Telegram's legacy Markdown (*bold*, _italic_, `code`, [text](url)), with
    specials escaped by a backslash. Escape HTML first, then apply only those marks."""
    escapes = {}

    def hold(m):
        key = f"\x00{len(escapes)}\x00"
        escapes[key] = m.group(1)
        return key

    out = re.sub(r"\\([_*`\[\]])", hold, html.escape(text))
    out = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", r'<a href="\2" target="_blank" rel="noopener">\1</a>', out)
    out = re.sub(r'(?<!href=")(?<!">)(https?://[^\s<]+)', r'<a href="\1" target="_blank" rel="noopener">\1</a>', out)
    out = re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", out)
    out = re.sub(r"(?<![\w/])_([^_\n]+)_(?!\w)", r"<i>\1</i>", out)
    for key, ch in escapes.items():
        out = out.replace(key, ch)
    return out.replace("\n", "<br>")


def render_messages(messages: list[dict], waiting: bool) -> str:
    parts = []
    for m in messages:
        buttons = ""
        for row in m.get("keyboard") or []:
            cells = []
            for b in row:
                label = html.escape(b.get("text", ""))
                if "url" in b:
                    cells.append(f'<a class="btn" href="{html.escape(b["url"])}" target="_blank" rel="noopener">{label}</a>')
                elif "callback_data" in b:
                    cells.append(f'<form method="post" action="/tap"><input type="hidden" name="message_id" value="{m["id"]}">'
                                 f'<input type="hidden" name="data" value="{html.escape(b["callback_data"])}">'
                                 f'<button class="btn">{label}</button></form>')
            buttons += f'<div class="row">{"".join(cells)}</div>'
        parts.append(f'<div class="msg {m["who"]}"><div class="bubble">{render_markdown(m["text"])}{buttons}</div></div>')
    if waiting:
        parts.append('<div class="msg bot"><div class="bubble waiting">…</div></div>')
    return "\n".join(parts)


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, interactive-widget=resizes-content">
<title>qbisidan</title><link rel="manifest" href="/manifest.webmanifest"><link rel="icon" href="/icon.svg">
<meta name="theme-color" content="#1e1e1e">
<style>
:root { color-scheme: light dark; --bg:#f4f4f6; --you:#7c5cff; --bot:#fff; --fg:#1b1b1f; --muted:#6b6b76; }
@media (prefers-color-scheme: dark) { :root { --bg:#1e1e1e; --bot:#2b2b30; --fg:#e8e8ec; --muted:#9a9aa5; } }
* { box-sizing: border-box; }
html, body { height: 100%; margin: 0; }
body { display: flex; flex-direction: column; background: var(--bg); color: var(--fg);
       font: 15px/1.45 system-ui, sans-serif; }
#log { flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 6px; }
.msg { display: flex; } .msg.you { justify-content: flex-end; }
.bubble { max-width: min(80ch, 85%); padding: 7px 11px; border-radius: 14px; background: var(--bot);
          overflow-wrap: anywhere; box-shadow: 0 1px 1px #0002; }
.you .bubble { background: var(--you); color: #fff; } .you .bubble a { color: #fff; }
.waiting { color: var(--muted); }
code { font-size: 90%; background: #0001; padding: 0 3px; border-radius: 4px; }
.row { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px; } .row form { margin: 0; }
.btn { display: inline-block; font: inherit; font-size: 13px; padding: 4px 10px; border-radius: 8px;
       border: 1px solid var(--muted); background: transparent; color: inherit; cursor: pointer; text-decoration: none; }
#compose { display: flex; gap: 6px; padding: 8px; border-top: 1px solid #8883; }
#compose textarea { flex: 1; resize: none; font: inherit; padding: 8px 10px; border-radius: 10px;
                    border: 1px solid #8886; background: var(--bot); color: inherit; }
#compose button { font: inherit; padding: 0 16px; border: 0; border-radius: 10px; background: var(--you); color: #fff; }
#share { padding: 10px 12px; border-top: 1px solid #8883; }
#share .row { margin: 6px 0 0; } #share .url { color: var(--muted); overflow-wrap: anywhere; }
</style></head><body>
<div id="log">__LOG__</div>
__SHARE__
<form id="compose" method="post" action="/send">
<textarea name="text" rows="1" placeholder="/read <url>, /todo …, or just a link" autofocus>__PREFILL__</textarea>
<button>Send</button></form>
<script>
const log = document.getElementById('log'), box = document.querySelector('#compose textarea');
let last = log.innerHTML;
const bottom = () => { log.scrollTop = log.scrollHeight; };
bottom();
async function refresh() {
  try {
    const r = await fetch('/log', {cache: 'no-store'});
    const html = await r.text();
    if (html !== last) {
      const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
      log.innerHTML = last = html;
      if (atEnd) bottom();
    }
  } catch (e) {}
}
setInterval(refresh, 2000);
// Post without leaving the page, so the box keeps focus and the log keeps its place.
document.addEventListener('submit', async (ev) => {
  const form = ev.target;
  ev.preventDefault();
  await fetch(form.action, {method: 'POST', body: new URLSearchParams(new FormData(form))});
  if (form.id === 'compose') { box.value = ''; box.focus(); }
  if (form.closest('#share')) { document.getElementById('share').remove(); history.replaceState(null, '', '/'); }
  await refresh(); bottom();
});
box.addEventListener('keydown', (ev) => {  // Enter sends, Shift+Enter is a new line
  if (ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); box.form.requestSubmit(); }
});
</script></body></html>"""


def share_panel(url: str) -> str:
    choices = "".join(
        f'<form method="post" action="/send"><input type="hidden" name="text" value="{html.escape(t.format(url=url))}">'
        f'<button class="btn">{html.escape(label)}</button></form>' for label, t in SHARE_CHOICES)
    return f'<div id="share"><div class="url">{html.escape(url)}</div><div class="row">{choices}</div></div>'


def shared_url(query: dict) -> str | None:
    for field in ("url", "text", "title"):
        if m := URL_RE.search(" ".join(query.get(field, []))):
            return m.group(0)
    return None


def make_handler(chat: WebChat):
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, body: str | bytes, ctype: str = "text/html; charset=utf-8"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _page(self, prefill: str = "", share: str = ""):
            body = (PAGE.replace("__LOG__", render_messages(chat.messages(), chat.pending()))
                    .replace("__SHARE__", share).replace("__PREFILL__", html.escape(prefill)))
            self._reply(200, body)

        def do_GET(self):
            u = urlparse(self.path)
            query = parse_qs(u.query)
            if u.path == "/":
                self._page()
            elif u.path == "/share":
                url = shared_url(query)
                if url:
                    self._page(share=share_panel(url))
                else:  # shared plain text: put it in the box to send as is
                    self._page(prefill=" ".join(query.get("text", []) or query.get("title", [])))
            elif u.path == "/log":
                self._reply(200, render_messages(chat.messages(), chat.pending()))
            elif u.path == "/manifest.webmanifest":
                self._reply(200, json.dumps(MANIFEST), "application/manifest+json")
            elif u.path == "/icon.svg":
                self._reply(200, ICON, "image/svg+xml")
            elif u.path == "/healthz":
                self._reply(200, "ok", "text/plain")
            else:
                self._reply(404, "not found", "text/plain")

        def do_POST(self):
            # A page on another site could post a command here with your login cookie.
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).netloc != self.headers.get("Host"):
                return self._reply(403, "cross-origin post refused", "text/plain")
            length = int(self.headers.get("Content-Length") or 0)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
            u = urlparse(self.path)
            if u.path == "/send" and form.get("text", "").strip():
                chat.send(form["text"].strip())
            elif u.path == "/tap" and form.get("message_id", "").isdigit() and "data" in form:
                chat.tap(int(form["message_id"]), form["data"])
            elif u.path not in ("/send", "/tap"):
                return self._reply(404, "not found", "text/plain")
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

        def log_message(self, fmt, *args):  # the bot's log is the record; don't spam stderr
            pass

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--root", default="data/web_chat")
    args = parser.parse_args()
    ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(WebChat(args.root))).serve_forever()


if __name__ == "__main__":
    main()
