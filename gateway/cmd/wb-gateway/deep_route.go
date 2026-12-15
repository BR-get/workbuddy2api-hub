package main

// Model-name based exit routing for the deep engine.
//
// PATCHED-BY-OPS (2026-12-15). Ported from the 2.2.7 Python gateway
// (`wb_proxy.local_auto_route`), in production since 2026-11-27.
//
// Why: with a global default of `codearts`, a request for a free WorkBuddy
// model (`hy4flash-free`) would be sent to CodeArts, which does not serve it
// and, worse, spends credits when it does. Conversely a CodeArts-only model
// (`deepseek-v4.1-flash-1017`) sent to `cn` fails with a 502 "no permission".
//
// Precedence (highest first, identical to the Python original):
//  1. API key bound to a realm   (key.Realm, applied in dispatch.acquire)
//  2. explicit X-Realm header / ?realm= query
//  3. this function: model name decides
//  4. policy default realm
//
// Rule 3 only fills in a realm, it never overrides 1 or 2.

import "workbuddy2api-hub/wb-gateway/internal/dispatch"

// autoRouteRealm returns the realm implied by a model name, or "" when the
// name does not disambiguate.
//
// The two inputs are the policy's account list (carrying Realm and Models) and
// the per-account route catalogue. An account's own `Models` list is the
// authoritative answer to "can this realm serve the model"; `routeModels`
// widens that for chat routes where the catalogue is per-route.
func autoRouteRealm(model string, accounts []dispatch.Account, routeModels map[string]map[string][]string, defaultRealm string) string {
	name := routeLower(model)
	if name == "" {
		return ""
	}
	if isCNOnlyModel(name) {
		return "cn"
	}
	cn, codearts := realmsServing(name, accounts, routeModels)
	switch {
	case codearts && !cn:
		return "codearts"
	case cn && !codearts:
		return "cn"
	default:
		// Both sides serve it (or neither does): follow the panel default.
		return defaultRealm
	}
}

// isCNOnlyModel reports the free WorkBuddy models. These are hardcoded because
// they are the entire point of the rule: they cost 0 credits on cn and are
// absent (or billed) elsewhere.
func isCNOnlyModel(name string) bool {
	switch name {
	case "hy4flash-free", "hy4free", "hy3", "hy4-preview-f":
		return true
	}
	return false
}

// realmsServing reports whether the pool can serve the model from cn and/or
// codearts.
//
// An account with an empty Models list is treated as "unknown", not "serves
// everything": a cold process has no catalogue yet, and routing on a wrong
// guess would send a free model to a paid exit. `routeModels` supplies the
// per-route chat catalogue when the account-level list is absent.
func realmsServing(model string, accounts []dispatch.Account, routeModels map[string]map[string][]string) (cn, codearts bool) {
	for _, a := range accounts {
		if !a.Enabled {
			continue
		}
		served := containsFold(a.Models, model)
		if !served {
			if byRoute, ok := routeModels[a.UID]; ok {
				for _, models := range byRoute {
					if containsFold(models, model) {
						served = true
						break
					}
				}
			}
		}
		if !served {
			continue
		}
		switch a.Realm {
		case "cn":
			cn = true
		case "codearts":
			codearts = true
		}
	}
	return cn, codearts
}

func containsFold(list []string, want string) bool {
	for _, item := range list {
		if routeLower(item) == want {
			return true
		}
	}
	return false
}

// routeLower normalises a model name for table lookups.
// Self-contained so this module does not depend on deep_guard.go.
func routeLower(s string) string {
	out := make([]rune, 0, len(s))
	start := true
	for _, r := range s {
		if start && (r == ' ' || r == '\t' || r == '\n' || r == '\r') {
			continue
		}
		start = false
		if r >= 'A' && r <= 'Z' {
			r += 'a' - 'A'
		}
		out = append(out, r)
	}
	for len(out) > 0 {
		last := out[len(out)-1]
		if last != ' ' && last != '\t' && last != '\n' && last != '\r' {
			break
		}
		out = out[:len(out)-1]
	}
	return string(out)
}
