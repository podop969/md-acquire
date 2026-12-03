"""Discover matching Anna files, or honor an explicitly pinned file."""
import re
import unicodedata

from .base import Adapter
from ..annas_archive import record_md5, validate_base_url
from ..models import Candidate


def _words(value):
    value = unicodedata.normalize('NFKD', value.casefold())
    return re.findall(r'[^\W_]+', ''.join(c for c in value if not unicodedata.combining(c)))


def title_words(value):
    # These qualifiers describe the same complete text; adaptations/retellings do not.
    value = re.sub(r'\s*[\[(](?:illustrated(?: edition)?|unabridged(?: edition)?)[\])]\s*$', '', value, flags=re.I)
    return _words(value)


def matches_book(book, spec):
    title = title_words(book.get('title', ''))
    wanted = title_words(spec.title)
    if title != wanted and not any(title == wanted + ['by'] + _words(a) for a in spec.authors):
        return False
    if not spec.authors:
        return True
    # Accommodate punctuation and surname-first names, but reject other authors.
    return any(set(_words(a)) == set(_words(b))
               for a in spec.authors for b in book.get('authors', []) if _words(a))


class AnnasArchiveAdapter(Adapter):
    name = 'annas_archive'

    def lookup(self, client, spec):
        if spec.source != self.name:
            from ..search import _lookup
            query = ' '.join([spec.title, *spec.authors[:1]])[:300]
            books = _lookup(self.name, query, self.cfg)
            candidates, seen = [], set()
            for book in books:
                fmt = book.get('listed_format')
                if fmt not in spec.formats or fmt not in ('pdf', 'epub') or not matches_book(book, spec):
                    continue
                md5 = record_md5(book['source_url'])
                if md5 in seen:
                    continue
                seen.add(md5)
                candidates.append(Candidate(
                    source=self.name, url=self.cfg.annas_archive_url.rstrip('/') + '/md5/' + md5,
                    fmt=fmt, title=book['title'], score=85,
                    license='Not verified (Anna’s Archive)',
                    extra={'md5': md5, 'transport': 'browser', 'discovery': 'title-author-search'},
                ))
            return candidates
        md5 = record_md5(spec.source_url)
        validate_base_url(self.cfg.annas_archive_url)
        if spec.source_format not in ('pdf', 'epub') or spec.source_format not in spec.formats:
            raise ValueError('The selected Anna file must be a requested PDF or EPUB format.')
        return [Candidate(
            source=self.name, url=self.cfg.annas_archive_url.rstrip('/') + '/md5/' + md5,
            fmt=spec.source_format, title=spec.title, score=1000,
            license='Not verified (user-selected Anna’s Archive file)',
            extra={'md5': md5, 'selected_source_url': spec.source_url, 'transport': 'browser'},
        )]
