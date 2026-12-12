import asyncio

import pytest

from vviewport import piscreen
from vviewport.apisource import ProtectApi
from vviewport.config import ApiSourceConfig, DisplayConfig
from vviewport.display import TilePlan, Wall, line_cost, membus_cost, plan
from vviewport.layouts import Tile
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


def home(offline=("C2", "Wyze 2")):
    """The cameras and the live view of a real console on 2026-12-11, as Protect sent them. C2 and Wyze 2 were
    offline. Protect's list for Wyze 2 was not read, so it has the streams of Wyze 1 here."""
    def cam(cid, name, *streams):
        c = camera(cid, name)
        c["channels"] = [{"id": i, "enabled": True, "width": w, "height": h, "fps": 30.0} for i, (w, h) in enumerate(streams)]
        c["isConnected"] = name not in offline
        return c
    body = configure_body(layout=6)
    body["cameras"] = [cam("c1", "C1", (3840, 2160), (1280, 720), (640, 360)),
                       cam("c2", "C2", (3840, 2160), (1280, 720), (640, 360)),
                       cam("door", "Doorbell", (1600, 1200), (960, 720), (480, 360)),
                       cam("base", "Wyze 1", (1920, 1080), (1920, 1080), (640, 360)),
                       cam("back", "Wyze 2", (1920, 1080), (1920, 1080), (640, 360))]
    body["liveview"]["slots"] = [{"cameras": [c] if c else []} for c in ("c1", "c2", "door", None, "base", "back")]
    return body


def pi(tiles=9, hz=60, **kw):
    """The settings that a Pi Zero to 3 runs with, set the way piscreen sets them after vvplay's first line."""
    cfg = DisplayConfig(width=1920, height=1080, **kw)
    piscreen.limits(cfg, tiles, hz)
    return cfg


def test_in_the_view_of_2026_12_11_the_doorbell_gets_its_sharper_stream():
    """C1 fills the big tile with 1280x720, the largest stream the decoder takes. The two offline cameras take no room
    from the decoder, so the Doorbell gets 960x720 at 1.2 Mbit/s instead of 480x360 at 0.2 Mbit/s. Wyze 1 stays
    small, because its next stream is 1920x1080 at 30 pictures a second: all of the decoder."""
    assert [x.channel for x in plan(home(), 1920, 1080, pi())] == [1, 2, 1, None, 2, 2]


def test_with_every_camera_online_the_doorbell_keeps_its_small_stream():
    assert [x.channel for x in plan(home(offline=()), 1920, 1080, pi())] == [1, 2, 2, None, 2, 2]


def test_the_mac_window_keeps_the_stream_that_fits_the_tile():
    assert [x.channel for x in plan(home(), 1920, 1080, DisplayConfig())] == [1, 2, 2, None, 2, 2]


def test_the_display_chip_reads_what_the_driver_counts():
    """vc4_plane_calc_load() for the Doorbell's 960x720 in a 638x358 tile. The picture is 358 high on the screen, so the
    brightness plane is read 3 times (720 / 358, rounded up) and the color plane twice, at each refresh."""
    p = TilePlan(tile=Tile(0, 0, 0, 638, 358), cameras=["door"], channel=1)
    cams = {c["id"]: c for c in home()["cameras"]}
    assert membus_cost(p, cams, 60) == (960 * 720 * 3 + 480 * 360 * 2 * 2) * 60 == 165_888_000
    assert membus_cost(TilePlan(tile=Tile(0, 0, 0, 638, 358), cameras=["c2"], channel=1), cams, 60) == 0  # offline
    # C1's 1280x720 in the tall tile of layout 3 is 539 lines high, not 1078, so it is read twice.
    tall = TilePlan(tile=Tile(0, 0, 0, 958, 1078), cameras=["c1"], channel=1)
    assert membus_cost(tall, cams, 60) == (1280 * 720 * 2 + 640 * 360 * 1 * 2) * 60
    # The names on the screen are layers too: nine of them, up to 32 rows of 2 bytes as wide as the screen.
    assert pi().max_membus == piscreen.MEMBUS - 9 * 1920 * 32 * 2 * 60


