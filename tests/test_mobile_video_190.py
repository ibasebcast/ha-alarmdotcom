"""Issue 190: mobile GetLiveVideoStream fallback for SkyBell live view."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.alarmdotcom.camera_api import AlarmCameraSession, summarize_website_stream
from custom_components.alarmdotcom.mobile_video import (
    first_webrtc_endpoint,
    mobile_device_id,
    parse_live_video_stream,
    parse_login_response,
    summarize_live_video_stream,
    webrtc_config_from_mobile,
)

SRTP_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
SRTP_XML = f"""
<lvsr ts="0" Resolution="640x480" StreamId="1">
  <vsel>
    <vsei st="1">
      <srtp vip="203.0.113.9" vp="5004" vck="{SRTP_KEY}"
            aip="203.0.113.9" ap="5006" ack="{SRTP_KEY}" sdp=""/>
    </vsei>
  </vsel>
</lvsr>
"""

RTSP_XML = """
<lvsr ts="0">
  <vsel>
    <vsei st="0">
      <rtsp rtspurl="rtsp://cam.example/live" csda="false" bfmrs="200"/>
    </vsei>
  </vsel>
</lvsr>
"""

WEBRTC_XML = """
<lvsr TokenStatus="0">
  <vsel>
    <vsei st="3">
      <webrtc SignalingServerUrl="wss://sig.example/ws"
              SignalingServerToken="sig-token"
              CameraAuthToken="cam-token"/>
    </vsei>
  </vsel>
</lvsr>
"""


def test_mobile_device_id_uses_website_camera_prefix():
    """Website camera IDs carry the APK DeviceId before the channel suffix."""
    assert mobile_device_id("108372547-2048") == 108372547
    assert mobile_device_id("system-2048") is None


def test_srtp_reply_is_summarized_and_not_played():
    """An SRTP mobile reply is logged by type and is not treated as WebRTC."""
    parsed = parse_live_video_stream(SRTP_XML)
    summary = summarize_live_video_stream(parsed)
    assert first_webrtc_endpoint(parsed) is None
    assert summary["ok"] is True
    assert summary["endpoints"] == [
        {"type": "srtp", "st": 1, "has_video_host": True, "has_video_key": True, "video_port": 5004}
    ]
    assert SRTP_KEY not in str(summary)
    assert "203.0.113.9" not in str(summary)


def test_parse_success_follows_apk_live_video_flags():
    """Live-video playback follows the APK he/s/ts success markers."""
    missing_ts = parse_live_video_stream(
        '<lvsr s="true"><vsel><vsei st="3"><webrtc SignalingServerUrl="wss://sig.example/ws" '
        'SignalingServerToken="sig-token" CameraAuthToken="cam-token"/></vsei></vsel></lvsr>'
    )
    error = parse_live_video_stream(
        '<lvsr ts="0" he="true"><vsel><vsei st="3"><webrtc SignalingServerUrl="wss://sig.example/ws" '
        'SignalingServerToken="sig-token" CameraAuthToken="cam-token"/></vsei></vsel></lvsr>'
    )
    assert first_webrtc_endpoint(missing_ts)["type"] == "webrtc"
    assert first_webrtc_endpoint(error) is None


def test_login_response_requires_apk_success_result():
    """Mobile login follows the APK login-result and client-version checks."""
    parsed = parse_login_response('<lalr st="SESSION" slt="SLT" dcid="123" lr="2" cvs="0"/>')
    assert parsed["session_token"] == "SESSION"
    assert parsed["customer_id"] == 123
    try:
        parse_login_response('<lalr st="SESSION" lr="1" cvs="0"/>')
    except ValueError:
        pass
    else:
        raise AssertionError("rejected login result was accepted")


def test_rtsp_reply_is_summarized_and_webrtc_maps_to_card_fields():
    """RTSP stays diagnostic-only, and WebRTC maps onto the existing card fields."""
    rtsp = parse_live_video_stream(RTSP_XML)
    webrtc = first_webrtc_endpoint(parse_live_video_stream(WEBRTC_XML))
    summary = summarize_live_video_stream(rtsp)
    assert first_webrtc_endpoint(rtsp) is None
    assert summary["endpoints"] == [{"type": "rtsp", "st": 0, "has_rtsp_url": True}]
    assert "rtsp://cam.example/live" not in str(summary)
    config = webrtc_config_from_mobile(webrtc)
    assert config["streamType"] == "endToEnd"
    assert config["signallingServerUrl"] == "wss://sig.example/ws"
    assert config["cameraAuthToken"] == "cam-token"


def test_website_stream_summary_omits_credentials():
    """Website stream logging keeps transport facts and drops credentials."""
    summary = summarize_website_stream(
        {
            "data": {
                "attributes": {
                    "isMjpeg": False,
                    "janusGatewayUrl": "wss://example.test/janus",
                    "janusToken": "secret-janus",
                    "errorEnum": 0,
                }
            },
            "included": [{"type": "video/videoSources/endToEndWebrtcConnectionInfo", "attributes": {}}],
        }
    )
    assert summary["has_janus_gateway"] is True
    assert summary["has_janus_token"] is True
    assert "secret-janus" not in str(summary)
    assert "wss://example.test/janus" not in str(summary)


@pytest.mark.asyncio
async def test_empty_web_stream_uses_mobile_webrtc_source():
    """An empty website stream document falls back to a mobile WebRTC source."""
    session = AlarmCameraSession("test-user", session=MagicMock())
    response = MagicMock()
    response.json = AsyncMock(return_value={"data": {"attributes": {}}, "included": []})
    session.get = AsyncMock(return_value=response)
    session.get_mobile_stream_info = AsyncMock(
        return_value={
            "streamType": "endToEnd",
            "signallingServerUrl": "wss://sig.example/ws",
            "signallingServerToken": "sig-token",
            "cameraAuthToken": "cam-token",
        }
    )
    config = await session.get_stream_info("108372547-2048")
    assert config["streamType"] == "endToEnd"
    session.get_mobile_stream_info.assert_awaited_once()


@pytest.mark.asyncio
async def test_web_janus_stream_does_not_call_mobile():
    """A working website Janus document stays on the existing web path."""
    session = AlarmCameraSession("test-user", session=MagicMock())
    response = MagicMock()
    response.json = AsyncMock(
        return_value={
            "data": {
                "attributes": {
                    "janusGatewayUrl": "wss://example.test/janus",
                    "janusToken": "synthetic",
                }
            },
            "included": [],
        }
    )
    session.get = AsyncMock(return_value=response)
    session.get_mobile_stream_info = AsyncMock(return_value={"streamType": "endToEnd"})
    config = await session.get_stream_info("108372547-2048")
    assert config["streamType"] == "janus"
    session.get_mobile_stream_info.assert_not_called()
