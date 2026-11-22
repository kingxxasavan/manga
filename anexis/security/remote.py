"""What the API answers when it listens beyond this machine.

The documented school-server setup binds 0.0.0.0 and speaks plain HTTP with
one static token. The deck's routes were attached there too, so whoever
learned that token (on any network the traffic crossed) also had an
interactive shell (/terminal, which even takes its own argv), the file opener,
the key writer (/setup) and the control switch (/settings).

Remote clients (jarvis.py, `anexis` CLI, the PC's sync) need none of those.
So when the server is not bound to loopback:

* PC-control and admin routes answer 403 to any client that is not this
  machine itself, unless ANEXIS_REMOTE_ADMIN=1 says otherwise on purpose.
* Wrong tokens are counted per address: after FAIL_LIMIT in FAIL_WINDOW
  seconds that address is refused for FAIL_WINDOW seconds, which turns token
  guessing from fast into hopeless.

On loopback (the desktop app) nothing changes.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque

from starlette.responses import PlainTextResponse

from anexis.config import LOOPBACK

# Path prefixes that drive or reconfigure the computer. Reading routes that
# remote clients use (chat, memory, sessions, sync, voice, health, doctor,
# tools) are not here.
LOCAL_ONLY_PREFIXES = (
    "/terminal", "/files", "/setup", "/settings", "/app", "/models", "/claude", "/canvas", "/initiative",
    "/system", "/voice/wake", "/voice/approval", "/scout", "/tasks", "/audit",
)
# These may be read remotely; only their writes stay local.
READ_OK = {"/settings", "/models", "/tasks", "/audit"}
CLIENT_LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}
FAIL_LIMIT = 10
FAIL_WINDOW = 300.0


def local_only(path: str, method: str) -> bool:
    for prefix in LOCAL_ONLY_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return not (prefix in READ_OK and method == "GET")
    return False


class RemoteGuard:
    def __init__(self, app, settings, clock=time.monotonic):
        self.app, self.settings, self.clock = app, settings, clock
        self.failures: dict[str, deque] = defaultdict(deque)

    def _remote(self) -> bool:
        return self.settings.host not in LOOPBACK

    def note_failure(self, client: str) -> None:
        self.failures[client].append(self.clock())

    def _locked_out(self, client: str) -> bool:
        seen, now = self.failures.get(client), self.clock()
        if not seen:
            return False
        while seen and now - seen[0] > FAIL_WINDOW:
            seen.popleft()
        return len(seen) >= FAIL_LIMIT

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or not self._remote():
            return await self.app(scope, receive, send)
        client = (scope.get("client") or ("", 0))[0]
        if client in CLIENT_LOOPBACK:
            return await self.app(scope, receive, send)
        if self._locked_out(client):
            return await self._refuse(scope, receive, send, 429, "Too many wrong tokens from this address. Wait a few minutes.")
        path, method = scope.get("path", ""), scope.get("method", "GET")
        admin = str(self.settings.env.get("ANEXIS_REMOTE_ADMIN", "")).lower() in ("1", "true", "yes", "on")
        if local_only(path, method) and not admin:
            return await self._refuse(scope, receive, send, 403,
                                      "That part of Anexis only answers on the computer it runs on.")

        async def watch(message):
            if message["type"] == "http.response.start" and message["status"] == 401:
                self.note_failure(client)
            await send(message)

        await self.app(scope, receive, watch)

    @staticmethod
    async def _refuse(scope, receive, send, status: int, text: str) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4403})
            return
        await PlainTextResponse(text, status)(scope, receive, send)
