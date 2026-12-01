from __future__ import annotations

import email.utils
import unicodedata

from typing import NamedTuple
from urllib.parse import unquote

from sanic.headers import parse_content_header
from sanic.log import logger

from .parameters import RequestParameters


class File(NamedTuple):
    """Model for defining a file.

    It is a `namedtuple`, therefore you can iterate over the object, or
    access the parameters by name.

    Args:
        type (str, optional): The mimetype, defaults to "text/plain".
        body (bytes): Bytes of the file.
        name (str): The filename.
    """

    type: str
    body: bytes
    name: str


_CRLF = b"\r\n"
_DOUBLE_HYPHEN = b"--"


class _Delimiter(NamedTuple):
    """An anchored multipart delimiter line found in the request body."""

    start: int
    """Offset of the first byte of the delimiter token."""

    part_start: int
    """Offset of the first byte of the part headers."""

    closing: bool
    """Whether this is the closing ``--<boundary>--`` delimiter."""


def _scan_delimiters(body: bytes, boundary: bytes) -> list[_Delimiter]:
    """Find multipart delimiter lines with prefix-anchored matching.

    Splitting the whole body on the raw boundary bytes cuts a part apart
    whenever the file contents happen to contain those bytes, and it cannot
    tell a delimiter from an ordinary occurrence. A delimiter is therefore
    only accepted when its token sits at the start of the body or directly
    after a CRLF, and is followed by CRLF (the next part) or by ``--`` (the
    closing delimiter).

    The canonical token is ``--`` + boundary as defined by RFC 2046. The
    bare boundary is also accepted so that payloads whose boundary parameter
    already includes the leading dashes keep working.

    Args:
        body (bytes): Bytes request body.
        boundary (bytes): Bytes multipart boundary.

    Returns:
        list[_Delimiter]: Delimiters in body order, ending with the closing
        delimiter when the client sent one.
    """
    tokens = (_DOUBLE_HYPHEN + boundary, boundary)
    delimiters: list[_Delimiter] = []
    search_from = 0

    while True:
        match: _Delimiter | None = None

        for token in tokens:
            position = body.find(token, search_from)
            while position != -1:
                at_line_start = position == 0 or (
                    body[position - len(_CRLF):position] == _CRLF
                )
                token_end = position + len(token)
                suffix = body[token_end:token_end + 2]

                if at_line_start and suffix in (_CRLF, _DOUBLE_HYPHEN):
                    closing = suffix == _DOUBLE_HYPHEN
                    part_start = token_end + len(_CRLF)
                    if closing and body[part_start:part_start + 2] == _CRLF:
                        part_start += len(_CRLF)

                    candidate = _Delimiter(position, part_start, closing)
                    if match is None or position < match.start:
                        match = candidate
                    break

                position = body.find(token, position + 1)

        if match is None:
            break

        delimiters.append(match)
        if match.closing:
            break
        search_from = match.part_start

    return delimiters


def _iter_part_slices(
    body: bytes, delimiters: list[_Delimiter]
) -> list[tuple[bytes, int]]:
    """Return raw part slices and the framing bytes to trim from the body.

    Each slice runs from the first header byte to the start of the next
    delimiter token, so it includes the CRLF that introduces that delimiter.
    That CRLF is delimiter framing rather than part data; the returned
    trim count tells the parser how many trailing bytes to remove from the
    parsed body. A final part without a closing delimiter runs to the end of
    the body; a trailing CRLF is trimmed best-effort for clients that omit
    the closing boundary.

    Args:
        body (bytes): Bytes request body.
        delimiters (list[_Delimiter]): Delimiters returned by
            :func:`_scan_delimiters`.

    Returns:
        list[tuple[bytes, int]]: ``(raw_slice, trailing_trim)`` pairs where
        the slice contains the part headers, the empty header terminator
        line and the part body.
    """
    parts: list[tuple[bytes, int]] = []

    for index, delimiter in enumerate(delimiters):
        if delimiter.closing:
            continue

        if index + 1 < len(delimiters):
            part_end = delimiters[index + 1].start
            trailing_trim = len(_CRLF)
        else:
            part_end = len(body)
            trailing_trim = (
                len(_CRLF)
                if body[part_end - len(_CRLF):part_end] == _CRLF
                else 0
            )

        parts.append((body[delimiter.part_start:part_end], trailing_trim))

    return parts


