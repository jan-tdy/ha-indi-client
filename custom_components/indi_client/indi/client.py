"""Asyncio client for the INDI protocol.

This client connects to ``indiserver`` as *just another client*, the same
way CCDciel, KStars/EKOS or ``indi_getprop`` would. It does not take
exclusive ownership of any device: it reads whatever properties the
server broadcasts (which already reflects changes made by other clients)
and can send its own ``new*Vector`` commands to change them.

BLOB (image) data is opt-in per the INDI spec: a driver only starts
sending it once a client asks via ``enableBLOB`` (see ``enable_blob``
below). Until then, no large binary payloads reach this client.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import re
import time
from collections.abc import Callable
from xml.etree import ElementTree as ET

from .model import INDIElement, INDIProperty
from .protocol import (
    build_enable_blob,
    build_get_properties,
    build_new_vector,
    format_number,
    parse_number,
    split_first_element,
)

_LOGGER = logging.getLogger(__name__)

MAX_MESSAGES = 25
_WHITESPACE_RE = re.compile(r"\s+")

_VECTOR_TAGS = {
    "defTextVector": "Text",
    "defNumberVector": "Number",
    "defSwitchVector": "Switch",
    "defLightVector": "Light",
    "defBLOBVector": "BLOB",
    "setTextVector": "Text",
    "setNumberVector": "Number",
    "setSwitchVector": "Switch",
    "setLightVector": "Light",
    "setBLOBVector": "BLOB",
}

_BLOB_VECTOR_PREFIXES = (b"<defBLOBVector", b"<setBLOBVector")


def _is_blob_vector_bytes(raw: bytes) -> bool:
    """Cheaply sniff whether ``raw`` is a BLOB vector, before parsing it.

    ``split_first_element`` always returns element bytes starting right
    at ``<`` (no leading whitespace), so a plain prefix check is enough
    and avoids running the XML parser just to decide where to route the
    element.
    """
    return raw.startswith(_BLOB_VECTOR_PREFIXES)


def _parse_blob_element(raw: bytes) -> tuple[ET.Element, dict[str, bytes | None]]:
    """Parse one BLOB vector and decode its payloads.

    This is the CPU-heavy half of handling a BLOB element - XML parsing
    and base64-decoding a multi-megabyte camera frame are real work, not
    I/O, so it is run in a thread executor (see
    :meth:`INDIClient._handle_blob_element`) instead of blocking the
    asyncio event loop. It has no side effects on client state: results
    are merged back in by :meth:`INDIClient._handle_vector`, on the loop.

    A decoded value of ``None`` means that element's payload failed to
    base64-decode (surfaced by the caller the same way the synchronous
    path does, via ``had_invalid_blob``).
    """
    elem = ET.fromstring(raw)
    decoded: dict[str, bytes | None] = {}
    for child in elem:
        if not child.tag.startswith(("def", "one")):
            continue
        element_name = child.get("name")
        if not element_name:
            continue
        value_text = (child.text or "").strip()
        if not value_text:
            continue
        cleaned = _WHITESPACE_RE.sub("", value_text)
        try:
            decoded[element_name] = base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError):
            decoded[element_name] = None
    return elem, decoded


class INDIClientError(Exception):
    """Base error for the INDI client."""


class INDIConnectionError(INDIClientError):
    """Raised when the connection to indiserver could not be established."""


class INDIClient:
    """Minimal, event-driven INDI client."""

    _RECONNECT_INITIAL_DELAY = 5.0
    _RECONNECT_MAX_DELAY = 60.0
    # INDI has no protocol-level heartbeat, so a half-open socket (peer
    # vanished without a FIN/RST - a VPN drop, a sleeping machine, a hard
    # network reset) looks identical to a healthy but quiet connection:
    # `self._reader.read()` just blocks forever. The watchdog below
    # probes with a harmless getProperties once nothing has arrived for
    # a while, then forces a reconnect if that still gets no response.
    _WATCHDOG_CHECK_INTERVAL = 15.0
    _WATCHDOG_PING_AFTER_IDLE = 60.0
    _WATCHDOG_DEAD_AFTER_IDLE = 120.0
    # Safety cap on how much unparsed data may be buffered waiting for one
    # element to complete. Generous enough for a legitimate, multi-megapixel
    # camera frame (base64 runs ~1.33x the raw byte count) but still finite,
    # so a corrupt stream or a hostile/broken peer that never closes a tag
    # can't grow self._buffer without bound (see issue #26) - it forces a
    # reconnect instead.
    _MAX_BUFFER_SIZE = 256 * 1024 * 1024

    def __init__(self, host: str, port: int, *, connect_timeout: float = 5.0) -> None:
        self.host = host
        self.port = port
        self.connected = False
        self.devices: dict[str, dict[str, INDIProperty]] = {}
        self.messages: dict[str, list[tuple[str, str]]] = {}

        self.on_property_defined: Callable[[INDIProperty], None] | None = None
        self.on_property_updated: Callable[[INDIProperty], None] | None = None
        self.on_blob_received: Callable[[INDIProperty, INDIElement], None] | None = None
        self.on_property_deleted: Callable[[str, str | None], None] | None = None
        self.on_message: Callable[[str, str, str], None] | None = None
        self.on_connection_changed: Callable[[bool], None] | None = None

        self._connect_timeout = connect_timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        # A bytearray (not bytes) so new data can be appended in place -
        # `bytearray.extend` is amortized O(1), whereas `bytes + bytes`
        # copies the whole (potentially multi-megabyte) buffer on every
        # socket read (see issue #26).
        self._buffer = bytearray()
        self._parse_resume: tuple[int, int, int] | None = None
        self._read_task: asyncio.Task | None = None
        self._watchdog_task: asyncio.Task | None = None
        self._last_data_at = 0.0
        # BLOB enablement is per-connection (see enable_blob below), so a
        # reconnect must replay it - otherwise the driver silently stops
        # sending frames for every BLOB vector a camera entity enabled on
        # the previous connection.
        self._enabled_blobs: dict[tuple[str, str | None], str] = {}

    async def connect(self) -> None:
        """Open the TCP connection to indiserver.

        This does *not* yet start reading data or request properties -
        call :meth:`start` for that once every consumer of this client's
        callbacks (e.g. every Home Assistant entity platform) has
        subscribed, so no def*Vector/message is missed by a callback
        that isn't wired up yet.
        """
        await self._open_connection()
        self._last_data_at = time.monotonic()
        self.connected = True
        if self.on_connection_changed:
            self.on_connection_changed(True)

    async def _open_connection(self) -> None:
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout=self._connect_timeout
            )
        except (OSError, asyncio.TimeoutError) as err:
            raise INDIConnectionError(str(err)) from err

    async def start(self) -> None:
        """Start the read loop and request property definitions."""
        self._read_task = asyncio.ensure_future(self._read_loop())
        self._watchdog_task = asyncio.ensure_future(self._watchdog_loop())
        await self._send(build_get_properties())

    async def disconnect(self) -> None:
        """Close the connection and stop the read loop."""
        if self._read_task is not None:
            self._read_task.cancel()
            self._read_task = None
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            self._watchdog_task = None
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except OSError:
                pass
        self._reader = None
        self._writer = None
        if self.connected:
            self.connected = False
            if self.on_connection_changed:
                self.on_connection_changed(False)

    async def refresh(self, device: str | None = None) -> None:
        """Re-request property definitions, optionally for one device."""
        await self._send(build_get_properties(device=device))

    def _current_values(self, device: str, name: str) -> dict[str, str]:
        """Return a vector's current element values as wire-format strings.

        Some drivers reject a ``new*Vector`` that only lists the elements
        being changed and require every element of the vector on each
        request. Callers build on top of this so a partial ``values``
        dict from an entity or the ``set_property`` service still ends up
        sending the whole vector.
        """
        prop = self.devices.get(device, {}).get(name)
        if prop is None:
            return {}
        values: dict[str, str] = {}
        for element_name, element in prop.elements.items():
            if element.value is None:
                continue
            if prop.ptype == "Number":
                values[element_name] = format_number(element.value, element.format)
            else:
                values[element_name] = str(element.value)
        return values

    async def set_number(self, device: str, name: str, values: dict[str, float]) -> None:
        """Send a ``newNumberVector``, with the rest of the vector's
        elements carried forward at their current value - see
        ``_current_values``."""
        prop = self.devices.get(device, {}).get(name)
        payload = self._current_values(device, name)
        for element_name, value in values.items():
            fmt = None
            if prop is not None and element_name in prop.elements:
                fmt = prop.elements[element_name].format
            payload[element_name] = format_number(value, fmt)
        await self._send(build_new_vector("Number", device, name, payload))

    async def set_text(self, device: str, name: str, values: dict[str, str]) -> None:
        """Send a ``newTextVector``, with the rest of the vector's
        elements carried forward at their current value - see
        ``_current_values``."""
        payload = self._current_values(device, name)
        payload.update(values)
        await self._send(build_new_vector("Text", device, name, payload))

    async def set_switch(self, device: str, name: str, values: dict[str, str]) -> None:
        """Send a ``newSwitchVector`` (values: 'On'/'Off'), with the rest
        of the vector's elements carried forward at their current value -
        see ``_current_values``.

        For an exclusive vector (``rule`` ``OneOfMany``/``AtMostOne``),
        turning one element "On" also turns every other element "Off" in
        the same request, instead of sending a stale "On" for whichever
        element was previously selected alongside the new one.
        """
        prop = self.devices.get(device, {}).get(name)
        payload = self._current_values(device, name)
        payload.update(values)
        if prop is not None and prop.rule in ("OneOfMany", "AtMostOne"):
            turned_on = {element_name for element_name, value in values.items() if value == "On"}
            if turned_on:
                for element_name in payload:
                    if element_name not in turned_on:
                        payload[element_name] = "Off"
        await self._send(build_new_vector("Switch", device, name, payload))

    async def enable_blob(self, device: str, name: str | None = None, mode: str = "Also") -> None:
        """Ask the driver to start sending BLOB (image) data for a property.

        Must be called (once per device/vector) before any image data for
        it will actually arrive - see the module docstring. Remembered so
        it can be replayed after a reconnect (see ``_read_loop``), since
        BLOB enablement does not survive a dropped TCP connection.
        """
        self._enabled_blobs[(device, name)] = mode
        await self._send(build_enable_blob(device, name, mode))

    async def _send(self, data: bytes) -> None:
        if self._writer is None:
            raise INDIConnectionError("Not connected to indiserver")
        self._writer.write(data)
        await self._writer.drain()

    async def _read_loop(self) -> None:
        """Read INDI elements until the connection is lost, then keep
        reconnecting (with backoff) and resuming - this runs for the
        whole lifetime of a started client. Cancelling this task (as
        :meth:`disconnect` does) is the only way to stop it for good.
        """
        while True:
            await self._read_until_disconnected()

            # Drop the reader/writer so _send() fails cleanly with
            # INDIConnectionError instead of writing to a broken socket
            # while a reconnect is pending. On a plain connection drop
            # the socket is already dead, but an unexpected exception
            # from element handling can leave a perfectly healthy
            # connection behind - close it explicitly so its fd isn't
            # leaked.
            if self._writer is not None:
                self._writer.close()
            self._reader = None
            self._writer = None
            self.connected = False
            if self.on_connection_changed:
                self.on_connection_changed(False)
            # The server's state as we knew it (self.devices) is stale
            # once the socket drops - indiserver may come back with a
            # different set of drivers running (or none at all), and
            # without this, entities for devices that never reappear
            # would keep reporting "available" with stale, possibly
            # months-old values forever (ghost entities - see issue
            # #25). A fresh getProperties on reconnect redefines
            # whatever is actually still there, from scratch.
            stale_devices = list(self.devices)
            self.devices.clear()
            if self.on_property_deleted:
                for device in stale_devices:
                    self.on_property_deleted(device, None)
            await self._reconnect_and_resync()

    async def _reconnect_and_resync(self) -> None:
        """Reconnect, then replay the handshake (getProperties and any
        enableBLOB), retrying from scratch if the connection drops again
        before the handshake finishes.

        ``_reconnect_with_backoff`` only promises the TCP connect itself
        succeeded - a send right after can still fail (the peer closing
        the socket again immediately, a reset mid-``drain``, ...). Left
        uncaught, that exception would escape the ``while True`` loop in
        :meth:`_read_loop` and kill the read task for good, freezing the
        integration (it never reconnects again) - see issue #41.
        """
        while True:
            await self._reconnect_with_backoff()
            try:
                await self._send(build_get_properties())
                # BLOB enablement is per-connection, not per-vector - the
                # redefined defBLOBVectors will be deduplicated by callers
                # (e.g. camera.py's `added` set) and never trigger a fresh
                # enable_blob() call, so replay it ourselves here.
                for (device, name), mode in self._enabled_blobs.items():
                    await self._send(build_enable_blob(device, name, mode))
            except (INDIClientError, ConnectionError, OSError) as err:
                _LOGGER.debug(
                    "Connection to indiserver at %s:%s dropped before the "
                    "post-reconnect handshake finished: %s; reconnecting",
                    self.host,
                    self.port,
                    err,
                )
                if self._writer is not None:
                    self._writer.close()
                self._reader = None
                self._writer = None
                self.connected = False
                if self.on_connection_changed:
                    self.on_connection_changed(False)
                continue
            return

    async def _read_until_disconnected(self) -> None:
        """Read elements until the connection drops, then return."""
        assert self._reader is not None
        try:
            while True:
                chunk = await self._reader.read(65536)
                if not chunk:
                    return
                self._last_data_at = time.monotonic()
                self._buffer.extend(chunk)
                if len(self._buffer) > self._MAX_BUFFER_SIZE:
                    _LOGGER.warning(
                        "Buffered %d bytes from indiserver at %s:%s without "
                        "completing an element; forcing a reconnect (corrupt "
                        "stream, or a BLOB larger than expected)",
                        len(self._buffer),
                        self.host,
                        self.port,
                    )
                    return
                while True:
                    buf_len_before = len(self._buffer)
                    element_bytes, self._buffer, self._parse_resume = split_first_element(
                        self._buffer, self._parse_resume
                    )
                    if element_bytes is None:
                        # A still-incomplete element leaves the buffer
                        # unchanged - only then do we need more socket
                        # data. A dropped garbage byte shrinks it, so keep
                        # resyncing from what's already buffered instead
                        # of blocking on a read that may never come.
                        if len(self._buffer) == buf_len_before:
                            break
                        continue
                    if _is_blob_vector_bytes(element_bytes):
                        await self._handle_blob_element(element_bytes)
                    else:
                        self._handle_bytes(element_bytes)
        except (ConnectionError, OSError) as err:
            _LOGGER.debug("INDI connection to %s:%s lost: %s", self.host, self.port, err)
        except Exception:  # noqa: BLE001 - never let the read loop die silently
            _LOGGER.exception(
                "Unexpected error reading from INDI server at %s:%s; reconnecting",
                self.host,
                self.port,
            )

    async def _reconnect_with_backoff(self) -> None:
        """Keep retrying the TCP connection until it succeeds.

        Cancelling the surrounding task (e.g. via :meth:`disconnect`) is
        the only way out of this loop.
        """
        self._buffer = bytearray()
        self._parse_resume = None
        delay = self._RECONNECT_INITIAL_DELAY
        while True:
            await asyncio.sleep(delay)
            try:
                await self._open_connection()
            except INDIConnectionError as err:
                delay = min(delay * 2, self._RECONNECT_MAX_DELAY)
                _LOGGER.debug(
                    "Reconnect to indiserver at %s:%s failed: %s (retrying in %.0fs)",
                    self.host,
                    self.port,
                    err,
                    delay,
                )
                continue
            self._last_data_at = time.monotonic()
            self.connected = True
            if self.on_connection_changed:
                self.on_connection_changed(True)
            return

    async def _watchdog_loop(self) -> None:
        """Detect a half-open socket and force a reconnect.

        Runs for the whole lifetime of a started client, same as
        :meth:`_read_loop`. Cancelling this task (as :meth:`disconnect`
        does) is the only way to stop it for good.
        """
        last_ping_at = 0.0
        while True:
            await asyncio.sleep(self._WATCHDOG_CHECK_INTERVAL)
            if not self.connected or self._writer is None:
                continue
            idle = time.monotonic() - self._last_data_at
            if idle < self._WATCHDOG_PING_AFTER_IDLE:
                continue
            if idle >= self._WATCHDOG_DEAD_AFTER_IDLE:
                _LOGGER.warning(
                    "No data from indiserver at %s:%s for %.0fs; forcing a "
                    "reconnect (likely a half-open socket)",
                    self.host,
                    self.port,
                    idle,
                )
                # Closing the transport from our side unblocks the
                # read loop's pending `self._reader.read()` with an EOF,
                # handing control straight back to its normal
                # disconnect/reconnect handling - no duplicate cleanup
                # logic needed here.
                self._writer.close()
                continue
            # Idle for a while but not yet declared dead: ping once per
            # watchdog tick with a harmless getProperties, so a merely
            # quiet (but healthy) connection gets a chance to prove
            # itself before we tear it down.
            if time.monotonic() - last_ping_at >= self._WATCHDOG_CHECK_INTERVAL:
                last_ping_at = time.monotonic()
                try:
                    await self._send(build_get_properties())
                except INDIClientError:
                    pass

    def _handle_bytes(self, raw: bytes) -> None:
        try:
            elem = ET.fromstring(raw)
        except ET.ParseError as err:
            _LOGGER.debug("Ignoring malformed INDI element (%s): %.200r", err, raw)
            return
        self._handle_element(elem)

    async def _handle_blob_element(self, raw: bytes) -> None:
        """Parse+decode a BLOB vector off-loop, then merge it in on-loop.

        See :func:`_parse_blob_element` for why this is split out: the
        expensive parsing/decoding runs in a thread executor, while the
        actual state update and callback dispatch (which may reach into
        Home Assistant) still happens here, on the event loop.
        """
        loop = asyncio.get_running_loop()
        try:
            elem, decoded = await loop.run_in_executor(None, _parse_blob_element, raw)
        except ET.ParseError as err:
            _LOGGER.debug("Ignoring malformed INDI element (%s): %.200r", err, raw)
            return
        self._handle_vector(elem, is_def=elem.tag.startswith("def"), decoded_blobs=decoded)

    def _handle_element(self, elem: ET.Element) -> None:
        tag = elem.tag
        if tag in _VECTOR_TAGS:
            self._handle_vector(elem, is_def=tag.startswith("def"))
        elif tag == "delProperty":
            self._handle_del_property(elem)
        elif tag == "message":
            self._handle_message(elem)
        else:
            _LOGGER.debug("Unhandled INDI element: %s", tag)

    def _handle_vector(
        self,
        elem: ET.Element,
        *,
        is_def: bool,
        decoded_blobs: dict[str, bytes | None] | None = None,
    ) -> None:
        ptype = _VECTOR_TAGS[elem.tag]
        device = elem.get("device", "")
        name = elem.get("name", "")
        if not device or not name:
            return

        props = self.devices.setdefault(device, {})
        prop = props.get(name)
        if prop is None:
            prop = INDIProperty(
                device=device,
                name=name,
                label=elem.get("label", name),
                group=elem.get("group", ""),
                ptype=ptype,
                state=elem.get("state", "Idle"),
                perm=elem.get("perm", "ro"),
                rule=elem.get("rule"),
                timeout=_safe_float(elem.get("timeout")) or 0.0,
            )
            props[name] = prop
        else:
            if elem.get("state"):
                prop.state = elem.get("state")
            if elem.get("label"):
                prop.label = elem.get("label")
            if is_def:
                prop.ptype = ptype
                prop.group = elem.get("group", "")
                prop.perm = elem.get("perm", "ro")
                prop.rule = elem.get("rule")
                prop.timeout = _safe_float(elem.get("timeout")) or 0.0

        had_invalid_blob = False
        received_blob_elements: list[INDIElement] = []
        defined_element_names: set[str] = set()
        for child in elem:
            if not child.tag.startswith(("def", "one")):
                continue
            element_name = child.get("name")
            if not element_name:
                continue
            if is_def:
                defined_element_names.add(element_name)
            value_text = (child.text or "").strip()
            existing = prop.elements.get(element_name)
            element_obj = existing or INDIElement(name=element_name, label=child.get("label", element_name))

            if ptype == "Number":
                try:
                    element_obj.value = parse_number(value_text)
                except ValueError:
                    _LOGGER.debug("Could not parse INDI number %r for %s.%s", value_text, name, element_name)
                if "format" in child.attrib:
                    element_obj.format = child.get("format")
                if "min" in child.attrib:
                    element_obj.min = _safe_float(child.get("min"))
                if "max" in child.attrib:
                    element_obj.max = _safe_float(child.get("max"))
                if "step" in child.attrib:
                    element_obj.step = _safe_float(child.get("step"))
            elif ptype == "BLOB":
                # defBLOB declares the property but rarely carries data;
                # the actual image arrives later via setBLOBVector, and
                # only once enable_blob() has been called for it.
                if child.get("format"):
                    element_obj.format = child.get("format")
                if decoded_blobs is not None:
                    # Already parsed+decoded off-loop by
                    # _handle_blob_element/_parse_blob_element - just
                    # merge the result in (None means decoding failed).
                    if element_name in decoded_blobs:
                        decoded = decoded_blobs[element_name]
                        if decoded is None:
                            _LOGGER.debug(
                                "Could not base64-decode BLOB %s.%s", name, element_name
                            )
                            had_invalid_blob = True
                        else:
                            element_obj.value = decoded
                            if not is_def and decoded:
                                received_blob_elements.append(element_obj)
                elif value_text:
                    # Line-wrapped base64 (embedded newlines every ~72
                    # chars) is normal wire formatting, not corruption -
                    # strip all whitespace first, then validate strictly
                    # so genuinely malformed data raises instead of
                    # silently decoding into a corrupt image.
                    cleaned = _WHITESPACE_RE.sub("", value_text)
                    try:
                        element_obj.value = base64.b64decode(cleaned, validate=True)
                        if not is_def and element_obj.value:
                            received_blob_elements.append(element_obj)
                    except (binascii.Error, ValueError) as err:
                        _LOGGER.debug(
                            "Could not base64-decode BLOB %s.%s: %s", name, element_name, err
                        )
                        had_invalid_blob = True
            else:
                element_obj.value = value_text

            if is_def and child.get("label"):
                element_obj.label = child.get("label")

            prop.elements[element_name] = element_obj

        if is_def:
            for element_name in prop.elements.keys() - defined_element_names:
                del prop.elements[element_name]

        if had_invalid_blob:
            # Don't tell subscribers (e.g. a camera entity) this property
            # "updated" when the only thing that changed was unusable -
            # they'd keep showing the last good frame instead.
            return

        callback = self.on_property_defined if is_def else self.on_property_updated
        if callback:
            callback(prop)
        if not is_def and self.on_blob_received:
            for element in received_blob_elements:
                self.on_blob_received(prop, element)

        message = elem.get("message")
        if message:
            self._store_message(device, elem.get("timestamp", ""), message)

    def _handle_del_property(self, elem: ET.Element) -> None:
        device = elem.get("device", "")
        name = elem.get("name")
        if not device:
            return
        if name:
            props = self.devices.get(device)
            if props is not None:
                props.pop(name, None)
        else:
            self.devices.pop(device, None)
        if self.on_property_deleted:
            self.on_property_deleted(device, name)
        message = elem.get("message")
        if message:
            self._store_message(device, elem.get("timestamp", ""), message)

    def _handle_message(self, elem: ET.Element) -> None:
        device = elem.get("device", "")
        message = elem.get("message", "")
        self._store_message(device, elem.get("timestamp", ""), message)

    def _store_message(self, device: str, timestamp: str, message: str) -> None:
        bucket = self.messages.setdefault(device or "_server", [])
        bucket.append((timestamp, message))
        del bucket[:-MAX_MESSAGES]
        if self.on_message:
            self.on_message(device, timestamp, message)


def _safe_float(value: str | None) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except ValueError:
        return None
