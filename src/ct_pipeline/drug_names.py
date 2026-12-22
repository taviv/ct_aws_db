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
from ct_pipeline import treatments

NAME_TYPES = ("of", "cn", "cd", "bn")  # official, common, company code, brand; systematic names are dropped
REFERENCE_CODES = ("INN", "RXCUI", "ChEMBL", "WHO-ATC")
MIN_WORD = 6
INACTIVE = {"Discontinued", "Withdrawn", "Expired", "Lapsed", "Revoked", "Suspended", "Not renewed"}
MATCHES = ("own product", "same drug", "same drug, other form", "one component")
ALIAS = "alias"
CELL_LINES = {"chocell", "chocells", "verocell", "verocells"}  # what a product is grown in, not a drug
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
    comments = [c.get("comments") or "" for c in r.get("codes", [])]
    classes = [re.sub(r"\s*\[EPC\]", "", c.split("|")[-1]) for c in comments if c.endswith("[EPC]")]
    targets = [
        f"{x['related_substance']['name'].lower()} {x['type'].split('->')[1].lower()}"
        for x in r.get("relationships", [])
        if x["type"] in ("TARGET->INHIBITOR", "TARGET->AGONIST") and (x.get("related_substance") or {}).get("name")
    ]
    return {
        "unii": r["unii"],
        "name": (shown or [n["name"] for n in names] or [r["unii"]])[0],
        "names": [[n["name"], n["type"]] for n in names],
        "moiety": next((m for m in moieties if m), r["unii"]),
        "known": any(c.get("code_system") in REFERENCE_CODES for c in r.get("codes", [])),
        "class": r.get("substance_class"),
        "protein_type": (r.get("protein") or {}).get("protein_type"),
        "fda_class": classes[0] if classes else "",
        "targets": sorted(set(targets), key=lambda t: not t.endswith("inhibitor")),
    }


