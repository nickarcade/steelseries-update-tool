#!/usr/bin/env python3
"""Modernized SteelSeries HID firmware update tool (fizz / fizz-wireless).

Upgraded from the Python 3.5 PyInstaller build (v1.2.1) for Python 3.15+
(compatible with Python 3.11+). Supports optional Android/Termux USB
access via ``--usb-fd`` (for use with ``termux-usb``) as well as
``--interface`` and ``--path`` overrides.
"""

from __future__ import annotations

import abc
import argparse
import ctypes
import json
import math
import os
import platform
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging import version

VERSION = "1.2.1"
DEFAULT_DEV_VID = 0x1038  # 4152 (SteelSeries)
SS_DEVICE_USAGE = 1
SS_DEVICE_USAGE_PAGE = 0xFFC0  # 65472


def _import_hid() -> Any:
    """Import ``hidapi`` with a helpful hint on ``hid`` package collisions."""
    try:
        import hid  # type: ignore[import-not-found]
    except ImportError as exc:
        msg = str(exc)
        if "Unable to load any of the following libraries" in msg:
            raise RuntimeError(
                "Error: Found the 'hid' ctypes wrapper instead of 'hidapi'.\n"
                "Fix the collision with:\n"
                "  python -m pip uninstall -y hid\n"
                "  python -m pip install --force-reinstall hidapi"
            ) from exc
        raise RuntimeError(
            "Error: 'hidapi' is not installed. Run: python -m pip install hidapi"
        ) from exc
    return hid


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
    hid = _import_hid()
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


def get_ss_device_path_from_vid_pid(
    vid: int,
    pid: int,
    interface_number: int | None = None,
    explicit_path: str | None = None,
) -> dict[str, Any] | None:
    """Find the matching SteelSeries vendor-defined HID interface."""
    hid = _import_hid()
    for d in hid.enumerate():
        if explicit_path is not None:
            raw_path = d.get("path", b"")
            dev_path = (
                raw_path.decode("utf-8", errors="replace")
                if isinstance(raw_path, bytes)
                else str(raw_path)
            )
            if dev_path == explicit_path:
                return d
            continue

        if d["vendor_id"] != vid or d["product_id"] != pid:
            continue

        if interface_number is not None:
            if d.get("interface_number") == interface_number:
                return d
        elif (
            d["usage"] == SS_DEVICE_USAGE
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
        interface_number: int | None = None,
        explicit_path: str | None = None,
    ) -> None:
        self.vid = vid
        self.pid = pid
        self.bpid = bpid
        self.opened = False
        self.is_in_boot = False
        self.enter_boot_cmd = enter_boot_cmd
        self.use_feature_reports_for_write = use_feature_reports_for_write
        self.interface_number = interface_number
        self.explicit_path = explicit_path
        self.device: Any = None

    def open(self) -> None:
        if self.opened:
            return
        hid = _import_hid()
        if self.explicit_path is not None:
            d = get_ss_device_path_from_vid_pid(
                self.vid, self.pid, explicit_path=self.explicit_path
            )
            if d is None:
                raise RuntimeError(
                    f"Error: Device path not found: {self.explicit_path}"
                )
            self.is_in_boot = d.get("product_id") == self.bpid
        else:
            d = get_ss_device_path_from_vid_pid(
                self.vid, self.pid, interface_number=self.interface_number
            )
            if d is not None:
                self.is_in_boot = False
            else:
                d = get_ss_device_path_from_vid_pid(
                    self.vid, self.bpid, interface_number=self.interface_number
                )
                self.is_in_boot = True
        if d is None:
            hint = ""
            if self.interface_number is None:
                hint = (
                    " (if usage_page/usage show as 0 on Android/Termux, "
                    "pass --interface <N> or --path <PATH>)"
                )
            raise RuntimeError(f"Error: Device not found{hint}")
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


# --- Minimal libusb-1.0 sys_device wrapper for Android / termux-usb ---

class _LibusbEndpointDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bEndpointAddress", ctypes.c_uint8),
        ("bmAttributes", ctypes.c_uint8),
        ("wMaxPacketSize", ctypes.c_uint16),
        ("bInterval", ctypes.c_uint8),
        ("bRefresh", ctypes.c_uint8),
        ("bSynchAddress", ctypes.c_uint8),
        ("extra", ctypes.c_void_p),
        ("extra_length", ctypes.c_int),
    ]


class _LibusbInterfaceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bInterfaceNumber", ctypes.c_uint8),
        ("bAlternateSetting", ctypes.c_uint8),
        ("bNumEndpoints", ctypes.c_uint8),
        ("bInterfaceClass", ctypes.c_uint8),
        ("bInterfaceSubClass", ctypes.c_uint8),
        ("bInterfaceProtocol", ctypes.c_uint8),
        ("iInterface", ctypes.c_uint8),
        ("endpoint", ctypes.POINTER(_LibusbEndpointDescriptor)),
        ("extra", ctypes.c_void_p),
        ("extra_length", ctypes.c_int),
    ]


