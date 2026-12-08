"""Load this checkout's plugin rather than an installed AstrBot copy."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
MODULE_NAME = "data.plugins.astrbot_plugin_llm_executor.main"

for package_name, package_path in {
    "data": PLUGIN_ROOT.parent.parent,
    "data.plugins": PLUGIN_ROOT.parent,
    "data.plugins.astrbot_plugin_llm_executor": PLUGIN_ROOT,
}.items():
    if package_name not in sys.modules:
        package = ModuleType(package_name)
        package.__path__ = [str(package_path)]
        sys.modules[package_name] = package

spec = importlib.util.spec_from_file_location(MODULE_NAME, PLUGIN_ROOT / "main.py")
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[MODULE_NAME] = module
spec.loader.exec_module(module)
sys.modules["data.plugins.astrbot_plugin_llm_executor"].main = module
