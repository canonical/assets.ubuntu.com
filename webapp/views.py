import math
import re
import uuid
from datetime import datetime
from distutils.util import strtobool
from urllib.parse import quote, unquote, urlparse

from webapp.config import config
import requests
import json

# Packages
from flask import Response, abort, jsonify, redirect, request

from webapp.database import db_session
from webapp.decorators import token_required
from webapp.lib.python_helpers import sanitize_like_input
from webapp.integrations.trino_service import trino_cur
from webapp.param_parser import parse_asset_search_params
from webapp.lib.file_helpers import get_mimetype, remove_filename_hash
from webapp.lib.http_helpers import get_sri_hashes, set_headers_for_type
from webapp.lib.processors import ImageProcessor
from webapp.models import Asset, Redirect, Token
from webapp.services import (
    AssetAlreadyExistException,
    AssetNotFound,
    asset_service,
)
from webapp.swift import file_manager

# Assets
# ===


def get_asset(file_path: str):
    """
    Get the asset content.
    """

    request_url = urlparse(request.path)
    # remove multiple slashes
    request_path = re.sub("//+", "/", request_url.path)
    # remove /v1 prefix
    request_path = re.sub(r"^\/v1", "", request_path)
    # remove the / from the beginning
    request_path = request_path.lstrip("/")

    redirect_record = (
        db_session.query(Redirect)
        .filter(Redirect.redirect_path == request_path)
        .one_or_none()
    )

    if redirect_record:
        # Cache permanent redirect longtime. Temporary, not so much.
        max_age = (
            "max-age=31556926" if redirect_record.permanent else "max-age=60"
        )
        target_url = redirect_record.target_url + "?" + request_url.query
        response = redirect(target_url)
        response.headers["Cache-Control"] = max_age

        return set_headers_for_type(response, get_mimetype(request_path))

    asset_data = file_manager.fetch(file_path)
    if not asset_data:
        abort(404, f"No asset found for '{file_path}'")

    asset_headers = file_manager.headers(file_path)

    def make_datetime(x):
        return datetime.strptime(x, "%a, %d %b %Y %H:%M:%S %Z")

    last_modified = asset_headers["last-modified"]
    if_modified_since = request.headers.get(
        "HTTP_IF_MODIFIED_SINCE", "Mon, 1 Jan 1980 00:00:00 GMT"
    )

    if make_datetime(last_modified) <= make_datetime(if_modified_since):
        return jsonify({}), 304

    # Run image processor
    image = ImageProcessor(asset_data, request.args)
    converted_type = image.process()
    asset_data = image.data

    # Get a sensible filename, including a converted extension
    filename = remove_filename_hash(file_path)
    if converted_type:
        filename = f"{filename}.{converted_type}"

    # Start response, guessing mime type
    response = Response(asset_data, content_type=get_mimetype(filename))

    # Set download filename
    response.headers["Content-Disposition"] = f"filename={filename}"
    # Cache all genuine assets forever
    response.headers["Cache-Control"] = "max-age=31556926, immutable"
    response.headers["Last-Modified"] = last_modified

    # Set headers base on mime type
    response = set_headers_for_type(response)

    return response


def get_asset_sri(file_path: str):
    """
    Return Subresource Integrity (SRI) hashes for a single asset.

    Consumed by other Canonical sites at build time to inject the correct
    `integrity` attribute on <script> and <link> tags, instead of maintaining
    hashes by hand. Only supported algorithms are returned; each value is a
    raw base64-encoded digest, e.g. "sha384-TI/T2gDQjjlI4xu...".
    """

    request_path = re.sub("//+", "/", file_path).lstrip("/")
    redirect_record = (
        db_session.query(Redirect)
        .filter(Redirect.redirect_path == request_path)
        .one_or_none()
    )
    if redirect_record:
        abort(409, "SRI hashes are not available for redirected asset paths")

    asset_data = file_manager.fetch(file_path)
    if not asset_data:
        abort(404, f"No asset found for '{file_path}'")

    hashes = get_sri_hashes(asset_data)

    response = jsonify(
        {
            "file_path": file_path,
            "url": f"https://assets.ubuntu.com/v1/{quote(file_path)}",
            "hashes": hashes,
            "integrity": (
                f"sha384-{hashes['sha384']}" if "sha384" in hashes else None
            ),
        }
    )

    # Manifest is cacheable but must stay short-lived enough to reflect
    # asset updates promptly.
    response.headers["Cache-Control"] = "max-age=300"
    response = set_headers_for_type(response, "application/json")

    return response


