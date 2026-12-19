import logging
from queue import Queue
from unittest.mock import MagicMock

import numpy as np
import pytest
from bluesky import RunEngine
from bluesky import plan_stubs as bps
from bluesky import preprocessors as bpp
from bluesky_adaptive.recommendations import NoRecommendation
from ophyd_async.core import callback_on_mock_execute, init_devices, set_mock_value
from ophyd_async.epics.motor import Motor

from haven.devices import ApsMachine
from haven.plans import _auto_gain, auto_gain, auto_gain_exafs


def test_plan_recommendations(ion_chamber):
    # Make a fake queue that accepts the second step
    queue = Queue()
    queue.put({ion_chamber.preamp.gain_level.name: 12})
    queue.put(None)
    # Prepare the plan and make sure it generates messages
    plan = auto_gain(ion_chambers=[ion_chamber], queue=queue)
    msgs = list(plan)
    # Make sure the plan sets the gain values properly
    set_msgs = [msg for msg in msgs if msg.command == "set"]
    assert len(set_msgs) == 2
    assert set_msgs[0].args[0] == 13  # Starting point
    assert set_msgs[1].args[0] == 12  # First adaptive point
    # Make sure the plan triggers the ion chamber
    trigger_msgs = [msg for msg in msgs if msg.command == "trigger"]
    assert len(trigger_msgs) == 2


@pytest.mark.parametrize(
    "prefer,target_volts",
    [("middle", 2.5), ("lower", 0.5), ("upper", 4.5)],
)
async def test_plan_prefer_arg(ion_chamber, monkeypatch, prefer, target_volts):
    """Check that the *prefer* argument works properly."""
    queue = Queue()
    queue.put({ion_chamber.preamp.gain_level.name: 12})
    queue.put(None)
    monkeypatch.setattr(_auto_gain, "GainRecommender", MagicMock())
    plan = auto_gain(ion_chambers=[ion_chamber], queue=queue, prefer=prefer)
    msgs = list(plan)
    _auto_gain.GainRecommender.assert_called_with(
        volts_min=0.5, volts_max=4.5, target_volts=target_volts
    )


@pytest.fixture()
def recommender():
    recc = _auto_gain.GainRecommender()
    return recc


def test_recommender_all_low(recommender):
    """Does the engine get the right direction when all pre-amp gains are
    too low?

    """
    # Gain sensitivity levels
    gains = np.asarray([[10, 13]])
    assert gains.shape == (1, 2)
    # Corresponding volts
    volts = np.asarray([[0.1, 0.25]])
    assert volts.shape == (1, 2)
    # Check recommendations are lower by 3
    recommender.ingest_many(gains, volts)
    np.testing.assert_equal(recommender.suggest(1), (13, 16))


def test_recommender_some_low(recommender):
    """Does the engine get the direction right when some pre-amp gains are
    too low and some are just right?

    """
    # Gain sensitivity levels
    gains = np.asarray([[10, 13]])
    assert gains.shape == (1, 2)
    # Corresponding volts
    volts = np.asarray([[0.1, 2.5]])
    assert volts.shape == (1, 2)
    # Check recommendations
    recommender.ingest_many(gains, volts)
    np.testing.assert_equal(recommender.suggest(1), (13, 14))


def test_recommender_all_high(recommender):
    """Does the engine get the direction correct when all pre-amp gains
    are too high?

    """
    # Gain sensitivity levels
    gains = np.asarray([[10, 13]])
    assert gains.shape == (1, 2)
    recommender.last_point = np.asarray([10, 13])
    # Corresponding volts
    volts = np.asarray([[4.6, 5.2]])
    assert volts.shape == (1, 2)
    # Check recommendations
    recommender.ingest_many(gains, volts)
    np.testing.assert_equal(recommender.suggest(1), (7, 10))


def test_recommender_some_high(recommender):
    # Gain sensitivity levels
    gains = np.asarray([[10, 13]])
    assert gains.shape == (1, 2)
    # Corresponding volts
    volts = np.asarray([[5.7, 2.5]])
    assert volts.shape == (1, 2)
    # Check recommendations
    recommender.ingest_many(gains, volts)
    np.testing.assert_equal(recommender.suggest(1), (7, 14))