class _LibusbInterface(ctypes.Structure):
    _fields_ = [
        ("altsetting", ctypes.POINTER(_LibusbInterfaceDescriptor)),
        ("num_altsetting", ctypes.c_int),
    ]


class _LibusbConfigDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("wTotalLength", ctypes.c_uint16),
        ("bNumInterfaces", ctypes.c_uint8),
        ("bConfigurationValue", ctypes.c_uint8),
        ("iConfiguration", ctypes.c_uint8),
        ("bmAttributes", ctypes.c_uint8),
        ("MaxPower", ctypes.c_uint8),
        ("interface", ctypes.POINTER(_LibusbInterface)),
        ("extra", ctypes.c_void_p),
        ("extra_length", ctypes.c_int),
    ]


class _LibusbDeviceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bcdUSB", ctypes.c_uint16),
        ("bDeviceClass", ctypes.c_uint8),
        ("bDeviceSubClass", ctypes.c_uint8),
        ("bDeviceProtocol", ctypes.c_uint8),
        ("bMaxPacketSize0", ctypes.c_uint8),
        ("idVendor", ctypes.c_uint16),
        ("idProduct", ctypes.c_uint16),
        ("bcdDevice", ctypes.c_uint16),
        ("iManufacturer", ctypes.c_uint8),
        ("iProduct", ctypes.c_uint8),
        ("iSerialNumber", ctypes.c_uint8),
        ("bNumConfigurations", ctypes.c_uint8),
    ]


def _load_libusb() -> ctypes.CDLL:
    """Load libusb-1.0 shared library (including Termux ``$PREFIX/lib``)."""
    candidates: list[str] = []
    prefix = os.environ.get("PREFIX")
    if prefix:
        candidates.append(str(Path(prefix) / "lib" / "libusb-1.0.so"))
    candidates.extend(["libusb-1.0.so", "libusb-1.0.so.0", "libusb-1.0.dylib"])
    for name in candidates:
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    raise RuntimeError(
        "Error: Unable to load libusb-1.0. Install libusb (e.g. `pkg install libusb`)."
    )


