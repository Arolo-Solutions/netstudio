"""Static files storage of a deployed server: every file is served under a name that carries
the hash of its content (``css/app.3f2a9c1b7d4e.css``).

A browser keeps a static file as long as it likes; with the hash in the name, a new version of
a file has a new address, so nobody runs a page with the CSS or the JavaScript of the previous
release. ``collectstatic`` writes the hashed copies and ``staticfiles.json``, the table
``{% static %}`` reads.
"""

from django.contrib.staticfiles.storage import HashedFilesMixin, ManifestStaticFilesStorage

SOURCE_MAP = "sourceMappingURL"


def without_source_maps(patterns: tuple) -> tuple:
    """``patterns`` of ``HashedFilesMixin`` without the source map ones.

    The libraries copied into ``static/`` name a source map that is not copied with them
    (``bootstrap.css``, xterm): Django would stop ``collectstatic`` on the missing file.
    """
    kept = []
    for extension, rules in patterns:
        rules = tuple(rule for rule in rules if SOURCE_MAP not in str(rule))
        if rules:
            kept.append((extension, rules))
    return tuple(kept)


class HashedStaticStorage(ManifestStaticFilesStorage):
    """``ManifestStaticFilesStorage`` that also rewrites the imports between ES modules.

    The studio is made of modules that import each other by a relative path
    (``static/js/studio/``): without the rewrite, ``main.<hash>.js`` would still import
    ``./editor.js`` under its plain name, the one a browser may have kept.
    """

    support_js_module_import_aggregation = True
    patterns = without_source_maps(HashedFilesMixin.patterns)
