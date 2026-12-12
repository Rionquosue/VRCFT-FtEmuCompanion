"""The full-body track of a Recorder recording: the headset, both controllers and every generic tracker, read from
SteamVR as a Background application (it never starts SteamVR), at RATE times a second in SteamVR's standing space,
into a working file next to the output (NAME.mkv.recording.fbtrack.json). Attached to the .mkv as body.fbtrack.json.
Windows only, through Valve's openvr_api.dll (ThirdParty/OpenVR, BSD 3-Clause)."""

from __future__ import annotations

import ctypes
import datetime
import json
import math
import os
import threading
import time

from . import steamvr

FORMAT = "RiryTools.FBTrack"
VERSION = 1
RATE = 60
ATTACHMENT_NAME = "body.fbtrack.json"
ATTACHMENT_TYPE = "application/json"

_INTERFACE = b"FnTable:IVRSystem_026"
_STANDING = 1
_MAX_DEVICES = 64
_CLASSES = {1: "hmd", 2: "controller", 3: "tracker"}
_ROLES = {1: "left", 2: "right"}
_SERIAL = 1002
_CONTROLLER_TYPE = 7000
# IVRSystem_026's function table (openvr_capi.h, OpenVR SDK 2.15.6).
_POSES, _ROLE, _CLASS, _STRING = 12, 19, 20, 28


class _Matrix34(ctypes.Structure):
    _fields_ = [("m", (ctypes.c_float * 4) * 3)]


class _Vector3(ctypes.Structure):
    _fields_ = [("v", ctypes.c_float * 3)]


class _Pose(ctypes.Structure):
    _fields_ = [("matrix", _Matrix34), ("velocity", _Vector3), ("angular", _Vector3), ("result", ctypes.c_int),
                ("valid", ctypes.c_bool), ("connected", ctypes.c_bool)]


def working_file(output: str) -> str:
    return output + ".recording.fbtrack.json"


def _quaternion(m) -> list[float]:
    """The rotation of a 3x4 row-major matrix as x, y, z, w."""
    trace = m[0][0] + m[1][1] + m[2][2]
    if trace > 0:
        s = math.sqrt(trace + 1.0) * 2
        w, x, y, z = 0.25 * s, (m[2][1] - m[1][2]) / s, (m[0][2] - m[2][0]) / s, (m[1][0] - m[0][1]) / s
    elif m[0][0] > m[1][1] and m[0][0] > m[2][2]:
        s = math.sqrt(1.0 + m[0][0] - m[1][1] - m[2][2]) * 2
        w, x, y, z = (m[2][1] - m[1][2]) / s, 0.25 * s, (m[0][1] + m[1][0]) / s, (m[0][2] + m[2][0]) / s
    elif m[1][1] > m[2][2]:
        s = math.sqrt(1.0 + m[1][1] - m[0][0] - m[2][2]) * 2
        w, x, y, z = (m[0][2] - m[2][0]) / s, (m[0][1] + m[1][0]) / s, 0.25 * s, (m[1][2] + m[2][1]) / s
    else:
        s = math.sqrt(1.0 + m[2][2] - m[0][0] - m[1][1]) * 2
        w, x, y, z = (m[1][0] - m[0][1]) / s, (m[0][2] + m[2][0]) / s, (m[1][2] + m[2][1]) / s, 0.25 * s
    return [x, y, z, w]


