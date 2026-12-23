"""The chat window at bot.<domain>: a second way in, through the same TelegramQueue."""
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest

from src.telegram_queue import TelegramQueue
from src.web_chat import WEB_CHAT_ID
from src.web_chat_server import make_handler, render_markdown


def _no_updates():
    resp = MagicMock()
    resp.json.return_value = {"ok": True, "result": []}
    return resp


@pytest.fixture
def queue(tmp_path):
    return TelegramQueue(bot_token="dummy", allowed_chat_ids=[123],
                         state_file=str(tmp_path / "data" / "state.json"))


@pytest.fixture
def server(queue):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(queue.web))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def _post(base, path, origin=None, **form):
    req = urllib.request.Request(base + path, data=urllib.parse.urlencode(form).encode(), method="POST")
    if origin:
        req.add_header("Origin", origin)
    try:
        return urllib.request.urlopen(req).status
    except urllib.error.HTTPError as e:
        return e.code


def test_a_web_message_reaches_the_bot_and_its_reply_stays_off_telegram(queue, server):
    assert _post(server, "/send", text="/read https://example.com/a") == 200  # 303 → the page

    with patch("src.telegram_queue.requests.get", return_value=_no_updates()):
        [msg] = queue.get_pending_messages()
    assert (msg.chat_id, msg.text) == (WEB_CHAT_ID, "/read https://example.com/a")
    assert queue.web.take() == []  # taken once, not again

    with patch("src.telegram_queue.requests.post") as telegram_post:
        queue.send_success(msg.chat_id, "A title", "02 Sources/Articles")
    telegram_post.assert_not_called()
    page = urllib.request.urlopen(server + "/log").read().decode()
    assert '/read <a href="https://example.com/a"' in page and "<b>A title</b>" in page


def test_a_button_tapped_on_the_page_reaches_the_waiting_run(queue, server):
    card = queue.send_buttons(WEB_CHAT_ID, "Pick one", [[{"text": "Start", "callback_data": "start"}]])
    assert 'value="start"' in urllib.request.urlopen(server + "/log").read().decode()

    _post(server, "/send", text="typed while the card was open")
    _post(server, "/tap", message_id=card, data="start")
    taps = []
    for tap in queue.wait_for_callback(WEB_CHAT_ID, card, timeout=5):
        taps.append(tap)
        break
    assert taps == ["start"]
    queue.edit_message(WEB_CHAT_ID, card, "Started")  # as on Telegram, a text edit drops the buttons
    assert 'value="start"' not in urllib.request.urlopen(server + "/log").read().decode()

    # The message typed during the wait is kept for the next run, as with Telegram.
    with patch("src.telegram_queue.requests.get", return_value=_no_updates()):
        assert [m.text for m in queue.get_pending_messages()] == ["typed while the card was open"]


def test_a_shared_link_offers_choices_and_queues_nothing(queue, server):
    shared = urllib.parse.urlencode({"text": "Look at this https://example.com/b?x=1"})
    page = urllib.request.urlopen(f"{server}/share?{shared}").read().decode()
    assert 'value="/read https://example.com/b?x=1"' in page
    assert queue.web.take() == []


def test_a_post_from_another_site_is_refused(queue, server):
    assert _post(server, "/send", origin="https://evil.example", text="/todo pwned") == 403
    assert queue.web.take() == []


def test_bot_text_renders_its_markdown_but_never_raw_html():
    out = render_markdown("Created *Bob\\_s* `x` <script>alert(1)</script> https://e.com/a_b")
    assert "<b>Bob_s</b>" in out and "<code>x</code>" in out
    assert "<script>" not in out
    assert '<a href="https://e.com/a_b"' in out
