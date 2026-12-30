#!/usr/bin/env python3
"""Modernized SteelSeries HID firmware update tool (fizz / fizz-wireless).

Upgraded from the Python 3.5 PyInstaller build (v1.2.1) for Python 3.15+
(compatible with Python 3.11+).
"""

from __future__ import annotations

import abc
import argparse
import json
import math
import platform
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import hid
from packaging import version

VERSION = "1.2.1"
DEFAULT_DEV_VID = 0x1038  # 4152 (SteelSeries)
SS_DEVICE_USAGE = 1
SS_DEVICE_USAGE_PAGE = 0xFFC0  # 65472


def wait_for_keypress() -> None:
    """Wait for a single keypress across Windows and POSIX without extra deps."""
    if not sys.stdin.isatty():
        return
    if platform.system() == "Windows":
        import msvcrt

        msvcrt.getch()
    else:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def list_devices(show_all: bool = False) -> None:
    """Print connected SteelSeries (or all) HID devices with decimal/hex IDs."""
    devices = hid.enumerate()
    if not show_all:
        devices = [d for d in devices if d.get("vendor_id") == DEFAULT_DEV_VID]

    if not devices:
        scope = "HID" if show_all else f"SteelSeries (0x{DEFAULT_DEV_VID:04X})"
        print(f"No {scope} devices found.")
        return

    for d in devices:
        vid = d.get("vendor_id", 0)
        pid = d.get("product_id", 0)
        usage_page = d.get("usage_page", 0)
        usage = d.get("usage", 0)
        iface = d.get("interface_number", -1)
        manufacturer = d.get("manufacturer_string") or ""
        product = d.get("product_string") or ""
        raw_path = d.get("path", b"")
        path = (
            raw_path.decode("utf-8", errors="replace")
            if isinstance(raw_path, bytes)
            else str(raw_path)
        )
        is_match = (
            usage_page == SS_DEVICE_USAGE_PAGE and usage == SS_DEVICE_USAGE
        )
        marker = " [MATCH: updater interface]" if is_match else ""
        label = " ".join(part for part in (manufacturer, product) if part) or "(unknown)"
        print(f"{label}{marker}")
        print(f"  VID: 0x{vid:04X} ({vid})  PID: 0x{pid:04X} ({pid})")
        print(
            f"  usage_page: 0x{usage_page:04X} ({usage_page})  "
            f"usage: {usage}  interface: {iface}"
        )
        print(f"  path: {path}")


def get_ss_device_path_from_vid_pid(vid: int, pid: int) -> dict[str, Any] | None:
    """Find the matching SteelSeries vendor-defined HID interface."""
    for d in hid.enumerate():
        if (
            d["vendor_id"] == vid
            and d["product_id"] == pid
            and d["usage"] == SS_DEVICE_USAGE
            and d["usage_page"] == SS_DEVICE_USAGE_PAGE
        ):
            return d
    return None


class SsDevice:
    DEVICE_REPORT_ID = 0
    DEVICE_RESET_CMD = 1
    DEVICE_APP_MODE = 0
    DEVICE_BOOTLOADER_MODE = 1

    def __init__(
        self,
        vid: int,
        pid: int,
        bpid: int,
        enter_boot_cmd: list[int],
        use_feature_reports_for_write: bool,
    ) -> None:
        self.vid = vid
        self.pid = pid
        self.bpid = bpid
        self.opened = False
        self.is_in_boot = False
        self.enter_boot_cmd = enter_boot_cmd
        self.use_feature_reports_for_write = use_feature_reports_for_write
        self.device: hid.device | None = None

    def open(self) -> None:
        if self.opened:
            return
        d = get_ss_device_path_from_vid_pid(self.vid, self.pid)
        if d is not None:
            self.is_in_boot = False
        else:
            d = get_ss_device_path_from_vid_pid(self.vid, self.bpid)
            self.is_in_boot = True
        if d is None:
            raise RuntimeError("Error: Device not found")
        self.device = hid.device()
        self.device.open_path(d["path"])
        self.opened = True

    def close(self) -> None:
        if self.device is not None:
            self.device.close()
            self.device = None
        self.opened = False

    def is_in_bootloader(self) -> bool:
        return self.is_in_boot

    def write(self, data: list[int]) -> int:
        if not self.opened or self.device is None:
            raise RuntimeError("Error: Writing to device before opening")
        actual_data = [self.DEVICE_REPORT_ID, *data]
        return self.device.write(actual_data)

    def write_data(self, data: list[int]) -> int:
        if not self.opened or self.device is None:
            raise RuntimeError("Error: Writing to device before opening")
        actual_data = [self.DEVICE_REPORT_ID, *data]
        if not self.use_feature_reports_for_write:
            return self.device.write(actual_data)
        return self.device.send_feature_report(actual_data)

    def read(self, read_size: int) -> list[int]:
        if not self.opened or self.device is None:
            raise RuntimeError("Error: Reading from device before opening")
        return self.device.read(read_size)

    def reset(self, to_bootloader: bool, fs_id: int = 0) -> None:
        """Reset the device. Closes the handle; sleep before reopening."""
        reset_cmd = [self.DEVICE_RESET_CMD, self.DEVICE_APP_MODE, fs_id]
        if to_bootloader:
            if not self.enter_boot_cmd:
                reset_cmd[1] = self.DEVICE_BOOTLOADER_MODE
            else:
                reset_cmd = list(self.enter_boot_cmd)
        self.write(reset_cmd)
        self.close()


