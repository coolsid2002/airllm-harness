# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Loads backend extension tools from plain Python files, without changing Artemis itself.

Set ``ARTEMIS_EXTENSIONS`` to one or more file paths (separated by ``os.pathsep``). Each file
defines ``extensions(actuator) -> list[ExtensionTool]``. The tools then appear on the device
action server and in the agents' tool lists exactly like built-in extension tools, and go through
the same ``validate_actuator`` checks (unique names, self-explanatory descriptions).

A file that fails to load is logged and skipped, so a broken extension never stops a task.
"""

import importlib.util
import os
from types import ModuleType
from typing import Any

from artemis.mcp.action_manifest import ExtensionTool
from third_party.mobile_use.utils.logger import get_logger

logger = get_logger(__name__)

ENV_VAR = "ARTEMIS_EXTENSIONS"
_modules: dict[str, ModuleType | None] = {}


def _load_module(path: str) -> ModuleType | None:
    if path not in _modules:
        try:
            spec = importlib.util.spec_from_file_location(f"artemis_extension_{len(_modules)}", path)
            if spec is None or spec.loader is None:
                raise ImportError(f"not a Python file: {path}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if not callable(getattr(module, "extensions", None)):
                raise AttributeError("defines no extensions(actuator) function")
            _modules[path] = module
            logger.info(f"Loaded Artemis extension file {path}")
        except Exception as e:  # noqa: BLE001 - a broken extension must not break tasks
            logger.warning(f"Skipping Artemis extension file {path}: {e}")
            _modules[path] = None
    return _modules[path]


def load_extensions(actuator: Any) -> list[ExtensionTool]:
    """Extension tools from every file listed in ``ARTEMIS_EXTENSIONS`` (empty when unset)."""
    tools: list[ExtensionTool] = []
    for path in filter(None, (p.strip() for p in os.environ.get(ENV_VAR, "").split(os.pathsep))):
        module = _load_module(os.path.expanduser(path))
        if module is None:
            continue
        try:
            tools.extend(module.extensions(actuator))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Artemis extension file {path} failed to build its tools: {e}")
    return tools
