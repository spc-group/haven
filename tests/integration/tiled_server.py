import shutil
import subprocess
import time
import warnings
from dataclasses import dataclass
from pathlib import Path

import httpx
from mirakuru import HTTPExecutor

CONFIG = """
uvicorn:
  host: {host}
  port: {port}

streaming_cache:
  uri: memory

authentication:
  allow_anonymous_access: true
  single_user_api_key: "{api_key}"

trees:
  - path: /
    tree: catalog
    args:
      uri: "{catalog_uri}"
      writable_storage:
        - "{storage_path}"
        - "{catalog_uri}"
      # This creates the database if it does not exist. This is convenient, but in
      # a horizontally-scaled deployment, this can be a race condition and multiple
      # containers may simultaneously attempt to create the database.
      # If that is a problem, set this to false, and run:
      #
      # tiled catalog init URI
      #
      # separately.
      readable_storage:
        - "{storage_path}"
      init_if_not_exists: true
"""


@dataclass()
class TiledServerInfo:
    storage_path: Path
    catalog_uri: str
    host: str = "127.0.0.1"
    port: str = "8719"
    Popen: subprocess.Popen | None = None
    scheme: str = "http://"
    api_key: str = "secret"
    executor: HTTPExecutor | None = None

    @property
    def uri(self):
        return f"{self.scheme}{self.host}:{self.port}"

    def start(self) -> None:
        """Start a simple empty tiled server for testing.

        catalog_path
          Where to create the sqlite catalog.

        """
        if self.executor is not None:
            raise RuntimeError("Tiled is already running")
        # Write the configuration file
        config_str = CONFIG.format(
            catalog_uri=self.catalog_uri,
            storage_path=self.storage_path,
            port=self.port,
            host=self.host,
            api_key=self.api_key,
        )
        print(config_str)
        config_file = self.storage_path / "server_config.yml"
        with open(config_file, mode="w") as fd:
            fd.write(config_str)
        ensure_server_not_running(self.uri)
        # Launch the Tiled server
        tiled_exe = shutil.which("tiled")
        assert tiled_exe is not None
        tiled_cmd = [tiled_exe, "serve", "config"]
        cmd = " ".join(tiled_cmd)
        self.executor = HTTPExecutor(
            cmd, self.uri, "(405|200)", stdout=2, stderr=2, timeout=20
        )
        self.executor.start()

    def stop(self):
        """End a Tiled server started with *start_server()*."""
        tiled_process = self.executor
        if tiled_process is None:
            warnings.warn("Cannot stop server that was not started.")
            return
        tiled_process._timeout = 1  # We need to force kill this for some reason
        tiled_process.stop()
        tiled_process = None


def ensure_server_not_running(uri):
    # Make sure the server is not running already
    try:
        httpx.get(uri)
    except httpx.ConnectError:
        pass
    else:
        raise RuntimeError(f"Tiled server already running at {uri}.")


def wait_for_server(uri: str, timeout=10):
    t0 = time.monotonic()
    while (time.monotonic() - t0) < timeout:
        try:
            response = httpx.get(uri)
        except httpx.ConnectError:
            continue
        else:
            response.raise_for_status()
            break
    else:
        raise RuntimeError(
            f"Tiled server at {uri} did not start with {timeout} seconds."
        )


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