def _parse_part(form_part: bytes, trailing_trim: int = 0):
    """Parse the headers and body of a single multipart part.

    Args:
        form_part (bytes): Raw part slice as returned by
            :func:`_iter_part_slices`.
        trailing_trim (int): Number of trailing framing bytes (the CRLF
            that introduces the next delimiter) to remove from the body.

    Returns:
        tuple: ``(field_name, file_name, content_type, content_charset,
        post_data)``.
    """
    file_name = None
    content_type = "text/plain"
    content_charset = "utf-8"
    field_name = None

    header_separator = form_part.find(_CRLF + _CRLF)
    if header_separator == -1:
        return field_name, file_name, content_type, content_charset, b""

    header_block = form_part[:header_separator]
    post_data = form_part[header_separator + len(_CRLF + _CRLF):]
    if trailing_trim:
        post_data = post_data[:-trailing_trim]

    for form_line_bytes in header_block.split(_CRLF):
        form_line = form_line_bytes.decode("utf-8")
        if not form_line:
            break

        colon_index = form_line.index(":")
        idx = colon_index + 2
        form_header_field = form_line[0:colon_index].lower()
        form_header_value, form_parameters = parse_content_header(
            form_line[idx:]
        )

        if form_header_field == "content-disposition":
            field_name = form_parameters.get("name")
            file_name = form_parameters.get("filename")

            # non-ASCII filenames in RFC2231, "filename*" format
            if file_name is None and form_parameters.get("filename*"):
                encoding, _, value = email.utils.decode_rfc2231(
                    form_parameters["filename*"]
                )
                file_name = unquote(value, encoding=encoding)

            # Normalize to NFC (Apple MacOS/iOS send NFD)
            # Notes:
            # - No effect for Windows, Linux or Android clients which
            #   already send NFC
            # - Python open() is tricky (creates files in NFC no matter
            #   which form you use)
            if file_name is not None:
                file_name = unicodedata.normalize("NFC", file_name)

        elif form_header_field == "content-type":
            content_type = form_header_value
            content_charset = form_parameters.get("charset", "utf-8")

    return (
        field_name,
        file_name,
        content_type,
        content_charset,
        post_data,
    )


def parse_multipart_form(body, boundary):
    """Parse a request body and returns fields and files

    Args:
        body (bytes): Bytes request body.
        boundary (bytes): Bytes multipart boundary.

    Returns:
        tuple[RequestParameters, RequestParameters]: A tuple containing fields and files as `RequestParameters`.
    """  # noqa: E501
    files = {}
    fields = {}

    delimiters = _scan_delimiters(body, boundary)
    for form_part, trailing_trim in _iter_part_slices(body, delimiters):
        (
            field_name,
            file_name,
            content_type,
            content_charset,
            post_data,
        ) = _parse_part(form_part, trailing_trim)

        if field_name:
            if file_name is None:
                value = post_data.decode(content_charset)
                if field_name in fields:
                    fields[field_name].append(value)
                else:
                    fields[field_name] = [value]
            else:
                form_file = File(
                    type=content_type, name=file_name, body=post_data
                )
                if field_name in files:
                    files[field_name].append(form_file)
                else:
                    files[field_name] = [form_file]
        else:
            logger.debug(
                "Form-data field does not have a 'name' parameter "
                "in the Content-Disposition header"
            )

    return RequestParameters(fields), RequestParameters(files)
