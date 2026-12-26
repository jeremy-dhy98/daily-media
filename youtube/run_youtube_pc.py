#!/usr/bin/env python3
"""
run_youtube_pc.py  --  unattended runner for verse_canvas_updated.py (the "python" + "poetry" YouTube
channels) on YOUR PC, started by the GitHub runner.

Why a wrapper: the original get_credentials() reacts to an expired/revoked token by DELETING the token and
opening a browser for a new login. Nobody is there to click at 11 PM, so the upload would wait for ever.
This wrapper:
  1. replaces get_credentials() with a NON-INTERACTIVE one: it refreshes an expired access token (retrying
     on network errors) and saves it back. It never deletes a token and never opens a browser;
  2. checks every channel BEFORE starting the uploader. Each check (token refresh + building the API client
     + verifying the channel) is retried on network errors, and a network failure is reported as a NETWORK
     problem, not as a login problem. A channel that still fails is left out of this run (its video stays in
     Yt_Outputs for the next night) while the healthy channel still uploads;
  3. if one channel's worker thread crashes, lets the other channel finish its upload first (the old
     behaviour killed the whole process on the spot, cutting an upload in half), then reports the crash;
  4. runs `verse_canvas_updated.py --once` (route one video per channel, upload, exit).

Exit codes: 0 = all fine
            1 = an upload failed or is still queued
            2 = a channel's login needs renewing (the other channel still ran)
            3 = a worker thread crashed (not a network error)
            4 = Google could not be reached for a channel, at the login check or in a worker (login is
                probably fine, the video stays queued; just run again or wait for the next night)

When a login is dead (exit code 2), renew it on your PC, e.g.:   python verse_canvas_updated.py --auth python
(or --auth poetry). The workflow picks the new token up automatically: it lives next to the script.

Environment
  YT_SCRIPT_DIR    folder that contains verse_canvas_updated.py   (required)
  YT_MODULE        module name, default "verse_canvas_updated"
  YT_NET_TIMEOUT   socket timeout in seconds for every Google call, default 90
  YT_CHECK_TRIES   attempts per channel check on network errors, default 4
"""
from __future__ import annotations

import importlib
import logging
import os
import socket
import ssl
import sys
import threading
import time
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s", stream=sys.stdout)
log = logging.getLogger("yt_pc")

# Fail a stuck connection after a while instead of waiting for the (very long) OS default, so that the
# retries below actually get a chance to help. It applies per socket operation, not to a whole upload.
socket.setdefaulttimeout(float(os.environ.get("YT_NET_TIMEOUT", "90")))


class AuthProblem(RuntimeError):
    """The saved login is missing, has no refresh token, or was rejected by Google."""


class NetworkProblem(RuntimeError):
    """Google could not be reached (timeout, DNS, TLS, ...). Says nothing about the login itself."""


def _network_error_types() -> tuple:
    types = [OSError, TimeoutError, socket.timeout, ssl.SSLError]
    try:
        from google.auth.exceptions import TransportError
        types.append(TransportError)
    except ImportError:
        pass
    try:
        import httplib2
        types.append(httplib2.HttpLib2Error)  # includes ServerNotFoundError
    except ImportError:
        pass
    return tuple(types)


NET_ERRORS = _network_error_types()


def make_noninteractive_get_credentials(yt):
    from google.auth.exceptions import RefreshError, TransportError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    def get_credentials(channel_cfg, client_secret_file=None):
        token_file = Path(channel_cfg.token_file)
        if not token_file.exists():
            raise AuthProblem(f"No saved login for '{channel_cfg.name}' ({token_file}).")

        creds = Credentials.from_authorized_user_file(str(token_file))  # no scopes: keep what was granted
        if not creds.valid:  # access token missing or expired -> refresh it
            if not creds.refresh_token:
                raise AuthProblem(f"The saved login for '{channel_cfg.name}' has no refresh token.")
            last_error = None
            for attempt in range(1, 5):
                try:
                    creds.refresh(Request())
                    log.info("Access token refreshed for %s.", channel_cfg.name)
                    break
                except RefreshError as exc:  # Google says the refresh token is dead
                    raise AuthProblem(f"Google rejected the login for '{channel_cfg.name}' ({exc}).") from exc
                except (TransportError, OSError) as exc:  # temporary network trouble -> retry
                    last_error = exc
                    wait = 2 ** attempt
                    log.warning("Token refresh attempt %d failed (%s); retrying in %ds.", attempt, exc, wait)
                    time.sleep(wait)
            else:
                # Not an auth problem: we never got an answer from Google.
                raise NetworkProblem(f"Could not reach Google to refresh '{channel_cfg.name}': {last_error}")

        token_file.write_text(creds.to_json(), encoding="utf-8")  # keep the refreshed token
        return creds

    return get_credentials


