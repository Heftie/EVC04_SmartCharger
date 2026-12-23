"""EVC04 SmartCharger service."""
import argparse
import logging
import signal
import sys
import threading

from . import config as configuration
from .service import RecentLog, Service, State
from .web import Auth, make_server


def main():
    parser = argparse.ArgumentParser(prog="evc04", description=__doc__)
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--state", default="state.json", help="file for the selected mode")
    args = parser.parse_args()

    recent = RecentLog()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("evc04").addHandler(recent)
    try:
        config = configuration.load(args.config)
    except (OSError, ValueError, TypeError) as err:
        sys.exit(f"Configuration error in {args.config}: {err}")

    state = State(args.state)
    service = Service(config, state)
    server = make_server(config.web_host, config.web_port, service,
                         Auth(config.password, state.secret), recent)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    signal.signal(signal.SIGTERM, service.stop)
    signal.signal(signal.SIGINT, service.stop)
    # The loop runs in the main thread: if it crashes, systemd restarts all.
    service.run()


if __name__ == "__main__":
    main()