def test_recommender_high_and_low(recommender):
    # Gain sensitivity levels
    gains = np.asarray([[10, 13]])
    assert gains.shape == (1, 2)
    # Corresponding volts
    volts = np.asarray([[5.7, 0.23]])
    assert volts.shape == (1, 2)
    # Check recommendations
    recommender.ingest_many(gains, volts)
    np.testing.assert_equal(recommender.suggest(1), (7, 16))


def test_recommender_fill_missing_gains(recommender):
    """If we have both high and low gains already done, will the
    recommender fill in the missing pieces."""
    gains = [
        [9],
        [12],
        [10],
        # Put in one that's really high to make sure skipped points aren't included
        [16],
    ]
    volts = [
        [0.3],
        [5.2],
        [1.5],
        # Put in one that's really high to make sure skipped points aren't included
        [7.0],
    ]
    recommender.ingest_many(gains, volts)
    # Does it recommend the missing gain value?
    df = recommender.dfs[0]
    assert recommender.next_gain(df) == 11


def test_recommender_fill_missing_gains_by_value(recommender):
    """Are gains already measured recognized by their value, not their
    row in the history?"""
    gains = [[0], [3], [1]]
    volts = [[0.3], [5.2], [1.5]]
    recommender.ingest_many(gains, volts)
    df = recommender.dfs[0]
    assert recommender.next_gain(df) == 2


def test_recommender_no_high(recommender):
    """If the gain happens to be in range first try, we need to get
    more data to be sure we have the best point.

    """
    gains = [[8], [9], [10]]
    volts = [[0.3], [1.25], [2.7]]
    recommender.ingest_many(gains, volts)
    df = recommender.dfs[0]
    assert recommender.next_gain(df) == 11


def test_recommender_no_low(recommender):
    """If the gain happens to be in range first try, we need to get
    more data to be sure we have the best point.

    """
    gains = [[8], [9], [10]]
    volts = [[1.25], [2.75], [5.4]]
    recommender.ingest_many(gains, volts)
    df = recommender.dfs[0]
    assert recommender.next_gain(df) == 7


def test_recommender_no_solution(recommender):
    """If the gain profile goes from too low to too high in one step, what should we report?"""
    gains = [[9], [10]]
    volts = [[0.3], [5.2]]
    recommender.ingest_many(gains, volts)
    # Does it recommend the missing gain value?
    df = recommender.dfs[0]
    assert recommender.next_gain(df) == 9


@pytest.mark.parametrize("target_volts,gain", [(0.5, 10), (2.5, 9), (4.5, 8)])
def test_recommender_correct_solution(target_volts, gain):
    """If the gain profile goes from too low to too high in one step, what should we report?"""
    recommender = _auto_gain.GainRecommender(target_volts=target_volts)
    gains = [[7], [8], [9], [10], [11]]
    volts = [[5.2], [4.1], [2.7], [1.25], [0.4]]
    recommender.ingest_many(gains, volts)
    # Does it recommend the missing gain value?
    df = recommender.dfs[0]
    assert recommender.next_gain(df) == gain


def test_recommender_gain_range_high(recommender):
    """Check that the recommender doesn't go outside the allowed range."""
    gains = [[27]]
    volts = [[0.3]]
    recommender.ingest_many(gains, volts)
    # Does it recommend the missing gain value?
    df = recommender.dfs[0]
    assert recommender.next_gain(df) == 27


def test_recommender_gain_range_low(recommender):
    """Check that the recommender doesn't go outside the allowed range."""
    gains = [[0]]
    volts = [[5.4]]
    recommender.ingest_many(gains, volts)
    # Does it recommend the missing gain value?
    df = recommender.dfs[0]
    assert recommender.next_gain(df) == 0