def check_channel(yt, cfg, client_secret, attempts: int):
    """Return normally if the channel is usable.

    Raises AuthProblem for a dead login, NetworkProblem if Google stays unreachable after `attempts` tries.
    Any other exception (channel mismatch, API error, ...) propagates unchanged.
    """
    last = None
    for attempt in range(1, attempts + 1):
        try:
            creds = yt.get_credentials(cfg, client_secret)
            youtube = yt.build_youtube_service(creds)
            yt.verify_channel_binding(youtube, cfg)
            return
        except (AuthProblem, NetworkProblem):
            raise  # already retried (or not retryable) inside get_credentials
        except NET_ERRORS as exc:
            last = exc
            if attempt == attempts:
                break
            wait = 5 * attempt
            log.warning("Check of '%s' failed, attempt %d/%d (%s: %s); retrying in %ds.",
                        cfg.name, attempt, attempts, type(exc).__name__, exc, wait)
            time.sleep(wait)
    raise NetworkProblem(f"{type(last).__name__}: {last}")


def count_mp4(folder: Path) -> int:
    return len(list(folder.glob("*.mp4"))) if folder.exists() else 0


def main() -> int:
    script_dir_env = os.environ.get("YT_SCRIPT_DIR", "").strip()
    if not script_dir_env:
        log.error("YT_SCRIPT_DIR is not set.")
        return 2
    script_dir = Path(script_dir_env).resolve()
    module_name = os.environ.get("YT_MODULE", "verse_canvas_updated")
    if not (script_dir / f"{module_name}.py").exists():
        log.error("%s.py not found in %s", module_name, script_dir)
        return 2

    sys.path.insert(0, str(script_dir))
    yt = importlib.import_module(module_name)
    yt.get_credentials = make_noninteractive_get_credentials(yt)

    config = yt.load_config()
    all_channels = yt.load_channel_configs(config)
    yt.ensure_base_dirs(config)

    # ---- 2. check every channel before anything is uploaded ---------------------------------
    attempts = max(1, int(os.environ.get("YT_CHECK_TRIES", "4")))
    healthy, broken, offline = {}, {}, {}
    # broken[name] = (reason, is_login_problem)
    client_secret = script_dir / config.get("client_secret_file", "client_secret.json")
    for name, cfg in all_channels.items():
        try:
            check_channel(yt, cfg, client_secret, attempts)
            healthy[name] = cfg
            log.info("Channel '%s': login OK.", name)
        except AuthProblem as exc:
            broken[name] = (str(exc), True)
        except NetworkProblem as exc:
            offline[name] = str(exc)
        except Exception as exc:  # channel mismatch, API error, ...
            broken[name] = (f"{type(exc).__name__}: {exc}", False)

    for name, (reason, is_login) in broken.items():
        log.error("Channel '%s' skipped: %s", name, reason)
        if is_login:
            log.error("  -> renew it on your PC:  python %s.py --auth %s", module_name, name)
    for name, reason in offline.items():
        log.error("Channel '%s' skipped: network problem (%s).", name, reason)
        log.error("  -> its login is probably fine; its video stays queued for the next run.")
    if not healthy:
        log.error("No channel has a working login/connection, nothing to do.")
        return 2 if broken else 4

    # The uploader reloads the channel list itself; make it see only the healthy channels.
    original_loader = yt.load_channel_configs
    yt.load_channel_configs = lambda cfg: {k: v for k, v in original_loader(cfg).items() if k in healthy}

    crashes: list = []

    def _thread_crash(args):
        # Do NOT kill the process here: the other worker may be halfway through an upload. The uploader's
        # own main loop already exits once every worker has finished, so there is no risk of hanging.
        log.error("Thread %s crashed: %s: %s", getattr(args.thread, "name", "?"),
                  type(args.exc_value).__name__, args.exc_value)
        crashes.append(args.exc_value)

    threading.excepthook = _thread_crash

    failed_before = {name: count_mp4(cfg.failed_dir) for name, cfg in healthy.items()}

    # ---- 4. the real uploader, one pass --------------------------------------------------------
    sys.argv = [str(script_dir / f"{module_name}.py"), "--once"]
    try:
        yt.main()
    except SystemExit as exc:
        if exc.code not in (0, None):
            return int(exc.code) if isinstance(exc.code, int) else 1

    # ---- summary ---------------------------------------------------------------------------------
    if crashes:
        sys.stdout.flush()
        if all(isinstance(e, NET_ERRORS + (NetworkProblem,)) for e in crashes):
            log.error("A worker stopped because of a network error; its video stays queued for the next run.")
            return 4
        return 3
    problems = 0
    for name, cfg in healthy.items():
        left = count_mp4(cfg.queue_dir)
        new_failed = count_mp4(cfg.failed_dir) - failed_before[name]
        if new_failed > 0:
            log.error("Channel '%s': %d upload(s) ended up in failed/.", name, new_failed)
            problems += 1
        if left:
            log.error("Channel '%s': %d video(s) still in the queue (retried next run).", name, left)
            problems += 1
    if problems:
        return 1
    if broken:
        return 2
    if offline:
        log.warning("Healthy channels uploaded, but %s could not be reached (network).", ", ".join(offline))
        return 4
    log.info("YouTube run finished cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
