"""Write the clashes that stay open as a BCF 2.1 file, the issue format that Revit, Solibri and Navisworks can read.

There is one issue for every place where a pipe is not repaired, and one for every duct and every drain that still
clashes.  Each names the reason, selects the parts in the written IFC files and looks at the clash.
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import numpy as np

from .building_repair import WORDS
from .guid import semantic_uuid

AUTHOR = "mep-research"
NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
IFC_ID = re.compile(r"[0-3][0-9A-Za-z_$]{21}")
NEAREST_M = 3.0
FIELD_OF_VIEW = 60.0
DESIGN = "Design has to change"
DESIGN_REASONS = ("INLET", "RISER_ON_FOOTING")
LOOK = np.array((0.6, 0.6, -0.53))  # from above, at an angle


@dataclass(frozen=True)
class Issue:
    kind: str  # Pipe, Duct or Drain
    number: str  # the place of a pipe, or the id of the duct or drain
    title: str
    text: str
    labels: tuple[str, ...]
    clashes: tuple[Mapping[str, Any], ...]


def _hit(clashes: Sequence[Mapping[str, Any]]) -> str:
    return " and ".join(dict.fromkeys(WORDS.get(item["class"], "another part") for item in clashes))


def open_issues(results: Mapping[str, Any]) -> list[Issue]:
    """What is left to do by hand."""
    issues = []
    for place in results["places"]:
        left = tuple(item for item in place["original_clashes"] if item.get("open", True))
        if place["status"] != "CLEARED" and left:
            labels = ("Pipe", *((DESIGN,) if place["design_fault"] else ()))
            title = f"Pipe place {place['place_id']}: {', '.join(place['services']) or 'pipe'} cuts into {_hit(left)}"
            issues.append(Issue("Pipe", str(place["place_id"]), title, place["explanation"], labels, left))
    ducts, drains = (results.get(kind, {}).get("clashes", ()) for kind in ("ducts", "drains"))
    with_drains = {(item["element_id"], item["part_id"]) for item in drains}  # the last word on these is with the drains
    for kind, clashes in (("Duct", [item for item in ducts if (item["part_id"], item["element_id"]) not in with_drains]), ("Drain", drains)):
        groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        for item in clashes:
            if item["reason"]:
                groups.setdefault((item["part_id"], item["explanation"]), []).append(item)
        issues += [Issue(kind, part, f"{kind} cuts into {_hit(items)}", text, (kind, *((DESIGN,) if items[0]["reason"] in DESIGN_REASONS else ())), tuple(items)) for (part, text), items in groups.items()]
    return issues


def _add(parent: ElementTree.Element, name: str, text: str | None = None, **attributes: str) -> ElementTree.Element:
    child = ElementTree.SubElement(parent, name, attributes)
    child.text = None if text is None else NOT_XML.sub("", text)
    return child


def _markup(issue: Issue, guid: str, view: str, files: Sequence[str], index: int, created: str) -> ElementTree.Element:
    root = ElementTree.Element("Markup")
    if files:
        header = _add(root, "Header")
        for name in files:
            _add(_add(header, "File", isExternal="true"), "Filename", name)
    topic = _add(root, "Topic", Guid=guid, TopicType="Clash", TopicStatus="Open")
    _add(topic, "Title", issue.title)
    _add(topic, "Index", str(index))
    for label in issue.labels:
        _add(topic, "Labels", label)
    _add(topic, "CreationDate", created)
    _add(topic, "CreationAuthor", AUTHOR)
    count = len(issue.clashes)
    _add(topic, "Description", f"{issue.text}\n{count} {'clash' if count == 1 else 'clashes'} here.".strip())
    shown = _add(root, "Viewpoints", Guid=view)
    _add(shown, "Viewpoint", "viewpoint.bcfv")
    return root


def _view(issue: Issue, guid: str) -> ElementTree.Element:
    root = ElementTree.Element("VisualizationInfo", Guid=guid)
    components = _add(root, "Components")
    parts = dict.fromkeys(name.split("#")[0] for item in issue.clashes for name in (item["part_id"], item["element_id"]))  # "#" marks an id that a file uses twice
    if parts := [name for name in parts if IFC_ID.fullmatch(name)]:
        selection = _add(components, "Selection")
        for name in parts:
            _add(selection, "Component", IfcGuid=name)
    _add(components, "Visibility", DefaultVisibility="true")
    spots = np.array([item["position_m"] for item in issue.clashes], dtype=float)
    low, high = spots.min(axis=0), spots.max(axis=0)
    along = LOOK / np.linalg.norm(LOOK)
    up = np.array((0.0, 0.0, 1.0)) - along[2] * along
    camera = _add(root, "PerspectiveCamera")
    for name, values in (("CameraViewPoint", (low + high) / 2 - along * (NEAREST_M + float(np.linalg.norm(high - low)))), ("CameraDirection", along), ("CameraUpVector", up / np.linalg.norm(up))):
        point = _add(camera, name)
        for axis, value in zip("XYZ", values):
            _add(point, axis, f"{value:.6f}")
    _add(camera, "FieldOfView", str(FIELD_OF_VIEW))
    return root


def write_bcf(results: Mapping[str, Any], path: Path, *, created: datetime | None = None) -> int:
    """Write the open clashes of a repaired building and tell how many issues they are."""
    created = (created or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stamp, when = created.strftime("%Y-%m-%dT%H:%M:%SZ"), created.timetuple()[:6]
    issues, files = open_issues(results), sorted(results["building"]["files"])
    version = ElementTree.Element("Version", VersionId="2.1")
    _add(version, "DetailedVersion", "2.1")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as file:
        def write(name: str, root: ElementTree.Element | None) -> None:
            entry = zipfile.ZipInfo(name, when)
            entry.compress_type = zipfile.ZIP_STORED if root is None else zipfile.ZIP_DEFLATED
            file.writestr(entry, b"" if root is None else ElementTree.tostring(root, encoding="utf-8", xml_declaration=True))

        write("bcf.version", version)
        for index, issue in enumerate(issues):
            key = f"bcf/{results['dataset']}/{issue.kind}/{issue.number}/{issue.text}"
            guid, view = str(semantic_uuid(key)), str(semantic_uuid(f"{key}/view"))
            write(f"{guid}/", None)
            write(f"{guid}/markup.bcf", _markup(issue, guid, view, files, index, stamp))
            write(f"{guid}/viewpoint.bcfv", _view(issue, guid=view))
    return len(issues)
