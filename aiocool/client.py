"""Tiny client for the aiocoold socket (one JSON line in, one out)."""
import json
import socket

from . import DEFAULT_SOCKET


class ClientError(Exception):
    pass


def request(cmd, path=DEFAULT_SOCKET, timeout=10, **kw):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall(json.dumps(dict(kw, cmd=cmd)).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    except PermissionError:
        raise ClientError("permission denied on %s: run as root or join the 'aiocool' group" % path)
    except (FileNotFoundError, ConnectionRefusedError):
        raise ClientError("aiocoold is not running (no socket at %s)" % path)
    except OSError as e:
        raise ClientError("socket error: %s" % e)
    finally:
        s.close()
    try:
        resp = json.loads(buf)
    except ValueError:
        raise ClientError("bad reply from aiocoold")
    if not resp.get("ok"):
        raise ClientError(resp.get("error", "request failed"))
    return resp["data"]
