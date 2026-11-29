"""The host's side of the /teach relay when the bot runs in a container.

    python -m src.teach_helper --relay-dir /srv/config/qbisidan/data/teach_relay

It answers the bot's request files (see src/teach_relay.py) by driving Claude Code in the relay's
own tmux server here on the host. It never talks to Telegram, so it can run beside the bot's
container without becoming a second poller.
"""
import argparse
import logging

from .config import Config
from .teach_relay import build_relay, serve_requests


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--relay-dir", help="the directory shared with the bot (default: teach_relay.relay_dir)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    config = Config.load(args.config)
    relay = build_relay(config.vault_path, config.teach_relay, backend="tmux", relay_dir=args.relay_dir)
    logging.info("teach helper: serving %s (tmux -L %s, %s)", relay.dir, relay.socket, relay.target)
    serve_requests(relay)


if __name__ == "__main__":
    main()
