# How it works

A real Viewport is an Android box. Protect talks to it in four ways. vviewport does all four.

| Step | Real Viewport | vviewport |
|---|---|---|
| 1. Discovery | Answers Protect's UDP 10001 query with a list of fields (MAC, IP, firmware, model "UP Viewport", system ID 0xe980, and more) | Sends the same answer. The bytes match two answers captured from a real Viewport, field for field. |
| 2. Adoption | Runs HTTPS on port 8080. Protect calls `POST /api/adopt` with a token and its own address. | Same endpoint, same default logins (`ubnt`/`ubnt` and `ui`/`ui`), same "Success" answer. |
| 3. Control | Opens a WebSocket to Protect on port 7442 (protocol "ucp4"). Protect sends the live view (`configure`). | Same connection, same headers and binary message format. Answers `getInfo`, `networkStatus`, `changeUserPassword`, `configure`, `enableUpdatesChannel`, and asks `getConsoleInfo`. |
| 4. Video | Asks `getStreamAlias` for each camera, then pulls the stream from Protect. | Asks the same, then plays the RTSP address Protect gives back (`rtsp://console:7447/...`). |

A second WebSocket (protocol "updates") carries camera changes, such as motion. vviewport uses
it to switch tiles that cycle on motion.

The 16 layouts are the fixed Viewport layouts. Slot 1 of the live view goes into tile 1, and so on.
There are three ways to show them (`[display] backend`):

| Backend | For | How |
|---|---|---|
| `kms` | Raspberry Pi Zero to 3 | No desktop. A small C program, `vvplay`, has the screen and plays all cameras. The Pi's video chip decodes, and its display chip scales the pictures and puts them on the screen. No picture is copied. Python talks to Protect and tells `vvplay` what to show. |
| `window` | macOS | One process and one window. |
| `mpv` | Other Linux computers | An X server with one mpv window per tile. |

## Where the protocol facts come from

- [Silvenga/unifi-viewport-sdk](https://github.com/Silvenga/unifi-viewport-sdk): a written spec
  made from network captures between a real Viewport (firmware 1.4.33) and a UNVR (Protect
  7.1.83), plus the decompiled Viewport app. Their own emulator only covers discovery and
  `/api/adopt`. Nobody had built the control channel or video part before.
- [seeARMS/keystone](https://github.com/seeARMS/keystone): a working emulator of a different
  Protect device (AI Key) that uses the same message format against Protect 7.3 and 7.4. I used
  its connection approach.
- [hjdhjd/unifi-protect](https://github.com/hjdhjd/unifi-protect): the Protect API used by the
  fallback mode.
