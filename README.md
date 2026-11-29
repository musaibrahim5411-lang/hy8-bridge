# HY-8 × Claude Bridge

An MCP server that lets Claude Desktop size and check culverts with FHWA HY-8: read and edit `.hy8` project files, build crossings from your data, optimize culvert sizes against a target H/D, and run real HY-8 analyses through GUI automation.

Built with Claude: I set the hydraulic logic and checked the results on real projects; Claude wrote the Python underneath.

## Tools

| Tool | What it does |
|---|---|
| `hy8_get_field` / `hy8_set_field` | Read or change any keyword in a `.hy8` file (saved as a new file, the input is never overwritten). |
| `hy8_build_crossing` | Build a complete HY-8-loadable crossing from a real template project, with your channel, discharge, culvert, invert and roadway data. Recomputes the tailwater rating curve with Manning's equation. |
| `hy8_optimize_single` | Headless sizing of one crossing with HDS-5 equations (milliseconds, no GUI): smallest standard size that meets the target H/D without overtopping. |
| `hy8_optimize_cascade` | Headless sizing of a series of crossings, downstream first; each upstream crossing uses the downstream headwater as its tailwater floor. |
| `hy8_evaluate_box_config` | One real HY-8 run for a box configuration (width, height, barrels); returns HY-8's own headwater, H/D and overtopping. |
| `hy8_evaluate_box_config_fast` / `hy8_close_session` | Same, but keeps one HY-8 window open between trials. |
| `hy8_evaluate_box_configs_parallel` | Several real HY-8 trials at once, each in its own HY-8 instance. |
| `hy8_list_shape_options` | Valid shape / material / inlet edge combinations. |
| `hy8_debug_environment` | Shows which HY-8 install the server found. |

## Requirements

- Windows with HY-8 installed (tested with 7.60; the 7.80 install path is also checked)
- Python 3.11+ and Claude Desktop

## Install

1. Copy this folder somewhere permanent, for example `C:\MCP\hy8-bridge`.
2. Create a venv and install the requirements:
   ```
   cd C:\MCP\hy8-bridge
   python -m venv venv
   venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
3. Add the server to Claude Desktop's MCP config, then restart Claude Desktop:
   ```json
   "hy8-bridge": {
     "command": "C:\\MCP\\hy8-bridge\\venv\\Scripts\\python.exe",
     "args": ["C:\\MCP\\hy8-bridge\\hy8_mcp_server.py"]
   }
   ```
4. If HY-8 is installed somewhere unusual, set the `HY8_EXE_PATH` environment variable to the full path of the HY-8 `.exe`.

## Limits

- The headless optimizers use HDS-5 equations; always open the final `.hy8` file in HY-8 and run its analysis once before using a size.
- The real-run tools drive the HY-8 window with pywinauto: don't use the mouse or keyboard on HY-8 while they run.
- `hy8_build_crossing` needs a real, working `.hy8` file as the template.

Use at your own risk and keep a copy of your original projects.

## Related

My other bridges: [hechms-bridge](https://github.com/musaibrahim5411-lang/hechms-bridge) · [Musa_ICM_Bridge](https://github.com/musaibrahim5411-lang/Musa_ICM_Bridge) · [arcgis-bridge](https://github.com/musaibrahim5411-lang/arcgis-bridge) · [wms-automation](https://github.com/musaibrahim5411-lang/wms-automation)
