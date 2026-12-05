#!/usr/bin/env python3
"""Default entrypoint for bot-hosting.net / Pterodactyl containers (delegates to server.py)."""
from server import run_server

if __name__ == "__main__":
    run_server()
