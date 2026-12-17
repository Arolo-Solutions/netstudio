"""Forms of the images app, one file per form."""

from apps.catalog.images.forms.build import BuildForm
from apps.catalog.images.forms.build_source import BuildSourceForm
from apps.catalog.images.forms.platform import ImagePlatformForm
from apps.catalog.images.forms.pull import PullForm
from apps.catalog.images.forms.registry import RegistryForm

__all__ = ["BuildForm", "BuildSourceForm", "ImagePlatformForm", "PullForm", "RegistryForm"]
