"""Tests of the registry pull, with a fake skopeo on ``PATH``.


``tests/fakes/skopeo`` writes a small docker-archive and prints a digest, as the real skopeo
does. The task is called directly, not through a worker.
"""

import json
import os
import shutil
import tarfile
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.accounts.services.roles import set_role
from apps.catalog.images.forms import PullForm
from apps.catalog.images.services import pull
from apps.catalog.images.services.reference import (
    InvalidReference,
    PullTarget,
    pull_target,
    split_reference,
)
from apps.catalog.images.services.resolve import candidate_registries, resolve_pull_target
from apps.catalog.images.tasks import pull_image
from apps.catalog.models import DOCKER_HUB_URL, Image, Registry
from apps.catalog.tests.images.factories import make_image, make_registry, make_user
from apps.hosts.models import HostImage
from apps.hosts.tests.helpers import make_host
from apps.operations.models import Operation

FAKES = Path(__file__).parent / "fakes"
FAILED = 'time="2026-10-22T10:00:00Z" level=fatal msg="{}"'


class FakeSkopeoMixin:
    """Put the fake skopeo first on PATH and the image store in a temporary directory."""

    def setUp(self) -> None:
        """Patch PATH, IMAGE_STORE, SKOPEO_BIN and the fake's log file."""
        super().setUp()
        self.store = Path(tempfile.mkdtemp(prefix="netstudio-store-"))
        self.addCleanup(shutil.rmtree, self.store, ignore_errors=True)
        self.log = self.store.parent / f"{self.store.name}.log"
        self.addCleanup(lambda: self.log.unlink(missing_ok=True))
        env = {
            "PATH": f"{FAKES}{os.pathsep}{os.environ['PATH']}",
            "FAKE_SKOPEO_LOG": str(self.log),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        settings = override_settings(
            IMAGE_STORE=self.store, SKOPEO_BIN="skopeo", IMAGE_ARCH="amd64"
        )
        settings.enable()
        self.addCleanup(settings.disable)

    def calls(self) -> list[dict]:
        """Calls recorded by the fake skopeo."""
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def env(self, **values: str):
        """Patch FAKE_SKOPEO_* variables for one pull."""
        return mock.patch.dict(
            os.environ, {f"FAKE_SKOPEO_{k.upper()}": v for k, v in values.items()}
        )


class ReferenceTests(SimpleTestCase):
    """Typed references and the names derived from a pull target."""

    def test_split_reference(self) -> None:
        """Host only with a dot, a port or localhost; tag after the last slash."""
        cases = {
            "nginx": ("", "nginx", ""),
            "nginx:1.29-alpine": ("", "nginx", "1.29-alpine"),
            "grafana/grafana:11": ("", "grafana/grafana", "11"),
            "ghcr.io/nokia/srlinux:25.7.1": ("ghcr.io", "nokia/srlinux", "25.7.1"),
            "registry:5000/team/app": ("registry:5000", "team/app", ""),
            "localhost/app:1": ("localhost", "app", "1"),
            "  vendors/ceos  ": ("", "vendors/ceos", ""),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(split_reference(text), expected)

    def test_digest_refused(self) -> None:
        """A digest reference is refused: a pull stores a tag."""
        with self.assertRaises(InvalidReference):
            split_reference("nginx@sha256:" + "a" * 64)

    def test_docker_hub_names(self) -> None:
        """Docker Hub: library/ in the API path, docker.io for skopeo, short in the library."""
        hub = Registry(name="Docker Hub", url=DOCKER_HUB_URL)
        target = PullTarget.build(hub, "nginx", "1.29-alpine")
        self.assertEqual(target.path, "library/nginx")
        self.assertEqual(target.source, "docker.io/library/nginx:1.29-alpine")
        self.assertEqual(target.reference, "nginx:1.29-alpine")
        other = PullTarget.build(hub, "grafana/grafana", "11.2.0")
        self.assertEqual(other.reference, "grafana/grafana:11.2.0")

    def test_other_registry_names(self) -> None:
        """Other registries keep their host in the reference."""
        ghcr = Registry(name="GHCR", url="ghcr.io")
        target = PullTarget.build(ghcr, "/Nokia/srlinux/", "25.7.1")
        self.assertEqual(target.source, "ghcr.io/nokia/srlinux:25.7.1")
        self.assertEqual(target.reference, "ghcr.io/nokia/srlinux:25.7.1")

    def test_invalid_names(self) -> None:
        """Bad repository or tag: the error names its field."""
        ghcr = Registry(name="GHCR", url="ghcr.io")
        with self.assertRaises(InvalidReference) as caught:
            PullTarget.build(ghcr, "bad repo", "1")
        self.assertEqual(caught.exception.field, "repository")
        with self.assertRaises(InvalidReference) as caught:
            PullTarget.build(ghcr, "nokia/srlinux", "-bad")
        self.assertEqual(caught.exception.field, "tag")


class ResolveTests(TestCase):
    """Where a lab start can pull an image the library lacks."""

    def test_named_host_must_be_declared(self) -> None:
        """A declared host gives its registry; an undeclared one, nothing."""
        self.assertEqual(pull_target("ghcr.io/nokia/srlinux:25.7.1").registry.url, "ghcr.io")
        self.assertIsNone(pull_target("unknown.example.net/x/y:1"))
        self.assertEqual(candidate_registries("unknown.example.net/x/y:1"), [])

    def test_bare_name_has_every_registry_as_candidate(self) -> None:
        """A bare name may come from any declared registry, in the order of the Pull dialog; a
        registry whose last test failed is left out."""
        Registry.objects.filter(url="ghcr.io").update(last_test_ok=False)
        urls = [r.url for r in candidate_registries("postgres:18-alpine")]
        self.assertEqual(urls[:2], ["registry.arolo-solutions.com", DOCKER_HUB_URL])
        self.assertNotIn("ghcr.io", urls)

    def test_bare_name_is_looked_for_in_the_registries(self) -> None:
        """The first registry that lists the tag gives the image, not only Docker Hub."""
        with mock.patch(
            "apps.catalog.images.services.resolve.browse.list_tags",
            side_effect=lambda registry, path: mock.Mock(
                items=["25.4.2"] if registry.url == "registry.arolo-solutions.com" else []
            ),
        ):
            target = resolve_pull_target("netos/ios-xr/xrd-control-plane:25.4.2")
        self.assertEqual(target.registry.url, "registry.arolo-solutions.com")
        self.assertEqual(
            target.reference, "registry.arolo-solutions.com/netos/ios-xr/xrd-control-plane:25.4.2"
        )

    def test_bare_name_on_docker_hub_keeps_its_name(self) -> None:
        """``postgres:18-alpine`` found on Docker Hub is stored under the same reference."""
        with mock.patch(
            "apps.catalog.images.services.resolve.browse.list_tags",
            side_effect=lambda registry, path: mock.Mock(
                items=["18-alpine"] if registry.url == DOCKER_HUB_URL else []
            ),
        ):
            target = resolve_pull_target("postgres:18-alpine")
        self.assertEqual(target.registry.url, DOCKER_HUB_URL)
        self.assertEqual(target.reference, "postgres:18-alpine")

    def test_no_registry_has_it(self) -> None:
        """Nobody lists the tag: None."""
        with mock.patch(
            "apps.catalog.images.services.resolve.browse.list_tags",
            side_effect=lambda registry, path: mock.Mock(items=[]),
        ):
            self.assertIsNone(resolve_pull_target("nosuch/image:1"))


class PullFormTests(TestCase):
    """The pull form reads typed references against the declared registries."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Docker Hub (migration) and GHCR."""
        cls.hub = Registry.objects.get(url=DOCKER_HUB_URL)
        cls.ghcr = Registry.objects.get(url="ghcr.io")

    def form(self, **data) -> PullForm:
        """A bound form, Docker Hub selected by default."""
        return PullForm({"registry": self.hub.pk, "repository": "", "tag": "", **data})

    def test_picked_values(self) -> None:
        """Registry, repository and tag picked in the dialog."""
        form = self.form(repository="nginx", tag="1.29-alpine")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.target.reference, "nginx:1.29-alpine")

    def test_typed_reference_wins(self) -> None:
        """A full reference picks its registry and its tag."""
        form = self.form(repository="ghcr.io/nokia/srlinux:25.7.1", tag="latest")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.target.registry, self.ghcr)
        self.assertEqual(form.target.tag, "25.7.1")

    def test_undeclared_registry(self) -> None:
        """A host that is not a declared registry is refused on the repository field."""
        form = self.form(repository="quay.io/team/app:1")
        self.assertFalse(form.is_valid())
        self.assertIn("No registry quay.io is declared", form.errors["repository"][0])

    def test_missing_values(self) -> None:
        """Repository and tag are required, each error on its field."""
        form = self.form()
        self.assertFalse(form.is_valid())
        self.assertIn("repository", form.errors)
        form = self.form(repository="nginx")
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["tag"], ["Choose a tag."])


