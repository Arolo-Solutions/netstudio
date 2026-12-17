"""Image library: registries, images, uploads, builds and their sources.

Was the app ``apps.images`` until 2026-11-12. The models (``Registry``, ``Image``,
``ImageUpload``, ``BuildSource``, ``ImageBuild``) live in ``apps.catalog.models``; this package
holds the rest, one package per kind: ``forms``, ``services``, ``views``, ``tasks``, ``handlers``
(build job and operation, loaded by ``CatalogConfig.ready``) and ``urls`` (namespace ``images``,
under ``/images/``). Templates: ``templates/image/``, ``templates/registry/``,
``templates/image_build/``, ``templates/build_source/``. Tests: ``apps/catalog/tests/images/``.
Management command: ``adopt_image_archives``.
"""