@token_required
def update_asset(file_path):
    tags = request.values.get("tags", "").split(",")
    products = request.values.get("products", "").split(",")
    categories = request.values.get("categories", "").split(",")
    deprecated = strtobool(request.values.get("deprecated", "false"))
    asset_type = request.values.get("asset-type", "")
    author = request.values.get("author", "")
    google_drive_link = request.values.get("google_drive_link", "")
    salesforce_campaigns_string = request.form.get(
        "salesforce_campaigns", "[]"
    )
    salesforce_campaigns = json.loads(salesforce_campaigns_string)
    language = request.values.get("language", "")
    try:
        asset = asset_service.update_asset(
            file_path=file_path,
            tags=tags,
            deprecated=deprecated,
            products=products,
            categories=categories,
            asset_type=asset_type,
            author=author,
            google_drive_link=google_drive_link,
            salesforce_campaigns=salesforce_campaigns,
            language=language,
        )
        return jsonify(asset.as_json())
    except AssetNotFound:
        abort(404)


@token_required
def delete_asset(file_path):
    asset = (
        db_session.query(Asset)
        .filter(Asset.file_path == file_path)
        .one_or_none()
    )

    if not asset:
        abort(404)

    file_manager.delete(file_path)
    db_session.delete(asset)
    db_session.commit()

    return jsonify({"message": f"Deleted {file_path}"})


@token_required
def get_asset_info(file_path):
    """
    Data about an asset
    """
    asset = (
        db_session.query(Asset)
        .filter(Asset.file_path == file_path)
        .one_or_none()
    )

    if not asset:
        abort(404)

    response = jsonify(asset.as_json())
    response.headers["Cache-Control"] = "no-cache"
    return response


@token_required
def get_assets():
    """
    Get a list of assets metadata.
    """
    search_params = parse_asset_search_params()

    file_type = request.values.get("type", "").strip()
    page = request.values.get("page", type=int)
    per_page = request.values.get("per_page", type=int)
    include_deprecated = (
        strtobool(request.values.get("include_deprecated", "false")) == 1
    )
    page = 1 if not page or page < 1 else page
    per_page = (
        20 if not per_page or per_page < 1 or per_page > 100 else per_page
    )
    file_types = [file_type] if file_type else []

    if any(
        [
            search_params.tag,
            search_params.asset_type,
            search_params.author_email,
            search_params.name,
            search_params.start_date,
            search_params.end_date,
            search_params.language,
            search_params.product_types,
            search_params.categories,
        ]
    ):
        assets, total = asset_service.find_assets(
            tag=search_params.tag or search_params.name,
            asset_type=search_params.asset_type,
            product_types=search_params.product_types,
            categories=search_params.categories,
            author_email=search_params.author_email,
            start_date=search_params.start_date,
            end_date=search_params.end_date,
            language=search_params.language,
            file_types=file_types,
            page=page,
            per_page=per_page,
            include_deprecated=include_deprecated,
        )
    else:
        assets, total = asset_service.find_all_assets(
            page=page,
            per_page=per_page,
            include_deprecated=include_deprecated,
            file_types=file_types,
        )

    return jsonify(
        {
            "assets": [asset.as_json() for asset in assets],
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": math.ceil(total / per_page),
        }
    )


@token_required
def create_asset():
    """
    Create a new asset
    """
    created_assets = []
    existing_assets = []
    failed_assets = []

    if request.method == "POST":
        friendly_name = request.values.get("friendly-name")
        optimize = strtobool(request.values.get("optimize", "false"))
        tags = request.values.get("tags", "").split(",")
        products = request.values.get("products", "").split(",")
        categories = request.values.get("categories", "").split(",")
        url_path = request.values.get("url-path", "").strip("/")
        asset_type = request.values.get("asset-type", "")
        author_email = request.values.get("author", "")
        _author = {
            "email": author_email,
        }
        google_drive_link = request.values.get("google_drive_link", "")
        salesforce_campaigns_string = request.form.get(
            "salesforce_campaigns", "[]"
        )
        salesforce_campaigns = json.loads(salesforce_campaigns_string)
        language = request.values.get("language", "")
        deprecated = (
            request.values.get("deprecated", "false").lower() == "true"
        )

        # Process uploaded files
        try:
            for asset_file in request.files.getlist("assets"):
                asset = asset_service.create_asset(
                    file_content=asset_file.read(),
                    friendly_name=friendly_name,
                    optimize=optimize,
                    tags=tags,
                    products=products,
                    categories=categories,
                    url_path=url_path,
                    asset_type=asset_type,
                    author=_author,
                    google_drive_link=google_drive_link,
                    salesforce_campaigns=salesforce_campaigns,
                    language=language,
                    deprecated=deprecated,
                )
                created_assets.append(asset)

        except AssetAlreadyExistException as error:
            existing_assets.append(
                {"file_path": friendly_name, "error": str(error)},
            )
            return jsonify(failed_assets), 409
        except Exception as error:
            failed_assets.append(
                {"file_path": friendly_name, "error": str(error)},
            )
            return jsonify(failed_assets), 400

    created_assets = [i.as_json() for i in created_assets]
    return jsonify(created_assets), 201


# Tokens
# ===
@token_required
def get_tokens():
    tokens = db_session.query(Token).all()
    return (
        jsonify(
            [{"name": token.name, "token": token.token} for token in tokens]
        ),
        200,
    )


