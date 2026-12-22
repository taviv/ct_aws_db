"""
One identity per drug, whatever a trial calls it: company code, generic (INN) name or brand.

Names resolve to FDA substance records (UNII); salts and esters roll up to their active moiety, so
"dabigatran etexilate mesylate", "BIBR 1048" and "Pradaxa" all meet at the same key. Regulator products
carry the same keys, so a trial is compared with approvals by ingredient and never by spelling.
"""

import io
import json
import re
import zipfile

from ct_pipeline import registries as reg

NAME_TYPES = ("of", "cn", "cd", "bn")  # official, common, company code, brand; systematic names are dropped
REFERENCE_CODES = ("INN", "RXCUI", "ChEMBL", "WHO-ATC")
MIN_WORD = 6
INACTIVE = {"Discontinued", "Withdrawn", "Expired", "Lapsed", "Revoked", "Suspended", "Not renewed"}
MATCHES = ("own product", "same drug", "one component")
_NOT_NAMES = {"placebo", "vaccine", "control", "active", "combination", "solution", "regimen", "standard", "balance"}


def key(name: str | None) -> str:
    """Letters and digits only, without the [INN]-style source tag: 'CTX-001' and 'CTX001 [USAN]' agree."""
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"\[[^\]]*\]\s*$", "", (name or "").lower()))


def read_substances(archive: bytes) -> list[dict]:
    """Names and active moiety of each substance in the openFDA export, read record by record (2.6 GB of JSON)."""
    out, lines = [], None
    with zipfile.ZipFile(io.BytesIO(archive)) as z, z.open(z.namelist()[0]) as f:
        for line in io.TextIOWrapper(f, "utf-8"):
            if lines is None:
                lines = [] if line.startswith('  "results"') else None
            elif line.startswith("    }"):
                r = json.loads("".join(lines) + "}")
                lines = []
                if r.get("unii"):
                    out.append(_substance(r))
            elif line.startswith("  ]"):
                break
            else:
                lines.append(line)
    return out


def _substance(r: dict) -> dict:
    names = [n for n in r.get("names", []) if n.get("type") in NAME_TYPES]
    shown = [n["name"] for n in r.get("names", []) if n.get("display_name")]
    moieties = [
        x.get("related_substance", {}).get("unii") for x in r.get("relationships", []) if x["type"] == "ACTIVE MOIETY"
    ]
    return {
        "unii": r["unii"],
        "name": (shown or [n["name"] for n in names] or [r["unii"]])[0],
        "names": [[n["name"], n["type"]] for n in names],
        "moiety": next((m for m in moieties if m), r["unii"]),
        "known": any(c.get("code_system") in REFERENCE_CODES for c in r.get("codes", [])),
    }


