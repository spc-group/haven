import logging
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from itertools import chain
from queue import Queue
from typing import Literal

import numpy as np
import pandas as pd
from bluesky import plan_patterns
from bluesky import plan_stubs as bps
from bluesky.utils import MsgGenerator
from bluesky_adaptive.per_event import adaptive_plan, recommender_factory
from bluesky_adaptive.recommendations import NoRecommendation

from ..instrument import beamline
from ..protocols import DetectorList
from ._energy_scan import resolve_E0
from ._set_energy import set_energy

__all__ = ["GainRecommender", "auto_gain", "auto_gain_exafs"]

log = logging.getLogger(__name__)

# The SRS570 steps through 1-2-5 per decade, so three gain levels are
# about a factor of ten in signal. A pre-amp whose best gains differ
# by this much across a range reads about ten times below target at
# its weakest point, which is usually below *volts_min*.
WIDE_GAIN_SPREAD = 3


class GainRecommender:
    """A recommendation engine for finding the best ion chamber gain*.

    Responds to ion chamber voltage as the dependent variable by
    changing the gain. If the voltage is above *volts_max* then the
    next gain* level will be higher, and if the voltage is below
    *volts_min* then the next gain* level will be lower. This engine
    will find all the values between *volts_min* and *volts_max*,
    assuming the output of the pre-amp changes monotonically with
    gain.

    """

    volts_min: float
    volts_max: float
    target_volts: float
    gain_min: int = 0
    gain_max: int = 27
    last_point: np.typing.NDArray | None = None
    dfs: list[pd.DataFrame] | None = None
    big_step: int = 3

    def __init__(
        self, volts_min: float = 0.5, volts_max: float = 4.5, target_volts: float = 2.5
    ):
        self.volts_min = volts_min
        self.volts_max = volts_max
        self.target_volts = target_volts

    def ingest(self, gains, volts):
        self.last_point = gains
        # Check if dataframes exist yet
        if self.dfs is None:
            self.dfs = [pd.DataFrame() for i in gains]
        # Add this measurement to the dataframes
        self.dfs = [
            pd.concat(
                [df, pd.DataFrame(data={"gain": [gain], "volts": [volt]})],
                ignore_index=True,
            )
            for gain, volt, df in zip(gains, volts, self.dfs)
        ]

    def ingest_many(self, xs, ys):
        for x, y in zip(xs, ys):
            self.ingest(x, y)

    def suggest(self, n, tell_pending=True):
        """Figure out the next gain point based on the past ones we've measured."""
        if n != 1:
            raise NotImplementedError
        # Get the gains to try next
        next_point = [self.next_gain(df) for df in self.dfs]
        if np.array_equal(next_point, self.last_point):
            # We've already found the best point, so end the scan
            raise NoRecommendation
        return next_point

    def next_gain(self, df: pd.DataFrame):
        """Determine the next gain for this preamp based on past measurements.

        Parameters
        ==========
        df
          The past measurements for this preamp. Expected to have
          columns ["gain", "volts"].

        """
        # We're too low, so go up in gain
        if np.all(df.volts < self.volts_max):
            # Determine step size
            step = self.big_step if np.all(df.volts < self.volts_min) else 1
            # Determine next gain to use
            new_gain = df.gain.max() + step
            return np.min([new_gain, self.gain_max])
        # We're too high, so go down in gain
        if np.all(df.volts > self.volts_min):
            step = self.big_step if np.all(df.volts > self.volts_max) else 1
            new_gain = df.gain.min() - step
            return np.max([new_gain, self.gain_min])
        # Fill in any missing values through the correct gain
        values_in_range = df[(df.volts < self.volts_max) & (df.volts > self.volts_min)]
        needed_gains = np.arange(
            df[df.volts < self.volts_min].gain.max() + 1,
            df[df.volts > self.volts_max].gain.min(),
        )
        missing_gains = [
            gain for gain in needed_gains if gain not in values_in_range.gain.to_numpy()
        ]
        if len(missing_gains) > 0:
            return max(missing_gains)
        # We have all the data we need, now decide on the best gain to use
        if len(values_in_range) > 0:
            good_vals = values_in_range
        else:
            good_vals = df
        best = good_vals.iloc[(good_vals.volts - self.target_volts).abs().argmin()]
        return best.gain


