"""Unit tests for the price_fetcher service."""

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from ocmonitor.services.price_fetcher import (
    acquire_lock,
    fetch_models_dev_json,
    get_remote_payload,
    load_cached_payload,
    map_models_dev_to_local,
    release_lock,
    save_cached_payload_atomic,
)


class TestFetchModelsDevJson:
    """Tests for fetch_models_dev_json function."""

    def test_fetch_models_dev_success_parses_json(self):
        """Test successful fetch returns parsed JSON."""
        mock_response = Mock()
        mock_response.read.return_value = b'{"providers": {"test": {"models": {}}}}'
        
        # urlopen is used as a context manager
        mock_cm = Mock()
        mock_cm.__enter__ = Mock(return_value=mock_response)
        mock_cm.__exit__ = Mock(return_value=False)
        
        with patch('ocmonitor.services.price_fetcher.urlopen', return_value=mock_cm):
            result = fetch_models_dev_json("https://models.dev/api.json", timeout=8)
        
        assert result == {"providers": {"test": {"models": {}}}}

    def test_fetch_models_dev_http_error_returns_none(self):
        """Test HTTP error returns None."""
        from urllib.error import HTTPError
        
        with patch(
            'ocmonitor.services.price_fetcher.urlopen',
            side_effect=HTTPError(None, 500, "Internal Server Error", None, None)
        ):
            result = fetch_models_dev_json("https://models.dev/api.json", timeout=8)
        
        assert result is None

    def test_fetch_models_dev_timeout_returns_none(self):
        """Test timeout returns None."""
        with patch(
            'ocmonitor.services.price_fetcher.urlopen',
            side_effect=TimeoutError()
        ):
            result = fetch_models_dev_json("https://models.dev/api.json", timeout=8)
        
        assert result is None

    def test_fetch_models_dev_json_decode_error_returns_none(self):
        """Test JSON decode error returns None."""
        mock_response = Mock()
        mock_response.read.return_value = b'invalid json'
        
        with patch('ocmonitor.services.price_fetcher.urlopen', return_value=mock_response):
            result = fetch_models_dev_json("https://models.dev/api.json", timeout=8)
        
        assert result is None


class TestLoadCachedPayload:
    """Tests for load_cached_payload function."""

    def test_cache_fresh_skips_network(self, tmp_path):
        """Test fresh cache is loaded from disk."""
        cache_path = tmp_path / "cache.json"
        envelope = {
            "schema_version": 1,
            "payload": {"test": "data"},
        }
        cache_path.write_text(json.dumps(envelope))
        
        result = load_cached_payload(cache_path)
        
        assert result == envelope

    def test_cache_missing_returns_none(self, tmp_path):
        """Test missing cache returns None."""
        cache_path = tmp_path / "nonexistent.json"
        
        result = load_cached_payload(cache_path)
        
        assert result is None

    def test_cache_invalid_json_returns_none(self, tmp_path):
        """Test invalid JSON cache returns None."""
        cache_path = tmp_path / "cache.json"
        cache_path.write_text("invalid json")
        
        result = load_cached_payload(cache_path)
        
        assert result is None

    def test_cache_no_payload_returns_none(self, tmp_path):
        """Test cache without payload field returns None."""
        cache_path = tmp_path / "cache.json"
        cache_path.write_text(json.dumps({"schema_version": 1}))
        
        result = load_cached_payload(cache_path)
        
        assert result is None


class TestSaveCachedPayloadAtomic:
    """Tests for save_cached_payload_atomic function."""

    def test_cache_write_is_atomic(self, tmp_path):
        """Test cache is written atomically."""
        cache_path = tmp_path / "cache.json"
        envelope = {
            "schema_version": 1,
            "payload": {"test": "data"},
        }
        
        result = save_cached_payload_atomic(cache_path, envelope)
        
        assert result is True
        assert cache_path.exists()
        assert not (tmp_path / "cache.tmp").exists()
        assert json.loads(cache_path.read_text()) == envelope

    def test_cache_write_creates_parent_dirs(self, tmp_path):
        """Test cache write creates parent directories."""
        cache_path = tmp_path / "subdir" / "nested" / "cache.json"
        envelope = {"schema_version": 1, "payload": {}}
        
        result = save_cached_payload_atomic(cache_path, envelope)
        
        assert result is True
        assert cache_path.exists()