def test_recommender_no_change(recommender):
    """If we've already found the best solution, we should stop the scan."""
    # Set a history of gain measurements
    gains = np.asarray(
        [
            [10, 13],
            [11, 11],
            [12, 14],
            [13, 12],
        ]
    )
    volts = np.asarray(
        [
            [7.10, 2.23],
            [4.30, 5.30],
            [2.10, 0.10],
            [0.20, 4.33],
        ]
    )
    recommender.ingest_many(gains, volts)
    # Make sure the engine recommends the best solution
    assert recommender.suggest(1) == [12, 13]
    # Pass in results for this new measurement
    recommender.ingest_many([[12, 13]], [[2.13, 2.19]])
    # Check recommendations
    with pytest.raises(NoRecommendation):
        recommender.suggest(1)


@pytest.mark.slow
def test_plan_in_run_engine(ion_chamber):
    RE = RunEngine()
    with init_devices(mock=True):
        aps = ApsMachine()
        motor = Motor("")
    sd = bpp.SupplementalData(
        baseline=[],
        monitors=[],
        flyers=[],
    )
    sd.monitors.append(motor.user_readback)
    RE.preprocessors.append(sd)
    plan = auto_gain(ion_chambers=[ion_chamber])
    RE(plan)


@pytest.fixture()
async def motor():
    motor = Motor("", name="motor")
    await motor.connect(mock=True)
    return motor


def simulate_preamp(ion_chamber, positioner, best_gain):
    """Make the voltmeter read like a real pre-amp.

    The output rises about ten-fold every three gain levels, and is
    on target (2.5 V) at ``best_gain(position)``, so a weaker beam
    needs a higher gain.

    """

    async def measure():
        gain = await ion_chamber.preamp.gain_level.get_value()
        position = await positioner.user_setpoint.get_value()
        volts = 2.5 * 10 ** ((gain - best_gain(position)) / 3)
        set_mock_value(ion_chamber.voltmeter_channel.final_value, volts)

    callback_on_mock_execute(ion_chamber.voltmeter_channel.process_record, measure)


def test_plan_positional_ion_chambers(ion_chamber):
    """Older calls give the ion chambers as the only positional argument."""
    queue = Queue()
    queue.put({ion_chamber.preamp.gain_level.name: 12})
    queue.put(None)
    msgs = list(auto_gain([ion_chamber], queue=queue))
    set_msgs = [msg for msg in msgs if msg.command == "set"]
    assert [msg.args[0] for msg in set_msgs] == [13, 12]


def test_plan_multiple_positions(ion_chamber, motor):
    """Does the plan optimize the gains at each point of the range?"""
    queue = Queue()
    for i in range(3):
        queue.put(None)
    plan = auto_gain(motor, 0, 10, ion_chambers=[ion_chamber], num=3, queue=queue)
    msgs = list(plan)
    positions = [msg.args[0] for msg in msgs if msg.obj is motor]
    assert positions == [0, 5, 10]
    open_msgs = [msg for msg in msgs if msg.command == "open_run"]
    assert len(open_msgs) == 3


def test_plan_moves_positioners_together(ion_chamber, motor):
    other_motor = Motor("", name="other_motor")
    queue = Queue()
    for i in range(2):
        queue.put(None)
    plan = auto_gain(
        motor, 0, 10, other_motor, 100, 200, ion_chambers=[ion_chamber], queue=queue
    )
    msgs = list(plan)
    assert [msg.args[0] for msg in msgs if msg.obj is motor] == [0, 10]
    assert [msg.args[0] for msg in msgs if msg.obj is other_motor] == [100, 200]


def test_plan_passes_search_args(ion_chamber, motor, monkeypatch):
    queue = Queue()
    for i in range(2):
        queue.put(None)
    monkeypatch.setattr(_auto_gain, "GainRecommender", MagicMock())
    plan = auto_gain(
        motor,
        0,
        10,
        ion_chambers=[ion_chamber],
        volts_min=1.0,
        volts_max=4.0,
        prefer="upper",
        queue=queue,
    )
    list(plan)
    assert _auto_gain.GainRecommender.call_count == 2
    _auto_gain.GainRecommender.assert_called_with(
        volts_min=1.0, volts_max=4.0, target_volts=4.0
    )


