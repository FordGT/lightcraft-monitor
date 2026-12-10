# LightCraft Web Monitor

Show the photo you are editing in LightCraft on another device — tablet, phone,
laptop — over the local network. SDR follows your slider in near real time; HDR
streams a progressive PQ image (fast draft, full-size frame when you stop).

It is a single Python script. It talks to LightCraft's documented control channel
and serves the frames over plain HTTP; nothing is installed into LightCraft, and
no modified LightCraft build is needed.

Not affiliated with the LightCraft project. LightCraft is a separate open-source
application; this is an external client that uses its public control protocol.

<p align="center"><img src="docs/screenshot.jpeg" alt="LightCraft web monitor showing an HDR frame, with the SDR/HDR buttons and the frame HUD" width="760"></p>

## Requirements

| Component  | Requirement                                      |
| ---------- | ------------------------------------------------ |
| LightCraft | 0.22.0 or newer, started with `--control <port>` |
| Python     | 3.10+, standard library only                     |
| Pillow     | optional — makes SDR drafts JPEG instead of PNG  |
| Network    | the viewing device must reach the PC on the LAN  |

## Quick start

1. Start LightCraft with its control channel (the window stays open):

   ```
   lightcraft.exe --control 7980
   ```

2. Start the monitor:

   ```
   python monitor.py
   ```

3. Open `http://<this-pc-ip>:8099/` in the browser of the viewing device.
   Adding it to the home screen gives a chrome-free view.

4. Allow the port once, from an **administrator** PowerShell:

   ```
   New-NetFirewallRule -DisplayName "LightCraft monitor" -Direction Inbound -Protocol TCP -LocalPort 8099 -Action Allow -Profile Private
   ```

## Options

| Option | Default | Meaning |
|---|---|---|
| `--control` | `7980` | LightCraft control port (`--control` there) |
| `--port` | `8099` | HTTP port served to the viewing device |
| `--host` | `0.0.0.0` | bind address; a specific PC IP narrows which interfaces listen |
| `--allow` | any | comma-separated client IPs allowed; others get 403 |
| `--size` | `0` | final long edge in px; `0` takes it from the device's viewport × DPR |
| `--hdr-format` | `jxl` | `jxl` (PQ), `avif` (PQ), `jpeg` (gain map) |
| `--hdr-quality` | `90` | HDR encoder quality |

## How it works

```
LightCraft (--control 7980)          monitor.py                    device
  develop.get / ui.inspect   <──   poll state                 ──>  http://pc:8099/
  ui.render / app.export     <──   render on change           <──   img frames
```

- **SDR:** `ui.render` at ~½ size while settings change, a lossless PNG at the
  device's pixel size once they settle.
- **HDR:** `app.export` produces a PQ frame (JPEG XL by default). It runs
  **in the background**, so LightCraft's UI stays responsive; the monitor polls
  for the finished file.
- A photo change delays the first render briefly, so a double-click in the grid
  opens the photo instead of being swallowed by a synchronous render.

## Performance

Measured on a 26 MP raw, 2400 px frames, one desktop machine:

| Step | Time |
|---|---|
| SDR draft | ~0.3 s |
| SDR final (PNG) | ~0.6 s |
| HDR draft (PQ JXL) | ~0.4 s |
| HDR final (PQ JXL, q90) | 1.4–2.7 s |

Encoder choice matters far more than network: JPEG XL at ~0.9 s per 2400 px frame
versus PQ AVIF at 5–20 s (libjxl versus rav1e with its speed fixed at 8).

## HDR formats

| Format | Notes |
|---|---|
| `jxl` (default) | 10-bit PQ Rec.2020; fastest; tested in Safari (iOS/iPadOS) and Chromium |
| `avif` | 10-bit PQ; broad support, much slower to encode |
| `jpeg` | gain-map JPEG (SDR base + highlight gain); most compatible, visibly less saturated in bright colour |

HDR files carry absolute PQ, so a viewer that ignores the transfer function will
look wrong; the SDR/HDR buttons in the page are the app's SDR rendition versus the
export's HDR rendition.

## Not the desktop preview

The monitor renders a fresh image every time through the control channel; it does
not capture the app's window. So it always shows the whole photo, independent of
the app's zoom and pan, and it does not reproduce the app's display profile or
soft proof. (`ui.screenshot` would capture the actual window, SDR only.)

## Security

There is no authentication: anyone who can reach the port can watch. Run it on a
trusted LAN, use `--allow` to limit client addresses, and `--host` to limit
interfaces. The control port itself is bound to loopback by LightCraft and is not
part of the exposure.

## Limits

- Whole-image view only; no zoom or pan.
- Follows LightCraft's active photo and current settings.
- The app must stay open; the monitor exits if it cannot reach the control port.
- Windows firewall must allow the chosen port once.

## License

MIT © 2026 @FordGT — see [LICENSE](LICENSE).
