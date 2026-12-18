# Framebuffer dashboards

Interactive framebuffer dashboards for two Rockchip single-board computers.

| Directory | Device | Screen | Launch command |
|---|---|---|---|
| `sakurapi-dashboard/` | sakurapi (480x272, rotated 180) | 480x272 | `sakuradash` |
| `anbernic-dashboard/` | Anbernic RG40XXV | 640x480 | `anbernicdash` |

Both dashboards show CPU usage (total + four cores), memory, SoC temperature,
live network speed, current weather and a 7-day forecast for Moyu County,
Xinjiang. Press `q`, `ESC` or `Ctrl-C` in the launching terminal to quit;
`touch dashboard/.quit` also works.

Each dashboard draws directly to `/dev/fb0` and keeps all dependencies local
to its own directory (`fonts/`, `pylibs/`) so nothing is installed system-wide.
Those runtime directories are not committed here; see each `README.txt` for
the deployment layout.
