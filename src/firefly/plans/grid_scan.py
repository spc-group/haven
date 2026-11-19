import asyncio
import logging
import math
import operator
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial, reduce

import numpy as np
from ophyd_async.core import Device
from qasync import asyncSlot
from qtpy.QtCore import Slot
from qtpy.QtWidgets import QCheckBox, QDoubleSpinBox, QLabel, QSpinBox, QWidget
from scanspec.specs import Fly, Line

from firefly.component_selector import ComponentSelector, get_signal_value
from firefly.plans import display
from firefly.plans.duration_label import duration_from_spec
from firefly.plans.regions import (
    RegionsManager,
    make_relative,
    update_device_parameters,
)

log = logging.getLogger()


class GridRegionsManager[WidgetsType](RegionsManager):
    is_relative: bool = False

    @dataclass(frozen=True, eq=True)
    class WidgetSet(RegionsManager.WidgetSet):
        active_checkbox: QCheckBox
        device_selector: ComponentSelector
        start_spin_box: QDoubleSpinBox
        stop_spin_box: QDoubleSpinBox
        num_points_spin_box: QSpinBox
        step_label: QLabel
        snake_checkbox: QCheckBox

    @dataclass(frozen=True, eq=True)
    class Region(RegionsManager.Region):
        is_active: bool
        device: Device
        device_path: str
        start: float
        stop: float
        num_points: int
        snake: bool

    def widgets_to_region(self, widgets: WidgetSet) -> Region:
        """Take a list of widgets in a row, and build a Region object."""
        return self.Region(
            is_active=widgets.active_checkbox.isChecked(),
            device=widgets.device_selector.current_component(),
            device_path=widgets.device_selector.selected_device_path(),
            start=widgets.start_spin_box.value(),
            stop=widgets.stop_spin_box.value(),
            num_points=widgets.num_points_spin_box.value(),
            snake=widgets.snake_checkbox.isChecked(),
        )

    async def create_row_widgets(self, row: int) -> list[QWidget]:
        # ComponentSelector
        device_selector = ComponentSelector()
        device_selector.device_selected.connect(
            partial(self.update_device_parameters, row=row)
        )
        # Start point
        start_spin_box = QDoubleSpinBox()
        start_spin_box.setMinimum(float("-inf"))
        start_spin_box.setMaximum(float("inf"))
        start_spin_box.setMinimumWidth(100)
        # Stop point
        stop_spin_box = QDoubleSpinBox()
        stop_spin_box.setMinimum(float("-inf"))
        stop_spin_box.setMaximum(float("inf"))
        stop_spin_box.setMinimumWidth(100)
        # Number of scan points
        scan_pts_spin_box = QSpinBox()
        scan_pts_spin_box.setMinimum(1)
        scan_pts_spin_box.setValue(2)
        scan_pts_spin_box.setMaximum(99999)
        # Step size (non-editable)
        step_label = QLabel()
        step_label.setText("NaN")
        # Snake checkbox
        snake_checkbox = QCheckBox()
        snake_checkbox.setText("Snake")
        is_first_row = row == self.header_rows
        snake_checkbox.setEnabled(not is_first_row)
        # Connect signals
        update_step_size = partial(self.update_step_size, row=row)
        start_spin_box.valueChanged.connect(update_step_size)
        stop_spin_box.valueChanged.connect(update_step_size)
        scan_pts_spin_box.valueChanged.connect(update_step_size)
        start_spin_box.valueChanged.connect(self.regions_changed)
        stop_spin_box.valueChanged.connect(self.regions_changed)
        scan_pts_spin_box.valueChanged.connect(self.regions_changed)
        snake_checkbox.stateChanged.connect(self.regions_changed)
        # Add all widgets to the layout
        return [
            device_selector,
            start_spin_box,
            stop_spin_box,
            scan_pts_spin_box,
            step_label,
            snake_checkbox,
        ]

    @asyncSlot(Device)
    async def update_device_parameters(self, device: Device, row: int):
        """Update the *widgets*' properties based on a *device*."""
        widgets = self.row_widgets(row=row)
        await update_device_parameters(
            device=device,
            widgets=[widgets.start_spin_box, widgets.stop_spin_box],
            is_relative=self.is_relative,
        )

    async def update_devices(self, registry=None, *, rows: Sequence[int] | None = None):
        registry = await super().update_devices(registry)
        if registry is None:
            return

        rows = self.row_numbers if rows is None else rows
        widgetsets = [self.row_widgets(row=row) for row in rows]
        aws = [
            widgets.device_selector.update_devices(registry) for widgets in widgetsets
        ]
        await asyncio.gather(*aws)
        return registry

    def num_points(self) -> int:
        """Calculate the total number of points that will be measured."""
        active_rows = [
            row
            for row in self.row_numbers
            if self.row_widgets(row).active_checkbox.isChecked()
        ]
        widgetsets = [self.row_widgets(row) for row in active_rows]
        num_points = [widgets.num_points_spin_box.value() for widgets in widgetsets]
        return math.prod(num_points)

    @asyncSlot(int)
    async def set_relative_position(self, is_relative: int):
        """Adjust the target position based on relative/aboslute mode."""
        self.is_relative = bool(is_relative)
        for row in self.row_numbers:
            widgets = self.row_widgets(row)
            device = widgets.device_selector.current_component()
            if device is None:
                continue
            await make_relative(
                device=device,
                widgets=[widgets.start_spin_box, widgets.stop_spin_box],
                is_relative=self.is_relative,
            )

    @Slot()
    def update_step_size(self, *args, row: int):
        widgets = self.row_widgets(row)
        start = widgets.start_spin_box.value()
        stop = widgets.stop_spin_box.value()
        num_points = widgets.num_points_spin_box.value()
        # Calculate step size
        precision = max(
            widgets.start_spin_box.decimals(), widgets.stop_spin_box.decimals()
        )
        try:
            step_size = (stop - start) / (num_points - 1)
            step_size = round(step_size, precision)
        except (ValueError, ZeroDivisionError):
            widgets.step_label.setText("NaN")
        else:
            widgets.step_label.setText(str(step_size))


