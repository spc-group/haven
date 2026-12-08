"""Load plans/devices/etc. for interactive REPL sessions and the Haven
qserver."""

import logging
import logging.config
import time
import warnings
from collections.abc import Callable
from functools import partial, wraps

import numpy as np  # noqa: F401
import rich
import rich.console
import rich.panel
import rich.theme
from bluesky import plan_stubs as bps  # noqa: F401
from bluesky import plans as bp  # noqa: F401
from bluesky import preprocessors as bpp  # noqa: F401
from bluesky.plan_stubs import abs_set as abs_set
from bluesky.plan_stubs import mv, mvr, rd  # noqa: F401
from bluesky.plan_stubs import rel_set as rel_set
from bluesky.plan_stubs import sleep as sleep
from bluesky.run_engine import (  # noqa: F401
    RunEngine,
    autoawait_in_bluesky_event_loop,
    call_in_bluesky_event_loop,
)
from bluesky.simulators import summarize_plan  # noqa: F401
from bluesky.utils import make_decorator
from bluesky_queueserver import is_re_worker_active
from guarneri.exceptions import ComponentNotFound
from ophyd_async.core import NotConnectedError

import haven  # noqa: F401

# Import plans (needed for the qserver, optional for ipython/firefly)
from haven import plans as plans
from haven.plans import (  # noqa: F401
    XAFSRegion,
    adaptive_xanes,
    auto_gain,
    auto_gain_exafs,
    calibrate,
    count,
    emission_map_scan,
    fly_scan,
    grid_fly_scan,
    grid_scan,
    list_scan,
    record_dark_current,
    rel_grid_scan,
    rel_scan,
    scan,
    set_energy,
    xafs_scan,
)
from haven.preprocessors import fixed_offset_wrapper as fixed_offset_wrapper
from haven.preprocessors import open_shutters_decorator as open_shutters_decorator

log = logging.getLogger("haven")

console_messages = []

is_qserver = is_re_worker_active()

# Configure logging
config = haven.load_config()
try:
    haven.setup_logging(config.logging)
except ValueError as exc:
    log.exception(exc)
    warnings.warn(f"Could not configure logging: {exc}")

# Create a run engine
writer = None
if config.tiled is not None:
    writer = haven.tiled_writer(config.tiled)
    catalog = writer.client

RE = haven.run_engine(
    tiled_writer=writer,
    call_returns_result=not is_qserver,
)
try:
    autoawait_in_bluesky_event_loop()
except AssertionError:
    log.info("Autoawait not installed.")


# Prepare the haven instrument
t0 = time.monotonic()
beamline_name = config.run_engine.default_metadata.beamline_id

rich.print(f"Initializing [bold cyan]{beamline_name}[/]…", flush=True)
loader_exception = None
for device_file in config.device_files:
    haven.beamline.load(device_file)
try:
    call_in_bluesky_event_loop(haven.beamline.connect(mock=config.mock_devices))
except NotConnectedError as exc:
    log.exception(exc)
    # Save the exception so we can alert the user later
    loader_exception = exc
num_devices = len(haven.beamline.devices.root_devices)
rich.print(
    f"Connected to {num_devices} devices in {time.monotonic() - t0:.2f} seconds.",
    flush=True,
)
del num_devices

# Save references to all the devices in the global namespace
devices = haven.beamline.devices
ion_chambers = devices.findall("ion_chambers", allow_none=True)
endstation_shutters = devices.findall("endstation_shutter", allow_none=True)
endstation_shutters = [dev for dev in endstation_shutters if dev.parent is None]
fast_shutters = devices.findall("fast_shutters", allow_none=True)
preamps = devices.findall("preamps", allow_none=True)
for cpt in devices.root_devices:
    # Make sure we're not adding a readback value with the same name
    # as its parent.
    if cpt.parent is not None and cpt.name == cpt.parent.name:
        continue
    # Replace spaces and other illegal characters in variable name
    name = haven.sanitize_name(cpt.name)
    # Add the device as a variable in module's globals
    globals().setdefault(name, cpt)

# Supplemental data monitors background values (e.g. storage ring
# current)
sd = bpp.SupplementalData(
    baseline=[],
    monitors=[],
    flyers=[],
)
RE.preprocessors.append(sd)