@pytest.mark.parametrize(
    "args,num", [(("motor", 0), 2), (("motor", 0, 10), 1)], ids=["no-stop", "num=1"]
)
def test_plan_rejects_bad_args(ion_chamber, motor, args, num):
    args = [motor if arg == "motor" else arg for arg in args]
    with pytest.raises(ValueError):
        list(auto_gain(*args, ion_chambers=[ion_chamber], num=num))


@pytest.mark.slow
def test_plan_keeps_lowest_gain(ion_chamber, motor):
    """Is each pre-amp left at the gain that suits the brightest point?"""
    best_gains = {0: 14, 5: 11, 10: 12}
    simulate_preamp(ion_chamber, motor, lambda pos: best_gains[round(pos)])
    RE = RunEngine(call_returns_result=True)
    result = RE(auto_gain(motor, 0, 10, ion_chambers=[ion_chamber], num=3))
    assert result.plan_result == {ion_chamber.name: 11}
    gain = RE(bps.rd(ion_chamber.preamp.gain_level)).plan_result
    assert gain == 11


def test_choose_lowest_gains():
    gains = {
        "I0": {"8133.0 eV": 12, "8483.0 eV": 13, "8833.0 eV": 14},
        "It": {"8133.0 eV": 9, "8483.0 eV": 11, "8833.0 eV": 10},
    }
    assert _auto_gain.choose_lowest_gains(gains) == {"I0": 12, "It": 9}


def test_choose_lowest_gains_warns_on_wide_spread(caplog):
    gains = {"It": {"8133.0 eV": 8, "8833.0 eV": 12}}
    with caplog.at_level(logging.WARNING):
        assert _auto_gain.choose_lowest_gains(gains) == {"It": 8}
    assert "8833.0 eV" in caplog.text


def test_choose_lowest_gains_quiet_on_narrow_spread(caplog):
    gains = {"It": {"8133.0 eV": 10, "8833.0 eV": 12}}
    with caplog.at_level(logging.WARNING):
        _auto_gain.choose_lowest_gains(gains)
    assert caplog.text == ""


def test_exafs_energies(ion_chamber, mono):
    """Does the EXAFS plan visit both ends of the range and the middle?"""
    queue = Queue()
    for i in range(3):
        queue.put(None)
    plan = auto_gain_exafs(
        8333,
        ion_chambers=[ion_chamber],
        monochromators=[mono],
        undulators=[],
        queue=queue,
    )
    msgs = list(plan)
    energies = [msg.args[0] for msg in msgs if msg.obj is mono.energy]
    assert energies == [8133, 8483, 8833]


def test_exafs_edge_name(ion_chamber, mono):
    """Can E0 be given as an edge name, like xafs_scan?"""
    queue = Queue()
    for i in range(2):
        queue.put(None)
    plan = auto_gain_exafs(
        "Ni-K",
        ion_chambers=[ion_chamber],
        e_min=-100,
        e_max=300,
        num=2,
        monochromators=[mono],
        undulators=[],
        queue=queue,
    )
    msgs = list(plan)
    energies = [msg.args[0] for msg in msgs if msg.obj is mono.energy]
    assert energies == pytest.approx([8233, 8633], abs=1)


@pytest.mark.parametrize(
    "kwargs", [{"num": 1}, {"e_min": 100, "e_max": -100}], ids=["num=1", "reversed"]
)
def test_exafs_rejects_bad_range(ion_chamber, kwargs):
    with pytest.raises(ValueError):
        list(auto_gain_exafs(8333, ion_chambers=[ion_chamber], **kwargs))


@pytest.mark.slow
def test_exafs_keeps_lowest_gain(ion_chamber, mono):
    """Is each pre-amp left at a gain that is safe across the range?"""
    # The beam gets weaker towards high energy
    best_gains = {8133: 10, 8483: 11, 8833: 12}
    simulate_preamp(ion_chamber, mono.energy, lambda E: best_gains[round(E)])
    RE = RunEngine(call_returns_result=True)
    plan = auto_gain_exafs(
        8333, ion_chambers=[ion_chamber], monochromators=[mono], undulators=[]
    )
    result = RE(plan)
    assert result.plan_result == {ion_chamber.name: 10}
