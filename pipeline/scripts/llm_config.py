"""Shared, non-secret model profile used by launcher, gateway and clients."""
import hashlib
import json
import os
from pathlib import Path

DEFAULT_PROFILE = Path(__file__).with_name('llm_config.json')


def load_profile(config=None):
    config = config or {}
    path = Path(config.get('model_profile') or os.environ.get('OSS4SG_MODEL_PROFILE', DEFAULT_PROFILE))
    profile = json.loads(path.read_text())
    for key in ('default_output_tokens', 'context_tokens', 'max_active_sequences', 'max_clients'):
        if key not in profile:
            raise ValueError(f'Missing required key {key!r} in model profile.')
    if not 1 <= profile['default_output_tokens'] < profile['context_tokens'] <= 131072:
        raise ValueError('Invalid total context/output budget in model profile.')
    if not 1 <= profile['max_active_sequences'] <= profile['max_clients'] <= 32:
        raise ValueError('Invalid admission limits in model profile.')
    profile['config_sha256'] = hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
    return profile
