"""Hub entry point: UDP listener, analysis thread, API, and network discovery
in one process (one systemd unit)."""

from __future__ import annotations

import asyncio
import logging
import socket
from typing import Optional

import uvicorn

from . import diagnostics  # noqa: F401  (records when the hub program started)
from .api.app import create_app
from .config import VERSION, settings
from .db import User, ensure_hub_id, get_setting, init_db, session
from .detect.classifier import load_class_names
from .pipeline import Pipeline
from .protocol import ACK, AudioPacket, Heartbeat, parse
from .push.base import ApnsSender

log = logging.getLogger("crymonitor")
SERVICE = "_crymonitor._tcp.local."


class UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, pipeline: Pipeline) -> None:
        self.pipeline = pipeline

        self.transport = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        pkt = parse(data)
        if isinstance(pkt, AudioPacket):
            self.pipeline.on_audio(pkt)
        elif isinstance(pkt, Heartbeat):
            self.pipeline.on_heartbeat(pkt, addr[0])
            # Answer, so the monitor knows it is being heard. One that stops
            # getting answers reconnects and looks for the hub again.
            if self.transport is not None:
                try:
                    self.transport.sendto(ACK, addr)
                except OSError:
                    pass


def _lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def pick_addresses(found: list[tuple[str, str]]) -> list[str]:
    """Which addresses to hand out, from (interface, address) pairs.

    A hub on a cable usually has WiFi up as well, so it has two addresses. Hand
    out only the cabled one: a monitor given the WiFi address sends a room's
    audio over the hub's own WiFi link, which is the weaker path and has left
    rooms unheard for hours."""
    wired = [ip for name, ip in found if name.startswith(("eth", "en"))]
    return sorted(set(wired or [ip for _, ip in found]))


def _lan_ips() -> list[str]:
    """The address(es) the hub announces on the home network."""
    found: list[tuple[str, str]] = []
    try:
        import subprocess
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             capture_output=True, text=True, timeout=3).stdout
        for line in out.splitlines():
            parts = line.split()
            if "inet" in parts and len(parts) > 1:
                found.append((parts[1], parts[parts.index("inet") + 1].split("/")[0]))
    except Exception:  # noqa: BLE001
        pass
    ips = pick_addresses(found)
    if not ips:
        ip = _lan_ip()
        if ip != "127.0.0.1":
            ips = [ip]
    return ips


def _hub_identity() -> tuple[str, bool]:
    with session() as s:
        return get_setting(s, "hub_id", "wren"), s.query(User).count() > 0


def _service_info(ips: list[str], hub_id: str, claimed: bool):
    from zeroconf import ServiceInfo
    return ServiceInfo(
        SERVICE, f"Wren-{hub_id}.{SERVICE}", addresses=[socket.inet_aton(ip) for ip in ips],
        port=settings.api_port,
        properties={"id": hub_id, "v": VERSION, "udp": str(settings.udp_port),
                    "claimed": "1" if claimed else "0"},
        server=f"wren-{hub_id}.local.",
    )


async def advertise():
    """Announce the hub on the home network so the app and monitors find it."""
    try:
        from zeroconf.asyncio import AsyncZeroconf
    except ImportError:
        log.warning("zeroconf not installed; the hub will not be discoverable")
        return None
    zc = AsyncZeroconf()
    ips = _lan_ips()
    await zc.async_register_service(_service_info(ips, *_hub_identity()))
    asyncio.get_running_loop().create_task(_keep_address_current(zc, ips))
    return zc


async def _keep_address_current(zc, ips: list[str]) -> None:
    """The hub's address can change (router hands out a new one, cable or WiFi
    drops). Announce the new one, or the app and monitors keep calling the old."""
    while True:
        await asyncio.sleep(30)
        try:
            now = _lan_ips()
            if now and now != ips:
                await zc.async_update_service(_service_info(now, *_hub_identity()))
                log.info("Hub address changed; announced the new one")
                ips = now
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("Could not re-announce the hub address: %s", type(e).__name__)


def load_embedder():
    try:
        from .detect.classifier import YamnetEmbedder
        return YamnetEmbedder()
    except Exception as e:  # noqa: BLE001
        log.error("Sound model not available (%s). Events will be logged without a class.", e)
        return None


async def serve() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()
    embedder = load_embedder()
    names = load_class_names(settings.models_dir / "yamnet_class_map.csv")
    pipeline = Pipeline(embedder, names, ApnsSender())
    pipeline.refresh()
    pipeline.start()
    app = create_app(pipeline)
    import threading
    threading.Thread(target=app.state.retrain_after_update, name="retrain", daemon=True).start()
    loop = asyncio.get_running_loop()
    await loop.create_datagram_endpoint(lambda: UdpProtocol(pipeline),
                                        local_addr=("0.0.0.0", settings.udp_port))
    with session() as s:
        ensure_hub_id(s)
    zc = await advertise()
    # timeout_graceful_shutdown: an open Listen session must not block a restart.
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=settings.api_port, log_level="warning",
                                           timeout_graceful_shutdown=3))
    log.info("Wren hub %s listening: api :%d, audio udp :%d", VERSION, settings.api_port, settings.udp_port)
    try:
        await server.serve()
    finally:
        pipeline.stop()
        if zc:
            await zc.async_close()


def main() -> None:
    asyncio.run(serve())


if __name__ == "__main__":
    main()
