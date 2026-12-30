"""Republish Alarm.com mobile SRTP/RTSP as local H.264 RTSP without transcoding."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import socket
import tempfile

_LOGGER = logging.getLogger(__name__)

_CRYPTO_SUITE = "AES_CM_128_HMAC_SHA1_80"
_SRTP_KEY_LEN = 30


def _valid_srtp_key(key: str) -> bool:
    try:
        return len(base64.b64decode(key, validate=True)) == _SRTP_KEY_LEN
    except (ValueError, TypeError):
        return False


def build_srtp_sdp(endpoint: dict) -> str:
    """Build a local-listen SDP for the APK SRTP video endpoint."""
    port = int(endpoint.get("vp") or 5004)
    key = endpoint.get("vck") or ""
    remote = endpoint.get("vip") or ""
    rtcp_line = f"a=rtcp:{port + 1}"
    if remote and remote != "-1":
        rtcp_line = f"a=rtcp:{port + 1} IN IP4 {remote}"
    return (
        "v=0\n"
        "o=- 0 0 IN IP4 0.0.0.0\n"
        "s=Alarm.com\n"
        "c=IN IP4 0.0.0.0\n"
        "t=0 0\n"
        f"m=video {port} RTP/SAVP 96\n"
        "a=rtpmap:96 H264/90000\n"
        f"{rtcp_line}\n"
        f"a=crypto:1 {_CRYPTO_SUITE} inline:{key}\n"
    )


class NativeH264Relay:
    """Run ffmpeg with H.264 copy to a localhost RTSP listener."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._sdp_path: str | None = None
        self._lock = asyncio.Lock()
        self._rtsp_url: str | None = None
        self._port: int | None = None

    @property
    def running(self) -> bool:
        """Return whether ffmpeg is still publishing."""
        return self._proc is not None and self._proc.returncode is None

    @property
    def rtsp_url(self) -> str | None:
        """Return the localhost RTSP URL when the relay is active."""
        return self._rtsp_url

    async def stop(self) -> None:
        """Stop ffmpeg and clear the publish URL."""
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._rtsp_url = None
        if proc is not None and proc.returncode is None:
            proc.kill()
            with contextlib.suppress(TimeoutError, ProcessLookupError):
                await asyncio.wait_for(proc.wait(), timeout=5)
        if self._sdp_path:
            with contextlib.suppress(OSError):
                os.unlink(self._sdp_path)
            self._sdp_path = None

    def _allocate_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    async def _start_listen_ffmpeg(self, input_args: list[str]) -> None:
        port = self._allocate_port()
        self._port = port
        self._rtsp_url = f"rtsp://127.0.0.1:{port}/live"
        args = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            *input_args,
            "-an",
            "-c:v",
            "copy",
            "-bsf:v",
            "dump_extra",
            "-f",
            "rtsp",
            "-rtsp_flags",
            "listen",
            self._rtsp_url,
        ]
        self._proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.sleep(0.5)
        if self._proc.returncode is not None:
            stderr = ""
            if self._proc.stderr:
                stderr = (await self._proc.stderr.read()).decode("utf-8", errors="replace")
            self._proc = None
            self._rtsp_url = None
            raise RuntimeError(f"ffmpeg native relay failed: {stderr[:200]}")

    async def _punch_rtcp(self, endpoint: dict) -> None:
        host = endpoint.get("vip") or ""
        if not host or host == "-1":
            return
        port = int(endpoint.get("vp") or 5004) + 1
        packet = b"\x80\xc9\x00\x01\x00\x00\x00\x00"
        with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(packet, (host, port))


class SrtpH264Relay(NativeH264Relay):
    """Decrypt APK SRTP and republish it as local H.264 RTSP."""

    async def start(self, endpoint: dict) -> None:
        """Start the SRTP receive relay for one mobile endpoint."""
        key = endpoint.get("vck") or ""
        if not _valid_srtp_key(key):
            raise ValueError("SRTP video key is not a 30-byte master key and salt")
        async with self._lock:
            await self._stop_locked()
            handle, path = tempfile.mkstemp(prefix="adc-srtp-", suffix=".sdp")
            with os.fdopen(handle, "w", encoding="utf-8") as sdp_file:
                sdp_file.write(build_srtp_sdp(endpoint))
            self._sdp_path = path
            await self._start_listen_ffmpeg(
                [
                    "-protocol_whitelist",
                    "file,udp,rtp,crypto",
                    "-i",
                    path,
                ]
            )
        await self._punch_rtcp(endpoint)


class RtspH264Relay(NativeH264Relay):
    """Remux a mobile RTSP URL to a localhost H.264 RTSP listener."""

    async def start(self, url: str) -> None:
        """Start the RTSP remux relay."""
        if not url:
            raise ValueError("RTSP URL is empty")
        async with self._lock:
            await self._stop_locked()
            await self._start_listen_ffmpeg(
                [
                    "-rtsp_transport",
                    "tcp",
                    "-i",
                    url,
                ]
            )
