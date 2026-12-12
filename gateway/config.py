"""Loads settings (env vars) and the provided data files into typed objects."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8080
    db_path: str = str(ROOT / "prism.db")
    admin_token: str = "prism-admin-demo-token"
    upstream_timeout_s: float = 2.0
    stream_idle_timeout_s: float = 10.0
    cache_ttl_s: int = 24 * 3600
    cache_max_entries_per_key: int = 500
    max_body_bytes: int = 1_000_000
    config_path: str = str(DATA_DIR / "gateway_config.sample.json")
    pricing_path: str = str(DATA_DIR / "model_pricing.json")
    seed_path: str = str(DATA_DIR / "seed_keys.json")

    @classmethod
    def from_env(cls) -> "Settings":
        d = cls()
        return cls(
            host=_env("PRISM_HOST", d.host),
            port=int(_env("PRISM_PORT", str(d.port))),
            db_path=_env("PRISM_DB_PATH", d.db_path),
            admin_token=_env("PRISM_ADMIN_TOKEN", d.admin_token),
            upstream_timeout_s=float(_env("PRISM_UPSTREAM_TIMEOUT_S", str(d.upstream_timeout_s))),
            stream_idle_timeout_s=float(_env("PRISM_STREAM_IDLE_TIMEOUT_S", str(d.stream_idle_timeout_s))),
            cache_ttl_s=int(_env("PRISM_CACHE_TTL_S", str(d.cache_ttl_s))),
            cache_max_entries_per_key=int(_env("PRISM_CACHE_MAX_ENTRIES", str(d.cache_max_entries_per_key))),
            config_path=_env("PRISM_CONFIG_PATH", d.config_path),
            pricing_path=_env("PRISM_PRICING_PATH", d.pricing_path),
            seed_path=_env("PRISM_SEED_PATH", d.seed_path),
        )


@dataclass(frozen=True)
class Price:
    input_per_1m: Decimal
    output_per_1m: Decimal


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    api_key: str = field(repr=False)  # secret: never logged or returned
    models: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Alias:
    name: str
    primary: str
    fallbacks: Tuple[str, ...]

    @property
    def chain(self) -> Tuple[str, ...]:
        return (self.primary,) + self.fallbacks


@dataclass(frozen=True)
class AutoAlias:
    name: str
    tiers: Dict[str, str]  # difficulty ("simple"/"complex") -> alias name


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    initial_backoff_ms: int = 200
    backoff_multiplier: float = 2.0

    def backoff_s(self, attempt_index: int) -> float:
        return self.initial_backoff_ms * (self.backoff_multiplier ** attempt_index) / 1000.0


@dataclass(frozen=True)
class Degradation:
    error_rate_threshold: float = 0.5
    window_seconds: int = 60
    p95_latency_ms: int = 5000


@dataclass(frozen=True)
class Tenant:
    virtual_key: str
    team: str
    monthly_budget_usd: Decimal
    requests_per_minute: int
    tokens_per_minute: Optional[int]
    model_allowlist: Tuple[str, ...]
    cache_enabled: bool
    cache_threshold: float
    status: str = "active"
    created_at: str = ""


def _read_json(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_pricing(path: str) -> Dict[str, Price]:
    raw = _read_json(path)
    return {
        model: Price(Decimal(str(p["input_per_1m"])), Decimal(str(p["output_per_1m"])))
        for model, p in raw.items()
        if not model.startswith("_")
    }


def load_tenants(path: str) -> List[Tenant]:
    raw = _read_json(path)
    tenants = []
    for t in raw["tenants"]:
        cache = t.get("semantic_cache") or {}
        rate = t.get("rate_limit") or {}
        tenants.append(Tenant(
            virtual_key=t["virtual_key"],
            team=t["team"],
            monthly_budget_usd=Decimal(str(t["monthly_budget_usd"])),
            requests_per_minute=int(rate["requests_per_minute"]),
            tokens_per_minute=rate.get("tokens_per_minute"),
            model_allowlist=tuple(t["model_allowlist"]),
            cache_enabled=bool(cache.get("enabled", False)),
            cache_threshold=float(cache.get("similarity_threshold", 1.0)),
            status=t.get("status", "active"),
        ))
    return tenants


class GatewayConfig:
    """Provider registry, aliases, retry policy and price table."""

    def __init__(self, providers: Dict[str, Provider], aliases: Dict[str, Alias],
                 auto_aliases: Dict[str, AutoAlias], pricing: Dict[str, Price],
                 retry: RetryPolicy, degradation: Degradation):
        self.providers = providers
        self.aliases = aliases
        self.auto_aliases = auto_aliases
        self.pricing = pricing
        self.retry = retry
        self.degradation = degradation
        self._validate()

    @classmethod
    def load(cls, settings: Settings) -> "GatewayConfig":
        raw = _read_json(settings.config_path)
        providers = {}
        for p in raw["providers"]:
            # Allow secrets to come from the environment instead of the config file.
            env_key = os.environ.get(f"PRISM_PROVIDER_{p['name'].upper()}_API_KEY")
            providers[p["name"]] = Provider(
                name=p["name"],
                base_url=p["base_url"].rstrip("/"),
                api_key=env_key or p["api_key"],
                models=tuple(p.get("models", ())),
            )
        aliases, autos = {}, {}
        for name, route in raw["model_aliases"].items():
            if "route_by_difficulty" in route:
                autos[name] = AutoAlias(name, dict(route["route_by_difficulty"]))
            else:
                aliases[name] = Alias(name, route["primary"], tuple(route.get("fallbacks", [])))
        retry = RetryPolicy(**{k: v for k, v in raw.get("retry", {}).items() if not k.startswith("_")})
        degradation = Degradation(**{k: v for k, v in raw.get("degradation", {}).items() if not k.startswith("_")})
        return cls(providers, aliases, autos, load_pricing(settings.pricing_path), retry, degradation)

    def provider_for(self, model: str) -> Provider:
        for provider in self.providers.values():
            if model in provider.models:
                return provider
        # Convention from the pack: "<provider>-<size>", e.g. alpha-small -> alpha.
        prefix = model.rsplit("-", 1)[0]
        if prefix in self.providers:
            return self.providers[prefix]
        raise KeyError(f"No provider registered for model '{model}'")

    def is_known_model(self, model: str) -> bool:
        return model in self.pricing

    def _validate(self) -> None:
        for alias in self.aliases.values():
            for model in alias.chain:
                if model not in self.pricing:
                    raise ValueError(f"Alias '{alias.name}' references unpriced model '{model}'")
                self.provider_for(model)
        for auto in self.auto_aliases.values():
            for tier in ("simple", "complex"):
                if auto.tiers.get(tier) not in self.aliases:
                    raise ValueError(f"Auto alias '{auto.name}' tier '{tier}' must map to a known alias")
