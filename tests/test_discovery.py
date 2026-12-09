from vviewport.config import VIEWPORT_FW_STRING, VIEWPORT_GUID, VIEWPORT_SYSID
from vviewport.discovery import Identity, build_response, parse_tlvs

# Frames captured from a real UP Viewport (Silvenga/unifi-viewport-sdk spec/discovery.md).
PRE = bytes.fromhex(
    "010000b7010006e4388334091e02000ae4388334091ec0a800c903002a5550562e7163733630352e76312e342e33332e30"
    "2e3436393864616632362e3236303431362e313131340a00040000004e0b000b55502056696577706f72740c000b5550"
    "2056696577706f7274170004000000012c00010310000280e90f000400011f9020002437663963393061322d383135322d"
    "356436332d323134622d6439366436643839346231662b00101385fe7406ad496f933ec1785e3d7947"
)
POST = bytes.fromhex(
    "010000ca010006e4388334091e02000ae4388334091ec0a800c903002a5550562e7163733630352e76312e342e33332e30"
    "2e3436393864616632362e3236303431362e313131340a0004000000590b000b55502056696577706f72740c000b5550"
    "2056696577706f7274170004000000002c00010310000280e90f000400011f9020002437663963393061322d383135322d"
    "356436332d323134622d6439366436643839346231662b00101385fe7406ad496f933ec1785e3d794726001053540ea4b5"
    "20512caf90ef08f10eb2aa"
)


def ident(adopted: bool) -> Identity:
    return Identity(
        mac="E4388334091E", ip="192.168.0.201", firmware_string=VIEWPORT_FW_STRING,
        hostname="UP Viewport", platform="UP Viewport", sysid=VIEWPORT_SYSID,
        anonymous_id="7f9c90a2-8152-5d63-214b-d96d6d894b1f", guid=VIEWPORT_GUID, started=0.0,
        adopted=lambda: adopted,
        controller_id_hex=lambda: "53540ea4b520512caf90ef08f10eb2aa" if adopted else None,
    )


def test_pre_adoption_frame_is_byte_exact():
    assert build_response(ident(False), uptime=78) == PRE


def test_post_adoption_frame_is_byte_exact():
    assert build_response(ident(True), uptime=89) == POST


def test_parse_roundtrip():
    tl = dict(parse_tlvs(PRE))
    assert tl[0x10] == b"\x80\xe9"
    assert tl[0x17] == b"\x00\x00\x00\x01"