class TestLockMechanism:
    """Tests for file locking mechanism."""

    def test_acquire_and_release_lock(self, tmp_path):
        """Test lock can be acquired and released."""
        lock_path = tmp_path / "cache.lock"
        
        acquired = acquire_lock(lock_path, timeout=1.0)
        
        assert acquired is True
        assert lock_path.exists()
        
        release_lock(lock_path)
        
        assert not lock_path.exists()

    def test_lock_file_prevents_concurrent_access(self, tmp_path):
        """Test lock file prevents concurrent access."""
        lock_path = tmp_path / "cache.lock"
        
        # Acquire lock in main thread
        acquired = acquire_lock(lock_path, timeout=0.5)
        assert acquired is True
        
        # Try to acquire in another thread - should fail
        results = []
        
        def try_acquire():
            results.append(acquire_lock(lock_path, timeout=0.1))
        
        thread = threading.Thread(target=try_acquire)
        thread.start()
        thread.join()
        
        assert results[0] is False
        
        release_lock(lock_path)


class TestGetRemotePayload:
    """Tests for get_remote_payload function."""

    def test_cache_fresh_skips_network(self, tmp_path):
        """Test fresh cache is used without network request."""
        cache_path = tmp_path / "cache.json"
        future = datetime.now(timezone.utc) + timedelta(hours=1)
        envelope = {
            "schema_version": 1,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": future.isoformat(),
            "payload": {"test": "cached"},
        }
        save_cached_payload_atomic(cache_path, envelope)
        
        with patch('ocmonitor.services.price_fetcher.fetch_models_dev_json') as mock_fetch:
            result = get_remote_payload(
                url="https://models.dev/api.json",
                timeout=8,
                cache_path=cache_path,
                cache_ttl_hours=24,
            )
        
        mock_fetch.assert_not_called()
        assert result == {"test": "cached"}

    def test_cache_stale_refreshes(self, tmp_path):
        """Test stale cache triggers network refresh."""
        cache_path = tmp_path / "cache.json"
        past = datetime.now(timezone.utc) - timedelta(hours=1)
        old_envelope = {
            "schema_version": 1,
            "fetched_at": (past - timedelta(hours=25)).isoformat(),
            "expires_at": past.isoformat(),
            "payload": {"test": "old"},
        }
        save_cached_payload_atomic(cache_path, old_envelope)
        
        new_payload = {"test": "new"}
        
        with patch(
            'ocmonitor.services.price_fetcher.fetch_models_dev_json',
            return_value=new_payload
        ) as mock_fetch:
            result = get_remote_payload(
                url="https://models.dev/api.json",
                timeout=8,
                cache_path=cache_path,
                cache_ttl_hours=24,
            )
        
        mock_fetch.assert_called_once()
        assert result == new_payload
        
        # Verify cache was updated
        updated_envelope = load_cached_payload(cache_path)
        assert updated_envelope["payload"] == new_payload

    def test_cache_stale_fetch_failure_uses_stale_when_allowed(self, tmp_path):
        """Test stale cache is used when fetch fails and allowed."""
        cache_path = tmp_path / "cache.json"
        past = datetime.now(timezone.utc) - timedelta(hours=1)
        old_envelope = {
            "schema_version": 1,
            "fetched_at": (past - timedelta(hours=25)).isoformat(),
            "expires_at": past.isoformat(),
            "payload": {"test": "stale"},
        }
        save_cached_payload_atomic(cache_path, old_envelope)
        
        with patch(
            'ocmonitor.services.price_fetcher.fetch_models_dev_json',
            return_value=None
        ):
            result = get_remote_payload(
                url="https://models.dev/api.json",
                timeout=8,
                cache_path=cache_path,
                cache_ttl_hours=24,
                allow_stale_on_error=True,
            )
        
        assert result == {"test": "stale"}

    def test_cache_stale_fetch_failure_returns_none_when_not_allowed(self, tmp_path):
        """Test None returned when fetch fails and stale not allowed."""
        cache_path = tmp_path / "cache.json"
        past = datetime.now(timezone.utc) - timedelta(hours=1)
        old_envelope = {
            "schema_version": 1,
            "expires_at": past.isoformat(),
            "payload": {"test": "stale"},
        }
        save_cached_payload_atomic(cache_path, old_envelope)
        
        with patch(
            'ocmonitor.services.price_fetcher.fetch_models_dev_json',
            return_value=None
        ):
            result = get_remote_payload(
                url="https://models.dev/api.json",
                timeout=8,
                cache_path=cache_path,
                cache_ttl_hours=24,
                allow_stale_on_error=False,
            )
        
        assert result is None

    def test_cache_missing_and_fetch_failure_returns_none(self, tmp_path):
        """Test None returned when no cache and fetch fails."""
        cache_path = tmp_path / "cache.json"
        
        with patch(
            'ocmonitor.services.price_fetcher.fetch_models_dev_json',
            return_value=None
        ):
            result = get_remote_payload(
                url="https://models.dev/api.json",
                timeout=8,
                cache_path=cache_path,
                cache_ttl_hours=24,
            )
        
        assert result is None


