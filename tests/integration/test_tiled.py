# Tests to check the integration of Haven with Tiled

import json
from pathlib import Path

import pytest
from ophyd_async import sim
from ophyd_async.core import init_devices

from haven import run_engine, tiled_writer
from haven.iconfig import TiledConfig
from haven.plans import scan


@pytest.fixture()
def writer(tiled_catalog):

    writer_ = tiled_writer(
        TiledConfig(writer_profile="tiled_writable", writer_batch_size=1)
    )
    try:
        yield writer_
    finally:
        writer_.client.context.close()


@pytest.mark.slow
# This warning gets raised when running with github actions
@pytest.mark.filterwarnings(
    'ignore:.*"/home/runner/work/haven/haven" is shallow and may cause errors:UserWarning'
)
@pytest.mark.filterwarnings(
    "ignore:.*does not correspond to a valid versioning date:UserWarning"
)
def test_streams(writer):
    RE = run_engine(tiled_writer=writer, call_returns_result=True)
    # Prepare ophyd-async devices
    pattern_generator = sim.PatternGenerator()
    with init_devices():
        stage = sim.SimStage(pattern_generator)
        pdet = sim.SimPointDetector(pattern_generator)
    # Execute the plan
    plan = scan([pdet], stage.x, -0.628318, 0.628318, 5)
    result = RE(plan)
    # Check that the correct streams were written
    assert result.exit_status == "success"
    (uid,) = result.run_start_uids
    assert "primary" in writer.client[uid].keys()


@pytest.mark.slow
# This warning gets raised when running with github actions
@pytest.mark.filterwarnings(
    'ignore:.*"/home/runner/work/haven/haven" is shallow and may cause errors:UserWarning'
)
@pytest.mark.filterwarnings(
    "ignore:.*does not correspond to a valid versioning date:UserWarning"
)
def test_tiled_writer_array_shape(writer, tiled_server):
    # Bluesky-tiled-writer recently changed the array shape, make sure
    # it works
    jsonfile = Path(__file__).parent / "sim-det-docs.json"
    with open(jsonfile, mode="r") as fd:
        docs = [json.loads(line) for line in fd.readlines()]
        for doc in docs:
            if doc["name"] == "stream_resource":
                doc["doc"]["uri"] = doc["doc"]["uri"].format(
                    storage_path=tiled_server.storage_path
                )
    # Execute the plan
    for doc in docs:
        from pprint import pprint

        pprint(doc)
        writer(*doc.values())
    # Check that the array adapter has the correct shape
    uid = docs[0]["doc"]["uid"]
    run = writer.client[uid]
    assert run["primary"]["sim_det"].shape == (3, 1, 1040, 1392)


# -----------------------------------------------------------------------------
# :author:    Mark Wolfman
# :email:     wolfman@anl.gov
# :copyright: Copyright © 2026, UChicago Argonne, LLC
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