class Track:
    """Started with Track.start; None when this is not Windows or SteamVR is not running (the log says so). close()
    stops sampling and finishes the working file."""

    def __init__(self, path: str, now, log):
        self.path = path
        self._now = now
        self._log = log
        self._table = None
        self._devices: list[dict] = []
        self._slots: dict[int, int] = {}
        self._frames = 0
        self._first = True
        self._stop = threading.Event()
        self._file = None
        self._thread = None

    @staticmethod
    def start(output: str, now, log) -> "Track | None":
        if os.name != "nt":
            log("No full-body track: reading SteamVR is for Windows.")
            return None
        try:
            table = steamvr.acquire(steamvr.BACKGROUND, _INTERFACE)
        except RuntimeError as error:
            log("No full-body track: %s" % error)
            return None
        if table is None:
            log("No full-body track: SteamVR is not running.")
            return None
        track = Track(working_file(output), now, log)
        track._table = table
        try:
            track._file = open(track.path, "x", encoding="utf-8", newline="\n")
        except OSError:
            steamvr.release()
            raise
        track._file.write('{"format":%s,"version":%d,"created":%s,"universe":"standing","axes":"openvr","rate":%d,"frames":[' % (
            json.dumps(FORMAT), VERSION,
            json.dumps(datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")), RATE))
        track._thread = threading.Thread(target=track._run, name="FBTrack", daemon=True)
        track._thread.start()
        log("Recording the full-body track from SteamVR (headset, controllers, trackers).")
        return track

    @property
    def frames(self) -> int:
        return self._frames

    def _function(self, index, restype, *argtypes):
        return ctypes.CFUNCTYPE(restype, *argtypes)(self._table[index])

    def _run(self):
        poses = (_Pose * _MAX_DEVICES)()
        get_poses = self._function(_POSES, None, ctypes.c_int, ctypes.c_float, ctypes.POINTER(_Pose), ctypes.c_uint32)
        interval = 1.0 / RATE
        following = time.perf_counter()
        last_flush = following
        while not self._stop.is_set():
            t = self._now()
            get_poses(_STANDING, 0.0, poses, _MAX_DEVICES)
            frame = {}
            for index in range(_MAX_DEVICES):
                pose = poses[index]
                if not pose.connected or not pose.valid:
                    continue
                slot = self._slot(index)
                if slot < 0:
                    continue
                m = pose.matrix.m
                frame[str(slot)] = [round(m[0][3], 5), round(m[1][3], 5), round(m[2][3], 5)] + [round(v, 6) for v in _quaternion(m)]
            if frame:
                self._file.write(("\n" if self._first else ",\n") + json.dumps({"t": round(t, 4), "p": frame}, separators=(",", ":")))
                self._first = False
                self._frames += 1
            if time.perf_counter() - last_flush >= 1.0:
                self._file.flush()
                last_flush = time.perf_counter()
            following += interval
            wait = following - time.perf_counter()
            if wait > 0:
                self._stop.wait(wait)
            else:
                following = time.perf_counter()

    def _slot(self, index: int) -> int:
        """The device's place in the devices list, added the first time it is seen; -1 for a class not recorded."""
        if index in self._slots:
            return self._slots[index]
        kind = _CLASSES.get(self._function(_CLASS, ctypes.c_int, ctypes.c_uint32)(index))
        if kind is None:
            self._slots[index] = -1
            return -1
        device = {"index": index, "class": kind, "serial": self._string(index, _SERIAL), "type": self._string(index, _CONTROLLER_TYPE)}
        if kind == "controller":
            device["role"] = _ROLES.get(self._function(_ROLE, ctypes.c_int, ctypes.c_uint32)(index), "")
        self._slots[index] = len(self._devices)
        self._devices.append(device)
        self._log("Full-body track: %s %s found." % (kind, device["serial"] or "#%d" % index))
        return self._slots[index]

    def _string(self, index: int, prop: int) -> str:
        buffer = ctypes.create_string_buffer(256)
        error = ctypes.c_int(0)
        read = self._function(_STRING, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32,
                              ctypes.POINTER(ctypes.c_int))
        read(index, prop, buffer, 256, ctypes.byref(error))
        return buffer.value.decode("utf-8", "replace") if error.value == 0 else ""

    def close(self) -> None:
        """Stops sampling and finishes the working file with the devices list."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self._table is not None:
            steamvr.release()
            self._table = None
        if self._file is not None:
            self._file.write('\n],"devices":%s}\n' % json.dumps(self._devices, separators=(",", ":")))
            self._file.close()
            self._file = None

# ============================================================================
# GLOSSARY: Full-body track
# ============================================================================
#
# tracking (this file)     The Recorder's full-body track (Windows), through ThirdParty/OpenVR/openvr_api.dll.
#   FORMAT / VERSION         "RiryTools.FBTrack", 1.
#   RATE                     60 samples a second.
#   ATTACHMENT_NAME / _TYPE  body.fbtrack.json, application/json: the .mkv's second attachment.
#   working_file(output)     NAME.mkv.recording.fbtrack.json, next to the output.
#   Track.start(output, now, log)  As a Background application (steamvr.acquire; never starts SteamVR): None, logged,
#                            when this is not Windows or SteamVR is not running. Samples on its own thread.
#   Track.frames             Frames written so far.
#   Track.close()            Stops the thread, steamvr.release, writes the devices list and closes the file.
#   File                     One JSON object: format, version, created, universe "standing", axes "openvr" (right-handed,
#                            metres, -Z forward), rate, frames [{t: seconds on the recording's clock, p: {slot:
#                            [px, py, pz, qx, qy, qz, qw]}}] (valid poses only), devices [{index, class hmd|controller|
#                            tracker, serial, type (Prop_ControllerType_String), role left|right for controllers}]; a
#                            slot is a device's place in devices.
#   Function table           IVRSystem_026 (OpenVR SDK 2.15.6): GetDeviceToAbsoluteTrackingPose 12,
#                            GetControllerRoleForTrackedDeviceIndex 19, GetTrackedDeviceClass 20,
#                            GetStringTrackedDeviceProperty 28.