class TermuxUsbDevice(SsDevice):
    """USB HID transport backed by an open file descriptor from ``termux-usb``."""

    _LIBUSB_OPTION_NO_DEVICE_DISCOVERY = 2
    _HID_CLASS = 0x03
    _LIBUSB_ENDPOINT_IN = 0x80
    _LIBUSB_TRANSFER_TYPE_MASK = 0x03
    _LIBUSB_TRANSFER_TYPE_INTERRUPT = 0x03
    _REQ_TYPE_CLASS_IFACE_OUT = 0x21
    _HID_REQ_SET_REPORT = 0x09
    _HID_REPORT_TYPE_OUTPUT = 0x0200
    _HID_REPORT_TYPE_FEATURE = 0x0300

    def __init__(
        self,
        usb_fd: int,
        vid: int,
        pid: int,
        bpid: int,
        enter_boot_cmd: list[int],
        use_feature_reports_for_write: bool,
        interface_number: int | None = None,
    ) -> None:
        super().__init__(
            vid,
            pid,
            bpid,
            enter_boot_cmd,
            use_feature_reports_for_write,
            interface_number=interface_number,
        )
        self.usb_fd = usb_fd
        self._lib: ctypes.CDLL | None = None
        self._ctx = ctypes.c_void_p()
        self._handle = ctypes.c_void_p()
        self._ep_in: int | None = None
        self._ep_out: int | None = None
        self._claimed_iface: int | None = None

    def open(self) -> None:
        if self.opened:
            return

        lib = _load_libusb()
        lib.libusb_set_option.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_set_option.restype = ctypes.c_int
        lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        lib.libusb_init.restype = ctypes.c_int
        lib.libusb_wrap_sys_device.argtypes = [
            ctypes.c_void_p,
            ctypes.c_intptr_t,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.libusb_wrap_sys_device.restype = ctypes.c_int
        lib.libusb_get_device.argtypes = [ctypes.c_void_p]
        lib.libusb_get_device.restype = ctypes.c_void_p
        lib.libusb_get_device_descriptor.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_LibusbDeviceDescriptor),
        ]
        lib.libusb_get_device_descriptor.restype = ctypes.c_int
        lib.libusb_get_active_config_descriptor.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.POINTER(_LibusbConfigDescriptor)),
        ]
        lib.libusb_get_active_config_descriptor.restype = ctypes.c_int
        lib.libusb_free_config_descriptor.argtypes = [
            ctypes.POINTER(_LibusbConfigDescriptor)
        ]
        lib.libusb_kernel_driver_active.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_kernel_driver_active.restype = ctypes.c_int
        lib.libusb_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_detach_kernel_driver.restype = ctypes.c_int
        lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_claim_interface.restype = ctypes.c_int
        lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_release_interface.restype = ctypes.c_int
        lib.libusb_interrupt_transfer.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint8,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint,
        ]
        lib.libusb_interrupt_transfer.restype = ctypes.c_int
        lib.libusb_control_transfer.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint8,
            ctypes.c_uint8,
            ctypes.c_uint16,
            ctypes.c_uint16,
            ctypes.c_void_p,
            ctypes.c_uint16,
            ctypes.c_uint,
        ]
        lib.libusb_control_transfer.restype = ctypes.c_int
        lib.libusb_close.argtypes = [ctypes.c_void_p]
        lib.libusb_exit.argtypes = [ctypes.c_void_p]

        # Must be set before libusb_init when running unprivileged on Android.
        lib.libusb_set_option(None, self._LIBUSB_OPTION_NO_DEVICE_DISCOVERY)
        rc = lib.libusb_init(ctypes.byref(self._ctx))
        if rc != 0:
            raise RuntimeError(f"Error: libusb_init failed (code {rc})")

        rc = lib.libusb_wrap_sys_device(
            self._ctx, ctypes.c_intptr_t(self.usb_fd), ctypes.byref(self._handle)
        )
        if rc != 0:
            lib.libusb_exit(self._ctx)
            raise RuntimeError(
                f"Error: libusb_wrap_sys_device failed for fd={self.usb_fd} (code {rc})"
            )

        dev = lib.libusb_get_device(self._handle)
        desc = _LibusbDeviceDescriptor()
        if lib.libusb_get_device_descriptor(dev, ctypes.byref(desc)) == 0:
            self.is_in_boot = desc.idProduct == self.bpid

        cfg_ptr = ctypes.POINTER(_LibusbConfigDescriptor)()
        rc = lib.libusb_get_active_config_descriptor(dev, ctypes.byref(cfg_ptr))
        if rc != 0:
            lib.libusb_close(self._handle)
            lib.libusb_exit(self._ctx)
            raise RuntimeError(
                f"Error: libusb_get_active_config_descriptor failed (code {rc})"
            )

        try:
            cfg = cfg_ptr.contents
            chosen_iface: int | None = None
            chosen_ep_in: int | None = None
            chosen_ep_out: int | None = None
            for i in range(cfg.bNumInterfaces):
                iface = cfg.interface[i]
                for a in range(iface.num_altsetting):
                    alt = iface.altsetting[a]
                    if alt.bInterfaceClass != self._HID_CLASS:
                        continue
                    if (
                        self.interface_number is not None
                        and alt.bInterfaceNumber != self.interface_number
                    ):
                        continue
                    ep_in: int | None = None
                    ep_out: int | None = None
                    for e in range(alt.bNumEndpoints):
                        ep = alt.endpoint[e]
                        xfer = ep.bmAttributes & self._LIBUSB_TRANSFER_TYPE_MASK
                        if xfer != self._LIBUSB_TRANSFER_TYPE_INTERRUPT:
                            continue
                        if ep.bEndpointAddress & self._LIBUSB_ENDPOINT_IN:
                            ep_in = ep.bEndpointAddress
                        else:
                            ep_out = ep.bEndpointAddress
                    if ep_in is not None:
                        chosen_iface = alt.bInterfaceNumber
                        chosen_ep_in = ep_in
                        chosen_ep_out = ep_out
                        break
                if chosen_iface is not None:
                    break
        finally:
            lib.libusb_free_config_descriptor(cfg_ptr)

        if chosen_iface is None or chosen_ep_in is None:
            lib.libusb_close(self._handle)
            lib.libusb_exit(self._ctx)
            raise RuntimeError(
                "Error: No matching HID interface found on wrapped USB fd "
                "(try specifying --interface <N>)"
            )

        if lib.libusb_kernel_driver_active(self._handle, chosen_iface) == 1:
            lib.libusb_detach_kernel_driver(self._handle, chosen_iface)

        rc = lib.libusb_claim_interface(self._handle, chosen_iface)
        if rc != 0:
            lib.libusb_close(self._handle)
            lib.libusb_exit(self._ctx)
            raise RuntimeError(
                f"Error: libusb_claim_interface({chosen_iface}) failed (code {rc})"
            )

        self._lib = lib
        self._claimed_iface = chosen_iface
        self._ep_in = chosen_ep_in
        self._ep_out = chosen_ep_out
        self.opened = True

    def close(self) -> None:
        if self._lib is not None and self._handle:
            if self._claimed_iface is not None:
                self._lib.libusb_release_interface(self._handle, self._claimed_iface)
            self._lib.libusb_close(self._handle)
            self._handle = ctypes.c_void_p()
        if self._lib is not None and self._ctx:
            self._lib.libusb_exit(self._ctx)
            self._ctx = ctypes.c_void_p()
        self._claimed_iface = None
        self._ep_in = None
        self._ep_out = None
        self.opened = False

    def _send_hid_report(self, report_type: int, data: list[int]) -> int:
        assert self._lib is not None and self._claimed_iface is not None
        payload = bytes(data)
        buf = (ctypes.c_uint8 * len(payload)).from_buffer_copy(payload)
        w_value = report_type | self.DEVICE_REPORT_ID
        rc = self._lib.libusb_control_transfer(
            self._handle,
            self._REQ_TYPE_CLASS_IFACE_OUT,
            self._HID_REQ_SET_REPORT,
            w_value,
            self._claimed_iface,
            buf,
            len(payload),
            5000,
        )
        if rc < 0:
            raise RuntimeError(f"Error: HID SET_REPORT failed (code {rc})")
        return rc

    def write(self, data: list[int]) -> int:
        if not self.opened or self._lib is None:
            raise RuntimeError("Error: Writing to device before opening")
        if self._ep_out is not None:
            payload = bytes(data)
            buf = (ctypes.c_uint8 * len(payload)).from_buffer_copy(payload)
            transferred = ctypes.c_int(0)
            rc = self._lib.libusb_interrupt_transfer(
                self._handle,
                self._ep_out,
                buf,
                len(payload),
                ctypes.byref(transferred),
                5000,
            )
            if rc != 0:
                raise RuntimeError(f"Error: USB interrupt write failed (code {rc})")
            return transferred.value
        return self._send_hid_report(self._HID_REPORT_TYPE_OUTPUT, data)

    def write_data(self, data: list[int]) -> int:
        if not self.opened or self._lib is None:
            raise RuntimeError("Error: Writing to device before opening")
        if not self.use_feature_reports_for_write:
            return self.write(data)
        return self._send_hid_report(self._HID_REPORT_TYPE_FEATURE, data)

    def read(self, read_size: int) -> list[int]:
        if not self.opened or self._lib is None or self._ep_in is None:
            raise RuntimeError("Error: Reading from device before opening")
        buf = (ctypes.c_uint8 * read_size)()
        transferred = ctypes.c_int(0)
        rc = self._lib.libusb_interrupt_transfer(
            self._handle,
            self._ep_in,
            buf,
            read_size,
            ctypes.byref(transferred),
            5000,
        )
        if rc != 0:
            raise RuntimeError(f"Error: USB interrupt read failed (code {rc})")
        return list(buf[: transferred.value])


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


