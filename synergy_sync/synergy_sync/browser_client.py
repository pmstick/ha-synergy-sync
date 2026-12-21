# MODIFIED from sniereffo/synergy-battery-analyser (src/browser_client.py), Elastic License 2.0.
# Persistent profile option added. See NOTICE.md and LICENSE.

"""Browser-assisted Synergy portal client.

Adapted from synergy-battery-analyser's src/browser_client.py. Synergy's login
runs an invisible reCAPTCHA score check that automation-driven browsers fail,
so the user logs in themselves in a WebKitGTK web view (see webview_host.py),
which runs in a helper process on the add-on's virtual display and is driven
through noVNC in the HA panel. Once the portal app is running there, data
calls (`MyAccount_ChartData` etc.) are made from inside that logged-in page.

Unlike the analyser, the browser profile is persistent (under /data) so cookies
and any "remember this device" state survive between syncs.
"""

import asyncio
import json
import logging
import sys
from collections import deque
from datetime import date, timedelta

from .aura import build_apex_action, build_chartdata_input, build_ip_action, build_message, parse_ip_result
from .chartdata import column_summary, parse_halfhourly_response

log = logging.getLogger(__name__)

START_TIMEOUT = 60.0      # seconds for the login window to appear
REQUEST_TIMEOUT = 180.0   # seconds for one data call
MAX_LINE = 256 * 1024 * 1024  # a year-long data reply is a few MB; allow plenty


class NotLoggedIn(RuntimeError):
    pass


