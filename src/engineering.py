"""Rules of a country for insulation, hangers and sizes, each with its source."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from .building_repair import Finding, Settings

FOLDER = Path(__file__).resolve().parents[1] / "config" / "engineering"
COUNTRIES = tuple(sorted(path.stem for path in FOLDER.glob("*.json")))
DEFAULT = "us"
USES = ("cold water", "hot water", "water", "heating", "cooling", "drain", "vent", "gas", "sprinkler", "air", "unknown")
MATERIALS = ("copper", "stainless steel", "steel", "plastic", "pex", "cpvc", "cast iron", "concrete")
TABLES = ("insulation", "insulation_in_floor", "gap", "hanger", "drain_units", "speed")
SAME_SIZE_M = 1e-4

# The service words of config/service_words.json that say more than the kind of service does.
USE_OF_WORD = {
    "hot water": ("hot water", "hot water return", "dhw", "dhwr", "domestichotwater", "pwh", "pwhc", "warmwasser", "trinkwarmwasser", "twarmwasser", "zirkulation", "s_tww",
                  "warm water", "warmwater", "warmtapwater", "varmvatten", "varmvattencirkulation", "tappvarmvatten", "varmtvann", "medium vv", "medium vvc"),
    "cold water": ("cold water", "dcw", "domesticcoldwater", "pwc", "kaltwasser", "tkaltwasser", "s_twk", "koud water", "koudwater", "kallvatten", "kaldtvann", "medium kv"),
    "cooling": ("chilled water", "chilledwater", "condenser water", "condenserwater", "kühlwasser", "gekoeld water", "koeling", "kylvatten", "kyla", "köldbärare", "kjølevann", "isvann", "kulde", "kjøleromsystemer"),
}
USE_OF_KIND = {"pressure": "water", "heating": "heating", "drain": "drain", "vent": "vent", "gas": "gas", "sprinkler": "sprinkler", "air": "air"}
MATERIAL_WORDS = (  # the first that matches counts
    ("stainless steel", r"stainless|edelstahl|inox"), ("cast iron", r"cast.?iron|guss|\bsml\b"), ("copper", r"copper|kupfer|\bcu\b"), ("concrete", r"concrete|beton"),
    ("pex", r"\bpe-?x\w?\b"), ("cpvc", r"\bcpvc\b"), ("plastic", r"plastic|kunststoff|\b(u?pvc|pe|hdpe|pp|pp-?r|abs|ht|kg|pvdf)\b"), ("steel", r"steel|stahl"),
)


@dataclass(frozen=True)
class Value:
    value: float
    source: str


@dataclass(frozen=True)
class Rule:
    """Values by size: each row holds for sizes up to its first number, ``None`` meaning any size."""

    words: tuple[str, ...]
    by: Literal["inner", "outer"]
    rows: tuple[tuple[float | None, float | str | None], ...]
    source: str

    def at(self, size: float) -> Value | None:
        for limit, value in self.rows:
            if limit is None or size <= limit + SAME_SIZE_M:
                if value is None:
                    return None
                return Value(float(value.removesuffix(" x size")) * size if isinstance(value, str) else float(value), self.source)
        return None


@dataclass(frozen=True)
class Rules:
    name: str
    country: str
    wall_m: float  # of a pipe whose inner size is not known
    wall_source: str
    hanger_reach_m: float  # how far below a slab or beam a pipe can hang
    tables: Mapping[str, tuple[Rule, ...]]

    def value(self, table: str, word: str, outer_m: float, inner_m: float | None = None) -> Value | None:
        """The value for a use or material and a size, or none if the rules have none."""
        sizes = {"outer": outer_m, "inner": inner_m if inner_m else outer_m - 2 * self.wall_m}
        return next((rule.at(sizes[rule.by]) for rule in self.tables.get(table, ()) if word in rule.words), None)

    def shortest(self, table: str, outer_m: float, inner_m: float | None = None, *, but: Collection[str] = ()) -> Value | None:
        """The smallest value of a table for this size, for a pipe of unknown material."""
        words = [word for rule in self.tables.get(table, ()) for word in rule.words if word not in but]
        return min(filter(None, (self.value(table, word, outer_m, inner_m) for word in words)), key=lambda item: item.value, default=None)


def _read_rule(table: str, data: Mapping[str, Any], path: Path) -> Rule:
    where = f"{path.name}, {table}"
    if unknown := set(data) - {"for", "by", "rows", "source"}:
        raise ValueError(f"{where}: unknown fields {', '.join(sorted(unknown))}")
    if missing := {"for", "by", "rows", "source"} - set(data):
        raise ValueError(f"{where}: missing fields {', '.join(sorted(missing))}")
    if unknown := set(data["for"]) - {*USES, *MATERIALS, "duct"}:
        raise ValueError(f"{where}: {', '.join(sorted(unknown))} is neither a use nor a material")
    if data["by"] not in ("inner", "outer"):
        raise ValueError(f"{where}: by has to be inner or outer")
    if not data["source"].strip():
        raise ValueError(f"{where}: every rule needs a source")
    limits = [float("inf") if limit is None else limit for limit, _ in data["rows"]]
    if not limits:
        raise ValueError(f"{where}: rows are missing")
    if any(two <= one for one, two in zip(limits, limits[1:])):
        raise ValueError(f"{where}: the rows are not in order of size")
    for _, value in data["rows"]:
        if not (value is None or isinstance(value, str) and re.fullmatch(r"\d+(\.\d+)? x size", value) or isinstance(value, (int, float)) and value > 0):
            raise ValueError(f"{where}: {value!r} is no value")
    return Rule(tuple(data["for"]), data["by"], tuple((limit, value) for limit, value in data["rows"]), data["source"])


def load_rules(name: str, folder: Path = FOLDER) -> Rules:
    path = folder / f"{name}.json"
    if not path.is_file():
        raise ValueError(f"There are no engineering rules named {name!r}. Known: {', '.join(sorted(item.stem for item in folder.glob('*.json')))}.")
    data = json.loads(path.read_text(encoding="utf-8"))
    if unknown := set(data["tables"]) - set(TABLES):
        raise ValueError(f"{path.name}: unknown tables {', '.join(sorted(unknown))}")
    tables = {table: tuple(_read_rule(table, rule, path) for rule in rules) for table, rules in data["tables"].items()}
    return Rules(name, data["country"], data["wall_m"], data["wall_source"], data["hanger_reach_m"], tables)


def rules_for(settings: Settings) -> tuple[Rules, list[Finding]]:
    """The rules of a building, and a note if its settings name no country."""
    from .building_repair import Finding
    rules = load_rules(settings.engineering or DEFAULT)
    if settings.engineering:
        return rules, []
    return rules, [Finding("info", "NO_COUNTRY", f"The settings name no country, so the values of {rules.country} are used for insulation, hangers and sizes. "
                                                 f"Set \"engineering\" to one of: {', '.join(COUNTRIES)}.")]


def use_of_word(kind: str, word: str) -> str:
    """What flows in a part, as far as its service word tells."""
    lowered = word.casefold()
    return next((use for use, words in USE_OF_WORD.items() if lowered in words), USE_OF_KIND.get(kind, "unknown"))


def material_of(text: str) -> str:
    """The material that a text names, or an empty text."""
    readable = text.casefold().replace("_", " ")
    return next((material for material, pattern in MATERIAL_WORDS if re.search(pattern, readable)), "")


@dataclass(frozen=True)
class Issue:
    """One thing that does not keep a rule, with the measured value, the limit and where the limit comes from."""

    check: Literal["sizes", "room", "hangers"]
    code: str
    part_id: str
    value: float
    limit: float
    source: str
    position_m: tuple[float, float, float]
    length_m: float = 0.0
    other_id: str = ""  # the other part, if one is in the way or compared
    by_repair: bool = False


Origins = Mapping[str, Collection[str]]  # every part that a repair changed, with the parts of the file that it was


def origins_of(name: str, changed: Origins) -> Collection[str]:
    return changed.get(name, (name,))


def use_of(report: Any, name: str) -> str:
    """What flows in a part of a building."""
    _, kind, word = report.services.get(name, ("", "unknown", ""))
    return use_of_word(kind, word)


def insulation_of(report: Any, rules: Rules, name: str, table: str = "insulation") -> Value | None:
    """The thickness of insulation that a round pipe of a building needs, or none if the rules have none."""
    line = report.straights.get(name)
    if line is None or line.shape != "round":
        return None
    data = report.data.get(name)
    return rules.value(table, use_of(report, name), line.width_m, data.inner_m if data else None)


def room_of(report: Any, rules: Rules, name: str) -> tuple[float, ...]:
    """The free distances that a repair of a pipe should keep if it can: beside another insulated pipe, and beside anything else."""
    if (thickness := insulation_of(report, rules, name)) is None:
        return ()
    free = rules.value("gap", use_of(report, name), report.straights[name].width_m)
    gap = free.value if free else 0.0
    return 2 * thickness.value + gap, thickness.value + gap