def test_sharper_streams_stop_where_the_display_chip_could_not_read_them_in_time():
    """Nine tiles of a camera with 2 pictures a second: the decoder has room for nine 1920x1080 streams, the display chip
    does not. The driver refuses a screen that needs more than 1.5 GiB a second (vc4_load_tracker_atomic_check)."""
    body = wall(9, 1920, 1080, fps=2)
    cfg = pi()
    p = plan(body, 1920, 1080, cfg)
    cams = {c["id"]: c for c in body["cameras"]}
    assert 0 < sum(x.channel < 2 for x in p) < 9
    assert sum(membus_cost(x, cams, 60) for x in p) <= cfg.max_membus
    cfg.max_membus = 10 ** 12  # no real limit
    assert [x.channel for x in plan(body, 1920, 1080, cfg)] == [0] * 9


def test_vvplay_says_the_refresh_of_the_screen():
    """A screen at 75 refreshes a second makes the display chip read more, so fewer tiles get a sharper stream."""
    body = wall(9, 1920, 1080, fps=2)
    at = {hz: sum(x.channel < 2 for x in plan(body, 1920, 1080, pi(hz=hz))) for hz in (60, 75)}
    assert at[75] < at[60]


class Quiet:
    """A player whose stream never ends. It gets no answer from a camera in `dead`. `open` counts its open players."""
    def __init__(self, dead=(), open_=None):
        self.dead, self.open_ = dead, open_ if open_ is not None else []
    async def open(self): self.open_.append(self)
    async def load(self, url, **kw):
        if url.split("/")[3] in self.dead:
            raise OSError("no answer in 10 seconds")
    async def ended(self): await asyncio.Event().wait()
    async def set_volume(self, volume): pass
    async def close(self):
        if self in self.open_:
            self.open_.remove(self)


async def answer(cam, channel):
    return f"rtsp://camera/{cam}/{channel}"


async def until(check, seconds=5.0):
    for _ in range(int(seconds / 0.01)):
        if check():
            return True
        await asyncio.sleep(0.01)
    return check()


@pytest.mark.asyncio
async def test_cameras_that_come_and_go_move_the_room_in_the_decoder():
    """Protect says isConnected on the updates channel. With C2 back the decoder would be full, more than the 89 % that
    was measured, so the Doorbell gets its small stream. When C2 goes again, the Doorbell is sharp again."""
    dead = {"c2", "back"}
    w = Wall(pi(), 1920, 1080, lambda tile: Quiet(dead), answer)
    await w.apply(home())
    channels = lambda: [x.channel for x in w.plans]  # noqa: E731
    assert channels() == [1, 2, 1, None, 2, 2]
    for cam, connected, want in (("c2", True, [1, 2, 2, None, 2, 2]), ("c2", False, [1, 2, 1, None, 2, 2]),
                                 ("back", True, [1, 2, 2, None, 2, 2])):
        w.camera_update(cam, {"isConnected": connected})
        assert await until(lambda: channels() == want and w.cameras[cam]["isConnected"] is connected), cam
    await w.clear()


@pytest.mark.asyncio
async def test_a_camera_whose_stream_starts_is_back_without_a_word_from_protect():
    """Nobody has seen Protect say that a camera is back. The tile knows it when the camera answers."""
    dead = {"c2", "back"}
    w = Wall(pi(), 1920, 1080, lambda tile: Quiet(dead), answer)
    await w.apply(home())
    assert [x.channel for x in w.plans] == [1, 2, 1, None, 2, 2]
    dead.discard("c2")  # the tile tries again after 2 seconds
    assert await until(lambda: [x.channel for x in w.plans] == [1, 2, 2, None, 2, 2])
    assert w.cameras["c2"]["isConnected"] is True
    await w.clear()


