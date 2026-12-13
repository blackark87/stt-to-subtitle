"""External providers exposed by the backend and their fixed API origins."""

from typing import Literal

ExternalModelProvider = Literal["openrouter", "venice"]

EXTERNAL_MODEL_DEFAULT_URLS: dict[ExternalModelProvider, str] = {
    "openrouter": "https://openrouter.ai/api/v1",
    "venice": "https://api.venice.ai/api/v1",
}
