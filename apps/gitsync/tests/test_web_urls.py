"""Web pages of a repository from its Git URL (build dialog links)."""

from django.test import SimpleTestCase

from apps.gitsync.services.urls import web_page, web_url


class WebUrlTests(SimpleTestCase):
    """``web_url`` and ``web_page``."""

    def test_web_url(self) -> None:
        """SSH (scp form or URL) and HTTPS give the HTTPS page; anything else gives nothing."""
        cases = {
            "git@git.example.com:netos/vrnetlab.git": "https://git.example.com/netos/vrnetlab",
            "ssh://git@git.example.com:2222/netos/vrnetlab.git": "https://git.example.com/netos/vrnetlab",
            "https://github.com/srl-labs/vrnetlab.git": "https://github.com/srl-labs/vrnetlab",
            "https://git.example.com:8443/a/b": "https://git.example.com:8443/a/b",
            "file:///tmp/repo": "",
            "not a url": "",
        }
        for url, expected in cases.items():
            self.assertEqual(web_url(url), expected, url)

    def test_web_page(self) -> None:
        """GitHub without ``/-``, any other host as GitLab."""
        github = "https://github.com/srl-labs/vrnetlab.git"
        gitlab = "git@git.example.com:netos/vrnetlab.git"
        self.assertEqual(
            web_page(github, "tree", "abc123", "cisco/c8000v"),
            "https://github.com/srl-labs/vrnetlab/tree/abc123/cisco/c8000v",
        )
        self.assertEqual(
            web_page(gitlab, "commit", "abc123"),
            "https://git.example.com/netos/vrnetlab/-/commit/abc123",
        )
        self.assertEqual(
            web_page(gitlab, "compare", "a1", "b2"),
            "https://git.example.com/netos/vrnetlab/-/compare/a1...b2",
        )
        self.assertEqual(web_page("file:///tmp/repo", "commit", "abc"), "")