@pytest.mark.asyncio
async def test_a_new_view_from_protect_wins_over_a_plan_that_waits():
    """A camera update plans the tiles again a moment later. A view that Protect sends in that moment is not undone,
    and no tile plays twice."""
    open_ = []
    w = Wall(pi(), 1920, 1080, lambda tile: Quiet({"c2", "back"}, open_), answer)
    await w.apply(home())
    w.camera_update("base", {"isConnected": False})
    one = home()
    one["liveview"].update(layout=1, slots=[{"cameras": ["door"]}])
    await w.apply(one)
    await asyncio.sleep(0.2)
    assert [(x.cameras, x.channel) for x in w.plans] == [(["door"], 0)]
    assert len(w.runners) == 1 and len(open_) == 1
    await w.clear()


def test_a_tile_never_gets_a_stream_larger_than_the_decoder_takes():
    """Without a decode budget a tile sharpens as far as the display chip allows. A camera alone on the screen could
    be read at 2688x1512, but that is larger than the 1920x1088 that the decoder of a Pi 0 to 3 takes."""
    assert plan(configure_body(layout=1), 1920, 1080, pi(decode_budget=0))[0].channel == 1
    assert [x.channel for x in plan(home(), 1920, 1080, pi(decode_budget=0))] == [1, 2, 0, None, 0, 2]


def test_offline_cameras_take_no_line_memory():
    """With the Doorbell sharper, the three online pictures need 1280 + 638 + 640 pixels of each line."""
    cfg = pi()
    cfg.max_line = 2600
    assert [x.channel for x in plan(home(), 1920, 1080, cfg)] == [1, 2, 1, None, 2, 2]


def test_the_cheapest_step_comes_first_so_more_tiles_get_sharper():
    """With both Wyze cameras offline and a budget of 70 million pixels a second, the decoder has room for either the
    Doorbell (+15.6 million) or C2 (+20.7 million), not both. The cheaper step goes first."""
    p = plan(home(offline=("Wyze 1", "Wyze 2")), 1920, 1080, pi(decode_budget=70_000_000))
    assert [x.channel for x in p] == [1, 2, 1, None, 2, 2]


def test_a_chosen_quality_and_sharpen_false_stay_as_they_are():
    assert [x.channel for x in plan(home(), 1920, 1080, pi(quality="low"))] == [2, 2, 2, None, 2, 2]
    assert [x.channel for x in plan(home(), 1920, 1080, pi(sharpen=False))] == [1, 2, 2, None, 2, 2]


def test_every_limit_holds_after_the_steps_down():
    """quality "high" on nine tiles of a camera with 2 pictures a second. The display chip cannot read nine 1920x1080
    pictures in time. A 944x708 picture shrinks less than to two thirds, so it takes its own width of line memory, and
    nine are too wide. The tiles step down until both limits hold."""
    body = wall(9, 1920, 1080, fps=2)
    for ch, (w, h) in zip(body["cameras"][0]["channels"], [(1920, 1080), (944, 708), (640, 360)]):
        ch.update(width=w, height=h)
    cfg = pi(quality="high")
    cams = {c["id"]: c for c in body["cameras"]}
    p = plan(body, 1920, 1080, cfg)
    assert all(x.channel is not None for x in p)
    assert sum(membus_cost(x, cams, 60) for x in p) <= cfg.max_membus
    assert sum(line_cost(x, cams) for x in p) <= cfg.max_line


@pytest.mark.asyncio
async def test_the_mac_does_not_take_a_started_player_for_a_camera_that_answered():
    """The Mac players return from load before the camera answers, so a tile there says nothing about the camera."""
    w = Wall(DisplayConfig(), 1920, 1080, lambda tile: Quiet(), answer)
    await w.apply(home())
    await asyncio.sleep(0.1)
    assert w.cameras["c2"]["isConnected"] is False
    await w.clear()
