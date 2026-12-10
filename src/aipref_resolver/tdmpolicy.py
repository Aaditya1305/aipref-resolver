"""TDM Policy documents (W3C TDMRep CG Final Report 2024-05-10, Section 7).

A TDM Policy is an ODRL 2.2 ``Offer`` that tells a TDM Actor how to contact
the rightsholder and on which terms a TDM licence may be acquired. It does
*not* lift a reservation by itself: with ``tdm-reservation: 1`` the rights
stay reserved until a licence is obtained. This module therefore parses and
validates a policy and summarises it; :func:`aipref_resolver.resolve` shows
the summary next to the TDMRep signal without changing the decision.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

__all__ = ["TdmPermission", "TdmPolicy", "parse_tdm_policy", "TDM_PROFILE"]

TDM_PROFILE = "http://www.w3.org/ns/tdmrep"
_CONTEXTS = ("http://www.w3.org/ns/odrl.jsonld", "http://www.w3.org/ns/tdmrep.jsonld")
_ODRL = "http://www.w3.org/ns/odrl/2/"
_TDM = "http://www.w3.org/ns/tdmrep#"
#: Section 7.1.4: the vCard properties an assigner may use.
_VCARD_KEYS = ("fn", "nickname", "hasEmail", "hasTelephone", "hasURL", "hasAddress")


def _term(value: object) -> str | None:
    """Return a compact term (``tdm:mine``, ``obtainConsent``) for a string or ``{"@id": ...}``."""
    if isinstance(value, dict):
        value = value.get("@id", value.get("id", value.get("rdf:value")))
        if isinstance(value, dict):
            value = value.get("@id", value.get("id"))
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip()
    if v.startswith(_TDM):
        return "tdm:" + v[len(_TDM) :]
    if v.startswith(_ODRL):
        return v[len(_ODRL) :]
    if v.startswith("odrl:"):
        return v[5:]
    return v


def _get(obj: dict[str, object], key: str) -> object:
    """Read an ODRL property by plain name, ``odrl:`` compact IRI or full IRI (all valid JSON-LD)."""
    for k in (key, f"odrl:{key}", _ODRL + key):
        if k in obj:
            return obj[k]
    return None


def _as_list(value: object) -> list[object]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _one(value: object, what: str, w: list[str]) -> object:
    """Unwrap a JSON-LD array value: ``["x"]`` means ``"x"``; of several values the first is used."""
    if not isinstance(value, list):
        return value
    if len(value) > 1:
        w.append(f"{what} is an array of {len(value)} values; only the first is used")
    return value[0] if value else None


@dataclass
class TdmPermission:
    """One ``permission`` entry of a TDM Policy."""

    action: str | None
    target: str | None = None
    #: Duty actions, e.g. ``obtainConsent`` (Section 7.1.5.2) or ``compensate`` (7.1.5.3).
    duties: list[str] = field(default_factory=list)
    #: Right operands of ``purpose eq ...`` constraints (Section 7.1.5.4), e.g. ``tdm:research``.
    purposes: list[str] = field(default_factory=list)
    #: Every constraint as ``"leftOperand operator rightOperand"``, including ones outside the profile.
    constraints: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "target": self.target,
            "duties": self.duties,
            "purposes": self.purposes,
            "constraints": self.constraints,
        }

    def summary(self) -> str:
        text = self.action or "?"
        if self.constraints:
            text += " if " + " and ".join(self.constraints)
        if self.target:
            text += f" on {self.target}"
        text += " with duty " + ", ".join(self.duties) if self.duties else " without duties"
        return text


@dataclass
class TdmPolicy:
    """A parsed TDM Policy. ``error`` is set if the document could not be used at all."""

    uid: str | None = None
    assigner: dict[str, object] = field(default_factory=dict)
    permissions: list[TdmPermission] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def contact(self) -> list[str]:
        """Contact points of the rightsholder: name, e-mail, telephone, licensing URL."""
        out = []
        for key in ("fn", "nickname", "hasEmail", "hasTelephone", "hasURL"):
            v = self.assigner.get(key)
            if isinstance(v, str) and v:
                out.append(v)
        return out

    def summary(self) -> str:
        if self.error:
            return f"invalid policy ({self.error})"
        perms = "; ".join(p.summary() for p in self.permissions) or "no permission"
        who = ", ".join(self.contact)
        return f"offer {perms}" + (f"; contact {who}" if who else "")

    def to_dict(self) -> dict[str, object]:
        return {
            "uid": self.uid,
            "assigner": self.assigner,
            "permissions": [p.to_dict() for p in self.permissions],
            "summary": self.summary(),
            "warnings": list(self.warnings),
            "error": self.error,
        }


def _assigner(value: object, w: list[str]) -> dict[str, object]:
    if isinstance(value, str):
        return {"uid": value}
    if not isinstance(value, dict):
        w.append("assigner is not an object")
        return {}
    out: dict[str, object] = {}
    uid = _get(value, "uid")
    if isinstance(uid, str):
        out["uid"] = uid
    for key in _VCARD_KEYS:
        v = value.get(f"vcard:{key}", value.get(key))
        if v is None:
            continue
        if key == "hasAddress":
            if isinstance(v, dict):
                out[key] = {k.removeprefix("vcard:"): s for k, s in v.items() if isinstance(s, str)}
            continue
        if isinstance(v, dict):  # {"@id": "mailto:..."} is valid JSON-LD for a URI
            v = v.get("@id", v.get("id"))
        if not isinstance(v, str):
            w.append(f"assigner vcard:{key} is not a string")
            continue
        if key == "hasEmail" and not v.startswith("mailto:"):
            w.append("assigner vcard:hasEmail should be a mailto: URI (Section 7.1.4)")
        if key == "hasTelephone" and not v.startswith("tel:"):
            w.append("assigner vcard:hasTelephone should be a tel: URI (Section 7.1.4)")
        out[key] = v
    return out


def _permission(i: int, entry: object, w: list[str]) -> TdmPermission | None:
    if not isinstance(entry, dict):
        w.append(f"permission #{i}: not an object, ignored")
        return None
    actions = [_term(a) for a in _as_list(_get(entry, "action"))]
    action = actions[0] if actions else None
    if action is None:
        w.append(f"permission #{i}: missing action (must be tdm:mine)")
    elif action != "tdm:mine":
        w.append(f"permission #{i}: action {action!r} is not tdm:mine (Section 7.1.5.1.1)")
    target = _one(_get(entry, "target"), f"permission #{i}: target", w)
    if target is not None and not isinstance(target, str):
        target = _term(target)
    perm = TdmPermission(action, target if isinstance(target, str) else None)
    for d in _as_list(_get(entry, "duty")):
        term = (
            _term(_one(_get(d, "action"), f"permission #{i}: duty action", w))
            if isinstance(d, dict)
            else None
        )
        if term is None:
            w.append(f"permission #{i}: duty without action, ignored")
            continue
        if term not in ("obtainConsent", "compensate"):
            w.append(f"permission #{i}: duty {term!r} is not defined by the TDMRep profile")
        perm.duties.append(term)
    for c in _as_list(_get(entry, "constraint")):
        if not isinstance(c, dict):
            w.append(f"permission #{i}: constraint is not an object, ignored")
            continue
        left, op, right = (
            _term(_one(_get(c, k), f"permission #{i}: constraint {k}", w))
            for k in ("leftOperand", "operator", "rightOperand")
        )
        perm.constraints.append(f"{left} {op} {right}")
        if left != "purpose" or op != "eq" or right not in ("tdm:research", "tdm:non-research"):
            w.append(
                f"permission #{i}: constraint {left} {op} {right} is outside the TDMRep profile "
                "(purpose eq tdm:research|tdm:non-research)"
            )
        if left == "purpose" and op == "eq" and right:
            perm.purposes.append(right)
    return perm


def parse_tdm_policy(content: str | bytes) -> TdmPolicy:
    """Parse and validate a TDM Policy (JSON-LD). Never raises."""
    out = TdmPolicy()
    w = out.warnings
    try:
        text = content.decode("utf-8-sig") if isinstance(content, bytes) else content.lstrip("﻿")
        data = json.loads(text)
    except (ValueError, UnicodeDecodeError) as exc:
        out.error = f"invalid JSON: {exc}"
        return out
    except RecursionError:  # deeply nested arrays/objects: the json decoder recurses
        out.error = "invalid JSON: nested too deeply"
        return out
    if not isinstance(data, dict):
        out.error = "top-level value is not an object"
        return out
    ctx = data.get("@context")
    if not (isinstance(ctx, list) and set(_CONTEXTS) <= {c for c in ctx if isinstance(c, str)}):
        w.append(f"@context must be an array of {_CONTEXTS[0]} and {_CONTEXTS[1]} (Section 7.1.1)")
    uid = _get(data, "uid")
    if uid is None:
        uid = data.get("@id")
    if isinstance(uid, str) and uid:
        out.uid = uid
    else:
        w.append("missing policy identifier 'uid' (Section 7.1.1)")
    if _term(data.get("@type", data.get("type"))) != "Offer":
        w.append("@type must be Offer (Section 7.1.2)")
    profile = _get(data, "profile")
    if isinstance(profile, dict):  # {"@id": IRI} is valid JSON-LD for an IRI
        profile = profile.get("@id", profile.get("id"))
    if profile != TDM_PROFILE:
        w.append(f"profile must be {TDM_PROFILE} (Section 7.1.3)")
    assigner = _get(data, "assigner")
    if assigner is not None:
        out.assigner = _assigner(assigner, w)
    else:
        w.append("missing assigner (Section 7.1.4)")
    perms = _get(data, "permission")
    if perms is None:
        w.append("missing permission array (Section 7.1.5)")
    elif not isinstance(perms, list):
        w.append("permission should be an array; a single object was accepted")
    for i, entry in enumerate(_as_list(perms), start=1):
        perm = _permission(i, entry, w)
        if perm is not None:
            out.permissions.append(perm)
    for key in ("obligation", "prohibition"):
        if _get(data, key) is not None:
            w.append(f"a TDM Policy should not contain '{key}' (Section 7.1.5); ignored")
    # Section 7.1.5.2 says the duty is added "to the Policy" while its examples put it
    # inside the permission: accept both; a policy-level duty applies to every permission.
    for d in _as_list(_get(data, "duty")):
        term = _term(_one(_get(d, "action"), "policy-level duty action", w)) if isinstance(d, dict) else None
        if term is None:
            w.append("policy-level duty without action, ignored")
            continue
        for perm in out.permissions:
            if term not in perm.duties:
                perm.duties.append(term)
    return out