# Plan Decorators
# ===============
#
# Add plan decorators that require specific devices to be loaded
plan_decorators: list[Callable] = []

# Automatically open/close the shutters when needed
plan_decorators.append(
    open_shutters_decorator(
        slow_shutters=endstation_shutters,
        fast_shutters=fast_shutters,
    )
)

# Suspenders for if the storage ring goes down
try:
    aps = haven.beamline.devices["synchrotrons"]
except ComponentNotFound:
    msg = "APS device not found, suspenders not installed."
    log.warning(msg)
    console_messages.append(f"\n[bold yellow]:warning: {msg}[/]")
else:
    sd.monitors.append(aps.current)
    # Suspend when shutter permit is disabled or storage ring current is too low
    plan_decorators.append(
        haven.preprocessors.aps_suspenders_decorator(
            aps=aps, shutters=endstation_shutters
        )
    )

plan_decorator = haven.plans.chain(*plan_decorators)

auto_gain = plan_decorator(auto_gain)
auto_gain_exafs = plan_decorator(auto_gain_exafs)
count = plan_decorator(count)
fly_scan = plan_decorator(fly_scan)
grid_scan = plan_decorator(grid_scan)
grid_fly_scan = plan_decorator(grid_fly_scan)
rel_grid_scan = plan_decorator(rel_grid_scan)
rel_scan = plan_decorator(rel_scan)
scan = plan_decorator(scan)
list_scan = plan_decorator(list_scan)
xafs_scan = plan_decorator(xafs_scan)


# Apply a wrapper for keeping the beam at a fixed offset
try:
    inner = partial(
        fixed_offset_wrapper,
        primary_mono=haven.beamline.devices["monochromator"],
        secondary_mono=haven.beamline.devices["secondary_mono"],
    )
    wrapper = wraps(fixed_offset_wrapper)(inner)
except ComponentNotFound as exc:
    log.info(f"Could not couple mono offsets: {exc}")
else:
    RE.preprocessors.append(wrapper)

# Print helpful information to the console
if is_qserver:
    custom_theme = rich.theme.Theme(
        {
            "code": "white on grey27",
        }
    )
    console = rich.console.Console(theme=custom_theme)

    motd = (
        "[bold]Devices[/bold] are available directly by name or though the [italic]devices[/italic].\n"
        " ┣━ [code]m2 = sim_motor_2[/]\n"
        " ┃    —or—\n"
        " ┗━ [code]m2 = devices['sim_motor_2'][/]\n"
        "\n"
        "[bold]Haven plans and plan-stubs[/bold] are available as "
        "[italic]plans[/].\n"
        " ┗━ [code]plan = plans.xafs_scan(ion_chambers, -50, 100, 1, E0=8333)[/]\n"
        "\n"
        "The [bold]RunEngine[/bold] is available as [italic]RE[/italic].\n"
        " ┗━ [code]RE(bps.mv(m2, 2))[/code]\n"
        "\n"
        "The run engine is also registered as the transform [italic]<[/].\n"
        " ┣━ [code]<mv(m, 2)[/code] (absolute move)\n"
        " ┣━ [code]<mvr(m, 2)[/code] (relative move)\n"
        " ┗━ [code]<rd(m)[/code] (read)\n"
        "\n"
        "Run [code]help(haven)[/code] for more information."
    )
    rich.print("")  # Blank line for separation
    console.print(
        rich.panel.Panel(
            motd,
            title="Welcome to the [bold purple]Haven[/] beamline control system.",
            subtitle="[link=https://haven-spc.readthedocs.io/en/latest/]haven-spc.readthedocs.io[/]",
            expand=False,
        )
    )
    for msg in console_messages:
        console.print(msg)
    # Make an alert in case devices did not connect properly
    if loader_exception is not None:
        msg = "Some devices did not connect properly! See logs for details."
        console.print(
            rich.align.Align.center(
                f"\n[bold red][blink]:fire:[/]{msg}[blink]:fire:[/][/]"
            )
        )

# Clean up the namespace by removing tokens that are only useful
# inside this script
del logging
del time
del RunEngine
del autoawait_in_bluesky_event_loop
del call_in_bluesky_event_loop
del make_decorator
del NotConnectedError
del ComponentNotFound
del rich
del fixed_offset_wrapper
if is_qserver:
    del rd