class DrugNames:
    def __init__(self, substances: list[dict], products: list[dict], thesaurus: list[dict] = ()):
        self.by_unii = {s["unii"]: s for s in substances}
        self._names, self._brands, self._concepts = {}, {}, {}
        for s in substances:
            for name, kind in s["names"]:
                if key(name) not in CELL_LINES:
                    self._names.setdefault(key(name), {})[s["unii"]] = kind
        self._vaccines = {}  # the antigens in a vaccine's regulatory record -> the vaccine's own entry
        self._add_thesaurus(thesaurus)
        for p in products:
            p["substances"] = self._ingredients(p["ingredient_names"])
            if p["substances"]:
                self._brands.setdefault(key(p["name"]), p["substances"])
        for p in products:
            p["substances"] = p["substances"] or self._brands.get(key(p["name"]), ()) or self._ingredients([p["name"]])
            brand = key((p["name"] or "").split("(")[0])
            vaccine = next((u for u in self._names.get(brand, ()) if u.startswith("NCIt ")), None)
            if vaccine and p["substances"]:
                self._vaccines[frozenset(map(self._moiety, p["substances"]))] = vaccine
            elif vaccine:
                p["substances"] = (vaccine,)
        for p in products:
            p["moieties"] = self.moieties(p["substances"])

    def _add_thesaurus(self, concepts: list[dict]) -> None:
        """Codes and names the FDA list lacks ('ABP 798' for rituximab), and vaccines, which it has no single
        substance for. A name shared by two concepts is left out."""
        owners = {}
        for c in concepts:
            for k in {key(n) for n in c["names"]}:
                owners.setdefault(k, []).append(c)
        for c in concepts:
            mine = [n for n in c["names"] if len(key(n)) >= 5 and len(owners[key(n)]) == 1]
            hit = self._substance_named(c["names"][0])
            if hit:
                unii = hit[0]
            elif mine and "Vaccine" in c["above"] and not any(key(n) in self._names for n in mine):
                unii = f"NCIt {c['code']}"
                self.by_unii[unii] = {"unii": unii, "name": c["names"][0], "names": [], "moiety": unii, "known": True}
            else:
                continue
            self._concepts.setdefault(self._moiety(unii), c)
            for n in mine:
                if self._names.setdefault(key(n), {unii: ALIAS}) == {unii: ALIAS}:
                    self.by_unii[unii]["names"].append([n, ALIAS])

    def describe(self, uniis) -> tuple[str, str]:
        """(treatment type, what it acts on), one part per distinct answer when several drugs are combined."""
        uniis = [u for u in uniis if self._moiety(u) in self.moieties(uniis)] or sorted(self.moieties(uniis))
        kinds, actions = [], []
        for u in uniis:
            up = self._moiety(u)
            concept = self._concepts.get(up)
            kinds.append(treatments.treatment_type(self.by_unii[u], concept))
            actions.append(next(filter(None, (treatments.acts_on(self.by_unii[x], concept) for x in (u, up))), ""))
        return tuple(" + ".join(dict.fromkeys(filter(None, part))) for part in (kinds, actions))

    def moieties(self, uniis) -> frozenset:
        """Active moieties; hyaluronidase added to let a drug go under the skin is not a second drug."""
        found = frozenset(map(self._moiety, uniis))
        drugs = {u for u in found if not self.by_unii.get(u, {}).get("name", "").lower().startswith("hyaluronidase")}
        found = frozenset(drugs) or found
        return frozenset({self._vaccines[found]}) if found in self._vaccines else found

    def _moiety(self, unii: str) -> str:
        """End of the chain: a salt points at the drug, which may itself point at the form active in the body."""
        chain = [unii]
        while (up := self.by_unii.get(chain[-1], {}).get("moiety")) and up not in chain:
            chain.append(up)
        return chain[-1] if up in (None, chain[-1]) else min(chain[chain.index(up) :])

    def _named_brand(self, product: dict, trial_names: set[str]) -> bool:
        """Whether the trial spells out this brand; a product sold under its generic name has none."""
        brand = key(product["name"])
        generic = {
            key(n) for u in product["substances"] for n, kind in self.by_unii[u]["names"] if kind not in ("bn", ALIAS)
        }
        return len(brand) >= 5 and not any(brand in g for g in generic) and any(brand in t for t in trial_names)

    def _ingredients(self, names: list[str]) -> tuple:
        parts = [part for n in names for part in ([n] if self._substance_named(n) else re.split(r"(?i)\s+and\s+", n))]
        found = [self._substance_named(part) for part in parts]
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
                return u, {"cd": "company code", "bn": "brand", ALIAS: "NCI Thesaurus"}.get(hits[u], "generic name")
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

    def matches(self, uniis, products: list[dict], sponsor: str | None, trial_names: set[str], **trial) -> list[tuple]:
        """(product, match) for products with exactly the trial's drugs; failing that, those covering one
        component. 'own product' needs the same drugs and the trial's brand or sponsor, or a label citing the
        trial (`cited`: application numbers). `route` is the route the trial's drug name spells out. Products
        citing the trial come first, then those still on the market, then the earliest approval."""
        wanted, cited, route = self.moieties(uniis), trial.get("cited", ()), trial.get("route")
        found = [(p, "same drug") for p in products if p["moieties"] and p["moieties"] == wanted]
        found = found or [(p, "one component") for p in products if p["moieties"] and p["moieties"] < wanted]
        ranked = []
        for p, match in found:
            own = p["id"] in cited or self._named_brand(p, trial_names) or reg.same_company(p["holder"], sponsor)
            if match == "same drug" and route and p.get("route") and route not in p["route"]:
                match = "same drug, other form"
            elif match == "same drug" and own:
                match = "own product"
            rank = (MATCHES.index(match), p["id"] not in cited, not own, p.get("status") in INACTIVE, p["approved"])
            ranked.append((rank, p, match))
        return [(p, match) for _, p, match in sorted(ranked, key=lambda x: x[0])]
