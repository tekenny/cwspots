import asyncio
import json
import logging
import os
import time
from typing import Awaitable, Callable
from aiohttp import web
import websockets
from websockets.server import serve

from rbn_client import RBNClient, RBN_HOST, RBN_PORT
from dxcc import DXCCLookup
from spots import Spot, SpotBuffer

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
logger = logging.getLogger(__name__)

# --- Config ---
CALLSIGN   = os.environ.get("RBN_CALLSIGN", "YOURCALL")
RBN_SOURCE = os.environ.get("RBN_SOURCE", "reversebeacon").strip().lower()
HTTP_PORT  = int(os.environ.get("PORT", 8080))
WS_PORT    = int(os.environ.get("WS_PORT", 8081))
WEB_DIR    = os.path.join(os.path.dirname(__file__), "web")
SEND_TIMEOUT = 10
MAX_CLIENTS = 100
MAX_FILTER_BYTES = 64 * 1024
MAX_PENDING_SENDS_PER_CLIENT = 4

# --- Shared state ---
dxcc       = DXCCLookup(os.environ.get("CTY_FILE", "cty.dat"))
buffer     = SpotBuffer(window_seconds=600)
clients: set[websockets.WebSocketServerProtocol] = set()
pending_sends: dict[asyncio.Task, websockets.WebSocketServerProtocol] = {}
pending_counts: dict[websockets.WebSocketServerProtocol, int] = {}
last_spot_time: float | None = None


def create_rbn_clients(
    callsign: str,
    on_spot: Callable[[Spot], Awaitable[None]],
    source: str = RBN_SOURCE,
) -> list[RBNClient]:
    endpoints = {
        "reversebeacon": (RBN_HOST, RBN_PORT),
        "telegraphy": ("rbn.telegraphy.de", 7000),
    }
    if source == "both":
        selected = list(endpoints.values())
    elif source in endpoints:
        selected = [endpoints[source]]
    else:
        choices = ", ".join((*endpoints, "both"))
        raise ValueError(f"Invalid RBN_SOURCE {source!r}; choose one of: {choices}")
    return [
        RBNClient(callsign=callsign, on_spot=on_spot, host=host, port=port)
        for host, port in selected
    ]


def enrich(spot: Spot) -> Spot:
    spot.spotter_continent = dxcc.continent(spot.spotter)
    spot.dx_continent      = dxcc.continent(spot.dx)
    entity                 = dxcc.lookup(spot.dx)
    spot.dx_entity         = entity.name if entity else None
    spotter_entity         = dxcc.lookup(spot.spotter)
    if spotter_entity:
        spot.spotter_lat = spotter_entity.lat
        spot.spotter_lon = spotter_entity.lon
    return spot


def spot_matches(spot: Spot, filters: dict) -> bool:
    """Return True if spot passes all client filters."""
    if not isinstance(filters, dict):
        filters = {}
    try:
        wpm_min = int(filters.get("wpm_min", 0))
        wpm_max = int(filters.get("wpm_max", 99))
    except (TypeError, ValueError):
        wpm_min, wpm_max = 0, 99
    if not (wpm_min <= spot.wpm <= wpm_max):
        return False
    try:
        bands = [int(b) for b in filters.get("bands", [])]
    except (TypeError, ValueError):
        bands = []
    if bands and spot.band_m not in bands:
        return False
    continents_dx = filters.get("continents_dx", [])
    if not isinstance(continents_dx, (list, tuple, set)):
        continents_dx = []
    if continents_dx and spot.dx_continent not in continents_dx:
        return False
    continents_spotter = filters.get("continents_spotter", [])
    if not isinstance(continents_spotter, (list, tuple, set)):
        continents_spotter = []
    if continents_spotter and spot.spotter_continent not in continents_spotter:
        return False
    try:
        snr_min = int(filters.get("snr_min", -99))
    except (TypeError, ValueError):
        snr_min = -99
    if spot.snr_db < snr_min:
        return False
    modes = filters.get("modes", [])
    if not isinstance(modes, (list, tuple, set)):
        modes = []
    if modes and spot.mode not in modes:
        return False
    beacon_filter = filters.get("beacon", "both")
    if beacon_filter != "both":
        is_beacon = spot.dx.endswith("/B")
        if beacon_filter == "beacons" and not is_beacon:
            return False
        if beacon_filter == "non-beacons" and is_beacon:
            return False
    return True


async def on_spot(spot: Spot) -> None:
    global last_spot_time
    spot = enrich(spot)
    buffer.add(spot)
    last_spot_time = time.time()

    if not clients:
        return

    msg = json.dumps({"type": "spot", "data": spot.to_dict()})
    for ws in clients.copy():
        filters = getattr(ws, "filters", {})
        if spot_matches(spot, filters):
            if pending_counts.get(ws, 0) >= MAX_PENDING_SENDS_PER_CLIENT:
                continue
            task = asyncio.create_task(_send_spot(ws, msg))
            pending_sends[task] = ws
            pending_counts[ws] = pending_counts.get(ws, 0) + 1
            task.add_done_callback(_finish_send)


async def _send_spot(ws, msg: str) -> bool:
    try:
        await asyncio.wait_for(ws.send(msg), timeout=SEND_TIMEOUT)
    except BaseException:
        return False
    return True


def _finish_send(task: asyncio.Task) -> None:
    ws = pending_sends.pop(task, None)
    if ws is not None:
        count = pending_counts.get(ws, 1) - 1
        if count:
            pending_counts[ws] = count
        else:
            pending_counts.pop(ws, None)
    try:
        success = task.result()
    except BaseException:
        success = False
    if ws is not None and not success:
        clients.discard(ws)


