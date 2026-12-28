"""Bind only the reviewed R2.4 model transport to the opt-in Memory host.

Old chat models are not eligible for this reader: their transport and
configuration contract differ. No configuration value can select a Python
callable or an unreviewed endpoint.
"""

import os

from .demiurge_r24 import model_port


def prepare_r24_models(options, profile, *, allow_network=False, secrets=None,
                       test_models=None):
    """Return isolated Thinker settings and a single-client mapping.

    The host passes the explicit model-port profile and network switch.
    The trusted Python-only test seam accepts a local fixture client, never
    a model object from settings, HTTP, or user/model inputs.
    """
    error = model_port.ConfigError
    if type(options) is not dict or type(profile) is not dict:
        raise error("invalid R2.4 model settings")
    if type(allow_network) is not bool:
        raise error("invalid network permission")
    try:
        selected = model_port.Profile(**profile)
    except (TypeError, ValueError):
        raise error("invalid R2.4 model profile") from None
    if selected.enabled is not True:
        raise error("R2.4 model disabled")
    if ("fallback_model" in options
            or options.get("model", selected.alias) != selected.alias
            or type(options.get("request_timeout_seconds",
                                selected.request_timeout_seconds)) is not int
            or options.get("request_timeout_seconds",
                           selected.request_timeout_seconds) != selected.request_timeout_seconds):
        raise error("R2.4 requires one matching model and timeout")

    # build_reader has no factory parameter. Permit the legacy per-thinker
    # config only as a redundant declaration of the reviewed profile and
    # remove it so the vendor inference layer copies the pre-bound client.
    overrides = options.get("models", {})
    expected = {"base_url": "https://api.deepseek.com/v1",
                "model": selected.model, "api_key_env": selected.key_env}
    if type(overrides) is not dict:
        raise error("invalid R2.4 model override")
    if overrides:
        actual = overrides.get(selected.alias)
        if (set(overrides) != {selected.alias} or type(actual) is not dict
                or set(actual) != set(expected)
                or actual.get("base_url") not in
                (expected["base_url"], expected["base_url"] + "/")
                or actual.get("model") != expected["model"]
                or actual.get("api_key_env") != expected["api_key_env"]):
            raise error("R2.4 model override does not match reviewed profile")
    settings = dict(options)
    settings.pop("models", None)
    if test_models is not None:
        if (allow_network or secrets is not None or type(test_models) is not dict
                or set(test_models) != {selected.alias}):
            raise error("invalid local model substitution")
        client = test_models[selected.alias]
        if (getattr(client, "local", False) is not True
                or getattr(client, "model", None) != selected.model
                or not callable(getattr(client, "complete", None))):
            raise error("invalid local model substitution")
        bound_settings = {"model": selected.alias,
                          "request_timeout_seconds": selected.request_timeout_seconds}
        bound_models = {selected.alias: client}
    else:
        if allow_network is not True:
            raise error("R2.4 network model disabled")
        bound_settings, bound_models = model_port.bind(
            selected, os.environ if secrets is None else secrets, allow_network=True
        )
    settings.update(bound_settings)
    return settings, bound_models
