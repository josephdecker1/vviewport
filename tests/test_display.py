from vviewport.apisource import ProtectApi
from vviewport.config import ApiSourceConfig, DisplayConfig
from vviewport.display import plan
from vviewport.mgmt import reorder_hosts

from fake_controller import CAM_A, CAM_B, CAM_C, camera, configure_body


def test_single_tile_gets_best_stream_the_pi_can_decode():
    body = configure_body(layout=1)
    p = plan(body, 1920, 1080, DisplayConfig())
    # Layout 1 slot 0 wants High (preferHq), but 2688x1512 is over the Pi 3 limit, so Medium.
    assert p[0].channel == 1 and p[0].audio is True


def test_no_limit_box_gets_high():
    p = plan(configure_body(layout=1), 1920, 1080, DisplayConfig(max_stream_pixels=0, decode_budget=0))
    assert p[0].channel == 0


def test_budget_blanks_tiles_when_low_is_still_too_much():
    body = configure_body(layout=16)
    body["liveview"]["slots"] = [{"cameras": [CAM_A]} for _ in range(16)]
    p = plan(body, 1920, 1080, DisplayConfig())
    live = [x for x in p if x.channel is not None]
    assert all(x.channel == 2 for x in live)
    assert len(live) == 9  # 9 x 640x360x30 fits in 1080p30; the rest are blank
    assert all(x.reason == "over decode budget" for x in p if x.channel is None)


def wall(layout, width, height, fps=5):
    """One camera in all tiles, with a stream of this size, and Low with 640x360."""
    body = configure_body(layout=layout)
    body["cameras"] = [camera(CAM_A, "A")]
    body["cameras"][0]["channels"] = [{"id": i, "enabled": True, "width": w, "height": h, "fps": fps}
                                      for i, (w, h) in enumerate([(width, height), (width, height), (640, 360)])]
    body["liveview"]["slots"] = [{"cameras": [CAM_A]} for _ in range(layout)]
    return body


def test_the_display_chip_has_room_for_nine_tiles():
    p = plan(wall(16, 640, 360), 1920, 1080, DisplayConfig(max_tiles=9))
    assert [x.channel is not None for x in p] == [True] * 9 + [False] * 7
    assert p[9].reason == "the display chip has room for 9 tiles"


def test_pictures_that_are_too_wide_for_the_display_chip_get_smaller():
    """Nine tiles with 944 pixels are 8,496 in one line. With eight of them on Low it is 6,064."""
    p = plan(wall(9, 944, 720), 1920, 1080, DisplayConfig(max_line=6144, quality="high"))
    assert sum(x.channel == 2 for x in p) == 8 and all(x.channel is not None for x in p)
    # A picture that shrinks to less than two thirds takes only the width of its tile.
    p = plan(wall(9, 1920, 1080), 1920, 1080, DisplayConfig(max_line=6144, quality="high", decode_budget=0))
    assert [x.channel for x in p] == [0] * 9
    p = plan(wall(9, 640, 360), 1920, 1080, DisplayConfig(max_line=3000))
    assert sum(x.channel is not None for x in p) == 4
    assert {x.reason for x in p if x.channel is None} == {"all pictures together are too wide for the display chip"}


def test_h265_skip():
    body = configure_body(layout=2)
    body["cameras"] = [camera(CAM_A, "A", codec="h265"), camera(CAM_B, "B")]
    body["liveview"]["slots"] = [{"cameras": [CAM_A]}, {"cameras": [CAM_B]}]
    p = plan(body, 1920, 1080, DisplayConfig(h265="skip"))
    assert p[0].channel is None and p[0].reason == "H.265 skipped" and p[1].channel is not None


def test_unknown_camera_and_empty_slot():
    body = configure_body(layout=4)
    body["liveview"]["slots"][0]["cameras"] = ["nope"]
    p = plan(body, 1920, 1080, DisplayConfig())
    assert p[0].channel is None and p[3].reason == "empty slot"


def test_reorder_hosts_puts_caller_first():
    assert reorder_hosts(["8.8.8.8:7442", "10.0.0.5:7442", "192.168.1.2:7442"], "192.168.1.2") == \
        ["192.168.1.2:7442", "10.0.0.5:7442", "8.8.8.8:7442"]


def test_api_mode_builds_rtsp_urls(tmp_path):
    pw = tmp_path / "pw"
    pw.write_text("x")
    api = ProtectApi(ApiSourceConfig(host="10.0.0.1", username="u", password_file=str(pw)), rtsps=False)
    cam = camera(CAM_C, "Yard")
    cam["channels"][1].update(isRtspEnabled=True, rtspAlias="ALIAS1")
    cam["channels"][2].update(isRtspEnabled=True, rtspAlias="ALIAS2")
    boot = {"authUserId": "me", "cameras": [cam], "liveviews": [
        {"name": "Other", "isDefault": True, "owner": "x", "layout": 1, "slots": []},
        {"name": "Mine", "isDefault": True, "owner": "me", "layout": 1, "slots": [{"cameras": [CAM_C]}]}]}
    conf = api.build(boot)
    assert conf["liveview"]["name"] == "Mine"
    assert api.url(CAM_C, 0) == "rtsp://10.0.0.1:7447/ALIAS1"  # High not shared over RTSP; nearest lower
    assert api.url(CAM_C, 2) == "rtsp://10.0.0.1:7447/ALIAS2"
