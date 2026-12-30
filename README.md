# SteelSeries Update Tool

A modernized, cross-platform Python 3 port of the SteelSeries USB HID firmware update utility (`update_tool.exe` v1.2.1), supporting the `fizz` and `fizz-wireless` protocols.

Originally distributed as a Windows-only Python 3.5 PyInstaller executable, this script has been extracted and upgraded to run natively on modern Python (**3.11–3.15+**) across Windows, Linux, and macOS.

## Requirements

- Python 3.11+ (tested for Python 3.15 compatibility)
- [`hidapi`](https://pypi.org/project/hidapi/)
- [`packaging`](https://pypi.org/project/packaging/)

Install dependencies:

```bash
pip install -r requirements.txt
```

> **Linux note:** You may need `libudev` / `libhidapi` installed and a `udev` rule granting non-root read/write access to SteelSeries (`0x1038`) `hidraw` devices, or run with `sudo`.

## Quick Start

### 1. Discover your device IDs

Connect your SteelSeries device and run:

```bash
python3 update_tool.py --list-devices
```

This prints every connected SteelSeries (`0x1038`) HID interface with its Vendor ID and Product ID in both hex and decimal, and tags the firmware updater interface (`usage_page: 0xFFC0`, `usage: 1`) with `[MATCH: updater interface]`.

To inspect all connected HID devices (not just `0x1038`):

```bash
python3 update_tool.py --list-devices --all
```

### 2. Create or point to a JSON config file

Create a JSON configuration file (for example, `config.json`) using **decimal** integer values for VID/PID:

```json
{
  "dev_vid": 4152,
  "dev_pid": 4704,
  "dev_bpid": 4705,
  "requires_boot": true,
  "report_len": 64,
  "feature_report_len": 64,
  "update_protocol": "fizz",
  "protocol_data": {
    "fs_id": 0,
    "file_id": 0
  },
  "file": "firmware.bin"
}
```

### 3. Run the updater

```bash
python3 update_tool.py --config config.json
```

Pass `--no-pause` to exit immediately without waiting for a keypress (useful in scripts):

```bash
python3 update_tool.py --config config.json --no-pause
```

## CLI Options

| Flag | Description |
| :--- | :--- |
| `--config FILE` | Path to the JSON update configuration file |
| `--list-devices` | Enumerate connected SteelSeries (`0x1038`) HID devices and exit |
| `--all` | Used with `--list-devices` to show all HID devices regardless of VID |
| `--no-pause` | Skip the `"Press any key to continue . . ."` prompt on exit |
| `--version` | Print tool version (`1.2.1`) and exit |

## Configuration Reference

| Key | Type | Required | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `file` | `string` | Yes | — | Path to the binary firmware image to flash |
| `dev_pid` | `int` | Yes | — | USB Product ID (decimal) in normal application mode |
| `dev_bpid` | `int` | Yes | — | USB Product ID (decimal) in bootloader mode |
| `report_len` | `int` | Yes | — | HID input/output report length in bytes |
| `update_protocol` | `string` | Yes | — | `"fizz"` (wired) or `"fizz-wireless"` |
| `protocol_data.fs_id` | `int` | Yes | — | Target filesystem ID |
| `protocol_data.file_id` | `int` | Yes | — | Target file ID |
| `protocol_data.prepend_byte` | `int` | No | *(none)* | Optional byte prepended to every protocol command packet |
| `dev_vid` | `int` | No | `4152` (`0x1038`) | USB Vendor ID (decimal) |
| `requires_boot` | `bool` | No | `false` | If `true`, resets device into bootloader mode and waits 5 seconds before flashing |
| `custom_enter_boot_bytes` | `int[]` | No | `[]` | Custom byte sequence sent instead of the default bootloader reset command |
| `feature_report_len` | `int` | No | `report_len` | If specified, firmware data blocks are sent via HID Feature Reports instead of Output Reports |
| `required_version` | `string` | No | *(none)* | Minimum tool version required (checked against `1.2.1`) |

## Protocol & Opcode Overview

The updater binds exclusively to the vendor-defined HID interface matching **`usage_page = 0xFFC0` (65472)** and **`usage = 1`**, prefixing every outgoing packet with report ID `0x00`.

### Standard (`fizz`) Commands

| Opcode | Name | Payload Format |
| :--- | :--- | :--- |
| `0x01` | Reset / Mode Switch | `[0x01, mode, fs_id]` where `mode = 0x00` (app mode) or `0x01` (bootloader mode) |
| `0x02` | Erase File | `[0x02, fs_id, file_id]` |
| `0x03` | Write Data Block | `[0x03, fs_id, file_id, size_le16, offset_le32, data...]` |
| `0x84` | Read/Verify CRC (`0x04 \| 0x80`) | `[0x84, fs_id, file_id]` — response bytes `[2:6]` (calculated CRC32) must match `[6:10]` (read CRC32) |

- Write block payload size is `((feature_report_len - 9) // 4) * 4` (4-byte word aligned).
- Each step checks `response[1] == 0x00` for success.

### Wireless (`fizz-wireless`) Differences

- All command packets (`erase`, `write`, `crc`) have their first byte OR'd with `0x40` (`FIZZ_WIRELESS_OP_FLAG`).
- Post-update reset sends `[0x41, 0x00]` (`0x01 | 0x40`, app mode) instead of `[0x01, 0x00, fs_id]`.

## Disclaimer

Flashing firmware carries inherent risk—always verify your device's exact `dev_pid`, `dev_bpid`, `fs_id`, `file_id`, and firmware image before running an update.
