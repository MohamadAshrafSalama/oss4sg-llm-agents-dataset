"""Unit tests for pipeline/scripts/llm_config.py."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import llm_config


def _valid_profile():
    return {
        'model': 'test-model',
        'context_tokens': 16384,
        'default_output_tokens': 2048,
        'max_active_sequences': 4,
        'max_clients': 8,
    }


class LoadProfileTest(unittest.TestCase):
    def _write_profile(self, directory, name, data):
        path = Path(directory) / name
        path.write_text(json.dumps(data), encoding='utf-8')
        return path

    def test_shipped_llm_config_loads_with_sha256(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            profile = llm_config.load_profile()
        sha = profile['config_sha256']
        self.assertIsInstance(sha, str)
        self.assertEqual(len(sha), 64)
        self.assertTrue(all(c in '0123456789abcdef' for c in sha))
        self.assertLess(profile['default_output_tokens'], profile['context_tokens'])
        self.assertLessEqual(profile['context_tokens'], 131072)
        self.assertLessEqual(profile['max_active_sequences'], profile['max_clients'])
        self.assertLessEqual(profile['max_clients'], 32)

    def test_rejects_default_output_tokens_not_below_context_tokens(self):
        with tempfile.TemporaryDirectory() as td:
            for output_tokens in (0, -1, 16384, 20000):
                data = _valid_profile()
                data['default_output_tokens'] = output_tokens
                path = self._write_profile(td, f'out_{output_tokens}.json', data)
                with self.subTest(default_output_tokens=output_tokens):
                    with self.assertRaises(ValueError):
                        llm_config.load_profile({'model_profile': str(path)})

    def test_rejects_context_tokens_above_limit(self):
        with tempfile.TemporaryDirectory() as td:
            for context_tokens in (0, 131073):
                data = _valid_profile()
                data['context_tokens'] = context_tokens
                path = self._write_profile(td, f'ctx_{context_tokens}.json', data)
                with self.subTest(context_tokens=context_tokens):
                    with self.assertRaises(ValueError):
                        llm_config.load_profile({'model_profile': str(path)})

    def test_rejects_max_active_sequences_above_max_clients(self):
        with tempfile.TemporaryDirectory() as td:
            for active_seqs in (0, -2, 9):
                data = _valid_profile()
                data['max_active_sequences'] = active_seqs
                path = self._write_profile(td, f'seq_{active_seqs}.json', data)
                with self.subTest(max_active_sequences=active_seqs):
                    with self.assertRaises(ValueError):
                        llm_config.load_profile({'model_profile': str(path)})

    def test_rejects_max_clients_above_limit(self):
        with tempfile.TemporaryDirectory() as td:
            for max_clients in (0, 33):
                data = _valid_profile()
                data['max_clients'] = max_clients
                path = self._write_profile(td, f'clients_{max_clients}.json', data)
                with self.subTest(max_clients=max_clients):
                    with self.assertRaises(ValueError):
                        llm_config.load_profile({'model_profile': str(path)})

    def test_missing_required_keys_raise_value_error_naming_key(self):
        required_keys = (
            'default_output_tokens',
            'context_tokens',
            'max_active_sequences',
            'max_clients',
        )
        with tempfile.TemporaryDirectory() as td:
            for key in required_keys:
                data = _valid_profile()
                del data[key]
                path = self._write_profile(td, f'missing_{key}.json', data)
                with self.subTest(missing_key=key):
                    with self.assertRaises(ValueError) as ctx:
                        llm_config.load_profile({'model_profile': str(path)})
                    self.assertIn(key, str(ctx.exception))

    def test_lookup_order_config_beats_env_beats_default(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_data = _valid_profile()
            cfg_data['model'] = 'from-config'
            env_data = _valid_profile()
            env_data['model'] = 'from-env'
            cfg_file = self._write_profile(td, 'cfg.json', cfg_data)
            env_file = self._write_profile(td, 'env.json', env_data)
            with mock.patch.dict(os.environ, {'OSS4SG_MODEL_PROFILE': str(env_file)}, clear=True):
                loaded_cfg = llm_config.load_profile({'model_profile': str(cfg_file)})
                self.assertEqual(loaded_cfg['model'], 'from-config')
                loaded_env = llm_config.load_profile({})
                self.assertEqual(loaded_env['model'], 'from-env')
            with mock.patch.dict(os.environ, {}, clear=True):
                loaded_default = llm_config.load_profile()
                shipped = json.loads(llm_config.DEFAULT_PROFILE.read_text(encoding='utf-8'))
                self.assertEqual(loaded_default['model'], shipped['model'])