@dataclass
class UpdateData:
    data: bytes
    offset: int = 0

    @property
    def data_size(self) -> int:
        return len(self.data)

    def bytes_left(self) -> int:
        return self.data_size - self.offset

    def get_next_block(self, block_size: int) -> tuple[int, int, bytes]:
        data_left = self.bytes_left()
        if data_left == 0:
            raise RuntimeError("Error: Reading File past its data")
        if data_left < block_size:
            block_size = data_left
        ret_data = self.data[self.offset : self.offset + block_size]
        ret_offset = self.offset
        ret_write_size = block_size
        self.offset += block_size
        return (ret_offset, ret_write_size, ret_data)


class FirmwareUpdateProtocol(abc.ABC):
    @abc.abstractmethod
    def init_update_protocol(
        self,
        ss_device: SsDevice,
        report_size: int,
        feature_report_size: int,
        protocol_data: dict[str, Any],
        update_data: UpdateData,
    ) -> None:
        """Initialize internal state from the protocol configuration."""

    @abc.abstractmethod
    def update(self) -> bool:
        """Execute the firmware update."""


class FizzUpdateProtocol(FirmwareUpdateProtocol):
    FIZZ_READ_FLAG = 0x80  # 128
    FIZZ_ERASE_CMD = 2
    FIZZ_FILE_ACCESS_CMD = 3
    FIZZ_FILE_CRC_OP = 4
    FIZZ_FS_RESPONSE_LOCATION = 1
    FIZZ_NO_ERROR_VALUE = 0

    def __init__(self) -> None:
        self.dev: SsDevice | None = None
        self.file_id = 0
        self.fs_id = 0
        self.update_data: UpdateData | None = None
        self.write_size = 0
        self.read_size = 0
        self.prepend_byte = False
        self.prepend_byte_value = 0

    def prepend_data_if_needed(self, data: list[int]) -> list[int]:
        if self.prepend_byte:
            return [self.prepend_byte_value, *data]
        return data

    def init_update_protocol(
        self,
        ss_device: SsDevice,
        report_size: int,
        feature_report_size: int,
        protocol_data: dict[str, Any],
        update_data: UpdateData,
    ) -> None:
        self.dev = ss_device
        self.file_id = protocol_data["file_id"]
        self.fs_id = protocol_data["fs_id"]
        self.update_data = update_data
        max_data_size = feature_report_size - 9
        self.write_size = (max_data_size // 4) * 4
        if self.write_size <= 0:
            raise RuntimeError(
                f"Error: feature_report_len ({feature_report_size}) is too small"
            )
        self.read_size = report_size
        if "prepend_byte" in protocol_data:
            self.prepend_byte = True
            self.prepend_byte_value = protocol_data["prepend_byte"]
        else:
            self.prepend_byte = False

    def reset(self) -> None:
        assert self.dev is not None
        self.dev.reset(False, self.fs_id)

    def create_erase_cmd(self) -> list[int]:
        return self.prepend_data_if_needed(
            [self.FIZZ_ERASE_CMD, self.fs_id, self.file_id]
        )

    def create_next_data_block(self) -> list[int]:
        assert self.update_data is not None
        offset, size, data = self.update_data.get_next_block(self.write_size)
        ret = [
            self.FIZZ_FILE_ACCESS_CMD,
            self.fs_id,
            self.file_id,
            *size.to_bytes(2, byteorder="little"),
            *offset.to_bytes(4, byteorder="little"),
            *data,
        ]
        return self.prepend_data_if_needed(ret)

    def create_crc_packet(self) -> list[int]:
        return self.prepend_data_if_needed(
            [self.FIZZ_FILE_CRC_OP | self.FIZZ_READ_FLAG, self.fs_id, self.file_id]
        )

    def check_response(self, response: list[int] | bytes) -> bool:
        return (
            len(response) > self.FIZZ_FS_RESPONSE_LOCATION
            and response[self.FIZZ_FS_RESPONSE_LOCATION] == self.FIZZ_NO_ERROR_VALUE
        )

    def confirm_crcs(self, crc_response: list[int] | bytes) -> bool:
        if len(crc_response) < 10:
            return False
        crc_calculated = int.from_bytes(crc_response[2:6], byteorder="little")
        crc_read = int.from_bytes(crc_response[6:10], byteorder="little")
        return crc_calculated == crc_read

    def update(self) -> bool:
        assert self.dev is not None and self.update_data is not None
        print("Erasing...")
        self.dev.write(self.create_erase_cmd())
        if not self.check_response(self.dev.read(self.read_size)):
            print("Error erasing")
            return False

        print("Writing file to Device")
        num_writes = math.ceil(self.update_data.bytes_left() / self.write_size)
        num_written = 0
        percent_written = 0
        while num_written < num_writes:
            self.dev.write_data(self.create_next_data_block())
            if not self.check_response(self.dev.read(self.read_size)):
                print(f"Error in write: {num_written} = {percent_written}%")
                return False
            num_written += 1
            percent_writes = int((num_written / num_writes) * 100)
            if percent_writes != percent_written:
                percent_written = percent_writes
                print(f"{percent_writes}%")

        print("Confirming correct CRC written")
        self.dev.write(self.create_crc_packet())
        response = self.dev.read(self.read_size)
        if not self.check_response(response):
            return False
        if not self.confirm_crcs(response):
            print("CRCs do not match! Try again")
            return False

        self.reset()
        return True


class FizzWirelessUpdateProtocol(FizzUpdateProtocol):
    FIZZ_WIRELESS_OP_FLAG = 0x40  # 64

    def to_fizz_wireless(self, data: list[int]) -> list[int]:
        data[0] |= self.FIZZ_WIRELESS_OP_FLAG
        return data

    def reset(self) -> None:
        assert self.dev is not None
        self.dev.write([65, 0])

    def create_erase_cmd(self) -> list[int]:
        return self.to_fizz_wireless(super().create_erase_cmd())

    def create_next_data_block(self) -> list[int]:
        return self.to_fizz_wireless(super().create_next_data_block())

    def create_crc_packet(self) -> list[int]:
        return self.to_fizz_wireless(super().create_crc_packet())


def run_update(config: dict[str, Any], data: bytes) -> None:
    if "required_version" in config:
        if version.parse(VERSION) < version.parse(config["required_version"]):
            raise RuntimeError("Error: Tools version too old!")

    dev_vid: int = config.get("dev_vid", DEFAULT_DEV_VID)
    requires_boot: bool = config.get("requires_boot", False)
    enter_boot_cmd: list[int] = config.get("custom_enter_boot_bytes", [])

    if "feature_report_len" not in config:
        feature_report_len: int = config["report_len"]
        use_feature_reports_for_write = False
    else:
        feature_report_len = config["feature_report_len"]
        use_feature_reports_for_write = True

    update_data = UpdateData(data)
    device = SsDevice(
        dev_vid,
        config["dev_pid"],
        config["dev_bpid"],
        enter_boot_cmd,
        use_feature_reports_for_write,
    )
    device.open()

    if requires_boot:
        print("We require bootloader mode")
        if device.is_in_bootloader():
            print("Already in bootloader mode")
        else:
            print("Entering bootloader")
            device.reset(True, config["protocol_data"]["fs_id"])
            time.sleep(5.0)
            device.open()

    match config["update_protocol"]:
        case "fizz":
            protocol: FizzUpdateProtocol = FizzUpdateProtocol()
        case "fizz-wireless":
            protocol = FizzWirelessUpdateProtocol()
        case _:
            raise RuntimeError("Error: Unknown protocol!")

    protocol.init_update_protocol(
        device,
        config["report_len"],
        feature_report_len,
        config["protocol_data"],
        update_data,
    )
    print("Updating")
    if protocol.update():
        print("Success!")
    else:
        print("Failure")


def main() -> bool:
    parser = argparse.ArgumentParser(
        description="SteelSeries HID firmware update tool (fizz / fizz-wireless)"
    )
    parser.add_argument(
        "--config",
        dest="config_file",
        help="Configuration file",
        metavar="FILE",
    )
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="List connected SteelSeries HID devices and exit",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="With --list-devices, show all HID devices instead of only SteelSeries (0x1038)",
    )
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="Exit immediately without waiting for a keypress",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {VERSION}",
    )
    args = parser.parse_args()

    if args.list_devices:
        list_devices(show_all=args.all)
        return False

    if args.config_file is None:
        raise RuntimeError("Must pass an input config file")

    config_path = Path(args.config_file)
    with config_path.open("r", encoding="utf-8") as source:
        config = json.load(source)

    data_file = Path(config["file"])
    data = data_file.read_bytes()
    run_update(config, data)
    return not args.no_pause


if __name__ == "__main__":
    should_pause = True
    try:
        should_pause = main()
    except RuntimeError as err:
        print(err)
    if should_pause:
        print("Press any key to continue . . .")
        wait_for_keypress()
