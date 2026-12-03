from __future__ import annotations
import argparse
from pathlib import Path

from .adapters import build as build_adapters
from .config import Config
from .download import download
from .handoff import manual_links
from .http import Client
from .manifest import Manifest
from .metadata import enrich
from .models import Candidate, Resolution, WorkSpec, formats_complete
from .report import write
from .spec import load_from
from .progress import emit, failure_reason


def _rank(spec: WorkSpec, candidates: list[Candidate]) -> list[Candidate]:
    order = {fmt: i for i, fmt in enumerate(spec.formats)}
    return sorted(candidates, key=lambda c: (-c.score, order.get(c.fmt, 99)))


def run(cfg: Config, spec_paths: list[Path], only: set[str] | None = None,
        dry_run: bool = False) -> list[Resolution]:
    client = Client(cfg.min_interval, cfg.timeout, cfg.retries)
    adapters = build_adapters(cfg.adapters, cfg)
    manifest = Manifest(cfg.out_dir / "manifest.jsonl")
    specs = load_from(spec_paths)
    if only:
        specs = [s for s in specs if s.key in only]

    resolutions: list[Resolution] = []
    for spec in specs:
        emit('finding', 'Looking up book details and available copies.', key=spec.key, title=spec.title, source='', fmt='', result=None)
        print(f"[{spec.key}] {spec.title}")
        hints: list[str] = []
        try:
            hints += enrich(client, spec)
        except Exception as exc:
            hints.append(f"enrichment failed: {exc}")

        candidates: list[Candidate] = []
        failures: list[str] = []
        borrow_hints: list[str] = []
        for adapter in adapters:
            emit('finding', 'Finding download links.', source=adapter.name)
            try:
                found = adapter.lookup(client, spec)
                if cfg.download_format_policy == 'first_available':
                    from .adapters.annas_archive import matches_book
                    title_spec = WorkSpec(spec.key, spec.title)
                    found = [c for c in found if not c.title or matches_book({'title': c.title}, title_spec)
                             or c.source == 'annas_archive']  # Anna already checks title and author.
                candidates += found
                print(f"  {adapter.name}: {len(found)} candidate(s)")
                borrow_hints += list(getattr(adapter, "borrow_hints", []) or [])
            except Exception as exc:
                failures.append(f"{adapter.name}: {failure_reason(exc)}")
                print(f"  {adapter.name}: search failed — {failure_reason(exc)}")

        ranked = _rank(spec, candidates)
        by_fmt: dict[str, list[Candidate]] = {}
        for cand in ranked:
            if cand.fmt not in spec.formats:
                continue
            by_fmt.setdefault(cand.fmt, []).append(cand)
        if cfg.download_format_policy == 'first_available':
            by_fmt = {fmt: by_fmt[fmt] for fmt in ('pdf', 'epub') if fmt in by_fmt}

        if not by_fmt:
            requested = " or ".join(fmt.upper() for fmt in spec.formats)
            detail = f"No matching {requested} returned."
            if failures:
                detail += " Could not check: " + "; ".join(failures)
            manual = manual_links(spec)
            resolutions.append(Resolution(spec, "not_found", detail=detail,
                                          hints=hints + borrow_hints, manual=manual))
            print("  -> no matching candidates from enabled sources (see wanted.md for manual links)")
            emit('failed', detail, result='not_found', source='')
            continue

        if dry_run:
            for fmt, cands_in_fmt in by_fmt.items():
                print(f"  -> would fetch {cands_in_fmt[0].source} {cands_in_fmt[0].url} ({fmt})")
            resolutions.append(Resolution(spec, "ok", detail="dry-run", hints=hints))
            emit('complete', 'Dry run complete; no files were downloaded.', source='')
            continue

        res = Resolution(spec, "ok", hints=hints)
        sources: list[str] = []
        errors: list[str] = []
        saved_formats = set()
        for fmt, cands_in_fmt in by_fmt.items():
            # README contract: per format, try ranked candidates in order until
            # one downloads and validates -- one flaky mirror can't sink a spec.
            for cand in cands_in_fmt:
                emit('connecting', 'Connecting to the file source.', source=cand.source, fmt=fmt)
                try:
                    if cand.source == 'annas_archive':
                        from .annas_download import download_selected
                        saved, sha = download_selected(cand, spec, cfg.out_dir, cfg)
                    else:
                        saved, sha = download(client, cand, spec, cfg.out_dir)
                    res.saved.append(saved)
                    sources.append(cand.source)
                    manifest.record(spec, cand, saved, sha)
                    saved_formats.add(fmt)
                    emit('saved', f'Saved {saved.name}', saved_as=saved.name)
                    print(f"  -> saved {saved.name} [{cand.source}, {cand.license or 'license n/a'}]")
                    break
                except Exception as exc:
                    reason = failure_reason(exc)
                    errors.append(f"{fmt}<-{cand.source}: {reason}")
                    emit('retrying', reason + ' Trying another candidate if available.')
                    print(f"  -> failed {fmt} from {cand.source}: {reason}")
            if res.saved and cfg.download_format_policy == 'first_available':
                break
        complete = formats_complete(spec.formats, saved_formats, cfg.download_format_policy)
        if not res.saved:
            res.status = "failed"
            res.manual = manual_links(spec)
        elif not complete:
            res.status = 'partial'
        missing = set() if complete else set(spec.formats) - saved_formats
        outcome = []
        if res.saved:
            outcome.append("Saved " + ", ".join(p.suffix[1:].upper() for p in res.saved)
                           + " from " + ", ".join(sources) + ".")
        if 'pdf' in spec.formats and 'pdf' not in saved_formats:
            outcome.append("Matching PDF downloads failed." if 'pdf' in by_fmt
                           else "No matching PDF returned.")
        if failures:
            outcome.append("Could not check: " + "; ".join(failures))
        outcome.extend(errors)
        if missing:
            outcome.append("Missing formats: " + ", ".join(sorted(missing)))
        res.detail = " ".join(outcome)
        emit('failed' if not res.saved else 'partial' if missing else 'saved',
             res.detail, result=res.status)
        resolutions.append(res)

    write(resolutions, cfg.out_dir)
    return resolutions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        "md-acquire",
        description="MD-spec downloader using enabled book and paper sources, including Anna's Archive. "
                    "Unresolved works get manual search links in wanted.md.",
    )
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--specs", action="append", default=[],
                        help="spec MD file or folder (repeatable; default: specs_dir from config)")
    parser.add_argument("--only", help="comma-separated spec keys (filename stems)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--html", action="store_true",
                        help="only regenerate library/wanted.html from existing wanted.md")
    args = parser.parse_args(argv)

    cfg = Config.load(args.config)
    if args.html:
        from .htmlwanted import build as build_html
        out = build_html(cfg.out_dir / "wanted.md")
        print(f"wrote {out}")
        return 0
    spec_paths = [Path(p) for p in args.specs] or [cfg.specs_dir]
    only = {x.strip() for x in args.only.split(",")} if args.only else None
    resolutions = run(cfg, spec_paths, only, args.dry_run)
    bad = sum(1 for r in resolutions if r.status not in ("ok", "partial"))
    print(f"\ndone. {len(resolutions) - bad} resolved, {bad} unresolved.")
    print(f"report: {cfg.out_dir / 'report.md'}")
    print(f"wanted: {cfg.out_dir / 'wanted.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
