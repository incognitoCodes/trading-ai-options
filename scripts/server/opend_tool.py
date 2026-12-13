#!/usr/bin/env python3
"""
Small helper for MooMoo OpenD on the server.

  opend_tool.py status          print login state (LOGIN_OK when ready)
  opend_tool.py code 123456     send the SMS verification code to OpenD
  opend_tool.py cmd relogin     send any OpenD console command

It talks to OpenD on 127.0.0.1 only: the API port (11111) for status and the
telnet port (22222) for console commands.
"""

import socket
import sys

HOST = "127.0.0.1"
API_PORT = 11111
TELNET_PORT = 22222


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes")


def status() -> int:
    # OpenD down: the SDK would retry forever, so check the port first.
    try:
        socket.create_connection((HOST, API_PORT), timeout=5).close()
    except OSError as e:
        print(f"LOGIN_FAIL OpenD is not running on {HOST}:{API_PORT} ({e}). "
              "Check it with: journalctl -u opend -n 50")
        return 1

    # Never hang: give up after 40 seconds whatever the SDK does.
    import os
    import threading

    def _give_up():
        print("LOGIN_FAIL OpenD did not answer within 40 seconds")
        sys.stdout.flush()
        os._exit(1)

    watchdog = threading.Timer(40, _give_up)
    watchdog.daemon = True
    watchdog.start()

    try:
        from moomoo import OpenQuoteContext, RET_OK
    except Exception as e:  # SDK missing
        print(f"LOGIN_UNKNOWN moomoo SDK not importable: {e}")
        return 2
    ctx = None
    try:
        ctx = OpenQuoteContext(host=HOST, port=API_PORT)
        ret, data = ctx.get_global_state()
        if ret != RET_OK:
            print(f"LOGIN_FAIL OpenD answered with an error: {data}")
            return 1
        qot = _truthy(data.get("qot_logined"))
        trd = _truthy(data.get("trd_logined"))
        print(f"OpenD version {data.get('server_ver')}, "
              f"quotes logged in: {qot}, trading logged in: {trd}, "
              f"US market: {data.get('market_us')}")
        if qot and trd:
            print("LOGIN_OK")
            return 0
        print("LOGIN_PENDING")
        return 1
    except Exception as e:
        print(f"LOGIN_FAIL cannot reach OpenD on {HOST}:{API_PORT}: {e}")
        return 1
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass


def console(command: str) -> int:
    try:
        with socket.create_connection((HOST, TELNET_PORT), timeout=10) as s:
            s.sendall((command + "\r\n").encode())
            s.settimeout(5)
            chunks = []
            try:
                while True:
                    b = s.recv(4096)
                    if not b:
                        break
                    chunks.append(b)
            except socket.timeout:
                pass
        reply = b"".join(chunks).decode(errors="replace").strip()
        print(reply or "(sent; OpenD gave no reply)")
        return 0
    except Exception as e:
        print(f"Cannot reach the OpenD console on {HOST}:{TELNET_PORT}: {e}")
        return 1


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    if cmd == "status":
        rc = status()
        # The SDK leaves non-daemon threads behind; exit hard so we never hang.
        sys.stdout.flush()
        import os
        os._exit(rc)
    if cmd == "code" and len(sys.argv) == 3:
        return console(f"input_phone_verify_code -code={sys.argv[2]}")
    if cmd == "cmd" and len(sys.argv) >= 3:
        return console(" ".join(sys.argv[2:]))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
