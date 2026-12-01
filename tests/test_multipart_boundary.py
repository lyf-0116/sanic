import logging

import pytest

from sanic.request.form import parse_multipart_form
from sanic.response import json, text


BOUNDARY = "----SanicBoundary"
BOUNDARY_BYTES = BOUNDARY.encode()


def _build_payload(
    parts: list[bytes], boundary: bytes = BOUNDARY_BYTES, close: bool = True
) -> bytes:
    """Join framed parts with anchored delimiter lines."""
    delimiter = b"--" + boundary
    body = b""
    for part in parts:
        body += delimiter + b"\r\n" + part
    body += delimiter + (b"--" if close else b"")
    return body


def _file_part(
    name: str,
    filename: str,
    content: bytes,
    content_type: str = "application/octet-stream",
) -> bytes:
    return (
        f'Content-Disposition: form-data; name="{name}"; '
        f'filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode() + content + b"\r\n"


def test_parse_embedded_boundary_bytes_keeps_full_file():
    file_body = (
        b"header line\n"
        b"the boundary " + BOUNDARY_BYTES + b" is embedded mid-content\n"
        b"\x00\x01\x02 binary tail \xff\xfe"
    )
    payload = _build_payload(
        [_file_part("file", "report.bin", file_body)]
    )

    _, files = parse_multipart_form(payload, BOUNDARY_BYTES)

    assert len(files["file"]) == 1
    uploaded = files["file"][0]
    assert uploaded.name == "report.bin"
    assert uploaded.type == "application/octet-stream"
    assert uploaded.body == file_body


def test_parse_embedded_dash_style_boundary():
    boundary = b"------sanic"
    file_body = b'{"note": "contains ------sanic bytes"}'
    payload = (
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="file"; '
        b'filename="data.json"\r\n'
        b"Content-Type: application/json\r\n\r\n"
        + file_body
        + b"\r\n"
        b"--" + boundary + b"--"
    )

    _, files = parse_multipart_form(payload, boundary)

    assert files["file"][0].body == file_body
    assert files["file"][0].type == "application/json"


@pytest.mark.parametrize(
    "file_body",
    [b"last-file-bytes", b"last-file-bytes\r\n"],
    ids=["no-trailing-crlf", "with-framing-crlf"],
)
def test_parse_missing_closing_boundary_recovers_last_file(file_body):
    payload = (
        b"--" + BOUNDARY_BYTES + b"\r\n"
        b'Content-Disposition: form-data; name="file"; '
        b'filename="last.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n"
        + file_body
    )

    _, files = parse_multipart_form(payload, BOUNDARY_BYTES)

    assert files["file"][0].name == "last.bin"
    assert files["file"][0].body == b"last-file-bytes"


def test_parse_missing_closing_boundary_after_complete_parts():
    first = _file_part("file", "first.bin", b"first-body")
    last_headers = (
        'Content-Disposition: form-data; name="file"; '
        'filename="last.bin"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    )
    last = last_headers.encode() + b"last-body"
    payload = (
        b"--" + BOUNDARY_BYTES + b"\r\n" + first
        + b"--" + BOUNDARY_BYTES + b"\r\n" + last
    )

    _, files = parse_multipart_form(payload, BOUNDARY_BYTES)

    assert [item.name for item in files["file"]] == [
        "first.bin",
        "last.bin",
    ]
    assert [item.body for item in files["file"]] == [
        b"first-body",
        b"last-body",
    ]


def test_parse_boundary_value_that_already_includes_dashes():
    boundary = b"------sanic"
    payload = (
        boundary + b"\r\n"
        b'Content-Disposition: form-data; name="file"; '
        b'filename="c.json"\r\n'
        b"Content-Type: application/json\r\n\r\n"
        b'{"k": 1}\r\n'
        + boundary
        + b"--"
    )

    _, files = parse_multipart_form(payload, boundary)

    assert files["file"][0].body == b'{"k": 1}'
    assert files["file"][0].type == "application/json"


def test_parse_nameless_part_only_logs_debug(caplog):
    payload = (
        b"------sanic\r\n"
        b'Content-Disposition: form-data; filename="test.json"\r\n'
        b"Content-Type: application/json\r\n\r\n\r\n"
        b"------sanic--"
    )

    with caplog.at_level(logging.DEBUG):
        fields, files = parse_multipart_form(payload, b"------sanic")

    assert dict(fields) == {}
    assert dict(files) == {}
    assert caplog.record_tuples[-1] == (
        "sanic.root",
        logging.DEBUG,
        "Form-data field does not have a 'name' parameter "
        "in the Content-Disposition header",
    )


def test_request_multipart_boundary_embedded_in_file(app, caplog):
    @app.route("/upload", methods=["POST"])
    async def upload(request):
        return text("OK")

    file_content = (
        f"boundary {BOUNDARY} embedded in the upload\r\n"
        "second line with\r\n"
    )
    payload = (
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="file"; '
        'filename="embedded.txt"\r\n'
        "Content-Type: text/plain\r\n\r\n"
        f"{file_content}"
        f"\r\n--{BOUNDARY}--"
    )
    headers = {
        "content-type": f"multipart/form-data; boundary={BOUNDARY}"
    }

    request, response = app.test_client.post(
        "/upload", data=payload, headers=headers
    )

    assert response.status == 200
    with caplog.at_level(logging.ERROR):
        uploaded = request.files.get("file")

    assert uploaded is not None
    assert uploaded.name == "embedded.txt"
    assert uploaded.body == file_content.encode()
    assert not any(
        record[0] == "sanic.error"
        and record[2] == "Failed when parsing form"
        for record in caplog.record_tuples
    )


@pytest.mark.asyncio
async def test_request_multipart_boundary_embedded_in_file_asgi(app):
    @app.route("/upload", methods=["POST"])
    async def upload(request):
        return text("OK")

    file_content = f"contains {BOUNDARY} bytes\r\nand more\r\n"
    payload = (
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="file"; '
        'filename="embedded.txt"\r\n'
        "Content-Type: text/plain\r\n\r\n"
        f"{file_content}"
        f"\r\n--{BOUNDARY}--"
    )
    headers = {
        "content-type": f"multipart/form-data; boundary={BOUNDARY}"
    }

    request, response = await app.asgi_client.post(
        "/upload", data=payload, headers=headers
    )

    assert response.status == 200
    uploaded = request.files.get("file")
    assert uploaded is not None
    assert uploaded.body == file_content.encode()


def test_request_upload_with_embedded_boundary_is_persisted(app):
    stored: dict[str, tuple[str, bytes]] = {}

    @app.route("/upload", methods=["POST"])
    async def upload(request):
        uploaded = request.files.get("file")
        stored["file"] = (uploaded.name, uploaded.body)
        return json({"saved": uploaded.name, "bytes": len(uploaded.body)})

    file_body = bytes(
        f"tenant payload with {BOUNDARY} inside\r\n".encode()
    ) * 3
    payload = (
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="file"; '
        'filename="record.bin"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + file_body + f"\r\n--{BOUNDARY}--".encode()
    headers = {
        "content-type": f"multipart/form-data; boundary={BOUNDARY}"
    }

    _, response = app.test_client.post(
        "/upload", data=payload, headers=headers
    )

    assert response.status == 200
    assert response.json["saved"] == "record.bin"
    assert response.json["bytes"] == len(file_body)
    assert stored["file"] == ("record.bin", file_body)


def test_request_multipart_missing_closing_boundary_last_file(app):
    @app.route("/upload", methods=["POST"])
    async def upload(request):
        return text("OK")

    payload = (
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="file"; '
        'filename="last.pdf"\r\n'
        "Content-Type: application/pdf\r\n\r\n"
        "%PDF-1.4 last page bytes\r\n"
    )
    headers = {
        "content-type": f"multipart/form-data; boundary={BOUNDARY}"
    }

    request, response = app.test_client.post(
        "/upload", data=payload, headers=headers
    )

    assert response.status == 200
    uploaded = request.files.get("file")
    assert uploaded is not None
    assert uploaded.name == "last.pdf"
    assert uploaded.type == "application/pdf"
    assert uploaded.body == b"%PDF-1.4 last page bytes"


@pytest.mark.asyncio
async def test_request_multipart_missing_closing_boundary_last_file_asgi(app):
    @app.route("/upload", methods=["POST"])
    async def upload(request):
        return text("OK")

    payload = (
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="file"; '
        'filename="last.pdf"\r\n'
        "Content-Type: application/pdf\r\n\r\n"
        "%PDF-1.4 last page bytes\r\n"
    )
    headers = {
        "content-type": f"multipart/form-data; boundary={BOUNDARY}"
    }

    request, response = await app.asgi_client.post(
        "/upload", data=payload, headers=headers
    )

    assert response.status == 200
    uploaded = request.files.get("file")
    assert uploaded is not None
    assert uploaded.body == b"%PDF-1.4 last page bytes"
