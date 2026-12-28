"""Opt-in adapter. Import and configuration validation are offline operations."""
from .client import ModelFailure, bind
from .config import ConfigError, Profile, load

__all__ = ["ConfigError", "ModelFailure", "Profile", "bind", "load"]