class PullTaskTests(FakeSkopeoMixin, TestCase):
    """``pull_image`` with the fake skopeo: archive, ids, supersede, failures, secrets."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, Docker Hub and a private registry with a token."""
        cls.admin = make_user("admin")
        cls.hub = Registry.objects.get(url=DOCKER_HUB_URL)
        cls.private = make_registry(
            "Arolo registry",
            "registry.example.com",
            auth=Registry.Auth.TOKEN,
            username="netstudio-pull",
            secret="t0ken-s3cret",
        )

    def start(self, registry: Registry, repository: str, tag: str) -> Image:
        """Queue a pull (the Celery call is captured, not sent)."""
        with self.captureOnCommitCallbacks(execute=False):
            return pull.start_pull(PullTarget.build(registry, repository, tag), self.admin)

    def test_pull_from_docker_hub(self) -> None:
        """Anonymous pull: archive in the store, image id from manifest.json, digest stored."""
        image = self.start(self.hub, "nginx", "1.29-alpine")
        self.assertEqual(image.status, Image.Status.PULLING)
        with self.env(digest="sha256:" + "e" * 64):
            self.assertEqual(pull_image(image.pk), "ready")
        image.refresh_from_db()
        self.assertEqual(image.status, Image.Status.READY)
        self.assertEqual(image.reference, "nginx:1.29-alpine")
        self.assertEqual(image.manifest_digest, "sha256:" + "e" * 64)
        self.assertRegex(image.image_id, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(image.archive_path, f"{image.pk}.tar")
        archive = self.store / image.archive_path
        self.assertTrue(archive.exists())
        self.assertEqual(image.size_bytes, archive.stat().st_size)
        self.assertEqual(list((self.store / pull.PULLS_DIR).iterdir()), [])
        copy, inspect = self.calls()
        self.assertEqual(
            copy["argv"][:5], ["copy", "--override-os", "linux", "--override-arch", "amd64"]
        )
        self.assertIn("--src-no-creds", copy["argv"])
        self.assertIn("docker://docker.io/library/nginx:1.29-alpine", copy["argv"])
        self.assertTrue(copy["argv"][-1].endswith(":nginx:1.29-alpine"))
        self.assertIn("--no-creds", inspect["argv"])
        self.assertEqual(inspect["argv"][-3:-1], ["--format", "{{.Digest}}"])

    def test_credentials_through_auth_file(self) -> None:
        """The secret goes in a 0600 auth file, never in argv, and the file is removed."""
        image = self.start(self.private, "vendors/ceos", "4.35.0F")
        pull_image(image.pk)
        image.refresh_from_db()
        self.assertEqual(image.status, Image.Status.READY)
        self.assertEqual(image.reference, "registry.example.com/vendors/ceos:4.35.0F")
        for call in self.calls():
            self.assertNotIn("t0ken-s3cret", json.dumps(call["argv"]))
            self.assertEqual(call["authfile"]["mode"], "0o600")
            auth = call["authfile"]["content"]["auths"]["registry.example.com"]["auth"]
            self.assertEqual(auth, "bmV0c3R1ZGlvLXB1bGw6dDBrZW4tczNjcmV0")
            flag = "--src-authfile" if call["argv"][0] == "copy" else "--authfile"
            self.assertFalse(Path(call["argv"][call["argv"].index(flag) + 1]).exists())

    def test_failure_is_recorded(self) -> None:
        """A refused login marks the image failed with a clear message, nothing stored."""
        image = self.start(self.private, "vendors/ceos", "4.35.0F")
        with self.env(
            fail=FAILED.format("initializing source: unauthorized: authentication required")
        ):
            self.assertEqual(pull_image(image.pk), "failed")
        image.refresh_from_db()
        self.assertEqual(image.status, Image.Status.FAILED)
        self.assertEqual(image.status_message, "Login refused by Arolo registry.")
        self.assertEqual([p for p in self.store.rglob("*") if p.is_file()], [])

    def test_error_messages(self) -> None:
        """skopeo errors become messages for the library."""
        target = PullTarget.build(self.hub, "nginx", "nope")
        cases = {
            "reading manifest nope in docker.io/library/nginx: manifest unknown": (
                "Tag nope not found in library/nginx on Docker Hub."
            ),
            "requested access to the resource is denied": (
                "Docker Hub refused library/nginx: the repository does not exist "
                "or the credentials cannot read it."
            ),
            "toomanyrequests: You have reached your pull rate limit": (
                "Docker Hub is limiting requests (HTTP 429), try again later."
            ),
            "unauthorized: authentication required": "Docker Hub requires credentials.",
            'choosing image instance: no image found in image index for architecture "amd64"': (
                "library/nginx:nope has no linux/amd64 image."
            ),
            "dial tcp: lookup registry: no such host": "Cannot connect to Docker Hub.",
            "something else": "skopeo failed: something else",
        }
        for stderr, message in cases.items():
            with self.subTest(stderr=stderr):
                self.assertEqual(pull.explain(FAILED.format(stderr), target), message)

    def test_failed_inspect_drops_the_archive(self) -> None:
        """A failure after the copy leaves no temporary archive."""
        image = self.start(self.hub, "nginx", "1.29-alpine")
        with self.env(fail=FAILED.format("i/o timeout"), fail_on="inspect"):
            pull_image(image.pk)
        image.refresh_from_db()
        self.assertEqual(image.status_message, "Cannot connect to Docker Hub.")
        self.assertEqual(list((self.store / pull.PULLS_DIR).iterdir()), [])

    def test_missing_skopeo(self) -> None:
        """No skopeo binary: the image fails with a message naming the setting."""
        image = self.start(self.hub, "nginx", "1.29-alpine")
        with override_settings(SKOPEO_BIN=str(self.store / "no-skopeo")):
            pull_image(image.pk)
        image.refresh_from_db()
        self.assertIn("SKOPEO_BIN", image.status_message)

    def test_pull_again_supersedes(self) -> None:
        """A new image under the same tag becomes the live copy, the old one is superseded."""
        old = self.start(self.hub, "nginx", "latest")
        with self.env(config="v1"):
            pull_image(old.pk)
        new = self.start(self.hub, "nginx", "latest")
        with self.env(config="v2"):
            pull_image(new.pk)
        old.refresh_from_db()
        new.refresh_from_db()
        self.assertEqual(old.superseded_by, new)
        self.assertEqual(new.status, Image.Status.READY)
        self.assertNotEqual(old.image_id, new.image_id)
        self.assertEqual(list(Image.objects.live()), [new])
        self.assertTrue((self.store / old.archive_path).exists())

    def test_progress_while_pulling(self) -> None:
        """The bytes skopeo writes are the progress: on the pulling row and to on_progress,
        against the size of the copy in the library."""
        old = self.start(self.hub, "nginx", "latest")
        with self.env(config="v1"):
            pull_image(old.pk)
        old.refresh_from_db()
        new = self.start(self.hub, "nginx", "latest")
        seen = []

        def on_progress(done: int, expected: int) -> None:
            row = Image.objects.get(pk=new.pk).size_bytes
            seen.append((done, expected, row))

        with (
            self.env(config="v2", blob_bytes="300000", delay="0.4"),
            mock.patch.object(pull, "PROGRESS_INTERVAL", 0.05),
        ):
            pull.run_pull(new.pk, on_progress=on_progress)
        self.assertTrue(seen)
        self.assertTrue(any(done >= 300000 for done, _e, _r in seen))
        self.assertTrue(all(expected == old.size_bytes for _d, expected, _r in seen))
        self.assertTrue(all(done == row for done, _e, row in seen))
        self.assertEqual([d for d, _e, _r in seen], sorted(d for d, _e, _r in seen))
        self.assertIn("--tmpdir", self.calls()[-2]["argv"])
        new.refresh_from_db()
        self.assertEqual(new.size_bytes, (self.store / new.archive_path).stat().st_size)
        self.assertEqual(list((self.store / pull.PULLS_DIR).iterdir()), [])

    def test_image_already_on_a_host_is_present(self) -> None:
        """A host whose last inventory has the pulled image counts it present at once, not at
        its next inventory: the studio does not warn "not on the host yet"."""
        first = self.start(self.hub, "nginx", "latest")
        pull_image(first.pk)
        first.refresh_from_db()
        image_id = first.image_id
        first.delete()
        host = make_host()
        host.inventory_images = [
            {"reference": "docker.io/library/nginx:latest", "id": image_id, "layers": []}
        ]
        host.save(update_fields=["inventory_images"])
        image = self.start(self.hub, "nginx", "latest")
        with self.captureOnCommitCallbacks(execute=True):
            pull_image(image.pk)
        self.assertTrue(HostImage.objects.get(host=host, image=image).present)

    def test_same_image_id_under_another_reference_keeps_both_archives(self) -> None:
        """Archives are named per row: a pull of the same image id never overwrites another."""
        with self.env(config="same-config"):
            first = self.start(self.hub, "nginx", "1.29")
            pull_image(first.pk)
            second = self.start(self.hub, "nginx", "stable")
            pull_image(second.pk)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.image_id, second.image_id)
        self.assertEqual(
            (first.archive_path, second.archive_path), (f"{first.pk}.tar", f"{second.pk}.tar")
        )
        for image in (first, second):
            with tarfile.open(self.store / image.archive_path) as tar:
                manifest = json.load(tar.extractfile("manifest.json"))
            self.assertEqual(manifest[0]["RepoTags"], [image.reference])

    def test_same_image_keeps_the_live_copy(self) -> None:
        """When the registry gives the image already stored, the new row is dropped."""
        old = self.start(self.hub, "nginx", "latest")
        pull_image(old.pk)
        new = self.start(self.hub, "nginx", "latest")
        with self.env(digest="sha256:" + "f" * 64):
            pull_image(new.pk)
        self.assertFalse(Image.objects.filter(pk=new.pk).exists())
        old.refresh_from_db()
        self.assertEqual(old.manifest_digest, "sha256:" + "f" * 64)
        self.assertIsNone(old.superseded_by)

    def test_pull_in_progress_refused(self) -> None:
        """A second pull of a reference still pulling is refused; a stale one is failed."""
        first = self.start(self.hub, "nginx", "latest")
        with self.assertRaises(pull.PullInProgress):
            self.start(self.hub, "nginx", "latest")
        Image.objects.filter(pk=first.pk).update(
            created_at=timezone.now() - pull.STALE_AFTER - timedelta(minutes=1)
        )
        second = self.start(self.hub, "nginx", "latest")
        self.assertEqual(second.status, Image.Status.PULLING)
        self.assertFalse(Image.objects.filter(pk=first.pk).exists())

    def test_new_pull_replaces_failed_rows(self) -> None:
        """Failed pulls of the reference are removed when a new pull starts."""
        failed = make_image("nginx", "latest", status=Image.Status.FAILED, registry=self.hub)
        self.start(self.hub, "nginx", "latest")
        self.assertFalse(Image.objects.filter(pk=failed.pk).exists())

    def test_start_queues_the_task(self) -> None:
        """The task is queued once the transaction commits."""
        with (
            mock.patch("apps.catalog.images.tasks.pull_image.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            image = pull.start_pull(PullTarget.build(self.hub, "nginx", "1"), self.admin)
        delay.assert_called_once_with(image.pk)
        self.assertEqual(image.added_by, self.admin)
        self.assertEqual(image.registry, self.hub)

    def test_deleted_registry(self) -> None:
        """An image whose registry was deleted before the pull fails."""
        registry = make_registry("Temp", "temp.example.com")
        image = self.start(registry, "app", "1")
        registry.delete()
        pull_image(image.pk)
        image.refresh_from_db()
        self.assertEqual(image.status, Image.Status.FAILED)
        self.assertEqual(self.calls(), [])

    def test_not_pulling_is_skipped(self) -> None:
        """A ready or unknown image is not pulled again."""
        image = make_image()
        self.assertEqual(pull_image(image.pk), "skipped")
        self.assertEqual(pull_image(999999), "skipped")
        self.assertEqual(self.calls(), [])


class SweepPartialPullsTests(FakeSkopeoMixin, TestCase):
    """Partial archives left by a killed worker are removed, running pulls kept."""

    def entry(self, name: str, hours_old: float) -> Path:
        """Create a work directory ``name`` with a partial archive, ``hours_old`` old."""
        work = self.store / pull.PULLS_DIR / name
        (work / "blobs").mkdir(parents=True)
        (work / "image.tar").write_bytes(b"partial")
        when = (timezone.now() - timedelta(hours=hours_old)).timestamp()
        os.utime(work, (when, when))
        return work

    def test_sweep(self) -> None:
        """Old and orphaned: removed. Recent, or owned by a running pull: kept."""
        running = make_image("nginx", "1.29", status=Image.Status.PULLING)
        stale = make_image("nginx", "1.28", status=Image.Status.PULLING)
        Image.objects.filter(pk=stale.pk).update(created_at=timezone.now() - timedelta(hours=5))
        orphan = self.entry("999999-abcd", hours_old=5)
        killed = self.entry(f"{stale.pk}-abcd", hours_old=4)
        recent = self.entry("999998-abcd", hours_old=1)
        owned = self.entry(f"{running.pk}-abcd", hours_old=5)
        self.assertEqual(pull.sweep_partial_pulls(), 2)
        self.assertFalse(orphan.exists())
        self.assertFalse(killed.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(owned.exists())

    def test_no_pulls_dir(self) -> None:
        """A store without ``.pulls`` has nothing to sweep."""
        self.assertEqual(pull.sweep_partial_pulls(), 0)


class PullActivityTests(FakeSkopeoMixin, TestCase):
    """Every pull is an ``image_pull`` operation of the Activity.

    Regression: pulls left no trace in the Activity, and their failures no log.
    """

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and Docker Hub."""
        cls.admin = make_user("admin")
        cls.hub = Registry.objects.get(url=DOCKER_HUB_URL)

    def start(self, tag: str = "latest") -> Image:
        """Queue a pull of nginx:<tag> (the Celery call is captured, not sent)."""
        with self.captureOnCommitCallbacks(execute=False):
            return pull.start_pull(PullTarget.build(self.hub, "nginx", tag), self.admin)

    def operation(self) -> Operation:
        """The only pull operation."""
        return Operation.objects.get(kind=Operation.Kind.IMAGE_PULL)

    def test_queued_with_the_image_and_the_user(self) -> None:
        """Starting a pull opens a queued operation about the image, by the user."""
        image = self.start()
        operation = self.operation()
        self.assertEqual(operation.status, Operation.Status.QUEUED)
        self.assertEqual((operation.image, operation.user), (image, self.admin))
        self.assertEqual(operation.options, {"reference": "nginx:latest", "registry": "Docker Hub"})

    def test_success_logged(self) -> None:
        """A pull that succeeds ends the operation with its log and summary."""
        image = self.start()
        pull_image(image.pk)
        image.refresh_from_db()
        operation = self.operation()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertIsNotNone(operation.started_at)
        self.assertIsNotNone(operation.finished_at)
        self.assertTrue(operation.summary.startswith(f"nginx:latest pulled: {image.short_id}"))
        self.assertIn("pull of docker.io/library/nginx:latest from Docker Hub", operation.log)
        self.assertIn(f"archive downloaded: {image.image_id}", operation.log)

    def test_failure_logged(self) -> None:
        """A failed pull fails its operation with the reason."""
        image = self.start()
        with self.env(fail=FAILED.format("reading manifest latest: manifest unknown")):
            pull_image(image.pk)
        operation = self.operation()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        message = "Pull of nginx:latest: Tag latest not found in library/nginx on Docker Hub."
        self.assertEqual(operation.summary, message)
        self.assertIn(f"failed: {message}", operation.log)

    def test_same_image_points_at_the_live_copy(self) -> None:
        """A pull dropped because the library holds the image names the live copy."""
        old = self.start()
        pull_image(old.pk)
        new = self.start()
        pull_image(new.pk)
        second = Operation.objects.filter(kind=Operation.Kind.IMAGE_PULL).latest("id")
        self.assertEqual(second.status, Operation.Status.SUCCEEDED)
        self.assertEqual(second.image_id, old.pk)
        self.assertIn("already in the library", second.summary)
        self.assertTrue(second.options["already_in_library"])

    def test_pull_of_a_ready_image_listed_once_and_reported(self) -> None:
        """Pulling a tag already ready shows one row, then says the image was already there.

        Regression: a second "nginx:latest Pulling" row appeared beside the ready one, the
        library count went up by one, and only the worker log said the image was the same.
        """
        old = self.start()
        pull_image(old.pk)
        set_role(self.admin, Role.ADMINISTRATOR)
        self.client.force_login(self.admin)
        url = reverse("images:list")
        before = self.client.get(url).context["stats"]["total"]
        new = self.start()
        page = self.client.get(url)
        self.assertEqual(page.context["stats"]["total"], before)
        rows = [image for image in page.context["images"] if image.reference == "nginx:latest"]
        self.assertEqual([image.pk for image in rows], [old.pk])
        self.assertTrue(rows[0].pulling_again)
        self.assertTrue(page.context["has_pulling"])
        self.assertContains(page, "Pulling again")
        since = page.context["rendered_at"]
        pull_image(new.pk)
        poll = self.client.get(
            url,
            {"tab": "library", "since": since},
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="image-table",
        )
        self.assertFalse(poll.context["has_pulling"])
        notify = json.loads(poll["HX-Trigger"])["notify"]
        self.assertEqual(notify["status"], "success")
        self.assertIn(
            "nginx:latest is already in the library (same tag and image id", notify["message"]
        )
        later = self.client.get(
            url,
            {"tab": "library", "since": poll.context["rendered_at"]},
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="image-table",
        )
        self.assertNotIn("HX-Trigger", later)

    def poll_after(self, image: Image, **env: str) -> dict:
        """Run the pull of ``image`` and return the toast of the library poll that follows."""
        set_role(self.admin, Role.ADMINISTRATOR)
        self.client.force_login(self.admin)
        url = reverse("images:list")
        since = self.client.get(url).context["rendered_at"]
        with self.env(**env):
            pull_image(image.pk)
        poll = self.client.get(
            url,
            {"tab": "library", "since": since},
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="image-table",
        )
        return json.loads(poll["HX-Trigger"])["notify"]

    def test_first_pull_reported_as_pulled(self) -> None:
        """The first pull of a reference says it was pulled into the library.

        Regression: every successful pull said "is already in the library ... nothing was
        added", because the pulling row is created just before its operation.
        """
        notify = self.poll_after(self.start())
        message = "nginx:latest pulled into the library."
        self.assertEqual(notify, {"status": "success", "message": message})
        self.assertNotIn("already_in_library", self.operation().options)

    def test_repull_with_a_new_image_id_reported_as_pulled(self) -> None:
        """A Pull again that brings a new image id says it was pulled, not "already there"."""
        old = self.start()
        with self.env(config="v1"):
            pull_image(old.pk)
        notify = self.poll_after(self.start(), config="v2")
        self.assertEqual(notify["message"], "nginx:latest pulled into the library.")

    def test_stale_pull_failed(self) -> None:
        """A pull lost with its worker fails its operation when a new pull starts."""
        first = self.start()
        Image.objects.filter(pk=first.pk).update(
            created_at=timezone.now() - pull.STALE_AFTER - timedelta(minutes=1)
        )
        self.start()
        statuses = list(
            Operation.objects.filter(kind=Operation.Kind.IMAGE_PULL)
            .order_by("id")
            .values_list("status", flat=True)
        )
        self.assertEqual(statuses, [Operation.Status.FAILED, Operation.Status.QUEUED])

    def test_lost_pull_failed_by_the_sweep(self) -> None:
        """A pull whose worker died is failed past the pull bound: delete and re-pull work."""
        image = self.start()
        now = timezone.now()
        self.assertEqual(pull.sweep_lost_pulls(now + pull.STALE_AFTER - timedelta(minutes=1)), [])
        late = now + pull.STALE_AFTER + timedelta(minutes=1)
        self.assertEqual(pull.sweep_lost_pulls(late), [image.pk])
        image.refresh_from_db()
        self.assertEqual(image.status, Image.Status.FAILED)
        self.assertIn("without an answer", image.status_message)
        self.assertEqual(self.operation().status, Operation.Status.FAILED)
        # The lost task arrives late: it does nothing.
        self.assertEqual(pull_image(image.pk), "skipped")
        self.assertEqual(self.calls(), [])


class ReadImageIdTests(SimpleTestCase):
    """``read_image_id`` on archives that are not docker-archives."""

    def test_not_an_archive(self) -> None:
        """A file that is not a tar gives a pull error."""
        with tempfile.NamedTemporaryFile(suffix=".tar") as handle:
            handle.write(b"not a tar")
            handle.flush()
            with self.assertRaises(pull.PullError):
                pull.read_image_id(Path(handle.name))
