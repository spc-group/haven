import socket

import pytest
from pytest import MonkeyPatch
from pytest_postgresql.janitor import DatabaseJanitor
from tiled.client import from_uri

from .qserver import QserverInfo
from .tiled_server import TiledServerInfo

BASE_CONFIG = """
area_detector_root_path = "/tmp"
# Device settings that apply to all devices
mock_devices = true
device_files = {device_files}

# Metadata from the beamline scheduling system (BSS)
####################################################

# [data_management]
# uri = "https://localhost:12345/dm"
# beamline = "255-ID-Z"
# station_name = "255IDZ"
# username = "s255idzuser"
# password = "abc123"


##############
# Acquisition
##############

# This section describes how to connect to the queueserver and how
# queueserver data reaches the database. It does not generate any
# devices, but is intended to be read by the queueserver and Firefly
# GUI application to determine how to interact with the queue.

[ run_engine.default_metadata ]
# Additional metadata to inject in every scan
facility = "Advanced Photon Source"
beamline_id = "SPC Beamline (sector unknown)"
xray_source = "2.8 mm planar undulator"

"""


DEVICES_CONFIG = """
[[ "ophyd_async.sim.SimMotor" ]]
name = "sim_async_motor"

[[ "haven.devices.AxilonMonochromator" ]]
name = "monochromator"
prefix = "255idLerix:"


"""

TILED_CONFIG = """
[tiled]
cache_filepath = "/tmp/tiled/http_response_cache.db"
writer_profile = "tiled_writable"
# writer_backup_directory = "/tmp/tiled_writer_backup"
# writer_batch_size = 5
"""


@pytest.fixture()
def iconfig_file(monkeypatch, tmp_path):
    cfg_file = tmp_path / "iconfig.toml"
    monkeypatch.setenv("HAVEN_CONFIG", str(cfg_file))
    return cfg_file


@pytest.fixture()
def iconfig_simple(iconfig_file, tmp_path):
    devices_file = tmp_path / "devices.toml"
    with open(devices_file, mode="a") as fp:
        fp.write(DEVICES_CONFIG)
    with open(iconfig_file, mode="a") as fp:
        fp.write(BASE_CONFIG.format(device_files=[str(devices_file)]))
    return iconfig_file


@pytest.fixture()
def iconfig_tiled(iconfig_file):
    with open(iconfig_file, mode="a") as fp:
        fp.write(BASE_CONFIG.format(device_files=[]))
        fp.write(TILED_CONFIG)
    return iconfig_file


TILED_PROFILES = """
tiled_read_only:
  uri: {uri}
tiled_writable:
  uri: {uri}?api_key={api_key}
"""


@pytest.fixture(scope="session")
def tiled_server(tmp_path_factory, session_mocker, postgresql_proc):
    db_proc = postgresql_proc
    monkeypatch = MonkeyPatch()
    tmp_path = tmp_path_factory.mktemp("tiled")
    # Get a random open port
    with socket.socket() as sock:
        sock.bind(("", 0))
        port = sock.getsockname()[1]
    port = 8719
    dbjanitor = DatabaseJanitor(
        user=db_proc.user,
        host=db_proc.host,
        port=db_proc.port,
        dbname=db_proc.dbname,
        template_dbname=db_proc.template_dbname,
        maintenance_dbname=db_proc.maintenance_dbname,
        password=db_proc.password,
        isolation_level=None,
    )
    catalog_uri = f"postgresql://{db_proc.user}:{db_proc.password}@{db_proc.host}:{db_proc.port}/{db_proc.dbname}"
    # catalog_uri = f"sqlite:///{tmp_path / 'catalog.db'}"
    server_info = TiledServerInfo(tmp_path, port=str(port), catalog_uri=catalog_uri)
    monkeypatch.setenv("TILED_CONFIG", str(tmp_path / "server_config.yml"))
    # Start the tiled server
    # Set up the profiles corresponding to the server
    profile_dir = tmp_path / "tiled" / "profiles"
    profile_dir.mkdir(parents=True)
    session_mocker.patch("tiled.profiles.paths", [profile_dir])
    with open(profile_dir / "default.yml", mode="w") as fp:
        fp.write(
            TILED_PROFILES.format(uri=server_info.uri, api_key=server_info.api_key)
        )
    with dbjanitor:
        try:
            server_info.start()
            # Execute tests
            yield server_info
        finally:
            # Make sure the server gets cleaned up when we're done
            monkeypatch.undo()
            server_info.stop()


@pytest.fixture()
def tiled_catalog(tiled_server):
    catalog = from_uri(tiled_server.uri, api_key=tiled_server.api_key)
    existing_keys = list(catalog.keys())
    try:
        yield catalog
    finally:
        # Remove any transiently created datasets
        new_keys = [key for key in catalog.keys() if key not in existing_keys]
        for key in new_keys:
            catalog[key].delete(recursive=True, external_only=False)
        catalog.context.close()
        del catalog


# @pytest.fixture()
# def tiled_server(tmp_path, mocker, redisdb, monkeypatch):
#     server_info = TiledServerInfo(tmp_path)
#     monkeypatch.setenv("TILED_CONFIG", str(tmp_path / "server_config.yml"))
#     # Start the tiled server
#     # Set up the profiles corresponding to the server
#     profile_dir = tmp_path / "tiled" / "profiles"
#     profile_dir.mkdir(parents=True)
#     mocker.patch("tiled.profiles.paths", [profile_dir])
#     with open(profile_dir / "default.yml", mode="w") as fp:
#         fp.write(
#             TILED_PROFILES.format(uri=server_info.uri, api_key=server_info.api_key)
#         )
#     try:
#         server_info.start()
#         # Execute tests
#         yield server_info
#     finally:
#         # Make sure the server gets cleaned up when we're done
#         server_info.stop()


@pytest.fixture(scope="function")
def qserver(tmp_path_factory, monkeypatch, redisdb, iconfig_simple):
    tmp_path = tmp_path_factory.mktemp("qserver")
    monkeypatch.setenv("BLUESKY_DIR", str(tmp_path))

    # Execute tests
    server_info = QserverInfo(bluesky_dir=tmp_path)
    try:
        # Start the tiled server
        server_info.start()
        # server_info.open_environment()
        yield server_info
    finally:
        server_info.stop()


# -----------------------------------------------------------------------------
# :author:    Mark Wolfman
# :email:     wolfman@anl.gov
# :copyright: Copyright © 2025, UChicago Argonne, LLC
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
