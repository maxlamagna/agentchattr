"""Serve only programs of the macOS account that runs this room (ad-ubmv).

Every account on a Mac shares loopback, so listening on 127.0.0.1 says nothing about who calls. The
index page hands out the browser's session token, registration is token-free, the MCP ports accept
an unregistered name, and an agent's proxy adds that agent's token to whatever it forwards. So each
of these ports asks, once per connection and before reading a byte of it: does one of this account's
own processes hold the other end? If not, the connection is refused.

macOS shows a process the sockets of its own account's processes only (libproc, a public API), so
"not found" covers another account, an ended caller and a failed lookup alike, and all are refused.

What it does not separate: programs of this same account, which can read the room's files anyway.
A container's connection is made on its behalf by the container engine, which runs as this account:
those are refused by the engine's path (_RELAYS).
"""

import ctypes
import logging
import os
import socket
import struct
import sys

log = logging.getLogger(__name__)

SWITCH = "AGENTCHATTR_PEER_CHECK"   # "off" serves every account again, if a macOS update breaks the lookup
_RELAYS = ("/OrbStack.app/", "/Docker.app/")

# <libproc.h> and <sys/proc_info.h>: constants, and offsets into struct socket_fdinfo.
_PROC_UID_ONLY, _PROC_PIDLISTFDS, _PROC_PIDFDSOCKETINFO = 4, 1, 3
_FD_SOCKET, _KIND_TCP, _INFO_SIZE, _PATH_SIZE = 2, 2, 792, 4096
_KIND, _FPORT, _LPORT, _VFLAG, _FADDR, _LADDR = 256, 264, 268, 288, 296, 312
_VFLAG_V4, _V4_IN_16 = 1, 12

_libproc = None


def _lib():
    global _libproc
    if _libproc is None:
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        _libproc = lib
    return _libproc


def enabled(host: str) -> bool:
    return (sys.platform == "darwin" and host in ("127.0.0.1", "localhost", "::1")
            and os.environ.get(SWITCH) != "off")


def _pids():
    lib, uid = _lib(), os.getuid()
    room = lib.proc_listpids(_PROC_UID_ONLY, uid, None, 0) // 4 + 256     # room for processes started meanwhile
    found = (ctypes.c_int * room)()
    size = lib.proc_listpids(_PROC_UID_ONLY, uid, found, ctypes.sizeof(found))
    return [pid for pid in found[:max(size, 0) // 4] if pid > 0]


def _tcp_sockets(pid):
    lib = _lib()
    size = lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, None, 0)
    if size <= 0:
        return
    fds = ctypes.create_string_buffer(size + 512)
    size = lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, fds, len(fds))
    info = ctypes.create_string_buffer(_INFO_SIZE)
    for at in range(0, max(size, 0) - 7, 8):
        fd, kind = struct.unpack_from("=iI", fds, at)
        if (kind == _FD_SOCKET
                and lib.proc_pidfdinfo(pid, fd, _PROC_PIDFDSOCKETINFO, info, _INFO_SIZE) == _INFO_SIZE
                and struct.unpack_from("=i", info, _KIND)[0] == _KIND_TCP):
            yield info


def _end(info, port_at, address_at):
    port = struct.unpack_from("!H", info, port_at)[0]
    if info[_VFLAG][0] & _VFLAG_V4:
        return info[address_at + _V4_IN_16:address_at + 16], port
    return info[address_at:address_at + 16], port


def _wanted(address):
    family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
    return socket.inet_pton(family, address[0]), address[1]


def _path(pid) -> str:
    path = ctypes.create_string_buffer(_PATH_SIZE)
    size = _lib().proc_pidpath(pid, path, _PATH_SIZE)
    return os.fsdecode(path.raw[:max(size, 0)])


def is_own(peer, local) -> bool:
    """Does a process of this account hold the calling end of the connection peer -> local?

    All four ends are compared: a caller can pick its source port, so the port alone proves nothing.
    """
    caller, here = _wanted(peer), _wanted(local)
    for pid in _pids():
        for info in _tcp_sockets(pid):
            if _end(info, _LPORT, _LADDR) == caller and _end(info, _FPORT, _FADDR) == here:
                if not any(relay in _path(pid) for relay in _RELAYS):
                    return True
    return False


def allowed(peer, local) -> bool:
    """is_own, where any failure is a refusal, and every refusal leaves a line in the log."""
    try:
        if is_own(peer, local):
            return True
        why = "not from a program of this account"
    except Exception as exc:
        why = f"its owner could not be looked up ({type(exc).__name__})"
    log.warning("refused a connection to port %s: %s", local[1] if local else "?", why)
    return False


def self_test():
    """Refuse to start where the lookup does not work, instead of refusing everybody later."""
    with socket.create_server(("127.0.0.1", 0)) as server, \
            socket.create_connection(server.getsockname()) as _client:
        accepted, peer = server.accept()
        with accepted:
            if not is_own(peer, accepted.getsockname()):
                raise RuntimeError("macOS did not show this account's own test connection")


_REFUSAL = b"This room serves only the macOS account that runs it.\n"
_REFUSAL = (b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\n"
            b"Content-Length: %d\r\n\r\n" % len(_REFUSAL)) + _REFUSAL


def http_protocol(host: str):
    """uvicorn's `http` setting: its usual protocol, behind the check where it applies.

    WebSockets start as an HTTP connection, so they pass the same check.
    """
    if not enabled(host):
        return "auto"
    from uvicorn.protocols.http.auto import AutoHTTPProtocol

    class OwnAccountOnly(AutoHTTPProtocol):
        refused = False

        def connection_made(self, transport):
            self.refused = not allowed(transport.get_extra_info("peername"), transport.get_extra_info("sockname"))
            if self.refused:
                transport.write(_REFUSAL)
                transport.close()
            else:
                super().connection_made(transport)

        def connection_lost(self, exc):
            if not self.refused:
                super().connection_lost(exc)

        def data_received(self, data):
            if not self.refused:
                super().data_received(data)

        def eof_received(self):
            return None if self.refused else super().eof_received()

        def pause_writing(self):
            if not self.refused:
                super().pause_writing()

        def resume_writing(self):
            if not self.refused:
                super().resume_writing()

    return OwnAccountOnly
