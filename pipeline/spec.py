from __future__ import annotations

from pathlib import Path
import re
import tempfile

import yaml

from .models import WorkSpec
from .annas_archive import record_md5

_FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)


def _norm_isbn(v) -> str | None:
    if not v:
        return None
    digits = re.sub(r"[^0-9Xx]", "", str(v)).upper()
    return digits or None


def _norm_doi(v) -> str | None:
    if not v:
        return None
    return re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", str(v).strip(), flags=re.I) or None


def update_formats(path: Path, formats: list[str]) -> None:
    """Change only the format list, keeping other fields and the Markdown body."""
    text = path.read_text(encoding="utf-8")
    front = _FRONTMATTER.match(text)
    header = front.group(1)
    # YAML marks handle both inline and block lists without rewriting the rest.
    replacement = "[" + ", ".join(formats) + "]"
    for key, value in yaml.compose(header).value:
        if key.value == "formats":
            start = front.start(1) + key.end_mark.index
            end = front.start(1) + value.end_mark.index
            suffix = text[end:]
            if value.end_mark.column == 0 and not suffix.startswith("\n"):
                suffix = "\n" + suffix
            updated = text[:start] + ": " + replacement + suffix
            break
    else:
        updated = text[:front.end(1)] + "\nformats: " + replacement + text[front.end(1):]
    # Anchors, aliases and flow-style mappings can place a node outside its field.
    # Re-encode the header if the surgical edit would change other metadata.
    expected = yaml.safe_load(header)
    expected['formats'] = formats
    try:
        changed = _FRONTMATTER.match(updated)
        valid = changed and yaml.safe_load(changed.group(1)) == expected
    except yaml.YAMLError:
        valid = False
    if not valid:
        updated = (text[:front.start(1)] + yaml.safe_dump(expected, allow_unicode=True, sort_keys=False).rstrip()
                   + text[front.end(1):])
    temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    pending = Path(temp.name)
    try:
        with temp:
            temp.write(updated)
        pending.chmod(path.stat().st_mode)
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def parse_file(path: Path) -> WorkSpec:
    text = path.read_text(encoding="utf-8")
    m = _FRONTMATTER.match(text)
    if not m:
        raise ValueError(f"{path.name}: missing YAML frontmatter")
    data = yaml.safe_load(m.group(1)) or {}
    title = data.get("title")
    if not title:
        raise ValueError(f"{path.name}: 'title' is required")
    source = str(data.get('source') or '')
    source_url = str(data.get('source_url') or '')
    source_format = str(data.get('source_format') or '')
    if source == 'annas_archive':
        record_md5(source_url)
        if source_format not in ('pdf', 'epub'):
            raise ValueError("Anna's Archive specs require source_format: pdf or epub. Re-add a supported search result.")
    return WorkSpec(
        key=path.stem,
        title=str(title),
        authors=[str(a) for a in (data.get("authors") or [])],
        isbn13=_norm_isbn(data.get("isbn13")),
        doi=_norm_doi(data.get("doi")),
        year_min=data.get("year_min"),
        year_max=data.get("year_max"),
        edition_pref=str(data.get("edition_pref", "latest")),
        formats=[str(f).lower() for f in (data.get("formats") or ["epub", "pdf"])],
        priority=str(data.get("priority", "open_access")),
        notes=m.group(2).strip(),
        source_path=path,
        source=source, source_url=source_url, source_format=source_format,
    )


def load_from(paths: list[Path]) -> list[WorkSpec]:
    """Load specs from a mix of files and directories (directories: top-level *.md)."""
    specs: list[WorkSpec] = []
    seen: set[Path] = set()
    for p in paths:
        if p.is_dir():
            entries = sorted(p.glob("*.md"))
        elif p.exists() and p.suffix.lower() == ".md":
            entries = [p]
        else:
            raise FileNotFoundError(f"spec path not found or not .md: {p}")
        for f in entries:
            if f.resolve() not in seen:
                seen.add(f.resolve())
                specs.append(parse_file(f))
    return specs
