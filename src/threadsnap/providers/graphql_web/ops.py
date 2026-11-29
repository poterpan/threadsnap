"""Persisted-query catalogue of the threads.com web app (doc_id + relay-provider deps per query).

The web app never sends query text, only a ``doc_id``. Both the id and the list of
``__relay_internal__pv__<X>relayprovider`` variables a query requires live in the JS bundles
that a threads.com page loads::

    __d("<Name>_threadsRelayOperation",[],(function(a,b,c,d,e,f){e.exports="<doc_id>"}),null);
    __d("<Name>.threads.graphql",["<X>.relayprovider", ...],(function ...

doc_ids rotate every few weeks, so we never hard-code them: the provider harvests them from the
bundles the page it opened actually loaded, caches the result, and re-harvests when the server
answers ``execution error`` (the symptom of a stale id or a missing provider variable).
Mechanism first documented by omkarcloud/threads-scraper (MIT), ``threads/queries.py``.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from threadsnap.core.models import utcnow_iso
from threadsnap.storage.fs import atomic_write_text

OP_RE = re.compile(r'__d\("(\w+)_threadsRelayOperation",\[\],\(function\([^)]*\)\{[^}]*?exports="(\d+)"')
GQL_RE = re.compile(r'__d\("(\w+)\.threads\.graphql",\[([^\]]*)\]')
PROVIDER_RE = re.compile(r'"(\w+)\.relayprovider"')

# Relay providers a logged-out browser sends as true. Anything not listed is sent as false:
# a missing provider variable makes the server fail with "execution error", extra ones are
# ignored, and unknown flags are feature gates that are off for logged-out visitors.
PROVIDERS_TRUE = frozenset({
    "BarcelonaIsLoggedOut",
    "BarcelonaHasCommunities",
    "BarcelonaHasCommunitiesOrLoggedOut",
    "BarcelonaHasCommunityEmojiUpdateCard",
    "BarcelonaHasDearAlgoConsumption",
    "BarcelonaHasGameScoreShare",
    "BarcelonaHasMusic",
    "BarcelonaHasPodcastTranscriptConsumption",
    "BarcelonaHasPodcastV2Consumption",
    "BarcelonaHasPublicViewCountCard",
    "BarcelonaHasViewerReplied",
    "BarcelonaOptionalCookiesEnabled",
    "BarcelonaShouldFulfillLightboxQuery",
})


@dataclass
class Operation:
    name: str
    doc_id: str
    providers: list[str] = field(default_factory=list)


def harvest(js: str) -> dict[str, dict[str, Any]]:
    """Partial entries found in one bundle: {name: {"doc_id"?, "providers"?}}."""
    found: dict[str, dict[str, Any]] = {}
    for name, doc_id in OP_RE.findall(js):
        found.setdefault(name, {})["doc_id"] = doc_id
    for name, deps in GQL_RE.findall(js):
        found.setdefault(name, {})["providers"] = PROVIDER_RE.findall(deps)
    return found


class OpsCatalog:
    """{query name -> Operation}, persisted as JSON so CI runs reuse the last good harvest."""

    def __init__(self, ops: dict[str, Operation] | None = None, harvested_at: str | None = None):
        self.ops = ops or {}
        self.harvested_at = harvested_at
        self._pending: dict[str, dict[str, Any]] = {}

    def __contains__(self, name: str) -> bool:
        return name in self.ops

    def get(self, name: str) -> Operation | None:
        return self.ops.get(name)

    def absorb(self, partial: dict[str, dict[str, Any]]) -> None:
        """Merge harvested entries. An op is usable only when both doc_id and providers are known,
        but both halves can come from different bundles, so keep partials until they meet."""
        pending = self._pending
        for name, entry in partial.items():
            merged = {**pending.get(name, {}), **entry}
            if "doc_id" in merged and "providers" in merged:
                self.ops[name] = Operation(name, merged["doc_id"], list(merged["providers"]))
                pending.pop(name, None)
            else:
                pending[name] = merged
        self.harvested_at = utcnow_iso()

    def variables(self, name: str, **variables: Any) -> dict[str, Any]:
        op = self.ops[name]
        out = dict(variables)
        for p in op.providers:
            out[f"__relay_internal__pv__{p}relayprovider"] = p in PROVIDERS_TRUE
        return out

    # ---- persistence ---------------------------------------------------------
    def to_json(self) -> dict[str, Any]:
        return {"harvested_at": self.harvested_at,
                "ops": {n: {"doc_id": o.doc_id, "providers": o.providers} for n, o in sorted(self.ops.items())}}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "OpsCatalog":
        ops = {n: Operation(n, str(v["doc_id"]), list(v.get("providers") or [])) for n, v in (data.get("ops") or {}).items()}
        return cls(ops, data.get("harvested_at"))

    @classmethod
    def load(cls, path: str | Path | None) -> "OpsCatalog":
        if path and Path(path).exists():
            try:
                return cls.from_json(json.loads(Path(path).read_text()))
            except (ValueError, KeyError, TypeError):
                pass  # corrupt cache: start empty, the next harvest rewrites it
        return cls()

    def save(self, path: str | Path | None, only: set[str] | None = None) -> None:
        """Persist (optionally only the ops this project uses, to keep the file small)."""
        if not path:
            return
        data = self.to_json()
        if only is not None:
            data["ops"] = {n: v for n, v in data["ops"].items() if n in only}
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(Path(path), json.dumps(data, ensure_ascii=False, indent=1) + "\n")
