"""Catalogue discovery and safe, duplicate-aware creation of wishlist specs."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import threading
import xml.etree.ElementTree as ET

import yaml

from .config import Config
from .http import Client
from .spec import parse_file, update_formats
from .annas_archive import AnnaSearchError, lookup as search_annas_archive, record_md5
from .annas_browser import lookup as search_annas_browser

_WRITE_LOCK = threading.Lock()
SOURCES = ('openlibrary', 'gutenberg', 'arxiv', 'annas_archive')
CATALOGUE_SOURCES = tuple(s for s in SOURCES if s != 'annas_archive')


def _lookup(source: str, query: str, cfg: Config) -> list[dict]:
    if source == 'annas_archive':
        if cfg.annas_archive_mode == 'browser':
            return search_annas_browser(query, cfg)
        if cfg.annas_archive_mode != 'http':
            raise AnnaSearchError('Set annas_archive_mode to browser or http in config.yaml.')
    client = Client(max(cfg.min_interval, 3 if source == 'arxiv' else 1),
                    min(cfg.timeout, 15), 1)
    try:
        if source == 'annas_archive':
            return search_annas_archive(client, query, cfg.annas_archive_url)
        if source == 'openlibrary':
            r = client.get('https://openlibrary.org/search.json', params={
                'q': query, 'limit': 8, 'fields': 'title,author_name,isbn,first_publish_year'})
            r.raise_for_status()
            return [dict(title=b['title'], authors=b.get('author_name') or [],
                         isbn13=next((i for i in b.get('isbn', []) if len(i) == 13), None),
                         year=b.get('first_publish_year'), formats=['epub', 'pdf'])
                    for b in r.json().get('docs', []) if b.get('title')]
        if source == 'gutenberg':
            r = client.get('https://gutendex.com/books/', params={'search': query})
            r.raise_for_status()
            return [dict(title=b['title'], authors=[a['name'] for a in b.get('authors', [])],
                         formats=[fmt for mime, fmt in [('application/epub+zip', 'epub'),
                                  ('application/pdf', 'pdf')] if mime in b.get('formats', {})]
                                  or ['epub'])
                    for b in r.json().get('results', [])[:8] if b.get('title')]
        r = client.get('https://export.arxiv.org/api/query', params={
            'search_query': 'all:"' + query.replace('"', ' ') + '"', 'max_results': 8})
        r.raise_for_status()
        ns = {'a': 'http://www.w3.org/2005/Atom', 'x': 'http://arxiv.org/schemas/atom'}
        root = ET.fromstring(r.text)
        results = []
        for entry in root.findall('a:entry', ns):
            if '/api/errors' in entry.findtext('a:id', '', ns):
                raise ValueError('arXiv could not process this query')
            title = ' '.join(entry.findtext('a:title', '', ns).split())
            if title:
                results.append(dict(title=title, authors=[a.text or '' for a in
                    entry.findall('a:author/a:name', ns)], formats=['pdf'],
                    doi=entry.findtext('x:doi', None, ns),
                    year=entry.findtext('a:published', '', ns)[:4]))
        return results
    finally:
        client.session.close()


def search(query: str, cfg: Config, *, sources: tuple[str, ...] | None = None) -> dict:
    query = query.strip()
    if not 2 <= len(query) <= 300:
        raise ValueError('Enter between 2 and 300 characters.')
    selected = SOURCES if sources is None else sources
    enabled = [s for s in SOURCES if s in selected and s in cfg.adapters]
    results, warnings = [], []
    anna_records = None
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
        pending = [(source, pool.submit(_lookup, source, query, cfg)) for source in enabled]
        for source, future in pending:
            try:
                books = future.result()
                results.extend(dict(book, source=source) for book in books)
                if source == "annas_archive":
                    anna_records = len(books)
            except AnnaSearchError as exc:
                warnings.append(f"Anna’s Archive — {exc}" if source == "annas_archive" else str(exc))
            except Exception:
                warnings.append(f'{source} could not be reached or returned an invalid response. Try again.')
    if not enabled and sources is None:
        warnings.append('Enable openlibrary, gutenberg, arxiv, or annas_archive in config.yaml to search.')
    response = {'results': results, 'warnings': warnings}
    if anna_records is not None:
        response['anna_records'] = anna_records
    return response


def _normal(text: str) -> str:
    return re.sub(r'[^\w]+', '', text.casefold())


def prepare_spec(book: dict) -> tuple[dict, str | None]:
    if not isinstance(book, dict):
        raise ValueError('Choose a search result to add.')
    title, authors = book.get('title'), book.get('authors', [])
    if not isinstance(title, str) or not title.strip() or len(title) > 1000:
        raise ValueError('A valid title is required.')
    if not isinstance(authors, list) or len(authors) > 200 or any(
            not isinstance(a, str) or len(a) > 500 for a in authors):
        raise ValueError('Invalid authors.')
    formats = book.get('formats', ['epub', 'pdf'])
    if not isinstance(formats, list) or not formats or any(f not in ('pdf', 'epub') for f in formats):
        raise ValueError('Choose PDF or EPUB.')
    data = {'title': title.strip(), 'authors': authors, 'formats': list(dict.fromkeys(formats))}
    selected_md5 = None
    if book.get('download_scope') == 'any_source':
        mode = book.get('format_mode', 'pdf_first')
        if mode not in ('pdf_only', 'pdf_first'):
            raise ValueError('Choose a valid download format.')
        data['formats'] = ['pdf'] if mode == 'pdf_only' else ['pdf', 'epub']
    elif book.get('source') == 'annas_archive':
        selected_md5 = record_md5(book.get('source_url'))
        fmt = book.get('listed_format')
        if fmt not in ('pdf', 'epub'):
            raise ValueError("Choose a PDF or EPUB result from Anna's Archive.")
        data.update(source='annas_archive', source_url=book['source_url'], source_format=fmt, formats=[fmt])
    for field in ('isbn13', 'doi', 'search_query'):
        value = book.get(field)
        if value:
            if not isinstance(value, str) or len(value) > 500:
                raise ValueError(f'Invalid {field}.')
            data[field] = value
    return data, selected_md5


def add_spec(book: dict, directory: Path) -> tuple[str, bool]:
    data, selected_md5 = prepare_spec(book)
    title, authors = data['title'], data['authors']
    with _WRITE_LOCK:
        directory.mkdir(parents=True, exist_ok=True)
        for path in directory.glob('*.md'):
            try:
                spec = parse_file(path)
            except Exception:
                continue
            if selected_md5 or spec.source == 'annas_archive':
                if (selected_md5 and spec.source == 'annas_archive'
                        and selected_md5 == record_md5(spec.source_url)):
                    return spec.key, False
                # Different files/editions must not collapse into a title-only spec.
                continue
            same_id = any(data.get(f) and data[f] == getattr(spec, f) for f in ('isbn13', 'doi'))
            same_title = _normal(spec.title) == _normal(title)
            same_author = not authors or not spec.authors or bool(
                {_normal(a) for a in authors} & {_normal(a) for a in spec.authors})
            if same_id or (same_title and same_author):
                if book.get('download_scope') == 'any_source' and 'format_mode' in book and spec.formats != data['formats']:
                    update_formats(path, data['formats'])
                return spec.key, False
        slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:90] or 'work'
        text = '---\n' + yaml.safe_dump(data, allow_unicode=True, sort_keys=False) + '---\n'
        number = 1
        while True:
            key = slug if number == 1 else f'{slug}-{number}'
            try:
                with (directory / f'{key}.md').open('x', encoding='utf-8') as fh:
                    fh.write(text)
                return key, True
            except FileExistsError:
                number += 1


def search_book(query: str, cfg: Config) -> dict:
    """Choose a clear title/author match; ambiguous searches remain user-selectable."""
    from .adapters.annas_archive import matches_book, _words, title_words
    from .models import WorkSpec
    title, separator, author = query.partition('|')
    title, author = title.strip(), author.strip()
    if len(title) < 2 or len(query) > 300:
        raise ValueError('Enter a title of 2–300 characters, optionally followed by | Author.')
    found = search(' '.join(filter(None, [title, author])), cfg)
    wanted = WorkSpec('search', title, [author] if author else [])
    choices, groups = [], {}
    for book in found['results']:
        key = (tuple(title_words(book['title'])), tuple(sorted(
            tuple(sorted(_words(a))) for a in book.get('authors', []))))
        if key in groups:
            choices[groups[key]]['sources'].append(book['source'])
        else:
            groups[key] = len(choices)
            choices.append(dict(book, sources=[book['source']], download_scope='any_source',
                                search_query=query, formats=['pdf', 'epub']))
    exact = [i for i, book in enumerate(choices) if matches_book(book, wanted)]
    if not exact and not separator:
        # Accept natural "Title by Author" input when catalogue metadata supports it.
        parts = re.split(r'\s+by\s+', title, maxsplit=1, flags=re.I)
        if len(parts) == 2:
            wanted = WorkSpec('search', parts[0], [parts[1]])
            exact = [i for i, book in enumerate(choices) if matches_book(book, wanted)]
    # Results without authors cannot disambiguate titles with multiple authors.
    identified = [i for i in exact if choices[i].get('authors')]
    if identified:
        exact = identified
    if not exact and choices:
        found['warnings'].append('Related titles were found, but no exact title-and-author match. Try Title | Author.')
    # A related adaptation/retelling is a different book, not an alternative copy.
    choices = [choices[i] for i in exact]
    supported = [i for i, book in enumerate(choices) if len(set(book['sources'])) >= 2]
    selected = 0 if len(choices) == 1 else supported[0] if len(supported) == 1 else None
    summary = ''
    if 'anna_records' in found:
        count = found['anna_records']
        matches = sum('annas_archive' in book['sources'] for book in choices)
        if not count:
            summary = 'Anna’s Archive returned no results.'
        else:
            summary = (f"Anna’s Archive returned {count} record{'s' if count != 1 else ''}. "
                       f"{matches} exact {'matches' if matches != 1 else 'match'} shown.")
    return {'results': choices, 'selected': selected, 'anna_summary': summary,
            'warnings': found['warnings']}
