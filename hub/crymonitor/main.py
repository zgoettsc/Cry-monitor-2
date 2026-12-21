"""Hub entry point: UDP listener, analysis thread, API, and network discovery
in one process (one systemd unit)."""

from __future__ import annotations

import asyncio
import logging
import socket
from typing import Optional

import uvicorn

from .api.app import create_app
from .config import VERSION, settings
from .db import User, ensure_hub_id, get_setting, init_db, session
from .detect.classifier import load_class_names
from .pipeline import Pipeline
from .protocol import AudioPacket, Heartbeat, parse
from .push.base import ApnsSender

log = logging.getLogger("crymonitor")
SERVICE = "_crymonitor._tcp.local."


class UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, pipeline: Pipeline) -> None:
        self.pipeline = pipeline

    def datagram_received(self, data: bytes, addr) -> None:
        pkt = parse(data)
        if isinstance(pkt, AudioPacket):
            self.pipeline.on_audio(pkt)
        elif isinstance(pkt, Heartbeat):
            self.pipeline.on_heartbeat(pkt, addr[0])


def _lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


async def advertise():
    """Announce the hub on the home network so the app and monitors find it."""
    try:
        from zeroconf import ServiceInfo
        from zeroconf.asyncio import AsyncZeroconf
    except ImportError:
        log.warning("zeroconf not installed; the hub will not be discoverable")
        return None
    with session() as s:
        hub_id = get_setting(s, "hub_id", "wren")
        claimed = s.query(User).count() > 0
    info = ServiceInfo(
        SERVICE, f"Wren-{hub_id}.{SERVICE}", addresses=[socket.inet_aton(_lan_ip())],
        port=settings.api_port,
        properties={"id": hub_id, "v": VERSION, "udp": str(settings.udp_port),
                    "claimed": "1" if claimed else "0"},
        server=f"wren-{hub_id}.local.",
    )
    zc = AsyncZeroconf()
    await zc.async_register_service(info)
    return zc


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
    loop = asyncio.get_running_loop()
    await loop.create_datagram_endpoint(lambda: UdpProtocol(pipeline),
                                        local_addr=("0.0.0.0", settings.udp_port))
    with session() as s:
        ensure_hub_id(s)
    zc = await advertise()
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=settings.api_port, log_level="warning"))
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