async def ws_handler(ws: websockets.WebSocketServerProtocol) -> None:
    if len(clients) >= MAX_CLIENTS:
        await ws.close(code=1013, reason="server is at capacity")
        return
    ws.filters = {}
    clients.add(ws)
    remote = ws.remote_address
    logger.info(f"WS client connected: {remote}  total={len(clients)}")

    try:
        # Send recent buffered spots immediately on connect
        recent = buffer.recent(since=time.time() - 600)
        for spot in recent:
            if spot_matches(spot, ws.filters):
                await asyncio.wait_for(
                    ws.send(json.dumps({"type": "spot", "data": spot.to_dict()})),
                    timeout=SEND_TIMEOUT,
                )
        async for message in ws:
            try:
                if len(message) > MAX_FILTER_BYTES:
                    continue
                msg = json.loads(message)
                if isinstance(msg, dict) and msg.get("type") == "ping":
                    # Answer the client's keepalive.
                    #
                    # The page closes the socket after three minutes with no
                    # message received, and it pings every 45 s expecting that
                    # to prove the link is alive. Nothing here ever replied, so
                    # on a quiet band -- no spots to send -- the silence looked
                    # identical to a dead server: the client tore the socket
                    # down and reconnected every three minutes, and each
                    # reconnect resends its filters, which makes this handler
                    # emit a "clear" and replay the buffer. The spot list
                    # visibly blanked and repopulated on a loop, precisely when
                    # the operator was watching for something rare.
                    #
                    # The client stamps lastMsgTime on *any* message, so a pong
                    # it otherwise ignores is enough; no page change is needed.
                    await asyncio.wait_for(
                        ws.send(json.dumps({"type": "pong"})), timeout=SEND_TIMEOUT
                    )
                    continue
                if isinstance(msg, dict) and msg.get("type") == "filter":
                    filters = msg.get("filters", {})
                    ws.filters = filters if isinstance(filters, dict) else {}
                    logger.info(f"Client {remote} set filters: {ws.filters}")
                    # Resend buffer with new filters applied
                    await ws.send(json.dumps({"type": "clear"}))
                    recent = buffer.recent(since=time.time() - 600)
                    for spot in recent:
                        if spot_matches(spot, ws.filters):
                            await asyncio.wait_for(
                                ws.send(json.dumps({"type": "spot", "data": spot.to_dict()})),
                                timeout=SEND_TIMEOUT,
                            )
            except (json.JSONDecodeError, TypeError):
                pass
    except (websockets.ConnectionClosed, asyncio.TimeoutError):
        pass
    finally:
        clients.discard(ws)
        pending_counts.pop(ws, None)
        for task, task_ws in list(pending_sends.items()):
            if task_ws is ws:
                task.cancel()
        logger.info(f"WS client disconnected: {remote}  total={len(clients)}")



async def index_handler(request):
    return web.FileResponse(os.path.join(WEB_DIR, "index.html"))


async def ws_proxy_handler(request):
    client = web.WebSocketResponse(max_msg_size=MAX_FILTER_BYTES)
    await client.prepare(request)

    try:
        async with websockets.connect(
            f"ws://127.0.0.1:{WS_PORT}",
            max_size=MAX_FILTER_BYTES,
            max_queue=16,
        ) as upstream:
            async def forward_to_upstream():
                async for message in client:
                    if message.type == web.WSMsgType.TEXT:
                        await upstream.send(message.data)
                    elif message.type == web.WSMsgType.BINARY:
                        await upstream.send(message.data)
                    elif message.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED):
                        return
                    elif message.type == web.WSMsgType.ERROR:
                        raise client.exception() or RuntimeError("WebSocket client error")

            async def forward_to_client():
                async for message in upstream:
                    if isinstance(message, str):
                        await client.send_str(message)
                    else:
                        await client.send_bytes(message)

            tasks = {
                asyncio.create_task(forward_to_upstream()),
                asyncio.create_task(forward_to_client()),
            }
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, websockets.ConnectionClosed):
                    continue
                if isinstance(result, BaseException) and not isinstance(
                    result, asyncio.CancelledError
                ):
                    logger.warning(f"WebSocket proxy error: {result}")
    except (OSError, websockets.WebSocketException) as e:
        logger.warning(f"WebSocket proxy connection error: {e}")
    finally:
        if not client.closed:
            await client.close()
    return client


async def health_handler(request):
    return web.json_response({
        "status": "ok",
        "clients": len(clients),
        "last_spot": last_spot_time,
    })

async def main():
    if CALLSIGN == "YOURCALL":
        raise RuntimeError("Set RBN_CALLSIGN environment variable before starting")

    logger.info(f"Starting CW Spotter  callsign={CALLSIGN}  "
                f"http=:{HTTP_PORT}  ws=:{WS_PORT}")

    # HTTP server for static files
    app = web.Application()
    app.router.add_get("/", index_handler)
    app.router.add_get("/ws", ws_proxy_handler)
    app.router.add_get("/healthz", health_handler)
    app.router.add_static("/", WEB_DIR, show_index=False)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", HTTP_PORT)
    await site.start()
    logger.info(f"HTTP server running on port {HTTP_PORT}")

    # WebSocket server
    ws_server = await serve(
        ws_handler, "127.0.0.1", WS_PORT,
        max_size=MAX_FILTER_BYTES, max_queue=16,
    )
    logger.info(f"WebSocket server running on port {WS_PORT}")

    # RBN client
    rbn_clients = create_rbn_clients(CALLSIGN, on_spot)
    try:
        await asyncio.gather(
            *(client.run() for client in rbn_clients),
            ws_server.wait_closed(),
        )
    finally:
        ws_server.close()
        await ws_server.wait_closed()
        for task in list(pending_sends):
            task.cancel()
        if pending_sends:
            await asyncio.gather(*pending_sends, return_exceptions=True)
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