@token_required
def get_token(name):
    token = db_session.query(Token).filter(Token.name == name).one_or_none()

    if not token:
        abort(404)

    return jsonify({"name": token.name, "token": token.token})


@token_required
def create_token(name):
    if not name:
        abort(400, "Missing required field 'name'")

    if db_session.query(Token).filter(Token.name == name).one_or_none():
        abort(400, "A token with this name already exists")

    token = Token(name=name, token=uuid.uuid4().hex)
    db_session.add(token)
    db_session.commit()

    return jsonify({"name": token.name, "token": token.token}), 201


@token_required
def delete_token(name):
    token = db_session.query(Token).filter(Token.name == name).one_or_none()

    if not token:
        abort(404, f"No token named '{name}'")

    db_session.delete(token)
    db_session.commit()

    return jsonify({}), 204


# Redirects
# ---
@token_required
def get_redirect(redirect_path):
    redirect_record = (
        db_session.query(Redirect)
        .filter(Redirect.redirect_path == redirect_path)
        .one_or_none()
    )

    if not redirect_record:
        abort(404, f"No redirect for '{redirect_path}'")

    return jsonify(redirect_record.as_json())


@token_required
def get_redirects():
    redirect_records = db_session.query(Redirect).all()
    return jsonify(
        [redirect_record.as_json() for redirect_record in redirect_records]
    )


@token_required
def create_redirect():
    """
    Create a redirect record
    """

    redirect_path = request.values.get("redirect_path")
    target_url = request.values.get("target_url")
    permanent = request.values.get("permanent", "false").lower() in (
        "true",
        "yes",
        "on",
    )

    if not redirect_path and target_url:
        abort(
            400,
            "To create a new redirect, please specify a "
            "redirect_path and a target_url",
        )

    redirect_path = re.sub("//+", "/", redirect_path.lstrip("/"))
    redirect_record = (
        db_session.query(Redirect)
        .filter(Redirect.redirect_path == redirect_path)
        .one_or_none()
    )

    if redirect_record:
        return (
            jsonify(
                {
                    "message": (
                        "Another redirect with that path already exists"
                    ),
                    "redirect_path": redirect_path,
                    "code": 409,
                }
            ),
            409,
        )

    redirect_record = Redirect(
        redirect_path=redirect_path, target_url=target_url, permanent=permanent
    )
    redirect_record
    db_session.add(redirect_record)
    db_session.commit()

    return jsonify(redirect_record.as_json()), 201


@token_required
def update_redirect(redirect_path):
    target_url = request.values.get("target_url")
    permanent = request.values.get("permanent", "false").lower() in (
        "true",
        "yes",
        "on",
    )

    redirect_record = (
        db_session.query(Redirect)
        .filter(Redirect.redirect_path == redirect_path)
        .one_or_none()
    )
    if not redirect_record:
        abort(404, f"No redirect for '{redirect_path}'")

    redirect_record.redirect_path = unquote(redirect_path)
    redirect_record.target_url = target_url
    redirect_record.permanent = permanent

    db_session.commit()

    return jsonify(redirect_record.as_json())


@token_required
def delete_redirect(redirect_path):
    redirect_record = (
        db_session.query(Redirect)
        .filter(Redirect.redirect_path == redirect_path)
        .one_or_none()
    )

    if not redirect_record:
        abort(404, f"No redirect for '{redirect_path}'")

    db_session.delete(redirect_record)
    db_session.commit()

    return jsonify({}), 204


def get_users_data(username: str):
    query = """
        query($name: String!) {
            employees(filter: { contains: { name: $name }}) {
                id
                firstName
                surname
                email
                team
                department
                jobTitle
                launchpadId
            }
        }
        """

    headers = {
        "Authorization": "token "
        + config.directory_api.token.get_secret_value()
    }
    response = requests.post(
        config.directory_api.url,
        json={
            "query": query,
            "variables": {"name": username.strip()},
        },
        headers=headers,
        verify=False,
        timeout=10,
    )

    if response.status_code == 200:
        users = response.json().get("data", {}).get("employees", [])
        return users, 200

    return None, response.status_code


def get_users(username: str):
    users, status_code = get_users_data(username)
    if status_code == 200:
        return jsonify(list(users))
    return jsonify({"error": "Failed to fetch users"}), 500


def get_salesforce_campaigns(query: str):
    safe_query = sanitize_like_input(query.strip())

    # Add '%' wildcards safely
    like_pattern = f"%{safe_query}%"

    formed_query = (
        f"SELECT Id, Name FROM Campaign "
        f"WHERE Name LIKE '{like_pattern}' ESCAPE '\\' "
        f"LIMIT 20"
    )
    if trino_cur is None:
        return jsonify({"error": "Failed to connect to service"}), 503
    try:
        trino_cur.execute(formed_query)
        rows = trino_cur.fetchall()
        campaigns = [{"id": row[0], "name": row[1]} for row in rows]

        return jsonify({"campaigns": campaigns}), 200
    except Exception:
        return jsonify({"error": "Failed to fetch campaigns"}), 500
