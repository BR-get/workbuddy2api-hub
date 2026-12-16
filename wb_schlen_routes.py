# -*- coding: utf-8 -*-
"""wb_schlen_routes.py — trusted source-instance route table for plugin mode."""

import hashlib
import hmac
import json
import os

HEADER_INSTANCE = "X-Schlen-Instance"
HEADER_SIG = "X-Schlen-Route-Sig"
DEFAULT_PROFILE = "default"


class RouteDecision(object):
    def __init__(self, instance_id, profile, realm=None, allowed_models=None,
                 allow_user_prompt_hook=False, trusted=False, reason="", rule=None):
        self.instance_id = instance_id
        self.profile = profile
        self.realm = realm
        self.allowed_models = list(allowed_models or [])
        self.allow_user_prompt_hook = bool(allow_user_prompt_hook)
        self.trusted = bool(trusted)
        self.reason = reason
        self.rule = rule or {}

    def model_allowed(self, model):
        if not self.allowed_models:
            return True
        return str(model or "") in self.allowed_models

    def as_dict(self):
        return {
            "instanceId": self.instance_id,
            "profile": self.profile,
            "realm": self.realm,
            "allowedModels": self.allowed_models,
            "allowUserPromptHook": self.allow_user_prompt_hook,
            "trusted": self.trusted,
            "reason": self.reason,
        }


def sign_instance(instance_id, secret):
    return hmac.new(str(secret).encode("utf-8"), str(instance_id).encode("utf-8"),
                    hashlib.sha256).hexdigest()


class RouteTable(object):
    def __init__(self, data=None, base_dir=None):
        self.data = data if isinstance(data, dict) else {}
        self.base_dir = base_dir

    @classmethod
    def load(cls, path=None):
        if path is None:
            path = os.environ.get("SCHLEN_ROUTE_TABLE") or "schlen-routes.json"
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            return cls(data, base_dir=os.path.dirname(os.path.abspath(path)))
        except Exception:
            return cls({})

    def _default(self, reason="no_route"):
        routes = self.data.get("routes") if isinstance(self.data.get("routes"), dict) else {}
        raw = routes.get(DEFAULT_PROFILE) or {}
        profile = str(raw.get("promptHookProfile") or DEFAULT_PROFILE)
        realm = raw.get("realm")
        models = raw.get("allowedModels") if isinstance(raw.get("allowedModels"), list) else []
        return RouteDecision(
            instance_id=DEFAULT_PROFILE,
            profile=profile,
            realm=str(realm).strip().lower() if realm else None,
            allowed_models=[str(m) for m in models],
            allow_user_prompt_hook=bool(raw.get("allowUserPromptHook", False)),
            trusted=False,
            reason=reason,
            rule=raw,
        )

    def resolve(self, headers):
        lower = {}
        for key, value in (headers or {}).items():
            if value is not None:
                lower[str(key).lower()] = str(value)
        raw_id = (lower.get(HEADER_INSTANCE.lower())
                  or lower.get("x-source-instance")
                  or lower.get("x-wb-instance")
                  or "").strip()
        routes = self.data.get("routes") if isinstance(self.data.get("routes"), dict) else {}
        if not routes:
            return self._default("no_route_config")
        secret = str(self.data.get("routeSecret") or os.environ.get("SCHLEN_ROUTE_SECRET") or "")
        require_sig = bool(self.data.get("requireSignature", bool(secret)))
        if not raw_id:
            return self._default("missing_source_instance")
        if secret:
            supplied = lower.get(HEADER_SIG.lower(), "")
            expected = sign_instance(raw_id, secret)
            if not supplied or not hmac.compare_digest(expected, supplied):
                return self._default("invalid_route_signature")
        elif require_sig:
            return self._default("route_secret_not_configured")
        raw = routes.get(raw_id)
        if not isinstance(raw, dict):
            return self._default("unknown_instance")
        profile = str(raw.get("promptHookProfile") or raw_id)
        realm = raw.get("realm")
        models = raw.get("allowedModels") if isinstance(raw.get("allowedModels"), list) else []
        return RouteDecision(
            instance_id=raw_id,
            profile=profile,
            realm=str(realm).strip().lower() if realm else None,
            allowed_models=[str(m) for m in models],
            allow_user_prompt_hook=bool(raw.get("allowUserPromptHook", False)),
            trusted=True,
            reason="matched",
            rule=raw,
        )
