from base64 import b64encode
from hashlib import sha256, sha384, sha512


def set_headers_for_type(response, content_type=None):
    """
    Setup all requires response headers appropriate for this file
    """

    if not content_type:
        content_type = response.headers["Content-Type"]

    cross_origin_types = (
        "font",
        "javascript",
        "css",
        "image",
    )

    if any(mime_type in content_type for mime_type in cross_origin_types):
        response.headers["Access-Control-Allow-Origin"] = "*"

    return response


def get_sri_hashes(data: bytes):
    """
    Compute the Subresource Integrity (SRI) hash set for a file's bytes.

    Returns a dict mapping an SRI algorithm name to its base64-encoded digest,
    suitable for use in an HTML `integrity` attribute, e.g.:
        {"sha256": "81G6...", "sha384": "TI/T2...", "sha512": "cY2R..."}
    """

    return {
        "sha256": b64encode(sha256(data).digest()).decode("ascii"),
        "sha384": b64encode(sha384(data).digest()).decode("ascii"),
        "sha512": b64encode(sha512(data).digest()).decode("ascii"),
    }