def auto_gain(
    *args,
    ion_chambers="ion_chambers",
    num: int = 2,
    volts_min: float = 0.5,
    volts_max: float = 4.5,
    prefer: str = "middle",
    max_count: int = 28,
    queue: Queue | None = None,
):
    """An adaptive Bluesky plan for optimizing ion chamber
    pre-amp gains.

    For each ion chamber, the plan will search for the range of gains
    within which the pre-amp output is between *volts_min* and
    *volts_max*, and select the gain that produces a voltage closest
    to the mid-point between *volts_min* and *volts_max*.

    Positioners and ranges can be given in *args*, in the same pattern
    as bluesky's ``scan`` plan: ``motor1, start1, stop1, motor2,
    start2, stop2, ...``. The gains are then optimized at *num* evenly
    spaced points across the range(s), and each pre-amp is set to the
    lowest gain found at any point, so that none of the points
    saturates. The positioners are left at their stop positions. For
    example:

    .. code-block:: python

        auto_gain(mono.energy, 8250, 8500, ion_chambers=[I0, It])

    To set the energy with the undulators following the
    monochromators, use :py:func:`auto_gain_exafs` instead.

    Parameters
    ==========
    args
      Positioners with their start and stop positions, as
      ``motor1, start1, stop1, ...``. For backwards compatibility, a
      single positional argument is taken as *ion_chambers*.
    ion_chambers
      A sequence of detectors to scan. Can be devices, names, or Ophyd
      labels.
    num
      How many points across the range(s) in *args* to optimize the
      gains at, including both ends.
    volts_min
      The minimum acceptable range for each ion chamber's voltage.
    volts_max
      The maximum acceptable range for each ion chamber's voltage.
    prefer
      Whether to shoot for the "lower", "middle" (default), or "upper"
      portion of the voltage range.
    max_count
      The scan will end after *max_count* iterations even if an
      optimal gain has not been found for all pre-amps. With *args*,
      this applies at each point.
    queue
      [Testing] A Queue object for passing recommendations between the
      plan and the recommendation engine.

    Returns
    =======
    gains
      With *args*, the gain level chosen for each ion chamber, keyed
      by device name.

    """
    if len(args) == 1:
        # Older calls give the ion chambers positionally,
        # e.g. ``auto_gain([I0, It])``
        ion_chambers, args = args[0], ()
    if len(args) > 0:
        if num < 2:
            raise ValueError(f"*num* must be at least 2, got {num}.")
        moves = []
        for step in plan_patterns.inner_product(num=num, args=args):
            label = ", ".join(f"{motor.name}={pos:g}" for motor, pos in step.items())
            moves.append((label, partial(bps.mv, *chain(*step.items()))))
        gains = yield from _auto_gain_across(
            moves,
            ion_chambers,
            volts_min=volts_min,
            volts_max=volts_max,
            prefer=prefer,
            max_count=max_count,
            queue=queue,
        )
        return gains
    # Resolve the detector list into voltmeter AI's
    ion_chambers = beamline.devices.findall(ion_chambers)
    # Prepare the recommendation engine
    targets = {
        "lower": volts_min,
        "middle": (volts_min + volts_max) / 2,
        "upper": volts_max,
    }
    try:
        target = targets[prefer]
    except KeyError:
        raise ValueError(
            f"Invalid value for *prefer* {prefer}. Choices are 'lower', 'middle', or 'upper'."
        )
    recommender = GainRecommender(
        volts_min=volts_min, volts_max=volts_max, target_volts=target
    )
    preamp_gains = [det.preamp.gain_level for det in ion_chambers]
    ind_keys = [sig.name for sig in preamp_gains]
    voltmeters = [det.voltmeter_channel for det in ion_chambers]
    dep_keys = [voltmeter.final_value.name for voltmeter in voltmeters]
    rr, queue = recommender_factory(
        recommender,
        independent_keys=ind_keys,
        dependent_keys=dep_keys,
        max_count=max_count,
        queue=queue,
    )
    # Start from the current gain settings
    first_point = {}
    for det in ion_chambers:
        first_point[det.preamp.gain_level] = yield from bps.rd(
            det.preamp.gain_level, default_value=13
        )
    # Execute the plan
    yield from adaptive_plan(
        dets=voltmeters + preamp_gains,
        first_point=first_point,
        to_recommender=rr,
        from_recommender=queue,
    )