class GridScanDisplay(display.PlanDisplay):
    _default_region_count = 2

    def __init__(self, parent=None, args=None, macros=None, ui_filename=None, **kwargs):
        super().__init__(parent, args, macros, ui_filename, **kwargs)

    def customize_ui(self):
        super().customize_ui()
        self.regions = GridRegionsManager[GridRegionsManager.WidgetSet](
            layout=self.regions_layout
        )
        self.ui.fly_checkbox.stateChanged.connect(self.update_total_time)
        self.num_regions_spin_box.valueChanged.connect(self.regions.set_region_count)
        self.num_regions_spin_box.setValue(self._default_region_count)
        self.ui.livetime_spinbox.valueChanged.connect(self.update_total_time)
        self.ui.collections_per_event_spinbox.valueChanged.connect(
            self.update_total_time
        )
        self.regions.regions_changed.connect(self.update_total_time)
        self.enable_all_checkbox.stateChanged.connect(self.regions.enable_all_rows)
        self.relative_scan_checkbox.stateChanged.connect(
            self.regions.set_relative_position
        )
        # Fly controls are hidden until requested
        self.ui.fly_scan_widget.setVisible(False)
        self.ui.relative_scan_checkbox.stateChanged.connect(
            partial(
                self.update_scan_mode_checkboxes, source=self.ui.relative_scan_checkbox
            )
        )
        self.ui.fly_checkbox.stateChanged.connect(
            partial(self.update_scan_mode_checkboxes, source=self.ui.fly_checkbox)
        )
        # Connect scan points change to update total time
        self.ui.spinBox_repeat_scan_num.valueChanged.connect(self.update_total_time)
        self.ui.detectors_list.selectionModel().selectionChanged.connect(
            self.update_total_time
        )

    def update_scan_mode_checkboxes(self, value, source: QCheckBox = None):
        if source is self.ui.fly_checkbox and value > 0:
            # If flying, needs to be absolute positions
            self.ui.relative_scan_checkbox.setChecked(False)
        elif source is self.ui.relative_scan_checkbox and value > 0:
            # If flying, needs to be absolute positions
            self.ui.fly_checkbox.setChecked(False)

    def scan_durations(self, detector_time: float) -> tuple[float, float]:
        num_points = self.regions.num_points()
        time_per_scan = num_points * detector_time
        num_scan_repeat = self.ui.spinBox_repeat_scan_num.value()
        total_time = num_scan_repeat * time_per_scan
        return time_per_scan, total_time

    def scan_spec(self):
        livetime = self.ui.livetime_spinbox.value()
        coll_per_event = self.ui.collections_per_event_spinbox.value()
        dwell_time = livetime * coll_per_event
        lines = [
            Line(r.device or idx, r.start, r.stop, r.num_points)
            for idx, r in enumerate(self.regions)
            if r.is_active
        ]
        # Apply snaking
        lines = [~line if r.snake else line for r, line in zip(self.regions, lines)]
        lines[-1] = dwell_time @ lines[-1]
        if self.ui.fly_checkbox.isChecked():
            lines[-1] = Fly(lines[-1])
        spec = reduce(operator.mul, lines[1:], lines[0])
        return spec

    @asyncSlot()
    async def update_total_time(self):
        """Update the total scan time and display it."""
        # Calculate time per scan
        spec = self.scan_spec()
        # Calculate how long the motors will take to move
        movers = [r.device for r in self.regions if hasattr(r.device, "velocity")]
        velocity_vals = await asyncio.gather(
            *[get_signal_value(mover.velocity) for mover in movers]
        )
        velocities = {mover: velo for mover, velo in zip(movers, velocity_vals)}
        duration = duration_from_spec(spec, velocities)
        self.ui.scan_duration_label.set_seconds(duration.scantime, duration.efficiency)
        total_time = duration.scantime * self.scan_repetitions
        self.total_duration_label.set_seconds(total_time, duration.efficiency)

    def reset_default_regions(self):
        super().reset_default_regions()
        # Reset scan repeat num to 1
        self.ui.spinBox_repeat_scan_num.setValue(1)

    def time_per_scan(self, detector_time: float) -> float:
        total_num_pnts = np.prod(
            [region.scan_pts_spin_box.value() for region in self.regions]
        )
        total_time_per_scan = total_num_pnts * detector_time
        return float(total_time_per_scan)

    @asyncSlot(int)
    async def update_regions_slot(self, new_region_num: int):
        await super().update_regions(new_region_num)
        self.update_snakes()

    async def update_devices(self, registry):
        await super().update_devices(registry)
        await asyncio.gather(
            self.regions.update_devices(registry),
            self.detectors_list.update_devices(registry),
            self.ui.fly_scan_widget.update_devices(registry),
        )

    @property
    def plan_type(self):
        if self.ui.fly_checkbox.isChecked():
            return "grid_fly_scan"
        elif self.ui.relative_scan_checkbox.isChecked():
            return "rel_grid_scan"
        else:
            return "grid_scan"

    @property
    def scan_repetitions(self) -> int:
        """How many times should each scan be run."""
        return self.ui.spinBox_repeat_scan_num.value()

    @scan_repetitions.setter
    def scan_repetitions(self, value: int):
        self.spinBox_repeat_scan_num.setValue(value)

    def plan_args(self):
        detectors = self.ui.detectors_list.selected_detectors()
        detector_names = [detector.name for detector in detectors]
        # Get parameters from each row of line regions:
        region_args = [
            (
                region.device_path,
                region.start,
                region.stop,
                region.num_points,
            )
            for region in self.regions
        ]
        device_args = [arg for region in region_args for arg in region]
        # Decide whether and how to snake the axes
        # get snake axes, if all unchecked, set it None
        snake_axes = [region.device for region in self.regions if region.snake]
        if snake_axes == []:
            snake_axes = False
        # This path is only there to work around a bug in bluesky-queueserver.
        #   Remove the following "else:" block once this issue is fixed:
        #   https://github.com/bluesky/bluesky-queueserver/issues/340
        else:
            snake_axes = True
        # Prepare the argument collections
        args = (detector_names, *device_args)
        kwargs = {"snake_axes": snake_axes, "md": self.plan_metadata()}
        # Fly scans have some extra kwargs
        if self.ui.fly_checkbox.isChecked():
            kwargs["dwell_time"] = self.ui.livetime_spinbox.value()
            kwargs["trigger"] = (
                self.ui.fly_scan_widget.ui.trigger_combobox.currentText()
            )
            selected_controllers = (
                self.ui.fly_scan_widget.ui.controller_list.selectedItems()
            )
            controllers = [item.text() for item in selected_controllers]
            kwargs["flyer_controllers"] = controllers
        else:
            kwargs.update(
                {
                    "livetime": self.ui.livetime_spinbox.value(),
                    "collections_per_event": self.ui.collections_per_event_spinbox.value(),
                }
            )
        return args, kwargs

    def ui_filename(self):
        return "plans/grid_scan.ui"


# -----------------------------------------------------------------------------
# :author:    Juanjuan Huang, Mark Wolfman
# :email:     juanjuan.huang@anl.gov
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
