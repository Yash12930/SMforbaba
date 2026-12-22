import logging
import os
import socket
import sys

import uvicorn

if len(sys.argv) > 1:  # python -m backend NAME: the account in .env.NAME
    os.environ["ACCOUNT"] = sys.argv[1]

from . import config  # noqa: E402

log = logging.getLogger("terminal")


def _listen(host: str, port: int) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind((host, port))
    s.listen(128)
    s.set_inheritable(True)
    return s


if __name__ == "__main__":
    from .main import app, desks  # after config, so the desks are set up from .env

    try:
        sockets = [_listen(config.HOST, config.PORT)]
    except OSError as e:
        raise SystemExit(f"Not started: port {config.PORT} is busy ({e.strerror}). Is this account already running? "
                         f"Otherwise change PORT in {config.ENV_FILE.name}.")
    lines = [f"Account: {config.ACCOUNT_NAME}"] if config.ACCOUNT_NAME else []
    lines += [f"Gamma Desk on    http://{config.HOST}:{config.PORT}  (data={config.DATA_PROVIDER}, broker={config.BROKER})"]
    if "paper" in desks:
        try:
            sockets.append(_listen(config.HOST, config.PAPER_PORT))
            lines.append(f"Paper desk on   http://{config.HOST}:{config.PAPER_PORT}  (same prices and login, simulated orders)")
        except OSError as e:
            desks.pop("paper")  # nothing would reach it: no algo loop, no link in the page
            lines.append(f"Paper desk NOT started: port {config.PAPER_PORT} is busy ({e.strerror}). Set PAPER_PORT in {config.ENV_FILE.name}.")
    print("\n".join(lines), flush=True)
    # one server, one process: both ports share the feed; the port a request arrives on picks its desk
    uvicorn.Server(uvicorn.Config(app, host=config.HOST, port=config.PORT, log_level="info")).run(sockets=sockets)