class SynergyBrowserClient:
    def __init__(self, profile_dir: str):
        self._profile_dir = profile_dir
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._pending: dict[int, asyncio.Future] = {}
        self._ready = asyncio.Event()
        self._logged_in = False
        self._request_id = 1000
        # Column name -> row count across all fetched rows (diagnostics).
        self.columns_seen: dict[str, int] = {}

    async def start(self):
        """Open the login window (helper process) on Synergy's portal."""
        try:
            self._proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "synergy_sync.webview_host", self._profile_dir,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=MAX_LINE,
            )
            self._reader = asyncio.create_task(self._read_events())
            self._stderr_task = asyncio.create_task(self._read_stderr())
            await asyncio.wait(
                [asyncio.create_task(self._ready.wait()), self._reader],
                timeout=START_TIMEOUT, return_when=asyncio.FIRST_COMPLETED,
            )
            if not self._ready.is_set():
                await asyncio.sleep(0.2)  # let stderr catch up for the message
                detail = self._stderr_tail[-1] if self._stderr_tail else "no details"
                raise RuntimeError(f"the login window didn't start ({detail})")
        except BaseException:
            await self.close()
            raise

    async def _read_events(self):
        """Dispatch the helper's messages until it exits."""
        try:
            async for raw in self._proc.stdout:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                self._handle(msg)
        finally:
            self._logged_in = False
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(NotLoggedIn("The Synergy login window closed; log in again"))
            self._pending.clear()

    def _handle(self, msg: dict):
        event = msg.get("event")
        if event == "ready":
            self._ready.set()
        elif event == "logged_in":
            self._logged_in = True
        elif event == "captcha":
            if not msg.get("passed"):
                log.warning("Synergy's login check failed (score %s)", msg.get("score"))
        elif "id" in msg:
            fut = self._pending.pop(msg["id"], None)
            if fut is not None and not fut.done():
                fut.set_result((msg.get("status"), msg.get("text") or ""))

    async def _read_stderr(self):
        async for raw in self._proc.stderr:
            line = raw.decode(errors="replace").rstrip()
            if line:
                self._stderr_tail.append(line[:300])
                log.debug("login window: %s", line)

    def _send(self, obj: dict):
        if self._proc is None or self._proc.stdin is None or self._proc.returncode is not None:
            raise NotLoggedIn("The Synergy login window isn't open; log in again")
        self._proc.stdin.write((json.dumps(obj) + "\n").encode())

    @property
    def logged_in(self) -> bool:
        return self._logged_in

    async def wait_until_logged_in(self, timeout: float = 1800.0, poll: float = 1.0):
        waited = 0.0
        while waited < timeout:
            if self.logged_in:
                return
            await asyncio.sleep(poll)
            waited += poll
        raise TimeoutError("Timed out waiting for Synergy login")

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    async def _post_action(self, action: dict) -> dict:
        """POST a single Aura action from inside the logged-in page."""
        request_id = self._next_id()
        fut = asyncio.get_running_loop().create_future()
        self._pending[request_id] = fut
        try:
            self._send({"op": "post", "id": request_id, "message": build_message([action])})
            status, text = await asyncio.wait_for(fut, REQUEST_TIMEOUT)
        finally:
            self._pending.pop(request_id, None)
        if not isinstance(status, int) or not 200 <= status < 300:
            raise RuntimeError(f"Aura call failed: HTTP {status} {text[:200]}")
        return parse_ip_result(json.loads(text))

    async def _call_ip(self, ip_method: str, ip_input: dict) -> dict:
        if not self.logged_in:
            raise NotLoggedIn("Log in via the browser first")
        return await self._post_action(build_ip_action(ip_method, ip_input, self._next_id()))

    async def _call_apex(self, namespace: str, classname: str, method: str, params: dict) -> dict:
        if not self.logged_in:
            raise NotLoggedIn("Log in via the browser first")
        return await self._post_action(
            build_apex_action(namespace, classname, method, params, self._next_id())
        )

    async def get_services(self) -> list[dict]:
        """Return active services: [{service_id, account_number, tariff, address, type}]."""
        result = await self._call_apex(
            "", "CommunityServiceController", "getLinkedServices",
            {"contactId": None, "accountId": None},
        )
        return [
            {
                "service_id": s.get("Id") or s.get("value"),
                "account_number": s.get("AccountNumber") or s.get("ContractAccountNumber"),
                "tariff": s.get("Tarrif"),
                "address": s.get("SupplyAddress") or s.get("Address"),
                "type": s.get("Type"),
            }
            for s in result.get("ActiveServices", [])
        ]

    async def get_span(self, service_id: str, start: date, end: date) -> list[dict]:
        result = await self._call_ip(
            "MyAccount_ChartData", build_chartdata_input(service_id, start, end)
        )
        for col, n in column_summary(result).items():
            self.columns_seen[col] = self.columns_seen.get(col, 0) + n
        return parse_halfhourly_response(result)

    async def get_range(
        self, service_id: str, start: date, end: date, progress=None,
        chunk_days: int = 31, concurrency: int = 4,
    ) -> list[dict]:
        """Fetch start..end in ~monthly chunks, a few concurrently. Results are chronological."""
        chunks: list[tuple[date, date]] = []
        cur = start
        while cur <= end:
            chunk_end = min(cur + timedelta(days=chunk_days - 1), end)
            chunks.append((cur, chunk_end))
            cur = chunk_end + timedelta(days=1)

        total_days = (end - start).days + 1
        sem = asyncio.Semaphore(max(1, concurrency))
        by_index: dict[int, list[dict]] = {}
        done_days = 0

        async def fetch(idx: int, cstart: date, cend: date):
            nonlocal done_days
            async with sem:
                by_index[idx] = await self.get_span(service_id, cstart, cend)
            done_days += (cend - cstart).days + 1
            if progress:
                progress(min(done_days, total_days), total_days, cend)

        await asyncio.gather(*(fetch(i, s, e) for i, (s, e) in enumerate(chunks)))

        intervals = [iv for i in range(len(chunks)) for iv in by_index.get(i, [])]
        intervals.sort(key=lambda iv: iv["timestamp"])
        return intervals

    async def close(self):
        proc, self._proc = self._proc, None
        self._logged_in = False
        if proc is not None and proc.returncode is None:
            try:
                proc.stdin.write(b'{"op": "close"}\n')
                await proc.stdin.drain()
                proc.stdin.close()
                await asyncio.wait_for(proc.wait(), 5)
            except Exception:
                try:
                    proc.kill()
                    await proc.wait()
                except ProcessLookupError:
                    pass
        for task in (self._reader, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        self._reader = self._stderr_task = None
