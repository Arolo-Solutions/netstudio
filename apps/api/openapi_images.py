"""The image administration paths of the OpenAPI document (``apps.api.openapi``): the build
sources and the builds, the row actions of the Library and the registries.

Kept apart because the main module is long; ``openapi._paths`` merges them.
"""


def image_paths() -> dict:
    """Return the ``paths`` of image administration."""
    # Here: the main module imports this one inside ``_paths``.
    from apps.api.openapi import PAGE, _json, _op, _path_param, _query

    write_errors = (400, 401, 403, 404, 409, 422, 429)
    registry_id = _path_param("registry_id", description="Registry id")
    registry = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "url": {"type": "string", "description": "host[:port], no scheme"},
            "auth": {"enum": ["anonymous", "basic", "token"]},
            "username": {"type": ["string", "null"]},
            "secret": {
                "type": ["string", "null"],
                "description": "Password or token, write-only: never returned. Left out on a"
                " change: kept, unless url or auth changes.",
            },
        },
        "additionalProperties": False,
    }
    tested = (
        "The registry is tested once saved, as the dialog does: `test` holds the result. No"
        " secret is returned, `has_secret` says whether one is stored."
    )
    image_id = _path_param("image_id", description="Image id")
    queued_image = (
        "202 with the new image (`pulling`) and its pull `operation`: follow"
        " `GET /operations/{operation_id}`."
    )
    source_id = _path_param("source_id", description="Build source id")
    build_id = _path_param("build_id", description="Build id")
    upload_id = _path_param("upload_id", description="Vendor file id")
    build_source = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "url": {"type": "string", "description": "SSH or HTTPS URL of a vrnetlab repository"},
            "ref": {"type": "string", "description": "Branch or tag"},
            "auth": {"enum": ["none", "https_token", "ssh_key"]},
            "username": {"type": ["string", "null"]},
            "token": {
                "type": ["string", "null"],
                "description": "HTTPS token, write-only: never returned (`has_token`)",
            },
            "scan": {"type": "boolean", "description": "Scan the branch now"},
        },
        "additionalProperties": False,
    }
    source_saved = (
        "A new SSH source gets a key pair (`key_generated`): add `ssh_public_key` on the"
        " repository as a read-only deploy key, then scan it. With `scan`, another source is"
        " scanned at once (`scanned`, or `scan_error`). No token or private key is returned."
    )
    build = {
        "type": "object",
        "required": ["source", "recipe", "vendor_upload", "version", "host"],
        "properties": {
            "source": {"type": "integer"},
            "recipe": {"type": "string", "description": "A path of the recipes of the source"},
            "vendor_upload": {"type": "integer", "description": "A ready vendor file"},
            "version": {"type": "string"},
            "host": {"type": "integer", "description": "Build host"},
            "disk_filename": {"type": "string", "description": "Default: as the dialog"},
            "target_reference": {"type": "string", "description": "Default: as the dialog"},
            "keep_on_host": {"type": "boolean"},
            "keep_vendor_file": {"type": "boolean"},
            "push_registry": {"type": ["integer", "null"]},
            "push_reference": {"type": "string"},
            "update_template": {"type": "boolean"},
            "template": {"type": ["integer", "null"]},
        },
        "additionalProperties": False,
    }
    upload_id = _path_param("upload_id", description="Upload id")
    protocol = (
        "The chunked upload of the Images page, for a script: (1) `POST /images/uploads` with"
        " `filename`, `size_bytes` and `purpose` (`archive`: a docker save `.tar` or `.tar.gz`,"
        " 20 GB at most; `vendor_file`: the vendor disk image of a build, `.qcow2`, `.vmdk`,"
        " `.img`, `.zip`...); the answer gives `chunk_size` (64 MB) and `received_bytes` (a cut"
        " upload of the same file by the same user is resumed: 200 instead of 201). (2) `PUT"
        " /images/uploads/{upload_id}/chunk?offset=<received_bytes>` with the next bytes as the"
        " raw body, `chunk_size` at most, in order, until `received_bytes` is `size_bytes`. (3)"
        " The server verifies the file (`verifying`): `GET /images/uploads/{upload_id}` until"
        " `done` (an archive: `image`, `image_id`; a vendor file: its `sha256`) or `failed`"
        " (`status_message`). An upload with no chunk for 24 hours is deleted."
    )
    return {
        "/images/uploads": {
            "post": _op(
                "Start an upload of an image archive or a vendor file (administrators)",
                "Images",
                ok=201,
                errors=write_errors,
                request=_json(
                    {
                        "type": "object",
                        "required": ["filename", "size_bytes"],
                        "properties": {
                            "filename": {"type": "string"},
                            "size_bytes": {"type": "integer"},
                            "purpose": {"enum": ["archive", "vendor_file"]},
                        },
                    }
                ),
                description=protocol + " 422 for a name or a size refused.",
            )
        },
        "/images/uploads/{upload_id}": {
            "get": _op(
                "Where an upload stands (administrators)",
                "Images",
                params=[upload_id],
                description="404 once cancelled or deleted after 24 hours without data.",
            ),
            "delete": _op(
                "Cancel an upload that is receiving or failed (administrators)",
                "Images",
                errors=(401, 403, 404, 409, 429),
                params=[upload_id],
            ),
        },
        "/images/uploads/{upload_id}/chunk": {
            "put": _op(
                "Send one chunk of an upload (administrators)",
                "Images",
                errors=(400, 401, 403, 404, 409, 429),
                params=[
                    upload_id,
                    _query("offset", "integer", "Where the chunk starts: received_bytes"),
                ],
                request={
                    "required": True,
                    "content": {
                        "application/octet-stream": {
                            "schema": {
                                "type": "string",
                                "contentMediaType": "application/octet-stream",
                            }
                        }
                    },
                },
                description=(
                    "The raw bytes, `chunk_size` at most, with their Content-Length. 409"
                    " `conflict` when the server expects another offset or no longer receives:"
                    " `details` holds the state to resume from. 400 `chunk_incomplete` (details"
                    " `retry`): the chunk was cut, send it again. The last chunk starts the"
                    " verification."
                ),
            )
        },
        "/images/build-sources": {
            "get": _op("Build sources (administrators)", "Images"),
            "post": _op(
                "Add a build source (administrators)",
                "Images",
                ok=201,
                errors=write_errors,
                request=_json(build_source, required=False),
                description="Left out, the fields take the upstream vrnetlab of the dialog. "
                + source_saved,
            ),
        },
        "/images/build-sources/{source_id}": {
            "get": _op("One build source (administrators)", "Images", params=[source_id]),
            "patch": _op(
                "Change a build source (administrators)",
                "Images",
                errors=write_errors,
                request=_json(build_source),
                params=[source_id],
                description="A field left out keeps its value; the token is kept unless the"
                " URL changes. " + source_saved,
            ),
            "delete": _op(
                "Delete a build source and its cache (administrators)",
                "Images",
                errors=(401, 403, 404, 409, 429),
                params=[source_id],
                description="409 `refused` while one of its builds runs.",
            ),
        },
        "/images/build-sources/{source_id}/scan": {
            "post": _op(
                "Fetch the branch or tag and list the recipes again (administrators)",
                "Images",
                errors=(401, 403, 404, 409, 429),
                params=[source_id],
                description="409 `git_error` when the repository cannot be read.",
            )
        },
        "/images/build-sources/{source_id}/refs": {
            "get": _op(
                "Branches and tags of the repository of a build source (administrators)",
                "Images",
                errors=(401, 403, 404, 409, 429),
                params=[source_id, _query("fresh", "string", "1: ask the repository again")],
            )
        },
        "/images/build-sources/{source_id}/recipes": {
            "get": _op(
                "Recipes of a scanned build source (administrators)",
                "Images",
                errors=(401, 403, 404, 409, 429),
                params=[source_id],
            )
        },
        "/images/builds": {
            "get": _op("Image builds, newest first (administrators)", "Images", params=PAGE),
            "post": _op(
                "Build an image from a recipe (administrators)",
                "Images",
                ok=202,
                errors=write_errors,
                request=_json(build),
                description=(
                    "The checks of the build dialog: 422 per field, 409 `refused` with the"
                    " reason (a check of the host failed, a build already runs on it, the"
                    " vendor file is gone). Answers the build and its `operation`: its log is"
                    " the build log, `GET /operations/{operation_id}`."
                ),
            ),
        },
        "/images/builds/vendor-files": {
            "get": _op(
                "Vendor files ready for a build (administrators)",
                "Images",
                description="Upload one with `/images/uploads` and `purpose` `vendor_file`.",
            )
        },
        "/images/builds/vendor-files/{upload_id}": {
            "delete": _op(
                "Delete a vendor file and its file in the store (administrators)",
                "Images",
                errors=(401, 403, 404, 409, 429),
                params=[upload_id],
                description="409 `refused` while a running build uses it. The builds keep its"
                " name, size and SHA-256.",
            )
        },
        "/images/builds/{build_id}": {
            "get": _op("One build and its operation (administrators)", "Images", params=[build_id])
        },
        "/images/builds/{build_id}/cancel": {
            "post": _op(
                "Cancel a build that is preparing or building (administrators)",
                "Images",
                errors=(401, 403, 404, 409, 429),
                params=[build_id],
                description="409 `refused` once the image is in the library.",
            )
        },
        "/images/{image_id}": {
            "get": _op(
                "One image of the library in detail (administrators)",
                "Images",
                params=[image_id],
                description=(
                    "What its Library row shows: source, status, `platform`, update state,"
                    " `present_on`, the `templates` and `labs` that name it, the `build` that"
                    " made it, the `hosts` it can be pushed to (with why not), and"
                    " `delete_refused`."
                ),
            ),
            "patch": _op(
                "Set or clear the vendor and OS / model of an image (administrators)",
                "Images",
                errors=write_errors,
                params=[image_id],
                request=_json(
                    {
                        "type": "object",
                        "properties": {
                            "vendor": {"type": ["string", "null"]},
                            "os_model": {"type": ["string", "null"]},
                        },
                        "additionalProperties": False,
                    }
                ),
                description="A field left out keeps its value; empty shows the derived value.",
            ),
            "delete": _op(
                "Delete an image and its older copies (administrators)",
                "Images",
                errors=(401, 403, 404, 409, 429),
                params=[image_id],
                description=(
                    "409 `refused` with the reason: named by a template or a lab, being pulled,"
                    " on a host (remove it there first), or a transfer running."
                ),
            ),
        },
        "/images/{image_id}/check": {
            "post": _op(
                "Check an image for an update in its registry now (administrators)",
                "Images",
                errors=(401, 403, 404, 409, 429),
                params=[image_id],
                description=(
                    "409 `refused` for an image not pulled from a declared registry. A registry"
                    " that does not answer gives `ok` false and its `message`."
                ),
            )
        },
        "/images/{image_id}/repull": {
            "post": _op(
                "Pull an image again (administrators)",
                "Images",
                ok=202,
                errors=(401, 403, 404, 409, 429),
                params=[image_id],
                description=queued_image + " 409 `busy` while a pull of it runs, `refused`"
                " for an image that cannot be pulled again.",
            )
        },
        "/images/registries": {
            "get": _op("Registries, default first (administrators)", "Images"),
            "post": _op(
                "Declare a registry (administrators)",
                "Images",
                ok=201,
                errors=write_errors,
                request=_json({**registry, "required": ["name", "url"]}),
                description=tested,
            ),
        },
        "/images/registries/{registry_id}": {
            "get": _op("One registry (administrators)", "Images", params=[registry_id]),
            "patch": _op(
                "Change a registry (administrators)",
                "Images",
                errors=write_errors,
                request=_json(registry),
                params=[registry_id],
                description="A field left out keeps its value. " + tested,
            ),
            "delete": _op(
                "Delete a registry; its images stay in the library (administrators)",
                "Images",
                errors=(401, 403, 404, 429),
                params=[registry_id],
            ),
        },
        "/images/registries/{registry_id}/test": {
            "post": _op(
                "Test the connection with the stored credentials (administrators)",
                "Images",
                errors=(401, 403, 404, 429),
                params=[registry_id],
                description="The result is recorded (`last_test`) and returned (`test`).",
            )
        },
        "/images/registries/{registry_id}/repositories": {
            "get": _op(
                "Search the repositories of a registry, as the pull dialog (administrators)",
                "Images",
                params=[registry_id, _query("q", "string", "Name, folder prefix or reference")],
                description=(
                    "50 images at most (`truncated`), the `folders` under the typed prefix, or"
                    " a `message` when the registry lists nothing. The registry is asked (10 s"
                    " at most per request); answers are kept a minute."
                ),
            )
        },
        "/images/registries/{registry_id}/tags": {
            "get": _op(
                "Tags of a repository of a registry (administrators)",
                "Images",
                params=[
                    registry_id,
                    _query("repository", "string", "Repository path, or a full reference"),
                ],
                description=(
                    "Newest first, 300 at most; `default` is the tag a pull takes,"
                    " `in_library` the tags already pulled."
                ),
            )
        },
    }