class DrugNames:
    def __init__(self, substances: list[dict], products: list[dict]):
        self.by_unii = {s["unii"]: s for s in substances}
        self._names, self._brands = {}, {}
        for s in substances:
            for name, kind in s["names"]:
                self._names.setdefault(key(name), {})[s["unii"]] = kind
        for p in products:
            p["substances"] = self._ingredients(p["ingredient_names"])
            if p["substances"]:
                self._brands.setdefault(key(p["name"]), p["substances"])
        for p in products:
            p["substances"] = p["substances"] or self._brands.get(key(p["name"]), ())
            p["moieties"] = self.moieties(p["substances"])

    def moieties(self, uniis) -> frozenset:
        return frozenset(map(self._moiety, uniis))

    def _moiety(self, unii: str) -> str:
        """End of the chain: a salt points at the drug, which may itself point at the form active in the body."""
        chain = [unii]
        while (up := self.by_unii.get(chain[-1], {}).get("moiety")) and up not in chain:
            chain.append(up)
        return chain[-1] if up in (None, chain[-1]) else min(chain[chain.index(up) :])

    def _named_brand(self, product: dict, trial_names: set[str]) -> bool:
        """Whether the trial spells out this brand; a product sold under its generic name has none."""
        brand = key(product["name"])
        generic = {key(n) for u in product["substances"] for n, kind in self.by_unii[u]["names"] if kind != "bn"}
        return len(brand) >= 5 and brand not in generic and any(brand in t for t in trial_names)

    def _ingredients(self, names: list[str]) -> tuple:
        found = [self._substance_named(n) for n in names]
        return tuple(u for u, _ in found) if found and all(found) else ()

    def _substance_named(self, name: str) -> tuple[str, str] | None:
        """(UNII, how) for one drug's generic name or company code; None when unknown or ambiguous."""
        for text in dict.fromkeys((name, reg.normalize_drug(name))):
            hits = self._names.get(key(text), {}) if len(key(text)) >= 3 else {}
            if len(self.moieties(hits)) > 1:
                hits = {u: k for u, k in hits.items() if self.by_unii[u]["known"]}
            if len(self.moieties(hits)) > 1:
                hits = {u: k for u, k in hits.items() if k == "of"}
            if len(self.moieties(hits)) == 1:
                u = min(hits, key=lambda u: (hits[u] != "of", not self.by_unii[u]["known"], u))
                return u, {"cd": "company code", "bn": "brand"}.get(hits[u], "generic name")
        return None

    def _lookup(self, name: str) -> tuple[tuple, str] | None:
        hit = self._substance_named(name)
        if hit:
            return (hit[0],), hit[1]
        for text in (name, reg.normalize_drug(name)):
            if len(key(text)) >= reg.MIN_NAME and key(text) in self._brands:
                return self._brands[key(text)], "brand"
        return None

    def _parts(self, name: str) -> tuple[tuple, str] | None:
        """Every part of a listed combination, or nothing: half a combination is a different drug."""
        parts = [p for p in reg.split_combination(name) if reg.normalize_drug(p)]
        found = [self._lookup(p) for p in parts]
        if len(parts) < 2 or not all(found):
            return None
        return tuple(dict.fromkeys(u for f in found for u in f[0])), "parts of a combination"

    def _words(self, name: str) -> tuple[tuple, str] | None:
        """Known drug names inside a longer phrase such as an arm label, longest first."""
        words, found, i = reg.normalize_drug(name).split(), [], 0
        while i < len(words):
            for n in range(min(4, len(words) - i), 0, -1):
                text = " ".join(words[i : i + n])
                hit = self._lookup(text) if len(key(text)) >= MIN_WORD and text not in _NOT_NAMES else None
                if hit and all(self.by_unii[u]["known"] for u in hit[0]):
                    found += hit[0]
                    i += n - 1
                    break
            i += 1
        return (tuple(dict.fromkeys(found)), "words in the name") if found else None

    def resolve(self, intervention: dict) -> tuple[tuple, str]:
        """(UNIIs, how they were found) for an intervention; ((), 'not found') when nothing is known."""
        name = intervention.get("name") or ""
        inside = re.findall(r"[(\[]([^)\]]*)[)\]]", name)
        others = [o for o in intervention.get("otherNames") or [] if not reg.is_control(o)]
        for step, texts in (
            (self._lookup, [name]),
            (self._parts, [name, *inside]),
            (self._lookup, inside + others),
            (self._parts, others),
            (self._words, [name, *others]),
        ):
            for text in texts:
                if text and (hit := step(text)):
                    return hit
        return (), "not found"

    def company_codes(self, uniis) -> list[str]:
        """Development codes, one spelling each ('CTX001', not also 'CTX-001')."""
        codes = {}
        for u in uniis:
            for name, kind in self.by_unii[u]["names"]:
                if kind == "cd" and len(name) <= 20:
                    codes.setdefault(key(name), name)
        return list(codes.values())

    def matches(self, uniis, products: list[dict], sponsor: str | None, trial_names: set[str]) -> list[tuple]:
        """(product, match) for products with exactly the trial's drugs; failing that, those covering one
        component. 'own product' needs the same drugs and the trial's brand or sponsor. Products still on the
        market come first, then the earliest approval."""
        wanted = self.moieties(uniis)
        found = [(p, "same drug") for p in products if p["moieties"] and p["moieties"] == wanted]
        found = found or [(p, "one component") for p in products if p["moieties"] and p["moieties"] < wanted]
        ranked = []
        for p, match in found:
            own = self._named_brand(p, trial_names) or reg.same_company(p["holder"], sponsor)
            match = "own product" if own and match == "same drug" else match
            ranked.append(((MATCHES.index(match), not own, p.get("status") in INACTIVE, p["approved"]), p, match))
        return [(p, match) for _, p, match in sorted(ranked, key=lambda x: x[0])]
