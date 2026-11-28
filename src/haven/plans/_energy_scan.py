"""A bluesky plan to scan the X-ray energy and capture detector signals."""

import logging
import operator
import uuid
from collections.abc import Mapping
from functools import partial, reduce

from bluesky import Msg
from bluesky import plan_stubs as bps
from bluesky import plans as bp
from bluesky import preprocessors as bpp
from bluesky.protocols import (
    Movable,
    Readable,
)
from bluesky.utils import MsgGenerator
from cycler import Cycler, cycler
from ophyd_async.core import Device, TriggerInfo
from scanspec.core import Path
from scanspec.specs import Spec
from typing_extensions import NotRequired, TypedDict

from haven.constants import edge_energy
from haven.devices.undulator import PlanarUndulator
from haven.instrument import beamline
from haven.protocols import DetectorList

from ._prepare import prepare_per_event

__all__ = ["energy_scan_from_scanspec"]


log = logging.getLogger(__name__)


def d_spacing(energy_devices) -> MsgGenerator[float]:
    d_spacings = {}
    for device in energy_devices:
        d_signal = getattr(device, "d_spacing", None)
        parent = getattr(device, "parent", None)
        d_signal = d_signal or getattr(parent, "d_spacing", None)
        if d_signal is None:
            continue
        reading = yield from bps.read(d_signal)
        if reading is None:
            log.warning(f"Did not receive reading for {device.name} d-spacing.")
            continue
        d_spacings[d_signal.name] = reading[d_signal.name]["value"]
    if len(d_spacings) == 1:
        # Only 1 mono, so just include the 1-and-only d-spacing
        return next(iter(d_spacings.values()))
    elif len(d_spacings) > 1:
        # More than 1 mono, so include all d-spacings
        return d_spacings


def resolve_E0(E0: float | str) -> tuple[float, str]:
    """Convert E0 from either be a number (e.g. 8330) or a string
    (e.g. "Ni-K").

    Returns
    =======
    E0_val
      The energy corresponding to the input *E0*.
    E0_str
      The edge name. Could be an empty string.

    """
    if isinstance(E0, str):
        # Look up E0 in the database if e.g. "Ni_K" is given as E0
        E0_str = E0
        E0_val = edge_energy(E0)
    else:
        E0_str = ""
        E0_val = float(E0)
    return E0_val, E0_str


class Metadata(TypedDict):
    edge: NotRequired[str]
    E0: float
    plan_name: str
    d_spacing: NotRequired[float | dict[str, float] | None]


def prepare_undulators(msg: Msg, undulators: list[Device], spec: Spec):
    """Mutator to prepare undulators with a pre-defined trajectory.

    Assumes undulators will have been staged before the run is
    opened.

    """
    if msg.command != "open_run" or len(undulators) == 0:
        # Nothing to prepare, so just return
        return (None, None)

    def do_prepare():
        wait_group = uuid.uuid4()
        for undulator in undulators:
            path = Path(spec.calculate())
            yield from bps.prepare(undulator, path, group=wait_group, wait=False)
        yield from bps.wait(group=wait_group)

    return (None, do_prepare())


def energy_scan_from_scanspec(
    spec: Spec,
    detectors: DetectorList = "ion_chambers",
    md: Mapping = {},
) -> MsgGenerator:
    """Collect a spectrum by scanning X-ray energy.

    For a more convenient interface for defining XAFS regions, try
    :py:func:`~haven.plans.xafs_scan.xafs_scan` instead.

    This plan will execute the scan spec provided by *spec*.

    **Metadata:**

    Several key pieces of metadata will be extract from the run. Any
    device in *energy_devices* that has a *d_spacing* attribute will
    be read for the ``"d_spacing"`` metadata entry.

    Parameters
    ==========
    spec
      The specification for this scan as defined by the scanspec
      library.
    detectors
      The detectors to collect X-ray signal from at each energy.
    md
      Additional metadata to pass on the to run engine.

    Yields
    ======
    Bluesky messages to execute the scan.

    """
    md_ = {
        "d_spacing": (yield from d_spacing(spec.axes())),
        "plan_name": "energy_scan",
    }
    md_.update(md)
    # Resolve the detector and positioner list if given by name
    if isinstance(detectors, str):
        detectors = beamline.devices.findall(detectors)
    real_detectors = []
    for det in detectors:
        real_detectors.extend(beamline.devices.findall(det))
    log.debug(f"Found registered detectors: {real_detectors}")
    # Make sure the detectors have the correct exposure time set
    exposures = spec.calculate()[0].duration
    per_step = bps.one_nd_step
    if exposures is not None:
        tinfos = (TriggerInfo(livetime=exposure) for exposure in exposures)
        per_step = prepare_per_event(
            detectors, trigger_infos=tinfos, per_event=per_step
        )

    # We want the energy devices to be included as detectors so we can record ID gap, etc.
    def device_root(dev):
        return dev if dev.parent is None else device_root(dev.parent)

    root_devices = [device_root(axis) for axis in spec.axes()]
    extra_detectors = [
        device for device in root_devices if isinstance(device, Readable)
    ]
    # Execute the plan, and slip in some prepare messages
    plan = bp.scan_nd(
        [*detectors, *extra_detectors],
        _as_cycler(spec, detectors),
        per_step=per_step,
        md=md_,
    )
    undulators = [
        axis for axis in spec.axes() if isinstance(axis.parent, PlanarUndulator)
    ]
    plan = bpp.plan_mutator(
        plan, partial(prepare_undulators, undulators=undulators, spec=spec)
    )
    yield from plan


def _as_cycler(spec: Spec[Movable], detectors) -> Cycler:
    """Convert a scanspec to a cycler for compatibility with legacy
    Bluesky plans such as `bp.scan_nd`. Use the midpoints of the
    scanspec since cyclers are normally used for software triggered
    scans. Also includes positions for setting the exposure time
    signals based on the scan duration.

    Parameters
    ==========
    spec: A scanspec

    Returns
    =======
    cycler: A new cycler

    """
    midpoints = spec.frames().midpoints
    cyclers = [cycler(*args) for args in midpoints.items()]
    # Need to "add" the cyclers for all the axes together. The code below is
    # effectively: cycler(motor1, [...]) + cycler(motor2, [...]) + ...
    cycler_ = reduce(operator.add, cyclers)
    return cycler_


# -----------------------------------------------------------------------------
# :author:    Mark Wolfman
# :email:     wolfman@anl.gov
# :copyright: Copyright © 2023, UChicago Argonne, LLC
#
# Distributed under the terms of the 3-Clause BSD License
#
# The full license is in the file LICENSE, distributed with this software.
#
# DISCLAIMER
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
# A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
# HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
# SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
# LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
# DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
# THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
#
# -----------------------------------------------------------------------------
