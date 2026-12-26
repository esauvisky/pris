from collections.abc import Callable
from typing import Any

from pris_bridge.parts import Source
from pris_bridge.sources import lastpass

# Source type -> what builds one from its entry in the configuration.
SOURCES: dict[str, Callable[[dict[str, Any]], Source]] = {
    "lastpass": lastpass.from_config,
}