def auto_gain_exafs(
    energy: float | str,
    ion_chambers="ion_chambers",
    e_min: float = -200,
    e_max: float = 500,
    num: int = 3,
    volts_min: float = 0.5,
    volts_max: float = 4.5,
    prefer: str = "middle",
    max_count: int = 28,
    harmonic: int | Literal["auto"] | None = "auto",
    undulator_offset: float | Literal["auto"] | None = "auto",
    undulators: DetectorList = ["undulators"],
    monochromators: DetectorList = ["monochromators"],
    queue: Queue | None = None,
):
    """Optimize ion chamber pre-amp gains across an EXAFS range.

    The gains are optimized with :py:func:`auto_gain` at *num* evenly
    spaced energies from ``E0 + e_min`` to ``E0 + e_max``, each set
    with :py:func:`set_energy`, and each pre-amp is set to the lowest
    gain found at any of them, so that no energy in the range
    saturates. The beamline is left at ``E0 + e_max``.

    Parameters
    ==========
    energy
      The edge energy, *E0*: either a number in electron-volts
      (e.g. ``8333``) or an edge name (e.g. ``"Ni-K"``), as with
      :py:func:`xafs_scan`.
    ion_chambers
      A sequence of detectors to optimize. Can be devices, names, or
      Ophyd labels.
    e_min
      Start of the range, in eV relative to *E0*.
    e_max
      End of the range, in eV relative to *E0*.
    num
      How many energies across the range to optimize the gains at,
      including both ends.
    volts_min, volts_max, prefer, max_count
      Passed to :py:func:`auto_gain` at each energy.
    harmonic, undulator_offset, undulators, monochromators
      Passed to :py:func:`set_energy` at each energy.
    queue
      [Testing] A Queue object for passing recommendations between the
      plan and the recommendation engine.

    Returns
    =======
    gains
      The gain level chosen for each ion chamber, keyed by device
      name.

    """
    if num < 2:
        raise ValueError(f"*num* must be at least 2, got {num}.")
    if e_max <= e_min:
        raise ValueError(f"*e_max* ({e_max}) must be above *e_min* ({e_min}).")
    E0, _ = resolve_E0(energy)
    moves = []
    for E in np.linspace(E0 + e_min, E0 + e_max, num=num):
        move = partial(
            set_energy,
            float(E),
            harmonic=harmonic,
            undulator_offset=undulator_offset,
            undulators=undulators,
            monochromators=monochromators,
        )
        moves.append((f"{E:.1f} eV", move))
    gains = yield from _auto_gain_across(
        moves,
        ion_chambers,
        volts_min=volts_min,
        volts_max=volts_max,
        prefer=prefer,
        max_count=max_count,
        queue=queue,
    )
    return gains


def _auto_gain_across(
    moves: Sequence[tuple[str, Callable[[], MsgGenerator]]],
    ion_chambers,
    volts_min: float,
    volts_max: float,
    prefer: str,
    max_count: int,
    queue: Queue | None = None,
):
    """Run :py:func:`auto_gain` at several points and keep the safest gains.

    *moves* holds a label for each point and a plan that moves there.
    Each point starts from the gains the previous point found, so
    later points usually need only a few steps.

    """
    ion_chambers = beamline.devices.findall(ion_chambers)
    gains_by_point: dict[str, dict[str, int]] = {ic.name: {} for ic in ion_chambers}
    for label, move in moves:
        yield from move()
        yield from auto_gain(
            ion_chambers=ion_chambers,
            volts_min=volts_min,
            volts_max=volts_max,
            prefer=prefer,
            max_count=max_count,
            queue=queue,
        )
        # auto_gain leaves each pre-amp at the best gain it found
        for ic in ion_chambers:
            gains_by_point[ic.name][label] = yield from bps.rd(ic.preamp.gain_level)
    chosen = choose_lowest_gains(gains_by_point)
    log.info(f"Best gains at each point: {gains_by_point}; using {chosen}.")
    yield from bps.mv(
        *chain(*((ic.preamp.gain_level, chosen[ic.name]) for ic in ion_chambers))
    )
    return chosen


def choose_lowest_gains(
    gains_by_point: Mapping[str, Mapping[str, int]],
) -> dict[str, int]:
    """Pick one gain level per ion chamber that is safe at every point.

    The pre-amp output rises with gain level, so the point that needed
    the lowest gain level is the brightest one. Using that level
    everywhere keeps the brightest point near the target voltage and
    every other point below it, so nothing saturates.

    Parameters
    ==========
    gains_by_point
      For each ion chamber name, the best gain level found at each
      point, keyed by a label for the point.

    Returns
    =======
    gains
      The gain level to use for each ion chamber.

    """
    chosen = {}
    for name, by_point in gains_by_point.items():
        chosen[name] = min(by_point.values())
        spread = max(by_point.values()) - chosen[name]
        if spread >= WIDE_GAIN_SPREAD:
            # The point that needed the most gain is the weakest one
            weakest = max(by_point, key=lambda point: by_point[point])
            log.warning(
                f"{name}: best gain varies by {spread} levels across the range; "
                f"using {chosen[name]} avoids saturation, but the signal at "
                f"{weakest} may fall below the minimum voltage."
            )
    return chosen


# -----------------------------------------------------------------------------
# :author:    Mark Wolfman
# :email:     wolfman@anl.gov
# :copyright: Copyright © 2024, UChicago Argonne, LLC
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
