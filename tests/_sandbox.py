"""One private root per test process, independent of the caller's configuration."""
import os
import shutil
import tempfile
from pathlib import Path

_root = tempfile.TemporaryDirectory(prefix="amh-suite-")
_data = Path(_root.name) / "data"
os.environ["AMH_DATA"] = str(_data)
os.environ.pop("AMH_TOKEN", None)

import store  # noqa: E402


def reset_data():
    if store.DATA != _data or _data.is_symlink() or _data.parent.is_symlink():
        raise RuntimeError("Refusing to reset a directory outside the test sandbox")
    if _data.exists():
        shutil.rmtree(_data)