class TestMapModelsDevToLocal:
    """Tests for map_models_dev_to_local function."""

    def test_map_models_dev_fields_to_local_schema(self):
        """Test correct field mapping from remote to local format."""
        payload = {
            "providers": {
                "openai": {
                    "models": {
                        "gpt-4": {
                            "cost": {
                                "prompt": 3.00,
                                "completion": 15.00,
                                "input_cache_write": 3.75,
                                "input_cache_read": 0.30,
                            },
                            "limit": {
                                "context": 128000,
                            }
                        }
                    }
                }
            }
        }
        
        result = map_models_dev_to_local(payload)
        
        assert "gpt-4" in result
        assert "openai/gpt-4" in result
        
        for key in ["gpt-4", "openai/gpt-4"]:
            assert result[key]["input"] == 3.00
            assert result[key]["output"] == 15.00
            assert result[key]["cacheWrite"] == 3.75
            assert result[key]["cacheRead"] == 0.30
            assert result[key]["contextWindow"] == 128000
            assert result[key]["sessionQuota"] == 0.0

    def test_map_missing_cost_fields_defaults_to_zero(self):
        """Test missing cost fields default to zero."""
        payload = {
            "providers": {
                "test": {
                    "models": {
                        "minimal": {
                            "cost": {},
                            "limit": {}
                        }
                    }
                }
            }
        }
        
        result = map_models_dev_to_local(payload)
        
        assert result["minimal"]["input"] == 0.0
        assert result["minimal"]["output"] == 0.0
        assert result["minimal"]["cacheWrite"] == 0.0
        assert result["minimal"]["cacheRead"] == 0.0
        assert result["minimal"]["contextWindow"] == 0

    def test_map_creates_bare_and_provider_prefixed_keys(self):
        """Test both bare and provider-prefixed keys are created."""
        payload = {
            "providers": {
                "anthropic": {
                    "models": {
                        "claude-3-opus": {
                            "cost": {"prompt": 5.00, "completion": 25.00},
                            "limit": {"context": 200000}
                        }
                    }
                }
            }
        }
        
        result = map_models_dev_to_local(payload)
        
        # Both keys should exist
        assert "claude-3-opus" in result
        assert "anthropic/claude-3-opus" in result
        
        # Both should have same data
        assert result["claude-3-opus"] == result["anthropic/claude-3-opus"]

    def test_map_handles_empty_payload(self):
        """Test empty payload returns empty dict."""
        result = map_models_dev_to_local({})
        assert result == {}

    def test_map_handles_invalid_payload(self):
        """Test invalid payload returns empty dict."""
        result = map_models_dev_to_local("not a dict")
        assert result == {}

    def test_map_handles_missing_providers(self):
        """Test payload without providers returns empty dict."""
        result = map_models_dev_to_local({"other_key": "value"})
        assert result == {}

    def test_map_preserves_existing_keys_from_different_providers(self):
        """Test same model from different providers don't overwrite each other."""
        payload = {
            "providers": {
                "provider1": {
                    "models": {
                        "shared-model": {
                            "cost": {"prompt": 1.00},
                            "limit": {"context": 1000}
                        }
                    }
                },
                "provider2": {
                    "models": {
                        "shared-model": {
                            "cost": {"prompt": 2.00},
                            "limit": {"context": 2000}
                        }
                    }
                }
            }
        }
        
        result = map_models_dev_to_local(payload)
        
        # Bare key should keep first provider's data (provider1)
        assert result["shared-model"]["input"] == 1.00
        assert result["shared-model"]["contextWindow"] == 1000
        
        # Prefixed keys should have their respective provider's data
        assert result["provider1/shared-model"]["input"] == 1.00
        assert result["provider2/shared-model"]["input"] == 2.00

    def test_map_lowercases_keys(self):
        """Test model and provider IDs are lowercased."""
        payload = {
            "providers": {
                "OpenAI": {
                    "models": {
                        "GPT-4-Turbo": {
                            "cost": {"prompt": 10.00},
                            "limit": {"context": 10000}
                        }
                    }
                }
            }
        }
        
        result = map_models_dev_to_local(payload)
        
        assert "gpt-4-turbo" in result
        assert "openai/gpt-4-turbo" in result

    def test_map_current_models_dev_top_level_schema_and_cost_keys(self):
        """Test current models.dev top-level provider map and input/output/cache_read/cache_write keys."""
        payload = {
            "anthropic": {
                "id": "anthropic",
                "models": {
                    "claude-opus-4-7": {
                        "id": "claude-opus-4-7",
                        "cost": {
                            "input": 5.00,
                            "output": 25.00,
                            "cache_write": 6.25,
                            "cache_read": 0.50,
                        },
                        "limit": {
                            "context": 1000000,
                            "output": 128000,
                        },
                    }
                },
            },
            "openai": {
                "id": "openai",
                "models": {
                    "gpt-5.4": {
                        "id": "gpt-5.4",
                        "cost": {
                            "input": 2.50,
                            "output": 15.00,
                            "cache_read": 0.25,
                        },
                        "limit": {
                            "context": 1050000,
                        },
                    }
                },
            },
        }

        result = map_models_dev_to_local(payload)

        for key in ("claude-opus-4-7", "anthropic/claude-opus-4-7"):
            assert result[key] == {
                "input": 5.00,
                "output": 25.00,
                "cacheWrite": 6.25,
                "cacheRead": 0.50,
                "contextWindow": 1000000,
                "sessionQuota": 0.0,
            }

        for key in ("gpt-5.4", "openai/gpt-5.4"):
            assert result[key] == {
                "input": 2.50,
                "output": 15.00,
                "cacheWrite": 0.0,
                "cacheRead": 0.25,
                "contextWindow": 1050000,
                "sessionQuota": 0.0,
            }

    def test_map_canonical_tiers_outranks_context_over_200k_and_defaults_optional_tier_cache_rates(
        self,
    ):
        """Canonical cost.tiers[] outranks context_over_200k and defaults omitted tier cache rates to 0.0."""
        payload = {
            "openai": {
                "models": {
                    "gpt-5.6-luna": {
                        "cost": {
                            "input": 0.2,
                            "output": 1.2,
                            "cache_read": 0.02,
                            "tiers": [
                                {
                                    "input": 0.4,
                                    "output": 1.8,
                                    "cache_read": 0.04,
                                    "tier": {"type": "context", "size": 272000},
                                }
                            ],
                            "context_over_200k": {
                                "input": 0.4,
                                "output": 1.8,
                                "cache_read": 0.04,
                            },
                        },
                        "limit": {"context": 1050000},
                    }
                }
            },
            "github-copilot": {
                "models": {
                    "claude-haiku-5.5": {
                        "cost": {
                            "input": 0.1,
                            "output": 0.5,
                            "cache_read": 0.01,
                            "cache_write": 0.125,
                            "tiers": [
                                {
                                    "input": 0.5,
                                    "output": 2.5,
                                    "cache_read": 0.05,
                                    "cache_write": 0.625,
                                    "tier": {"type": "context", "size": 100000},
                                }
                            ],
                        },
                        "limit": {"context": 1000000},
                    }
                }
            },
            "legacy-provider": {
                "models": {
                    "legacy-tiered": {
                        "cost": {
                            "input": 1.0,
                            "output": 5.0,
                            "context_over_200k": {
                                "input": 2.0,
                                "output": 10.0,
                            },
                        },
                        "limit": {"context": 400000},
                    }
                }
            },
        }

        result = map_models_dev_to_local(payload)

        assert result["openai/gpt-5.6-luna"]["tiers"] == [
            {
                "input": 0.4,
                "output": 1.8,
                "cache_read": 0.04,
                "cache_write": 0.0,
                "tier": {"type": "context", "size": 272000},
            }
        ]
        assert result["github-copilot/claude-haiku-5.5"]["tiers"] == [
            {
                "input": 0.5,
                "output": 2.5,
                "cache_read": 0.05,
                "cache_write": 0.625,
                "tier": {"type": "context", "size": 100000},
            }
        ]
        assert result["legacy-provider/legacy-tiered"]["tiers"] == [
            {
                "input": 2.0,
                "output": 10.0,
                "cache_read": 0.0,
                "cache_write": 0.0,
                "tier": {"type": "context", "size": 200000},
            }
        ]

    def test_packaged_models_json_includes_refreshed_copilot_and_configured_models(
        self,
    ):
        """Packaged models.json loads all 37 Copilot models and refreshed configured provider models."""
        from decimal import Decimal
        from ocmonitor.config import ConfigManager

        pricing = ConfigManager().load_pricing_data(no_remote=True)
        copilot_keys = [k for k in pricing if k.startswith("github-copilot/")]
        assert len(copilot_keys) == 37

        opus = pricing["github-copilot/claude-opus-5.5"]
        assert (opus.input, opus.output, opus.cache_read, opus.cache_write) == (
            Decimal("4"),
            Decimal("20"),
            Decimal("0.2"),
            Decimal("5"),
        )

        haiku = pricing["github-copilot/claude-haiku-5.5"]
        assert haiku.resolve_rates(100000) == (
            Decimal("0.1"),
            Decimal("0.5"),
            Decimal("0.125"),
            Decimal("0.01"),
        )
        assert haiku.resolve_rates(100001) == (
            Decimal("0.5"),
            Decimal("2.5"),
            Decimal("0.625"),
            Decimal("0.05"),
        )

        for required_key in (
            "github-copilot/gemini-4-carbon",
            "github-copilot/gpt-6.1-sol",
            "github-copilot/gpt-5.6-luna",
            "openai/gpt-6.1-sol",
            "openai/gpt-5.6-luna",
            "anthropic/claude-opus-5.5",
            "alibaba/qwen3.8-max",
            "zhipuai/glm-5.3",
        ):
            assert required_key in pricing
