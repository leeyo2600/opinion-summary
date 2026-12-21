"""Per-job connection profiles. No credentials or automatic provider fallback."""
from dataclasses import dataclass

from webapp.api import BASE_URL, MODEL, DEPARTMENT_MODEL


@dataclass(frozen=True)
class LlmConnection:
    provider: str
    label: str
    base_url: str
    model: str
    department_model: str
    token_field: str


def resolve_connection(provider='bizrouter'):
    if provider == 'bizrouter':
        return LlmConnection(provider, 'BizRouter', BASE_URL, MODEL, DEPARTMENT_MODEL, 'max_tokens')
    raise ValueError('BizRouter API 키만 사용할 수 있습니다.')