def run_update(
    config: dict[str, Any],
    data: bytes,
    interface_number: int | None = None,
    explicit_path: str | None = None,
    usb_fd: int | None = None,
) -> None:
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
    if usb_fd is not None:
        device: SsDevice = TermuxUsbDevice(
            usb_fd,
            dev_vid,
            config["dev_pid"],
            config["dev_bpid"],
            enter_boot_cmd,
            use_feature_reports_for_write,
            interface_number=interface_number,
        )
    else:
        device = SsDevice(
            dev_vid,
            config["dev_pid"],
            config["dev_bpid"],
            enter_boot_cmd,
            use_feature_reports_for_write,
            interface_number=interface_number,
            explicit_path=explicit_path,
        )
    device.open()

    if requires_boot:
        print("We require bootloader mode")
        if device.is_in_bootloader():
            print("Already in bootloader mode")
        else:
            print("Entering bootloader")
            device.reset(True, config["protocol_data"]["fs_id"])
            if usb_fd is not None:
                raise RuntimeError(
                    "Device reset into bootloader mode. Re-run with termux-usb "
                    "on the new bootloader USB device path to finish flashing."
                )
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
        "--interface",
        type=int,
        default=None,
        metavar="N",
        help="Select HID interface number N instead of filtering by usage_page/usage (helpful on Android/Termux)",
    )
    parser.add_argument(
        "--path",
        dest="device_path",
        default=None,
        metavar="PATH",
        help="Open a specific HID device path directly (e.g. 1-1.3.3:1.3)",
    )
    parser.add_argument(
        "--usb-fd",
        type=int,
        default=None,
        metavar="FD",
        help="Optional open USB file descriptor (for non-rooted Android via termux-usb)",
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
    run_update(
        config,
        data,
        interface_number=args.interface,
        explicit_path=args.device_path,
        usb_fd=args.usb_fd,
    )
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
